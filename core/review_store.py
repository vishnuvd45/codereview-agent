"""Finished reviews on this machine, so that questions can be asked about them later: `~/.codereview/reviews/<id>.json`.

A record holds the reviewed code, the findings, fixes and test results, and the conversation about them. It never leaves the
machine by itself; only the user can read the files. CODEREVIEW_HOME moves the folder, REVIEW_HISTORY=off keeps nothing, and the
oldest records are deleted when there are more than 200.
"""
from __future__ import annotations

import json
import os
import re
import time
import uuid
from collections.abc import Sequence
from pathlib import Path

from core.models import Finding, Review

KEEP = 200
ID = re.compile(r"[0-9a-f]{12}")
VERIFIED = ("confirmed", "supported")


def home() -> Path:
    return Path(os.getenv("CODEREVIEW_HOME", "").strip() or Path.home() / ".codereview")


def folder() -> Path:
    p = home() / "reviews"
    p.mkdir(parents=True, exist_ok=True, mode=0o700)
    return p


def enabled() -> bool:
    return os.getenv("REVIEW_HISTORY", "on").strip().lower() not in ("off", "false", "0", "no")


def make(reviews: Sequence[tuple[Review, str]], *, label: str, mode: str, root: str = "", url: str = "", review_id: str = "", paths: dict[str, str] | None = None) -> dict:
    """A record. `reviews`: (review, reviewed code). `root`: the repository on this machine, "" for a remote pull request. `paths`: the path
    inside the repository of files that were reviewed under another name.
    `order` numbers the findings as they are shown: file by file, proven ones first."""
    order = []
    for r, _ in reviews:
        order += [[r.filename, f.id] for f in sorted(r.findings, key=lambda f: f.status not in VERIFIED)]
    return {"review_id": review_id or uuid.uuid4().hex[:12], "created": time.time(), "label": label, "mode": mode, "root": root, "url": url, "order": order,
            "files": {r.filename: {"code": code, "path": (paths or {}).get(r.filename, r.filename), "review": r.model_dump()} for r, code in reviews}, "dismissed": {}, "focus": [], "chat": []}


def save(record: dict) -> None:
    path = folder() / f"{record['review_id']}.json"
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(record, f)
    tmp.replace(path)


def keep(record: dict) -> str:
    """Saves a new review and returns its id, "" when history is switched off or the folder cannot be written."""
    if not enabled():
        return ""
    try:
        save(record)
        old = sorted(folder().glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)[KEEP:]
        for p in old:
            p.unlink(missing_ok=True)
    except OSError:
        return ""
    return record["review_id"]


def load(review_id: str) -> dict:
    """A stored review; "last" is the newest one. Raises LookupError with a message for the user."""
    if review_id == "last":
        newest = max(folder().glob("*.json"), key=lambda p: p.stat().st_mtime, default=None)
        if newest is None:
            raise LookupError("no review is stored yet: review a file first")
        review_id = newest.stem
    if not ID.fullmatch(review_id):
        raise LookupError(f"not a review id: {review_id!r} (a review prints it at the end; \"last\" is the newest one)")
    try:
        return json.loads((folder() / f"{review_id}.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise LookupError(f"no review with the id {review_id}") from None
    except (OSError, ValueError) as e:
        raise LookupError(f"the review {review_id} cannot be read: {e}") from e


def findings(record: dict) -> list[tuple[int, str, Finding]]:
    """(number, path, finding) in the order they were shown, dismissed ones included."""
    known = {(path, f["id"]): f for path, file in record["files"].items() for f in file["review"]["findings"]}
    return [(n, path, Finding.model_validate(known[path, fid])) for n, (path, fid) in enumerate(record["order"], 1) if (path, fid) in known]


def line_of(record: dict, path: str, f: Finding) -> str:
    """The code the finding is on."""
    lines = record["files"][path]["code"].split("\n")
    return lines[f.line - 1] if 0 < f.line <= len(lines) else ""
