/** Findings as squiggles and as entries of the Problems panel. */
import * as vscode from "vscode";
import { SEVERITIES, type Severity } from "./client";
import { explain, type Shown, type Store } from "./store";

export const SOURCE = "CodeReview";
const LEVEL: Record<Severity, vscode.DiagnosticSeverity> = {
  critical: vscode.DiagnosticSeverity.Error, high: vscode.DiagnosticSeverity.Error, medium: vscode.DiagnosticSeverity.Warning,
  low: vscode.DiagnosticSeverity.Information, info: vscode.DiagnosticSeverity.Hint,
};

/** A diagnostic that knows its finding, for the quick fixes. */
export class FindingDiagnostic extends vscode.Diagnostic {
  constructor(range: vscode.Range, readonly key: string, message: string, severity: vscode.DiagnosticSeverity) { super(range, message, severity); }
}

export function filterNow(): Severity[] {
  const chosen = vscode.workspace.getConfiguration("codereview").get<unknown>("severityFilter");
  return Array.isArray(chosen) ? SEVERITIES.filter((s) => chosen.includes(s)) : [...SEVERITIES];
}

/** From the first character of the first line to the end of the last one. */
export function rangeOf(x: { line: number; end: number }, document?: vscode.TextDocument): vscode.Range {
  if (!document) { return new vscode.Range(x.line, 0, x.end, 1000); }
  const first = document.lineAt(Math.min(x.line, document.lineCount - 1));
  const last = document.lineAt(Math.min(x.end, document.lineCount - 1));
  return new vscode.Range(first.lineNumber, first.firstNonWhitespaceCharacterIndex, last.lineNumber, last.range.end.character);
}

export function toDiagnostic(x: Shown, document?: vscode.TextDocument): FindingDiagnostic {
  const d = new FindingDiagnostic(rangeOf(x, document), x.key, explain(x.finding), LEVEL[x.finding.severity]);
  d.source = SOURCE;
  d.code = x.finding.severity;
  return d;
}

export class Diagnostics implements vscode.Disposable {
  private readonly collection = vscode.languages.createDiagnosticCollection("codereview");

  constructor(private readonly store: Store) {}

  /** A finding whose lines were edited loses its squiggle; the list still shows it as changed. */
  refresh(): void {
    const byFile = new Map<string, FindingDiagnostic[]>();
    const open = new Map(vscode.workspace.textDocuments.map((d) => [d.uri.fsPath, d]));
    for (const x of this.store.shown(filterNow())) {
      if (!x.changed) { byFile.set(x.file, [...(byFile.get(x.file) ?? []), toDiagnostic(x, open.get(x.file))]); }
    }
    this.collection.clear();
    this.collection.set([...byFile].map(([file, found]) => [vscode.Uri.file(file), found]));
  }

  dispose(): void { this.collection.dispose(); }
}
