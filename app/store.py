"""Review history in SQLite (one file, nothing to install)."""
import json
import sqlite3
import threading
import time
from pathlib import Path

from app.config import get_settings
from core.models import Review

_lock = threading.Lock()


def _conn() -> sqlite3.Connection:
    path = Path(get_settings().db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(path, check_same_thread=False)
    c.execute("""CREATE TABLE IF NOT EXISTS reviews (
        id TEXT PRIMARY KEY, created REAL, source TEXT, filename TEXT, risk TEXT,
        comments INTEGER, seconds REAL, status TEXT, code TEXT, review TEXT)""")
    return c


def save(run_id: str, source: str, filename: str, code: str, status: str, review: Review | None) -> None:
    with _lock, _conn() as c:
        c.execute("INSERT OR REPLACE INTO reviews VALUES (?,?,?,?,?,?,?,?,?,?)", (
            run_id, time.time(), source, filename, review.risk if review else None,
            len(review.findings) if review else 0, review.seconds if review else 0, status, code,
            review.model_dump_json() if review else None))


def recent(limit: int = 30) -> list[dict]:
    with _lock, _conn() as c:
        rows = c.execute("SELECT id, created, source, filename, risk, comments, seconds, status FROM reviews "
                         "ORDER BY created DESC LIMIT ?", (limit,)).fetchall()
    keys = ("id", "created", "source", "filename", "risk", "comments", "seconds", "status")
    return [dict(zip(keys, r)) for r in rows]


def get(run_id: str) -> dict | None:
    with _lock, _conn() as c:
        r = c.execute("SELECT id, filename, code, status, review FROM reviews WHERE id=?", (run_id,)).fetchone()
    if not r:
        return None
    return {"id": r[0], "filename": r[1], "code": r[2], "status": r[3], "review": json.loads(r[4]) if r[4] else None}


def update_review(run_id: str, review: dict) -> bool:
    """Replace the stored review JSON (used to record fix approvals). Returns False if the review is unknown."""
    with _lock, _conn() as c:
        cur = c.execute("UPDATE reviews SET review=? WHERE id=?", (json.dumps(review), run_id))
        return cur.rowcount > 0
