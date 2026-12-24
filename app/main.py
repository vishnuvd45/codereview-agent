"""FastAPI app: web UI, REST API (app/api/*), job queue, and the GitHub webhook.

OpenAPI docs: /docs (Swagger UI) and /openapi.json.
"""
import logging
import os
import threading
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles

from app import accounts, store, tickets
from app.api import editor as editor_api
from app.api import github as github_api
from app.api import reviews as reviews_api
from app.api import system as system_api
from app.auth import auth_and_rate_limit
from app.config import get_settings
from app.runs import manager
from core import observability as obs
from dashboard.app import mount as mount_dashboard

obs.setup_logging()     # LOG_FORMAT=json (default) | text; credentials and code are never logged
obs.setup_tracing()     # no-op unless OTEL_ENABLED=true and opentelemetry-sdk is installed
obs.set_queue_source(lambda: manager.queue.stats())
log = logging.getLogger("codereview-agent")

WEB = Path(__file__).resolve().parent.parent / "web"
MAX_CODE_CHARS = reviews_api.MAX_CODE_CHARS


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    s = get_settings()
    try:
        if s.job_backend == "inprocess":
            n = store.mark_unfinished_as_error()
            if n:
                log.warning("%d review(s) were unfinished when the server stopped; marked as error", n)
        if s.retention_days:
            log.info("retention: deleted %d review(s) older than %d days",
                     store.purge_older_than(s.retention_days), s.retention_days)
    except Exception:
        log.exception("startup database maintenance failed")
    try:
        if names := accounts.apply_keys():
            log.info("stored keys in use: %s", ", ".join(names))
    except Exception:
        log.exception("the stored keys could not be read")
    stop = threading.Event()
    tickets.start_timer(stop)
    yield
    stop.set()


app = FastAPI(
    title="CodeReview Agent",
    version="2.0.0",
    description="Multi-agent code review with evidence-checked findings, sandboxed tests and verified fixes. "
                "Authentication: send `X-API-Key` when API_KEYS is set (localhost is exempt by default).",
    lifespan=lifespan,
)
app.middleware("http")(auth_and_rate_limit)


@app.middleware("http")
async def correlation_id(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
    """Every request gets a correlation id (the caller's X-Request-ID if it is safe, else a new one). It is in every
    log line of the request and returned in the X-Request-ID response header."""
    with obs.correlation(request.headers.get("x-request-id") or request.headers.get("x-correlation-id") or ""):
        response = await call_next(request)
        response.headers["X-Request-ID"] = obs.correlation_id()
        return response


@app.middleware("http")
async def signed_in_pages(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
    """With accounts the web page and the API's description are for signed-in people; the REST API checks by itself (app/auth.py)."""
    if accounts.enabled() and request.url.path in ("/", "/docs", "/redoc", "/openapi.json") and accounts.of_session(request.cookies.get(accounts.COOKIE, "")) is None:
        return RedirectResponse(f"/login?next={request.url.path}", status_code=303)
    return await call_next(request)


PUBLIC_PATHS = ("/webhook", "/health", "/healthz", "/readyz")


@app.middleware("http")
async def webhook_only(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
    """WEBHOOK_ONLY=true: for a server that the internet can reach. The web page and the API do not exist there."""
    if get_settings().webhook_only and request.url.path not in PUBLIC_PATHS:
        return Response("not found\n", status_code=404, media_type="text/plain")
    return await call_next(request)


@app.get("/metrics", include_in_schema=True, tags=["system"], summary="Prometheus metrics (text format)")
def prometheus_metrics() -> Response:
    if os.getenv("METRICS_ENABLED", "true").strip().lower() not in ("1", "true", "yes"):
        return Response("metrics disabled (METRICS_ENABLED=false)\n", status_code=404, media_type="text/plain")
    return Response(obs.metrics_text(), media_type="text/plain; version=0.0.4; charset=utf-8")
app.mount("/static", StaticFiles(directory=WEB), name="static")
app.include_router(system_api.router)
app.include_router(reviews_api.router)
app.include_router(github_api.router)
app.include_router(editor_api.router)
mount_dashboard(app)


@app.get("/", include_in_schema=False)
def index() -> FileResponse:
    return FileResponse(WEB / "index.html")
