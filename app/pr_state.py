"""What the GitHub App remembers about pull requests, in its database: the last review of each one (for questions and to work out its
check again), what became of every finding, and ratings of findings."""
from __future__ import annotations

import json
import time
from collections.abc import Iterable, Sequence
from typing import Any

from sqlalchemy import select, update

from app import db, store
from app.db import FindingHistoryRow, PullReviewRow, RatingRow
from core import post_merge
from core.models import Finding

ENTRY = ("finding_id", "path", "line", "severity", "category", "rule", "title", "message", "code", "around", "verified")


def _key(repo: str, number: int) -> str:
    return f"{repo}#{number}"[:220]


# ---------------- the last review ----------------

def save_review(repo: str, number: int, *, sha: str, record: dict, policy: dict, blocked: bool, author: str = "", title: str = "", url: str = "",
                check: tuple[str, Any] | None = None) -> None:
    """Replaces the stored review of a pull request. The conversation about it goes on."""
    now = time.time()
    with store._write(), db.session() as s:
        row = s.get(PullReviewRow, _key(repo, number))
        if row is None:
            row = PullReviewRow(key=_key(repo, number), repo=repo[:200], number=number, created=now)
            s.add(row)
        else:
            record = {**record, "chat": json.loads(row.record or "{}").get("chat", [])}
        row.sha, row.author, row.title, row.url, row.blocked, row.state = sha, author[:80], title[:500], url[:300], blocked, "open"
        row.check_kind, row.check_id = (check[0], int(getattr(check[1], "id", 0) or 0) if check[0] == "check" else 0) if check else ("", 0)
        row.policy, row.record, row.updated = json.dumps(policy), json.dumps(record), now


def review_of(repo: str, number: int) -> dict | None:
    """The stored review: sha, author, check, policy and record."""
    with db.session() as s:
        r = s.get(PullReviewRow, _key(repo, number))
        return None if r is None else {
            "repo": r.repo, "number": r.number, "sha": r.sha, "author": r.author, "title": r.title, "url": r.url, "check_kind": r.check_kind, "check_id": r.check_id,
            "blocked": r.blocked, "risk_score": r.risk_score, "state": r.state, "policy": json.loads(r.policy or "{}"), "record": json.loads(r.record or "{}"), "updated": r.updated}


def set_fields(repo: str, number: int, **values: Any) -> None:
    """Changes single fields of a stored review (`record` and `policy` as objects)."""
    ready = {k: json.dumps(v) if k in ("record", "policy") else v for k, v in values.items()}
    with store._write(), db.session() as s:
        s.execute(update(PullReviewRow).where(PullReviewRow.key == _key(repo, number)).values(**ready))


def reviews(repo: str = "", limit: int = 1000) -> list[dict]:
    """The stored reviews without their records, the newest first."""
    stmt = select(PullReviewRow.repo, PullReviewRow.number, PullReviewRow.url, PullReviewRow.title, PullReviewRow.state, PullReviewRow.policy, PullReviewRow.updated).order_by(PullReviewRow.updated.desc()).limit(limit)
    if repo:
        stmt = stmt.where(PullReviewRow.repo == repo)
    with db.session() as s:
        return [{"repo": r.repo, "number": r.number, "url": r.url or "", "title": r.title, "state": r.state, "policy": json.loads(r.policy or "{}"), "updated": r.updated} for r in s.execute(stmt)]


# ---------------- what became of findings ----------------

def _row(r: FindingHistoryRow) -> dict:
    return {"id": r.id, "repo": r.repo, "number": r.number, "fingerprint": r.fingerprint, **{k: getattr(r, k) for k in ENTRY}, "author": r.author, "sha": r.sha,
            "outcome": r.outcome, "decided_by": r.decided_by, "first_seen": r.first_seen, "last_seen": r.last_seen, "merged": r.merged, "ticket": r.ticket}


def note_findings(repo: str, number: int, entries: Iterable[dict], *, author: str = "", sha: str = "") -> None:
    """Every finding any push of the pull request had. What the newest push says about a finding replaces what an older one said; a finding
    that is gone keeps its last state, and the merge shows that its code is gone."""
    now = time.time()
    with store._write(), db.session() as s:
        have = {r.fingerprint: r for r in s.scalars(select(FindingHistoryRow).where(FindingHistoryRow.repo == repo, FindingHistoryRow.number == number))}
        for e in entries:
            row = have.get(e["fingerprint"])
            if row is None:
                row = have[e["fingerprint"]] = FindingHistoryRow(repo=repo[:200], number=number, fingerprint=e["fingerprint"], first_seen=now)
                s.add(row)
            for k in ENTRY:
                setattr(row, k, e[k])
            row.last_seen, row.sha, row.author = now, sha, author[:80] or row.author or ""
            if row.outcome != "dismissed":
                row.outcome = "open"


def history(repo: str = "", number: int | None = None, merged_only: bool = False, limit: int = 20000) -> list[dict]:
    stmt = select(FindingHistoryRow).order_by(FindingHistoryRow.id.desc()).limit(limit)
    if repo:
        stmt = stmt.where(FindingHistoryRow.repo == repo)
    if number is not None:
        stmt = stmt.where(FindingHistoryRow.number == number)
    if merged_only:
        stmt = stmt.where(FindingHistoryRow.merged.is_not(None))
    with db.session() as s:
        return [_row(r) for r in s.scalars(stmt)][::-1]


def decide(repo: str, number: int, fingerprint: str, outcome: str, actor: str = "") -> None:
    """A finding was dismissed in the conversation, or brought back ("open")."""
    with store._write(), db.session() as s:
        s.execute(update(FindingHistoryRow).where(FindingHistoryRow.repo == repo, FindingHistoryRow.number == number, FindingHistoryRow.fingerprint == fingerprint)
                  .values(outcome=outcome, decided_by=actor[:80]))


def set_ticket(row_id: int, url: str) -> None:
    """The ticket of a finding."""
    with store._write(), db.session() as s:
        s.execute(update(FindingHistoryRow).where(FindingHistoryRow.id == row_id).values(ticket=url[:300]))


def set_outcomes(repo: str, number: int, rows: Sequence[dict], merged: float | None = None) -> None:
    """After the merge. `merged`: when."""
    merged = merged or time.time()
    with store._write(), db.session() as s:
        for r in rows:
            s.execute(update(FindingHistoryRow).where(FindingHistoryRow.repo == repo, FindingHistoryRow.number == number, FindingHistoryRow.fingerprint == r["fingerprint"])
                      .values(outcome=r["outcome"], merged=merged))


def last_merge_before(repo: str, number: int) -> float | None:
    """When a finding of another pull request of this repository was last merged."""
    with db.session() as s:
        return s.scalar(select(FindingHistoryRow.merged).where(FindingHistoryRow.repo == repo, FindingHistoryRow.number != number, FindingHistoryRow.merged.is_not(None))
                        .order_by(FindingHistoryRow.merged.desc()).limit(1))


def stats(repo: str) -> dict:
    """Numbers for GET /api/stats/{repo}."""
    return {"repo": repo, **post_merge.stats(history(repo, merged_only=True))}


# ---------------- ratings ----------------

def rate(repo: str, entry: dict) -> None:
    """Stores a rating (core/feedback.py `entry`); the same person rating the same finding again replaces it."""
    with store._write(), db.session() as s:
        row = s.scalars(select(RatingRow).where(RatingRow.repo == repo, RatingRow.fingerprint == entry["fingerprint"], RatingRow.actor == entry["actor"])).first()
        if row is None:
            row = RatingRow(repo=repo[:200], fingerprint=entry["fingerprint"], actor=entry["actor"])
            s.add(row)
        for k in ("pattern", "category", "severity", "title", "path", "good", "created"):
            setattr(row, k, entry[k])


def ratings(repo: str = "") -> list[dict]:
    stmt = select(RatingRow).order_by(RatingRow.id)
    if repo:
        stmt = stmt.where(RatingRow.repo == repo)
    with db.session() as s:
        return [{"repo": r.repo, "fingerprint": r.fingerprint, "pattern": r.pattern, "category": r.category, "severity": r.severity, "title": r.title, "path": r.path,
                 "good": r.good, "actor": r.actor, "created": r.created} for r in s.scalars(stmt)]


def entry_of(record: dict, path: str, f: Finding) -> dict:
    return post_merge.entry(path, f, record["files"][path]["code"])
