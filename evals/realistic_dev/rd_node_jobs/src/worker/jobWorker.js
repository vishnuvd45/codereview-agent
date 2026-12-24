'use strict';

/**
 * Postgres-backed job worker.
 *
 * Producers call `enqueue`; any number of worker processes run `start` against
 * the same `jobs` table. A job is retried with exponential backoff until
 * `max_attempts` is used up. If a callback URL was given, the outcome is
 * posted there once the job has reached its final state.
 */

const { randomUUID } = require('node:crypto');
const { EventEmitter } = require('node:events');
const os = require('node:os');
const { setTimeout: sleep } = require('node:timers/promises');

const MAX_TIMEOUT_MS = 10 * 60 * 1000;
// Longer than any allowed handler timeout, so a live job is never requeued.
const LEASE_SECONDS = 15 * 60;
const MAX_RETRY_DELAY_MS = 24 * 60 * 60 * 1000;
const STALE_CHECK_MS = 60 * 1000;
const CALLBACK_TIMEOUT_MS = 10 * 1000;
const MAX_ERROR_LENGTH = 2000;

const DEFAULT_JOB_OPTIONS = Object.freeze({
  timeoutMs: 60 * 1000,
  retry: Object.freeze({ baseDelayMs: 2000, maxDelayMs: 5 * 60 * 1000 }),
  labels: Object.freeze({}),
});

function isPlainObject(value) {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}

/** Recursively copies `source` over `target` and returns `target`. */
function mergeOptions(target, source) {
  for (const key of Object.keys(source)) {
    const value = source[key];
    if (isPlainObject(value)) {
      if (!isPlainObject(target[key])) {
        target[key] = {};
      }
      mergeOptions(target[key], value);
    } else if (value !== undefined && value !== null) {
      target[key] = value;
    }
  }
  return target;
}

/** Effective options of a job: the defaults overlaid with the stored ones. */
function resolveOptions(stored) {
  const options = mergeOptions(structuredClone(DEFAULT_JOB_OPTIONS), stored || {});
  const timeoutMs = Number(options.timeoutMs);
  options.timeoutMs = timeoutMs > 0
    ? Math.min(timeoutMs, MAX_TIMEOUT_MS)
    : DEFAULT_JOB_OPTIONS.timeoutMs;
  return options;
}

/** Delay before the next try: base * 2^(attempt - 1), capped, with jitter. */
function retryDelayMs(attempt, retry) {
  const base = Number(retry.baseDelayMs) || DEFAULT_JOB_OPTIONS.retry.baseDelayMs;
  const cap = Number(retry.maxDelayMs) || DEFAULT_JOB_OPTIONS.retry.maxDelayMs;
  const delay = Math.min(Math.abs(base) * 2 ** (attempt - 1), Math.abs(cap), MAX_RETRY_DELAY_MS);
  return Math.round(delay * (0.75 + Math.random() * 0.5));
}

function parseCallbackUrl(value) {
  if (value === undefined || value === null) {
    return null;
  }
  const url = URL.canParse(value) ? new URL(value) : null;
  if (!url || (url.protocol !== 'https:' && url.protocol !== 'http:')) {
    throw new TypeError('callbackUrl must be an absolute http(s) URL');
  }
  return url.href;
}

/**
 * Adds a job and returns its id. `job` comes from the public jobs API.
 *
 * @param {import('pg').Pool} pool
 * @param {{type: string, payload?: object, options?: object,
 *          callbackUrl?: string, maxAttempts?: number}} job
 */
async function enqueue(pool, job) {
  if (typeof job.type !== 'string' || job.type === '') {
    throw new TypeError('job type is required');
  }
  if (job.options !== undefined && !isPlainObject(job.options)) {
    throw new TypeError('job options must be an object');
  }
  const maxAttempts = job.maxAttempts === undefined ? 5 : job.maxAttempts;
  if (!Number.isInteger(maxAttempts) || maxAttempts < 1 || maxAttempts > 20) {
    throw new RangeError('maxAttempts must be between 1 and 20');
  }
  const { rows } = await pool.query(
    `INSERT INTO jobs (type, payload, options, callback_url, max_attempts, status, run_at)
     VALUES ($1, $2, $3, $4, $5, 'queued', now())
     RETURNING id`,
    [
      job.type,
      JSON.stringify(job.payload === undefined ? {} : job.payload),
      JSON.stringify(job.options === undefined ? {} : job.options),
      parseCallbackUrl(job.callbackUrl),
      maxAttempts,
    ]
  );
  return rows[0].id;
}

class JobWorker extends EventEmitter {
  /**
   * Handlers receive `(payload, { signal, jobId, labels })` and must stop when
   * the signal aborts. Their return value is stored as the job result. A job
   * runs again if its worker process dies halfway.
   *
   * @param {{pool: import('pg').Pool, handlers: Record<string, Function>,
   *          logger: {info: Function, warn: Function, error: Function},
   *          concurrency?: number, pollIntervalMs?: number}} deps
   */
  constructor({ pool, handlers, logger, concurrency = 8, pollIntervalMs = 1000 }) {
    super();
    this.pool = pool;
    this.handlers = new Map(Object.entries(handlers));
    this.logger = logger;
    this.concurrency = concurrency;
    this.pollIntervalMs = pollIntervalMs;
    this.workerId = `${os.hostname()}:${process.pid}:${randomUUID().slice(0, 8)}`;
    this.active = new Set();
    this.stopping = false;
    this.loop = null;
    this.lastStaleCheck = 0;
  }

  start() {
    if (!this.loop) {
      this.loop = this.runLoop();
    }
  }

  /** Stops polling, aborts running handlers and waits until they are done. */
  async stop() {
    this.stopping = true;
    this.emit('stopping');
    await this.loop;
    await Promise.allSettled(this.active);
  }

  async runLoop() {
    while (!this.stopping) {
      try {
        await this.requeueStale();
        const free = this.concurrency - this.active.size;
        const jobs = free > 0 ? await this.claim(free) : [];
        for (const job of jobs) {
          this.track(job);
        }
      } catch (err) {
        this.logger.error({ err }, 'job poll failed');
      }
      await sleep(this.pollIntervalMs);
    }
  }

  /** Runs a claimed job in the background and frees its slot afterwards. */
  track(job) {
    const running = this.runJob(job)
      .catch((err) => this.logger.error({ err, jobId: job.id }, 'job bookkeeping failed'))
      .finally(() => this.active.delete(running));
    this.active.add(running);
  }

  /** Reserves up to `limit` due jobs for this worker. */
  async claim(limit) {
    const due = await this.pool.query(
      `SELECT id FROM jobs
        WHERE status = 'queued' AND run_at <= now()
        ORDER BY run_at, id
        LIMIT $1`,
      [limit]
    );
    if (due.rows.length === 0) {
      return [];
    }
    const { rows } = await this.pool.query(
      `UPDATE jobs
          SET status = 'running', locked_by = $2, locked_at = now(), attempts = attempts + 1
        WHERE id = ANY($1)
        RETURNING id, type, payload, options, callback_url, attempts, max_attempts`,
      [due.rows.map((row) => row.id), this.workerId]
    );
    return rows;
  }

  /** Returns jobs of crashed workers to the queue. */
  async requeueStale() {
    if (Date.now() - this.lastStaleCheck < STALE_CHECK_MS) {
      return;
    }
    this.lastStaleCheck = Date.now();
    const { rowCount } = await this.pool.query(
      `UPDATE jobs
          SET status = 'queued', last_error = 'worker lost', locked_by = NULL, locked_at = NULL
        WHERE status = 'running' AND locked_at < now() - make_interval(secs => $1)`,
      [LEASE_SECONDS]
    );
    if (rowCount > 0) {
      this.logger.warn({ rowCount }, 'recovered jobs of lost workers');
    }
  }

  async runJob(job) {
    if (this.stopping) {
      await this.requeue(job, 0, 'worker is stopping', job.attempts - 1);
      return;
    }
    if (job.attempts > job.max_attempts) {
      // Its last allowed attempt ended with a lost worker.
      await this.finish(job, 'failed', { error: 'worker lost' });
      return;
    }
    const options = resolveOptions(job.options);
    const controller = new AbortController();
    const timer = setTimeout(
      () => controller.abort(new Error(`timed out after ${options.timeoutMs} ms`)),
      options.timeoutMs
    );
    this.on('stopping', () => controller.abort(new Error('worker is stopping')));

    let result;
    try {
      const handler = this.handlers.get(job.type);
      if (!handler) {
        throw new Error(`no handler registered for job type "${job.type}"`);
      }
      result = await handler(job.payload, {
        signal: controller.signal,
        jobId: job.id,
        labels: options.labels,
      });
    } catch (err) {
      await this.handleFailure(job, options, err);
      return;
    } finally {
      clearTimeout(timer);
    }
    await this.finish(job, 'succeeded', { result: result === undefined ? null : result });
  }

  async handleFailure(job, options, err) {
    const message = String((err && err.message) || err).slice(0, MAX_ERROR_LENGTH);
    if (this.stopping) {
      // A deploy should not use up one of the job's attempts.
      await this.requeue(job, 0, message, job.attempts - 1);
      return;
    }
    this.logger.warn({ err, jobId: job.id, attempt: job.attempts }, 'job attempt failed');
    if (job.attempts >= job.max_attempts) {
      await this.finish(job, 'failed', { error: message });
      return;
    }
    await this.requeue(job, retryDelayMs(job.attempts, options.retry), message, job.attempts);
  }

  async requeue(job, delayMs, message, attempts) {
    await this.pool.query(
      `UPDATE jobs
          SET status = 'queued', run_at = now() + make_interval(secs => $3), last_error = $4,
              attempts = $5, locked_by = NULL, locked_at = NULL
        WHERE id = $1 AND locked_by = $2 AND status = 'running'`,
      [job.id, this.workerId, delayMs / 1000, message, attempts]
    );
  }

  /** Stores the final state; does nothing if the lease was lost meanwhile. */
  async finish(job, status, { result = null, error = null }) {
    const { rowCount } = await this.pool.query(
      `UPDATE jobs
          SET status = $3, result = $4, last_error = $5, finished_at = now(),
              locked_by = NULL, locked_at = NULL
        WHERE id = $1 AND locked_by = $2 AND status = 'running'`,
      [job.id, this.workerId, status, JSON.stringify(result), error]
    );
    if (rowCount === 0) {
      this.logger.warn({ jobId: job.id }, 'lease lost before the job finished');
      return;
    }
    this.logger.info({ jobId: job.id, status }, 'job finished');
    if (job.callback_url) {
      this.notify(job, { jobId: job.id, type: job.type, status, result, error });
    }
  }

  /** Posts the outcome to the callback URL of the job. */
  async notify(job, outcome) {
    const response = await fetch(job.callback_url, {
      method: 'POST',
      headers: { 'content-type': 'application/json', 'x-job-id': String(job.id) },
      body: JSON.stringify(outcome),
      signal: AbortSignal.timeout(CALLBACK_TIMEOUT_MS),
    });
    if (response.body) {
      await response.body.cancel();
    }
    if (!response.ok) {
      throw new Error(`callback for job ${job.id} answered ${response.status}`);
    }
  }
}

module.exports = { JobWorker, enqueue, resolveOptions, retryDelayMs };
