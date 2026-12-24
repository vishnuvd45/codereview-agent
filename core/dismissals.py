"""Findings a team decided to live with: `.codereview/dismissed.json` in the repository.

A dismissal belongs to one finding in one piece of code (path, rule or category, title and the code itself). It survives code that
moves, and ends when the code changes: then the finding is worth looking at again. The file can be committed, so that a team and
its CI share the decisions.

Whose file counts: for your own working copy the one on disk. For a pull request, a range of commits and in CI the one of the BASE
commit, because a change must not be able to dismiss its own findings.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from core.models import Finding

FILENAME = ".codereview/dismissed.json"
MAX_ENTRIES = 5000


def fingerprint(path: str, f: Finding, code_line: str = "") -> str:
    """Stable across pushes that only move the code: path + rule/category + title + the code itself."""
    key = "|".join((path, f.rule_id or f.category, f.title.lower().strip(), (f.quote or code_line).strip()))
    return hashlib.sha256(key.encode()).hexdigest()[:12]


def parse(text: str) -> list[dict]:
    """The entries of a dismissed.json. A file that cannot be read dismisses nothing."""
    try:
        data = json.loads(text) if text.strip() else {}
    except ValueError:
        return []
    rows = data.get("dismissed") if isinstance(data, dict) else None
    return [r for r in rows if isinstance(r, dict) and isinstance(r.get("fingerprint"), str)][:MAX_ENTRIES] if isinstance(rows, list) else []


def read(root: str) -> list[dict]:
    """The dismissals of a working copy."""
    try:
        return parse((Path(root) / FILENAME).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        return []


def _write(root: str, rows: list[dict]) -> None:
    from core.indexer import private_folder
    path = private_folder(root) / "dismissed.json"
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps({"version": 1, "dismissed": rows}, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def add(root: str, path: str, f: Finding, code_line: str = "", reason: str = "", actor: str = "") -> str:
    """Dismisses one finding and returns its fingerprint. Doing it twice updates the reason."""
    fp = fingerprint(path, f, code_line)
    rows = [r for r in read(root) if r["fingerprint"] != fp]
    rows.append({"fingerprint": fp, "path": path, "title": f.title, "rule": f.rule_id or f.category, "severity": f.severity,
                 "code": (f.quote or code_line).strip()[:200], "reason": " ".join(reason.split())[:500], "by": actor[:80],
                 "date": time.strftime("%Y-%m-%d")})
    _write(root, rows)
    return fp


def remove(root: str, fp: str) -> bool:
    """Takes a dismissal back. False when there was none."""
    rows = read(root)
    kept = [r for r in rows if r["fingerprint"] != fp]
    if len(kept) == len(rows):
        return False
    _write(root, kept)
    return True


Mute = Callable[[str, Finding, str], str]


def muter(rows: Sequence[dict]) -> Mute | None:
    """(path, finding, its code line) -> why it is not shown, "" when it is. None when nothing is dismissed."""
    known = {r["fingerprint"]: r for r in rows}
    if not known:
        return None

    def why(path: str, f: Finding, line: str) -> str:
        r = known.get(fingerprint(path, f, line))
        if r is None:
            return ""
        return "dismissed" + (f" by {r['by']}" if r.get("by") else "") + (f" on {r['date']}" if r.get("date") else "") + (f": {r['reason']}" if r.get("reason") else "")
    return why


def in_ci() -> bool:
    return os.getenv("CI", "").strip().lower() in ("1", "true", "yes")


def for_change(cs: Any) -> list[dict]:
    """The dismissals that count for a change (core/change_source.ChangeSet)."""
    if cs.own_copy and not in_ci():
        return read(cs.own_copy)
    return parse(cs.before(FILENAME) or "")


def both(*mutes: Mute | None) -> Mute | None:
    """One function for several sources of decisions."""
    real = [m for m in mutes if m]
    if len(real) < 2:
        return real[0] if real else None
    return lambda path, f, line: next((why for m in real if (why := m(path, f, line))), "")
