"""One summary comment on a GitHub pull request or a GitLab merge request, for `cli.py --pr URL --comment` in a CI job.

It uses the token of the job (GITHUB_TOKEN or GITLAB_TOKEN) and only creates or updates the comment that carries this tool's mark.
The GitHub App (app/github_bot.py) does more: comments on lines, checks and commands.
"""
from __future__ import annotations

import os
from typing import Any

import httpx

from app.github_bot import TAG, summary_body
from core.change_source import (
    MR_URL,
    ChangeError,
    ChangeSet,
    github_token,
    gitlab_api,
    gitlab_call,
    gitlab_token,
    parse_pr_url,
)
from core.pr_reviewer import ChangeReview


def body_of(change: ChangeReview, cs: ChangeSet) -> str:
    """The summary comment, with every finding in it, because no comments are written on lines."""
    reviews = [f.review for f in change.files if f.review]
    listed = [(r.filename, f) for r in reviews for f in r.findings]
    outside = sum(f.outside for f in change.files)
    return summary_body(reviews, listed, 0, 0, change.gate, cs.head, outside, errors=[f"`{f.path}`: {f.error}" for f in change.files if f.error], change=change)


def _github(method: str, url: str, token: str, **kw: Any) -> Any:
    try:
        r = httpx.request(method, url, headers={"Accept": "application/vnd.github+json", "Authorization": f"Bearer {token}"}, timeout=30, **kw)
    except httpx.HTTPError as e:
        raise ChangeError(f"cannot reach GitHub: {str(e)[:200]}") from e
    if r.status_code >= 400:
        raise ChangeError(f"GitHub did not accept the comment (HTTP {r.status_code}): the token needs write access to pull requests")
    return r.json()


def upsert(url: str, body: str) -> str:
    """Creates or updates the comment. Returns "created" or "updated"."""
    if MR_URL.match(url.strip()):
        token = gitlab_token()
        if not token:
            raise ChangeError("--comment needs GITLAB_TOKEN with the scope api")
        api, _, number = gitlab_api(url)
        notes = f"{api}/merge_requests/{number}/notes"
        for n in gitlab_call("GET", f"{notes}?per_page=100&order_by=created_at&sort=asc", token):
            if TAG in (n.get("body") or "") and not n.get("system"):
                gitlab_call("PUT", f"{notes}/{n['id']}", token, json={"body": body})
                return "updated"
        gitlab_call("POST", notes, token, json={"body": body})
        return "created"
    host, name, number = parse_pr_url(url)
    token = github_token()
    if not token:
        raise ChangeError("--comment needs GITHUB_TOKEN with write access to pull requests")
    api = os.getenv("GITHUB_API_URL", "").rstrip("/") or ("https://api.github.com" if host in ("github.com", "www.github.com") else f"https://{host}/api/v3")
    for page in range(1, 11):
        found = _github("GET", f"{api}/repos/{name}/issues/{number}/comments?per_page=100&page={page}", token)
        for c in found:
            if TAG in (c.get("body") or ""):
                _github("PATCH", f"{api}/repos/{name}/issues/comments/{c['id']}", token, json={"body": body})
                return "updated"
        if len(found) < 100:
            break
    _github("POST", f"{api}/repos/{name}/issues/{number}/comments", token, json={"body": body})
    return "created"
