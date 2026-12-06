"""FastAPI app: web UI, REST API (app/api/*), job queue, and the GitHub webhook.

OpenAPI docs: /docs (Swagger UI) and /openapi.json.
"""
import json
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app import store
from app.api import reviews as reviews_api
from app.api import system as system_api
from app.auth import auth_and_rate_limit
from app.config import get_settings
from app.security import is_valid_signature

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("codereview-agent")

WEB = Path(__file__).resolve().parent.parent / "web"
MAX_CODE_CHARS = reviews_api.MAX_CODE_CHARS


@asynccontextmanager
async def lifespan(_app: FastAPI):
    s = get_settings()
    try:
        if s.job_backend == "inprocess":
            n = store.mark_unfinished_as_error()
            if n:
                log.warning("%d review(s) were unfinished when the server stopped; marked as error", n)
        if s.retention_days:
            log.info("retention: deleted %d review(s) older than %d days",
                     store.purge_older_than(s.retention_days), s.retention_days)
    except Exception:  # noqa: BLE001 - a database problem shows up in /api/ready, it must not stop the UI
        log.exception("startup database maintenance failed")
    yield


app = FastAPI(
    title="CodeReview Agent",
    version="1.1.0",
    description="Multi-agent code review with evidence-checked findings, sandboxed tests and verified fixes. "
                "Authentication: send `X-API-Key` when API_KEYS is set (localhost is exempt by default).",
    lifespan=lifespan,
)
app.middleware("http")(auth_and_rate_limit)
app.mount("/static", StaticFiles(directory=WEB), name="static")
app.include_router(system_api.router)
app.include_router(reviews_api.router)


@app.get("/", include_in_schema=False)
def index():
    return FileResponse(WEB / "index.html")


# ---------------- GitHub webhook ----------------

PR_ACTIONS = {"opened", "synchronize", "reopened", "ready_for_review"}


@app.post("/webhook", tags=["github"], summary="GitHub App pull-request events (signature checked)")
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
