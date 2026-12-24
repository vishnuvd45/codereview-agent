/** Talks to the CodeReview Agent server on this machine (app/api/editor.py). No VS Code types here, so that it is tested with plain Node. */

export type Severity = "critical" | "high" | "medium" | "low" | "info";
export const SEVERITIES: readonly Severity[] = ["critical", "high", "medium", "low", "info"];
export type Mode = "static" | "fast" | "standard" | "deep";

/** Lines line..end_line become `replacement`; end_line = line - 1 inserts in front of `line`. `text` is what stood there. */
export interface Edit { line: number; end_line: number; replacement: string; text: string }

export interface Finding {
  id: string; number: number; path: string; line: number; end_line: number; text: string;
  severity: Severity; title: string; message: string; evidence: string; status: string; verified: boolean;
  rule: string; cwe: string; agent: string; suggestion: string;
  fix: { edits: Edit[]; verified_by: string; diff: string } | null;
}

export interface ReviewResult {
  review_id: string; root: string; label: string; mode: string; findings: Finding[];
  blocked: boolean; summary: string; notes: string[]; errors: string[];
}

export interface Job {
  id: string; status: "queued" | "running" | "done" | "error" | "cancelled";
  note: string; error: string; seconds: number; result: ReviewResult | null;
}

export interface Status { api: number; provider: string; hosted: boolean; mode: string; models_ready: boolean; missing_models: string[] }
export interface Answer { answer: string; kind: string; findings: string[] }
export type Changes = "staged" | "working" | "branch";

/** `offline`: nothing answers at that address. The message is for the person. */
export class ServerError extends Error {
  constructor(message: string, readonly offline = false, readonly status = 0) { super(message); }
}

/** Only this machine: a wrong address must never send code to another computer. */
export function localUrl(url: string): string {
  let u: URL;
  try { u = new URL(url); } catch { throw new ServerError(`codereview.serverUrl is not an address: ${url}`); }
  if (!["http:", "https:"].includes(u.protocol) || !["localhost", "127.0.0.1", "[::1]"].includes(u.hostname)) {
    throw new ServerError(`codereview.serverUrl has to be on this machine (http://localhost:8000), not ${u.host || url}`);
  }
  return u.origin;
}

export class Client {
  constructor(private readonly url: () => string, private readonly key: () => Promise<string | undefined> = async () => undefined, private readonly pause = 700) {}

  private async call<T>(method: "GET" | "POST", path: string, body?: unknown, timeout = 20_000): Promise<T> {
    const origin = localUrl(this.url());
    const key = await this.key();
    let r: Response;
    try {
      r = await fetch(origin + path, {
        method, redirect: "error", signal: AbortSignal.timeout(timeout),
        headers: { "Content-Type": "application/json", ...(key ? { "X-API-Key": key } : {}) }, body: body === undefined ? undefined : JSON.stringify(body),
      });
    } catch (e) {
      if (e instanceof Error && e.name === "TimeoutError") { throw new ServerError(`The server at ${origin} did not answer in ${timeout / 1000} seconds`); }
      throw new ServerError(`No CodeReview Agent server at ${origin}`, true);
    }
    const text = await r.text();
    let data: unknown;
    try { data = JSON.parse(text); } catch { data = undefined; }
    if (!r.ok) {
      if (r.status === 404 && path === "/api/editor/status") { throw new ServerError(`The server at ${origin} has no editor endpoints: update codereview-agent (git pull)`, false, 404); }
      const detail = (data as { detail?: unknown } | undefined)?.detail;
      throw new ServerError(typeof detail === "string" ? detail : detail ? JSON.stringify(detail).slice(0, 300) : `The server answered ${r.status}`, false, r.status);
    }
    if (data === undefined) { throw new ServerError(`${origin} is not a CodeReview Agent server`); }
    return data as T;
  }

  status(): Promise<Status> { return this.call("GET", "/api/editor/status", undefined, 8_000); }
  reviewFile(root: string, path: string, code: string, mode: Mode): Promise<Job> { return this.call("POST", "/api/editor/file", { root, path, code, mode }); }
  reviewChanges(root: string, kind: Changes, base: string, mode: Mode): Promise<Job> { return this.call("POST", "/api/editor/changes", { root, kind, base, mode }); }
  cancel(id: string): Promise<{ cancelled: boolean }> { return this.call("POST", `/api/editor/jobs/${encodeURIComponent(id)}/cancel`); }
  /** A local model can take minutes for an answer. */
  ask(reviewId: string, message: string): Promise<Answer> { return this.call("POST", "/api/editor/chat", { review_id: reviewId, message }, 900_000); }

  /** Waits for the end of a review. One lost request does not end it: the server may be busy. */
  async wait(job: Job, progress: (job: Job) => void, stopped: () => boolean = () => false): Promise<Job> {
    let misses = 0;
    let told = false;
    while (job.status === "queued" || job.status === "running") {
      progress(job);
      if (stopped() && !told) { told = true; await this.cancel(job.id).catch(() => undefined); }
      await new Promise((done) => setTimeout(done, Math.min(this.pause * (1 + job.seconds / 60), 3_000)));
      try {
        job = await this.call<Job>("GET", `/api/editor/jobs/${encodeURIComponent(job.id)}`);
        misses = 0;
      } catch (e) {
        if (!(e instanceof ServerError) || (e.status !== 0 && e.status !== 429) || ++misses > 5) { throw e; }
      }
    }
    return job;
  }
}
