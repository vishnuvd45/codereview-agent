"""Unified diffs as data: which files changed, how, and exactly which lines.

`parse_diff` reads the output of `git diff` (also of GitHub's API and of plain `diff -u`):
- added, modified, deleted, renamed and copied files, mode-only changes, binary files;
- combined diffs of merge commits (`diff --cc`, `@@@ ... @@@`) and unmerged paths;
- quoted file names (`"a/caf\\303\\251.py"`), files without a newline at the end, CRLF content.

Hunk bodies are read by the line counts in their header, never by guessing from the first characters, so a removed SQL
comment (`--- note`) or an added line that starts with `++` is content and not a file header.

`ChangeContext` is what the review pipeline gets for one file of a change (core/graph.py): the change itself, what the
rest of the change does to code this file uses, and the changed lines. Diff text is untrusted data; prompts say so.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Literal

FileStatus = Literal["added", "modified", "deleted", "renamed", "copied", "mode", "unmerged"]
HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@ ?(.*)$")
COMBINED = re.compile(r"^(@@@+) ((?:-\d+(?:,\d+)? )+)\+(\d+)(?:,(\d+))? @@@+ ?(.*)$")
CONFLICT = re.compile(r"^(<{7}|>{7}|\|{7})( |$)|^={7}$")
ESCAPES = {"n": "\n", "t": "\t", "r": "\r", '"': '"', "\\": "\\", "a": "\a", "b": "\b", "f": "\f", "v": "\v"}


@dataclass(frozen=True)
class DiffLine:
    """One line of a hunk. `kind`: "+" added, "-" removed, " " unchanged. Line numbers are 1-based, None if absent."""
    kind: str
    text: str
    old: int | None
    new: int | None


@dataclass
class Hunk:
    old_start: int
    old_count: int
    new_start: int
    new_count: int
    section: str = ""                              # what git prints after the second @@: usually the function
    lines: list[DiffLine] = field(default_factory=list)
    kind: str = ""                                 # semantic | cosmetic | mixed (core/semantic_diff.py); "" = not analysed

    def header(self) -> str:
        return f"@@ -{self.old_start},{self.old_count} +{self.new_start},{self.new_count} @@" + (f" {self.section}" if self.section else "")


@dataclass
class FileChange:
    path: str                                      # name after the change (the old name for a deleted file)
    old_path: str = ""                             # name before the change ("" for a new file)
    status: FileStatus = "modified"
    hunks: list[Hunk] = field(default_factory=list)
    binary: bool = False
    combined: bool = False                         # from a merge commit

    @property
    def added(self) -> set[int]:
        """New-file line numbers that the change added or rewrote."""
        return {x.new for h in self.hunks for x in h.lines if x.kind == "+" and x.new}

    @property
    def additions(self) -> int:
        return sum(x.kind == "+" for h in self.hunks for x in h.lines)

    @property
    def deletions(self) -> int:
        return sum(x.kind == "-" for h in self.hunks for x in h.lines)

    @property
    def touched(self) -> set[int]:
        """Added lines, plus the lines next to code that was only removed: a deleted check changes the behaviour of the
        lines around it although no new line exists there."""
        out = set(self.added)
        for h in self.hunks:
            for i, x in enumerate(h.lines):
                if x.kind != "-":
                    continue
                j = i
                while j < len(h.lines) and h.lines[j].kind == "-":
                    j += 1
                k = i
                while k >= 0 and h.lines[k].kind == "-":
                    k -= 1
                if (j < len(h.lines) and h.lines[j].kind == "+") or (k >= 0 and h.lines[k].kind == "+"):
                    continue                       # replaced, not only removed: the added lines cover it
                out |= {y.new for y in (h.lines[j:j + 1] + (h.lines[k:k + 1] if k >= 0 else [])) if y.new}
        return out

    @property
    def patch(self) -> str:
        """The hunks as text, in the form GitHub's API returns for one file."""
        return "\n".join(line for h in self.hunks for line in [h.header(), *(x.kind + x.text for x in h.lines)])

    def around(self, start: int, end: int, context: int = 2, limit: int = 24) -> str:
        """Before/after text of the change near new-file lines start..end ("" when the change is not near them)."""
        out: list[str] = []
        for h in self.hunks:
            hit = [i for i, x in enumerate(h.lines) if x.new is not None and start <= x.new <= end]
            if not hit:
                continue
            lo, hi = hit[0], hit[-1]
            while lo > 0 and h.lines[lo - 1].kind == "-":     # the removed lines belong to the picture
                lo -= 1
            while hi + 1 < len(h.lines) and h.lines[hi + 1].kind == "-":
                hi += 1
            part = h.lines[max(0, lo - context):hi + 1 + context]
            if not any(x.kind != " " for x in part):
                continue
            if len(part) > limit:
                near = next(i for i, x in enumerate(part) if x.new is not None and x.new >= start)
                first = max(0, min(near - limit // 2, len(part) - limit))
                part = part[first:first + limit]
            rows = [f"{x.kind} {x.text}".rstrip() for x in part]
            while rows and rows[0] in ("", "+", "-"):         # blank lines at the edges say nothing
                rows.pop(0)
            while rows and rows[-1] in ("", "+", "-"):
                rows.pop()
            out += rows
        return "\n".join(out)

    def conflict_markers(self) -> list[int]:
        """New-file lines where the change adds a merge-conflict marker. `=======` alone is not one (it underlines
        headings), so a start or end marker must be there too."""
        hits = [x for h in self.hunks for x in h.lines if x.kind == "+" and x.new and CONFLICT.match(x.text)]
        return [x.new for x in hits if x.new] if any(x.text[0] in "<>" for x in hits) else []


@dataclass(frozen=True)
class ChangeContext:
    """What the agents are told about the change to the file they review."""
    block: str = ""                                # this file's hunks, numbered like the code listing
    elsewhere: str = ""                            # other files of the same change that matter to this one
    lines: frozenset[int] = frozenset()            # changed lines
    scope: tuple[tuple[int, int], ...] = ()        # line ranges the review is about; empty = the whole file
    removed: tuple[tuple[int, str], ...] = ()      # removed lines with the line of the new file they stood before
    logic: str = ""                                # what changed in the logic, in words (core/semantic_diff.py)
    complete: bool = True                          # False: `block` was cut because the diff is long

    def digest(self) -> str:
        """Part of the review-cache key: the same file with another diff is another review."""
        return hashlib.sha256(repr((self.block, self.elsewhere, sorted(self.lines), self.scope, self.removed, self.logic)).encode()).hexdigest()

    def in_scope(self, line: int, end_line: int) -> bool:
        return not self.scope or any(line <= b and a <= end_line for a, b in self.scope)


def unquote(name: str) -> str:
    """Git writes unusual file names in C style: "a/caf\\303\\251.py" (UTF-8 bytes in octal)."""
    if not (len(name) >= 2 and name[0] == '"' and name[-1] == '"'):
        return name
    out, i, body = bytearray(), 0, name[1:-1]
    while i < len(body):
        c = body[i]
        if c == "\\" and i + 1 < len(body):
            octal = re.match(r"[0-7]{3}", body[i + 1:])
            if octal:
                out.append(int(octal.group(0), 8) & 0xFF)
                i += 4
                continue
            out += ESCAPES.get(body[i + 1], body[i + 1]).encode()
            i += 2
            continue
        out += c.encode("utf-8", "replace")
        i += 1
    return out.decode("utf-8", "replace")


def _side(raw: str) -> str:
    """The path of a ---/+++ line without its a/ b/ prefix ("" for /dev/null)."""
    name = unquote(raw.split("\t")[0].rstrip("\r") if not raw.startswith('"') else raw.split("\t")[0])
    if name == "/dev/null":
        return ""
    return name[2:] if name[:2] in ("a/", "b/", "i/", "w/", "c/", "o/") else name


def _git_names(rest: str) -> tuple[str, str]:
    """Old and new path of `diff --git a/X b/Y`. Without quotes a name may hold spaces, so equal halves are tried first
    (only renames differ, and those have their own "rename from/to" lines)."""
    quoted = re.match(r'("(?:[^"\\]|\\.)*"|\S+) ("(?:[^"\\]|\\.)*"|\S+)$', rest) if '"' in rest else None
    if quoted:
        return _side(quoted.group(1)), _side(quoted.group(2))
    half = len(rest) // 2
    if len(rest) % 2 and rest[half] == " " and rest[:half][2:] == rest[half + 1:][2:]:
        return _side(rest[:half]), _side(rest[half + 1:])
    a, _, b = rest.partition(" b/")
    return _side(a), b


def _read_hunk(lines: list[str], i: int, m: re.Match[str]) -> tuple[Hunk, int]:
    old, new = int(m.group(1)), int(m.group(3))
    old_n, new_n = (int(g) if g is not None else 1 for g in (m.group(2), m.group(4)))
    h = Hunk(old, old_n, new, new_n, m.group(5).strip())
    while i < len(lines) and (old_n > 0 or new_n > 0):
        raw = lines[i]
        kind, text = (raw[0], raw[1:]) if raw else (" ", "")   # some tools drop the blank of an empty context line
        if kind == "\\":
            i += 1
            continue
        if kind not in " +-":
            break                                              # truncated diff: keep what is there
        if kind == "-":
            h.lines.append(DiffLine("-", text, old, None))
            old, old_n = old + 1, old_n - 1
        elif kind == "+":
            h.lines.append(DiffLine("+", text, None, new))
            new, new_n = new + 1, new_n - 1
        else:
            h.lines.append(DiffLine(" ", text, old, new))
            old, new, old_n, new_n = old + 1, new + 1, old_n - 1, new_n - 1
        i += 1
    return h, i


def _read_combined(lines: list[str], i: int, m: re.Match[str]) -> tuple[Hunk, int]:
    """A hunk of a merge: one column per parent. A line is new when any parent did not have it, removed when a column
    says "-". Old line numbers follow the first parent."""
    parents = len(m.group(1)) - 1
    first = re.match(r"-(\d+)(?:,(\d+))?", m.group(2))
    old, old_n = int(first.group(1)), int(first.group(2) or 1) if first else 1
    new, new_n = int(m.group(3)), int(m.group(4) or 1)
    h = Hunk(old, old_n, new, new_n, m.group(5).strip())
    left = new_n
    while i < len(lines):
        raw = lines[i]
        marks, text = raw[:parents], raw[parents:]
        if raw.startswith("\\"):
            i += 1
            continue
        if raw.startswith(("@@@", "diff ")) or (raw and set(marks) - set(" +-")) or (left <= 0 and "-" not in marks):
            break
        if "-" in marks:
            h.lines.append(DiffLine("-", text, old if marks[0] == "-" else None, None))
            old += marks[0] == "-"
        else:
            added = "+" in marks
            h.lines.append(DiffLine("+" if added else " ", text, None if marks[0:1] == "+" else old, new))
            old += marks[0:1] != "+"
            new, left = new + 1, left - 1
        i += 1
    return h, i


def parse_diff(text: str) -> list[FileChange]:
    """Every changed file of a unified diff, in the order of the diff. Text around the diff (a commit message from
    `git show`, a mail header from `git format-patch`) is ignored."""
    lines = text.split("\n")
    out: list[FileChange] = []
    cur: FileChange | None = None
    git = False                                               # inside a `diff --git` / `diff --cc` block
    i = 0
    while i < len(lines):
        raw = lines[i]
        i += 1
        if raw.startswith("diff --git "):
            old, new = _git_names(raw[11:].rstrip("\r"))
            cur, git = FileChange(new or old, old), True
            out.append(cur)
        elif raw.startswith(("diff --cc ", "diff --combined ")):
            name = _side(raw.split(" ", 2)[2].rstrip("\r"))
            cur, git = FileChange(name, name, combined=True), True
            out.append(cur)
        elif raw.startswith("* Unmerged path "):
            name = raw[16:].strip()
            cur, git = None, False
            out.append(FileChange(name, name, "unmerged"))
        elif raw.startswith("--- ") and i < len(lines) and lines[i].startswith("+++ "):
            old, new = _side(raw[4:]), _side(lines[i][4:])
            i += 1
            if not git or cur is None or cur.hunks:           # plain `diff -u` output has no "diff --git" line
                cur, git = FileChange(new or old, old), False
                out.append(cur)
            if new and old and cur.status not in ("renamed", "copied"):
                cur.path, cur.old_path = new, old
                if new != old and not git:
                    cur.status = "renamed"
            elif not old:
                cur.path, cur.old_path, cur.status = new or cur.path, "", "added"
            elif not new:
                cur.path, cur.old_path, cur.status = old, old, "deleted"
        elif cur is None:
            continue
        elif (m := HUNK.match(raw)):
            h, i = _read_hunk(lines, i, m)
            cur.hunks.append(h)
        elif (m := COMBINED.match(raw)):
            h, i = _read_combined(lines, i, m)
            cur.hunks.append(h)
        elif cur.hunks:
            continue
        elif raw.startswith("new file mode"):
            cur.status, cur.old_path = "added", ""
        elif raw.startswith("deleted file mode"):
            cur.status, cur.path = "deleted", cur.old_path or cur.path
        elif raw.startswith(("rename from ", "copy from ")):
            cur.old_path = unquote(raw.split(" from ", 1)[1].rstrip("\r"))
        elif raw.startswith(("rename to ", "copy to ")):
            cur.path = unquote(raw.split(" to ", 1)[1].rstrip("\r"))
            cur.status = "renamed" if raw.startswith("rename") else "copied"
        elif raw.startswith("new mode") and cur.status == "modified":
            cur.status = "mode"
        elif raw.startswith(("Binary files ", "GIT binary patch")):
            cur.binary = True
    for c in out:
        if c.status == "mode" and (c.hunks or c.binary):      # mode change and new content
            c.status = "modified"
    return out


def removed_lines(change: FileChange) -> tuple[tuple[int, str], ...]:
    """Every removed line with the line number of the new file it stood before."""
    out = []
    for h in change.hunks:
        after = h.new_start + h.new_count
        waiting: list[str] = []
        for x in h.lines:
            if x.new is None:
                waiting.append(x.text)
                continue
            out += [(x.new, t) for t in waiting]
            waiting = []
        out += [(max(1, after), t) for t in waiting]
    return tuple(out)


def numbered_hunks(change: FileChange, max_chars: int = 3500) -> str:
    """The change for a prompt: new-file line numbers for kept and added lines, none for removed ones."""
    out: list[str] = []
    used = 0
    for h in change.hunks:
        note = "  (only layout, comments or names changed here)" if h.kind == "cosmetic" else ""
        rows = [f"@@ {h.section}{note}".rstrip()] + [f"{x.new if x.new else '':>4} {x.kind} {x.text}".rstrip() for x in h.lines]
        for row in rows:
            used += len(row) + 1
            if used > max_chars:
                out.append("... (rest of the change left out: size limit)")
                return "\n".join(out)
            out.append(row)
    return "\n".join(out)
