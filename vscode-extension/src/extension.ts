/** Commands, status bar, review on save, and questions about a finding. */
import * as path from "node:path";
import * as vscode from "vscode";
import { Client, ServerError, type Changes, type Job, type Mode, type ReviewResult } from "./client";
import { CodeActions, fixFor, linesOf } from "./codeActions";
import { Diagnostics, filterNow, rangeOf } from "./diagnostics";
import { lineChange } from "./positions";
import { launch, Server } from "./server";
import { rows, Sidebar, type View } from "./sidebar";
import { safeMarkdown, Store } from "./store";

const LANGUAGES = new Set(["c", "cpp", "csharp", "go", "java", "javascript", "javascriptreact", "kotlin", "php", "python", "ruby", "rust", "scala", "shellscript", "sql", "swift", "typescript", "typescriptreact"]);

/** What the tests need from the running extension. */
export interface Api { store: Store; client: Client; view: () => View; idle: () => Promise<void> }

const conf = (): vscode.WorkspaceConfiguration => vscode.workspace.getConfiguration("codereview");
const message = (e: unknown): string => (e instanceof Error ? e.message : String(e));

export function activate(context: vscode.ExtensionContext): Api {
  const output = vscode.window.createOutputChannel("CodeReview");
  const client = new Client(() => conf().get<string>("serverUrl") ?? "", async () => context.secrets.get("apiKey"));
  const server = new Server(client, (t) => output.append(t));
  const store = new Store();
  const diagnostics = new Diagnostics(store);
  const sidebar = new Sidebar(context.extensionUri);
  const status = vscode.window.createStatusBarItem("codereview.status", vscode.StatusBarAlignment.Left, 0);
  status.name = "CodeReview Agent";
  status.command = `${Sidebar.id}.focus`;
  let view: View = { state: "empty", note: "", label: "", summary: "", notes: [], rows: [], hidden: 0 };
  let current: { stop: boolean; done: Promise<void> } | undefined;

  const refresh = (change: Partial<View> = {}): void => {
    view = { ...view, ...change };
    view.rows = rows(store, store.last?.root ?? "");
    view.hidden = store.hidden(filterNow());
    diagnostics.refresh();
    sidebar.show(view);
    const n = view.rows.length;
    const worst = view.rows[0]?.severity;
    status.text = view.state === "running" ? "$(sync~spin) CodeReview" : view.state === "error" ? "$(warning) CodeReview" : view.state === "empty" ? "$(search-fuzzy) CodeReview" : `$(${n ? "issues" : "pass"}) CodeReview: ${n}`;
    status.tooltip = view.state === "running" || view.state === "error" ? view.note : view.state === "empty" ? "Nothing reviewed yet" : `${view.label}: ${view.summary}`;
    status.backgroundColor = view.state !== "running" && (worst === "critical" || worst === "high") ? new vscode.ThemeColor("statusBarItem.errorBackground") : undefined;
    status.show();
  };

  /** A message with the way out when no server runs. */
  const failed = async (e: unknown, quiet = false): Promise<void> => {
    const text = message(e);
    output.appendLine(text);
    refresh({ state: "error", note: text });
    if (quiet) { return; }
    if (e instanceof ServerError && e.offline) {
      if (await vscode.window.showErrorMessage(text, "Start the Server") === "Start the Server") { await vscode.commands.executeCommand("codereview.startServer"); }
    } else { void vscode.window.showErrorMessage(`CodeReview: ${text}`); }
  };

  const idle = async (): Promise<void> => { while (current) { await current.done; } };

  const textOf = (file: string): readonly string[] => {
    const open = vscode.workspace.textDocuments.find((d) => d.uri.fsPath === file);
    return open ? linesOf(open) : [];
  };

  /** One review at a time: a new one stops the one that runs. */
  const run = async (label: string, only: string | undefined, start: () => Promise<Job>, quiet = false): Promise<void> => {
    if (current) { current.stop = true; await current.done; }
    let release = (): void => undefined;
    const mine = { stop: false, done: new Promise<void>((r) => { release = r; }) };
    current = mine;
    await vscode.commands.executeCommand("setContext", "codereview.running", true);
    refresh({ state: "running", note: "starting", label });
    try {
      const job = await client.wait(await start(), (j) => refresh({ note: `${j.note} (${Math.round(j.seconds)} s)` }), () => mine.stop);
      if (job.status === "done" && job.result) { await finished(job.result, only); }
      else if (job.status === "error") { throw new ServerError(job.error); }
      else { refresh({ state: store.last ? "done" : "empty", note: "" }); }
    } catch (e) {
      void failed(e, quiet);
    } finally {
      if (current === mine) { current = undefined; await vscode.commands.executeCommand("setContext", "codereview.running", false); }
      release();
    }
  };

  const finished = async (r: ReviewResult, only: string | undefined): Promise<void> => {
    const fileOf = (p: string): string => vscode.Uri.file(path.join(r.root, p)).fsPath;
    if (only === undefined) {
      for (const file of new Set(r.findings.map((f) => fileOf(f.path)))) { await vscode.workspace.openTextDocument(file).then(undefined, () => undefined); }
    }
    store.put(r, only, fileOf, textOf);
    for (const e of r.errors) { output.appendLine(e); }
    refresh({ state: "done", note: "", label: r.label, summary: r.summary, notes: [...r.notes, ...r.errors] });
  };

  const rootOf = (file: vscode.Uri): string => vscode.workspace.getWorkspaceFolder(file)?.uri.fsPath ?? path.dirname(file.fsPath);

  const reviewDocument = async (document: vscode.TextDocument, mode: Mode, quiet = false): Promise<void> => {
    const root = rootOf(document.uri);
    const relative = path.relative(root, document.uri.fsPath).split(path.sep).join("/");
    await run(relative, document.uri.fsPath, () => client.reviewFile(root, relative, document.getText(), mode), quiet);
  };

  const reviewChanges = async (kind: Changes): Promise<void> => {
    const active = vscode.window.activeTextEditor?.document.uri;
    const folder = (active && vscode.workspace.getWorkspaceFolder(active)) ?? (vscode.workspace.workspaceFolders?.length === 1 ? vscode.workspace.workspaceFolders[0] : await vscode.window.showWorkspaceFolderPick());
    if (!folder) { void vscode.window.showInformationMessage("CodeReview: open a folder first."); return; }
    const label = { staged: "staged changes", working: "uncommitted changes", branch: "this branch" }[kind];
    await run(label, undefined, () => client.reviewChanges(folder.uri.fsPath, kind, conf().get<string>("baseBranch") ?? "", conf().get<Mode>("mode") ?? "standard"));
  };

  // ---- questions: a comment thread at the finding -------------------------------------------------------------------------------------------
  const comments = vscode.comments.createCommentController("codereview", "CodeReview Agent");
  comments.options = { prompt: "Ask about this finding", placeHolder: "Why is this a problem? How else can I fix it?" };
  const threads = new Map<vscode.CommentThread, { review: string; number: number }>();
  const say = (author: string, text: string): vscode.Comment => ({ author: { name: author }, mode: vscode.CommentMode.Preview, body: author === "You" ? new vscode.MarkdownString().appendText(text) : new vscode.MarkdownString(safeMarkdown(text)) });

  const show = async (key: string): Promise<vscode.TextEditor | undefined> => {
    const x = store.get(key);
    if (!x) { return undefined; }
    try {
      const editor = await vscode.window.showTextDocument(vscode.Uri.file(x.file), { preview: true });
      const range = rangeOf(x, editor.document);
      editor.selection = new vscode.Selection(range.start, range.start);
      editor.revealRange(range, vscode.TextEditorRevealType.InCenterIfOutsideViewport);
      return editor;
    } catch { void vscode.window.showInformationMessage(`CodeReview: ${x.file} is not in the folder any more.`); return undefined; }
  };

  const register = (id: string, work: (...args: never[]) => unknown): void => { context.subscriptions.push(vscode.commands.registerCommand(id, work)); };

  register("codereview.reviewFile", async (uri?: vscode.Uri) => {
    const document = uri instanceof vscode.Uri ? await vscode.workspace.openTextDocument(uri) : vscode.window.activeTextEditor?.document;
    if (!document || document.uri.scheme !== "file") { void vscode.window.showInformationMessage("CodeReview: open a file first."); return; }
    await reviewDocument(document, conf().get<Mode>("mode") ?? "standard");
  });
  register("codereview.reviewStaged", () => reviewChanges("staged"));
  register("codereview.reviewWorking", () => reviewChanges("working"));
  register("codereview.reviewBranch", () => reviewChanges("branch"));
  register("codereview.cancel", () => { if (current) { current.stop = true; } });
  register("codereview.clear", () => {
    store.clear();
    for (const t of threads.keys()) { t.dispose(); }
    threads.clear();
    refresh({ state: "empty", note: "", label: "", summary: "", notes: [] });
  });
  register("codereview.open", (key: string) => show(key));

  register("codereview.applyFix", async (key: string) => {
    const x = store.get(key);
    if (!x) { return false; }
    const document = await vscode.workspace.openTextDocument(x.file);
    const edit = fixFor(x, document);
    if (!edit) { void vscode.window.showWarningMessage("CodeReview: the code was changed after the review, so the fix was not applied. Review the file again."); return false; }
    await show(key);
    const done = await vscode.workspace.applyEdit(edit);
    if (done) { store.remove(key); refresh(); }
    return done;
  });

  register("codereview.ask", async (key: string) => {
    const x = store.get(key);
    const editor = await show(key);
    if (!x || !editor) { return; }
    const known = [...threads].find(([, v]) => v.review === x.review && v.number === x.finding.number)?.[0];
    const thread = known ?? comments.createCommentThread(editor.document.uri, new vscode.Range(x.end, 0, x.end, 0), [say("CodeReview", "")]);
    if (!known) {
      thread.comments = [{ ...say("CodeReview", ""), body: new vscode.MarkdownString().appendText([x.finding.title, x.finding.message, x.finding.suggestion].filter(Boolean).join("\n\n")) }];
      thread.label = `Finding #${x.finding.number}`;
      threads.set(thread, { review: x.review, number: x.finding.number });
    }
    thread.collapsibleState = vscode.CommentThreadCollapsibleState.Expanded;
  });

  register("codereview.sendQuestion", async (reply: vscode.CommentReply) => {
    const about = threads.get(reply.thread);
    if (!about) { return; }
    const before = [...reply.thread.comments, say("You", reply.text)];
    reply.thread.comments = [...before, say("CodeReview", "Thinking …")];
    reply.thread.canReply = false;
    try {
      const a = await client.ask(about.review, `finding #${about.number}: ${reply.text}`);
      reply.thread.comments = [...before, say("CodeReview", a.answer)];
    } catch (e) {
      reply.thread.comments = [...before, say("CodeReview", message(e))];
    } finally { reply.thread.canReply = true; }
  });

  register("codereview.dismiss", async (key: string) => {
    const x = store.get(key);
    if (!x) { return; }
    const why = await vscode.window.showInputBox({ title: `Dismiss: ${x.finding.title}`, prompt: "Why is this not a problem? The finding stays away in later reviews of this project.", placeHolder: "the value is a constant", validateInput: (v) => (v.trim() ? undefined : "A reason is needed") });
    if (!why) { return; }
    try {
      const a = await client.ask(x.review, `ignore finding #${x.finding.number} because ${why.trim()}`);
      if (a.kind.startsWith("dismiss")) { store.remove(key); refresh(); }
      void vscode.window.showInformationMessage(`CodeReview: ${a.answer}`);
    } catch (e) { await failed(e); }
  });

  register("codereview.startServer", async () => {
    try {
      const found = await client.status().catch((e: unknown) => { if (e instanceof ServerError && e.offline) { return undefined; } throw e; });
      if (!found) {
        const provider = conf().get<string>("llmProvider") ?? "auto";
        const l = launch(conf().get<string>("agentPath") ?? "", conf().get<string>("pythonPath") ?? "", conf().get<string>("serverUrl") ?? "", provider);
        output.show(true);
        await vscode.window.withProgress({ location: vscode.ProgressLocation.Notification, title: "Starting the CodeReview server" }, () => server.start(l));
      }
      const s = await client.status();
      refresh({ state: store.last ? "done" : "empty", note: "" });
      const where = s.hosted ? `Your code goes to ${s.provider}.` : "Your code stays on this machine.";
      void vscode.window.showInformationMessage(`CodeReview server is ready (${s.provider}). ${where}${s.models_ready ? "" : ` Models are missing: ${s.missing_models.join(", ") || "Ollama does not answer"}; mode "static" works without them.`}`);
    } catch (e) {
      const set = message(e).includes("agentPath") ? "Open Settings" : undefined;
      refresh({ state: "error", note: message(e) });
      if (set && await vscode.window.showErrorMessage(`CodeReview: ${message(e)}`, set) === set) { await vscode.commands.executeCommand("workbench.action.openSettings", "codereview.agentPath"); }
      else if (!set) { void vscode.window.showErrorMessage(`CodeReview: ${message(e)}`); }
    }
  });
  register("codereview.stopServer", () => { void vscode.window.showInformationMessage(server.stop() ? "CodeReview server stopped." : "CodeReview: this window did not start a server."); });
  register("codereview.setApiKey", async () => {
    const key = await vscode.window.showInputBox({ title: "API key of the CodeReview server", password: true, prompt: "Only needed when the server has API_KEYS and AUTH_LOCALHOST_BYPASS=false. Empty: forget it." });
    if (key !== undefined) { await (key ? context.secrets.store("apiKey", key) : context.secrets.delete("apiKey")); }
  });

  // ---- review on save -----------------------------------------------------------------------------------------------------------------------
  const timers = new Map<string, NodeJS.Timeout>();
  context.subscriptions.push(
    output, status, diagnostics, comments,
    vscode.window.registerWebviewViewProvider(Sidebar.id, sidebar),
    vscode.languages.registerCodeActionsProvider({ scheme: "file" }, new CodeActions(store), CodeActions.metadata),
    vscode.workspace.onDidChangeTextDocument((e) => {
      const file = e.document.uri.fsPath;
      if (!e.contentChanges.length || e.document.uri.scheme !== "file") { return; }
      const after = linesOf(e.document);
      // Changes of one event do not overlap; from the bottom to the top, each one is in the lines the earlier ones left alone.
      const changes = [...e.contentChanges].sort((a, b) => b.range.start.compareTo(a.range.start));
      if (store.edited(file, changes.map((c) => lineChange(c.range.start, c.range.end, c.text, changes.length === 1 ? after : [])))) { refresh(); }
    }),
    vscode.workspace.onDidSaveTextDocument((d) => {
      if (!conf().get<boolean>("autoReviewOnSave") || d.uri.scheme !== "file" || !LANGUAGES.has(d.languageId) || !vscode.workspace.getWorkspaceFolder(d.uri)) { return; }
      const file = d.uri.fsPath;
      clearTimeout(timers.get(file));
      timers.set(file, setTimeout(() => {
        timers.delete(file);
        // Waits for a review that someone started, and never stops it.
        void idle().then(() => (d.isClosed ? undefined : reviewDocument(d, conf().get<Mode>("autoReviewMode") ?? "static", true)));
      }, Math.max(0, conf().get<number>("autoReviewDelay") ?? 2000)));
    }),
    vscode.workspace.onDidChangeConfiguration((e) => { if (e.affectsConfiguration("codereview")) { refresh(); } }),
    { dispose: () => { for (const t of timers.values()) { clearTimeout(t); } server.stop(); } },
  );
  refresh();
  return { store, client, view: () => view, idle };
}

export function deactivate(): void { /* everything is in context.subscriptions */ }
