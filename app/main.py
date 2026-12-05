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
from core import sandbox, static
from core.llm import check_ollama, model_for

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
        "models": {r: model_for(r) for r in ("planner", "specialist", "tests", "critic")},
        "embed_model": s.embed_model,
        "sandbox": sandbox.sandbox_mode(),
        "test_languages": sandbox.languages_status(),
        "static_tools": static.tools_available(),
        "rag": s.rag_enabled,
        "github_app": s.github_enabled,
    }
    if s.llm_provider == "ollama":
        info["ollama"] = check_ollama()
        info["ready"] = info["ollama"]["reachable"] and not info["ollama"]["missing_models"]
    else:
        info["ready"] = bool(s.openai_api_key)
    return info


# ---------------- reviews ----------------

class ReviewRequest(BaseModel):
    filename: str = Field(min_length=1, max_length=200)
    code: str = Field(min_length=1)
    repo_path: str | None = Field(default=None, description="Optional local repo folder used for RAG context")


@app.post("/api/reviews")
def create_review(req: ReviewRequest):
    if len(req.code) > MAX_CODE_CHARS:
        raise HTTPException(413, f"File too large for one review ({len(req.code)} chars, max {MAX_CODE_CHARS}).")
    repo = None
    if req.repo_path and req.repo_path.strip():
        repo = os.path.expanduser(req.repo_path.strip())
        if not os.path.isdir(repo):
            raise HTTPException(400, f"Repo folder not found: {repo}")
    run = manager.start(req.filename.strip(), req.code, repo)
    return {"id": run.id}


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
