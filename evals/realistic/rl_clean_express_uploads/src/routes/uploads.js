'use strict';

/**
 * Profile pictures and attachments.
 *
 * Files are stored under a random name outside of the web root, and are only sent to people who may see them.
 * `requireUser` has set req.user before any of these routes run.
 */

const fs = require('node:fs/promises');
const { createReadStream } = require('node:fs');
const path = require('node:path');
const { pipeline } = require('node:stream/promises');
const { randomUUID, createHash } = require('node:crypto');

const express = require('express');
const multer = require('multer');
const sharp = require('sharp');

const { db } = require('../db');
const { config } = require('../config');
const { logger } = require('../logger');
const { HttpError } = require('../errors');

const router = express.Router();

const ROOT = path.resolve(config.uploadDir);
const TEMP = path.join(ROOT, 'tmp');
const MAX_FILE = 20 * 1024 * 1024;
const MAX_PER_USER = 500 * 1024 * 1024;
const AVATAR_SIZES = [64, 256];
const STALE_MS = 60 * 60 * 1000;

const TYPES = new Map([
  ['image/png', { extension: 'png', inline: true }],
  ['image/jpeg', { extension: 'jpg', inline: true }],
  ['application/pdf', { extension: 'pdf', inline: false }],
  ['text/plain', { extension: 'txt', inline: false }],
]);

const upload = multer({
  storage: multer.diskStorage({
    destination: TEMP,
    filename: (req, file, done) => done(null, randomUUID()),
  }),
  limits: { fileSize: MAX_FILE, files: 1, fields: 5 },
  fileFilter: (req, file, done) => {
    if (TYPES.has(file.mimetype)) {
      done(null, true);
    } else {
      done(new HttpError(415, 'This file type is not allowed'));
    }
  },
});

const wrap = (handler) => (req, res, next) => handler(req, res, next).catch(next);

function parseId(value) {
  if (!/^\d{1,15}$/.test(value)) {
    throw new HttpError(404, 'Not found');
  }
  return Number(value);
}

/** The path of a stored file. Names come from our own database; the check guards against a damaged row. */
function storedPath(name) {
  const full = path.resolve(ROOT, name);
  if (!full.startsWith(ROOT + path.sep)) {
    throw new Error(`stored name leaves the upload folder: ${name}`);
  }
  return full;
}

/** A readable file name without control characters, slashes or a leading dot. */
function displayName(name) {
  const base = path.basename(Buffer.from(name, 'latin1').toString('utf8'));
  const clean = base.replace(/[\p{Cc}/\\]/gu, '').replace(/^\.+/, '').trim().slice(0, 150);
  return clean || 'file';
}

async function removeQuietly(file) {
  try {
    await fs.unlink(file);
  } catch (err) {
    if (err.code !== 'ENOENT') {
      logger.warn({ err, file }, 'a temporary file could not be removed');
    }
  }
}

async function digestOf(file) {
  const hash = createHash('sha256');
  await pipeline(createReadStream(file), hash);
  return hash.digest('hex');
}

/** Browsers name the type of an upload themselves, so the first bytes are compared as well. */
async function looksLike(file, type) {
  const handle = await fs.open(file, 'r');
  try {
    const { buffer, bytesRead } = await handle.read(Buffer.alloc(8), 0, 8, 0);
    const start = buffer.subarray(0, bytesRead).toString('latin1');
    if (type === 'image/png') return start.startsWith('\x89PNG\r\n\x1a\n');
    if (type === 'image/jpeg') return start.startsWith('\xff\xd8\xff');
    if (type === 'application/pdf') return start.startsWith('%PDF-');
    return !start.includes('\0');
  } finally {
    await handle.close();
  }
}

/** Attachments of messages the user has written or received. */
function visibleAttachments(userId) {
  return db('attachments as a')
    .join('messages as m', 'm.id', 'a.message_id')
    .whereNull('a.deleted_at')
    .andWhere((q) => q.where('m.author_id', userId).orWhere('m.recipient_id', userId));
}

// ---------------------------------------------------------------- avatars

router.put(
  '/me/avatar',
  upload.single('file'),
  wrap(async (req, res) => {
    if (!req.file) {
      throw new HttpError(400, 'No file was sent');
    }
    const created = [];
    try {
      if (!req.file.mimetype.startsWith('image/') || !(await looksLike(req.file.path, req.file.mimetype))) {
        throw new HttpError(415, 'Please choose a PNG or JPEG image');
      }
      const base = `avatars/${randomUUID()}`;
      await fs.mkdir(path.join(ROOT, 'avatars'), { recursive: true });
      for (const size of AVATAR_SIZES) {
        const target = storedPath(`${base}-${size}.png`);
        await sharp(req.file.path, { limitInputPixels: 40_000_000 })
          .rotate()
          .resize(size, size, { fit: 'cover' })
          .png()
          .toFile(target);
        created.push(target);
      }
      const old = await db.transaction(async (trx) => {
        const user = await trx('users').where({ id: req.user.id }).forUpdate().first('avatar');
        await trx('users').where({ id: req.user.id }).update({ avatar: base });
        return user.avatar;
      });
      created.length = 0;
      if (old) {
        await Promise.all(AVATAR_SIZES.map((size) => removeQuietly(storedPath(`${old}-${size}.png`))));
      }
      res.json({ avatar: base });
    } finally {
      await Promise.all([req.file.path, ...created].map(removeQuietly));
    }
  }),
);

// ---------------------------------------------------------------- attachments

router.post(
  '/messages/:messageId/attachments',
  upload.single('file'),
  wrap(async (req, res) => {
    if (!req.file) {
      throw new HttpError(400, 'No file was sent');
    }
    const temporary = req.file.path;
    let target = null;
    try {
      const messageId = parseId(req.params.messageId);
      const { extension } = TYPES.get(req.file.mimetype);
      if (!(await looksLike(temporary, req.file.mimetype))) {
        throw new HttpError(415, 'The content does not match the file type');
      }
      const digest = await digestOf(temporary);
      const name = `attachments/${randomUUID()}.${extension}`;
      await fs.mkdir(path.join(ROOT, 'attachments'), { recursive: true });

      const id = await db.transaction(async (trx) => {
        // the lock makes parallel uploads of one user wait, so the limit cannot be passed
        await trx('users').where({ id: req.user.id }).forUpdate().first('id');
        const message = await trx('messages').where({ id: messageId, author_id: req.user.id }).first('id');
        if (!message) {
          throw new HttpError(404, 'Not found');
        }
        const { used } = await trx('attachments')
          .where({ owner_id: req.user.id })
          .whereNull('deleted_at')
          .sum({ used: 'size' })
          .first();
        if (Number(used || 0) + req.file.size > MAX_PER_USER) {
          throw new HttpError(413, 'Your storage is full');
        }
        target = storedPath(name);
        await fs.rename(temporary, target);
        const [row] = await trx('attachments')
          .insert({
            message_id: messageId,
            owner_id: req.user.id,
            name: displayName(req.file.originalname),
            stored_name: name,
            type: req.file.mimetype,
            size: req.file.size,
            sha256: digest,
          })
          .returning('id');
        return row.id;
      });
      target = null;
      res.status(201).json({ id });
    } finally {
      await removeQuietly(temporary);
      if (target) {
        await removeQuietly(target);
      }
    }
  }),
);

router.get(
  '/attachments/:id',
  wrap(async (req, res) => {
    const id = parseId(req.params.id);
    const file = await visibleAttachments(req.user.id).andWhere('a.id', id).first('a.name', 'a.stored_name', 'a.type');
    if (!file) {
      throw new HttpError(404, 'Not found');
    }
    const kind = TYPES.get(file.type);
    const disposition = kind && kind.inline ? 'inline' : 'attachment';
    res.set({
      'Content-Type': kind ? file.type : 'application/octet-stream',
      'Content-Disposition': `${disposition}; filename*=UTF-8''${encodeURIComponent(file.name)}`,
      'Content-Security-Policy': "default-src 'none'; sandbox",
      'X-Content-Type-Options': 'nosniff',
      'Cache-Control': 'private, max-age=3600',
    });
    res.sendFile(storedPath(file.stored_name), { cacheControl: false }, (err) => {
      if (err && !res.headersSent) {
        res.status(err.status === 404 ? 410 : 500).json({ error: 'The file is not available' });
      }
    });
  }),
);

router.delete(
  '/attachments/:id',
  wrap(async (req, res) => {
    const id = parseId(req.params.id);
    const [row] = await db('attachments')
      .where({ id, owner_id: req.user.id })
      .whereNull('deleted_at')
      .update({ deleted_at: db.fn.now() })
      .returning('stored_name');
    if (!row) {
      throw new HttpError(404, 'Not found');
    }
    await removeQuietly(storedPath(row.stored_name));
    res.status(204).end();
  }),
);

// ---------------------------------------------------------------- house-keeping

/** Uploads that were interrupted leave files behind. Called once an hour. */
async function removeStaleUploads(now = Date.now()) {
  let removed = 0;
  for (const name of await fs.readdir(TEMP)) {
    const file = path.join(TEMP, name);
    const info = await fs.stat(file).catch(() => null);
    if (info && info.isFile() && now - info.mtimeMs > STALE_MS) {
      await removeQuietly(file);
      removed += 1;
    }
  }
  return removed;
}

module.exports = { router, removeStaleUploads };
