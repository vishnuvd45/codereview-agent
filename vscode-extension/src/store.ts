/** The findings of the last reviews, kept in place while the text is edited. No VS Code types here, so that it is tested with plain Node. */
import type { Finding, ReviewResult, Severity } from "./client";
import { move, place, type LineChange, type Placed } from "./positions";

/** One finding on the screen. `key` names it in messages between the parts of the extension. */
export interface Shown extends Placed { key: string; file: string; review: string }

const RANK: Record<Severity, number> = { critical: 0, high: 1, medium: 2, low: 3, info: 4 };

export class Store {
  private items: Shown[] = [];
  last: ReviewResult | undefined;

  /** A review of one file replaces what was known about that file; a review of changes replaces everything. `linesOf`: the text now. */
  put(result: ReviewResult, only: string | undefined, fileOf: (path: string) => string, linesOf: (file: string) => readonly string[]): void {
    this.last = result;
    this.items = only === undefined ? [] : this.items.filter((x) => x.file !== only);
    const texts = new Map<string, readonly string[]>();
    for (const f of result.findings) {
      const file = fileOf(f.path);
      if (!texts.has(file)) { texts.set(file, linesOf(file)); }
      this.items.push({ ...place(f, texts.get(file)!), key: `${result.review_id}/${f.path}/${f.id}`, file, review: result.review_id });
    }
  }

  edited(file: string, changes: readonly LineChange[]): boolean {
    let touched = false;
    this.items = this.items.map((x) => {
      if (x.file !== file) { return x; }
      const next = changes.reduce<Placed>((p, c) => move(p, c), x);
      touched ||= next !== x;
      return next === x ? x : { ...x, ...next };
    });
    return touched;
  }

  remove(key: string): void { this.items = this.items.filter((x) => x.key !== key); }
  forget(file: string): void { this.items = this.items.filter((x) => x.file !== file); }
  clear(): void { this.items = []; this.last = undefined; }
  get(key: string): Shown | undefined { return this.items.find((x) => x.key === key); }

  /** The worst first, then by file and line. */
  shown(filter: readonly Severity[], file?: string): Shown[] {
    return this.items.filter((x) => (file === undefined || x.file === file) && filter.includes(x.finding.severity))
      .sort((a, b) => RANK[a.finding.severity] - RANK[b.finding.severity] || a.file.localeCompare(b.file) || a.line - b.line);
  }

  hidden(filter: readonly Severity[]): number { return this.items.length - this.shown(filter).length; }
}

/** Plain text for a hover or a message: what it is, why, and what proves it. */
export function explain(f: Finding): string {
  const facts = [f.verified ? "proven" : "", f.cwe, f.rule].filter(Boolean).join(", ");
  return [`${f.title}${facts ? ` (${facts})` : ""}`, f.message, f.suggestion ? `Suggestion: ${f.suggestion}` : ""].filter(Boolean).join("\n");
}

/** An answer can repeat text of the reviewed code. A picture in it would call a server that the code chose, so pictures are shown as text. */
export function safeMarkdown(text: string): string { return text.replace(/!(?=\s*\[)/g, "&#33;\u200b"); }
