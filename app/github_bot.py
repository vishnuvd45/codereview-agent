"""GitHub App: review a pull request, comment once, report a check.

Flow: the webhook creates a check run "queued" and puts the pull request in a queue (app/pr_queue.py; MAX_PR_REVIEWS at a
time) -> check "in progress" (or a pending commit status when the App has no Checks permission) -> fetch the head commit and
the commit its branch started from into a temp folder, without history -> core/pr_reviewer.review_change: every changed file
goes through the review job queue (the same as the web UI, so one review uses the GPU at a time), then the cross-file checks ->
post only inline comments that are not already on the PR (fingerprint marker in each comment) -> create or update ONE
summary comment -> complete the check / status with the quality gate (blocks only on verified findings at GATE_SEVERITY
or above).

The bot never merges or pushes, and approves only when a repository asks for it (merge_policy: auto_approve_if_clean). Suggested patches are GitHub "suggestion" blocks a human may apply; only
verified patches become suggestions. Generated tests run for a pull request only in a Docker sandbox: the code comes from
whoever opened it. git is started with fixed argument lists and no shell (core/change_source.py).
"""
from __future__ import annotations

import logging
import re
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from github import Auth, GithubIntegration
from github.GithubException import GithubException

from app import accounts, pr_state, store, team_memory, tickets
from app.config import get_settings
from app.pr_queue import PullJob, PullQueue
from core import (
    auto_fix,
    change_source,
    config_file,
    cross_repo,
    dismissals,
    feedback,
    gate,
    pr_checks,
    sandbox,
    triage,
    walkthrough,
)
from core.change_source import ChangeError, ChangeSet
from core.diff_parser import FileChange, parse_diff
from core.diff_utils import added_lines, commentable_lines
from core.dismissals import fingerprint
from core.graph import Cancelled, run_static_review
from core.models import Finding, Review
from core.pr_reviewer import ChangeReview, FileJob, review_change
from core.report import money

if TYPE_CHECKING:
    from github.PullRequest import PullRequest
    from github.Repository import Repository

CheckHandle = tuple[str, Any] | None   # ("check", CheckRun) | ("status", sha) | None

log = logging.getLogger(__name__)
TAG = "<!-- codereview-agent -->"
FIX_TAG = "<!-- codereview-agent-fixes -->"
TEST_TAG = "<!-- codereview-agent-tests -->"
CONFLICT_TAG = "<!-- codereview-agent-conflicts -->"
FP = re.compile(r"<!-- cra-fp:([0-9a-f]{12}) -->")
RULE = re.compile(r"<!-- cra-rule:([\w:./-]{2,120}) -->")
CHECK_NAME = "CodeReview Agent"
STATUS_CONTEXT = "codereview-agent"
ICON = {"critical": "⛔", "high": "🔴", "medium": "🟠", "low": "🟡", "info": "⚪"}


def _integration() -> GithubIntegration:
    s = get_settings()
    return GithubIntegration(auth=Auth.AppAuth(int(s.github_app_id), s.github_private_key))


def _fetch_commit(clone_url: str, sha: str, token: str, dest: str) -> None:
    change_source.fetch_commits(clone_url, [sha], token, dest)


# ---------------- comments ----------------

def comment_body(f: Finding, suggestion: bool, fp: str = "", checked: bool = True) -> str:
    """`checked`: the fix agent verified this replacement. Only then is it a one-click suggestion."""
    tags = " · ".join(x for x in (f.cwe, f.owasp, f"confidence {f.confidence}", f.status) if x)
    parts = [f"{ICON[f.severity]} **{f.title}** · {f.severity} · _{f.agent}_", f"<sub>{tags}</sub>", "", f.message]
    if f.evidence:
        parts += ["", f"**Evidence:** {f.evidence}"]
    if f.related:
        parts += ["", "**See also:** " + ", ".join(f"`{x}`" for x in f.related[:8])]
    if f.fix and suggestion and checked:
        parts += ["", "```suggestion", f.fix, "```"]
    elif f.fix or f.idea:
        parts += ["", "**Suggested fix:**" if checked and f.fix else "**Idea (not proven, review before use):**", "```", f.fix or f.idea, "```"]
    if fp:
        parts.append(f"<!-- cra-fp:{fp} -->")
        if f.rule_id:
            parts.append(f"<!-- cra-rule:{f.rule_id} -->")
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


def _dashboard(reviews: list[Review]) -> list[str]:
    """Counts by severity, tests and fixes of the whole pull request."""
    found = [f for r in reviews for f in r.findings]
    rows = [("Verified", [f for f in found if f.status in gate.VERIFIED]), ("Not proven", [f for f in found if f.status not in gate.VERIFIED])]
    out = ["| Findings | " + " | ".join(f"{ICON[s]} {s}" for s in gate.SEVERITIES) + " | Total |", "| --- |" + " ---: |" * (len(gate.SEVERITIES) + 1)]
    out += [f"| {name} | " + " | ".join(str(sum(f.severity == s for f in fs)) for s in gate.SEVERITIES) + f" | {len(fs)} |" for name, fs in rows]
    tests = [t for r in reviews for t in r.tests]
    fixes = [x for r in reviews for x in r.fixes]
    facts = [f"**Files:** {sum(r.mode != 'cross-file' for r in reviews)} reviewed"]
    if tests:
        facts.append(f"**Generated tests:** {sum(t.ok for t in tests)} of {len(tests)} passed, "
                     f"{sum(t.outcome == 'source_bug' for t in tests)} proved a bug")
    if fixes:
        facts.append(f"**Fixes:** {sum(x.status == 'verified' for x in fixes)} of {len(fixes)} verified")
    return out + ["", " · ".join(facts), ""]


def summary_body(reviews: list[Review], other: list[tuple[str, Finding]], inline_count: int, skipped: int,
                 verdict: dict | None = None, sha: str = "", outside: int = 0, scope: str = "changed",
                 errors: list[str] | None = None, change: ChangeReview | None = None, notes: tuple[str, ...] = ()) -> str:
    from core.policy import SEV_ORDER
    affected = change.affected if change else []
    risk = min((r.risk for r in [*reviews, *affected]), key=lambda x: SEV_ORDER.get(x, 9), default="low")
    head = f" · commit `{sha[:7]}`" if sha else ""
    lines = [TAG, "## CodeReview Agent",
             f"**Merge risk:** {ICON[risk]} {risk} · **inline comments:** {inline_count}{head}", ""]
    if verdict:
        lines += [f"**Quality gate:** {gate.describe(verdict)}", ""]
    if change and change.walkthrough:
        lines += walkthrough.markdown(change.walkthrough)
    if change and change.triage:
        lines += triage.markdown(triage.from_dict(change.triage))
    if change:
        lines += pr_checks.markdown(change.checks)
    lines += _dashboard([*reviews, *affected])
    if affected:
        lines += ["### Broken by this pull request in files it does not change", ""]
        lines += [f"- `{r.filename}:{f.line}` {ICON[f.severity]} **{f.title}**: {f.message}" for r in affected for f in r.findings]
        lines.append("")
    lines += ["### Files", ""]
    for r in reviews:
        passed = sum(t.ok for t in r.tests)
        tests = f" · tests {passed}/{len(r.tests)} passed ({r.sandbox_mode})" if r.tests else ""
        verified = sum(f.status in gate.VERIFIED for f in r.findings)
        lines.append(f"**`{r.filename}`** · {r.risk} · {len(r.findings)} comments ({verified} verified; critic "
                     f"removed {len(r.removed)} of {r.raw_count}){tests}")
        lines.append(f"> {r.summary}")
        lines.append("")
    if other:
        lines.append("### Findings on changed code outside the diff context" if inline_count else "### Findings")
        lines += [f"- `{path}:{f.line}` {ICON[f.severity]} **{f.title}**: {f.message}" for path, f in other]
        lines.append("")
    hidden = [f"- `{r.filename}` {x.title}: {x.reason[6:]}" for r in [*reviews, *affected] for x in r.removed if x.reason.startswith("Team: ")]
    if hidden:
        lines += [f"<details><summary>{len(hidden)} finding(s) hidden by decisions of the team</summary>", "", *hidden[:50], "", "</details>", ""]
    if change and any(f.logic for f in change.files):
        lines += ["<details><summary>What changed in the logic</summary>", "", *[f"- `{f.path}` {x}" for f in change.files for x in f.logic[:8]][:60], "", "</details>", ""]
    if change and change.security:
        lines += ["<details><summary>Security scan</summary>", "", *(f"- {k}: {v}" for k, v in change.security.items()), "", "</details>", ""]
    if change and change.impact:
        lines += ["<details><summary>Where the changed code is used</summary>", "", *(f"- {x}" for x in change.impact), "", "</details>", ""]
    if scope == "changed" and outside:
        lines.append(f"_{outside} finding(s) on unchanged lines are not shown (PR_REVIEW_SCOPE=changed)._")
    if skipped:
        lines.append(f"_Skipped {skipped} file(s): limit is {get_settings().max_pr_files} files per review._")
    left_out = [f for f in change.files if f.skipped and f.status != "deleted"] if change else []
    if left_out:
        lines.append("_Not reviewed: " + ", ".join(f"`{f.path}` ({f.skipped})" for f in left_out[:10])
                     + (f" and {len(left_out) - 10} more" if len(left_out) > 10 else "") + "._")
    for e in [*(errors or []), *(change.notes if change else []), *notes]:
        lines.append(f"_⚠ {e}_")
    models = ", ".join(sorted({m for r in reviews for m in r.models.values() if m}))
    secs = change.seconds if change else sum(r.seconds for r in reviews)
    tokens = sum(r.tokens for r in reviews)
    cost = f" · {tokens} tokens · cost {money(change.cost_usd)}" if change and tokens else ""
    lines.append(f"<sub>Static analysis → specialists → tests (sandbox) → critic → verifier → cross-file checks · {models} · {secs:.0f}s{cost} · "
                 "this comment is updated on every push; the bot never merges · commands: `/codereview help`</sub>")
    return "\n".join(lines)[:65000]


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

def start_check(repo: Repository, sha: str, status: str = "in_progress") -> CheckHandle:
    """Check run (needs Checks: write), else a pending commit status (Commit statuses: write), else nothing."""
    if not get_settings().github_check_runs:
        return None
    try:
        return ("check", repo.create_check_run(name=CHECK_NAME, head_sha=sha, status=status))
    except GithubException as e:
        log.info("check run not created (%s); trying a commit status", e.status)
    try:
        repo.get_commit(sha).create_status(state="pending", description="Review running" if status == "in_progress" else "Review queued", context=STATUS_CONTEXT)
        return ("status", sha)
    except GithubException as e:
        log.info("commit status not created (%s); no check reported", e.status)
        return None


def check_running(handle: CheckHandle) -> None:
    """queued -> in progress."""
    if handle is not None and handle[0] == "check":
        try:
            handle[1].edit(status="in_progress")
        except GithubException as e:
            log.info("check not set to in progress (%s)", e.status)


def close_check(repo: Repository, handle: CheckHandle, conclusion: str, title: str) -> None:
    """Ends a check without a result: "cancelled" (out of date), "neutral" (the review failed), "success" (nothing to do)."""
    if handle is None:
        return
    try:
        if handle[0] == "check":
            handle[1].edit(status="completed", conclusion=conclusion, output={"title": title[:250], "summary": title[:1000]})
        else:
            repo.get_commit(handle[1]).create_status(state="success" if conclusion in ("success", "cancelled") else "error",
                                                     description=title[:140], context=STATUS_CONTEXT)
    except GithubException as e:
        log.warning("could not close the check (%s)", e.status)


def to_fix(verdict: dict) -> str:
    """What stands between this pull request and a successful check, for the top of the check's page."""
    if not verdict["blocked"]:
        return ""
    rows = [f"- `{b['path']}:{b['line']}` {ICON[b['severity']]} **{b['title']}** ({b['severity']}, {b['status']}, {b['id']})" for b in verdict["blocking"][:50]]
    if len(verdict["blocking"]) > 50:
        rows.append(f"- and {len(verdict['blocking']) - 50} more")
    rows += [f"- the check **{name}** failed" for name in verdict.get("checks", [])]
    return "\n".join(["### What has to be fixed before this can be merged", "", *rows, "", "A finding that is not a problem here: reply to its comment with \"ignore, because ...\". "
                      "The check is then worked out again without a new review.", "", ""])


def annotations(reviews: list[Review], verdict: dict) -> list[dict]:
    """The findings at their lines, for the Checks API (at most 50 in one request): what blocks first, then by severity."""
    blocking = {(b["path"], b["id"]) for b in verdict["blocking"]}
    # another repository ("billing: src/a.ts") has no place on this check
    found = sorted(((r.filename, f) for r in reviews if ": " not in r.filename for f in r.findings), key=lambda x: ((x[0], x[1].id) not in blocking, gate.SEVERITIES.index(x[1].severity)))
    out = []
    for path, f in found[:50]:
        proven = f.status in gate.VERIFIED
        level = "failure" if (path, f.id) in blocking else "warning" if proven and f.severity in ("critical", "high", "medium") else "notice"
        out.append({"path": path, "start_line": f.line, "end_line": f.end_line, "annotation_level": level, "title": f"[{f.severity}] {f.title}{'' if proven else ' (not proven)'}"[:255],
                    "message": (f.message + (f"\nEvidence: {f.evidence}" if f.evidence else ""))[:4000] or f.title})
    return out


def finish_check(repo: Repository, handle: CheckHandle, verdict: dict, summary: str, errored: bool, notes: list[dict] | None = None) -> None:
    """The result of a review: success, failure when something blocks, neutral when a file could not be reviewed. `notes`: annotations."""
    if handle is None:
        return
    title, summary = gate.describe(verdict), to_fix(verdict) + summary
    try:
        if handle[0] == "check":
            conclusion = "failure" if verdict["blocked"] else ("neutral" if errored else "success")
            output = {"title": title[:250], "summary": summary[:60000]}
            try:
                handle[1].edit(status="completed", conclusion=conclusion, output={**output, "annotations": notes} if notes else output)
            except GithubException as e:
                if not notes:
                    raise
                log.info("check without annotations (%s)", e.status)        # one bad line number must not leave the check open
                handle[1].edit(status="completed", conclusion=conclusion, output=output)
        else:
            state = "failure" if verdict["blocked"] else ("error" if errored else "success")
            repo.get_commit(handle[1]).create_status(state=state, description=title[:140], context=STATUS_CONTEXT)
    except GithubException as e:
        log.warning("could not complete the check (%s)", e.status)


def recheck(repo: Repository, number: int) -> dict | None:
    """Works out the check of a pull request again after somebody dismissed a finding (or brought one back), without a new review.
    Returns the new verdict; None when there is no stored review of the current commit."""
    from core import review_store
    known = pr_state.review_of(repo.full_name, number)
    if known is None or known["state"] != "open":
        return None
    pr = repo.get_pull(number)
    if pr.head.sha != known["sha"]:
        return None                                # a newer commit is being reviewed; it reads the decisions itself
    record, policy = known["record"], known["policy"]
    mute = team_memory.muter(repo.full_name, fingerprint)
    left: dict[str, list[Finding]] = {}
    for _, path, f in review_store.findings(record):
        if not mute(path, f, review_store.line_of(record, path, f)):
            left.setdefault(path, []).append(f)
    merge = gate.MergePolicy(tuple(policy["block_on"]) if policy.get("block_on") is not None else None, bool(policy.get("require_all_dismissed")))
    verdict = gate.combine([gate.evaluate(fs, policy.get("threshold", "high"), path=p, policy=merge) for p, fs in left.items()] or
                           [gate.evaluate([], policy.get("threshold", "high"), policy=merge)])
    gate.add_checks(verdict, policy.get("checks", []))
    handle: CheckHandle = None
    try:
        if known["check_kind"] == "check" and known["check_id"]:
            handle = ("check", repo.get_check_run(known["check_id"]))
        elif known["check_kind"] == "status":
            handle = ("status", known["sha"])
    except GithubException as e:
        log.info("the check of %s#%d cannot be read (%s); a new one is made", repo.full_name, number, e.status)
    handle = handle or start_check(repo, known["sha"])
    reviews = [Review.model_validate({**record["files"][p]["review"], "findings": fs}) for p, fs in left.items()]
    gone = len(record["order"]) - sum(map(len, left.values()))
    finish_check(repo, handle, verdict, f"{gone} finding(s) were dismissed by the team. {sum(map(len, left.values()))} are open.", bool(policy.get("errored")), annotations(reviews, verdict))
    pr_state.set_fields(repo.full_name, number, blocked=verdict["blocked"])
    try:                                           # the summary comment shows the same result
        for c in pr.get_issue_comments():
            if TAG in (c.body or ""):
                c.edit(re.sub(r"(?m)^\*\*Quality gate:\*\* .*$", lambda _m: f"**Quality gate:** {gate.describe(verdict)} ({gone} dismissed)", c.body, count=1))
                break
    except GithubException as e:
        log.info("summary not updated (%s)", e.status)
    return verdict


def may_approve(change: ChangeReview, policy: gate.MergePolicy, errors: list[str]) -> bool:
    """Whether the App approves: the repository asked for it, every changed source file was really reviewed, and nothing was found."""
    harmless = re.compile(r"^(renamed without changes|no content change|deleted)")
    unread = [f for f in change.files if f.skipped and not harmless.match(f.skipped) and not re.search(r"(?i)\.(md|rst|txt|png|jpe?g|gif|svg)$", f.path)]
    full = all(f.review.mode not in ("static", "cross-file") for f in change.files if f.review)
    return (policy.auto_approve_if_clean and not errors and not unread and full and bool(change.reviews) and not change.findings and not change.dismissed
            and not change.gate["blocked"] and not any(t.outcome == "source_bug" for r in change.reviews for t in r.tests))


def settle_approval(pr: PullRequest, repo: Repository, sha: str, approve: bool) -> str:
    """Approves a clean pull request once per commit, and takes an earlier approval of the App back when a new commit is not clean."""
    try:
        mine = [r for r in pr.get_reviews() if TAG in (r.body or "") and r.state == "APPROVED"]
        if approve:
            if any(r.commit_id == sha for r in mine):
                return "approved before"
            pr.create_review(commit=repo.get_commit(sha), event="APPROVE", body=f"{TAG}\nNo findings in `{sha[:7]}`. Approved because `auto_approve_if_clean` is on in .codereview.yml.")
            return "approved"
        for r in mine:
            r.dismiss("A newer commit has findings.")
        return "approval taken back" if mine else ""
    except GithubException as e:
        log.warning("approval not changed (%s)", e.status)
        return ""


# ---------------- review ----------------

def _connect(installation_id: int, repo_full_name: str) -> tuple[Repository, str]:
    gi = _integration()
    token = gi.get_access_token(installation_id).token
    return gi.get_github_for_installation(installation_id).get_repo(repo_full_name), token


def review_pull_request(installation_id: int, repo_full_name: str, number: int) -> dict:
    """Reviews a pull request now, without the queue."""
    repo, token = _connect(installation_id, repo_full_name)
    return run_pr_review(repo, repo.get_pull(number), token)


def _file_change(f: Any) -> FileChange:
    """A file from GitHub's list of changed files."""
    status = {"removed": "deleted", "changed": "mode"}.get(f.status, f.status)
    old = "" if status == "added" else getattr(f, "previous_filename", None) or f.filename
    hunks = parse_diff(f"--- a/x\n+++ b/x\n{f.patch}\n")[0].hunks if f.patch else []
    return FileChange(f.filename, old, status, hunks)


def load_change(repo: Repository, pr: PullRequest, token: str, folder: str,
                fetch: Callable[[str, str, str, str], None] = _fetch_commit) -> ChangeSet:
    """The pull request as a change, with the head commit in `folder`. The diff is made with git, because GitHub's API
    leaves out the text of large ones; its list of files is the fallback."""
    label, title = f"{repo.full_name}#{pr.number}", getattr(pr, "title", "") or ""
    text, url = getattr(pr, "body", "") or "", getattr(pr, "html_url", "") or f"https://github.com/{repo.full_name}/pull/{pr.number}"
    base = getattr(pr, "base", None)
    clone_url = (getattr(base, "repo", None) or pr.head.repo).clone_url    # the base repository has the head commit too, also of a deleted fork
    fetch(clone_url, pr.head.sha, token, folder)
    if base is not None and (Path(folder) / ".git").exists():
        try:
            start = repo.compare(base.sha, pr.head.sha).merge_base_commit.sha
            change_source.fetch_more(folder, clone_url, start, token)
            return change_source.from_commits(folder, start, pr.head.sha, label, url=url, title=title, description=text)
        except (GithubException, ChangeError) as e:
            log.warning("%s: no local diff (%s); using GitHub's list of files", label, str(e)[:200])
    return change_source.from_files([_file_change(f) for f in pr.get_files()], folder, label, title=title, url=url, description=text)


def repo_settings(cs: ChangeSet) -> tuple[config_file.ReviewConfig, list[str]]:
    """.codereview.yml from the base commit (a pull request cannot loosen the rules it is reviewed by), and what is wrong with
    it. `llm_provider` is not followed: where code is sent is decided by whoever runs the server."""
    try:
        cfg = config_file.of_change(config_file.parse(cs.config_text), cs)
        return cfg, list(cfg.pack_notes)
    except config_file.ConfigError as e:
        return config_file.ReviewConfig(), [f"The settings of this repository were not used: {e}"]


def tests_allowed() -> bool:
    """Generated tests run the code of the pull request. SANDBOX_MODE=local is meant for your own files, and here it would
    also run next to the App's private key, so it needs a second, explicit yes."""
    return sandbox.sandbox_mode() != "local" or get_settings().pr_tests_without_docker


def _queue_review(job: FileJob, source: str, cancelled: Callable[[], bool]) -> tuple[str, Review | None]:
    from app.runs import manager
    s = get_settings()
    run = manager.start(job.path, job.code, job.repo_dir, job.mode, source=source, change=job.change, use_tests=tests_allowed(),
                        rules=job.rules, slop=job.slop, feedback=job.feedback, custom=job.custom)
    end = time.time() + s.pr_review_timeout
    while True:
        status, data = manager.wait(run.id, timeout=min(1.0, max(0.0, end - time.time())))
        if status != "timeout":
            return status, Review.model_validate(data) if data else None
        if cancelled():
            manager.cancel(run.id)
            raise Cancelled()
        if time.time() >= end:
            manager.cancel(run.id)
            return "timeout", None


def _reactions(repo: Repository, pr: PullRequest) -> None:
    """Ratings by 👍 and 👎; a review does not fail because of them."""
    from app import pr_commands
    try:
        if n := pr_commands.collect_reactions(repo, pr):
            log.info("%s#%d: %d reaction(s) read", repo.full_name, pr.number, n)
    except Exception as e:
        log.info("reactions of %s#%d not read (%s)", repo.full_name, pr.number, type(e).__name__)


def _same_owner(repo_name: str, token: str) -> Callable[[Any], str]:
    """Other repositories of a multi-repo setup: only those of the same owner, so that a settings file cannot make the server fetch anything else."""
    def reach(s: Any) -> str:
        owner = repo_name.split("/")[0]
        if not re.fullmatch(rf"https://github\.com/{re.escape(owner)}/[\w.-]+/?", s.repo, re.I) or s.repo.rstrip("/").endswith(("/.", "/..")):
            raise ChangeError(f"the App reads only repositories of {owner} on github.com")
        return cross_repo.fetch(s.repo.rstrip("/"), get_settings().cache_dir, token)
    return reach


def owners_of(repo: Repository, base_sha: str, paths: list[str]) -> dict[str, int]:
    """Who changed these files before, by GitHub's list of commits (the App fetches no history). Login -> commits."""
    out: dict[str, int] = {}
    for path in paths[:8]:
        try:
            for i, c in enumerate(repo.get_commits(sha=base_sha, path=path)):
                if i >= 10:
                    break
                if login := getattr(c.author, "login", "") if c.author else "":
                    out[login] = out.get(login, 0) + 1
        except Exception as e:                         # a suggestion is not worth a failed review
            log.info("no commits for %s (%s)", path, type(e).__name__)
            break
    return out


def apply_triage(repo: Repository, pr: PullRequest, t: triage.Triage, config: triage.TriageConfig, before: list[str]) -> dict:
    """Sets labels and asks people for a review, when the repository wants that. `before`: labels the App set earlier, which it may take away;
    labels that people set are never removed."""
    done: dict = {"labels": before, "asked": []}
    if config.auto_label:
        try:
            have = {x.name for x in pr.get_labels()}
            known = {x.name for x in repo.get_labels()}
            for name in t.labels:
                if name not in known:
                    colour, text = triage.LABELS[name]
                    repo.create_label(name, colour, text)
            for name in set(before) & have - set(t.labels):
                pr.remove_from_labels(name)
            if new := [x for x in t.labels if x not in have]:
                pr.add_to_labels(*new)
            done["labels"] = sorted({*new, *(set(before) & set(t.labels))})
        except GithubException as e:
            log.warning("labels not set (%s): the App needs Pull requests: write, and Issues: write to create a label", e.status)
    if config.auto_assign and t.reviewers:
        try:
            users, _teams = pr.get_review_requests()
            asked = {u.login.lower() for u in users} | {r.user.login.lower() for r in pr.get_reviews() if r.user}
            people = [w for w, _ in t.reviewers if re.fullmatch(r"[\w-]{1,39}", w) and w.lower() not in asked and repo.has_in_collaborators(w)][:2] if len(asked) < 2 else []
            if people:
                pr.create_review_request(reviewers=people)
            done["asked"] = people
        except GithubException as e:
            log.warning("nobody was asked for a review (%s)", e.status)
    return done


def run_triage(repo: Repository, pr: PullRequest, change: ChangeReview, cs: ChangeSet, cfg: config_file.ReviewConfig) -> triage.Triage:
    paths = [c.old_path for c in cs.files if c.old_path]
    known = [r for r in pr_state.history(repo.full_name) if r["path"] in set(paths) and r["number"] != pr.number and r["verified"]]
    author = getattr(getattr(pr, "user", None), "login", "") or ""
    base = getattr(getattr(pr, "base", None), "sha", "") or ""
    return triage.for_change(cs, [f for _, f in change.findings], {f.path: f.logic for f in change.files}, cfg.triage, author,
                             owners=lambda: owners_of(repo, base, paths) if base else {}, known_bugs=len(known))


def push_fixes(repo: Repository, pr: PullRequest, token: str, change: ChangeReview, cs: ChangeSet, cfg: config_file.ReviewConfig) -> auto_fix.AutoFix | None:
    """Pushes verified fixes, when the server and the repository's base branch both allow it. Not to forks, and not on top of its own commit, so that a
    fix never starts the next one. None when nothing was pushed."""
    if not (get_settings().allow_auto_fix and cfg.auto_fix.enabled and cs.root and (Path(cs.root) / ".git").exists()):
        return None
    source = pr.head.repo
    if source is None or source.full_name != repo.full_name:
        return None
    try:
        if auto_fix.own_commit(change_source.git(cs.root, "log", "-1", "--format=%B", cs.head)):
            return None
        made = auto_fix.make(change, cs, cfg.auto_fix, cfg.tests, allow_local=get_settings().pr_tests_without_docker)
        if not made.may_push:
            log.info("%s#%d: no fixes pushed: %s", repo.full_name, pr.number, made.why_not)
            return None
        if repo.get_pull(pr.number).head.sha != cs.head:
            return None                                # somebody was faster; that commit gets its own review
        auto_fix.push(made, cs.root, cs.head, auto_fix.Target(source.clone_url, pr.head.ref, token))
        store.audit("github-app", "fix.push", f"{repo.full_name}#{pr.number}", {"commit": made.commit, "fixes": len(made.of("applied"))})
        return made
    except Exception:                                  # the review itself is more important
        log.exception("%s#%d: the fixes could not be pushed", repo.full_name, pr.number)
        return None


def remember_review(repo: Repository, pr: PullRequest, change: ChangeReview, code: dict[str, str], cfg: config_file.ReviewConfig, handle: CheckHandle, errored: bool,
                    labels: list[str] | None = None) -> None:
    """Keeps the review for questions about it, for its check, and for what happens after the merge."""
    from core import review_store
    author = getattr(getattr(pr, "user", None), "login", "") or ""
    record = review_store.make([(r, code.get(r.filename, "")) for r in change.reviews], label=change.label, mode=change.mode, url=change.url)
    merge = cfg.merge_policy
    policy = {"threshold": change.gate["threshold"], "block_on": merge.block_on, "require_all_dismissed": merge.require_all_dismissed,
              "checks": change.gate.get("checks", []), "errored": errored, "labels": labels or [], "weekly_summary": cfg.weekly_summary, "monthly_report": cfg.monthly_report, "integrations": tickets.as_data(cfg.integrations)}
    try:
        pr_state.save_review(repo.full_name, pr.number, sha=pr.head.sha, record=record, policy=policy, blocked=change.gate["blocked"], author=author, title=change.title,
                             url=change.url, check=handle)
        pr_state.set_fields(repo.full_name, pr.number, risk_score=change.triage.get("score"))
        pr_state.note_findings(repo.full_name, pr.number, [pr_state.entry_of(record, path, f) for _, path, f in review_store.findings(record)], author=author, sha=pr.head.sha)
    except Exception:                              # the review is posted already; only later questions miss it
        log.exception("the review of %s#%d could not be kept", repo.full_name, pr.number)


def run_pr_review(repo: Repository, pr: PullRequest, token: str, fetch: Callable[[str, str, str, str], None] = _fetch_commit,
                  review_file: Callable[[str, str, str, str], tuple[str, Review | None]] | None = None,
                  check: CheckHandle = None, cancelled: Callable[[], bool] = lambda: False, full: bool = False,
                  client: Callable[[], Any] | None = None) -> dict:
    """Reviews a pull request and posts the result. `check`: the check run the webhook created. `review_file`: how one file
    is reviewed (default: the job queue). `full`: review every file again, also those that did not change since the last push."""
    s = get_settings()
    name, sha = repo.full_name, pr.head.sha
    source = f"github:{name}#{pr.number}"
    if check is not None:
        check_running(check)

    def one(job: FileJob, _emit: Callable[[dict], None]) -> Review:
        if job.static_only:
            return run_static_review(job.path, job.code, job.slop, job.custom)
        if job.partial:
            raise RuntimeError("file content not available")
        status, review = review_file(job.path, job.code, job.repo_dir or "", source) if review_file else _queue_review(job, source, cancelled)
        if review is None:
            raise RuntimeError(f"review {status}")
        return review

    handle = check
    try:
        with tempfile.TemporaryDirectory(prefix="cra-pr-", ignore_cleanup_errors=True) as tmp:
            cs = load_change(repo, pr, token, tmp, fetch)
            handle = check or start_check(repo, sha)
            log.info("Reviewing %s#%d @%s (%d files)", name, pr.number, sha[:7], len(cs.files))
            cfg, problem = repo_settings(cs)
            remembered = team_memory.instructions(name)
            org = accounts.org()
            _reactions(repo, pr)
            learned = feedback.learn(pr_state.ratings(name))
            change = review_change(cs, mode=cfg.mode or org.mode or s.review_mode, review_file=one, cancelled=cancelled, threshold=cfg.fail_on or org.threshold or s.gate_severity,
                                   ignore_patterns=(*cfg.ignore_patterns, *org.blocked), rules_for=lambda path: (*cfg.rules_for(path), *remembered), mute=dismissals.both(team_memory.muter(name, fingerprint), dismissals.muter(dismissals.for_change(cs))), checks=cfg.checks,
                                   builtin_checks=dict(cfg.builtin_checks), describe=True, reuse=not full,
                                   severities=config_file.shown_severities(cfg.severity_threshold), client=client, slop=cfg.slop_detection, policy=cfg.merge_policy, learned=learned, custom=cfg.rules,
                                   security="scan" if cfg.security_scan else "", cve=cfg.security_cve,
                                   services=cfg.cross_repo, services_reach=_same_owner(name, token))
            change.notes += problem
            if change.reused:
                change.notes.append(f"{change.reused} of {len(change.files)} file(s) are the same as in an earlier review; their results were taken over. "
                                    "`/codereview full review` reviews everything again.")
            code = {r.filename: cs.read(r.filename) or "" for r in change.reviews}
            rated = None
            try:
                rated = run_triage(repo, pr, change, cs, cfg)
                change.triage = rated.as_dict()
            except Exception:
                log.exception("%s#%d: no triage", name, pr.number)
            fixed = push_fixes(repo, pr, token, change, cs, cfg)
    except Cancelled:
        close_check(repo, handle, "cancelled", "Stopped: a newer commit was pushed")
        return {"files": 0, "cancelled": True}
    except Exception as e:                         # the check must not stay "in progress" for ever
        close_check(repo, handle, "neutral", f"The review could not run: {type(e).__name__}")
        raise
    reviews = [f.review for f in change.files if f.review]
    errors = [f"`{f.path}`: {f.error}" for f in change.files if f.error]
    if not reviews and not change.affected and not errors:
        log.info("%s#%d: nothing reviewable", name, pr.number)
        close_check(repo, handle, "success", "Nothing to review in this pull request")
        return {"files": 0}
    patches = {c.path: c.patch for c in cs.files}
    inline: list[dict] = []
    other: list[tuple[str, Finding]] = []
    for r in reviews:
        i, o = place_comments(r, patches[r.filename], code[r.filename])
        inline += i
        other += [(r.filename, x) for x in o]
    verdict, outside = change.gate, sum(f.outside for f in change.files)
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
    notes = () if tests_allowed() or review_file else ("Generated tests were not run: there is no Docker sandbox here, and the code "
                                                       "of a pull request does not run without one.",)
    body = summary_body(reviews, other, len(inline), 0, verdict, sha, outside, s.pr_review_scope, errors, change, notes)
    summary_action = upsert_summary(pr, body)
    finish_check(repo, handle, verdict, body, bool(errors), annotations(change.reviews, verdict))
    earlier = (pr_state.review_of(name, pr.number) or {}).get("policy", {}).get("labels", [])
    set_labels = apply_triage(repo, pr, rated, cfg.triage, earlier) if rated else {"labels": earlier}
    remember_review(repo, pr, change, code, cfg, handle, bool(errors), set_labels["labels"])
    if fixed:
        pr.create_issue_comment(f"{auto_fix.comment(fixed)}\n{FIX_TAG}")
    approval = settle_approval(pr, repo, sha, may_approve(change, cfg.merge_policy, errors)) if cfg.merge_policy.auto_approve_if_clean else ""
    log.info("%s#%d: %d new inline comments (%d already posted), summary %s, gate %s", name, pr.number, posted,
             len(inline) - len(new), summary_action, "blocked" if verdict["blocked"] else "passed")
    return {"files": len(reviews), "inline_new": posted, "inline_existing": len(inline) - len(new),
            "summary": summary_action, "gate": verdict, "outside_scope": outside, "errors": errors,
            "affected": [r.filename for r in change.affected], "check": handle[0] if handle else None, **({"approval": approval} if approval else {}), **({"fix_commit": fixed.commit} if fixed else {})}


# ---------------- queue ----------------

_QUEUE: PullQueue | None = None
_QUEUE_LOCK = threading.Lock()


def _review_job(job: PullJob) -> None:
    repo, token = _connect(job.installation_id, job.repo)
    pr = repo.get_pull(job.number)
    if pr.state != "open" or (job.sha and pr.head.sha != job.sha):
        close_check(repo, job.check, "cancelled", "Closed or updated before the review started")
        return
    run_pr_review(repo, pr, token, check=job.check, cancelled=job.cancelled.is_set, full=job.full)


def _drop_job(job: PullJob, reason: str) -> None:
    log.info("%s: review of %s dropped: %s", job.key, job.sha[:7], reason)
    if job.check is not None:
        close_check(_connect(job.installation_id, job.repo)[0], job.check, "cancelled", f"Not reviewed: {reason}")


def queue() -> PullQueue:
    global _QUEUE
    with _QUEUE_LOCK:
        if _QUEUE is None:
            s = get_settings()
            _QUEUE = PullQueue(_review_job, _drop_job, s.max_pr_reviews, s.pr_queue_max)
        return _QUEUE


def queue_pull_request(installation_id: int, repo_full_name: str, number: int, full: bool = False) -> str:
    """Shows the check as queued and puts the pull request in the line."""
    repo, _ = _connect(installation_id, repo_full_name)
    pr = repo.get_pull(number)
    job = PullJob(installation_id, repo_full_name, number, pr.head.sha, start_check(repo, pr.head.sha, "queued"), full=full)
    return queue().submit(job)
