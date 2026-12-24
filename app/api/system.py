"""Service endpoints: health (configuration), liveness, readiness, live resources, metrics, queue, audit log."""
import os

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse

from app import db, pr_state, store
from app.auth import actor
from app.config import get_settings
from app.runs import manager
from core import feedback, resources, routing, sandbox, static
from core import observability as obs
from core.llm import check_ollama, model_for, providers_status

router = APIRouter(tags=["system"])


@router.get("/api/health", summary="Configuration and model readiness")
def health() -> dict:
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
        "auth": {"api_keys": bool(s.api_keys), "localhost_bypass": s.auth_localhost_bypass},
        "jobs": {"backend": s.job_backend, "workers": s.review_workers},
        "database": "sqlite" if db.is_sqlite() else s.database_url.split(":", 1)[0],
    }
    info["fallback_provider"] = s.llm_fallback_provider or None
    info["providers"] = providers_status()  # configured / hosted / allowed: booleans only, never a key
    info["hosted_code_allowed"] = s.allow_hosted_code
    info["observability"] = {"metrics": "/metrics", "tracing": obs.tracing_state(),
                             "log_format": os.getenv("LOG_FORMAT", "json")}
    if s.llm_provider == "ollama":
        info["ollama"] = check_ollama()
        info["ready"] = info["ollama"]["reachable"] and not info["ollama"]["missing_models"]
    else:
        p = info["providers"].get(s.llm_provider, {})
        info["ready"] = bool(p.get("configured") and p.get("allowed"))
        if p and not p.get("allowed"):
            info["blocked"] = f"{s.llm_provider} is a hosted API and ALLOW_HOSTED_CODE=false forbids sending code to it"
    return info


@router.get("/health", summary="Is the service able to work? For uptime checks (no configuration details)")
def health_check() -> JSONResponse:
    """200 when the database answers and the review queue accepts work, else 503. Safe to expose: no paths, models or keys."""
    s = get_settings()
    db_ok, _ = db.ping()
    try:
        queue_ok = manager.queue.healthy()
    except Exception:
        queue_ok = False
    body: dict = {"status": "ok" if db_ok and queue_ok else "error", "database": db_ok, "queue": queue_ok, "github_app": s.github_enabled}
    if s.github_enabled:
        from app import github_bot
        body["pull_requests"] = github_bot.queue().stats()
    return JSONResponse(body, status_code=200 if db_ok and queue_ok else 503)


@router.get("/healthz", include_in_schema=False)
@router.get("/api/healthz", summary="Liveness probe")
def liveness() -> dict:
    return {"status": "ok"}


@router.get("/readyz", include_in_schema=False)
@router.get("/api/ready", summary="Readiness probe (database and job queue)")
def readiness() -> JSONResponse:
    """200 when the database answers at the latest migration and the job queue can accept work.
    The model server is reported but does not fail readiness: static analysis still works without it."""
    db_ok, db_msg = db.ping()
    try:
        q_ok, q_info = manager.queue.healthy(), manager.queue.stats()
    except Exception as e:
        q_ok, q_info = False, {"error": str(e)[:200]}
    s = get_settings()
    model = check_ollama() if s.llm_provider == "ollama" else {"provider": s.llm_provider}
    body = {"ready": db_ok and q_ok, "database": db_msg, "queue": q_info, "model_server": model}
    return JSONResponse(body, status_code=200 if body["ready"] else 503)


@router.get("/api/resources", summary="Live CPU, RAM, GPU, VRAM and loaded models")
def resource_snapshot() -> dict:
    """null where a source is unavailable (no GPU, no nvidia-smi, Ollama not running)."""
    return resources.snapshot()


@router.get("/api/metrics", summary="Totals for the dashboard (counted from stored reviews)")
def metrics() -> dict:
    m = store.metrics()
    m["queue"] = manager.queue.stats()
    return m


@router.get("/api/queue", summary="Review queue state")
def queue_state() -> dict:
    st = manager.queue.stats()
    st["jobs"] = [{"id": r.id, "filename": r.filename, "status": r.status, "position": manager.position(r.id)}
                  for r in list(manager.runs.values()) if r.status in ("queued", "running")]
    return st


@router.get("/api/audit", summary="Audit log (newest first)")
def audit(limit: int = Query(100, ge=1, le=1000)) -> list[dict]:
    return store.audit_log(limit)


@router.post("/api/retention/purge", summary="Delete reviews older than N days")
def purge(request: Request, days: int = Query(..., ge=1, le=3650)) -> dict:
    n = store.purge_older_than(days)
    store.audit(actor(request), "retention.purge", detail={"days": days, "deleted": n})
    return {"deleted": n, "days": days}


@router.get("/api/stats/{repo:path}", summary="What became of the findings of a repository: fix rate per severity, category, developer and week, and ratings")
def repo_stats(repo: str) -> dict:
    ratings = pr_state.ratings(repo)
    return {**pr_state.stats(repo), "ratings": {"count": len(ratings), "false_positive_rate": feedback.false_positive_rate(ratings), "by_category": feedback.by_category(ratings),
                                                "month": feedback.monthly(ratings)}}
