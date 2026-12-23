"""Long files: every line reaches the model, in parts when the file is longer than one request can hold.

A request has a fixed size (LLM_NUM_CTX for local models). A file that fits is sent whole. A longer one is split into
parts, one request per part:

- the parts together cover every line of the file, and each line is shown in full;
- a part starts at a function or class when there is one nearby; where a function has to be cut, the next part repeats
  the last OVERLAP lines;
- line numbers are those of the file, and each part carries an outline of the rest (the header it sits in, the imports
  and definitions it uses), so the model knows what the other parts define.

`around` is for agents whose lines are already known (fix, test writer, test judge): the whole file when it fits, otherwise
as many lines around those as the request can hold.

Sizes are counted in tokens with `tokens`, an estimate on the safe side: compared with the tokenizers of GPT-4 (which Qwen's is built on,
with one token per digit) and Llama 3 on 108 texts, it was never more than a few tokens too low.
"""
from __future__ import annotations

import math
import re
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from core.code_utils import numbered

OVERLAP = 10                 # lines repeated when a part ends inside a function
MIN_ROOM = 500               # tokens of code per part, whatever else the prompt holds
OUTLINE_SHARE = 0.2          # of the room for code
OUTLINE_MAX = 900            # tokens
LONG_LINE = 2000             # characters; a longer line is shown in pieces under the same number
MARGIN = 128                 # tokens the chat template adds

PIECES = re.compile(r"([A-Za-z]+)|(\d)|(\n)|([^\S\n]+)|([!-/:-@\[-`{-~])|(.)", re.S)
SIGNATURE = re.compile(r"^\s*(?:@\w|def |async def |class |interface |type |struct |enum |trait |impl |module |function |async function |func |fn |"
                       r"public |private |protected |internal |static |export |abstract |sub )")
NAMES = re.compile(r"[A-Za-z_$][\w$]{2,}")
DEFINED = re.compile(r"([\w$]+)\s*(?:<[^>]*>)?\s*[({:=]")      # the name before the bracket or colon of a definition
IMPORT = re.compile(r"^\s*(?:import\b|from\b.+\bimport\b|const .+=\s*require\(|#include|using |use |require|package )")


def tokens(text: str) -> int:
    """Tokens of a text, estimated on the safe side (code has more tokens per character than prose)."""
    n = 0.0
    for m in PIECES.finditer(text):
        kind, size = m.lastindex, m.end() - m.start()
        if kind == 1:                              # long letter runs are names first, then hashes and base64
            n += 1 if size <= 6 else 1 + (size - 6) / 5 if size <= 24 else size / 2.5
        elif kind == 4:
            n += 0.25 if size == 1 else 1
        else:
            n += {2: 1, 3: 0.5, 5: 0.8, 6: 1.35}[kind or 6]
    return math.ceil(n * 1.05)


def capacity(client: Any) -> int:
    """Tokens a prompt for this client may have, after the space for the answer."""
    own = getattr(client, "prompt_capacity", None)
    if callable(own):
        return own()
    from app.config import get_settings
    return max(1024, get_settings().llm_num_ctx - 1600 - MARGIN)


@dataclass(frozen=True)
class Row:
    line: int
    text: str
    cost: int
    blank: bool
    indent: int


@dataclass(frozen=True)
class Part:
    """One request's share of a file."""
    start: int
    end: int
    number: int = 1
    total: int = 1
    listing: str = ""
    lines: int = 0             # of the whole file
    brief: bool = False        # a diff is given as line numbers and removed lines, because file and diff do not fit together
    removed_room: int = 0      # tokens for the removed lines at one place (brief only)

    @property
    def whole(self) -> bool:
        return self.total == 1

    def holds(self, line: int) -> bool:
        return self.start <= line <= self.end

    def __str__(self) -> str:
        return f"part {self.number} of {self.total}, lines {self.start}-{self.end}"


def whole_file(code: str) -> Part:
    n = code.rstrip("\n").count("\n") + 1
    return Part(1, n, listing=numbered(code), lines=n)


def _rows(code: str, width: int, extra: Mapping[int, int]) -> list[Row]:
    out = []
    for i, line in enumerate(code.rstrip("\n").split("\n"), start=1):
        indent = len(line) - len(line.lstrip())
        pieces = [line] if len(line) <= width else [line[k:k + width] for k in range(0, len(line), width - min(80, width // 4))]
        for k, piece in enumerate(pieces):
            cost = tokens(f"{i:>4}| {piece}\n") + (extra.get(i, 0) if k == 0 else 0)
            out.append(Row(i, piece, cost, not line.strip(), indent))
    return out


def _squeeze(rows: list[Row]) -> list[Row]:
    """Long runs of empty lines cost nothing (a file known only from its diff is empty between the hunks)."""
    out: list[Row] = []
    i = 0
    while i < len(rows):
        j = i
        while j < len(rows) and rows[j].blank:
            j += 1
        out += rows[i:j] if j - i <= 5 else [Row(r.line, r.text, 0, True, 0) for r in rows[i:j]]
        if j == i:
            out.append(rows[i])
            j += 1
        i = j
    return out


def _cut(rows: Sequence[Row], lo: int, hi: int) -> tuple[int, bool]:
    """The best row to start the next part at, between lo and hi, and whether nothing is cut there (a top-level start)."""
    def rank(k: int) -> tuple[int, int, int]:
        r, before = rows[k], rows[k - 1]
        if r.blank or r.line == before.line:
            return 3, 0, -k
        if before.blank and r.indent == 0:
            return 0, 0, -k
        return (1 if before.blank else 2), r.indent, -k
    best = min(range(lo, hi + 1), key=rank)
    return best, rank(best)[0] == 0 and not rows[best].text.startswith((")", "}", "]"))


def _ranges(rows: Sequence[Row], room: int, max_lines: int) -> list[tuple[int, int]]:
    """Row ranges [a, b) that cover all rows, each within the room."""
    out, a, n = [], 0, len(rows)
    while a < n:
        used = count = 0
        b = a
        while b < n and (b == a or used + rows[b].cost <= room and count < max_lines):
            used += rows[b].cost
            count += rows[b].cost > 0
            b += 1
        if b >= n:
            out.append((a, n))
            break
        # as few parts as possible, about equally long, instead of full ones and a rest of three lines
        left = sum(r.cost for r in rows[a:])
        parts = max(2, math.ceil(left / room), math.ceil(sum(r.cost > 0 for r in rows[a:]) / max_lines))
        goal, target, spent = left / parts, a, 0
        while target < b and spent < goal:
            spent += rows[target].cost
            target += 1
        lo = max(a + 1, min(b, a + (target - a) * 3 // 4))
        cut, clean = _cut(rows, lo, max(lo, min(b, target + (target - a) // 4)))
        out.append((a, cut))
        a = cut if clean else max(a + 1, cut - min(OVERLAP, (cut - a) // 4))
    return out


def _bracket_end(lines: Sequence[str], i: int) -> int:
    """Index after a statement that starts at i and goes on inside brackets (at most 12 lines)."""
    depth = 0
    for j in range(i, min(len(lines), i + 12)):
        depth += sum(lines[j].count(c) for c in "([{") - sum(lines[j].count(c) for c in ")]}")
        if depth <= 0:
            return j + 1
    return i + 1


def _outline(lines: Sequence[str], start: int, end: int, room: int) -> set[int]:
    """Line numbers outside start..end that help to understand that range, most useful first, within the room."""
    used_names = set(NAMES.findall("\n".join(lines[start - 1:end])))
    groups: tuple[list[list[int]], ...] = ([], [], [], [])
    indent = next((len(x) - len(x.lstrip()) for x in lines[start - 1:end] if x.strip()), 0)
    for i in range(start - 1, 0, -1):                       # the class or function this part begins in
        x = lines[i - 1]
        if indent and x.strip() and len(x) - len(x.lstrip()) < indent and SIGNATURE.match(x):
            indent = len(x) - len(x.lstrip())
            groups[0].append([i])
    i = 1
    while i <= len(lines):
        x = lines[i - 1]
        s = x.strip()
        step = 1
        if s and not (start <= i <= end):
            top = not x[0].isspace() and not s.startswith(("#!", "//", "/*", "*", "}", ")", "]", '"""')) and (not s.startswith("#") or s.startswith("#include"))
            names = set(NAMES.findall(x))
            if IMPORT.match(x) and top:
                step = _bracket_end(lines, i - 1) - (i - 1)
                block = [k for k in range(i, i + step) if not start <= k <= end]
                names = set(NAMES.findall("\n".join(lines[i - 1:i - 1 + step])))
                groups[2 if names & used_names else 3].append(block)
            elif SIGNATURE.match(x) or top:
                groups[1 if names & used_names else 3].append([i])
        i += step
    keep: set[int] = set()
    for group in groups:
        for block in group:
            new = [k for k in block if k not in keep]
            cost = sum(tokens(f"{k:>4}| {lines[k - 1]}\n") for k in new) + 20      # 20: the note about the gap
            if cost <= room:
                keep.update(new)
                room -= cost
    return keep


def _render(code: str, rows: Sequence[Row], outline: Collection[int], note: str) -> str:
    """Numbered rows and outline lines in file order, with a note for every gap."""
    lines = code.rstrip("\n").split("\n")
    shown = {r.line for r in rows}
    entries = sorted([(r.line, k, r.text) for k, r in enumerate(rows)] + [(n, 0, lines[n - 1][:300]) for n in outline if n not in shown])
    out, last, i = [], 0, 0
    blank = {r.line for r in rows if r.blank and r.cost == 0}

    def gap(a: int, b: int, why: str) -> None:
        if b >= a:
            out.append(f"     ... lines {a}-{b} {why} ..." if b > a else f"     ... line {a} {why} ...")
    while i < len(entries):
        n, _, text = entries[i]
        gap(last + 1, n - 1, note)
        if n in blank:
            j = i
            while j + 1 < len(entries) and entries[j + 1][0] in blank and entries[j + 1][0] == entries[j][0] + 1:
                j += 1
            gap(n, entries[j][0], "empty")
            last, i = entries[j][0], j + 1
            continue
        out.append(f"{n:>4}| {text}")
        last, i = n, i + 1
    gap(last + 1, len(lines), note)
    return "\n".join(out)


def split(code: str, room: int, max_lines: int | None = None, extra: Mapping[int, int] | None = None) -> list[Part]:
    """The parts of a file for prompts with `room` tokens for code. One part = the whole file fits.
    `extra`: tokens that other text about a line (removed lines of a diff) adds to the part that shows it."""
    from app.config import get_settings
    max_lines = max_lines or get_settings().review_part_lines
    n = code.rstrip("\n").count("\n") + 1
    extra = extra or {}
    room = max(MIN_ROOM, room)
    listing = numbered(code)
    if n <= max_lines and tokens(listing) + sum(extra.values()) <= room and max(map(len, code.split("\n"))) <= LONG_LINE:
        return [whole_file(code)]
    frame = min(OUTLINE_MAX, int(room * OUTLINE_SHARE))
    width = min(LONG_LINE, max(200, (room - frame) // 2))
    rows = _squeeze(_rows(code, width, extra))
    ranges = _ranges(rows, room - frame - 40, max_lines)                      # 40: the notes at both ends
    lines = code.rstrip("\n").split("\n")
    out = []
    for k, (a, b) in enumerate(ranges, start=1):
        first, last = rows[a].line, rows[b - 1].line
        outline = _outline(lines, first, last, frame) if len(ranges) > 1 else ()
        out.append(Part(first, last, k, len(ranges), _render(code, rows[a:b], outline, "in another part"), n))
    return out


def halves(code: str, part: Part) -> list[Part]:
    """The two halves of a part whose request or answer was still too long; [] when it is too short to split."""
    if part.end - part.start < 20:
        return []
    middle = (part.start + part.end) // 2
    rows = _rows(code, LONG_LINE, {})
    lines = code.rstrip("\n").split("\n")
    out = []
    for a, b in ((part.start, middle + OVERLAP // 2), (middle - OVERLAP // 2, part.end)):
        own = [r for r in rows if a <= r.line <= b]
        room = min(OUTLINE_MAX, sum(r.cost for r in own)) // 4
        out.append(Part(a, b, part.number, max(2, part.total), _render(code, own, _outline(lines, a, b, room), "in another part"), len(lines)))
    return out


def around(code: str, focus: Iterable[int], room: int) -> str:
    """The whole numbered file when it fits, otherwise as much around the `focus` lines as fits."""
    listing = numbered(code)
    if tokens(listing) <= room:
        return listing
    lines = code.rstrip("\n").split("\n")
    rows = _rows(code, LONG_LINE, {})
    room = max(MIN_ROOM, room)
    wanted = {n for n in focus if 1 <= n <= len(lines)} or {1}

    def near(context: int) -> set[int]:
        return {k for n in wanted for k in range(max(1, n - context), min(len(lines), n + context) + 1)}

    def cost(keep: set[int]) -> int:
        gaps = sum(1 for k in keep if k + 1 not in keep) + 1
        return sum(r.cost for r in rows if r.line in keep) + 20 * gaps
    frame = min(OUTLINE_MAX, int(room * OUTLINE_SHARE))
    lo, hi = 0, len(lines)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        lo, hi = (mid, hi) if cost(near(mid)) <= room - frame else (lo, mid - 1)
    keep = near(lo)
    while cost(keep) > room - frame and len(keep) > 1:         # more focus lines than fit: the first ones
        keep = set(sorted(keep)[:len(keep) * 3 // 4])
    outline = _outline(lines, min(keep), max(keep), frame) if max(keep) - min(keep) < len(lines) else set()
    return _render(code, [r for r in rows if r.line in keep], outline, "omitted")


def function_lines(code: str, names: Collection[str]) -> list[int]:
    """All lines of the named functions ("Class.method" counts as its method), by indentation, so for any language."""
    short = {n.rsplit(".", 1)[-1] for n in names if n}
    lines = code.split("\n")
    out: list[int] = []
    for i, x in enumerate(lines):
        if not (SIGNATURE.match(x) and short & set(DEFINED.findall(x))):
            continue
        indent = len(x) - len(x.lstrip())
        end = i + 1
        while end < len(lines) and (not lines[end].strip() or len(lines[end]) - len(lines[end].lstrip()) > indent
                                    or lines[end].lstrip().startswith((")", "}"))):
            end += 1
        out += range(i + 1, end + 1)
    return out


def defined_names(code: str) -> set[str]:
    """Names of the functions and classes a file defines."""
    out = set()
    for x in code.split("\n"):
        if SIGNATURE.match(x):
            out |= set(DEFINED.findall(x))
    return out


def in_parts(code: str, client: Any, prompt: Callable[[Part], str], change: Any = None) -> list[Part]:
    """The parts of a file for one agent. `prompt(part)` makes the agent's prompt; whatever else it holds (instructions,
    related code, the diff) is measured first and the code gets the rest. For a change, parts it does not touch are left
    out: findings there would not be reported."""
    room = capacity(client)
    if change is None or change.complete:
        parts = split(code, room - tokens(prompt(Part(1, 1))))
        if len(parts) == 1 or change is None:
            return parts
    room -= tokens(prompt(Part(0, 0, 2, 3, lines=1, brief=True))) + 60 + 6 * min(20, len(change.lines))
    one_place = max(MIN_ROOM, room) // 3
    extra: dict[int, int] = {}
    n = code.rstrip("\n").count("\n") + 1
    for line, text in change.removed:
        at = min(max(1, line), n)
        extra[at] = min(one_place, extra.get(at, 8) + tokens(text) + 3)
    parts = [replace(p, brief=True, removed_room=one_place) for p in split(code, room, extra=extra)]
    touched = [p for p in parts if not change.scope or any(a <= p.end and p.start <= b for a, b in change.scope)
               or p.end == p.lines and any(a > p.end for a, _ in change.scope)]
    return touched or parts


def batches(items: Sequence[Any], fits: Callable[[Sequence[Any]], bool]) -> list[list[Any]]:
    """The items in order, in as few groups as `fits` allows (halved until they fit; one item is never split)."""
    if len(items) <= 1 or fits(items):
        return [list(items)] if items else []
    middle = len(items) // 2
    return batches(items[:middle], fits) + batches(items[middle:], fits)
