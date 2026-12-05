"""FastAPI app: web UI, review API with live event streaming, and the GitHub webhook."""
import asyncio
import json
import logging
import os
from pathlib import Path

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app import store
from app.config import get_settings
from app.runs import manager
from app.security import is_valid_signature
from core import resources, routing, sandbox, static, supervisor
from core.llm import check_ollama, model_for, providers_status

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("codereview-agent")

WEB = Path(__file__).resolve().parent.parent / "web"
MAX_CODE_CHARS = 60_000

app = FastAPI(title="CodeReview Agent", version="1.0.0")
app.mount("/static", StaticFiles(directory=WEB), name="static")


@app.get("/", include_in_schema=False)
def index():
    return FileResponse(WEB / "index.html")


# ---------------- health ----------------

@app.get("/api/health")
def health():
    s = get_settings()
    info = {
        "provider": s.llm_provider,
        "models": {r: model_for(r) for r in ("planner", "bug", "security", "tests", "critic", "judge", "fix")},
        "tiers": routing.tier_models(),
        "routing": {m: routing.routing_table(m, "high") for m in ("fast", "standard", "deep")},
        "llm_max_concurrency": s.llm_max_concurrency,
        "embed_model": s.embed_model,
        "sandbox": sandbox.sandbox_mode(),
        "sandbox_setting": s.sandbox_mode,
        "review_mode": s.review_mode,
        "test_languages": sandbox.languages_status(),
        "static_tools": static.tools_available(),
        "rag": s.rag_enabled,
        "github_app": s.github_enabled,
    }
    info["fallback_provider"] = s.llm_fallback_provider or None
    info["providers"] = providers_status()  # configured / hosted / allowed: booleans only, never a key
    info["hosted_code_allowed"] = s.allow_hosted_code
    if s.llm_provider == "ollama":
        info["ollama"] = check_ollama()
        info["ready"] = info["ollama"]["reachable"] and not info["ollama"]["missing_models"]
    else:
        p = info["providers"].get(s.llm_provider, {})
        info["ready"] = bool(p.get("configured") and p.get("allowed"))
        if p and not p.get("allowed"):
            info["blocked"] = f"{s.llm_provider} is a hosted API: set ALLOW_HOSTED_CODE=true to send code to it"
    return info


@app.get("/api/resources")
def resource_snapshot():
    """Live CPU, RAM, GPU and VRAM, and which models Ollama has loaded (null where a source is unavailable)."""
    return resources.snapshot()


# ---------------- reviews ----------------

class ReviewRequest(BaseModel):
    filename: str = Field(min_length=1, max_length=200)
    code: str = Field(min_length=1)
    repo_path: str | None = Field(default=None, description="Optional local repo folder used for RAG context")
    mode: str = Field(default="", description="fast | standard | deep (empty = REVIEW_MODE setting)")


@app.post("/api/reviews")
def create_review(req: ReviewRequest):
    if len(req.code) > MAX_CODE_CHARS:
        raise HTTPException(413, f"File too large for one review ({len(req.code)} chars, max {MAX_CODE_CHARS}).")
    repo = None
    if req.repo_path and req.repo_path.strip():
        repo = os.path.expanduser(req.repo_path.strip())
        if not os.path.isdir(repo):
            raise HTTPException(400, f"Repo folder not found: {repo}")
    mode = (req.mode or get_settings().review_mode).lower()
    if mode not in supervisor.MODES:
        raise HTTPException(400, f"mode must be one of {', '.join(supervisor.MODES)}")
    run = manager.start(req.filename.strip(), req.code, repo, mode)
    return {"id": run.id, "mode": mode}


class EstimateRequest(BaseModel):
    filename: str = Field(min_length=1, max_length=200)
    code: str = Field(min_length=1)
    mode: str = ""


@app.post("/api/estimate")
def estimate(req: EstimateRequest):
    """Shown before a review starts: which agents will run, why, and roughly how long it takes."""
    from core.code_utils import language_of
    sp = supervisor.plan(req.code, language_of(req.filename), (req.mode or get_settings().review_mode).lower())
    return {"mode": sp.mode, "complexity": sp.complexity, "lines": sp.lines, "functions": sp.functions,
            "agents": [a for a in sp.agents if a != "judge"], "reasons": sp.reasons, "model_calls": sp.model_calls,
            "estimate": sp.estimate_seconds}


@app.get("/api/reviews/{run_id}/events")
async def review_events(run_id: str, request: Request):
    """Server-sent events: node progress and log lines while the review runs, then the result."""
    run = manager.get(run_id)
    if not run:
        raise HTTPException(404, "Review not found")

    async def stream():
        sent = 0
        while True:
            if await request.is_disconnected():
                return
            while sent < len(run.events):
                yield f"data: {json.dumps(run.events[sent])}\n\n"
                sent += 1
            if run.status != "running" and sent >= len(run.events):
                return
            await asyncio.sleep(0.15)

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.post("/api/reviews/{run_id}/cancel")
def cancel_review(run_id: str):
    return {"cancelled": manager.cancel(run_id)}


@app.get("/api/reviews")
def list_reviews():
    return store.recent()


@app.get("/api/reviews/{run_id}")
def get_review(run_id: str):
    run = manager.get(run_id)
    if run:
        return {"id": run.id, "filename": run.filename, "code": run.code, "status": run.status, "review": run.review}
    saved = store.get(run_id)
    if not saved:
        raise HTTPException(404, "Review not found")
    return saved


# ---------------- fixes (Phase 2) ----------------

def _review_dict(run_id: str) -> dict:
    run = manager.get(run_id)
    if run and run.review:
        return run.review
    saved = store.get(run_id)
    if not saved or not saved.get("review"):
        raise HTTPException(404, "Review not found or not finished")
    return saved["review"]


@app.get("/api/reviews/{run_id}/fixes")
def list_fixes(run_id: str):
    """Proposed patches for verified findings: unified diff, explanation, regression risk, verification evidence."""
    return _review_dict(run_id).get("fixes", [])


class Decision(BaseModel):
    note: str = Field(default="", max_length=500)


def _decide(run_id: str, fix_id: str, decision: str) -> dict:
    review = _review_dict(run_id)
    fx = next((f for f in review.get("fixes", []) if f.get("id") == fix_id), None)
    if fx is None:
        raise HTTPException(404, "Fix not found")
    if decision == "approved" and fx.get("status") == "failed":
        raise HTTPException(409, "A fix that failed regression validation cannot be approved")
    fx["approval"] = decision
    run = manager.get(run_id)
    if run and run.review is not review:
        run.review = review
    store.update_review(run_id, review)
    # approval only records the decision; nothing is written to any repository
    return {"fix": fx, "applied_to_repository": False,
            "note": "Decision recorded. No repository was changed; apply the diff yourself if you want it."}


@app.post("/api/reviews/{run_id}/fixes/{fix_id}/approve")
def approve_fix(run_id: str, fix_id: str, body: Decision | None = None):
    return _decide(run_id, fix_id, "approved")


@app.post("/api/reviews/{run_id}/fixes/{fix_id}/reject")
def reject_fix(run_id: str, fix_id: str, body: Decision | None = None):
    return _decide(run_id, fix_id, "rejected")


# ---------------- GitHub webhook ----------------

PR_ACTIONS = {"opened", "synchronize", "reopened", "ready_for_review"}


@app.post("/webhook")
async def webhook(request: Request, background: BackgroundTasks):
    s = get_settings()
    if not s.github_enabled:
        raise HTTPException(503, "GitHub App is not configured (set GITHUB_APP_ID, key and webhook secret)")
    body = await request.body()
    if not is_valid_signature(body, request.headers.get("X-Hub-Signature-256"), s.github_webhook_secret):
        raise HTTPException(401, "Invalid signature")
    event = request.headers.get("X-GitHub-Event", "")
    payload = json.loads(body)
    if event == "ping":
        return {"msg": "pong"}
    if event == "pull_request" and payload.get("action") in PR_ACTIONS:
        pr = payload["pull_request"]
        if pr.get("draft"):
            return {"msg": "skipped draft PR"}
        background.add_task(_safe_pr_review, payload["installation"]["id"], payload["repository"]["full_name"],
                            pr["number"])
        return {"msg": "review queued"}
    return {"msg": f"ignored event {event}"}


def _safe_pr_review(installation_id: int, repo: str, number: int) -> None:
    from app.github_bot import review_pull_request
    try:
        review_pull_request(installation_id, repo, number)
    except Exception:  # noqa: BLE001
        log.exception("PR review failed for %s#%d", repo, number)
