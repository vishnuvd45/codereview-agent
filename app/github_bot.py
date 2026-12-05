"""GitHub App: review a pull request and post one review with inline comments.

Flow: get an installation token -> fetch the PR head commit into a temp folder (used for RAG and
for running tests with the repo on the path) -> run the agent graph on each changed file ->
post inline comments on changed lines, with one-click "suggestion" fixes where possible.
"""
import logging
import subprocess
import tempfile
import uuid
from pathlib import Path

from github import Auth, GithubIntegration
from github.GithubException import GithubException

from app import store
from app.config import get_settings
from core.code_utils import is_reviewable
from core.diff_utils import commentable_lines
from core.graph import run_review
from core.models import Finding, Review

log = logging.getLogger(__name__)
TAG = "<!-- codereview-agent -->"
ICON = {"critical": "⛔", "high": "🔴", "medium": "🟠", "low": "🟡", "info": "⚪"}


def _integration() -> GithubIntegration:
    s = get_settings()
    return GithubIntegration(auth=Auth.AppAuth(int(s.github_app_id), s.github_private_key))


def _fetch_commit(clone_url: str, sha: str, token: str, dest: str) -> None:
    url = clone_url.replace("https://", f"https://x-access-token:{token}@")
    for cmd in (["git", "init", "-q"], ["git", "fetch", "-q", "--depth", "1", url, sha],
                ["git", "checkout", "-q", "FETCH_HEAD"]):
        subprocess.run(cmd, cwd=dest, check=True, capture_output=True, timeout=180)


def comment_body(f: Finding, suggestion: bool) -> str:
    tags = " · ".join(x for x in (f.cwe, f.owasp, f"confidence {f.confidence}", f.status) if x)
    parts = [f"{ICON[f.severity]} **{f.title}** · {f.severity} · _{f.agent}_", f"<sub>{tags}</sub>", "", f.message]
    if f.evidence:
        parts += ["", f"**Evidence:** {f.evidence}"]
    if f.fix and suggestion:
        parts += ["", "```suggestion", f.fix, "```"]
    elif f.fix:
        parts += ["", "**Suggested fix:**", "```", f.fix, "```"]
    return "\n".join(parts)


def place_comments(review: Review, patch: str) -> tuple[list[dict], list[Finding]]:
    """Inline comments for findings on changed lines; the rest go to the summary."""
    allowed = commentable_lines(patch)
    inline, other = [], []
    for f in review.findings:
        span = set(range(f.line, f.end_line + 1))
        if span <= allowed:  # whole range is in the diff: multi-line comment + one-click suggestion
            c = {"path": review.filename, "line": f.end_line, "side": "RIGHT", "body": comment_body(f, True)}
            if f.end_line > f.line:
                c.update(start_line=f.line, start_side="RIGHT")
            inline.append(c)
        elif span & allowed:
            inline.append({"path": review.filename, "line": max(span & allowed), "side": "RIGHT",
                           "body": comment_body(f, False)})
        else:
            other.append(f)
    return inline, other


def summary_body(reviews: list[Review], other: list[tuple[str, Finding]], inline_count: int, skipped: int) -> str:
    from core.policy import SEV_ORDER
    risk = min((r.risk for r in reviews), key=lambda x: SEV_ORDER.get(x, 9), default="low")
    lines = [TAG, "## CodeReview Agent", f"**Merge risk:** {ICON[risk]} {risk} · **inline comments:** {inline_count}", ""]
    for r in reviews:
        passed = sum(t.ok for t in r.tests)
        tests = f" · tests {passed}/{len(r.tests)} passed ({r.sandbox_mode})" if r.tests else ""
        lines.append(f"**`{r.filename}`** · {r.risk} · {len(r.findings)} comments (critic removed "
                     f"{len(r.removed)} of {r.raw_count}){tests}")
        lines.append(f"> {r.summary}")
        lines.append("")
    if other:
        lines.append("### Findings outside the changed lines")
        lines += [f"- `{path}:{f.line}` {ICON[f.severity]} **{f.title}**: {f.message}" for path, f in other]
        lines.append("")
    if skipped:
        lines.append(f"_Skipped {skipped} file(s): limit is {get_settings().max_pr_files} files per review._")
    models = ", ".join(sorted({m for r in reviews for m in r.models.values() if m}))
    secs = sum(r.seconds for r in reviews)
    lines.append(f"<sub>Planner → bug, security, performance, tests (sandbox) → critic · {models} · {secs:.0f}s</sub>")
    return "\n".join(lines)


def review_pull_request(installation_id: int, repo_full_name: str, number: int) -> None:
    s = get_settings()
    gi = _integration()
    token = gi.get_access_token(installation_id).token
    gh = gi.get_github_for_installation(installation_id)
    pr = gh.get_repo(repo_full_name).get_pull(number)
    files = [f for f in pr.get_files() if f.patch and f.status != "removed" and is_reviewable(f.filename)]
    files.sort(key=lambda f: -f.additions)
    chosen, skipped = files[:s.max_pr_files], max(0, len(files) - s.max_pr_files)
    if not chosen:
        log.info("%s#%d: nothing reviewable", repo_full_name, number)
        return
    log.info("Reviewing %s#%d (%d files)", repo_full_name, number, len(chosen))
    reviews, inline, other = [], [], []
    with tempfile.TemporaryDirectory(prefix="cra-pr-") as tmp:
        _fetch_commit(pr.head.repo.clone_url, pr.head.sha, token, tmp)
        for f in chosen:
            path = Path(tmp) / f.filename
            if not path.exists():
                continue
            code = path.read_text(encoding="utf-8", errors="replace")
            review = run_review(f.filename, code, repo_dir=tmp)
            reviews.append(review)
            i, o = place_comments(review, f.patch)
            inline += i
            other += [(f.filename, x) for x in o]
            store.save(uuid.uuid4().hex[:12], f"github:{repo_full_name}#{number}", f.filename, code, "done", review)
    body = summary_body(reviews, other, len(inline), skipped)
    try:
        pr.create_review(commit=gh.get_repo(repo_full_name).get_commit(pr.head.sha), body=body, event="COMMENT",
                         comments=inline)
    except GithubException as e:
        log.warning("inline review rejected (%s); posting summary only", e.status)
        all_findings = [(r.filename, f) for r in reviews for f in r.findings]
        pr.create_issue_comment(summary_body(reviews, all_findings, 0, skipped))
    log.info("Posted review on %s#%d: %d inline comments", repo_full_name, number, len(inline))
