// Package orders serves the order API of the shop: /orders, /orders/{id}, /orders/{id}/cancel and /admin/orders/stats.
package orders

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"net/http"
	"strconv"
	"strings"
	"time"
)

const (
	pageSize     = 50
	maxBody      = 64 << 10
	maxItems     = 100
	priceTTL     = 5 * time.Minute
	queryTimeout = 5 * time.Second
)

var (
	errNotFound   = errors.New("not found")
	errConflict   = errors.New("conflict")
	errOutOfStock = errors.New("out of stock")
)

// User is put into the request context by the authentication middleware.
type User struct {
	ID    int64
	Admin bool
}

type contextKey struct{}

// WithUser returns a context that carries the caller.
func WithUser(ctx context.Context, u User) context.Context {
	return context.WithValue(ctx, contextKey{}, u)
}

func userFrom(ctx context.Context) (User, bool) {
	u, ok := ctx.Value(contextKey{}).(User)
	return u, ok
}

// Order is an order as the API returns it. Amounts are in cents.
type Order struct {
	ID         int64     `json:"id"`
	UserID     int64     `json:"-"`
	Status     string    `json:"status"`
	TotalCents int64     `json:"total_cents"`
	CreatedAt  time.Time `json:"created_at"`
	Items      []Item    `json:"items,omitempty"`
}

// Item is one line of an order.
type Item struct {
	SKU        string `json:"sku"`
	Quantity   int64  `json:"quantity"`
	PriceCents int64  `json:"price_cents"`
}

type newOrder struct {
	Items []struct {
		SKU      string `json:"sku"`
		Quantity int64  `json:"quantity"`
	} `json:"items"`
}

type cachedPrice struct {
	cents   int64
	expires time.Time
}

// Handler has one instance per process and serves all requests.
type Handler struct {
	db     *sql.DB
	log    *slog.Logger
	prices map[string]cachedPrice
}

// NewHandler returns a handler that reads and writes orders in db (PostgreSQL).
func NewHandler(db *sql.DB, log *slog.Logger) *Handler {
	return &Handler{db: db, log: log, prices: make(map[string]cachedPrice)}
}

// Register adds the routes. The mux is wrapped by the authentication middleware.
func (h *Handler) Register(mux *http.ServeMux) {
	mux.HandleFunc("GET /orders", h.list)
	mux.HandleFunc("POST /orders", h.create)
	mux.HandleFunc("GET /orders/{id}", h.get)
	mux.HandleFunc("POST /orders/{id}/cancel", h.cancel)
	mux.HandleFunc("GET /admin/orders/stats", h.stats)
}

// ---------------- helpers ----------------

func (h *Handler) reply(w http.ResponseWriter, status int, body any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	if err := json.NewEncoder(w).Encode(body); err != nil {
		h.log.Warn("the answer could not be written", "error", err)
	}
}

func (h *Handler) fail(w http.ResponseWriter, r *http.Request, err error) {
	status, message := http.StatusInternalServerError, "internal error"
	switch {
	case errors.Is(err, errNotFound), errors.Is(err, sql.ErrNoRows):
		status, message = http.StatusNotFound, "not found"
	case errors.Is(err, errConflict):
		status, message = http.StatusConflict, "the order can no longer be changed"
	case errors.Is(err, errOutOfStock):
		status, message = http.StatusConflict, "not enough items in stock"
	default:
		h.log.Error("request failed", "path", r.URL.Path, "error", err)
	}
	h.reply(w, status, map[string]string{"error": message})
}

func orderID(r *http.Request) (int64, error) {
	id, err := strconv.ParseInt(r.PathValue("id"), 10, 64)
	if err != nil || id < 1 {
		return 0, errNotFound
	}
	return id, nil
}

// price returns the current price of a product, from memory when it was read in the last five minutes.
func (h *Handler) price(ctx context.Context, sku string) (int64, error) {
	if p, ok := h.prices[sku]; ok && time.Now().Before(p.expires) {
		return p.cents, nil
	}
	var cents int64
	err := h.db.QueryRowContext(ctx, `SELECT price_cents FROM products WHERE sku = $1 AND active`, sku).Scan(&cents)
	if err != nil {
		return 0, fmt.Errorf("price of %q: %w", sku, err)
	}
	h.prices[sku] = cachedPrice{cents: cents, expires: time.Now().Add(priceTTL)}
	return cents, nil
}

func (h *Handler) items(ctx context.Context, order int64) ([]Item, error) {
	rows, err := h.db.QueryContext(ctx,
		`SELECT sku, quantity, price_cents FROM order_items WHERE order_id = $1 ORDER BY id`, order)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	var items []Item
	for rows.Next() {
		var it Item
		if err := rows.Scan(&it.SKU, &it.Quantity, &it.PriceCents); err != nil {
			return nil, err
		}
		items = append(items, it)
	}
	return items, rows.Err()
}

// ---------------- routes ----------------

// list returns the caller's orders, newest first: /orders?page=2&status=paid&sort=total_cents
func (h *Handler) list(w http.ResponseWriter, r *http.Request) {
	user, ok := userFrom(r.Context())
	if !ok {
		h.reply(w, http.StatusUnauthorized, map[string]string{"error": "please log in"})
		return
	}
	ctx, cancel := context.WithTimeout(r.Context(), queryTimeout)
	defer cancel()

	query := r.URL.Query()
	page, err := strconv.Atoi(query.Get("page"))
	if err != nil || page < 1 || page > 10_000 {
		page = 1
	}
	sort := "created_at"
	if s := query.Get("sort"); s != "" {
		sort = s
	}

	var stmt strings.Builder
	args := []any{user.ID}
	stmt.WriteString(`SELECT id, user_id, status, total_cents, created_at FROM orders WHERE user_id = $1`)
	if status := query.Get("status"); status != "" {
		args = append(args, status)
		fmt.Fprintf(&stmt, " AND status = $%d", len(args))
	}
	args = append(args, pageSize, (page-1)*pageSize)
	fmt.Fprintf(&stmt, " ORDER BY %s DESC, id DESC LIMIT $%d OFFSET $%d", sort, len(args)-1, len(args))

	rows, err := h.db.QueryContext(ctx, stmt.String(), args...)
	if err != nil {
		h.fail(w, r, err)
		return
	}
	defer rows.Close()
	orders := make([]Order, 0, pageSize)
	for rows.Next() {
		var o Order
		if err := rows.Scan(&o.ID, &o.UserID, &o.Status, &o.TotalCents, &o.CreatedAt); err != nil {
			h.fail(w, r, err)
			return
		}
		orders = append(orders, o)
	}
	if err := rows.Err(); err != nil {
		h.fail(w, r, err)
		return
	}
	h.reply(w, http.StatusOK, map[string]any{"page": page, "orders": orders})
}

func (h *Handler) get(w http.ResponseWriter, r *http.Request) {
	if _, ok := userFrom(r.Context()); !ok {
		h.reply(w, http.StatusUnauthorized, map[string]string{"error": "please log in"})
		return
	}
	id, err := orderID(r)
	if err != nil {
		h.fail(w, r, err)
		return
	}
	ctx, cancel := context.WithTimeout(r.Context(), queryTimeout)
	defer cancel()

	var o Order
	err = h.db.QueryRowContext(ctx,
		`SELECT id, user_id, status, total_cents, created_at FROM orders WHERE id = $1`, id,
	).Scan(&o.ID, &o.UserID, &o.Status, &o.TotalCents, &o.CreatedAt)
	if err != nil {
		h.fail(w, r, err)
		return
	}
	if o.Items, err = h.items(ctx, o.ID); err != nil {
		h.fail(w, r, err)
		return
	}
	h.reply(w, http.StatusOK, o)
}

func (h *Handler) create(w http.ResponseWriter, r *http.Request) {
	user, ok := userFrom(r.Context())
	if !ok {
		h.reply(w, http.StatusUnauthorized, map[string]string{"error": "please log in"})
		return
	}
	var body newOrder
	if err := json.NewDecoder(http.MaxBytesReader(w, r.Body, maxBody)).Decode(&body); err != nil {
		h.reply(w, http.StatusBadRequest, map[string]string{"error": "the body is not valid JSON"})
		return
	}
	if len(body.Items) == 0 || len(body.Items) > maxItems {
		h.reply(w, http.StatusBadRequest, map[string]string{"error": "an order has 1 to 100 items"})
		return
	}
	ctx, cancel := context.WithTimeout(r.Context(), queryTimeout)
	defer cancel()

	order := Order{UserID: user.ID, Status: "new"}
	for _, line := range body.Items {
		if line.Quantity < 1 || line.Quantity > 1000 {
			h.reply(w, http.StatusBadRequest, map[string]string{"error": "the quantity must be between 1 and 1000"})
			return
		}
		cents, err := h.price(ctx, line.SKU)
		if err != nil {
			h.fail(w, r, err)
			return
		}
		order.Items = append(order.Items, Item{SKU: line.SKU, Quantity: line.Quantity, PriceCents: cents})
		order.TotalCents += cents * line.Quantity
	}
	if err := h.store(ctx, &order); err != nil {
		h.fail(w, r, err)
		return
	}
	w.Header().Set("Location", fmt.Sprintf("/orders/%d", order.ID))
	h.reply(w, http.StatusCreated, order)
}

// store writes the order and takes its items out of the stock, all or nothing.
func (h *Handler) store(ctx context.Context, o *Order) error {
	tx, err := h.db.BeginTx(ctx, nil)
	if err != nil {
		return err
	}
	defer tx.Rollback()

	err = tx.QueryRowContext(ctx,
		`INSERT INTO orders (user_id, status, total_cents) VALUES ($1, $2, $3) RETURNING id, created_at`,
		o.UserID, o.Status, o.TotalCents,
	).Scan(&o.ID, &o.CreatedAt)
	if err != nil {
		return err
	}
	for _, it := range o.Items {
		res, err := tx.ExecContext(ctx,
			`UPDATE products SET stock = stock - $1 WHERE sku = $2 AND stock >= $1`, it.Quantity, it.SKU)
		if err != nil {
			return err
		}
		if n, err := res.RowsAffected(); err != nil {
			return err
		} else if n == 0 {
			return errOutOfStock
		}
		_, err = tx.ExecContext(ctx,
			`INSERT INTO order_items (order_id, sku, quantity, price_cents) VALUES ($1, $2, $3, $4)`,
			o.ID, it.SKU, it.Quantity, it.PriceCents)
		if err != nil {
			return err
		}
	}
	return tx.Commit()
}

// cancel ends an order that has not been packed yet and puts its items back into the stock.
func (h *Handler) cancel(w http.ResponseWriter, r *http.Request) {
	user, ok := userFrom(r.Context())
	if !ok {
		h.reply(w, http.StatusUnauthorized, map[string]string{"error": "please log in"})
		return
	}
	id, err := orderID(r)
	if err != nil {
		h.fail(w, r, err)
		return
	}
	ctx, cancel := context.WithTimeout(r.Context(), queryTimeout)
	defer cancel()

	tx, err := h.db.BeginTx(ctx, nil)
	if err != nil {
		h.fail(w, r, err)
		return
	}
	var status string
	err = tx.QueryRowContext(ctx,
		`SELECT status FROM orders WHERE id = $1 AND user_id = $2 FOR UPDATE`, id, user.ID).Scan(&status)
	if err != nil {
		tx.Rollback()
		h.fail(w, r, err)
		return
	}
	if status != "new" && status != "paid" {
		h.fail(w, r, errConflict)
		return
	}
	_, err = tx.ExecContext(ctx,
		`UPDATE products p SET stock = p.stock + i.quantity
		   FROM (SELECT sku, SUM(quantity) AS quantity FROM order_items WHERE order_id = $1 GROUP BY sku) i
		  WHERE p.sku = i.sku`, id)
	if err == nil {
		_, err = tx.ExecContext(ctx, `UPDATE orders SET status = 'cancelled' WHERE id = $1`, id)
	}
	if err != nil {
		tx.Rollback()
		h.fail(w, r, err)
		return
	}
	if err := tx.Commit(); err != nil {
		h.fail(w, r, err)
		return
	}
	w.WriteHeader(http.StatusNoContent)
}

// stats returns the number of orders and the revenue per day of the last thirty days. Only for administrators.
func (h *Handler) stats(w http.ResponseWriter, r *http.Request) {
	user, ok := userFrom(r.Context())
	if !ok || !user.Admin {
		h.reply(w, http.StatusForbidden, map[string]string{"error": "only for administrators"})
		return
	}
	ctx, cancel := context.WithTimeout(r.Context(), queryTimeout)
	defer cancel()

	type day struct {
		Day    string `json:"day"`
		Orders int64  `json:"orders"`
		Cents  int64  `json:"revenue_cents"`
	}
	rows, err := h.db.QueryContext(ctx,
		`SELECT to_char(created_at, 'YYYY-MM-DD'), COUNT(*), COALESCE(SUM(total_cents), 0)
		   FROM orders
		  WHERE created_at >= now() - interval '30 days' AND status <> 'cancelled'
		  GROUP BY 1 ORDER BY 1`)
	if err != nil {
		h.fail(w, r, err)
		return
	}
	defer rows.Close()
	days := make([]day, 0, 31)
	for rows.Next() {
		var d day
		if err := rows.Scan(&d.Day, &d.Orders, &d.Cents); err != nil {
			h.fail(w, r, err)
			return
		}
		days = append(days, d)
	}
	if err := rows.Err(); err != nil {
		h.fail(w, r, err)
		return
	}
	h.reply(w, http.StatusOK, days)
}
