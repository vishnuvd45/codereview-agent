package gateway

import (
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"log/slog"
	"net/http"
)

const maxAdminBody = 16 << 10

type contextKey struct{}

// KeyID returns the id of the API key that Middleware accepted for this request.
func KeyID(ctx context.Context) string {
	id, _ := ctx.Value(contextKey{}).(string)
	return id
}

// hashSecret is a plain SHA-256: secrets are 256 random bits, so they need no slow hash.
func hashSecret(secret string) string {
	sum := sha256.Sum256([]byte(secret))
	return hex.EncodeToString(sum[:])
}

type usageLine struct {
	KeyID    string `json:"key_id"`
	Name     string `json:"name"`
	Requests int64  `json:"requests"`
}

func randomHex(size int) (string, error) {
	buf := make([]byte, size)
	if _, err := rand.Read(buf); err != nil {
		return "", err
	}
	return hex.EncodeToString(buf), nil
}

// readJSON decodes the body into dst. When it returns false it has already answered.
func readJSON(w http.ResponseWriter, r *http.Request, dst any) bool {
	decoder := json.NewDecoder(http.MaxBytesReader(w, r.Body, maxAdminBody))
	if err := decoder.Decode(dst); err != nil {
		writeError(w, http.StatusBadRequest, "body must be valid JSON")
		return false
	}
	return true
}

func writeJSON(w http.ResponseWriter, status int, body any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	if err := json.NewEncoder(w).Encode(body); err != nil {
		slog.Warn("write response", "err", err)
	}
}

func writeError(w http.ResponseWriter, status int, message string) {
	writeJSON(w, status, map[string]string{"error": message})
}

func serverError(w http.ResponseWriter, action string, err error) {
	slog.Error("admin request failed", "action", action, "err", err)
	writeError(w, http.StatusInternalServerError, "internal error")
}
