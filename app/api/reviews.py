"""Review endpoints: submit, status, live events, cancel, history, findings, tests, agents, fixes, approvals,
feedback, re-run and delete."""
import asyncio
import json
import os
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Path, Query, Request
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, Field

from app import accounts, store
from app.auth import actor
from app.config import get_settings
from app.jobs import QueueFull, RedisQueue
from app.runs import FINISHED, manager
from core import observability as obs
from core import supervisor

router = APIRouter(tags=["reviews"])
MAX_CODE_CHARS = 60_000
ID_PATTERN = r"^[A-Za-z0-9_.-]{1,64}$"
# Path ids are validated before any lookup: letters, digits, "_", "-", "." and at most 64 characters.
RunId = Annotated[str, Path(pattern=ID_PATTERN, description="Review id")]
ItemId = Annotated[str, Path(pattern=ID_PATTERN, description="Fix or finding id")]
Filter = Annotated[str, Query(max_length=200)]
ModeName = Literal["", "fast", "standard", "deep"]


class ReviewRequest(BaseModel):
    filename: str = Field(min_length=1, max_length=200)
    code: str = Field(min_length=1, max_length=MAX_CODE_CHARS * 4)  # exact limit (413) checked in _start
    repo_path: str | None = Field(default=None, max_length=1000,
                                  description="Optional local repo folder used for RAG context")
    mode: str = Field(default="", max_length=20, description="fast | standard | deep (empty = REVIEW_MODE setting)")


class ReviewCreated(BaseModel):
    id: str
    mode: str
    status: str = "queued"
    position: int | None = None


def blocked(filename: str) -> bool:
    """Whether the organisation's settings keep a file away from reviews."""
    from core.ignore import IgnoreRules
    patterns = accounts.org().blocked
    return bool(patterns) and IgnoreRules("", patterns, defaults=False).match(filename.replace("\\", "/").lstrip("/"))


def _start(request: Request, filename: str, code: str, repo_path: str | None, mode: str, source: str = "web") -> ReviewCreated:
    if len(code) > MAX_CODE_CHARS:
        raise HTTPException(413, f"File too large for one review ({len(code)} chars, max {MAX_CODE_CHARS}).")
    repo = None
    if repo_path and repo_path.strip():
        repo = os.path.expanduser(repo_path.strip())
        if not os.path.isdir(repo):
            raise HTTPException(400, f"Repo folder not found: {repo}")
    mode = (mode or accounts.org().mode or get_settings().review_mode).lower()
    if blocked(filename):
        raise HTTPException(403, "The organisation's settings say that this file is not reviewed")
    if mode not in supervisor.MODES:
        raise HTTPException(400, f"mode must be one of {', '.join(supervisor.MODES)}")
    try:
        run = manager.start(filename.strip(), code, repo, mode, source=source)
    except QueueFull as e:
        raise HTTPException(503, str(e), headers={"Retry-After": "30"}) from e
    store.audit(actor(request), "review.create", run.id, {"filename": filename, "mode": mode, "source": source})
    return ReviewCreated(id=run.id, mode=mode, position=manager.position(run.id))


@router.post("/api/reviews", response_model=ReviewCreated, summary="Submit a review (queued)")
def create_review(req: ReviewRequest, request: Request) -> ReviewCreated:
    return _start(request, req.filename, req.code, req.repo_path, req.mode)


class EstimateRequest(BaseModel):
    filename: str = Field(min_length=1, max_length=200)
    code: str = Field(min_length=1, max_length=MAX_CODE_CHARS)
    mode: ModeName = ""


@router.post("/api/estimate", summary="Agents, model calls and time estimate before a review")
def estimate(req: EstimateRequest) -> dict:
    from core.code_utils import language_of
    sp = supervisor.plan(req.code, language_of(req.filename), (req.mode or get_settings().review_mode).lower())
    return {"mode": sp.mode, "complexity": sp.complexity, "lines": sp.lines, "functions": sp.functions,
            "agents": [a for a in sp.agents if a != "judge"], "reasons": sp.reasons, "model_calls": sp.model_calls,
            "estimate": sp.estimate_seconds}


@router.get("/api/reviews/{run_id}/events", summary="Live progress (server-sent events)")
async def review_events(run_id: RunId, request: Request) -> StreamingResponse:
    run = manager.get(run_id)
    remote = isinstance(manager._queue, RedisQueue) and run is None and store.get(run_id) is not None
    if not run and not remote:
        raise HTTPException(404, "Review not found")

    async def stream():
        sent = 0
        while True:
            if await request.is_disconnected():
                return
            if run is not None:
                events, status = run.events, run.status
            else:   # job runs in another process (Redis worker)
                events = manager._queue.events(run_id, 0)
                status = (store.get(run_id) or {}).get("status", "error")
            while sent < len(events):
                yield f"data: {json.dumps(events[sent], default=str)}\n\n"
                sent += 1
            if status in FINISHED and sent >= len(events):
                return
            await asyncio.sleep(0.15)

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@router.get("/api/reviews/{run_id}/status", summary="Job status, queue position and timings")
def review_status(run_id: RunId) -> dict:
    run = manager.get(run_id)
    if run:
        return {"id": run.id, "status": run.status, "position": manager.position(run.id), "filename": run.filename,
                "mode": run.mode, "submitted": run.submitted, "started": run.started or None,
                "finished": run.finished or None,
                "queue_seconds": round((run.started or 0) - run.submitted, 2) if run.started else None}
    saved = store.get(run_id)
    if not saved:
        raise HTTPException(404, "Review not found")
    return {"id": run_id, "status": saved["status"], "position": manager.position(run_id),
            "filename": saved["filename"], "mode": saved["mode"], "submitted": saved["created"],
            "queue_seconds": saved["queue_seconds"], "error": saved["error"]}


@router.post("/api/reviews/{run_id}/cancel", summary="Cancel a queued or running review")
def cancel_review(run_id: RunId, request: Request) -> dict:
    ok = manager.cancel(run_id)
    if ok:
        store.audit(actor(request), "review.cancel", run_id)
    return {"cancelled": ok}


@router.get("/api/reviews", summary="Review history (search and filter)")
def list_reviews(limit: int = Query(30, ge=1, le=500), offset: int = Query(0, ge=0), q: Filter = "",
                 risk: Filter = "", status: Filter = "", source: Filter = "", mode: Filter = "") -> list[dict]:
    return store.recent(limit=limit, offset=offset, q=q, risk=risk, status=status, source=source, mode=mode)


@router.get("/api/reviews/{run_id}", summary="One review (full result)")
def get_review(run_id: RunId) -> dict:
    run = manager.get(run_id)
    if run:
        return {"id": run.id, "filename": run.filename, "code": run.code, "status": run.status, "review": run.review,
                "mode": run.mode, "source": run.source}
    saved = store.get(run_id)
    if not saved:
        raise HTTPException(404, "Review not found")
    return saved


@router.delete("/api/reviews/{run_id}", summary="Delete a review and everything stored with it")
def delete_review(run_id: RunId, request: Request) -> dict:
    run = manager.get(run_id)
    if run and run.status not in FINISHED:
        raise HTTPException(409, "Cancel the review before deleting it")
    if not store.delete_review(run_id):
        raise HTTPException(404, "Review not found")
    manager.runs.pop(run_id, None)
    store.audit(actor(request), "review.delete", run_id)
    return {"deleted": run_id}


@router.post("/api/reviews/{run_id}/rerun", response_model=ReviewCreated, summary="Run the same file again")
def rerun_review(run_id: RunId, request: Request, mode: ModeName = "") -> ReviewCreated:
    saved = get_review(run_id)
    repo = saved.get("repo_path") or (manager.get(run_id).repo_dir if manager.get(run_id) else None)
    if repo and not os.path.isdir(repo):
        repo = None
    return _start(request, saved["filename"], saved["code"], repo, mode or saved.get("mode") or "",
                  source=f"rerun:{run_id}")


# ---------------- findings, tests, agents ----------------

def review_dict(run_id: str) -> dict:
    run = manager.get(run_id)
    if run and run.review:
        return run.review
    saved = store.get(run_id)
    if not saved or not saved.get("review"):
        raise HTTPException(404, "Review not found or not finished")
    return saved["review"]


SEV = ("critical", "high", "medium", "low", "info")


@router.get("/api/reviews/{run_id}/findings", summary="Findings with filters")
def list_findings(run_id: RunId, severity: Filter = "", min_severity: Filter = "", status: Filter = "",
                  category: Filter = "", confidence: Filter = "", include_rejected: bool = False) -> dict:
    """status: confirmed | supported | unverified | verified (= confirmed or supported). Rejected findings
    (removed by the verifier or critic, with the reason) are only included with include_rejected=true."""
    review = review_dict(run_id)
    out = []
    for f in review.get("findings", []):
        if severity and f["severity"] != severity:
            continue
        if min_severity in SEV and SEV.index(f["severity"]) > SEV.index(min_severity):
            continue
        if status == "verified" and f["status"] not in ("confirmed", "supported"):
            continue
        if status and status != "verified" and f["status"] != status:
            continue
        if category and f.get("category") != category:
            continue
        if confidence and f.get("confidence") != confidence:
            continue
        out.append(f)
    result = {"count": len(out), "total": len(review.get("findings", [])), "findings": out}
    if include_rejected:
        result["rejected"] = review.get("removed", [])
    return result


@router.get("/api/findings", summary="Findings across reviews (e.g. verified security findings)")
def all_findings(category: Filter = "", status: Filter = "", min_severity: Filter = "", q: Filter = "",
                 limit: int = Query(200, ge=1, le=1000)) -> list[dict]:
    """category=security matches every security category (SQL, command, eval, XSS, path, deserialisation,
    secrets, weak hashes, sensitive data) and bandit findings other than process hints."""
    return store.all_findings(category, status, min_severity, q, limit)


@router.get("/api/reviews/{run_id}/tests", summary="Generated tests and sandbox results")
def list_tests(run_id: RunId) -> dict:
    r = review_dict(run_id)
    tests = r.get("tests", [])
    return {"count": len(tests), "passed": sum(t["ok"] for t in tests), "tests": tests,
            "test_source": r.get("test_source", ""), "sandbox_mode": r.get("sandbox_mode", "off"),
            "sandbox_stats": r.get("sandbox_stats", {}), "sandbox_log": r.get("sandbox_log", "")}


@router.get("/api/reviews/{run_id}/agents", summary="Agent executions: model, time, tokens, fallbacks, errors")
def list_agents(run_id: RunId) -> dict:
    from core.models import Review
    r = review_dict(run_id)
    return {"agents": store.agent_executions_of(Review.model_validate(r)), "routing": r.get("routing", {}),
            "resources": r.get("resources", {}), "model_switches": r.get("model_switches", 0),
            "queue_seconds": r.get("queue_seconds", 0), "tokens": r.get("tokens", 0), "errors": r.get("errors", [])}


# ---------------- fixes ----------------

@router.get("/api/reviews/{run_id}/fixes", summary="Proposed patches with regression evidence")
def list_fixes(run_id: RunId) -> list[dict]:
    return review_dict(run_id).get("fixes", [])


class Decision(BaseModel):
    note: str = Field(default="", max_length=500)


def _decide(request: Request, run_id: str, fix_id: str, decision: str, note: str) -> dict:
    review = review_dict(run_id)
    fx = next((f for f in review.get("fixes", []) if f.get("id") == fix_id), None)
    if fx is None:
        raise HTTPException(404, "Fix not found")
    if decision == "approved" and fx.get("status") in ("failed", "abstained"):
        raise HTTPException(409, "A fix that failed regression validation cannot be approved" if fx["status"] == "failed"
                            else "There is no patch to approve: the fix agent left this finding to a person")
    fx["approval"] = decision
    run = manager.get(run_id)
    if run and run.review is not review:
        run.review = review
    store.update_review(run_id, review)
    who = actor(request)
    store.record_approval(run_id, fix_id, decision, note, who)
    store.audit(who, f"fix.{decision.removesuffix('d')}", f"{run_id}/{fix_id}",
                {"note": note})
    # approval only records the decision; nothing is written to any repository
    return {"fix": fx, "applied_to_repository": False,
            "note": "Decision recorded. No repository was changed; apply the diff yourself if you want it."}


@router.post("/api/reviews/{run_id}/fixes/{fix_id}/approve", summary="Approve a fix (records the decision only)")
def approve_fix(run_id: RunId, fix_id: ItemId, request: Request, body: Decision | None = None) -> dict:
    return _decide(request, run_id, fix_id, "approved", body.note if body else "")


@router.post("/api/reviews/{run_id}/fixes/{fix_id}/reject", summary="Reject a fix")
def reject_fix(run_id: RunId, fix_id: ItemId, request: Request, body: Decision | None = None) -> dict:
    return _decide(request, run_id, fix_id, "rejected", body.note if body else "")


@router.get("/api/reviews/{run_id}/approvals", summary="Approval history for a review")
def list_approvals(run_id: RunId) -> list[dict]:
    review_dict(run_id)
    return store.approvals(run_id)


# ---------------- reports ----------------

@router.get("/api/reviews/{run_id}/report", summary="Export a report: json | md | html | sarif | pdf",
            responses={200: {"content": {t: {} for t in ("application/json", "text/markdown", "text/html",
                                                         "application/sarif+json", "application/pdf")}}})
def export_report(run_id: RunId, request: Request,
                  format: str = Query("md", pattern="^(json|md|html|sarif|pdf)$")) -> Response:
    from core import report
    from core.models import Review
    review = Review.model_validate(review_dict(run_id))
    saved = store.get(run_id) or {}
    rep = report.build(review, run_id, saved.get("source") or "web", saved.get("created"))
    body = report.render(format, [rep])
    stem = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in review.filename.rsplit("/", 1)[-1])
    store.audit(actor(request), "report.export", run_id, {"format": format})
    return Response(body, media_type=report.FORMATS[format],
                    headers={"Content-Disposition": f'attachment; filename="review-{run_id}-{stem}.{format}"'})


# ---------------- feedback ----------------

class FeedbackIn(BaseModel):
    verdict: Literal["accept", "reject", "false_positive", "severity_change"]
    severity: Literal["", "critical", "high", "medium", "low", "info"] = ""
    note: str = Field(default="", max_length=1000)


class MissedIn(BaseModel):
    line: int = Field(ge=1, description="First line of the problem the review missed")
    end_line: int | None = Field(default=None, ge=1)
    title: str = Field(min_length=3, max_length=200)
    severity: Literal["critical", "high", "medium", "low", "info"] = "medium"
    category: str = Field(default="security", max_length=40, pattern=r"^[a-z_\-]*$")
    note: str = Field(default="", max_length=1000)


FEEDBACK_NOTE = ("Stored with the review for evaluation only. Feedback never changes prompts, rules or models "
                 "automatically; export it with GET /api/feedback/export and review the candidate cases.")


def _snapshot(f: dict) -> dict:
    keep = ("id", "line", "end_line", "severity", "title", "message", "agent", "category", "rule_id", "status",
            "confidence")
    return {k: f.get(k) for k in keep}


@router.post("/api/reviews/{run_id}/findings/{finding_id}/feedback", summary="Record feedback on a finding")
def add_feedback(run_id: RunId, finding_id: ItemId, body: FeedbackIn, request: Request) -> dict:
    review = review_dict(run_id)
    finding = next((f for f in review.get("findings", []) if f.get("id") == finding_id), None)
    if finding is None:
        raise HTTPException(404, "Finding not found")
    if body.verdict == "severity_change" and not body.severity:
        raise HTTPException(422, "severity_change needs a severity")
    who = actor(request)
    out = store.add_feedback(run_id, finding_id, body.verdict, body.severity, body.note, who,
                             line=finding.get("line"), end_line=finding.get("end_line"), title=finding.get("title", ""),
                             category=finding.get("category", ""), finding=_snapshot(finding))
    store.audit(who, "finding.feedback", f"{run_id}/{finding_id}", {"verdict": body.verdict})
    obs.count(obs.FEEDBACK, body.verdict)
    out["note_on_use"] = FEEDBACK_NOTE
    return out


@router.post("/api/reviews/{run_id}/feedback/missed", summary="Report a problem the review missed")
def add_missed(run_id: RunId, body: MissedIn, request: Request) -> dict:
    review_dict(run_id)   # 404 unless the review exists and finished
    saved = store.get(run_id) or {}
    n_lines = len((saved.get("code") or "").rstrip("\n").split("\n"))
    end = body.end_line or body.line
    if body.line > n_lines or end > n_lines or end < body.line:
        raise HTTPException(422, f"lines must be within 1..{n_lines} and end_line >= line")
    who = actor(request)
    out = store.add_feedback(run_id, "", "missed_vulnerability", body.severity, body.note, who, line=body.line,
                             end_line=end, title=body.title, category=body.category)
    store.audit(who, "finding.missed", run_id, {"line": body.line, "severity": body.severity})
    obs.count(obs.FEEDBACK, "missed_vulnerability")
    out["note_on_use"] = FEEDBACK_NOTE
    return out


@router.get("/api/reviews/{run_id}/feedback", summary="Feedback recorded for a review")
def list_feedback(run_id: RunId) -> list[dict]:
    return store.feedback(run_id)


@router.get("/api/feedback", summary="All feedback (newest first)")
def all_feedback(limit: int = Query(500, ge=1, le=5000)) -> list[dict]:
    return store.feedback(None, limit)


@router.get("/api/feedback/export", summary="Feedback as candidate benchmark cases (for human review)")
def export_feedback(request: Request, review_id: str | None = Query(None, pattern=ID_PATTERN)) -> dict:
    """Candidate eval cases built from feedback: accepted / severity-changed / missed problems become labelled
    problems, false positives become traps. They are returned for a person to check; nothing is written to the
    benchmark and nothing is retrained."""
    from evals.feedback_export import case_from_review
    rows = store.feedback(review_id, 5000)
    by: dict[str, list[dict]] = {}
    for r in rows:
        by.setdefault(r["review_id"], []).append(r)
    cases = []
    for rid, fbs in sorted(by.items()):
        saved = store.get(rid)
        if saved and saved.get("code"):
            c = case_from_review(rid, saved.get("filename") or "file.txt", saved["code"], saved.get("review") or {}, fbs)
            if c:
                cases.append(c)
    store.audit(actor(request), "feedback.export", review_id or "*", {"cases": len(cases)})
    return {"cases": cases, "note": "Candidates only: check keywords, severity and dev/held-out split before adding "
                                    "them to evals/cases_v2.py. Feedback is never used to change the model."}
