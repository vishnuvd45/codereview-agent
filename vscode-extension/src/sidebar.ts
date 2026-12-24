/** The list of findings in the side bar. The page shows text only: titles and code can come from a repository that nobody checked. */
import { randomBytes } from "node:crypto";
import * as path from "node:path";
import * as vscode from "vscode";
import { filterNow } from "./diagnostics";
import type { Store } from "./store";

export interface Row { key: string; severity: string; title: string; message: string; file: string; line: number; verified: boolean; changed: boolean; fix: boolean; facts: string }
export interface View { state: "empty" | "running" | "done" | "error"; note: string; label: string; summary: string; notes: string[]; rows: Row[]; hidden: number }

export function rows(store: Store, root: string): Row[] {
  return store.shown(filterNow()).map((x) => ({
    key: x.key, severity: x.finding.severity, title: x.finding.title, message: x.finding.message, file: root ? path.relative(root, x.file).split(path.sep).join("/") : x.file, line: x.line + 1,
    verified: x.finding.verified, changed: x.changed, fix: Boolean(x.finding.fix) && !x.changed, facts: [x.finding.cwe, x.finding.rule].filter(Boolean).join(" · "),
  }));
}

const COMMANDS: Record<string, string> = {
  open: "codereview.open", fix: "codereview.applyFix", ask: "codereview.ask", dismiss: "codereview.dismiss", file: "codereview.reviewFile",
  staged: "codereview.reviewStaged", branch: "codereview.reviewBranch", start: "codereview.startServer",
};

export class Sidebar implements vscode.WebviewViewProvider {
  static readonly id = "codereview.findings";
  private view: vscode.WebviewView | undefined;
  private state: View = { state: "empty", note: "", label: "", summary: "", notes: [], rows: [], hidden: 0 };

  constructor(private readonly folder: vscode.Uri) {}

  resolveWebviewView(view: vscode.WebviewView): void {
    this.view = view;
    view.webview.options = { enableScripts: true, localResourceRoots: [vscode.Uri.joinPath(this.folder, "media")] };
    view.webview.html = this.html(view.webview);
    view.webview.onDidReceiveMessage((m: { do?: string; key?: string }) => {
      if (m.do === "ready") { this.send(); return; }
      const command = m.do && Object.hasOwn(COMMANDS, m.do) ? COMMANDS[m.do] : undefined;
      if (command) { void vscode.commands.executeCommand(command, ...(typeof m.key === "string" ? [m.key] : [])); }
    });
    view.onDidDispose(() => { this.view = undefined; });
    view.onDidChangeVisibility(() => this.send());
    this.send();
  }

  show(state: View): void { this.state = state; this.send(); }

  private send(): void {
    if (!this.view) { return; }
    void this.view.webview.postMessage(this.state);
    this.view.badge = this.state.rows.length ? { value: this.state.rows.length, tooltip: `${this.state.rows.length} findings` } : undefined;
  }

  private html(webview: vscode.Webview): string {
    const nonce = randomBytes(16).toString("hex");
    const of = (name: string): vscode.Uri => webview.asWebviewUri(vscode.Uri.joinPath(this.folder, "media", name));
    return `<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src ${webview.cspSource}; script-src 'nonce-${nonce}'">
<meta name="viewport" content="width=device-width, initial-scale=1"><link rel="stylesheet" href="${of("sidebar.css")}"></head>
<body><main id="main" aria-live="polite"></main><script nonce="${nonce}" src="${of("sidebar.js")}"></script></body></html>`;
  }
}
