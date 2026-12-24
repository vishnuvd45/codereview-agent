// Package auth exposes the identity that the gateway middleware attaches to
// every authenticated request.
package auth

import (
	"context"
	"net/http"
)

type ctxKey struct{}

// WithUserID stores the authenticated user in the context.
func WithUserID(ctx context.Context, userID string) context.Context {
	return context.WithValue(ctx, ctxKey{}, userID)
}

// UserID returns the authenticated user. Routes are always mounted behind
// Require, so an empty value never reaches a handler.
func UserID(ctx context.Context) string {
	id, _ := ctx.Value(ctxKey{}).(string)
	return id
}

// Verifier turns the bearer token of a request into a user id.
type Verifier interface {
	Verify(r *http.Request) (string, error)
}

// Require rejects requests without a valid token. It authenticates only;
// deciding whether the user may touch a given resource is up to the handler.
func Require(v Verifier, next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		userID, err := v.Verify(r)
		if err != nil || userID == "" {
			http.Error(w, "unauthorized", http.StatusUnauthorized)
			return
		}
		next.ServeHTTP(w, r.WithContext(WithUserID(r.Context(), userID)))
	})
}
