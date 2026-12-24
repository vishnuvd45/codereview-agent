/** Where a finding is after the text was edited. No VS Code types here, so that it is tested with plain Node. */
import type { Edit, Finding } from "./client";

/** A finding in the editor. `line` and `end` count from 0. `changed`: its lines were edited after the review, so it may be out of date. */
export interface Placed { finding: Finding; line: number; end: number; changed: boolean }

/** Lines from..to (counted from 0, both included) became `count` lines. */
export interface LineChange { from: number; to: number; count: number }

/** The change of an edit from (line, character) to (line, character), as whole lines. An edit that only puts new lines in front of a line or behind
 * it does not change that line. `after`: the lines of the text after the edit. */
export function lineChange(start: { line: number; character: number }, end: { line: number; character: number }, text: string, after: readonly string[]): LineChange {
  const parts = text.split(/\r\n|\r|\n/);
  const added = parts.length - 1;
  if (start.character === 0 && end.character === 0 && (added === 0 ? text === "" : parts[added] === "")) { return { from: start.line, to: end.line - 1, count: added }; }
  const rest = (after[start.line + added] ?? "").length - parts[added]!.length - (added ? 0 : start.character);
  if (added && parts[0] === "" && rest === 0 && start.line === end.line && start.character === end.character) { return { from: start.line + 1, to: start.line, count: added }; }
  return { from: start.line, to: end.line, count: added + 1 };
}

const same = (a: string | undefined, b: string): boolean => a !== undefined && a.trimEnd() === b.trimEnd();

/** The review may be of another text than the one in the editor (the staged version of a file): look for the finding's line nearby. */
export function place(finding: Finding, lines: readonly string[]): Placed {
  const at = Math.max(0, finding.line - 1);
  const length = Math.max(0, finding.end_line - finding.line);
  const found = (line: number, changed: boolean): Placed => ({ finding, line, end: Math.min(line + length, Math.max(0, lines.length - 1)), changed });
  if (!finding.text.trim() || same(lines[at], finding.text)) { return found(Math.min(at, Math.max(0, lines.length - 1)), at >= lines.length); }
  for (let d = 1; d < lines.length; d++) {
    if (same(lines[at - d], finding.text)) { return found(at - d, false); }
    if (same(lines[at + d], finding.text)) { return found(at + d, false); }
  }
  return found(Math.min(at, Math.max(0, lines.length - 1)), true);
}

/** Moves a finding with the text around it. */
export function move(p: Placed, c: LineChange): Placed {
  if (c.from > p.end) { return p; }
  const delta = c.count - (c.to - c.from + 1);
  if (c.to < p.line) { return delta ? { ...p, line: p.line + delta, end: p.end + delta } : p; }
  return { ...p, end: Math.max(p.line, p.end + delta), changed: true };
}

/** The verified edits at the finding's present place, or undefined when the text there is no longer the one that was reviewed. */
export function editsNow(p: Placed, lines: readonly string[]): Edit[] | undefined {
  if (!p.finding.fix || p.changed) { return undefined; }
  const shift = p.line - (p.finding.line - 1);
  const out: Edit[] = [];
  for (const e of p.finding.fix.edits) {
    const insert = e.end_line < e.line;
    // An edit far above the finding (an import) stays where it was when only the lines between them moved.
    const start = [e.line - 1 + shift, e.line - 1].find((at) => at >= 0 && (insert ? at <= lines.length : lines.slice(at, at + e.end_line - e.line + 1).join("\n") === e.text));
    if (start === undefined) { return undefined; }
    out.push({ ...e, line: start + 1, end_line: start + 1 + (e.end_line - e.line) });
  }
  return out;
}

/** The text after the edits, as core/apply_fixes.py does it. */
export function applied(lines: readonly string[], edits: readonly Edit[]): string[] {
  const out = [...lines];
  for (const e of [...edits].sort((a, b) => b.line - a.line)) {
    const insert = e.end_line < e.line;
    out.splice(e.line - 1, insert ? 0 : e.end_line - e.line + 1, ...(e.replacement || insert ? e.replacement.split("\n") : []));
  }
  return out;
}
