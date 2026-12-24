import * as assert from "node:assert/strict";
import * as fs from "node:fs";
import * as path from "node:path";
import * as vscode from "vscode";
import type { Api } from "../../src/extension";
import { Fake, finding } from "../fake";

const CODE = "def find(db, q, name):\n    return db.execute(q % name)\n";
const FIXED = "def find(db, q, name):\n    return db.execute(q, (name,))\n";
const fake = new Fake();
const file = (): vscode.Uri => vscode.Uri.joinPath(vscode.workspace.workspaceFolders![0]!.uri, "users.py");
const set = (key: string, value: unknown): Thenable<void> => vscode.workspace.getConfiguration("codereview").update(key, value, vscode.ConfigurationTarget.Global);
let api: Api;

async function until(what: string, ok: () => boolean): Promise<void> {
  for (let i = 0; i < 100; i++) { if (ok()) { return; } await new Promise((done) => setTimeout(done, 100)); }
  throw new Error(`did not happen in 10 seconds: ${what}`);
}

/** A fresh file in the editor, without findings. */
async function open(): Promise<vscode.TextEditor> {
  await vscode.commands.executeCommand("workbench.action.revertAndCloseActiveEditor");
  fs.writeFileSync(file().fsPath, CODE);
  await vscode.commands.executeCommand("codereview.clear");
  const editor = await vscode.window.showTextDocument(file());
  await until("the file is as on disk", () => editor.document.getText() === CODE);
  fake.fail = undefined; fake.polls = 1; fake.seen.length = 0; fake.findings = [finding()];
  return editor;
}

const problems = (): vscode.Diagnostic[] => vscode.languages.getDiagnostics(file()).filter((d) => d.source === "CodeReview");
const bulb = async (editor: vscode.TextEditor): Promise<vscode.CodeAction[]> =>
  (await vscode.commands.executeCommand<vscode.CodeAction[]>("vscode.executeCodeActionProvider", editor.document.uri, new vscode.Range(1, 6, 1, 6))).filter((a) => /^(Apply verified fix|Ask about|Dismiss)/.test(a.title));

export const tests: [string, () => Promise<void>][] = [
  ["the commands are registered", async () => {
    const own = vscode.extensions.getExtension<Api>("vishnuvd45.codereview-agent");
    assert.ok(own);
    api = await own.activate();
    await set("serverUrl", await fake.start());
    const all = new Set(await vscode.commands.getCommands(true));
    for (const c of own.packageJSON.contributes.commands as { command: string }[]) { assert.ok(all.has(c.command), c.command); }
  }],
  ["a review shows the finding at its line", async () => {
    await open();
    await vscode.commands.executeCommand("codereview.reviewFile");
    const [d] = problems();
    assert.equal(problems().length, 1);
    assert.equal(d!.severity, vscode.DiagnosticSeverity.Error);
    assert.deepEqual([d!.range.start.line, d!.range.start.character, d!.range.end.line, d!.range.end.character], [1, 4, 1, 31]);
    assert.match(d!.message, /SQL injection.*CWE-89[\s\S]*goes into the SQL text/);
    assert.equal(fake.seen[0]!.body.path, "users.py");
    assert.equal(fake.seen[0]!.body.code, CODE);
    assert.equal(api.view().rows.length, 1);
  }],
  ["the text of the editor is sent, not the file on disk", async () => {
    const editor = await open();
    await editor.edit((e) => e.insert(new vscode.Position(0, 0), "# new\n"));
    await vscode.commands.executeCommand("codereview.reviewFile");
    assert.equal(fake.seen[0]!.body.code, "# new\n" + CODE);
    assert.equal(problems()[0]!.range.start.line, 2);        // the fake answers for the old text: the line is found again
  }],
  ["the severity filter", async () => {
    await open();
    fake.findings = [finding(), finding({ id: "f2", number: 2, severity: "low", title: "Name" })];
    await vscode.commands.executeCommand("codereview.reviewFile");
    assert.equal(problems().length, 1);
    await set("severityFilter", ["low"]);
    await until("the filter works", () => problems().length === 1 && problems()[0]!.severity === vscode.DiagnosticSeverity.Information);
    assert.equal(api.view().hidden, 1);
    await set("severityFilter", undefined);
  }],
  ["the light bulb applies the verified fix, and undo brings the code back", async () => {
    const editor = await open();
    await vscode.commands.executeCommand("codereview.reviewFile");
    const actions = await bulb(editor);
    assert.deepEqual(actions.map((a) => a.title.split(":")[0]), ["Apply verified fix", "Ask about", "Dismiss"]);
    await vscode.commands.executeCommand(actions[0]!.command!.command, ...actions[0]!.command!.arguments!);
    assert.equal(editor.document.getText(), FIXED);
    assert.equal(problems().length, 0);
    await vscode.commands.executeCommand("undo");
    assert.equal(editor.document.getText(), CODE);
  }],
  ["a squiggle moves with the text; an edited line has none and gets no fix", async () => {
    const editor = await open();
    await vscode.commands.executeCommand("codereview.reviewFile");
    await editor.edit((e) => e.insert(new vscode.Position(0, 0), "import a\nimport b\n"));
    await until("the squiggle moved", () => problems()[0]?.range.start.line === 3);
    const key = api.view().rows[0]!.key;
    await editor.edit((e) => e.insert(new vscode.Position(3, 11), "my_"));
    await until("the squiggle is gone", () => problems().length === 0);
    assert.equal(api.view().rows[0]!.changed, true);
    const before = editor.document.getText();
    void vscode.commands.executeCommand("codereview.applyFix", key);
    await new Promise((done) => setTimeout(done, 500));
    assert.equal(editor.document.getText(), before);
  }],
  ["Windows line ends stay", async () => {
    const editor = await open();
    await editor.edit((e) => e.setEndOfLine(vscode.EndOfLine.CRLF));
    fake.findings = [finding({ fix: { verified_by: "test", diff: "", edits: [{ line: 1, end_line: 0, replacement: "import a\nimport b", text: "" }, { line: 2, end_line: 2, replacement: "    x = 1\n    return x", text: "    return db.execute(q % name)" }] } })];
    await vscode.commands.executeCommand("codereview.reviewFile");
    const [fix] = await bulb(editor);
    await vscode.commands.executeCommand(fix!.command!.command, ...fix!.command!.arguments!);
    assert.equal(editor.document.getText(), "import a\r\nimport b\r\ndef find(db, q, name):\r\n    x = 1\r\n    return x\r\n");
  }],
  ["staged and branch reviews", async () => {
    await open();
    await vscode.commands.executeCommand("codereview.reviewStaged");
    assert.deepEqual([fake.seen[0]!.path, fake.seen[0]!.body.kind], ["/api/editor/changes", "staged"]);
    assert.equal(problems().length, 1);
    await set("baseBranch", "develop");
    fake.seen.length = 0;
    await vscode.commands.executeCommand("codereview.reviewBranch");
    assert.deepEqual([fake.seen[0]!.body.kind, fake.seen[0]!.body.base], ["branch", "develop"]);
    await set("baseBranch", undefined);
  }],
  ["review on save waits, and is off by default", async () => {
    const editor = await open();
    await editor.edit((e) => e.insert(new vscode.Position(0, 0), "# a\n"));
    await editor.document.save();
    await new Promise((done) => setTimeout(done, 400));
    assert.equal(fake.seen.length, 0);
    await set("autoReviewOnSave", true);
    await set("autoReviewDelay", 300);
    for (const text of ["# b\n", "# c\n"]) { await editor.edit((e) => e.insert(new vscode.Position(0, 0), text)); await editor.document.save(); }
    await until("the review on save ran", () => problems().length === 1);
    const started = fake.seen.filter((s) => s.path === "/api/editor/file");
    assert.equal(started.length, 1);
    assert.equal(started[0]!.body.mode, "static");
    await set("autoReviewOnSave", undefined);
    await set("autoReviewDelay", undefined);
  }],
  ["a review can be stopped", async () => {
    await open();
    fake.polls = 10_000;
    const running = vscode.commands.executeCommand("codereview.reviewFile");
    await until("it runs", () => api.view().note.startsWith("bug"));
    await vscode.commands.executeCommand("codereview.cancel");
    await running;
    assert.equal(problems().length, 0);
    assert.equal(api.view().state, "empty");
  }],
  ["a message of the server is shown", async () => {
    await open();
    fake.fail = { status: 400, detail: "the file is empty" };
    await vscode.commands.executeCommand("codereview.reviewFile");
    assert.deepEqual([api.view().state, api.view().note], ["error", "the file is empty"]);
  }],
  ["the list opens in the side bar and jumps to a finding", async () => {
    await open();
    await vscode.commands.executeCommand("codereview.reviewFile");
    await vscode.commands.executeCommand("codereview.findings.focus");
    await vscode.commands.executeCommand("codereview.open", api.view().rows[0]!.key);
    assert.equal(vscode.window.activeTextEditor?.selection.active.line, 1);
    assert.equal(path.basename(vscode.window.activeTextEditor!.document.fileName), "users.py");
    await vscode.commands.executeCommand("codereview.ask", api.view().rows[0]!.key);
    await set("serverUrl", undefined);
    await fake.stop();
  }],
];
