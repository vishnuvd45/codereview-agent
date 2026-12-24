'use strict';

const crypto = require('node:crypto');
const db = require('../lib/db');

/** Resolves the bearer session token to `req.user` or answers 401. */
async function requireAuth(req, res, next) {
  try {
    const [scheme, token] = (req.get('authorization') || '').split(' ');
    if (scheme !== 'Bearer' || !token) {
      return res.status(401).json({ error: 'authentication required' });
    }
    const tokenHash = crypto.createHash('sha256').update(token).digest('hex');
    const { rows } = await db.query(
      `SELECT u.id, u.email
         FROM sessions s JOIN users u ON u.id = s.user_id
        WHERE s.token_hash = $1 AND s.expires_at > now()`,
      [tokenHash]
    );
    if (rows.length === 0) {
      return res.status(401).json({ error: 'authentication required' });
    }
    req.user = rows[0];
    return next();
  } catch (err) {
    return next(err);
  }
}

module.exports = { requireAuth };
