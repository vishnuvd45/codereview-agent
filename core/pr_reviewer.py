"""Reviews a whole change: every changed file through the normal pipeline, plus what only shows across files.

    change (core/change_source.py) -> leave out ignored, generated and binary files -> review the changed files in batches
    (core/graph.run_review, unchanged) -> cross-file checks (core/cross_file.py) -> keep what the change caused ->
    merge duplicates between files -> quality gate

- Each file gets its diff next to the full content, and a line about functions other changed files renamed or altered.
- Findings on lines the change did not touch are counted, not listed (PR_REVIEW_SCOPE=changed; "file" lists them).
- The first MAX_PR_FILES files, riskiest first, get the AI agents. The others get the static tools and the cross-file
  checks, and the result says so: a large change is never half-reviewed in silence.
- A file that the change breaks without touching it appears under `affected`.
The command line, the GitHub App and the MCP server all use `review_change`.
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
import uuid
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from app.config import get_settings
from core import (
    cache,
    cross_file,
    cross_repo,
    cve_checker,
    feedback,
    gate,
    ignore,
    indexer,
    policy,
    pr_checks,
    repo_index,
    routing,
    security_scan,
    semantic_diff,
    verify,
)
from core import walkthrough as walk
from core.change_source import ChangeSet, safe_read
from core.code_utils import REVIEWABLE, language_of
from core.diff_parser import ChangeContext, FileChange, numbered_hunks, removed_lines
from core.graph import Cancelled, Options, run_review, run_static_review
from core.models import Finding, RemovedFinding, Review
from core.rules_engine import Rule
from core.slop import SlopConfig

log = logging.getLogger(__name__)
Emit = Callable[[dict], None]
SKIP_DIRS = repo_index.SKIP_DIRS


class FileResult(BaseModel):
    """One changed file and what became of it."""
    path: str
    old_path: str = ""
    status: str = "modified"
    additions: int = 0
    deletions: int = 0
    change_kind: str = ""                          # semantic | cosmetic | mixed (core/semantic_diff.py), "" for new and unread files
    logic: list[str] = Field(default_factory=list)  # what changed in the logic
    review: Review | None = None
    outside: int = 0                               # findings on lines the change did not touch (not listed)
    skipped: str = ""                              # why it was not reviewed
    error: str = ""


class ChangeReview(BaseModel):
    """The review of a whole change."""
    id: str
    label: str
    url: str = ""
    title: str = ""
    base: str = ""
    head: str = ""
    mode: str = "standard"
    files: list[FileResult] = Field(default_factory=list)
    affected: list[Review] = Field(default_factory=list)   # files outside the change that it breaks
    notes: list[str] = Field(default_factory=list)
    security: dict[str, str] = Field(default_factory=dict)  # what the security scan checked (core/security_scan.py)
    triage: dict = Field(default_factory=dict)      # risk, labels and reviewers (core/triage.py), only when asked for
    impact: list[str] = Field(default_factory=list)        # what the change means for the rest of the repository (core/indexer.py)
    dismissed: int = 0                             # findings that are not shown because the team decided so
    gate: dict = Field(default_factory=dict)
    walkthrough: walk.Walkthrough | None = None     # what the change does (only when asked for)
    checks: list[pr_checks.CheckResult] = Field(default_factory=list)
    reused: int = 0                                # files whose review was taken over from an earlier review of the same content
    seconds: float = 0.0
    tokens: int = 0
    cost_usd: float | None = 0.0                   # estimate, see Review.cost_usd

    @property
    def reviews(self) -> list[Review]:
        """Everything with findings, grouped by file: changed files first, then files that the change breaks."""
        return [f.review for f in self.files if f.review] + self.affected

    @property
    def findings(self) -> list[tuple[str, Finding]]:
        return [(r.filename, f) for r in self.reviews for f in r.findings]


class FileJob(BaseModel):
    """What `review_file` gets: enough to run the pipeline for one file here, in the job queue, or in a test."""
    model_config = {"arbitrary_types_allowed": True}
    path: str
    code: str
    repo_dir: str | None = None
    change: ChangeContext | None = None
    mode: str = "standard"
    static_only: bool = False
    security_only: bool = False
    custom: tuple[Rule, ...] = ()                  # the project's rules with an id
    slop: SlopConfig | None = None                 # the slop detector, None = off
    rules: tuple[str, ...] = ()                    # the project's own rules (.codereview.yml)
    feedback: tuple[str, ...] = ()                 # how earlier findings were rated, for the critic
    partial: bool = False                          # only the part of the file that the diff shows is known


ReviewFile = Callable[[FileJob, Emit], Review]


def review_here(job: FileJob, emit: Emit, cancelled: Callable[[], bool] | None = None) -> Review:
    """Runs the pipeline for one file in this process."""
    if job.static_only:
        return run_static_review(job.path, job.code, job.slop, job.custom)
    # half a file cannot be linted, tested or patched: the tools would report the missing half
    options = Options(mode=job.mode, rules=job.rules, slop=job.slop, feedback=job.feedback, custom=job.custom, security_only=job.security_only)
    if job.partial:
        options.use_static = options.use_tests = options.use_fixes = options.use_rag = False
    return run_review(job.path, job.code, repo_dir=job.repo_dir, emit=emit, cancelled=cancelled, options=options, change=job.change)


# ---------------- choosing files ----------------

def why_skipped(change: FileChange, rules: ignore.IgnoreRules, code: str | None) -> str:
    """The reason a changed file is not reviewed, "" when it is."""
    pattern = rules.match(change.path)
    if change.status == "deleted":
        return "deleted (other files are checked for uses of it)"
    if change.status == "unmerged":
        return "has unresolved merge conflicts"
    if change.binary:
        return "binary file"
    if pattern:
        return f"ignored ({pattern})"
    if repo_index.is_denied(change.path):
        return "may hold secrets: its content is never sent to a model"
    if language_of(change.path) != "dockerfile" and (change.path.rsplit(".", 1)[-1].lower() not in REVIEWABLE or "." not in change.path.rsplit("/", 1)[-1]):
        return "not source code"
    if not change.hunks:
        return "renamed without changes" if change.status in ("renamed", "copied") else "no content change"
    if code is not None and ignore.is_generated(code):
        return "generated file"
    if code is None and change.additions == 0:
        return "only removed lines, and the rest of the file is not available"
    return ""


def partial_code(change: FileChange) -> str:
    """The lines of the "after" side that the diff shows, at their real line numbers; unknown lines are empty."""
    known = {x.new: x.text for h in change.hunks for x in h.lines if x.new}
    return "\n".join(known.get(n, "") for n in range(1, max(known, default=0) + 1)) + "\n"


def _spans(path: str, code: str) -> list[tuple[int, int]]:
    return [(s.start, s.end) for s in repo_index.parse_file(path, code).symbols if s.kind != "class"]


def scope_of(change: FileChange, code: str) -> tuple[tuple[int, int], ...]:
    """Line ranges a review of this change is about: the changed lines, and the whole function where code was only
    removed (deleting a check creates a bug at a line that did not change)."""
    touched = sorted(change.touched)
    only_removed = [n for n in touched if n not in change.added]
    spans = [s for s in _spans(change.path, code) if any(s[0] <= n <= s[1] for n in only_removed)]
    runs: list[list[int]] = []
    for n in touched:
        if runs and n == runs[-1][1] + 1:
            runs[-1][1] = n
        else:
            runs.append([n, n])
    return tuple([(a, b) for a, b in runs] + spans)


def context_for(change: FileChange, code: str, elsewhere: str, whole_file: bool, logic: str = "") -> ChangeContext:
    block = numbered_hunks(change)
    return ChangeContext(block, elsewhere, frozenset(change.added), () if whole_file else scope_of(change, code),
                         removed_lines(change), logic, "size limit" not in block.rsplit("\n", 1)[-1])


def dependency_files(root: str) -> dict[str, str]:
    """Files that declare packages, by path inside the repository."""
    out: dict[str, str] = {}
    base = Path(root)
    for folder, dirs, names in os.walk(root):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS and not d.startswith(".")]
        for n in names:
            rel = (Path(folder) / n).relative_to(base).as_posix()
            if (n == "package.json" or cross_file.PY_MANIFEST.search(rel)) and len(out) < 100:
                text = safe_read(root, rel)
                if text is not None:
                    out[rel] = text
    return out


# ---------------- after the per-file reviews ----------------

def _in_changed_function(f: Finding, change: FileChange, code: str) -> bool:
    return any(a <= f.line <= b and any(a <= n <= b for n in change.touched) for a, b in _spans(change.path, code))


def keep_changed(review: Review, change: FileChange, context: ChangeContext, code: str) -> tuple[Review, int]:
    """Only findings the change is responsible for. A failing test counts for the whole function it tests."""
    kept = [f for f in review.findings if context.in_scope(f.line, f.end_line)
            or (f.rule_id == "sandbox-test" and _in_changed_function(f, change, code))]
    left_out = len(review.findings) - len(kept)
    if not left_out:
        return review, 0
    ids = {f.id for f in kept}
    return review.model_copy(update={
        "findings": kept, "fixes": [x for x in review.fixes if x.finding_id in ids], "risk": policy.overall_risk(kept),
        "summary": verify.summarize(kept, 0, review.tests), "counts": {**review.counts, "final": len(kept), "outside_change": left_out}}), left_out


def only_severities(review: Review, severities: Sequence[str]) -> tuple[Review, int]:
    """The review with only these severities, and how many findings that leaves out."""
    kept = [f for f in review.findings if f.severity in severities]
    if len(kept) == len(review.findings):
        return review, 0
    ids = {f.id for f in kept}
    return review.model_copy(update={"findings": kept, "fixes": [x for x in review.fixes if x.finding_id in ids], "risk": policy.overall_risk(kept),
                                     "summary": verify.summarize(kept, 0, review.tests)}), len(review.findings) - len(kept)


NAMES = re.compile(r"[`'\"]([A-Za-z_]\w*)(?:\(\))?[`'\"]|\b([A-Za-z_]\w*_\w+|[a-z]+[A-Z]\w*)\b")
CALLERS = re.compile(r"(?i)\bcallers?\b|\bcall sites?\b|breaking change|\bother (files|modules|code|parts)\b|existing (code|usages?|calls)")
UNKNOWN = re.compile(r"(?i)undefined|not defined|does not exist|doesn't exist|not imported|cannot be found|missing import|unresolved")


def _named(f: Finding) -> set[str]:
    return {a or b for a, b in NAMES.findall(f"{f.title} {f.message}")}


def settle_across_files(results: list[FileResult], located: list[cross_file.Located], index: repo_index.RepoIndex | None,
                        notes: dict[str, str]) -> None:
    """Critic step for the whole change. An unproven claim about OTHER files is something the cross-file checks can
    decide: it is replaced by their finding, or rejected when the repository contradicts it. The same claim about the same
    code in several files becomes one finding that lists the other places."""
    seen: dict[tuple[str, str], tuple[str, Finding]] = {}
    for res in results:
        r = res.review
        if r is None:
            continue
        mine = [x.finding for x in located if x.path == res.path]
        caused = [x.finding for x in located if any(p.split(":")[0] == res.path for p in x.finding.related)]
        kept: list[Finding] = []
        for f in r.findings:
            reason = ""
            if f.status not in gate.VERIFIED:
                same = next((x for x in mine if abs(x.line - f.line) <= 1 and _named(x) & _named(f)), None)
                there = next((x for x in caused if CALLERS.search(f"{f.title} {f.message}") and _named(x) & _named(f)), None)
                if same or there:
                    reason = f"the cross-file check reports it with proof: {(same or there or f).title}"
                elif index is not None and UNKNOWN.search(f.title + " " + f.message) and (home := _defined_in(f, res.path, index)):
                    reason = f"checked in the repository: {home}"
                elif index is not None and CALLERS.search(f.title) and not caused and language_of(res.path) == "python" \
                        and "." not in notes.get(res.path, "").replace("=...", ""):
                    reason = "checked in the repository: no call breaks because of this change"
                key = (f.title.lower().strip(), " ".join(f.quote.split()))
                if not reason and key[1]:
                    if key in seen and seen[key][0] != res.path:
                        seen[key][1].related.append(f"{res.path}:{f.line}")
                        reason = f"same problem as in {seen[key][0]}, listed there"
                    else:
                        seen.setdefault(key, (res.path, f))
            if reason:
                r.removed.append(RemovedFinding(agent=f.agent, title=f.title, reason=f"Verifier: {reason}"))
            else:
                kept.append(f)
        if len(kept) != len(r.findings):
            r.findings = kept
            r.risk, r.summary = policy.overall_risk(kept), verify.summarize(kept, 0, r.tests)


def _defined_in(f: Finding, path: str, index: repo_index.RepoIndex) -> str:
    """Where a name that a claim calls undefined really comes from."""
    fi = index.files.get(path)
    for name in _named(f) if fi else ():
        for imp in fi.imports if fi else ():
            if name not in imp["names"]:
                continue
            home = index.module_file(imp["module"], path, imp.get("level", 0))
            if home and any(s.name == imp["names"][name] for s in index.files[home].symbols):
                return f"`{name}` is imported from {home} and defined there"
    return ""


def add_located(results: list[FileResult], located: Sequence[cross_file.Located], changes: dict[str, FileChange],
                rules: ignore.IgnoreRules) -> list[Review]:
    """Puts cross-file findings into the review of the file they are in. Returns reviews for files outside the change."""
    affected: dict[str, Review] = {}
    by_path = {r.path: r for r in results}
    for x in located:
        if rules.match(x.path):
            continue
        f = x.finding
        f.id = policy.finding_id(x.path, f)
        change = changes.get(x.path)
        f.diff = change.around(f.line, f.end_line) if change else ""
        if not f.diff:                             # the line itself did not change: show the change that breaks it
            for place in f.related:
                where, _, line = place.partition(":")
                if where in changes and line.isdigit():
                    f.diff = changes[where].around(int(line), int(line))
                    break
        res = by_path.get(x.path)
        if res is not None and res.review is not None:
            target = res.review
        else:
            what = "" if res is not None else "Not part of the change, but broken by it. "
            target = affected.setdefault(x.path, Review(filename=x.path, language=language_of(x.path), risk="info", summary=what,
                                                        mode="cross-file", agents_run=["cross-file"]))
        target.findings.append(f)
        target.raw_count += 1
    for r in [*affected.values(), *(res.review for res in results if res.review)]:
        if any(f.agent == cross_file.AGENT for f in r.findings):
            r.findings.sort(key=lambda f: (policy.SEV_ORDER[f.severity], f.line))
            prefix = r.summary if r.mode == "cross-file" else ""
            r.risk, r.summary = policy.overall_risk(r.findings), prefix + verify.summarize(r.findings, 0, r.tests)
    return list(affected.values())


# ---------------- the review ----------------

def parallel_files(total: int) -> int:
    """Files reviewed at the same time (PR_PARALLEL_FILES). auto: 2 with a local model, because the model gate still runs
    one call at a time and the tools and tests of the next file use the wait; 4 with a hosted provider."""
    value = os.getenv("PR_PARALLEL_FILES", "auto").strip().lower() or "auto"
    from core.llm import is_hosted
    n = int(value) if value.isdigit() else (4 if is_hosted(get_settings().llm_provider) else 2)
    return max(1, min(8, n, total or 1))


def batch_size() -> int:
    value = os.getenv("PR_BATCH_SIZE", "10").strip()
    return max(1, min(50, int(value))) if value.isdigit() else 10


def apply_mute(review: Review, mute: Callable[[str, Finding, str], str], code: str, path: str = "") -> int:
    """Takes out findings the team decided to ignore and returns how many. They stay in `removed`, with who decided it. `path`: the
    file's path in the repository, when it was reviewed under another name."""
    lines = code.split("\n")
    kept = []
    for f in review.findings:
        if why := mute(path or review.filename, f, lines[f.line - 1] if 0 < f.line <= len(lines) else ""):
            review.removed.append(RemovedFinding(agent=f.agent, title=f.title, reason=f"Team: {why}"))
        else:
            kept.append(f)
    hidden = len(review.findings) - len(kept)
    if hidden:
        ids = {f.id for f in kept}
        review.findings, review.fixes = kept, [x for x in review.fixes if x.finding_id in ids]
        review.risk, review.summary = policy.overall_risk(kept), verify.summarize(kept, 0, review.tests)
    return hidden


def _reuse_key(job: FileJob, uses: set[str], cs: ChangeSet) -> str:
    """Same file, same change to it, same content of the files it uses, same rules, models and tools: the review is still valid.
    Other files of the repository may differ, so a push to a large pull request only costs what it touched."""
    parts = cache.review_identity(job.path, job.code, job.mode, routing.routing_table(job.mode, routing.risk_of(job.code)), None,
                                  {"static": job.static_only, "partial": job.partial, "rules": list(job.rules), "slop": repr(job.slop), "feedback": list(job.feedback), "custom": repr(job.custom), "security": job.security_only})
    near = {p: cache.key(cs.read(p) or "") for p in sorted(uses)}
    return cache.key(json.dumps({**parts, "uses": near, "change": job.change.digest() if job.change else ""}, sort_keys=True, default=str))


def _usage(clients: Sequence[Any]) -> tuple[int, float]:
    use = [getattr(c, "usage", None) for c in clients]
    return sum(u.prompt_tokens + u.output_tokens for u in use if u), sum(getattr(u, "cost", 0.0) for u in use if u)


def review_change(cs: ChangeSet, *, mode: str = "standard", static_only: bool = False, emit: Emit | None = None,
                  cancelled: Callable[[], bool] | None = None, review_file: ReviewFile | None = None, threshold: str | None = None,
                  max_files: int | None = None, scope: str | None = None, ignore_patterns: Sequence[str] = (),
                  rules: Sequence[str] = (), severities: Sequence[str] = gate.SEVERITIES,
                  rules_for: Callable[[str], Sequence[str]] | None = None, checks: Sequence[pr_checks.Check] = (),
                  builtin_checks: dict[str, str] | None = None, describe: bool = False, reuse: bool = False,
                  client: Callable[[], Any] | None = None, mute: Callable[[str, Finding, str], str] | None = None,
                  index_store: str | None = None, slop: SlopConfig | None = None, policy: gate.MergePolicy | None = None,
                  learned: feedback.Learned | None = None, custom: Sequence[Rule] = (), security: str = "", cve: bool = False,
                  services: cross_repo.CrossRepo | None = None, services_store: str | None = None,
                  services_reach: Callable[[cross_repo.Service], str] | None = None) -> ChangeReview:
    """Reviews every changed file and the effects between files.

    `review_file`: how one file is reviewed (default: here; the GitHub App uses the job queue). `max_files`: files that get
    the AI agents (default MAX_PR_FILES). `scope`: "changed" or "file" (default PR_REVIEW_SCOPE). `ignore_patterns` and
    `rules`: from .codereview.yml or the command line; `severities`: which findings are shown and count for the gate.
    `rules_for`: the rules for one path, instead of `rules`. `checks`, `builtin_checks`: see core/pr_checks.py (None: no checks).
    `describe`: also say what the change does (core/walkthrough.py). `reuse`: take over the review of a file that is the same
    as in an earlier review. `client`: the model for the summary and the checks in words (default: the critic's model).
    `mute`: (path, finding, its code line) -> why a finding is not to be shown, "" when it is. `index_store`: folder of the code
    index of a working copy (core/indexer.py); without it the index is only in memory. `policy`: what blocks, instead of the
    threshold. `learned`: ratings of earlier findings. `custom`: the project's rules with an id (core/rules_engine.py).
    `security`: "scan" also looks for secrets and at packages, "only" is the security review (core/security_scan.py); `cve`: may ask osv.dev.
    `services`: the services of a monorepo or of several repositories (core/cross_repo.py), `services_reach`: the folder of another repository."""
    s = get_settings()
    start = time.perf_counter()
    emit = emit or (lambda e: None)
    stop = cancelled or (lambda: False)
    run_one = review_file or (lambda job, em: review_here(job, em, cancelled))
    threshold = threshold or s.gate_severity
    whole_file = (scope or s.pr_review_scope) == "file"
    limit = s.max_pr_files if max_files is None else max_files
    skip = ignore.IgnoreRules(cs.ignore_text, ignore_patterns)
    out = ChangeReview(id=uuid.uuid4().hex[:12], label=cs.label, url=cs.url, title=cs.title, base=cs.base, head=cs.head,
                       mode="static" if static_only else mode, notes=list(cs.notes))
    changes = {c.path: c for c in cs.files}
    index = repo_index.build(cs.root) if cs.root else None
    if index and index.stats.get("skipped"):
        out.notes.append(f"Large repository: cross-file checks and context use the first {repo_index.MAX_FILES} source files.")
    notes = cross_file.describe_changes(cs.files, cs.read, cs.before)

    told = feedback.critic_notes(learned)
    jobs: list[tuple[FileResult, FileJob]] = []
    depends: dict[str, set[str]] = {}
    for c in cs.files:
        res = FileResult(path=c.path, old_path=c.old_path if c.old_path != c.path else "", status=c.status,
                         additions=c.additions, deletions=c.deletions)
        out.files.append(res)
        code = cs.read(c.path) if c.status not in ("deleted", "unmerged") and not c.binary else None
        res.skipped = why_skipped(c, skip, code)
        if res.skipped:
            continue
        partial = code is None
        code = partial_code(c) if code is None else code
        if not code.strip():
            res.skipped = "empty file"
            continue
        if partial and static_only:
            res.skipped = "only part of the file is in the diff, and static tools need all of it"
            continue
        uses = {h.partition("::")[0] for _, h in index.callees_of(c.path)} if index else set()
        if index:
            fi = index.files.get(c.path)
            uses |= {m for i in (fi.imports if fi else []) if (m := index.module_file(i["module"], c.path, i.get("level", 0)))}
        elsewhere = "\n".join(f"- {p}: {t}" for p, t in notes.items() if p != c.path and (p in uses or p not in (index.files if index else {})))
        old = cs.before(c.old_path) if c.old_path and not partial else None
        meaning = semantic_diff.analyze(c.path, old, code, c) if old and s.semantic_diff else None
        if meaning:
            res.change_kind, res.logic = meaning.kind, [f"{e.where}: {e.text}" for e in meaning.events[:12]]
        same_program = res.change_kind == "cosmetic"
        jobs.append((res, FileJob(path=c.path, code=code, repo_dir=cs.root, mode=mode, static_only=static_only or same_program, partial=partial, security_only=security == "only", slop=slop if security != "only" and slop and slop.applies(c.path) else None, feedback=told, custom=tuple(r for r in custom if r.applies(c.path)), rules=tuple(rules_for(c.path) if rules_for else rules),
                                  change=context_for(c, code, elsewhere[:1200], whole_file, meaning.summary() if meaning else ""))))
        depends[c.path] = uses
        if partial:
            out.notes.append(f"{c.path}: only the part shown in the diff was reviewed (no static tools, tests or fixes), because the "
                             "full file is not available.")
    # riskiest files first; the rest of a very large change still gets every check that needs no model
    jobs.sort(key=lambda j: (j[0].change_kind == "cosmetic", routing.risk_of(j[1].code) != "high", -j[0].additions - j[0].deletions, j[0].path))
    logic = sum(r.change_kind != "cosmetic" for r, _ in jobs)
    if logic < len(jobs) and not static_only:
        names = ", ".join(r.path for r, _ in jobs[logic:logic + 6]) + (" ..." if len(jobs) - logic > 6 else "")
        out.notes.append(f"{len(jobs) - logic} file(s) changed only in layout, comments, names of local variables or order, so the AI agents did not read them: {names}")
    if not static_only and logic > limit:
        for _, job in jobs[limit:]:
            job.static_only = True
        out.notes.append(f"{logic - limit} of {logic} files got the static tools and cross-file checks only, no AI agents "
                         f"(limit: MAX_PR_FILES={limit}).")

    total, done = len(jobs), 0
    n, size = parallel_files(total), batch_size()

    def one(item: tuple[FileResult, FileJob]) -> None:
        nonlocal done
        res, job = item
        if stop():
            raise Cancelled()
        if job.static_only and job.partial:
            res.skipped = "only part of the file is in the diff, and static tools need all of it"
            return
        began = time.perf_counter()
        emit({"type": "file", "path": res.path, "status": "start", "done": done, "total": total})
        try:
            key = _reuse_key(job, depends.get(res.path, set()), cs) if reuse and s.review_cache else ""
            known = cache.get_review(key) if key else None
            if known:
                review = Review.model_validate(known).model_copy(update={"cached": True, "tokens": 0, "cost_usd": 0.0, "seconds": 0.0})
                out.reused += 1
            else:
                review = run_one(job, lambda e: emit({**e, "file": res.path}))
                if key and not review.errors:
                    cache.put_review(key, review.model_dump())
        except Cancelled:
            raise
        except Exception as e:                     # one file must not take the others with it
            res.error = str(e)[:300] or type(e).__name__
            log.warning("review of %s failed: %s", res.path, res.error)
        else:
            res.review, res.outside = keep_changed(review.model_copy(deep=True), changes[res.path], job.change or ChangeContext(), job.code)
            if res.change_kind == "cosmetic" and not whole_file and res.review.findings:      # the same program as before: nothing here is this change's doing
                res.outside += len(res.review.findings)
                res.review = res.review.model_copy(update={"findings": [], "fixes": [], "risk": "low", "summary": "Only layout, comments or names changed: the program is the same."})
            for f in res.review.findings:
                f.diff = changes[res.path].around(f.line, f.end_line)
        done += 1
        emit({"type": "file", "path": res.path, "status": "error" if res.error else "done", "done": done, "total": total,
              "seconds": round(time.perf_counter() - began, 1), "note": res.error})

    batches = [jobs[i:i + size] for i in range(0, total, size)]
    for i, batch in enumerate(batches, 1):
        if len(batches) > 1:
            emit({"type": "log", "tag": "batch", "level": "info", "msg": f"batch {i} of {len(batches)}: {len(batch)} files, {n} at a time"})
        with ThreadPoolExecutor(max_workers=n, thread_name_prefix="pr-file") as pool:
            for future in [pool.submit(one, item) for item in batch]:
                future.result()

    located = cross_file.check(cs.files, cs.read, cs.before, index, dependency_files(cs.root) if cs.root else {})
    settle_across_files(out.files, located, index, notes)
    if index and s.code_index:
        effect = indexer.impact(indexer.refresh(cs.root or "", index_store), cs.files, cs.read, cs.before)
        asked_for = " ".join(x.finding.title for x in located if x.finding.rule_id == "crossfile:removed-route")
        located += [x for x in effect.located if not any(f"`{word}`" in asked_for for word in x.finding.title.split())]
        out.impact += effect.lines()
    if services and cs.root:
        found, told = cross_repo.review(services, cs.root, cs.files, cs.read, cs.before, {(x.path, x.finding.line) for x in located}, services_store, services_reach)
        located += found
        out.impact += told
    if security:
        if security == "only":
            located = []
            for holder in out.files:
                if holder.review:
                    holder.review = security_scan.only_security(holder.review)
        more, out.security = security_scan.scan_change([c for c in cs.files if not skip.match(c.path) or cve_checker.MANIFEST.search(c.path)], cs.read, cs.before, cve)
        have = {(r.filename, f.line) for r in out.reviews for f in r.findings if f.category == "secret"}
        located += [x for x in more if x.finding.category != "secret" or (x.path, x.finding.line) not in have]
    out.affected = add_located(out.files, located, changes, skip)
    emit({"type": "log", "tag": "cross-file", "level": "info", "msg": f"{len(located)} problem(s) between files"})
    if mute:
        for r in out.reviews:
            out.dismissed += apply_mute(r, mute, cs.read(r.filename) or "")
        out.affected = [r for r in out.affected if r.findings]
    if learned:
        for r in out.reviews:
            out.dismissed += learned.apply(r)
    hidden = 0
    for holder in out.files:
        if holder.review:
            holder.review, n_hidden = only_severities(holder.review, severities)
            hidden += n_hidden
    affected = [only_severities(r, severities) for r in out.affected]
    out.affected, hidden = [r for r, _ in affected if r.findings], hidden + sum(n for _, n in affected)
    if hidden:
        out.notes.append(f"{hidden} finding(s) of other severities are not shown.")
    verdicts = [gate.evaluate(r.findings, threshold, path=r.filename, policy=policy) for r in out.reviews]
    out.gate = gate.combine(verdicts) if verdicts else gate.evaluate([], threshold, policy=policy)
    asked: list[Any] = []

    def ask() -> Any:
        from core.llm import get_client
        asked.append(client() if client else get_client("critic", mode))
        return asked[-1]
    model = None if static_only else ask
    if describe:
        out.walkthrough = walk.write(cs, index, model)
    if builtin_checks is not None:
        out.checks = [*pr_checks.built_in(cs, builtin_checks), *pr_checks.in_words(checks, cs, model)]
        gate.add_checks(out.gate, [c.name for c in out.checks if c.blocks])
    tokens, cost = _usage(asked)
    out.tokens = sum(r.tokens for r in out.reviews) + tokens
    costs = [*(r.cost_usd for r in out.reviews), cost]
    out.cost_usd = None if None in costs else round(sum(c for c in costs if c), 6)
    out.seconds = round(time.perf_counter() - start, 2)
    return out
