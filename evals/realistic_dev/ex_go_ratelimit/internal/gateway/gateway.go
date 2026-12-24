// Package gateway authenticates API clients, applies their per-minute quota and gives
// operators a small admin API for keys, limits and usage.
//
// The gateway runs as a single instance, so quotas and the key cache live in memory.
package gateway

import (
	"context"
	"crypto/sha256"
	"crypto/subtle"
	"errors"
	"log/slog"
	"net/http"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"
)

const (
	keyCacheTTL    = 15 * time.Minute
	windowLength   = time.Minute
	dayLayout      = "2006-01-02"
	maxReportDays  = 92
	maxLimit       = 100_000
	flushTimeout   = 10 * time.Second
	minAdminSecret = 24
)

type cachedKey struct {
	key       Key
	expiresAt time.Time
}

type window struct {
	count   int
	resetAt time.Time
}

// Gateway holds the shared state of the middleware and the admin handlers.
type Gateway struct {
	store     Store
	adminHash [sha256.Size]byte
	now       func() time.Time

	cacheMu  sync.RWMutex
	cache    map[string]cachedKey // by key hash
	cacheGen uint64               // grows with every admin change

	windowMu sync.Mutex
	windows  map[string]*window // by key id

	usage usageTracker
}

// New returns a Gateway. The admin secret protects every route of AdminRoutes.
func New(store Store, adminSecret string) (*Gateway, error) {
	if len(adminSecret) < minAdminSecret {
		return nil, errors.New("gateway: admin secret is too short")
	}
	return &Gateway{
		store:     store,
		adminHash: sha256.Sum256([]byte(adminSecret)),
		now:       time.Now,
		cache:     make(map[string]cachedKey),
		windows:   make(map[string]*window),
		usage:     usageTracker{pending: make(map[UsageKey]int64)},
	}, nil
}

// lookup resolves a secret to its key, from the cache when possible.
func (g *Gateway) lookup(ctx context.Context, secret string) (Key, error) {
	hash := hashSecret(secret)

	g.cacheMu.RLock()
	entry, ok := g.cache[hash]
	gen := g.cacheGen
	g.cacheMu.RUnlock()
	if ok && g.now().Before(entry.expiresAt) {
		return entry.key, nil
	}

	key, err := g.store.FindByHash(ctx, hash)
	if err != nil {
		// Misses are not cached, so random secrets cannot grow the map.
		return Key{}, err
	}
	g.cacheMu.Lock()
	// Skip the write when an admin change overtook the read above.
	if g.cacheGen == gen {
		g.cache[hash] = cachedKey{key: key, expiresAt: g.now().Add(keyCacheTTL)}
	}
	g.cacheMu.Unlock()
	return key, nil
}

// allow counts one request against the key's window. It returns the requests left, the
// end of the window, and whether this request fits.
func (g *Gateway) allow(key Key) (int, time.Time, bool) {
	g.windowMu.Lock()
	defer g.windowMu.Unlock()

	now := g.now()
	w, ok := g.windows[key.ID]
	if !ok {
		w = &window{resetAt: now.Add(windowLength)}
		g.windows[key.ID] = w
	}
	if !now.Before(w.resetAt) {
		w.count = 0
	}
	if w.count >= key.LimitPerMinute {
		return 0, w.resetAt, false
	}
	w.count++
	return key.LimitPerMinute - w.count, w.resetAt, true
}

// Middleware lets a request through when it carries a live key with quota left.
func (g *Gateway) Middleware(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		secret := r.Header.Get("X-Api-Key")
		if secret == "" {
			writeError(w, http.StatusUnauthorized, "missing API key")
			return
		}
		key, err := g.lookup(r.Context(), secret)
		if errors.Is(err, ErrNotFound) {
			writeError(w, http.StatusUnauthorized, "invalid API key")
			return
		}
		if err != nil {
			slog.Error("api key lookup failed", "err", err)
			writeError(w, http.StatusServiceUnavailable, "try again later")
			return
		}

		remaining, resetAt, ok := g.allow(key)
		w.Header().Set("X-RateLimit-Limit", strconv.Itoa(key.LimitPerMinute))
		w.Header().Set("X-RateLimit-Remaining", strconv.Itoa(remaining))
		w.Header().Set("X-RateLimit-Reset", strconv.FormatInt(resetAt.Unix(), 10))
		if !ok {
			wait := int(resetAt.Sub(g.now()).Seconds()) + 1
			w.Header().Set("Retry-After", strconv.Itoa(wait))
			writeError(w, http.StatusTooManyRequests, "quota exceeded")
			return
		}

		g.usage.add(UsageKey{Day: g.now().UTC().Format(dayLayout), KeyID: key.ID})
		next.ServeHTTP(w, r.WithContext(context.WithValue(r.Context(), contextKey{}, key.ID)))
	})
}

// usageTracker collects counts between two flushes to the store.
type usageTracker struct {
	mu      sync.Mutex
	pending map[UsageKey]int64
}

func (u *usageTracker) add(key UsageKey) {
	u.mu.Lock()
	defer u.mu.Unlock()
	u.pending[key]++
}

// take hands the collected counts to the caller and starts over with an empty map.
func (u *usageTracker) take() map[UsageKey]int64 {
	u.mu.Lock()
	defer u.mu.Unlock()
	counts := u.pending
	u.pending = make(map[UsageKey]int64)
	return counts
}

// putBack returns counts that could not be stored.
func (u *usageTracker) putBack(counts map[UsageKey]int64) {
	u.mu.Lock()
	defer u.mu.Unlock()
	for key, n := range counts {
		u.pending[key] += n
	}
}

// snapshot returns the counts that are not in the store yet.
func (u *usageTracker) snapshot() map[UsageKey]int64 {
	u.mu.Lock()
	defer u.mu.Unlock()
	return u.pending
}

// RunFlusher writes usage to the store at every interval, and once more when ctx ends.
func (g *Gateway) RunFlusher(ctx context.Context, interval time.Duration) {
	ticker := time.NewTicker(interval)
	defer ticker.Stop()
	for {
		select {
		case <-ticker.C:
			g.flush()
		case <-ctx.Done():
			g.flush()
			return
		}
	}
}

func (g *Gateway) flush() {
	counts := g.usage.take()
	if len(counts) == 0 {
		return
	}
	// Not derived from the caller's context: the last flush runs after it was cancelled.
	ctx, cancel := context.WithTimeout(context.Background(), flushTimeout)
	defer cancel()
	if err := g.store.AddUsage(ctx, counts); err != nil {
		slog.Error("usage flush failed, keeping the counts", "err", err)
		g.usage.putBack(counts)
	}
}

// AdminRoutes returns the operator API.
func (g *Gateway) AdminRoutes() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("POST /admin/keys", g.createKey)
	mux.HandleFunc("PUT /admin/keys/{id}/limit", g.updateLimit)
	mux.HandleFunc("DELETE /admin/keys/{id}", g.revokeKey)
	mux.HandleFunc("GET /admin/usage", g.usageReport)
	return g.requireAdmin(mux)
}

func (g *Gateway) requireAdmin(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		token, _ := strings.CutPrefix(r.Header.Get("Authorization"), "Bearer ")
		sum := sha256.Sum256([]byte(token))
		if subtle.ConstantTimeCompare(sum[:], g.adminHash[:]) != 1 {
			writeError(w, http.StatusUnauthorized, "admin token required")
			return
		}
		next.ServeHTTP(w, r)
	})
}

// createKey answers with the secret. It is shown once and cannot be read again.
func (g *Gateway) createKey(w http.ResponseWriter, r *http.Request) {
	var in struct {
		Name           string `json:"name"`
		LimitPerMinute int    `json:"limit_per_minute"`
	}
	if !readJSON(w, r, &in) {
		return
	}
	in.Name = strings.TrimSpace(in.Name)
	if in.Name == "" || in.LimitPerMinute < 1 || in.LimitPerMinute > maxLimit {
		writeError(w, http.StatusBadRequest, "name and a limit from 1 to 100000 are required")
		return
	}

	secret, err := randomHex(32)
	if err != nil {
		serverError(w, "generate secret", err)
		return
	}
	id, err := randomHex(8)
	if err != nil {
		serverError(w, "generate id", err)
		return
	}
	key := Key{
		ID:             id,
		Name:           in.Name,
		Hash:           hashSecret(secret),
		LimitPerMinute: in.LimitPerMinute,
		CreatedAt:      g.now().UTC(),
	}
	if err := g.store.Insert(r.Context(), key); err != nil {
		serverError(w, "insert key", err)
		return
	}
	writeJSON(w, http.StatusCreated, map[string]any{"key": key, "secret": secret})
}

// updateLimit changes the quota. It applies from the next request on.
func (g *Gateway) updateLimit(w http.ResponseWriter, r *http.Request) {
	var in struct {
		LimitPerMinute int `json:"limit_per_minute"`
	}
	if !readJSON(w, r, &in) {
		return
	}
	if in.LimitPerMinute < 1 || in.LimitPerMinute > maxLimit {
		writeError(w, http.StatusBadRequest, "limit must be from 1 to 100000")
	}

	key, err := g.store.SetLimit(r.Context(), r.PathValue("id"), in.LimitPerMinute)
	if errors.Is(err, ErrNotFound) {
		writeError(w, http.StatusNotFound, "key not found")
		return
	}
	if err != nil {
		serverError(w, "update limit", err)
		return
	}

	g.cacheMu.Lock()
	delete(g.cache, key.Hash)
	g.cacheGen++
	g.cacheMu.Unlock()
	writeJSON(w, http.StatusOK, key)
}

// revokeKey turns a key off for good, for example after it leaked.
func (g *Gateway) revokeKey(w http.ResponseWriter, r *http.Request) {
	id := r.PathValue("id")
	err := g.store.Revoke(r.Context(), id)
	if errors.Is(err, ErrNotFound) {
		writeError(w, http.StatusNotFound, "key not found")
		return
	}
	if err != nil {
		serverError(w, "revoke key", err)
		return
	}

	g.cacheMu.Lock()
	delete(g.cache, id)
	g.cacheGen++
	g.cacheMu.Unlock()

	g.windowMu.Lock()
	delete(g.windows, id)
	g.windowMu.Unlock()
	w.WriteHeader(http.StatusNoContent)
}

// usageReport lists the requests per key for a range of UTC days, busiest key first.
// Counts that move to the store during the request may be missing until the next call.
func (g *Gateway) usageReport(w http.ResponseWriter, r *http.Request) {
	from, errFrom := time.Parse(dayLayout, r.URL.Query().Get("from"))
	to, errTo := time.Parse(dayLayout, r.URL.Query().Get("to"))
	if errFrom != nil || errTo != nil || to.Before(from) || to.Sub(from) >= maxReportDays*24*time.Hour {
		writeError(w, http.StatusBadRequest, "from and to must be days at most 92 days apart")
		return
	}
	firstDay, lastDay := from.Format(dayLayout), to.Format(dayLayout)

	keys, err := g.store.ListKeys(r.Context())
	if err != nil {
		serverError(w, "list keys", err)
		return
	}
	totals, err := g.store.UsageBetween(r.Context(), firstDay, lastDay)
	if err != nil {
		serverError(w, "read usage", err)
		return
	}

	lines := make([]usageLine, 0, len(keys))
	pending := make(map[string]int64)
	for key, n := range g.usage.snapshot() {
		// ISO days sort like dates.
		if key.Day >= firstDay && key.Day <= lastDay {
			pending[key.KeyID] += n
		}
	}
	for _, key := range keys {
		requests := totals[key.ID] + pending[key.ID]
		lines = append(lines, usageLine{KeyID: key.ID, Name: key.Name, Requests: requests})
	}
	sort.SliceStable(lines, func(i, j int) bool { return lines[i].Requests > lines[j].Requests })
	writeJSON(w, http.StatusOK, map[string]any{"from": firstDay, "to": lastDay, "keys": lines})
}
