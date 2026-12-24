"""Persistence for reviews and everything around them (SQLAlchemy; SQLite by default, Postgres optional).

The public functions `save`, `recent`, `get` and `update_review` keep their pre-Phase-6 behaviour. Each saved
review is also written as rows in findings / agent_executions / test_results / patches, so the API and the
dashboard can filter and count without loading every review JSON.
"""
from __future__ import annotations

import json
import statistics
import threading
import time

from sqlalchemy import delete, func, or_, select

from app import db
from app.db import (
    AgentExecutionRow,
    ApprovalRow,
    AuditRow,
    DeliveryRow,
    FeedbackRow,
    FindingRow,
    PatchRow,
    PullReviewRow,
    ReviewRow,
    TestResultRow,
)
from core.models import Review

_lock = threading.Lock()   # SQLite allows one writer at a time; serialise writes in this process
VERIFIED = ("confirmed", "supported")
SEVERITIES = ("critical", "high", "medium", "low", "info")
# policy categories that are security weaknesses (core/policy.py); "process" is a review hint, not a weakness
SECURITY_CATEGORIES = ("sql", "command", "eval", "xss", "path", "deserialize", "secret", "hash", "sensitive")


def _write():
    return _lock if db.is_sqlite() else _NoLock()


class _NoLock:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


# ---------------- reviews ----------------

def create_queued(run_id: str, source: str, filename: str, code: str, mode: str, repo_path: str | None = None) -> None:
    now = time.time()
    with _write(), db.session() as s:
        s.merge(ReviewRow(id=run_id, created=now, updated=now, source=source, filename=filename, code=code,
                          status="queued", mode=mode, repo_path=repo_path, comments=0, seconds=0, verified=0))


def set_status(run_id: str, status: str, error: str = "", queue_seconds: float | None = None) -> None:
    with _write(), db.session() as s:
        row = s.get(ReviewRow, run_id)
        if row is None:
            return
        row.status, row.updated = status, time.time()
        if error:
            row.error = error[:2000]
        if queue_seconds is not None:
            row.queue_seconds = queue_seconds


def save(run_id: str, source: str, filename: str, code: str, status: str, review: Review | None) -> None:
    now = time.time()
    with _write(), db.session() as s:
        row = s.get(ReviewRow, run_id) or ReviewRow(id=run_id, created=now)
        row.source, row.filename, row.code, row.status, row.updated = source, filename, code, status, now
        if review is not None:
            row.risk, row.language, row.mode = review.risk, review.language, review.mode
            row.comments = len(review.findings)
            row.verified = sum(f.status in VERIFIED for f in review.findings)
            row.seconds, row.tokens, row.cached = review.seconds, review.tokens, review.cached
            row.queue_seconds = review.queue_seconds or row.queue_seconds or 0
            row.fallbacks = sum(e.startswith("fallback") for e in review.errors)
            row.review = review.model_dump_json()
        s.merge(row)
        s.flush()
        if review is not None:
            _write_children(s, run_id, review)


def _write_children(s, run_id: str, review: Review) -> None:
    for table in (FindingRow, AgentExecutionRow, TestResultRow, PatchRow):
        s.execute(delete(table).where(table.review_id == run_id))
    for f in review.findings:
        s.add(FindingRow(review_id=run_id, finding_id=f.id, file=review.filename, line=f.line, end_line=f.end_line,
                         title=f.title, category=f.category, severity=f.severity, confidence=f.confidence,
                         status=f.status, agent=f.agent, rule_id=f.rule_id, cwe=f.cwe, owasp=f.owasp,
                         message=f.message, evidence=f.evidence, fix=f.fix))
    for r in review.removed:
        s.add(FindingRow(review_id=run_id, file=review.filename, title=r.title, agent=r.agent, status="rejected",
                         reason=r.reason))
    for t in review.tests:
        s.add(TestResultRow(review_id=run_id, name=t.name, ok=t.ok, outcome=t.outcome, reason=t.reason,
                            error=t.error[:4000]))
    for fx in review.fixes:
        s.add(PatchRow(review_id=run_id, fix_id=fx.id, finding_id=fx.finding_id, status=fx.status,
                       approval=fx.approval, regression_risk=fx.regression_risk, iterations=fx.iterations,
                       model=fx.model, diff=fx.diff))
    for ex in agent_executions_of(review):
        s.add(AgentExecutionRow(review_id=run_id, **ex))


ROLE_OF_NODE = {"planner": "planner", "bug": "bug", "security": "security", "performance": "performance",
                "tests": "tests", "sandbox": "judge", "critic": "critic", "fix": "fix", "single": "single"}


def agent_executions_of(review: Review) -> list[dict]:
    """One row per graph node: time, status, model, tokens and fallbacks (from timings, profile, usage, errors)."""
    errors = {}
    for e in review.errors:
        node, _, msg = e.partition(": ")
        errors.setdefault(node, msg)
    out = []
    for node, ms in review.timings.items():
        prof = review.profile.get(node) or {}
        role = ROLE_OF_NODE.get(node, node)
        use = review.usage.get(role) or {}
        if node == "critic" and "single" in review.usage and "critic" not in review.usage:
            use = review.usage["single"]
        out.append({
            "node": node, "status": "error" if node in errors else "done", "ms": int(ms or 0),
            "model": str(prof.get("model_name") or use.get("model") or review.models.get(role, "")),
            "calls": int(use.get("calls") or 0), "prompt_tokens": int(use.get("prompt_tokens") or 0),
            "output_tokens": int(use.get("output_tokens") or 0),
            "queued_s": prof.get("queued") if isinstance(prof.get("queued"), (int, float)) else None,
            "retries": int(prof.get("retries") or 0),
            "fallbacks": "; ".join(use.get("fallbacks") or prof.get("fallbacks") or []),
            "error": errors.get(node, "")[:1000],
        })
    return out


REVIEW_KEYS = ("id", "created", "source", "filename", "risk", "comments", "seconds", "status", "mode", "language",
               "verified", "tokens", "queue_seconds", "cached", "fallbacks", "error")


def _summary(r: ReviewRow) -> dict:
    return {k: getattr(r, k) for k in REVIEW_KEYS}


def recent(limit: int = 30, offset: int = 0, q: str = "", risk: str = "", status: str = "", source: str = "",
           mode: str = "") -> list[dict]:
    stmt = select(ReviewRow).order_by(ReviewRow.created.desc()).limit(max(1, min(limit, 500))).offset(max(0, offset))
    if q:
        like = f"%{q}%"
        stmt = stmt.where(or_(ReviewRow.filename.like(like), ReviewRow.source.like(like), ReviewRow.id.like(like)))
    for col, val in ((ReviewRow.risk, risk), (ReviewRow.status, status), (ReviewRow.mode, mode)):
        if val:
            stmt = stmt.where(col == val)
    if source:
        stmt = stmt.where(ReviewRow.source.like(f"{source}%"))
    with db.session() as s:
        return [_summary(r) for r in s.scalars(stmt)]


def get(run_id: str) -> dict | None:
    with db.session() as s:
        r = s.get(ReviewRow, run_id)
        if not r:
            return None
        return {"id": r.id, "filename": r.filename, "code": r.code, "status": r.status, "mode": r.mode,
                "source": r.source, "created": r.created, "repo_path": r.repo_path, "error": r.error,
                "queue_seconds": r.queue_seconds, "review": json.loads(r.review) if r.review else None}


def update_review(run_id: str, review: dict) -> bool:
    """Replace the stored review JSON (used to record fix approvals). Returns False if the review is unknown."""
    with _write(), db.session() as s:
        row = s.get(ReviewRow, run_id)
        if row is None:
            return False
        row.review, row.updated = json.dumps(review), time.time()
        for fx in review.get("fixes", []):
            for p in s.scalars(select(PatchRow).where(PatchRow.review_id == run_id, PatchRow.fix_id == fx.get("id"))):
                p.approval = fx.get("approval", p.approval)
        return True


def delete_review(run_id: str) -> bool:
    with _write(), db.session() as s:
        row = s.get(ReviewRow, run_id)
        if row is None:
            return False
        _delete_children(s, [run_id])
        s.delete(row)
        return True


def _delete_children(s, ids: list[str]) -> None:
    # explicit deletes so retention works even where the database ignores ON DELETE CASCADE
    for table in (FindingRow, AgentExecutionRow, TestResultRow, PatchRow, ApprovalRow, FeedbackRow):
        s.execute(delete(table).where(table.review_id.in_(ids)))


def purge_older_than(days: int) -> int:
    """Retention: delete reviews (and their rows) created more than `days` days ago. Returns how many."""
    if days <= 0:
        return 0
    cutoff = time.time() - days * 86400
    with _write(), db.session() as s:
        ids = list(s.scalars(select(ReviewRow.id).where(ReviewRow.created < cutoff)))
        if ids:
            _delete_children(s, ids)
            s.execute(delete(ReviewRow).where(ReviewRow.id.in_(ids)))
        s.execute(delete(DeliveryRow).where(DeliveryRow.created < cutoff))
        s.execute(delete(PullReviewRow).where(PullReviewRow.updated < cutoff))       # it holds code; the history of findings stays
        return len(ids)


def mark_unfinished_as_error() -> int:
    """At startup: jobs that were queued/running when the in-process server stopped can never finish."""
    with _write(), db.session() as s:
        rows = list(s.scalars(select(ReviewRow).where(ReviewRow.status.in_(("queued", "running")))))
        for r in rows:
            r.status, r.error = "error", "server restarted before the review finished"
        return len(rows)


# ---------------- child tables ----------------

def findings(run_id: str, severity: str = "", min_severity: str = "", status: str = "", category: str = "",
             include_rejected: bool = False) -> list[dict]:
    stmt = select(FindingRow).where(FindingRow.review_id == run_id).order_by(FindingRow.line, FindingRow.id)
    if not include_rejected:
        stmt = stmt.where(FindingRow.status != "rejected")
    if severity:
        stmt = stmt.where(FindingRow.severity == severity)
    if min_severity in SEVERITIES:
        stmt = stmt.where(FindingRow.severity.in_(SEVERITIES[:SEVERITIES.index(min_severity) + 1]))
    if status == "verified":
        stmt = stmt.where(FindingRow.status.in_(VERIFIED))
    elif status:
        stmt = stmt.where(FindingRow.status == status)
    if category:
        stmt = stmt.where(FindingRow.category == category)
    cols = [c.name for c in FindingRow.__table__.columns if c.name not in ("id", "review_id")]
    with db.session() as s:
        return [{c: getattr(r, c) for c in cols} for r in s.scalars(stmt)]


def _security():
    """Security weaknesses: policy security categories, or any bandit finding that is not a review hint."""
    return or_(FindingRow.category.in_(SECURITY_CATEGORIES),
               (FindingRow.rule_id.like("bandit:%")) & (FindingRow.category != "process"))


def all_findings(category: str = "", status: str = "", min_severity: str = "", q: str = "",
                 limit: int = 200) -> list[dict]:
    """Findings across reviews (newest review first), e.g. every verified security finding for the Security Center."""
    stmt = (select(FindingRow, ReviewRow.filename, ReviewRow.created, ReviewRow.source)
            .join(ReviewRow, ReviewRow.id == FindingRow.review_id)
            .where(FindingRow.status != "rejected")
            .order_by(ReviewRow.created.desc(), FindingRow.line).limit(max(1, min(limit, 1000))))
    if category:
        stmt = stmt.where(FindingRow.category == category) if category != "security" else stmt.where(_security())
    if status == "verified":
        stmt = stmt.where(FindingRow.status.in_(VERIFIED))
    elif status:
        stmt = stmt.where(FindingRow.status == status)
    if min_severity in SEVERITIES:
        stmt = stmt.where(FindingRow.severity.in_(SEVERITIES[:SEVERITIES.index(min_severity) + 1]))
    if q:
        like = f"%{q}%"
        stmt = stmt.where(or_(FindingRow.title.like(like), FindingRow.cwe.like(like), ReviewRow.filename.like(like)))
    cols = [c.name for c in FindingRow.__table__.columns if c.name != "id"]
    with db.session() as s:
        return [{**{c: getattr(f, c) for c in cols}, "filename": fn, "created": created, "source": src}
                for f, fn, created, src in s.execute(stmt)]


def agent_executions(run_id: str) -> list[dict]:
    cols = [c.name for c in AgentExecutionRow.__table__.columns if c.name not in ("id", "review_id")]
    with db.session() as s:
        rows = s.scalars(select(AgentExecutionRow).where(AgentExecutionRow.review_id == run_id)
                         .order_by(AgentExecutionRow.id))
        return [{c: getattr(r, c) for c in cols} for r in rows]


def record_approval(run_id: str, fix_id: str, decision: str, note: str = "", actor: str = "") -> None:
    with _write(), db.session() as s:
        s.add(ApprovalRow(review_id=run_id, fix_id=fix_id, decision=decision, note=note, actor=actor,
                          created=time.time()))


def approvals(run_id: str) -> list[dict]:
    with db.session() as s:
        rows = s.scalars(select(ApprovalRow).where(ApprovalRow.review_id == run_id).order_by(ApprovalRow.id))
        return [{"fix_id": r.fix_id, "decision": r.decision, "note": r.note, "actor": r.actor, "created": r.created}
                for r in rows]


def add_feedback(run_id: str, finding_id: str, verdict: str, severity: str = "", note: str = "",
                 actor: str = "", line: int | None = None, end_line: int | None = None, title: str = "",
                 category: str = "", finding: dict | None = None) -> dict:
    """Store one human verdict with the review. Feedback is data for evaluation only: nothing here changes
    prompts, rules, routing or models."""
    with _write(), db.session() as s:
        row = FeedbackRow(review_id=run_id, finding_id=finding_id, verdict=verdict, severity=severity, note=note,
                          actor=actor, created=time.time(), line=line, end_line=end_line, title=title or None,
                          category=category or None, finding=json.dumps(finding) if finding else None)
        s.add(row)
        s.flush()
        fid = row.id
    return {"id": fid, "review_id": run_id, "finding_id": finding_id, "verdict": verdict, "severity": severity,
            "note": note, "line": line, "end_line": end_line, "title": title, "category": category}


def feedback(run_id: str | None = None, limit: int = 500) -> list[dict]:
    stmt = select(FeedbackRow).order_by(FeedbackRow.id.desc()).limit(max(1, min(limit, 5000)))
    if run_id:
        stmt = stmt.where(FeedbackRow.review_id == run_id)
    with db.session() as s:
        return [{"id": r.id, "review_id": r.review_id, "finding_id": r.finding_id, "verdict": r.verdict,
                 "severity": r.severity, "note": r.note, "actor": r.actor, "created": r.created, "line": r.line,
                 "end_line": r.end_line, "title": r.title or "", "category": r.category or "",
                 "finding": json.loads(r.finding) if r.finding else None} for r in s.scalars(stmt)]


def audit(actor: str, action: str, target: str = "", detail: dict | None = None) -> None:
    with _write(), db.session() as s:
        s.add(AuditRow(created=time.time(), actor=actor[:80], action=action, target=target[:120],
                       detail=json.dumps(detail or {})[:4000]))


def audit_log(limit: int = 100) -> list[dict]:
    with db.session() as s:
        rows = s.scalars(select(AuditRow).order_by(AuditRow.id.desc()).limit(max(1, min(limit, 1000))))
        return [{"created": r.created, "actor": r.actor, "action": r.action, "target": r.target,
                 "detail": json.loads(r.detail or "{}")} for r in rows]


def claim_delivery(delivery_id: str, event: str) -> bool:
    """True the first time a GitHub delivery id is seen; False for a redelivery (already handled)."""
    if not delivery_id:
        return True
    with _write(), db.session() as s:
        if s.get(DeliveryRow, delivery_id) is not None:
            return False
        s.add(DeliveryRow(delivery_id=delivery_id[:80], event=event, created=time.time()))
    return True


# ---------------- metrics ----------------

def _pct(xs: list[float], p: float) -> float | None:
    if not xs:
        return None
    xs = sorted(xs)
    k = max(0, min(len(xs) - 1, round(p * (len(xs) - 1))))
    return round(xs[k], 2)


def metrics() -> dict:
    """Totals for the dashboard Overview. Every number is counted from stored rows; nothing is estimated."""
    with db.session() as s:
        by_status = dict(s.execute(select(ReviewRow.status, func.count()).group_by(ReviewRow.status)).all())
        done = s.execute(select(ReviewRow.seconds, ReviewRow.queue_seconds, ReviewRow.tokens, ReviewRow.cached,
                                ReviewRow.fallbacks, ReviewRow.mode)
                         .where(ReviewRow.status == "done")).all()
        sev = dict(s.execute(select(FindingRow.severity, func.count()).where(FindingRow.status != "rejected")
                             .group_by(FindingRow.severity)).all())
        status = dict(s.execute(select(FindingRow.status, func.count()).group_by(FindingRow.status)).all())
        verified_sec = s.scalar(select(func.count()).select_from(FindingRow).where(
            FindingRow.status.in_(VERIFIED), _security())) or 0
        tests = dict(s.execute(select(TestResultRow.outcome, func.count()).group_by(TestResultRow.outcome)).all())
        tests_ok = s.scalar(select(func.count()).select_from(TestResultRow).where(TestResultRow.ok.is_(True))) or 0
        patches = dict(s.execute(select(PatchRow.status, func.count()).group_by(PatchRow.status)).all())
        approvals_ = dict(s.execute(select(PatchRow.approval, func.count()).group_by(PatchRow.approval)).all())
        fb = dict(s.execute(select(FeedbackRow.verdict, func.count()).group_by(FeedbackRow.verdict)).all())
        models = s.execute(select(AgentExecutionRow.node, AgentExecutionRow.model, func.count(),
                                  func.avg(AgentExecutionRow.ms))
                           .where(AgentExecutionRow.model != "").group_by(AgentExecutionRow.node,
                                                                          AgentExecutionRow.model)).all()
    secs = [r[0] for r in done if r[0] is not None and not r[3]]
    tests_total = sum(tests.values())
    patches_total = sum(patches.values())
    return {
        "reviews": {"total": sum(by_status.values()), "by_status": by_status, "done": len(done),
                    "cached": sum(1 for r in done if r[3]),
                    "with_fallbacks": sum(1 for r in done if (r[4] or 0) > 0),
                    "by_mode": _count(r[5] for r in done)},
        "duration_seconds": {"avg": round(statistics.fmean(secs), 2) if secs else None, "p50": _pct(secs, 0.5),
                             "p95": _pct(secs, 0.95), "n": len(secs), "note": "cached reviews excluded"},
        "queue_seconds_avg": round(statistics.fmean([r[1] or 0 for r in done]), 2) if done else None,
        "tokens_total": sum(r[2] or 0 for r in done),
        "findings": {"by_severity": {k: sev.get(k, 0) for k in SEVERITIES},
                     "by_status": {k: status.get(k, 0) for k in ("confirmed", "supported", "unverified", "rejected")},
                     "shown": sum(sev.values()), "verified": sum(status.get(k, 0) for k in VERIFIED),
                     "verified_security": verified_sec},
        "tests": {"total": tests_total, "passed": tests_ok, "by_outcome": tests,
                  "pass_rate": round(tests_ok / tests_total, 3) if tests_total else None},
        "fixes": {"total": patches_total, "by_status": patches, "by_approval": approvals_,
                  "verification_rate": round(patches.get("verified", 0) / patches_total, 3) if patches_total else None},
        "feedback": fb,
        "models": [{"node": n, "model": m, "runs": c, "avg_ms": round(a or 0)} for n, m, c, a in models],
    }


def _count(xs) -> dict:
    out: dict = {}
    for x in xs:
        out[x or "?"] = out.get(x or "?", 0) + 1
    return out
