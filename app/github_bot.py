"""GitHub App: review a pull request, comment once, report a check.

Flow: installation token -> check run "in progress" (or a pending commit status when the App has no Checks
permission) -> fetch the PR head commit into a temp folder (repository context for the agents and the test
sandbox) -> queue one review job per changed file (the same queue as the web UI, so only one review uses the GPU
at a time) -> keep findings on CHANGED lines (PR_REVIEW_SCOPE=changed, default) -> post only inline comments that
are not already on the PR (fingerprint marker in each comment) -> create or update ONE summary comment -> complete
the check / status with the quality gate (blocks only on verified findings at GATE_SEVERITY or above).

The bot never approves, merges or pushes. Suggested patches are GitHub "suggestion" blocks a human may apply.
git is started with fixed argument lists and no shell.
"""
from __future__ import annotations

import hashlib
import logging
import re
import subprocess  # nosec B404
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from github import Auth, GithubIntegration
from github.GithubException import GithubException

from app.config import get_settings
from core import gate
from core.code_utils import is_reviewable
from core.diff_utils import added_lines, commentable_lines
from core.models import Finding, Review

if TYPE_CHECKING:
    from github.PullRequest import PullRequest
    from github.Repository import Repository

CheckHandle = tuple[str, Any] | None   # ("check", CheckRun) | ("status", sha) | None

log = logging.getLogger(__name__)
TAG = "<!-- codereview-agent -->"
FP = re.compile(r"<!-- cra-fp:([0-9a-f]{12}) -->")
CHECK_NAME = "CodeReview Agent"
STATUS_CONTEXT = "codereview-agent"
ICON = {"critical": "⛔", "high": "🔴", "medium": "🟠", "low": "🟡", "info": "⚪"}


def _integration() -> GithubIntegration:
    s = get_settings()
    return GithubIntegration(auth=Auth.AppAuth(int(s.github_app_id), s.github_private_key))


def _fetch_commit(clone_url: str, sha: str, token: str, dest: str) -> None:
    url = clone_url.replace("https://", f"https://x-access-token:{token}@")
    for cmd in (["git", "init", "-q"], ["git", "fetch", "-q", "--depth", "1", url, sha],
                ["git", "checkout", "-q", "FETCH_HEAD"]):
        subprocess.run(cmd, cwd=dest, check=True, capture_output=True, timeout=180)  # nosec B603


# ---------------- comments ----------------

def fingerprint(path: str, f: Finding, code_line: str = "") -> str:
    """Stable across pushes that only move the code: path + rule/category + title + the code itself."""
    key = "|".join((path, f.rule_id or f.category, f.title.lower().strip(), (f.quote or code_line).strip()))
    return hashlib.sha256(key.encode()).hexdigest()[:12]


def comment_body(f: Finding, suggestion: bool, fp: str = "", checked: bool = True) -> str:
    """`checked`: the fix agent verified this replacement. Only then is it a one-click suggestion."""
    tags = " · ".join(x for x in (f.cwe, f.owasp, f"confidence {f.confidence}", f.status) if x)
    parts = [f"{ICON[f.severity]} **{f.title}** · {f.severity} · _{f.agent}_", f"<sub>{tags}</sub>", "", f.message]
    if f.evidence:
        parts += ["", f"**Evidence:** {f.evidence}"]
    if f.fix and suggestion and checked:
        parts += ["", "```suggestion", f.fix, "```"]
    elif f.fix:
        parts += ["", "**Suggested fix:**" if checked else "**Idea (not checked, review before use):**", "```", f.fix, "```"]
    if fp:
        parts.append(f"<!-- cra-fp:{fp} -->")
    return "\n".join(parts)


def place_comments(review: Review, patch: str, code: str = "") -> tuple[list[dict], list[Finding]]:
    """Inline comments for findings on lines in the diff; the rest go to the summary."""
    allowed = commentable_lines(patch)
    lines = code.split("\n") if code else []
    inline, other = [], []
    verified = {x.finding_id for x in review.fixes if x.status == "verified"}
    for f in review.findings:
        span = set(range(f.line, f.end_line + 1))
        fp = fingerprint(review.filename, f, lines[f.line - 1] if 0 < f.line <= len(lines) else "")
        if span <= allowed:  # whole range is in the diff: multi-line comment + one-click suggestion
            c = {"path": review.filename, "line": f.end_line, "side": "RIGHT", "body": comment_body(f, True, fp, f.id in verified)}
            if f.end_line > f.line:
                c.update(start_line=f.line, start_side="RIGHT")
            inline.append(c)
        elif span & allowed:
            inline.append({"path": review.filename, "line": max(span & allowed), "side": "RIGHT",
                           "body": comment_body(f, False, fp, f.id in verified)})
        else:
            other.append(f)
    return inline, other


def scope_to_changed(review: Review, patch: str) -> tuple[Review, int]:
    """Keep findings that touch added/changed lines. Returns the scoped review and how many were left out."""
    changed = added_lines(patch)
    keep = [f for f in review.findings if set(range(f.line, f.end_line + 1)) & changed]
    out = review.model_copy(update={"findings": keep})
    return out, len(review.findings) - len(keep)


def existing_fingerprints(pr: PullRequest) -> set[str]:
    found: set[str] = set()
    try:
        for c in pr.get_review_comments():
            found.update(FP.findall(c.body or ""))
    except GithubException as e:
        log.warning("could not list review comments (%s); duplicates cannot be detected", e.status)
    return found


def summary_body(reviews: list[Review], other: list[tuple[str, Finding]], inline_count: int, skipped: int,
                 verdict: dict | None = None, sha: str = "", outside: int = 0, scope: str = "changed",
                 errors: list[str] | None = None) -> str:
    from core.policy import SEV_ORDER
    risk = min((r.risk for r in reviews), key=lambda x: SEV_ORDER.get(x, 9), default="low")
    head = f" · commit `{sha[:7]}`" if sha else ""
    lines = [TAG, "## CodeReview Agent",
             f"**Merge risk:** {ICON[risk]} {risk} · **inline comments:** {inline_count}{head}", ""]
    if verdict:
        lines += [f"**Quality gate:** {gate.describe(verdict)}", ""]
    for r in reviews:
        passed = sum(t.ok for t in r.tests)
        tests = f" · tests {passed}/{len(r.tests)} passed ({r.sandbox_mode})" if r.tests else ""
        verified = sum(f.status in gate.VERIFIED for f in r.findings)
        lines.append(f"**`{r.filename}`** · {r.risk} · {len(r.findings)} comments ({verified} verified; critic "
                     f"removed {len(r.removed)} of {r.raw_count}){tests}")
        lines.append(f"> {r.summary}")
        lines.append("")
    if other:
        lines.append("### Findings on changed code outside the diff context")
        lines += [f"- `{path}:{f.line}` {ICON[f.severity]} **{f.title}**: {f.message}" for path, f in other]
        lines.append("")
    if scope == "changed" and outside:
        lines.append(f"_{outside} finding(s) on unchanged lines are not shown (PR_REVIEW_SCOPE=changed)._")
    if skipped:
        lines.append(f"_Skipped {skipped} file(s): limit is {get_settings().max_pr_files} files per review._")
    for e in errors or []:
        lines.append(f"_⚠ {e}_")
    models = ", ".join(sorted({m for r in reviews for m in r.models.values() if m}))
    secs = sum(r.seconds for r in reviews)
    lines.append(f"<sub>Static analysis → specialists → tests (sandbox) → critic → verifier · {models} · {secs:.0f}s · "
                 "this comment is updated on every push; the bot never approves or merges</sub>")
    return "\n".join(lines)


def upsert_summary(pr: PullRequest, body: str) -> str:
    """Edit the bot's existing summary comment instead of adding another one."""
    try:
        for c in pr.get_issue_comments():
            if TAG in (c.body or ""):
                c.edit(body)
                return "updated"
    except GithubException as e:
        log.warning("could not list issue comments (%s)", e.status)
    pr.create_issue_comment(body)
    return "created"


# ---------------- checks ----------------

def start_check(repo: Repository, sha: str) -> CheckHandle:
    """Check run (needs Checks: write), else a pending commit status (Commit statuses: write), else nothing."""
    if not get_settings().github_check_runs:
        return None
    try:
        return ("check", repo.create_check_run(name=CHECK_NAME, head_sha=sha, status="in_progress"))
    except GithubException as e:
        log.info("check run not created (%s); trying a commit status", e.status)
    try:
        repo.get_commit(sha).create_status(state="pending", description="Review running", context=STATUS_CONTEXT)
        return ("status", sha)
    except GithubException as e:
        log.info("commit status not created (%s); no check reported", e.status)
        return None


def finish_check(repo: Repository, handle: CheckHandle, verdict: dict, summary: str, errored: bool) -> None:
    if handle is None:
        return
    title = gate.describe(verdict)
    try:
        if handle[0] == "check":
            conclusion = "failure" if verdict["blocked"] else ("neutral" if errored else "success")
            handle[1].edit(status="completed", conclusion=conclusion,
                           output={"title": title[:250], "summary": summary[:60000]})
        else:
            state = "failure" if verdict["blocked"] else ("error" if errored else "success")
            repo.get_commit(handle[1]).create_status(state=state, description=title[:140], context=STATUS_CONTEXT)
    except GithubException as e:
        log.warning("could not complete the check (%s)", e.status)


# ---------------- review ----------------

def review_pull_request(installation_id: int, repo_full_name: str, number: int) -> dict:
    gi = _integration()
    token = gi.get_access_token(installation_id).token
    gh = gi.get_github_for_installation(installation_id)
    repo = gh.get_repo(repo_full_name)
    return run_pr_review(repo, repo.get_pull(number), token)


def _queue_review(filename: str, code: str, repo_dir: str, source: str) -> tuple[str, Review | None]:
    from app.runs import manager
    s = get_settings()
    run = manager.start(filename, code, repo_dir, s.review_mode, source=source)
    status, data = manager.wait(run.id, timeout=s.pr_review_timeout)
    return status, Review.model_validate(data) if data else None


def run_pr_review(repo: Repository, pr: PullRequest, token: str, fetch: Callable[[str, str, str, str], None] = _fetch_commit,
                  review_file: Callable[[str, str, str, str], tuple[str, Review | None]] = _queue_review) -> dict:
    s = get_settings()
    name, sha = repo.full_name, pr.head.sha
    files = [f for f in pr.get_files() if f.patch and f.status != "removed" and is_reviewable(f.filename)]
    files.sort(key=lambda f: -f.additions)
    chosen, skipped = files[:s.max_pr_files], max(0, len(files) - s.max_pr_files)
    if not chosen:
        log.info("%s#%d: nothing reviewable", name, pr.number)
        return {"files": 0}
    handle = start_check(repo, sha)
    log.info("Reviewing %s#%d @%s (%d files)", name, pr.number, sha[:7], len(chosen))
    reviews, inline, other, verdicts, errors, outside = [], [], [], [], [], 0
    with tempfile.TemporaryDirectory(prefix="cra-pr-") as tmp:
        fetch(pr.head.repo.clone_url, sha, token, tmp)
        for f in chosen:
            path = Path(tmp) / f.filename
            if not path.exists():
                continue
            code = path.read_text(encoding="utf-8", errors="replace")
            status, review = review_file(f.filename, code, tmp, f"github:{name}#{pr.number}")
            if review is None:
                errors.append(f"`{f.filename}`: review {status}")
                continue
            if s.pr_review_scope == "changed":
                review, n_out = scope_to_changed(review, f.patch)
                outside += n_out
            reviews.append(review)
            verdicts.append(gate.evaluate(review.findings, s.gate_severity, path=f.filename))
            i, o = place_comments(review, f.patch, code)
            inline += i
            other += [(f.filename, x) for x in o]
    verdict = gate.combine(verdicts) if verdicts else gate.evaluate([], s.gate_severity)
    seen = existing_fingerprints(pr)
    new = [c for c in inline if not (set(FP.findall(c["body"])) & seen)]
    posted = 0
    if new:
        try:
            pr.create_review(commit=repo.get_commit(sha), event="COMMENT", comments=new,
                             body=f"{TAG}\nCodeReview Agent: {len(new)} new comment(s) on `{sha[:7]}`. "
                                  "The summary comment is kept up to date.")
            posted = len(new)
        except GithubException as e:
            log.warning("inline review rejected (%s); findings go to the summary", e.status)
            listed = {(p, f.id) for p, f in other}
            other += [(r.filename, f) for r in reviews for f in r.findings if (r.filename, f.id) not in listed]
    body = summary_body(reviews, other, len(inline), skipped, verdict, sha, outside, s.pr_review_scope, errors)
    summary_action = upsert_summary(pr, body)
    finish_check(repo, handle, verdict, body, errored=bool(errors))
    log.info("%s#%d: %d new inline comments (%d already posted), summary %s, gate %s", name, pr.number, posted,
             len(inline) - len(new), summary_action, "blocked" if verdict["blocked"] else "passed")
    return {"files": len(reviews), "inline_new": posted, "inline_existing": len(inline) - len(new),
            "summary": summary_action, "gate": verdict, "outside_scope": outside, "errors": errors,
            "check": handle[0] if handle else None}
