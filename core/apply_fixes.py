"""Writes VERIFIED fixes into a file. Used by `cli.py --fix` and the MCP tool apply_fix; nothing else in the project changes
source files, and both run only because a person asked for it.

- Only fixes whose status is "verified": a test that failed passes now, or the rule behind the finding no longer fires, and
  nothing new appeared. Ideas of a model are never written.
- The file must still be the text that was reviewed (plus fixes written before): otherwise line numbers would be wrong.
- Each fix was checked on its own. Fixes that touch the same lines are not combined, and the result must still parse.
- The old version is copied to <CACHE_DIR>/backups first. Line endings and the final newline stay as they were.
"""
from __future__ import annotations

import os
import tempfile
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from app.config import get_settings
from core.code_utils import language_of
from core.fixes import syntax_error, unified_diff
from core.models import Fix, FixEdit


class ApplyError(RuntimeError):
    """The fix was not written; the message says why. The file is unchanged."""


@dataclass
class Applied:
    path: str
    fixes: list[str] = field(default_factory=list)             # finding ids that were written
    skipped: dict[str, str] = field(default_factory=dict)      # finding id -> reason
    diff: str = ""
    backup: str = ""
    requires_env: list[str] = field(default_factory=list)      # environment variables the file needs now


def edits_of(fix: Fix) -> list[FixEdit]:
    return fix.edits or [FixEdit(line=fix.line, end_line=fix.end_line, replacement=fix.replacement)]


def _span(e: FixEdit) -> tuple[float, float]:
    """An insertion (end_line = line - 1) sits between two lines."""
    return (e.line - 0.5, e.line - 0.5) if e.end_line < e.line else (e.line, e.end_line)


def _overlap(a: Sequence[FixEdit], b: Sequence[FixEdit]) -> bool:
    """Two insertions at the same place (an import each) do not disturb each other."""
    return any(x[0] <= y[1] and y[0] <= x[1] and not (x == y and x[0] % 1) for x in map(_span, a) for y in map(_span, b))


def patched(code: str, fixes: Sequence[Fix]) -> str:
    """The code with these fixes, applied from the bottom up so that the line numbers of the others stay right."""
    lines = code.split("\n")
    edits: list[FixEdit] = []
    for e in (e for f in fixes for e in edits_of(f)):
        if e not in edits:                                     # two fixes may add the same import
            edits.append(e)
    for e in sorted(edits, key=_span, reverse=True):
        lines[e.line - 1:max(e.end_line, e.line - 1)] = e.replacement.split("\n") if e.replacement or e.end_line < e.line else []
    return "\n".join(lines)


def choose(fixes: Sequence[Fix], done: Sequence[Fix] = ()) -> tuple[list[Fix], dict[str, str]]:
    """The fixes that can be written together with those already written, and why the others cannot."""
    taken, skipped = list(done), {}
    new = []
    for f in fixes:
        if f.status != "verified":
            skipped[f.finding_id] = f"not verified ({f.status}{': ' + f.reason if f.reason else ''})"
            continue
        clash = next((t for t in taken if _overlap(edits_of(f), edits_of(t)) and edits_of(f) != edits_of(t)), None)
        if clash is not None:
            skipped[f.finding_id] = f"changes the same lines as the fix for {clash.finding_id}; review the file again to get a new one"
            continue
        taken.append(f)
        new.append(f)
    return new, skipped


def _read(path: Path) -> tuple[str, str]:
    """Text with \\n line ends, and the line end the file uses."""
    try:
        raw = path.read_bytes().decode("utf-8")
    except UnicodeDecodeError as e:
        raise ApplyError(f"{path} is not UTF-8 text") from e
    except OSError as e:
        raise ApplyError(f"cannot read {path}: {e.strerror}") from e
    return raw.replace("\r\n", "\n"), "\r\n" if "\r\n" in raw else "\n"


def write(path: str, reviewed: str, fixes: Sequence[Fix], done: Sequence[Fix] = ()) -> Applied:
    """Writes the verified ones of `fixes` into the file. `reviewed`: the text the review saw; `done`: fixes of the same
    review that were written before. Raises ApplyError when the file changed in between or the result does not parse."""
    p = Path(path)
    if p.is_symlink():
        raise ApplyError(f"{path} is a link")
    out = Applied(path=path)
    chosen, out.skipped = choose(fixes, done)
    now, newline = _read(p)
    if now.rstrip() != patched(reviewed.replace("\r\n", "\n"), done).rstrip():
        raise ApplyError(f"{path} was changed after the review: review it again")
    if not chosen:
        return out
    after = patched(reviewed.replace("\r\n", "\n"), [*done, *chosen])
    after = after.rstrip("\n") + now[len(now.rstrip("\n")):]
    if (problem := syntax_error(after, language_of(path))) and not syntax_error(now, language_of(path)):
        raise ApplyError(f"the fixes do not work together ({problem}); apply them one at a time")
    folder = Path(get_settings().cache_dir) / "backups"
    folder.mkdir(parents=True, exist_ok=True)
    backup = folder / f"{p.name}.{time.strftime('%Y%m%d-%H%M%S')}-{time.time_ns() % 1_000_000:06}"
    backup.write_bytes(p.read_bytes())
    fd, tmp = tempfile.mkstemp(dir=p.parent, prefix=f".{p.name}.")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(after.replace("\n", newline).encode())
        os.chmod(tmp, p.stat().st_mode & 0o777)
        os.replace(tmp, p)                                     # complete or not at all
    except OSError as e:
        Path(tmp).unlink(missing_ok=True)
        raise ApplyError(f"cannot write {path}: {e.strerror}") from e
    out.fixes, out.diff, out.backup = [f.finding_id for f in chosen], unified_diff(p.name, now, after), str(backup)
    out.requires_env = sorted({n for f in chosen for n in f.requires_env})
    return out
