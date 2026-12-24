// Package wallet serves the customer wallet API: balances, statements,
// transfers between wallets and indicative currency quotes.
//
// Amounts are always integer cents. The ledger_entries table is append-only and
// wallets.balance_cents is the running total of its entries.
package wallet

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"math"
	"net/http"
	"strconv"
	"sync"
	"time"

	"github.com/acme/payments/internal/auth"
)

const (
	maxBodyBytes = 16 << 10
	pageSize     = 50
	maxReference = 64
	rateInterval = 30 * time.Second
)

var (
	errNotFound          = errors.New("wallet not found")
	errFrozen            = errors.New("wallet is frozen")
	errInsufficientFunds = errors.New("insufficient funds")
	errCurrencyMismatch  = errors.New("wallets hold different currencies")
	errDuplicate         = errors.New("reference was already used")
)

// Wallet is the public representation of a row in wallets.
type Wallet struct {
	ID           int64  `json:"id"`
	OwnerID      string `json:"-"`
	Currency     string `json:"currency"`
	BalanceCents int64  `json:"balance_cents"`
	Frozen       bool   `json:"frozen"`
}

// Entry is one line of a wallet statement.
type Entry struct {
	ID          int64     `json:"id"`
	AmountCents int64     `json:"amount_cents"`
	Reference   string    `json:"reference"`
	CreatedAt   time.Time `json:"created_at"`
}

// Server holds the dependencies of the wallet handlers.
type Server struct {
	db  *sql.DB
	log *slog.Logger

	mu    sync.RWMutex
	rates map[string]float64 // currency code -> USD per unit
}

// NewServer wires the handlers. Call RunRateRefresher in its own goroutine to
// keep the quotes current.
func NewServer(db *sql.DB, log *slog.Logger) *Server {
	return &Server{
		db:    db,
		log:   log,
		rates: map[string]float64{"USD": 1},
	}
}

// Routes returns the wallet endpoints. The caller mounts them behind
// auth.Require.
func (s *Server) Routes() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("GET /wallets/{id}", s.handleBalance)
	mux.HandleFunc("GET /wallets/{id}/entries", s.handleEntries)
	mux.HandleFunc("GET /wallets/{id}/quote", s.handleQuote)
	mux.HandleFunc("POST /wallets/{id}/freeze", s.handleFreeze)
	mux.HandleFunc("POST /wallets/{id}/transfers", s.handleTransfer)
	return mux
}

// RunRateRefresher polls currency_rates until ctx is cancelled. A failed poll
// keeps the previous rates.
func (s *Server) RunRateRefresher(ctx context.Context) {
	ticker := time.NewTicker(rateInterval)
	defer ticker.Stop()
	for {
		if err := s.refreshRates(ctx); err != nil {
			s.log.Warn("rate refresh failed", "error", err)
		}
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
		}
	}
}

// refreshRates takes over the table only when every row is plausible. The
// treasury import writes a zero for currencies it could not price.
func (s *Server) refreshRates(ctx context.Context) error {
	rows, err := s.db.QueryContext(ctx, `SELECT code, usd_per_unit FROM currency_rates`)
	if err != nil {
		return err
	}
	fresh := make(map[string]float64)
	for rows.Next() {
		var code string
		var usd float64
		if err := rows.Scan(&code, &usd); err != nil {
			return err
		}
		if usd <= 0 {
			return fmt.Errorf("implausible rate %v for %s", usd, code)
		}
		fresh[code] = usd
	}
	if err := rows.Err(); err != nil {
		return err
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	for code, usd := range fresh {
		s.rates[code] = usd
	}
	return nil
}

// ownWallet loads the wallet named in the path and checks that it belongs to
// the caller; otherwise it writes the error response. A wallet of somebody else
// is reported as missing so that ids cannot be probed.
func (s *Server) ownWallet(w http.ResponseWriter, r *http.Request) (*Wallet, bool) {
	id, ok := walletID(w, r)
	if !ok {
		return nil, false
	}
	var found Wallet
	err := s.db.QueryRowContext(r.Context(),
		`SELECT id, owner_id, currency, balance_cents, frozen FROM wallets WHERE id = $1`, id,
	).Scan(&found.ID, &found.OwnerID, &found.Currency, &found.BalanceCents, &found.Frozen)
	if err == nil && found.OwnerID != auth.UserID(r.Context()) {
		err = errNotFound
	}
	if err != nil {
		s.fail(w, r, err)
		return nil, false
	}
	return &found, true
}

func (s *Server) handleBalance(w http.ResponseWriter, r *http.Request) {
	wallet, ok := s.ownWallet(w, r)
	if !ok {
		return
	}
	writeJSON(w, http.StatusOK, wallet)
}

// handleEntries returns the statement, newest first. "before" is the id of the
// last entry of the previous page; a page shorter than pageSize is the last one.
func (s *Server) handleEntries(w http.ResponseWriter, r *http.Request) {
	wallet, ok := s.ownWallet(w, r)
	if !ok {
		return
	}
	before := int64(math.MaxInt64)
	if raw := r.URL.Query().Get("before"); raw != "" {
		var err error
		if before, err = strconv.ParseInt(raw, 10, 64); err != nil {
			writeError(w, http.StatusBadRequest, "before must be an entry id")
			return
		}
	}
	rows, err := s.db.QueryContext(r.Context(),
		`SELECT id, amount_cents, reference, created_at
		   FROM ledger_entries
		  WHERE wallet_id = $1 AND id < $2
		  ORDER BY id DESC LIMIT $3`, wallet.ID, before, pageSize)
	if err != nil {
		s.fail(w, r, err)
		return
	}
	defer rows.Close()
	entries := make([]Entry, 0, pageSize)
	for rows.Next() {
		var e Entry
		if err := rows.Scan(&e.ID, &e.AmountCents, &e.Reference, &e.CreatedAt); err != nil {
			s.fail(w, r, err)
			return
		}
		entries = append(entries, e)
	}
	if err := rows.Err(); err != nil {
		s.fail(w, r, err)
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{"entries": entries})
}

// handleQuote converts the balance to another currency. The figure is only
// indicative; settlement uses the rate of the payment provider.
func (s *Server) handleQuote(w http.ResponseWriter, r *http.Request) {
	wallet, ok := s.ownWallet(w, r)
	if !ok {
		return
	}
	target := r.URL.Query().Get("to")
	from, okFrom := s.rates[wallet.Currency]
	to, okTo := s.rates[target]
	if !okFrom || !okTo {
		writeError(w, http.StatusUnprocessableEntity, "no rate for this currency pair")
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{
		"currency":     target,
		"amount_cents": int64(math.Round(float64(wallet.BalanceCents) * from / to)),
	})
}

// handleFreeze blocks outgoing transfers. Unfreezing goes through support.
func (s *Server) handleFreeze(w http.ResponseWriter, r *http.Request) {
	id, ok := walletID(w, r)
	if !ok {
		return
	}
	res, err := s.db.ExecContext(r.Context(),
		`UPDATE wallets SET frozen = TRUE WHERE id = $1`, id)
	if err != nil {
		s.fail(w, r, err)
		return
	}
	n, err := res.RowsAffected()
	if err == nil && n == 0 {
		err = errNotFound
	}
	if err != nil {
		s.fail(w, r, err)
		return
	}
	s.log.Info("wallet frozen", "wallet_id", id, "user_id", auth.UserID(r.Context()))
	w.WriteHeader(http.StatusNoContent)
}

type transferRequest struct {
	ToWalletID  int64  `json:"to_wallet_id"`
	AmountCents int64  `json:"amount_cents"`
	Reference   string `json:"reference"` // chosen by the client, unique per source wallet
}

func (s *Server) handleTransfer(w http.ResponseWriter, r *http.Request) {
	fromID, ok := walletID(w, r)
	if !ok {
		return
	}
	var req transferRequest
	if err := json.NewDecoder(http.MaxBytesReader(w, r.Body, maxBodyBytes)).Decode(&req); err != nil {
		writeError(w, http.StatusBadRequest, "malformed body")
		return
	}
	if req.AmountCents <= 0 || req.ToWalletID <= 0 || req.ToWalletID == fromID ||
		req.Reference == "" || len(req.Reference) > maxReference {
		writeError(w, http.StatusBadRequest, "invalid amount, destination or reference")
		return
	}
	transferID, err := s.transfer(r.Context(), auth.UserID(r.Context()), fromID, req)
	if err != nil {
		s.fail(w, r, err)
		return
	}
	writeJSON(w, http.StatusCreated, map[string]any{"transfer_id": transferID})
}

// transfer moves money between two wallets in one database transaction and
// returns the id of the transfer. Replays of a reference are rejected by the
// unique index on (from_wallet_id, reference).
func (s *Server) transfer(ctx context.Context, userID string, fromID int64, req transferRequest) (int64, error) {
	tx, err := s.db.BeginTx(ctx, nil)
	if err != nil {
		return 0, err
	}
	defer tx.Rollback()

	var from Wallet
	var toCurrency string
	err = tx.QueryRowContext(ctx,
		`SELECT f.owner_id, f.currency, f.balance_cents, f.frozen, t.currency
		   FROM wallets f JOIN wallets t ON t.id = $2
		  WHERE f.id = $1`, fromID, req.ToWalletID,
	).Scan(&from.OwnerID, &from.Currency, &from.BalanceCents, &from.Frozen, &toCurrency)
	if err != nil {
		return 0, err
	}
	switch {
	case from.OwnerID != userID:
		return 0, errNotFound
	case from.Frozen:
		return 0, errFrozen
	case from.Currency != toCurrency:
		return 0, errCurrencyMismatch
	case from.BalanceCents < req.AmountCents:
		return 0, errInsufficientFunds
	}

	var transferID int64
	err = tx.QueryRowContext(ctx,
		`INSERT INTO transfers (from_wallet_id, to_wallet_id, amount_cents, reference)
		 VALUES ($1, $2, $3, $4)
		 ON CONFLICT (from_wallet_id, reference) DO NOTHING
		 RETURNING id`, fromID, req.ToWalletID, req.AmountCents, req.Reference,
	).Scan(&transferID)
	if errors.Is(err, sql.ErrNoRows) {
		return 0, errDuplicate
	}
	if err != nil {
		return 0, err
	}

	// Update in id order so that two opposite transfers cannot deadlock.
	legs := []struct{ walletID, delta int64 }{
		{fromID, -req.AmountCents},
		{req.ToWalletID, req.AmountCents},
	}
	if legs[1].walletID < legs[0].walletID {
		legs[0], legs[1] = legs[1], legs[0]
	}
	for _, leg := range legs {
		if _, err := tx.ExecContext(ctx,
			`UPDATE wallets SET balance_cents = balance_cents + $1 WHERE id = $2`,
			leg.delta, leg.walletID); err != nil {
			return 0, err
		}
		if _, err := tx.ExecContext(ctx,
			`INSERT INTO ledger_entries (wallet_id, amount_cents, reference) VALUES ($1, $2, $3)`,
			leg.walletID, leg.delta, req.Reference); err != nil {
			return 0, err
		}
	}
	tx.Commit()
	return transferID, nil
}

// walletID parses the path parameter and answers 400 itself when it is invalid.
func walletID(w http.ResponseWriter, r *http.Request) (int64, bool) {
	id, err := strconv.ParseInt(r.PathValue("id"), 10, 64)
	if err != nil || id <= 0 {
		writeError(w, http.StatusBadRequest, "invalid wallet id")
		return 0, false
	}
	return id, true
}

// fail maps domain errors to a status code; anything else is logged as a 500.
func (s *Server) fail(w http.ResponseWriter, r *http.Request, err error) {
	switch {
	case errors.Is(err, errNotFound), errors.Is(err, sql.ErrNoRows):
		writeError(w, http.StatusNotFound, errNotFound.Error())
	case errors.Is(err, errFrozen), errors.Is(err, errDuplicate):
		writeError(w, http.StatusConflict, err.Error())
	case errors.Is(err, errInsufficientFunds), errors.Is(err, errCurrencyMismatch):
		writeError(w, http.StatusUnprocessableEntity, err.Error())
	default:
		s.log.Error("wallet request failed", "path", r.URL.Path, "error", err)
		writeError(w, http.StatusInternalServerError, "internal error")
	}
}

func writeError(w http.ResponseWriter, status int, message string) {
	writeJSON(w, status, map[string]string{"error": message})
}

func writeJSON(w http.ResponseWriter, status int, body any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(body)
}
