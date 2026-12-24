"""After a pull request is merged: which findings were fixed, merged as they were, or dismissed (core/post_merge.py), as one comment."""
from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import TYPE_CHECKING

from github.GithubException import GithubException

from app import github_bot, pr_state, team_memory, tickets
from core import dismissals, feedback, post_merge

if TYPE_CHECKING:
    from github.PullRequest import PullRequest
    from github.Repository import Repository

log = logging.getLogger(__name__)
TAG = "<!-- codereview-agent-merged -->"


def _reader(repo: Repository, sha: str) -> Callable[[str], str | None]:
    def read(path: str) -> str | None:
        """A file of the merged commit; None when it does not exist there."""
        try:
            found = repo.get_contents(path, ref=sha)
        except GithubException as e:
            if e.status == 404:
                return None
            raise
        return found.decoded_content.decode("utf-8", "replace").replace("\r\n", "\n") if not isinstance(found, list) else None
    return read


def reports(repo: str, number: int, policy: dict, now: float) -> list[str]:
    """The weekly and monthly sentences, with the first merge of a new week or month, when .codereview.yml asks for them."""
    before = pr_state.last_merge_before(repo, number)
    out = []
    if policy.get("weekly_summary") and (before is None or time.strftime("%G-%V", time.gmtime(before)) != time.strftime("%G-%V", time.gmtime(now))):
        earlier = [r for r in pr_state.history(repo, merged_only=True) if r["number"] != number]
        if text := post_merge.weekly(earlier, now):
            out.append(text)
    if policy.get("monthly_report") and (before is None or time.strftime("%Y-%m", time.gmtime(before)) != time.strftime("%Y-%m", time.gmtime(now))) and (rows := pr_state.ratings(repo)):
        out.append(feedback.monthly(rows, now))
    return out


def merged(repo: Repository, pr: PullRequest, now: float | None = None) -> list[dict]:
    """Compares the findings of a merged pull request with the merged code, stores the result and posts it. Returns the findings."""
    now, name = now or time.time(), repo.full_name
    known = pr_state.review_of(name, pr.number)
    rows = pr_state.history(name, pr.number)
    if known is None:
        return []
    github_bot._reactions(repo, pr)
    read = _reader(repo, pr.merge_commit_sha)
    team = team_memory.entries(name)
    keys = {e["key"] for e in team if e["kind"] == "finding"} | {r["fingerprint"] for r in dismissals.parse(read(dismissals.FILENAME) or "")}
    rules = {e["key"] for e in team if e["kind"] == "rule"}
    done = post_merge.compare(rows, read, lambda e: e["outcome"] == "dismissed" or e["fingerprint"] in keys or bool(e["rule"]) and e["rule"] in rules)
    more = reports(name, pr.number, known["policy"], now)
    pr_state.set_outcomes(name, pr.number, done, now)
    pr_state.set_fields(name, pr.number, state="merged")
    if made := [m for m in tickets.after_merge(name, pr.number, known["policy"], known["url"] or "") if m.created or m.failed]:
        where = {r["fingerprint"]: url for m in made for r, url in m.created}
        done = [{**r, "ticket": where.get(r["fingerprint"], r.get("ticket") or "")} for r in done]
        more += [f"No ticket for {len(m.failed) + m.left} finding(s): {m.failed[0][1]}" for m in made if m.failed]
    if rows:
        body = "\n\n".join([f"{TAG}\n{post_merge.markdown(done)}", *more])
        old = next((c for c in pr.get_issue_comments() if TAG in (c.body or "")), None)
        if old:
            old.edit(body)
        else:
            pr.create_issue_comment(body)
    log.info("%s#%d merged: %s", name, pr.number, post_merge.line_of(done))
    return done


def handle(installation_id: int, repo_name: str, number: int, was_merged: bool) -> None:
    """The webhook `pull_request.closed`."""
    if not was_merged:                             # nothing was shipped: the findings count nowhere
        rows = [{**r, "outcome": "closed"} for r in pr_state.history(repo_name, number) if r["outcome"] == "open"]
        for r in rows:
            pr_state.decide(repo_name, number, r["fingerprint"], "closed")
        pr_state.set_fields(repo_name, number, state="closed")
        return
    repo, _token = github_bot._connect(installation_id, repo_name)
    merged(repo, repo.get_pull(number))
