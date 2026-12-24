package uploads

import (
	"context"
	"database/sql"
	"errors"
	"time"
)

// ErrNotFound is returned for uploads that do not exist or that belong to
// another user.
var ErrNotFound = errors.New("upload not found")

// Upload is the metadata of a stored file.
type Upload struct {
	ID          string    `json:"id"`
	OwnerID     string    `json:"-"`
	Filename    string    `json:"filename"`
	ContentType string    `json:"content_type"`
	SizeBytes   int64     `json:"size_bytes"`
	SHA256      string    `json:"sha256"`
	CreatedAt   time.Time `json:"created_at"`
}

// SQLStore keeps the metadata in PostgreSQL.
type SQLStore struct {
	db *sql.DB
}

// NewSQLStore returns a store on top of db.
func NewSQLStore(db *sql.DB) *SQLStore {
	return &SQLStore{db: db}
}

// Insert adds the metadata of a new upload.
func (s *SQLStore) Insert(ctx context.Context, u Upload) error {
	_, err := s.db.ExecContext(ctx,
		`INSERT INTO uploads (id, owner_id, filename, content_type, size_bytes, sha256, created_at)
		 VALUES ($1, $2, $3, $4, $5, $6, $7)`,
		u.ID, u.OwnerID, u.Filename, u.ContentType, u.SizeBytes, u.SHA256, u.CreatedAt)
	return err
}

// Get returns one upload of the owner.
func (s *SQLStore) Get(ctx context.Context, id, ownerID string) (Upload, error) {
	u := Upload{ID: id, OwnerID: ownerID}
	err := s.db.QueryRowContext(ctx,
		`SELECT filename, content_type, size_bytes, sha256, created_at
		   FROM uploads WHERE id = $1 AND owner_id = $2`, id, ownerID,
	).Scan(&u.Filename, &u.ContentType, &u.SizeBytes, &u.SHA256, &u.CreatedAt)
	if errors.Is(err, sql.ErrNoRows) {
		return Upload{}, ErrNotFound
	}
	return u, err
}

// Delete removes the metadata of one upload of the owner.
func (s *SQLStore) Delete(ctx context.Context, id, ownerID string) error {
	res, err := s.db.ExecContext(ctx,
		`DELETE FROM uploads WHERE id = $1 AND owner_id = $2`, id, ownerID)
	if err != nil {
		return err
	}
	n, err := res.RowsAffected()
	if err == nil && n == 0 {
		return ErrNotFound
	}
	return err
}
