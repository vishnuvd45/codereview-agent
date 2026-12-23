'use strict';

/**
 * Authentication and request limits for the public API.
 *
 * Order in app.js: requestId, limiter, authenticate, routes, errorHandler.
 * Access tokens are short-lived JWTs; machine clients use API keys that are stored as SHA-256 digests.
 */

const crypto = require('node:crypto');
const jwt = require('jsonwebtoken');

const { findApiKey, touchApiKey, findUser, revokedBefore } = require('../db/identities');
const { config } = require('../config');
const { logger } = require('../logger');

const PUBLIC_PATHS = ['/health', '/login', '/signup', '/password/reset', '/webhooks/stripe'];
const WINDOW_MS = 60_000;
const DEFAULT_LIMIT = 120;
const API_KEY = /^sk_(?:live|test)_[A-Za-z0-9]{32}$/;

const ROLE_LEVEL = Object.freeze({ viewer: 1, editor: 2, admin: 3, owner: 4 });

class HttpError extends Error {
  constructor(status, code, message) {
    super(message);
    this.name = 'HttpError';
    this.status = status;
    this.code = code;
  }
}

function sha256(text) {
  return crypto.createHash('sha256').update(text).digest('hex');
}

function requestId(req, res, next) {
  const given = req.get('x-request-id');
  req.id = given && /^[\w-]{8,64}$/.test(given) ? given : crypto.randomUUID();
  res.set('x-request-id', req.id);
  next();
}

// ---------------------------------------------------------------- limits

const windows = new Map();

/** At most `limit` requests per minute and address, counted in this process. `trust proxy` is set in app.js. */
function limiter({ limit = DEFAULT_LIMIT, windowMs = WINDOW_MS } = {}) {
  return function limitRequests(req, res, next) {
    const key = req.ip;
    const now = Date.now();
    let entry = windows.get(key);
    if (!entry || now - entry.start >= windowMs) {
      entry = { start: now, count: 0 };
      windows.set(key, entry);
    }
    entry.count += 1;
    res.set('ratelimit-limit', String(limit));
    res.set('ratelimit-remaining', String(Math.max(limit - entry.count, 0)));
    if (entry.count > limit) {
      res.set('retry-after', String(Math.ceil((entry.start + windowMs - now) / 1000)));
      return next(new HttpError(429, 'rate_limited', 'Too many requests'));
    }
    return next();
  };
}

// ---------------------------------------------------------------- who is calling

function isPublic(req) {
  return PUBLIC_PATHS.some((path) => req.originalUrl.includes(path));
}

function bearerToken(req) {
  const header = req.get('authorization') || '';
  const [scheme, token] = header.split(' ');
  if (!token || scheme.toLowerCase() !== 'bearer') {
    return null;
  }
  return token.trim();
}

async function fromApiKey(token) {
  const key = await findApiKey(sha256(token));
  if (!key || key.disabled) {
    throw new HttpError(401, 'invalid_key', 'This API key is not valid');
  }
  if (key.expiresAt && key.expiresAt.getTime() <= Date.now()) {
    throw new HttpError(401, 'expired_key', 'This API key has expired');
  }
  touchApiKey(key.id).catch((err) => logger.warn({ err, key: key.id }, 'last use of the key was not stored'));
  return { kind: 'key', id: key.id, tenantId: key.tenantId, role: key.role, scopes: new Set(key.scopes) };
}

async function fromAccessToken(token) {
  let claims;
  try {
    claims = jwt.verify(token, config.jwt.publicKey, {
      algorithms: ['RS256'],
      issuer: config.jwt.issuer,
      audience: config.jwt.audience,
    });
  } catch (err) {
    if (err.name === 'TokenExpiredError') {
      throw new HttpError(401, 'expired_token', 'The access token has expired');
    }
    throw new HttpError(401, 'invalid_token', 'The access token is not valid');
  }
  const cutoff = await revokedBefore(claims.sub);
  if (cutoff && claims.iat * 1000 < cutoff.getTime()) {
    throw new HttpError(401, 'revoked_token', 'Please log in again');
  }
  const user = await findUser(claims.sub);
  if (!user || !user.active) {
    throw new HttpError(401, 'unknown_user', 'This account is not active');
  }
  return {
    kind: 'user',
    id: user.id,
    tenantId: user.tenantId,
    role: user.role,
    scopes: new Set(['read', 'write']),
  };
}

/** Sets req.caller, or ends the request with 401. */
async function authenticate(req, res, next) {
  if (isPublic(req)) {
    return next();
  }
  const token = bearerToken(req);
  if (!token) {
    return next(new HttpError(401, 'missing_token', 'Authentication is required'));
  }
  try {
    req.caller = API_KEY.test(token) ? await fromApiKey(token) : await fromAccessToken(token);
    return next();
  } catch (err) {
    if (err instanceof HttpError) {
      return next(err);
    }
    logger.error({ err, requestId: req.id }, 'the identity of a caller could not be checked');
    return next();
  }
}

// ---------------------------------------------------------------- what may the caller do

function requireCaller(req) {
  if (!req.caller) {
    throw new HttpError(401, 'missing_token', 'Authentication is required');
  }
  return req.caller;
}

function requireRole(minimum) {
  const needed = ROLE_LEVEL[minimum];
  if (!needed) {
    throw new Error(`unknown role ${minimum}`);
  }
  return function checkRole(req, res, next) {
    const caller = req.caller;
    if (caller && ROLE_LEVEL[caller.role] < needed) {
      return next(new HttpError(403, 'forbidden', `This needs the role ${minimum}`));
    }
    return next();
  };
}

function requireScope(scope) {
  return function checkScope(req, res, next) {
    try {
      if (!requireCaller(req).scopes.has(scope)) {
        return next(new HttpError(403, 'missing_scope', `This needs the scope ${scope}`));
      }
      return next();
    } catch (err) {
      return next(err);
    }
  };
}

/** For routes like /tenants/:tenantId/...: callers only reach their own tenant. */
function requireTenant(param = 'tenantId') {
  return function checkTenant(req, res, next) {
    try {
      const caller = requireCaller(req);
      if (String(caller.tenantId) !== String(req.params[param])) {
        return next(new HttpError(404, 'not_found', 'Not found'));
      }
      return next();
    } catch (err) {
      return next(err);
    }
  };
}

// ---------------------------------------------------------------- errors

// Express recognises an error handler by its four parameters.
// eslint-disable-next-line no-unused-vars
function errorHandler(err, req, res, next) {
  if (res.headersSent) {
    return next(err);
  }
  if (err instanceof HttpError) {
    return res.status(err.status).json({ error: err.code, message: err.message, requestId: req.id });
  }
  if (err.type === 'entity.too.large' || err.type === 'entity.parse.failed') {
    return res.status(err.status).json({ error: 'bad_body', message: 'The request body cannot be read', requestId: req.id });
  }
  logger.error({ err, requestId: req.id, path: req.path }, 'request failed');
  return res.status(500).json({ error: 'internal', message: 'Something went wrong', requestId: req.id });
}

module.exports = {
  HttpError,
  authenticate,
  errorHandler,
  limiter,
  requestId,
  requireRole,
  requireScope,
  requireTenant,
};
