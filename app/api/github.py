"""GitHub App webhook: signature check, duplicate-delivery handling, PR review in the background."""
import json
import logging

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request

from app import store
from app.config import get_settings
from app.security import is_valid_signature

router = APIRouter(tags=["github"])
log = logging.getLogger("codereview-agent.github")
PR_ACTIONS = {"opened", "synchronize", "reopened", "ready_for_review"}


@router.post("/webhook", summary="GitHub App pull-request events (signature checked)")
async def webhook(request: Request, background: BackgroundTasks):
    s = get_settings()
    if not s.github_enabled:
        raise HTTPException(503, "GitHub App is not configured (set GITHUB_APP_ID, key and webhook secret)")
    body = await request.body()
    if not is_valid_signature(body, request.headers.get("X-Hub-Signature-256"), s.github_webhook_secret):
        raise HTTPException(401, "Invalid signature")
    event = request.headers.get("X-GitHub-Event", "")
    delivery = request.headers.get("X-GitHub-Delivery", "")
    payload = json.loads(body)
    if event == "ping":
        return {"msg": "pong"}
    if not store.claim_delivery(delivery, event):     # GitHub redelivers on timeouts and on manual "Redeliver"
        return {"msg": "duplicate delivery ignored"}
    if event == "pull_request" and payload.get("action") in PR_ACTIONS:
        pr = payload["pull_request"]
        if pr.get("draft"):
            return {"msg": "skipped draft PR"}
        repo, number = payload["repository"]["full_name"], pr["number"]
        sha = (pr.get("head") or {}).get("sha", "")
        if sha and not store.claim_delivery(f"pr:{repo}#{number}@{sha}", "pull_request"):
            return {"msg": f"commit {sha[:7]} already reviewed"}   # e.g. opened + ready_for_review, same commit
        store.audit("github", "webhook.pull_request", f"{repo}#{number}", {"action": payload.get("action"),
                                                                           "sha": sha, "delivery": delivery})
        background.add_task(_safe_pr_review, payload["installation"]["id"], repo, number)
        return {"msg": "review queued"}
    return {"msg": f"ignored event {event}"}


def _safe_pr_review(installation_id: int, repo: str, number: int) -> None:
    from app.github_bot import review_pull_request
    try:
        review_pull_request(installation_id, repo, number)
    except Exception:  # noqa: BLE001 - logged; a failed PR review must not crash the server
        log.exception("PR review failed for %s#%d", repo, number)
