'use strict';

/**
 * File sharing API, mounted at /api/files (Express 4).
 *
 * Objects live on the shared volume under random storage keys. The name a user
 * sees is only kept in the database. A background worker renders one PNG per
 * page into PREVIEW_ROOT/<file id>/.
 */

const crypto = require('node:crypto');
const fs = require('node:fs/promises');
const path = require('node:path');
const express = require('express');
const multer = require('multer');

const db = require('../lib/db');
const { requireAuth } = require('../middleware/auth');

const DATA_ROOT = path.resolve(process.env.FILES_DATA_ROOT || '/var/lib/filedrop');
const OBJECT_ROOT = path.join(DATA_ROOT, 'objects');
const PREVIEW_ROOT = path.join(DATA_ROOT, 'previews');
const STAGING_ROOT = path.join(DATA_ROOT, 'staging');

const MAX_FILE_BYTES = 200 * 1024 * 1024;
const MAX_NAME_LENGTH = 180;
const DEFAULT_PAGE_SIZE = 50;
const MAX_PAGE_SIZE = 200;
const DEFAULT_SHARE_HOURS = 72;
const MAX_SHARE_HOURS = 24 * 30;

// Words separated by single spaces or dots, followed by an extension.
const DISPLAY_NAME = /^(?:[\w-]+[ .]?)+\.[A-Za-z0-9]{1,8}$/;

const router = express.Router();
const upload = multer({
  dest: STAGING_ROOT,
  limits: { fileSize: MAX_FILE_BYTES, files: 1, fields: 4 },
});

/** Forwards a rejected handler promise to the Express error middleware. */
function asyncHandler(handler) {
  return (req, res, next) => {
    Promise.resolve(handler(req, res, next)).catch(next);
  };
}

function hashToken(token) {
  return crypto.createHash('sha256').update(token).digest('hex');
}

function objectPath(storageKey) {
  return path.join(OBJECT_ROOT, storageKey.slice(0, 2), storageKey);
}

/** Multer hands over the multipart file name as latin1; browsers send UTF-8. */
function uploadedName(file) {
  const decoded = Buffer.from(file.originalname, 'latin1').toString('utf8');
  const base = path.basename(decoded).replace(/[\u0000-\u001f\u007f]/g, '').trim();
  return base.slice(0, MAX_NAME_LENGTH) || 'untitled';
}

function toFileDto(row) {
  return {
    id: row.id,
    name: row.name,
    sizeBytes: Number(row.size_bytes),
    pageCount: row.page_count,
    createdAt: row.created_at,
  };
}

/** Loads a file that belongs to the given user, or null. */
async function findOwnedFile(fileId, userId) {
  const { rows } = await db.query(
    `SELECT id, name, size_bytes, storage_key, page_count, created_at
       FROM files
      WHERE id = $1 AND owner_id = $2`,
    [fileId, userId]
  );
  return rows[0] || null;
}

router.param('id', (req, res, next, value) => {
  if (!/^\d{1,15}$/.test(value)) {
    return res.status(404).json({ error: 'file not found' });
  }
  return next();
});

/**
 * GET /shared/:token
 * Public download through a share link; the token is the credential.
 */
router.get('/shared/:token', async (req, res) => {
  const { rows } = await db.query(
    `UPDATE file_shares s
        SET download_count = s.download_count + 1
       FROM files f
      WHERE s.token_hash = $1 AND s.expires_at > now() AND f.id = s.file_id
      RETURNING f.name, f.storage_key`,
    [hashToken(req.params.token)]
  );
  if (rows.length === 0) {
    return res.status(404).json({ error: 'link is invalid or has expired' });
  }
  res.set('Cache-Control', 'private, no-store');
  return res.download(objectPath(rows[0].storage_key), rows[0].name);
});

router.use(requireAuth);
router.use(express.json({ limit: '16kb' }));

/** GET / - the caller's files, newest first, with a keyset cursor. */
router.get('/', asyncHandler(async (req, res) => {
  const requested = Number.parseInt(req.query.limit, 10) || DEFAULT_PAGE_SIZE;
  const limit = Math.min(Math.max(requested, 1), MAX_PAGE_SIZE);
  const before = /^\d{1,15}$/.test(req.query.before || '') ? req.query.before : null;

  const { rows } = await db.query(
    `SELECT id, name, size_bytes, page_count, created_at
       FROM files
      WHERE owner_id = $1 AND ($2::bigint IS NULL OR id < $2::bigint)
      ORDER BY id DESC
      LIMIT $3`,
    [req.user.id, before, limit + 1]
  );
  const page = rows.slice(0, limit);
  res.json({
    files: page.map(toFileDto),
    nextBefore: rows.length > limit ? page[page.length - 1].id : null,
  });
}));

/**
 * POST / - multipart upload with a single `file` field.
 * Quota, row and object move succeed or fail together.
 */
router.post('/', upload.single('file'), asyncHandler(async (req, res) => {
  if (!req.file) {
    return res.status(400).json({ error: 'a file field is required' });
  }
  const storageKey = crypto.randomBytes(20).toString('hex');
  const target = objectPath(storageKey);

  try {
    const created = await db.withTransaction(async (client) => {
      const reserved = await client.query(
        `UPDATE users
            SET used_bytes = used_bytes + $2
          WHERE id = $1 AND used_bytes + $2 <= quota_bytes`,
        [req.user.id, req.file.size]
      );
      if (reserved.rowCount === 0) {
        return null;
      }
      const inserted = await client.query(
        `INSERT INTO files (owner_id, name, size_bytes, storage_key)
         VALUES ($1, $2, $3, $4)
         RETURNING id, name, size_bytes, page_count, created_at`,
        [req.user.id, uploadedName(req.file), req.file.size, storageKey]
      );
      await fs.mkdir(path.dirname(target), { recursive: true });
      await fs.rename(req.file.path, target);
      return inserted.rows[0];
    });
    if (!created) {
      return res.status(413).json({ error: 'storage quota exceeded' });
    }
    return res.status(201).json(toFileDto(created));
  } catch (err) {
    await fs.rm(target, { force: true });
    throw err;
  } finally {
    await fs.rm(req.file.path, { force: true });
  }
}));

router.get('/:id', asyncHandler(async (req, res) => {
  const file = await findOwnedFile(req.params.id, req.user.id);
  if (!file) {
    return res.status(404).json({ error: 'file not found' });
  }
  return res.json(toFileDto(file));
}));

/** GET /:id/content - always served as an attachment, never inline. */
router.get('/:id/content', asyncHandler(async (req, res) => {
  const file = await findOwnedFile(req.params.id, req.user.id);
  if (!file) {
    return res.status(404).json({ error: 'file not found' });
  }
  res.set('X-Content-Type-Options', 'nosniff');
  return res.download(objectPath(file.storage_key), file.name);
}));

/** GET /:id/previews/:image - a rendered page, e.g. page-3.png. */
router.get('/:id/previews/:image', asyncHandler(async (req, res) => {
  const file = await findOwnedFile(req.params.id, req.user.id);
  if (!file) {
    return res.status(404).json({ error: 'file not found' });
  }
  const imagePath = path.join(PREVIEW_ROOT, String(file.id), req.params.image);
  res.set('Cache-Control', 'private, max-age=3600');
  return res.sendFile(imagePath);
}));

/** PATCH /:id - change the display name; the stored object is untouched. */
router.patch('/:id', asyncHandler(async (req, res) => {
  const name = typeof req.body.name === 'string' ? req.body.name.trim() : '';
  if (!name || name.length > MAX_NAME_LENGTH || !DISPLAY_NAME.test(name)) {
    return res.status(400).json({ error: 'name must look like "Quarterly report.pdf"' });
  }
  const { rows } = await db.query(
    `UPDATE files SET name = $3
      WHERE id = $1 AND owner_id = $2
      RETURNING id, name, size_bytes, page_count, created_at`,
    [req.params.id, req.user.id, name]
  );
  if (rows.length === 0) {
    return res.status(404).json({ error: 'file not found' });
  }
  return res.json(toFileDto(rows[0]));
}));

/**
 * POST /:id/shares - create a public link.
 * The token is returned once; only its hash is stored.
 */
router.post('/:id/shares', asyncHandler(async (req, res) => {
  const hours = req.body.expiresInHours === undefined
    ? DEFAULT_SHARE_HOURS
    : req.body.expiresInHours;
  if (!Number.isInteger(hours) || hours < 1 || hours > MAX_SHARE_HOURS) {
    return res.status(400).json({ error: `expiresInHours must be 1-${MAX_SHARE_HOURS}` });
  }
  const { rows: files } = await db.query('SELECT id, name FROM files WHERE id = $1', [req.params.id]);
  if (files.length === 0) {
    return res.status(404).json({ error: 'file not found' });
  }

  const token = crypto.randomBytes(24).toString('base64url');
  const { rows } = await db.query(
    `INSERT INTO file_shares (file_id, created_by, token_hash, expires_at)
     VALUES ($1, $2, $3, now() + make_interval(hours => $4))
     RETURNING id, expires_at`,
    [files[0].id, req.user.id, hashToken(token), hours]
  );
  return res.status(201).json({
    id: rows[0].id,
    fileName: files[0].name,
    url: `/api/files/shared/${token}`,
    expiresAt: rows[0].expires_at,
  });
}));

/** DELETE /:id/shares/:shareId - revoke a link on one of the caller's files. */
router.delete('/:id/shares/:shareId', asyncHandler(async (req, res) => {
  if (!/^\d{1,15}$/.test(req.params.shareId)) {
    return res.status(404).json({ error: 'share not found' });
  }
  const { rowCount } = await db.query(
    `DELETE FROM file_shares s
      USING files f
      WHERE s.id = $1 AND s.file_id = $2 AND f.id = s.file_id AND f.owner_id = $3`,
    [req.params.shareId, req.params.id, req.user.id]
  );
  if (rowCount === 0) {
    return res.status(404).json({ error: 'share not found' });
  }
  return res.status(204).end();
}));

/** DELETE /:id - shares go with the row (ON DELETE CASCADE). */
router.delete('/:id', asyncHandler(async (req, res) => {
  const removed = await db.withTransaction(async (client) => {
    const { rows } = await client.query(
      `DELETE FROM files WHERE id = $1 AND owner_id = $2
       RETURNING id, storage_key, size_bytes`,
      [req.params.id, req.user.id]
    );
    if (rows.length === 0) {
      return null;
    }
    await client.query(
      'UPDATE users SET used_bytes = used_bytes - $2 WHERE id = $1',
      [req.user.id, rows[0].size_bytes]
    );
    return rows[0];
  });
  if (!removed) {
    return res.status(404).json({ error: 'file not found' });
  }
  // The row is gone, so a failed cleanup only leaves unreachable bytes behind.
  await Promise.all([
    fs.rm(objectPath(removed.storage_key), { force: true }),
    fs.rm(path.join(PREVIEW_ROOT, String(removed.id)), { recursive: true, force: true }),
  ]).catch((err) => console.error('object cleanup failed', { fileId: removed.id, err }));
  return res.status(204).end();
}));

router.use((err, req, res, next) => {
  if (err instanceof multer.MulterError) {
    const status = err.code === 'LIMIT_FILE_SIZE' ? 413 : 400;
    return res.status(status).json({ error: err.message });
  }
  return next(err);
});

module.exports = router;
