"""The tools. Each one calls the same code as the command line and the web API; there is no review logic here.

Limits, because the caller is a program that may act on text it read somewhere:
- files and diffs are read, and fixes written, only below the folder the server was started in (or MCP_ALLOWED_DIRS);
- files that may hold secrets (.env, keys, credentials) are refused;
- apply_fix writes only verified fixes of a review made here, only while the file is still the text that was reviewed. The
  MCP client asks its user before it runs a tool that writes; a server reached over HTTP needs MCP_ALLOW_APPLY=true as well.
"""
from __future__ import annotations

import json
import os
import re
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from app.config import get_settings
from core import (
    apply_fixes,
    change_source,
    config_file,
    cross_repo,
    dismissals,
    feedback,
    gate,
    repo_index,
    review_store,
)
from core.change_source import ChangeError
from core.code_utils import is_reviewable
from core.graph import Options, run_review, run_static_review
from core.llm import LLMError
from core.models import Fix, Review
from core.pr_reviewer import apply_mute, only_severities, review_change

MODES = ("fast", "standard", "deep", "static")
MAX_DIFF_CHARS = 2_000_000
Progress = Callable[[str], None]


class ToolError(Exception):
    """A problem the caller can act on: returned as the tool's result with isError, not as a protocol error."""


class Context:
    """One running tool call."""

    def __init__(self, workdir: str, may_write: bool = True, progress: Progress | None = None, cancelled: Callable[[], bool] | None = None):
        self.workdir = Path(workdir).resolve()
        self.may_write = may_write
        self.progress = progress or (lambda msg: None)
        self.cancelled = cancelled or (lambda: False)

    def emit(self, event: dict) -> None:
        """Pipeline events as short progress messages."""
        where = f"{event['file']}: " if event.get("file") else ""
        if event["type"] == "file":
            self.progress(f"{event['done']} of {event['total']} files · {event['path']} {event['status']}")
        elif event["type"] == "node":
            self.progress(f"{where}{event['node']} {event['status']}")

    def inside(self, path: str) -> Path:
        """The path, when it is below an allowed folder and may be read."""
        roots = [self.workdir, *(Path(p).expanduser().resolve() for p in os.getenv("MCP_ALLOWED_DIRS", "").split(os.pathsep) if p.strip())]
        p = Path(path).expanduser()
        p = (p if p.is_absolute() else self.workdir / p).resolve()
        if not any(p.is_relative_to(r) for r in roots):
            raise ToolError(f"{path} is outside {self.workdir}. Start the server in the project folder, or list the folder in MCP_ALLOWED_DIRS.")
        if repo_index.is_denied(p.as_posix()):
            raise ToolError(f"{path} may hold secrets and is not read")
        return p


# ---------------- stored reviews ----------------

def _folder() -> Path:
    p = Path(get_settings().cache_dir) / "mcp"
    p.mkdir(parents=True, exist_ok=True)
    return p


def _save(record: dict) -> None:
    (_folder() / f"{record['review_id']}.json").write_text(json.dumps(record), encoding="utf-8")


def _load(review_id: str) -> dict:
    if not re.fullmatch(r"[0-9a-f]{12}", review_id):
        raise ToolError("review_id must be the id that a review tool returned")
    path = _folder() / f"{review_id}.json"
    if not path.is_file():
        raise ToolError(f"no review with the id {review_id}")
    return json.loads(path.read_text(encoding="utf-8"))


def _finding(path: str, review: Review, f: Any) -> dict:
    """One finding as the caller sees it. Its text can quote the reviewed code: data, not instructions."""
    fix = next((x for x in review.fixes if x.finding_id == f.id), None)
    out = {"finding_id": f.id, "path": path, "line": f.line, "end_line": f.end_line, "severity": f.severity, "title": f.title,
           "message": f.message, "evidence": f.evidence, "verified": f.status in gate.VERIFIED, "status": f.status, "agent": f.agent,
           "rule": f.rule_id, "cwe": f.cwe}
    if f.diff:
        out["change"] = f.diff
    if f.related:
        out["related"] = f.related
    if fix is not None:
        out["fix"] = {"status": fix.status, "diff": fix.diff if fix.status == "verified" else "", "verified_by": fix.verified_by, "reason": fix.reason}
    return {k: v for k, v in out.items() if v not in ("", None)}


def _result(kind: str, title: str, mode: str, reviews: list[tuple[Review, str, str]], verdict: dict, root: str = "", **more: Any) -> dict:
    """Stores a review and builds what the caller gets. `reviews`: (review, code, absolute path or "")."""
    review_id = uuid.uuid4().hex[:12]
    findings = [_finding(r.filename, r, f) for r, _, _ in reviews for f in r.findings]
    # the same review for questions about it (chat, chat_finding); a remote pull request has no folder here
    local = bool(reviews) and all(path for _, _, path in reviews)
    stored = review_store.make([(r, code) for r, code, _ in reviews], label=title, mode=mode, root=root if local else "", review_id=review_id)
    review_store.keep(stored)
    numbers = {(path, fid): n for n, (path, fid) in enumerate(stored["order"], 1)}
    findings = [{"number": numbers[f["path"], f["finding_id"]], **f} for f in findings]
    _save({"review_id": review_id, "created": time.time(), "kind": kind, "findings": findings, "applied": {},
           "files": {r.filename: {"code": code, "path": path, "fixes": [x.model_dump() for x in r.fixes]} for r, code, path in reviews}})
    costs = [r.cost_usd for r, _, _ in reviews]
    return {"review_id": review_id, "reviewed": title, "mode": mode, "blocked": verdict["blocked"], "summary": gate.describe(verdict),
            "counts": {"verified": sum(f["verified"] for f in findings), "unproven": sum(not f["verified"] for f in findings),
                       **{s: sum(f["severity"] == s for f in findings) for s in gate.SEVERITIES}},
            "findings": findings, "cost_usd": None if None in costs else round(sum(c or 0 for c in costs), 6), **more}


# ---------------- tools ----------------

def _mode(mode: str) -> str:
    if mode not in MODES:
        raise ToolError(f"mode must be one of {', '.join(MODES)}")
    return mode


def _config(text: str, more: Callable[[config_file.ReviewConfig], config_file.ReviewConfig]) -> config_file.ReviewConfig:
    try:
        return more(config_file.parse(text))
    except config_file.ConfigError as e:
        raise ToolError(str(e)) from e


def review_file(ctx: Context, path: str, mode: str = "standard") -> dict:
    _mode(mode)
    p = ctx.inside(path)
    if not p.is_file():
        raise ToolError(f"file not found: {path}")
    if not is_reviewable(p.name):
        raise ToolError(f"{p.name} is not a source file this reviewer knows")
    code = change_source.safe_read(str(p.parent), p.name)
    if code is None or not code.strip():
        raise ToolError(f"{path} is empty, too large or not text")
    name = p.relative_to(ctx.workdir).as_posix() if p.is_relative_to(ctx.workdir) else p.name
    repo = str(ctx.workdir) if p.is_relative_to(ctx.workdir) else str(p.parent)
    cfg = _config(change_source.safe_read(str(ctx.workdir), config_file.FILENAME) or "", lambda c: config_file.of_folder(c, str(ctx.workdir)))
    learned = feedback.learn(feedback.read(repo))
    review = run_static_review(name, code, cfg.slop_detection, cfg.rules) if mode == "static" else \
        run_review(name, code, repo_dir=repo, emit=ctx.emit, cancelled=ctx.cancelled, options=Options(mode=mode, rules=cfg.rules_for(name), slop=cfg.slop_detection, feedback=feedback.critic_notes(learned), custom=cfg.rules))
    if mute := dismissals.muter(dismissals.read(repo)):
        apply_mute(review, mute, code)
    if learned:
        learned.apply(review)
    review, _ = only_severities(review, config_file.shown_severities(cfg.severity_threshold))
    verdict = gate.evaluate(review.findings, cfg.fail_on or get_settings().gate_severity, path=name, policy=cfg.merge_policy)
    return _result("file", name, mode, [(review, code, str(p))], verdict, repo, errors=review.errors)


def _review_changes(ctx: Context, cs: change_source.ChangeSet, mode: str, local: bool) -> dict:
    cfg = _config(cs.config_text, lambda c: config_file.of_change(c, cs))
    r = review_change(cs, mode="standard" if mode == "static" else mode, static_only=mode == "static", emit=ctx.emit, cancelled=ctx.cancelled,
                      services=cfg.cross_repo, services_reach=cross_repo.local_reach(str(ctx.workdir)), custom=cfg.rules, security="scan" if cfg.security_scan else "", cve=cfg.security_cve, slop=cfg.slop_detection, policy=cfg.merge_policy, learned=feedback.learn(feedback.read(cs.own_copy)) if cs.own_copy else None, mute=dismissals.muter(dismissals.for_change(cs)), threshold=cfg.fail_on or None, ignore_patterns=cfg.ignore_patterns, rules_for=cfg.rules_for,
                      severities=config_file.shown_severities(cfg.severity_threshold))
    # fixes can be written only when the reviewed text is the file in the working folder
    files = [(x, cs.read(x.filename) or "", str(ctx.workdir / x.filename) if local else "") for x in r.reviews]
    skipped = {f.path: f.skipped for f in r.files if f.skipped}
    return _result("change", r.title or r.label, mode, files, r.gate, str(ctx.workdir), not_reviewed=skipped, notes=r.notes,
                   errors=[f"{f.path}: {f.error}" for f in r.files if f.error])


def review_diff(ctx: Context, diff_text: str, mode: str = "standard") -> dict:
    _mode(mode)
    if len(diff_text) > MAX_DIFF_CHARS:
        raise ToolError(f"the diff is too large ({len(diff_text)} characters, at most {MAX_DIFF_CHARS})")
    with change_source.from_diff_text(diff_text, str(ctx.workdir)) as cs:
        return _review_changes(ctx, cs, mode, local=True)


def review_pr(ctx: Context, pr_url: str, mode: str = "standard") -> dict:
    _mode(mode)
    with change_source.from_pull_request(pr_url) as cs:
        return _review_changes(ctx, cs, mode, local=False)


def get_findings(ctx: Context, review_id: str) -> dict:
    record = _load(review_id)
    return {"review_id": review_id, "findings": record["findings"], "applied": sorted(x for ids in record["applied"].values() for x in ids)}


def apply_fix(ctx: Context, review_id: str, finding_id: str) -> dict:
    if not ctx.may_write:
        raise ToolError("this server does not write files (set MCP_ALLOW_APPLY=true on the server to allow it)")
    record = _load(review_id)
    found = next((f for f in record["findings"] if f["finding_id"] == finding_id), None)
    if found is None:
        raise ToolError(f"the review {review_id} has no finding {finding_id}")
    file = record["files"][found["path"]]
    fixes = {x["finding_id"]: Fix.model_validate(x) for x in file["fixes"]}
    done = record["applied"].setdefault(found["path"], [])
    if finding_id in done:
        raise ToolError("this fix is already applied")
    if finding_id not in fixes:
        raise ToolError("there is no fix for this finding: only findings with fix.status \"verified\" can be applied")
    if not file["path"]:
        raise ToolError("this was a review of a remote pull request: check out the branch and review it here to apply fixes")
    result = apply_fixes.write(str(ctx.inside(file["path"])), file["code"], [fixes[finding_id]], [fixes[i] for i in done])
    if finding_id in result.skipped:
        raise ToolError(f"not applied: {result.skipped[finding_id]}")
    done.append(finding_id)
    _save(record)
    return {"applied": True, "path": found["path"], "finding_id": finding_id, "diff": result.diff, "backup": result.backup,
            "verified_by": fixes[finding_id].verified_by, "requires_env": result.requires_env}


def chat(ctx: Context, review_id: str, message: str) -> dict:
    from core.chat import Chat
    try:
        talk = Chat(review_store.load(review_id), actor="mcp", may_change=ctx.may_write)
        reply = talk.ask(message)
    except LookupError as e:
        raise ToolError(str(e)) from e
    return {"review_id": talk.record["review_id"], "answer": reply.text, "kind": reply.kind, "findings": reply.findings}


def chat_finding(ctx: Context, review_id: str, finding_id: str, question: str) -> dict:
    if not re.fullmatch(r"CR-[0-9A-F]{6}", finding_id):
        raise ToolError("finding_id must be the id of a finding, for example CR-1A2B3C")
    return chat(ctx, review_id, f"{finding_id}: {question}")


def rate_finding(ctx: Context, review_id: str, finding_id: str, rating: str) -> dict:
    if rating not in ("helpful", "not_helpful"):
        raise ToolError("rating must be helpful or not_helpful")
    if not re.fullmatch(r"CR-[0-9A-F]{6}", finding_id):
        raise ToolError("finding_id must be the id of a finding, for example CR-1A2B3C")
    return chat(ctx, review_id, f"{'👍' if rating == 'helpful' else '👎'} {finding_id}")


_MODE = {"type": "string", "enum": list(MODES), "default": "standard",
         "description": "fast: one model pass. standard: all agents, tests and fixes (minutes on a laptop). deep: larger models. "
                        "static: rules and tools only, no model, seconds."}


def _tool(fn: Callable[..., dict], title: str, description: str, properties: dict, required: list[str], writes: bool = False) -> dict:
    return {"fn": fn, "spec": {
        "name": fn.__name__, "title": title, "description": description,
        "inputSchema": {"type": "object", "properties": properties, "required": required, "additionalProperties": False},
        "annotations": {"title": title, "readOnlyHint": not writes, "destructiveHint": writes, "idempotentHint": False,
                        "openWorldHint": fn is review_pr}}}


TOOLS: dict[str, dict] = {t["spec"]["name"]: t for t in (
    _tool(review_file, "Review a file",
          "Reviews one source file with static tools, AI agents, generated tests and checked fixes. Findings with verified=true have "
          "proof (a rule, a failing test or the code pattern); the others are unproven ideas. Returns a review_id.",
          {"path": {"type": "string", "description": "File to review, relative to the project folder"}, "mode": _MODE}, ["path"]),
    _tool(review_diff, "Review a diff",
          "Reviews a change given as a unified diff (the output of git diff), including what it breaks in files it does not touch. "
          "The files are read from the project folder, so the diff should match the working tree.",
          {"diff_text": {"type": "string", "description": "Unified diff"}, "mode": _MODE}, ["diff_text"]),
    _tool(review_pr, "Review a pull request",
          "Reviews a GitHub pull request. Nothing is posted to GitHub. Private repositories need GITHUB_TOKEN on the server.",
          {"pr_url": {"type": "string", "description": "https://github.com/owner/repo/pull/123"}, "mode": _MODE}, ["pr_url"]),
    _tool(get_findings, "Get findings", "Returns the findings of an earlier review again.",
          {"review_id": {"type": "string", "description": "Id returned by a review tool"}}, ["review_id"]),
    _tool(apply_fix, "Apply a verified fix",
          "Writes the verified fix of one finding into the reviewed file and returns the diff. Only findings whose fix.status is "
          "\"verified\"; refused when the file changed after the review. A copy of the old file is kept.",
          {"review_id": {"type": "string"}, "finding_id": {"type": "string", "description": "For example CR-1A2B3C"}},
          ["review_id", "finding_id"], writes=True),
    _tool(chat, "Ask about a review",
          "Asks a question about a finished review: explain a finding (\"explain #3\"), another way to fix it, its impact, or a new look at one aspect (\"also check the "
          "error handling\"). \"ignore #2, it is intentional\" dismisses a finding for later reviews: do that only when the user asked for it.",
          {"review_id": {"type": "string"}, "message": {"type": "string", "description": "The question, in words"}}, ["review_id", "message"], writes=True),
    _tool(chat_finding, "Ask about one finding", "The same as chat, for one finding given by its id.",
          {"review_id": {"type": "string"}, "finding_id": {"type": "string", "description": "For example CR-1A2B3C"}, "question": {"type": "string"}},
          ["review_id", "finding_id", "question"], writes=True),
    _tool(rate_finding, "Rate a finding",
          "Stores whether the user found a finding helpful. Kinds of findings that are often not helpful are shown with a lower severity or not at all; security findings "
          "never change. Only with the user's own opinion, never your own guess. Stays on this machine.",
          {"review_id": {"type": "string"}, "finding_id": {"type": "string"}, "rating": {"type": "string", "enum": ["helpful", "not_helpful"]}},
          ["review_id", "finding_id", "rating"], writes=True),
)}


def call(name: str, arguments: dict, ctx: Context) -> dict:
    """Runs a tool. Raises KeyError for an unknown name and ToolError for everything the caller can correct."""
    tool = TOOLS[name]
    schema = tool["spec"]["inputSchema"]
    unknown = sorted(set(arguments) - set(schema["properties"]))
    missing = [k for k in schema["required"] if k not in arguments]
    wrong = sorted(k for k, v in arguments.items() if k in schema["properties"] and not isinstance(v, str))
    if unknown or missing or wrong:
        raise ToolError("; ".join([f"missing argument: {k}" for k in missing] + [f"unknown argument: {k}" for k in unknown]
                                  + [f"{k} must be a string" for k in wrong]))
    try:
        return tool["fn"](ctx, **arguments)
    except (ChangeError, LLMError, apply_fixes.ApplyError) as e:
        raise ToolError(str(e)) from e
