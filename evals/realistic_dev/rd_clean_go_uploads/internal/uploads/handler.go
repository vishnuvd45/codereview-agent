// Package uploads stores documents and pictures of customers on disk and serves
// them back to their owner.
//
// Files are kept in one flat directory under a random name; the name chosen by
// the customer only exists in the metadata. Request rates and the storage quota
// per customer are enforced by the gateway in front of this service.
package uploads

import (
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"mime"
	"net/http"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"sync"
	"time"
	"unicode"

	"github.com/acme/documents/internal/auth"
)

const (
	maxFileBytes     = 20 << 20
	maxOverheadBytes = 64 << 10 // multipart headers and small extra fields
	maxNameRunes     = 120
	maxActivePerUser = 3

	transferTimeout = 5 * time.Minute
	dbTimeout       = 5 * time.Second

	tempPrefix    = "incoming-"
	tempMaxAge    = time.Hour // well above transferTimeout
	sweepInterval = 15 * time.Minute
)

var (
	errTooLarge = errors.New("file is larger than 20 MiB")
	errEmpty    = errors.New("file is empty")
	errType     = errors.New("only PDF, PNG and JPEG files are accepted")
	errForm     = errors.New(`expected a multipart form with a "file" field`)

	idPattern = regexp.MustCompile(`^[A-Z2-7]{26}$`) // the format of rand.Text

	allowedTypes = map[string]bool{
		"application/pdf": true,
		"image/png":       true,
		"image/jpeg":      true,
	}
)

// Store keeps the metadata. All lookups are restricted to the owner.
type Store interface {
	Insert(ctx context.Context, u Upload) error
	Get(ctx context.Context, id, ownerID string) (Upload, error)
	Delete(ctx context.Context, id, ownerID string) error
}

// Service implements the upload endpoints.
type Service struct {
	dir   string
	store Store
	log   *slog.Logger

	mu     sync.Mutex
	active map[string]int // running uploads by user id
}

// NewService creates the storage directory if necessary.
func NewService(dir string, store Store, log *slog.Logger) (*Service, error) {
	if err := os.MkdirAll(dir, 0o750); err != nil {
		return nil, fmt.Errorf("create upload directory: %w", err)
	}
	return &Service{dir: dir, store: store, log: log, active: make(map[string]int)}, nil
}

// Routes returns the endpoints. The caller mounts them behind auth.Require.
func (s *Service) Routes() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("POST /uploads", s.handleCreate)
	mux.HandleFunc("GET /uploads/{id}", s.handleDownload)
	mux.HandleFunc("DELETE /uploads/{id}", s.handleDelete)
	return mux
}

// RunSweeper removes temporary files that a crash left behind. It returns when
// ctx is cancelled.
func (s *Service) RunSweeper(ctx context.Context) {
	ticker := time.NewTicker(sweepInterval)
	defer ticker.Stop()
	for {
		s.sweep(time.Now().Add(-tempMaxAge))
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
		}
	}
}

func (s *Service) sweep(olderThan time.Time) {
	entries, err := os.ReadDir(s.dir)
	if err != nil {
		s.log.Error("sweep failed", "error", err)
		return
	}
	for _, entry := range entries {
		if !strings.HasPrefix(entry.Name(), tempPrefix) {
			continue
		}
		info, err := entry.Info()
		if err != nil || info.ModTime().After(olderThan) {
			continue // finished in the meantime, or still being written
		}
		if err := os.Remove(filepath.Join(s.dir, entry.Name())); err != nil && !errors.Is(err, os.ErrNotExist) {
			s.log.Warn("cannot remove temporary file", "name", entry.Name(), "error", err)
		}
	}
}

// acquire reserves an upload slot for the user. Every successful call has to be
// paired with release.
func (s *Service) acquire(userID string) bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.active[userID] >= maxActivePerUser {
		return false
	}
	s.active[userID]++
	return true
}

func (s *Service) release(userID string) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.active[userID]--
	if s.active[userID] == 0 {
		delete(s.active, userID)
	}
}

func (s *Service) handleCreate(w http.ResponseWriter, r *http.Request) {
	userID := auth.UserID(r.Context())
	if !s.acquire(userID) {
		writeError(w, http.StatusTooManyRequests, "too many uploads at the same time")
		return
	}
	defer s.release(userID)

	if err := extendDeadlines(w); err != nil {
		s.fail(w, r, err)
		return
	}
	r.Body = http.MaxBytesReader(w, r.Body, maxFileBytes+maxOverheadBytes)
	reader, err := r.MultipartReader()
	if err != nil {
		s.fail(w, r, fmt.Errorf("%w: %w", errForm, err))
		return
	}
	part, err := reader.NextPart()
	for err == nil && part.FormName() != "file" {
		part, err = reader.NextPart()
	}
	if err != nil {
		s.fail(w, r, fmt.Errorf("%w: %w", errForm, err))
		return
	}

	upload := Upload{
		ID:        rand.Text(),
		OwnerID:   userID,
		Filename:  displayName(part.FileName()),
		CreatedAt: time.Now().UTC(),
	}
	if err := s.save(part, &upload); err != nil {
		s.fail(w, r, err)
		return
	}
	ctx, cancel := context.WithTimeout(r.Context(), dbTimeout)
	defer cancel()
	if err := s.store.Insert(ctx, upload); err != nil {
		s.discard(r.Context(), upload)
		s.fail(w, r, err)
		return
	}
	writeJSON(w, http.StatusCreated, upload)
}

// save writes the content to a temporary file and moves it to its final name
// once it is complete and accepted. It fills in the size, type and checksum.
func (s *Service) save(src io.Reader, upload *Upload) (err error) {
	tmp, err := os.CreateTemp(s.dir, tempPrefix+"*")
	if err != nil {
		return err
	}
	defer func() {
		if err != nil {
			tmp.Close()
			os.Remove(tmp.Name())
		}
	}()

	// Reading one byte more than allowed tells a full file from a cut one.
	hash := sha256.New()
	size, err := io.Copy(io.MultiWriter(tmp, hash), io.LimitReader(src, maxFileBytes+1))
	if err != nil {
		return err
	}
	if size > maxFileBytes {
		return errTooLarge
	}
	if size == 0 {
		return errEmpty
	}

	// The type is taken from the content, not from the header of the client.
	head := make([]byte, 512)
	n, err := tmp.ReadAt(head, 0)
	if err != nil && !errors.Is(err, io.EOF) {
		return err
	}
	contentType := http.DetectContentType(head[:n])
	if !allowedTypes[contentType] {
		return errType
	}

	if err := tmp.Sync(); err != nil {
		return err
	}
	if err := tmp.Close(); err != nil {
		return err
	}
	if err := os.Rename(tmp.Name(), s.path(upload.ID)); err != nil {
		return err
	}
	upload.SizeBytes = size
	upload.ContentType = contentType
	upload.SHA256 = hex.EncodeToString(hash.Sum(nil))
	return nil
}

// discard undoes an upload whose metadata could not be stored. The insert may
// have been committed although it reported an error, so the row goes first and
// the file stays if that is not possible. It also runs when the client is gone.
func (s *Service) discard(ctx context.Context, upload Upload) {
	ctx, cancel := context.WithTimeout(context.WithoutCancel(ctx), dbTimeout)
	defer cancel()
	err := s.store.Delete(ctx, upload.ID, upload.OwnerID)
	if err == nil || errors.Is(err, ErrNotFound) {
		err = os.Remove(s.path(upload.ID))
	}
	if err != nil {
		s.log.Error("cannot discard upload", "id", upload.ID, "error", err)
	}
}

func (s *Service) handleDownload(w http.ResponseWriter, r *http.Request) {
	id := r.PathValue("id")
	if !idPattern.MatchString(id) {
		s.fail(w, r, ErrNotFound)
		return
	}
	ctx, cancel := context.WithTimeout(r.Context(), dbTimeout)
	defer cancel()
	upload, err := s.store.Get(ctx, id, auth.UserID(r.Context()))
	if err != nil {
		s.fail(w, r, err)
		return
	}
	file, err := os.Open(s.path(upload.ID))
	if err != nil {
		s.fail(w, r, err)
		return
	}
	defer file.Close()
	if err := extendDeadlines(w); err != nil {
		s.fail(w, r, err)
		return
	}

	header := w.Header()
	header.Set("Content-Type", upload.ContentType)
	header.Set("Content-Disposition", mime.FormatMediaType("attachment", map[string]string{"filename": upload.Filename}))
	header.Set("X-Content-Type-Options", "nosniff")
	header.Set("Cache-Control", "private, no-cache")
	header.Set("ETag", `"`+upload.SHA256+`"`)
	http.ServeContent(w, r, "", upload.CreatedAt, file)
}

// handleDelete removes the metadata first: from then on the file is unreachable,
// even if it cannot be removed from disk.
func (s *Service) handleDelete(w http.ResponseWriter, r *http.Request) {
	id := r.PathValue("id")
	if !idPattern.MatchString(id) {
		s.fail(w, r, ErrNotFound)
		return
	}
	ctx, cancel := context.WithTimeout(r.Context(), dbTimeout)
	defer cancel()
	if err := s.store.Delete(ctx, id, auth.UserID(r.Context())); err != nil {
		s.fail(w, r, err)
		return
	}
	if err := os.Remove(s.path(id)); err != nil && !errors.Is(err, os.ErrNotExist) {
		s.log.Error("orphaned file", "id", id, "error", err)
	}
	w.WriteHeader(http.StatusNoContent)
}

// extendDeadlines allows a file transfer to take longer than the server-wide
// timeouts, which are meant for small JSON bodies.
func extendDeadlines(w http.ResponseWriter) error {
	rc := http.NewResponseController(w)
	readUntil := time.Now().Add(transferTimeout)
	// Leave time to answer an upload that used up its whole read deadline.
	return errors.Join(rc.SetReadDeadline(readUntil), rc.SetWriteDeadline(readUntil.Add(3*dbTimeout)))
}

// path returns the location of a stored file. Callers pass generated ids or ids
// that matched idPattern.
func (s *Service) path(id string) string {
	return filepath.Join(s.dir, id)
}

// displayName reduces the file name sent by the client to something that can be
// shown and offered for download.
func displayName(raw string) string {
	name := strings.Map(func(r rune) rune {
		if !unicode.IsPrint(r) || r == '/' || r == '\\' {
			return -1
		}
		return r
	}, strings.ToValidUTF8(raw, ""))
	if runes := []rune(name); len(runes) > maxNameRunes {
		name = string(runes[:maxNameRunes])
	}
	if name = strings.TrimSpace(name); name == "" {
		return "upload"
	}
	return name
}

// fail maps an error to a response. Unknown errors are logged, not shown.
func (s *Service) fail(w http.ResponseWriter, r *http.Request, err error) {
	var tooLarge *http.MaxBytesError
	switch {
	case errors.Is(err, ErrNotFound):
		writeError(w, http.StatusNotFound, "upload not found")
	case errors.As(err, &tooLarge), errors.Is(err, errTooLarge):
		writeError(w, http.StatusRequestEntityTooLarge, errTooLarge.Error())
	case errors.Is(err, errType):
		writeError(w, http.StatusUnsupportedMediaType, err.Error())
	case errors.Is(err, errForm):
		writeError(w, http.StatusBadRequest, errForm.Error())
	case errors.Is(err, errEmpty), errors.Is(err, io.ErrUnexpectedEOF):
		writeError(w, http.StatusBadRequest, "file is empty or incomplete")
	default:
		s.log.Error("upload request failed", "method", r.Method, "path", r.URL.Path, "error", err)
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
