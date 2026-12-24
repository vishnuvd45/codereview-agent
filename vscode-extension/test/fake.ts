/** A server that answers like app/api/editor.py, for the tests. */
import * as http from "node:http";
import type { AddressInfo } from "node:net";
import type { Finding, ReviewResult } from "../src/client";

export const finding = (over: Partial<Finding> = {}): Finding => ({
  id: "f1", number: 1, path: "users.py", line: 2, end_line: 2, text: "    return db.execute(q % name)", severity: "high", title: "SQL injection", message: "The name goes into the SQL text.",
  evidence: "", status: "confirmed", verified: true, rule: "B608", cwe: "CWE-89", agent: "security", suggestion: "Use a parameter.",
  fix: { edits: [{ line: 2, end_line: 2, replacement: "    return db.execute(q, (name,))", text: "    return db.execute(q % name)" }], verified_by: "test", diff: "" }, ...over,
});

export const result = (root: string, findings: Finding[], over: Partial<ReviewResult> = {}): ReviewResult =>
  ({ review_id: "0123456789ab", root, label: "users.py", mode: "static", findings, blocked: true, summary: "blocked: 1 high", notes: [], errors: [], ...over });

export class Fake {
  readonly seen: { method: string; path: string; body: any; headers: http.IncomingHttpHeaders }[] = [];
  findings: Finding[] = [finding()];
  polls = 1;
  root = "";
  answer = { answer: "Because **anyone** can write SQL there.", kind: "answer", findings: [] as string[] };
  fail: { status: number; detail: string } | undefined;
  private left = 0;
  private cancelled = false;
  private readonly server = http.createServer((q, r) => {
    let text = "";
    q.on("data", (d) => { text += d; });
    q.on("end", () => {
      const body = text ? JSON.parse(text) : undefined;
      this.seen.push({ method: q.method ?? "", path: q.url ?? "", body, headers: q.headers });
      const [status, out] = this.reply(q.url ?? "", body);
      r.writeHead(status, { "Content-Type": "application/json" });
      r.end(JSON.stringify(out));
    });
  });

  private reply(path: string, body: any): [number, unknown] {
    if (this.fail) { return [this.fail.status, { detail: this.fail.detail }]; }
    const job = { id: "aaaaaaaaaaaa", kind: "", label: "", note: "bug", error: "", seconds: 1, result: null as ReviewResult | null, status: "running" };
    if (path === "/api/editor/status") { return [200, { api: 1, provider: "ollama", hosted: false, mode: "standard", models_ready: true, missing_models: [] }]; }
    if (path === "/api/editor/file" || path === "/api/editor/changes") { this.left = this.polls; this.cancelled = false; this.root = body.root; return [202, { ...job, status: "queued" }]; }
    if (path.endsWith("/cancel")) { this.cancelled = true; return [200, { cancelled: true }]; }
    if (path.startsWith("/api/editor/jobs/")) {
      if (this.cancelled) { return [200, { ...job, status: "cancelled" }]; }
      return --this.left >= 0 ? [200, job] : [200, { ...job, status: "done", result: result(this.root, this.findings) }];
    }
    if (path === "/api/editor/chat") { return [200, this.answer]; }
    return [404, { detail: "Not Found" }];
  }

  async start(): Promise<string> {
    await new Promise<void>((done) => this.server.listen(0, "127.0.0.1", done));
    return `http://127.0.0.1:${(this.server.address() as AddressInfo).port}`;
  }
  stop(): Promise<void> { this.server.closeAllConnections(); return new Promise((done) => this.server.close(() => done())); }
}
