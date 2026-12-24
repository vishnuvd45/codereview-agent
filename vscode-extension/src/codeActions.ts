/** The light bulb: apply a verified fix, ask about a finding, dismiss it. */
import * as vscode from "vscode";
import type { Edit } from "./client";
import { FindingDiagnostic, filterNow, rangeOf, toDiagnostic } from "./diagnostics";
import { editsNow } from "./positions";
import type { Shown, Store } from "./store";

export const linesOf = (document: vscode.TextDocument): string[] => document.getText().split(/\r\n|\r|\n/);

/** The edits of a fix as edits of the document. The text around them stays as it is. */
export function textEdits(document: vscode.TextDocument, edits: readonly Edit[]): vscode.TextEdit[] {
  const eol = document.eol === vscode.EndOfLine.CRLF ? "\r\n" : "\n";
  return edits.map((e) => {
    const text = e.replacement.split("\n").join(eol);
    const first = e.line - 1;
    if (e.end_line < e.line) {
      return first < document.lineCount ? vscode.TextEdit.insert(new vscode.Position(first, 0), text + eol) : vscode.TextEdit.insert(document.lineAt(document.lineCount - 1).range.end, eol + text);
    }
    const last = document.lineAt(e.end_line - 1);
    const lines = new vscode.Range(first, 0, last.lineNumber, last.range.end.character);
    if (text) { return vscode.TextEdit.replace(lines, text); }
    return vscode.TextEdit.delete(last.lineNumber + 1 < document.lineCount ? new vscode.Range(first, 0, last.lineNumber + 1, 0)
      : first ? new vscode.Range(document.lineAt(first - 1).range.end, last.range.end) : lines);
  });
}

/** The verified fix of a finding for the text as it is now; undefined when there is none or the text was changed. */
export function fixFor(x: Shown, document: vscode.TextDocument): vscode.WorkspaceEdit | undefined {
  const edits = editsNow(x, linesOf(document));
  if (!edits) { return undefined; }
  const all = new vscode.WorkspaceEdit();
  all.set(document.uri, textEdits(document, edits));
  return all;
}

export class CodeActions implements vscode.CodeActionProvider {
  static readonly metadata: vscode.CodeActionProviderMetadata = { providedCodeActionKinds: [vscode.CodeActionKind.QuickFix] };

  constructor(private readonly store: Store) {}

  provideCodeActions(document: vscode.TextDocument, range: vscode.Range | vscode.Selection, context: vscode.CodeActionContext): vscode.CodeAction[] {
    if (context.only && !context.only.contains(vscode.CodeActionKind.QuickFix)) { return []; }
    const out: vscode.CodeAction[] = [];
    for (const x of this.store.shown(filterNow(), document.uri.fsPath)) {
      if (x.changed || !rangeOf(x, document).intersection(range)) { continue; }
      const known = context.diagnostics.filter((d) => d instanceof FindingDiagnostic && d.key === x.key);
      const diagnostics = known.length ? known : [toDiagnostic(x, document)];
      const add = (title: string, command: string): vscode.CodeAction => {
        const a = new vscode.CodeAction(title, vscode.CodeActionKind.QuickFix);
        a.diagnostics = [...diagnostics];
        a.command = { command, title, arguments: [x.key] };
        out.push(a);
        return a;
      };
      if (fixFor(x, document)) { add(`Apply verified fix: ${x.finding.title}`, "codereview.applyFix").isPreferred = true; }
      add(`Ask about: ${x.finding.title}`, "codereview.ask");
      add(`Dismiss: ${x.finding.title}`, "codereview.dismiss");
    }
    return out;
  }
}
