import assert from "node:assert/strict";
import * as path from "node:path";
import { after, before, beforeEach, test } from "node:test";
import { Client, localUrl, ServerError } from "../../src/client";
import { applied, editsNow, lineChange, move, place } from "../../src/positions";
import { launch, Server } from "../../src/server";
import { safeMarkdown, Store } from "../../src/store";
import { Fake, finding, result } from "../fake";

const CODE = ["def find(db, q, name):", "    return db.execute(q % name)", "", "x = 1"];
let fake = new Fake();
let url = "";
before(async () => { url = await fake.start(); });
beforeEach(() => { fake.fail = undefined; fake.polls = 1; fake.seen.length = 0; });
after(() => fake.stop());
const client = (at = () => url): Client => new Client(at, async () => undefined, 5);

test("code goes only to this machine", async () => {
  for (const bad of ["http://evil.example:8000", "https://localhost.evil.example", "file:///x", "nonsense", "http://localhost@evil.example/"]) {
    assert.throws(() => localUrl(bad), ServerError);
    await assert.rejects(client(() => bad).reviewFile("/p", "a.py", "secret", "static"), /this machine|not an address/);
  }
  assert.equal(localUrl("http://localhost:8000/"), "http://localhost:8000");
  assert.equal(fake.seen.length, 0);
});

test("a review is asked for, waited for and returned", async () => {
  fake.polls = 3;
  const notes: string[] = [];
  const c = client();
  const job = await c.wait(await c.reviewFile("/p", "users.py", "code", "fast"), (j) => notes.push(j.status));
  assert.equal(job.status, "done");
  assert.equal(job.result?.findings[0]?.title, "SQL injection");
  assert.deepEqual(notes, ["queued", "running", "running", "running"]);
  assert.deepEqual(fake.seen[0]?.body, { root: "/p", path: "users.py", code: "code", mode: "fast" });
  assert.equal(fake.seen[0]?.headers["origin"], undefined);      // the server refuses web pages, which always send one
});

test("a stopped review is cancelled on the server", async () => {
  fake.polls = 1000;
  const c = client();
  const job = await c.wait(await c.reviewFile("/p", "users.py", "code", "fast"), () => undefined, () => true);
  assert.equal(job.status, "cancelled");
  assert.equal(fake.seen.filter((s) => s.path.endsWith("/cancel")).length, 1);
});

test("mistakes get a message", async () => {
  fake.fail = { status: 400, detail: "x.txt is not a source file" };
  await assert.rejects(client().reviewFile("/p", "x.txt", "a", "fast"), /not a source file/);
  fake.fail = { status: 404, detail: "Not Found" };
  await assert.rejects(client().status(), /update codereview-agent/);
  await assert.rejects(client(() => "http://127.0.0.1:1").status(), (e: ServerError) => e.offline && /No CodeReview Agent server/.test(e.message));
});

test("a finding is found again in another version of the text", () => {
  const f = finding();
  assert.deepEqual([place(f, CODE).line, place(f, CODE).changed], [1, false]);
  assert.deepEqual([place(f, ["import a", "", ...CODE]).line, place(f, ["import a", "", ...CODE]).changed], [3, false]);
  assert.equal(place(f, ["nothing", "of it"]).changed, true);
  assert.deepEqual([place(f, []).line, place(f, []).end, place(f, []).changed], [0, 0, true]);
});

/** Does an edit as an editor does, and returns the new lines and the change. */
function edit(lines: string[], from: [number, number], to: [number, number], text: string): { lines: string[]; change: ReturnType<typeof lineChange> } {
  const start = { line: from[0], character: from[1] }, end = { line: to[0], character: to[1] };
  const now = [...lines.slice(0, from[0]), ...(lines[from[0]]!.slice(0, from[1]) + text + lines[to[0]]!.slice(to[1])).split("\n"), ...lines.slice(to[0] + 1)];
  return { lines: now, change: lineChange(start, end, text, now) };
}

test("a finding moves with the text, and is marked when its own line changes", () => {
  const p = place(finding(), CODE);
  const cases: [string, [number, number], [number, number], string, number, boolean][] = [
    ["new line above, at the start of the line", [1, 0], [1, 0], "    # note\n", 2, false],
    ["enter at the end of the line above", [0, 22], [0, 22], "\n    a = 1", 2, false],
    ["line above deleted", [0, 0], [1, 0], "", 0, false],
    ["enter at the end of the finding's line", [1, 31], [1, 31], "\n", 1, false],
    ["edit below", [3, 4], [3, 5], "22", 1, false],
    ["edit in the line above", [0, 4], [0, 8], "look", 1, false],
    ["edit in the line", [1, 11], [1, 13], "conn", 1, true],
    ["enter in the middle of the line", [1, 10], [1, 10], "\n", 1, true],
    ["line replaced with text above", [0, 5], [1, 5], "x", 1, true],
  ];
  for (const [name, from, to, text, line, changed] of cases) {
    const r = edit(CODE, from, to, text);
    const q = move(p, r.change);
    assert.equal(q.changed, changed, name);
    if (!changed) { assert.equal(q.line, line, name); assert.equal(r.lines[q.line], CODE[1], name); }
  }
});

test("random edits: an unmarked finding is always on its own text", () => {
  let seed = 7;
  const rnd = (n: number): number => { seed = (seed * 1103515245 + 12345) % 2147483648; return Math.floor((seed / 2147483648) * n); };
  let kept = 0;
  for (let round = 0; round < 3000; round++) {
    let lines = Array.from({ length: 8 }, (_, i) => `line ${i} of ${round}`);
    const f = finding({ line: 4, end_line: 5, text: lines[3]! });
    const own = lines.slice(3, 5).join("\n");
    let p = place(f, lines);
    for (let k = 0; k < 3; k++) {
      const a = rnd(lines.length), b = Math.min(lines.length - 1, a + rnd(2));
      const from: [number, number] = [a, rnd(3) ? rnd(lines[a]!.length + 1) : 0], to: [number, number] = [b, b === a ? Math.max(from[1], rnd(lines[b]!.length + 1)) : rnd(2) ? 0 : rnd(lines[b]!.length + 1)];
      const r = edit(lines, from, to, ["", "\n", "x", "y\n", "\nz", "a\nb"][rnd(6)]!);
      p = move(p, r.change);
      lines = r.lines;
    }
    if (!p.changed) { kept++; assert.equal(lines.slice(p.line, p.end + 1).join("\n"), own); }
  }
  assert.ok(kept > 500, String(kept));
});

test("a fix is applied only to the text that was reviewed", () => {
  const f = finding({ fix: { verified_by: "test", diff: "", edits: [{ line: 1, end_line: 0, replacement: "import sql", text: "" }, { line: 2, end_line: 2, replacement: "    return safe(q, name)", text: CODE[1]! }] } });
  assert.deepEqual(applied(CODE, editsNow(place(f, CODE), CODE)!), ["import sql", CODE[0], "    return safe(q, name)", "", "x = 1"]);
  const longer = ["# a", ...CODE];
  assert.deepEqual(applied(longer, editsNow(place(f, longer), longer)!), ["# a", "import sql", CODE[0], "    return safe(q, name)", "", "x = 1"]);
  assert.equal(editsNow({ ...place(f, CODE), changed: true }, CODE), undefined);
  assert.equal(editsNow(place(f, CODE), [CODE[0]!, "    return other"]), undefined);
  assert.equal(editsNow(place(finding({ fix: null }), CODE), CODE), undefined);
  const drop = finding({ fix: { verified_by: "", diff: "", edits: [{ line: 2, end_line: 3, replacement: "", text: CODE.slice(1, 3).join("\n") }] } });
  assert.deepEqual(applied(CODE, editsNow(place(drop, CODE), CODE)!), [CODE[0], "x = 1"]);
});

test("the store keeps other files, filters and sorts", () => {
  const s = new Store();
  const fileOf = (p: string): string => path.join("/p", p);
  s.put(result("/p", [finding({ id: "low", severity: "low" }), finding(), finding({ id: "b", path: "b.py", severity: "critical" })]), undefined, fileOf, () => CODE);
  assert.deepEqual(s.shown(["critical", "high"]).map((x) => x.finding.id), ["b", "f1"]);
  assert.equal(s.hidden(["critical", "high"]), 1);
  s.put(result("/p", [finding({ id: "new" })]), fileOf("users.py"), fileOf, () => CODE);
  assert.deepEqual(s.shown(["critical", "high", "low"]).map((x) => x.finding.id), ["b", "new"]);
  assert.equal(s.edited(fileOf("users.py"), [{ from: 0, to: -1, count: 2 }]), true);
  assert.equal(s.shown(["high"])[0]?.line, 3);
  assert.equal(s.edited(fileOf("other.py"), [{ from: 0, to: 0, count: 2 }]), false);
});

test("a picture in an answer does not call a server", () => {
  assert.doesNotMatch(safeMarkdown("![x](https://evil.example/?a=1) and ! [y][z]"), /!\s*\[/);
  assert.equal(safeMarkdown("**ok** `a != b`"), "**ok** `a != b`");
});

test("the server is started from the agent's folder on this machine only", () => {
  const has = (...files: string[]) => (p: string) => files.includes(p);
  const main = path.join("/a", "app", "main.py");
  assert.throws(() => launch("", "", url, "auto"), /agentPath/);
  assert.throws(() => launch("/a", "", url, "auto", has()), /not a copy/);
  assert.throws(() => launch("/a", "", "http://10.0.0.1:8000", "auto", has(main)), /this machine/);
  const l = launch("/a", "", "http://localhost:8123", "auto", has(main, path.join("/a", "venv", "bin", "python")), false);
  assert.deepEqual([l.command, l.args.slice(-4), l.env], [path.join("/a", "venv", "bin", "python"), ["--host", "127.0.0.1", "--port", "8123"], {}]);
  assert.deepEqual(launch("/a", "py", url, "groq", has(main)).env, { LLM_PROVIDER: "groq" });
  assert.equal(launch("/a", "", url, "auto", has(main, path.join("/a", "venv", "Scripts", "python.exe")), true).command, path.join("/a", "venv", "Scripts", "python.exe"));
});

test("a server that does not start says so", async () => {
  const s = new Server(client(() => "http://127.0.0.1:1"), () => undefined);
  await assert.rejects(s.start({ command: "/does/not/exist", args: [], cwd: "/", env: {} }, 5), /did not start/);
  await assert.rejects(s.start({ command: process.execPath, args: ["-e", "process.exit(3)"], cwd: "/", env: {} }, 5), /code 3/);
  assert.equal(s.running, false);
});
