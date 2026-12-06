"""FastAPI app: web UI, REST API (app/api/*), job queue, and the GitHub webhook.

OpenAPI docs: /docs (Swagger UI) and /openapi.json.
"""
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app import store
from app.api import github as github_api
from app.api import reviews as reviews_api
from app.api import system as system_api
from app.auth import auth_and_rate_limit
from app.config import get_settings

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
app.include_router(github_api.router)


@app.get("/", include_in_schema=False)
def index():
    return FileResponse(WEB / "index.html")
