package gateway

import (
	"context"
	"errors"
	"time"
)

// ErrNotFound is returned by a Store when no live key matches.
var ErrNotFound = errors.New("api key not found")

// Key is an API key as it is stored. The secret itself is never kept, only its hash.
type Key struct {
	ID             string    `json:"id"`
	Name           string    `json:"name"`
	Hash           string    `json:"-"`
	LimitPerMinute int       `json:"limit_per_minute"`
	CreatedAt      time.Time `json:"created_at"`
}

// UsageKey identifies one counter: one API key on one UTC day.
type UsageKey struct {
	Day   string
	KeyID string
}

// Store persists keys and daily usage. Revoked keys are invisible to FindByHash and
// SetLimit. The Postgres implementation lives in internal/postgres.
type Store interface {
	Insert(ctx context.Context, key Key) error
	FindByHash(ctx context.Context, hash string) (Key, error)
	// SetLimit writes the limit as given and returns the updated key.
	SetLimit(ctx context.Context, id string, perMinute int) (Key, error)
	// Revoke marks the key with this id as revoked.
	Revoke(ctx context.Context, id string) error
	// ListKeys returns all keys, revoked ones included.
	ListKeys(ctx context.Context) ([]Key, error)
	// AddUsage adds the counts to the stored daily totals, all or nothing.
	AddUsage(ctx context.Context, counts map[UsageKey]int64) error
	// UsageBetween sums the stored totals per key id. Both days are included.
	UsageBetween(ctx context.Context, from, to string) (map[string]int64, error)
}
