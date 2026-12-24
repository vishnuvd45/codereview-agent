"""Review files or changes from the terminal or in CI.

    python cli.py path/to/file.py
    python cli.py path/to/file.py --repo .            # add repository context
    python cli.py $(git diff --name-only main) --static-only --fail-on high   # CI quality gate, no model needed
    python cli.py app.py --report pdf --output review.pdf                     # json | md | html | sarif | pdf

Review a change instead of whole files (core/pr_reviewer.py):

    python cli.py --diff                              # everything that is not committed yet
    python cli.py --diff --staged                     # what `git commit` would record now
    python cli.py --diff HEAD~1                       # since a commit, tag or branch; also main...my-branch
    python cli.py --pr https://github.com/owner/repo/pull/123    # nothing is posted; private repositories: GITHUB_TOKEN

Output and behaviour:

    --format text|json|sarif|github     github = annotations in GitHub Actions
    --severity critical,high            show only these
    --fix                               write VERIFIED fixes into the files (a copy of each file is kept)
    --pr URL --auto-fix [--push]        verified fixes, checked with the project's tests, on the branch of the pull request
    --qa PATH [--coverage | --maintain] write tests, aim at what is not covered, or follow a change of the code
    --pr URL --conflicts                suggestions for merge conflicts
    marketplace search|install|list ... packs of rules, agents and report templates
    --watch                             review again whenever a file changes
    --quiet                             print nothing but errors, for scripts
    --config FILE                       settings; without it .codereview.yml of the repository is used

Exit codes: 0 = quality gate passed, 1 = gate blocked (a VERIFIED finding at or above --fail-on),
2 = bad input (file not found, not a git repository), 3 = model error. With --quiet: 0 = clean, 1 = findings, 2 = any error.
Unverified AI claims never fail the gate.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path

from app.config import chosen_provider, get_settings
from core import (
    apply_fixes,
    auto_fix,
    config_file,
    conflict_resolver,
    cross_repo,
    dismissals,
    feedback,
    gate,
    indexer,
    policy,
    post_merge,
    review_store,
    triage,
    verify,
)
from core.change_source import (
    DIFF_ARGS,
    MR_URL,
    ChangeError,
    ChangeSet,
    from_git,
    from_pull_request,
    git,
    github_token,
    safe_read,
)
from core.code_utils import is_reviewable, language_of
from core.cross_repo import CrossRepo
from core.graph import Options, run_review, run_static_review
from core.llm import LLMError
from core.models import Finding, Review
from core.pr_checks import Check
from core.pr_reviewer import ChangeReview, apply_mute, only_severities, review_change
from core.progress import Progress, remember
from core.providers import NAMES, PRESETS, get_provider, presets
from core.providers.openai_provider import list_models
from core.report import money
from core.rules_engine import Rule
from core.rules_engine import describe as describe_rules
from core.slop import SlopConfig
from core.suite import SuiteConfig
from core.triage import TriageConfig

COLOURS = {"critical": "\033[91m", "high": "\033[93m", "medium": "\033[94m", "low": "\033[90m", "info": "\033[90m",
           "dim": "\033[2m", "b": "\033[1m", "x": "\033[0m", "minus": "\033[31m", "plus": "\033[32m", "ok": "\033[92m"}
C = dict(COLOURS)


def _set_colours() -> None:
    """Colours on a terminal only: not in files and pipes, and not with NO_COLOR (https://no-color.org)."""
    on = bool(os.getenv("FORCE_COLOR")) or (sys.stdout.isatty() and not os.getenv("NO_COLOR"))
    if on and os.name == "nt":                     # older Windows consoles print the codes unless they are told to use them
        try:
            import ctypes
            kernel = ctypes.windll.kernel32        # type: ignore[attr-defined]
            kernel.SetConsoleMode(kernel.GetStdHandle(-11), 7)
        except (AttributeError, OSError):
            on = False
    C.update(COLOURS if on else dict.fromkeys(COLOURS, ""))


@dataclass
class Choices:
    """What the command line, the config file and the settings decided together."""
    mode: str = "standard"
    threshold: str = "high"
    severities: tuple[str, ...] = gate.SEVERITIES
    ignore: tuple[str, ...] = ()
    rules_for: Callable[[str], tuple[str, ...]] = lambda path: ()
    checks: tuple[Check, ...] = ()
    builtin_checks: dict[str, str] = field(default_factory=dict)
    slop: SlopConfig = SlopConfig()
    custom: tuple[Rule, ...] = ()
    security_scan: bool = False
    cve: bool = False
    triage: TriageConfig = TriageConfig()
    tests: SuiteConfig = field(default_factory=SuiteConfig)
    auto_fix: auto_fix.AutoFixConfig = field(default_factory=auto_fix.AutoFixConfig)
    services: CrossRepo | None = None
    policy: gate.MergePolicy | None = None
    notes: list[str] = field(default_factory=list)


def _name(path: Path, repo: str | None) -> str:
    if repo and path.resolve().is_relative_to(Path(repo).resolve()):
        return path.resolve().relative_to(Path(repo).resolve()).as_posix()
    return path.as_posix() if not repo else path.name


def _print(review: Review, code: str, numbers: dict[str, int] | None = None) -> None:
    """`numbers`: finding id -> its number, for questions about it (--chat)."""
    no = {k: f"#{n} " for k, n in (numbers or {}).items()}
    lines = code.split("\n")
    fixed = {x.finding_id: x for x in review.fixes}
    proven = [f for f in review.findings if f.status in gate.VERIFIED]
    ideas = [f for f in review.findings if f.status not in gate.VERIFIED]
    print(f"\n{C['b']}{review.filename}{C['x']}  risk: {C[review.risk]}{review.risk}{C['x']}  ·  "
          f"{len(proven)} verified issue{'' if len(proven) == 1 else 's'}"
          f"{f' + {len(ideas)} unproven' if ideas else ''} (from {review.raw_count} raw)  ·  {review.seconds}s")
    print(review.summary + "\n")
    for f in proven:
        where = f"L{f.line}" if f.line == f.end_line else f"L{f.line}-{f.end_line}"
        print(f"{C[f.severity]}{C['b']}[{f.severity.upper()}]{C['x']} {C['b']}{no.get(f.id, '')}{f.title}{C['x']}  "
              f"{C['dim']}{where} · {f.agent} · {f.status}{C['x']}")
        if f.diff and f.severity not in ("low", "info"):
            colour = {"-": C["minus"], "+": C["plus"]}
            print("\n".join(f"    {colour.get(x[:1], C['dim'])}{x}{C['x']}" for x in f.diff.split("\n")))
        elif 0 < f.line <= len(lines) and lines[f.line - 1].strip():
            print(f"    {C['dim']}{lines[f.line - 1].strip()}{C['x']}")
        print(f"    {f.message}")
        if f.evidence:
            print(f"    evidence: {f.evidence}")
        if f.related:
            print(f"    see also: {', '.join(f.related[:8])}{' ...' if len(f.related) > 8 else ''}")
        fx = fixed.get(f.id)
        if fx and fx.status == "verified":
            print(f"    fix {fx.id}: VERIFIED ({fx.verified_by})\n" + "\n".join("      " + x for x in fx.diff.rstrip().split("\n")))
        elif fx:
            print(f"    fix {fx.id}: none ({fx.status}: {fx.reason or 'nothing could prove the patch'})")
        if f.idea and not f.fix:
            print("    idea (not proven, check it before use):\n" + "\n".join("      " + x for x in f.idea.split("\n")))
        print()
    if ideas:                                          # one line each: no tool, test or code pattern supports them
        print(f"{C['dim']}Not proven ({len(ideas)}): claims from the model that nothing confirms. They never block; ignore them or check by hand.")
        for f in ideas:
            print(f"  {no.get(f.id, '')}L{f.line} {f.title}: {f.message}")
        print(C["x"])
    if review.tests:
        passed = sum(t.ok for t in review.tests)
        print(f"Sandbox ({review.sandbox_mode}): {passed}/{len(review.tests)} tests passed")
        for t in review.tests:
            if not t.ok:
                print(f"  FAIL {t.name} [{t.outcome}]: {t.error}")
                if t.outcome == "suspected_bug":
                    print(f"       {C['dim']}not decided: nothing proves whether the code or the test is wrong{C['x']}")
                elif t.reason:
                    print(f"       {C['dim']}{t.reason}{C['x']}")
    if review.phases:
        p = review.phases
        print(f"{C['dim']}Time: {p.get('start')} start · {p.get('model_calls', 0)} model calls · generating {p.get('generating_s', 0)}s · "
              f"loading models {p.get('model_load_s', 0)}s · freeing memory {p.get('model_unload_s', 0)}s · static {p.get('static_s', 0)}s · "
              f"tests {p.get('sandbox_s', 0)}s · fixes {p.get('fix_s', 0)}s{C['x']}")
        slow = sorted(((v.get('model') or 0, n, v) for n, v in (review.profile or {}).items() if v), key=lambda x: -x[0])
        for secs, n, v in slow:
            if secs:
                print(f"{C['dim']}  {n:<12} {secs}s · {v.get('model_name', '')}{' (' + v['tier'] + ')' if v.get('tier') else ''} · {v.get('output_tokens', 0)} tokens · "
                      f"{v.get('tokens_per_s') or '?'} tokens/s{C['x']}")
        if review.tokens:
            print(f"{C['dim']}Tokens: {review.tokens} · cost: {money(review.cost_usd)}{C['x']}")


def _print_change(r: ChangeReview, numbers: dict[str, dict[str, int]] | None = None) -> None:
    """A change, grouped by file: findings first, then what was left out and why."""
    numbers = numbers or {}
    head = f"{r.title} ({r.label})" if r.title else r.label
    print(f"\n{C['b']}Change: {head}{C['x']}")
    if r.walkthrough:
        w = r.walkthrough
        print((w.summary + "\n" if w.summary else "") + f"Review effort {w.effort} of 5 ({w.effort_note})")
        print("\n".join(f"  {f.path}  +{f.additions} -{f.deletions}  {f.text().replace('`', '')}" for f in w.files[:40]))
    for f in r.files:
        if f.review:
            _print(f.review, "", numbers.get(f.path))
            if f.logic:
                print(f"{C['dim']}What changed in the logic:\n" + "\n".join(f"  {x.replace('`', '')}" for x in f.logic) + C["x"])
            if f.outside:
                print(f"{C['dim']}{f.outside} finding(s) on lines this change did not touch are not listed (PR_REVIEW_SCOPE=file lists them).{C['x']}")
        elif f.error:
            print(f"\n{C['b']}{f.path}{C['x']}  {C['high']}not reviewed: {f.error}{C['x']}")
    if r.affected:
        print(f"\n{C['b']}Broken by this change in files it does not touch{C['x']}")
        for review in r.affected:
            _print(review, "", numbers.get(review.filename))
    skipped = [f for f in r.files if f.skipped]
    if skipped:
        print(f"{C['dim']}Not reviewed: " + ", ".join(f"{f.path} ({f.skipped})" for f in skipped[:12])
              + (f" and {len(skipped) - 12} more" if len(skipped) > 12 else "") + C["x"])
    if r.dismissed:
        print(f"{C['dim']}{r.dismissed} finding(s) are not shown, because they were dismissed or rated as not helpful.{C['x']}")
    for name, state in r.security.items():
        print(f"{C['dim']}Security scan, {name}: {state}{C['x']}")
    for line in r.impact:
        print(f"{C['dim']}Reach: {line.replace('`', '')}{C['x']}")
    for note in r.notes:
        print(f"{C['dim']}Note: {note}{C['x']}")
    for c in r.checks:
        colour = C["high"] if c.blocks else C["dim"]
        print(f"{colour}Check {c.name}: {c.status}{f' ({c.reason})' if c.reason else ''}{C['x']}")
    done = sum(1 for f in r.files if f.review)
    listed = r.findings
    print(f"\n{done} file(s) reviewed · {sum(f.status in gate.VERIFIED for _, f in listed)} verified issue(s)"
          f" + {sum(f.status not in gate.VERIFIED for _, f in listed)} unproven · {r.seconds}s"
          + (f" · {r.tokens} tokens · cost {money(r.cost_usd)}" if r.tokens else ""))


def _print_verdict(verdict: dict) -> None:
    print((C["critical"] if verdict["blocked"] else C["ok"]) + gate.describe(verdict) + C["x"])
    for b in verdict["blocking"]:
        print(f"  {b['severity']:<8} {b['path']}:{b['line']} {b['title']} ({b['status']}, {b['rule_id']})")


# ---------------- settings ----------------

def _severities(text: str) -> tuple[str, ...]:
    chosen = [x.strip().lower() for x in text.split(",") if x.strip()]
    wrong = [x for x in chosen if x not in gate.SEVERITIES]
    if wrong or not chosen:
        raise argparse.ArgumentTypeError(f"use a list of {', '.join(gate.SEVERITIES)}")
    return tuple(s for s in gate.SEVERITIES if s in chosen)


def _use_provider(name: str) -> None:
    os.environ["LLM_PROVIDER"] = name
    get_settings.cache_clear()


def _use_model(name: str) -> None:
    """--model: one model for every agent, for this process only."""
    provider = chosen_provider()
    os.environ["MODEL_FORCE"] = name
    if provider in PRESETS:
        for tier in ("SMALL", "MEDIUM", "LARGE"):
            os.environ[presets.variable(provider, f"MODEL_{tier}")] = name
    get_settings.cache_clear()


def _print_models(provider: str) -> int:
    """--models: what a provider offers, or without a name which model every agent uses now."""
    from core import llm, resources, routing
    if provider:
        if provider not in NAMES:
            print(f"unknown provider '{provider}' (use {', '.join(NAMES)})", file=sys.stderr)
            return 2
        try:
            if provider == "ollama":
                names = [f"{n}  {size:.1f} GB" for n, size in sorted(resources.ollama_model_sizes().items())]
                if not names:
                    raise LLMError(f"Ollama at {get_settings().ollama_base_url} did not answer or has no models")
            elif provider in ("anthropic", "gemini"):
                names = sorted(set(routing.tier_models(provider).values()))
            else:
                names = list_models(provider)
        except LLMError as e:
            print(str(e), file=sys.stderr)
            return 2
        print("\n".join(names))
        return 0
    name = chosen_provider()
    try:
        provider_ = get_provider(name, check=False)
        table = {mode: routing.routing_table(mode, "high") for mode in routing.DEFAULT_ROUTES}
    except (LLMError, ValueError, KeyError) as e:
        print(str(e), file=sys.stderr)
        return 2
    where = "a hosted service: reviewed code leaves this machine" if llm.is_hosted(name) else "this machine or a server of your own"
    print(f"provider: {name} ({where})" + (f" · profile: {routing.profile_name()}" if name == "ollama" else ""))
    if missing := provider_.configured():
        print(f"not ready: {missing}")
        return 2
    print(f"{'agent':<12}" + "".join(f"{m:<26}" for m in table) + " (for risky code)")
    for role in routing.ROLES:
        print(f"{role:<12}" + "".join(f"{table[m][role]:<26}" for m in table))
    return 0


def choose(args: argparse.Namespace, repo_config: str, more: Callable[[config_file.ReviewConfig], config_file.ReviewConfig] = lambda c: c) -> Choices:
    """Command line first, then the config file, then the settings. `repo_config`: the text of the repository's own
    .codereview.yml, used when --config names no other file. `more` adds the rules of .codereview/rules/."""
    named = args.config is not None
    if named:
        try:
            text = Path(args.config).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as e:
            raise config_file.ConfigError(f"cannot read {args.config}: {e}") from e
    else:
        text = repo_config
    cfg = more(config_file.parse(text, args.config or config_file.FILENAME))
    out = Choices(mode=args.mode or cfg.mode or "standard", ignore=cfg.ignore_patterns, rules_for=cfg.rules_for, checks=cfg.checks,
                  builtin_checks=dict(cfg.builtin_checks), slop=cfg.slop_detection, custom=cfg.rules, policy=None if args.fail_on else cfg.merge_policy,
                  security_scan=cfg.security_scan, cve=cfg.security_cve, triage=cfg.triage, services=cfg.cross_repo, tests=cfg.tests, auto_fix=cfg.auto_fix,
                  severities=args.severity or config_file.shown_severities(cfg.severity_threshold))
    if cfg.llm_provider:
        if named or cfg.llm_provider == "ollama":
            _use_provider(cfg.llm_provider)
        else:
            out.notes.append(f"{config_file.FILENAME} asks for llm_provider: {cfg.llm_provider}. That is ignored, because it could send code away: "
                             f"use --config {config_file.FILENAME} or set LLM_PROVIDER to allow it.")
    out.notes += cfg.pack_notes
    filtered = bool(args.severity or cfg.severity_threshold)
    out.threshold = args.fail_on or cfg.fail_on or ("critical" if args.security else None) or (out.severities[-1] if args.quiet and filtered else get_settings().gate_severity)
    if out.threshold not in gate.THRESHOLDS:
        out.threshold = "high"
    return out


# ---------------- questions about a review ----------------

def _numbers(record: dict) -> dict[str, dict[str, int]]:
    """path -> finding id -> number."""
    out: dict[str, dict[str, int]] = {}
    for n, (path, fid) in enumerate(record["order"], 1):
        out.setdefault(path, {})[fid] = n
    return out


def _offer_chat(record: dict) -> None:
    """Keeps the review and says how to ask about it."""
    if record["order"] and (review_id := review_store.keep(record)):
        print(f"{C['dim']}Questions about a finding, or dismiss one: python cli.py --chat {review_id}{C['x']}")
        _ask_ratings(record)


def _ask_ratings(record: dict) -> None:
    """One question after a review on a terminal; Enter skips it. ASK_RATINGS=off never asks."""
    if not record["root"] or not (sys.stdin.isatty() and sys.stdout.isatty()) or dismissals.in_ci() or os.getenv("ASK_RATINGS", "on").lower() in ("off", "false", "0", "no"):
        return
    try:
        text = input("Which findings helped? For example +1 -3 (Enter skips): ")
    except (EOFError, KeyboardInterrupt):
        print()
        return
    _rate(record, text)


def _rate(record: dict, text: str) -> None:
    """`+1 -3`: finding 1 helped, finding 3 did not."""
    from core.chat import Chat
    chat = Chat(record, actor=os.getenv("USER") or os.getenv("USERNAME") or "")
    for sign, number in re.findall(r"([+-])\s*#?(\d{1,3})\b", text):
        try:
            print(chat.ask(f"{'👍' if sign == '+' else '👎'} {number}").text)
        except (LookupError, OSError) as e:
            print(str(e), file=sys.stderr)


def _stats(root: str) -> int:
    """--stats: what became of findings, and how they were rated."""
    rows = post_merge.history(root)
    s = post_merge.stats(rows)
    print(post_merge.line_of(rows) + (f" · fix rate {s['fix_rate']:.0%}" if s["fix_rate"] is not None else "") if rows else
          "No merged review yet: python cli.py --after-merge <review id>, once the reviewed change is merged.")
    if s["last_week"]:
        print(s["last_week"])
    for name in ("by_severity", "by_category"):
        for k, v in s[name].items():
            print(f"  {k:<12} {v['findings']:>4} findings · fix rate {'-' if v['fix_rate'] is None else format(v['fix_rate'], '.0%')}")
    ratings = feedback.read(root)
    print(feedback.monthly(ratings))
    for k, v in feedback.by_category(ratings).items():
        print(f"  {k:<12} {v['good'] + v['bad']:>4} ratings  · {v['false_positive_rate']:.0%} not helpful")
    return 0


def _after_merge(review_id: str) -> int:
    """--after-merge: compares the files as they are now with the findings of a stored review."""
    try:
        record = review_store.load(review_id)
    except LookupError as e:
        print(str(e), file=sys.stderr)
        return 2
    root = record["root"]
    if not root or not Path(root).is_dir():
        print("The repository of this review is not on this machine.", file=sys.stderr)
        return 2
    chosen = set(record["dismissed"])
    mute = dismissals.muter(dismissals.read(root))
    entries, gone = [], set()
    for _, path, f in review_store.findings(record):
        inside = record["files"][path].get("path") or path
        entries.append(post_merge.entry(inside, f, record["files"][path]["code"]))
        if f"{path}|{f.id}" in chosen or mute and mute(inside, f, review_store.line_of(record, path, f)):
            gone.add(entries[-1]["fingerprint"])
    rows = post_merge.compare(entries, lambda p: safe_read(root, p), lambda e: e["fingerprint"] in gone)
    post_merge.store(root, record["review_id"], rows, os.getenv("USER") or os.getenv("USERNAME") or "")
    print(post_merge.line_of(rows))
    for r in rows:
        print(f"  {post_merge.ICON[r['outcome']]} {r['path']}:{r['line']} {r['severity']}: {r['title']} ({post_merge.WORD[r['outcome']]})")
    return 0


def _home_of(path: Path, repo: str | None) -> Path:
    """The folder whose .codereview/ holds the decisions about a file: --repo, else its git repository, else its own folder."""
    if repo:
        return Path(repo).resolve()
    full = path.resolve()
    return next((p for p in full.parents if (p / ".git").exists() or (p / dismissals.FILENAME).is_file()), full.parent)


def _chat(args: argparse.Namespace) -> int:
    """--chat ID [question]: one answer, or a conversation until an empty line or Ctrl+C."""
    from core.chat import Chat
    try:
        chat = Chat(review_store.load(args.chat), actor=os.getenv("USER") or os.getenv("USERNAME") or "")
    except LookupError as e:
        print(str(e), file=sys.stderr)
        return 2

    def answer(text: str) -> bool:
        try:
            reply = chat.ask(text)
        except (LookupError, OSError) as e:
            print(str(e), file=sys.stderr)
            return False
        print(reply.text + "\n")
        return reply.kind != "error"
    if args.files:
        return 0 if answer(" ".join(args.files)) else 3
    print(f"{C['b']}Review {chat.record['review_id']}: {chat.record['label']}{C['x']}\n{chat.listing()}\n\n{chat.help()}\n")
    while True:
        try:
            text = input("> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return 0
        if not text or text.lower() in ("exit", "quit", "bye"):
            return 0
        answer(text)


# ---------------- output formats ----------------

def github_annotation(path: str, f: Finding) -> str:
    """A workflow command: GitHub Actions shows it at the line of the pull request."""
    level = "notice" if f.status not in gate.VERIFIED else {"critical": "error", "high": "error", "medium": "warning"}.get(f.severity, "notice")

    def data(text: str) -> str:
        return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")

    def prop(text: str) -> str:
        return data(text).replace(":", "%3A").replace(",", "%2C")
    proof = "" if f.status in gate.VERIFIED else " (not proven)"
    return (f"::{level} file={prop(path)},line={f.line},endLine={f.end_line},title={prop(f'[{f.severity}] {f.title}{proof}')}::"
            + data(f.message + (f"\nEvidence: {f.evidence}" if f.evidence else "")))


def _write_report(args: argparse.Namespace, reviews: list[Review], change: str = "", checks: dict[str, str] | None = None) -> None:
    from core import report
    if args.report_template:
        from marketplace.installer import template
        from marketplace.packs import PackError, render
        try:
            pack, name = template(args.report_template)
            found = [{"path": r.filename, "line": f.line, "severity": f.severity, "title": f.title, "message": f.message, "category": f.category, "cwe": f.cwe, "rule": f.rule_id, "verified": f.status in gate.VERIFIED}
                     for r in reviews for f in sorted(r.findings, key=lambda f: gate.SEVERITIES.index(f.severity))]
            target = Path(args.output if args.output and not args.report else f"codereview-{name}")
            target.write_text(render(pack, name, found, [r.filename for r in reviews]), encoding="utf-8")
            print(f"report written: {target}", file=sys.stderr)
        except PackError as e:
            print(str(e), file=sys.stderr)
        if not args.report:
            return
    out = Path(args.output or f"{'security' if args.security else 'codereview'}-report.{args.report}")
    if args.security:
        from core import security_report
        out.write_bytes(security_report.render(args.report, change or ", ".join(r.filename for r in reviews[:3]) or "no findings", reviews, checks or {}))
        print(f"security report written: {out}", file=sys.stderr)
        return
    out.write_bytes(report.render(args.report, [report.build(r, source="cli", change=change) for r in reviews]))
    print(f"report written: {out}", file=sys.stderr)


def _print_machine(args: argparse.Namespace, reviews: list[Review], data: dict, change: str = "") -> None:
    """json, sarif or github on standard output."""
    if args.format == "json":
        print(json.dumps(data, indent=2))
    elif args.format == "sarif":
        from core import report
        print(report.render("sarif", [report.build(r, source="cli", change=change) for r in reviews]).decode())
    else:
        for r in reviews:
            for f in r.findings:
                print(github_annotation(r.filename, f))


# ---------------- fixes ----------------

def _apply(files: list[tuple[Path, str, Review]]) -> None:
    """--fix: writes the verified fixes. (path on disk, reviewed text, review) per file."""
    written = 0
    for path, code, review in files:
        shown = {f.id for f in review.findings}
        fixes = [x for x in review.fixes if x.finding_id in shown]
        if not any(x.status == "verified" for x in fixes):
            continue
        try:
            done = apply_fixes.write(str(path), code, fixes)
        except apply_fixes.ApplyError as e:
            print(f"--fix: {e}", file=sys.stderr)
            continue
        written += len(done.fixes)
        if done.fixes:
            print(f"--fix: {len(done.fixes)} verified fix(es) written to {path}. Copy of the old file: {done.backup}", file=sys.stderr)
        for name in done.requires_env:
            print(f"--fix: {path} now needs the environment variable {name}", file=sys.stderr)
        for finding, why in done.skipped.items():
            if not why.startswith("not verified"):
                print(f"--fix: {finding} not written: {why}", file=sys.stderr)
    print("--fix: " + ("Review again to check the result." if written else "no verified fix to write (ideas of the model are never written)."), file=sys.stderr)


# ---------------- running ----------------

class _Watcher:
    """Shows a running review: a progress line on a terminal, one line per finished step elsewhere, nothing for machines."""

    def __init__(self, args: argparse.Namespace, mode: str):
        self.text = args.format == "text" and not args.quiet
        self.bar = Progress(mode) if self.text and not args.static_only and sys.stderr.isatty() else None

    def emit(self, e: dict) -> None:
        if self.bar is not None:
            self.bar.emit(e)
            return
        if not self.text:
            return
        where = f"{e['file']}: " if e.get("file") else ""
        if e["type"] == "node" and e["status"] in ("done", "error", "skip"):
            print(f"{C['dim']}  {where}{e['node']:<12} {e['status']:<6} {e.get('count') or e.get('note') or ''}{C['x']}")
        elif e["type"] == "file" and e["status"] != "start":
            print(f"{C['dim']}  [{e['done']}/{e['total']}] {e['path']} {e['status']} in {e['seconds']}s{C['x']}")
        elif e["type"] == "log" and e.get("tag") in ("batch", "provider"):
            print(f"{C['dim']}  {e['msg']}{C['x']}")

    def close(self) -> None:
        if self.bar is not None:
            self.bar.close()


def _change_source(args: argparse.Namespace) -> ChangeSet:
    cs = from_pull_request(args.pr) if args.pr else from_git(args.repo or ".", args.diff or "HEAD", args.staged)
    if args.files:                                 # only these files or folders of the change
        wanted = [Path(f).as_posix().rstrip("/") for f in args.files]
        cs.files = [c for c in cs.files if any(c.path == w or c.path.startswith(w + "/") for w in wanted)]
    return cs


def _top(args: argparse.Namespace, cs: ChangeSet) -> str:
    """The repository with its history, "" for a pull request that was fetched without it."""
    if cs.url:
        return ""
    try:
        return git(args.repo or ".", "rev-parse", "--show-toplevel").strip()
    except ChangeError:
        return ""


def _review_change(args: argparse.Namespace) -> int:
    with _change_source(args) as cs:
        ch = choose(args, cs.config_text, lambda c: config_file.of_change(c, cs))
        show = _Watcher(args, ch.mode)
        try:
            r = review_change(cs, mode=ch.mode, static_only=args.static_only, emit=show.emit, threshold=ch.threshold, ignore_patterns=ch.ignore,
                              rules_for=ch.rules_for, severities=ch.severities, checks=ch.checks, describe=args.describe or args.comment,
                              builtin_checks={**({} if cs.url else {"tests": "off"}), **ch.builtin_checks},
                              security="only" if args.security else "scan" if ch.security_scan else "", cve=args.cve or ch.cve,
                              services=ch.services, services_reach=cross_repo.local_reach(_top(args, cs) or "."),
                              services_store=str(Path(cs.root) / ".codereview" / "cross-index") if cs.root and not cs.temp and not cs.url else None,
                              custom=ch.custom, slop=ch.slop, policy=ch.policy, learned=feedback.learn(feedback.read(cs.own_copy)) if cs.own_copy else None, mute=dismissals.muter(dismissals.for_change(cs)), index_store=str(indexer.store_of(cs.root)) if cs.root and not cs.temp and not cs.url else None)
        finally:
            show.close()
        r.notes += ch.notes
        told = None
        if args.triage:
            told = triage.for_change(cs, [f for _, f in r.findings], {f.path: f.logic for f in r.files}, ch.triage, root=_top(args, cs))
            r.triage = told.as_dict()
        for f in r.files:
            if f.review and not f.review.cached and not args.static_only:
                remember(ch.mode, f.review.seconds)
        if args.comment:
            from app.host_comment import body_of, upsert
            print(f"comment {upsert(args.pr, body_of(r, cs))}: {cs.url}", file=sys.stderr)
        if args.report or args.report_template:
            _write_report(args, r.reviews, change=r.label, checks=r.security)
        if args.format != "text":
            _print_machine(args, r.reviews, r.model_dump(), r.label)
        elif not args.quiet:
            if r.files:
                record = review_store.make([(x, cs.read(x.filename) or "") for x in r.reviews], label=r.label, mode=r.mode, root=cs.own_copy, url=r.url)
                _print_change(r, _numbers(record))
                if told:
                    print(triage.text(told))
                _print_verdict(r.gate)
                _offer_chat(record)
            else:
                print("\n".join([f"No changes: {r.label}", *(f"Note: {n}" for n in r.notes)]))
        if args.auto_fix:
            _auto_fix(args, r, cs, ch)
        if args.fix:
            _apply([(Path(cs.root or ".") / x.filename, cs.read(x.filename) or "", x) for x in r.reviews if x.fixes])
    failed = [f for f in r.files if f.error]
    if args.quiet:
        for f in failed:
            print(f"{f.path}: {f.error}", file=sys.stderr)
    if failed and (args.quiet or not any(f.review for f in r.files)):
        return 3
    return 1 if r.gate["blocked"] else 0


def _auto_fix(args: argparse.Namespace, r: ChangeReview, cs: ChangeSet, ch: Choices) -> None:
    """Checks the verified fixes on a copy of the pull request and, with --push, puts them on its branch."""
    config = replace(ch.auto_fix, max_fixes=args.max_fixes or ch.auto_fix.max_fixes)
    made = auto_fix.make(r, cs, config, ch.tests, say=lambda t: print(t, file=sys.stderr))
    where = ""
    if args.push and not args.dry_run and made.may_push:
        target = auto_fix.target_of(args.pr, cs.head)
        where = target.branch
        auto_fix.push(made, cs.root or "", cs.head, target)
    if args.comment:
        from app.github_bot import FIX_TAG
        from app.host_comment import upsert
        upsert(args.pr, f"{auto_fix.comment(made)}\n{FIX_TAG}", FIX_TAG)
    out = sys.stdout if args.format == "text" and not args.quiet else sys.stderr
    if made.diff and not made.commit:
        print(f"\n{made.diff}", file=out)
    print("\n" + auto_fix.text(made, where), file=out)
    if made.may_push and not made.commit:
        print("Nothing was changed. --push puts these fixes on the branch of the pull request.", file=out)


def _qa(args: argparse.Namespace) -> int:
    """Tests for functions without one, for lines no test reaches, or after a change of the code."""
    from core import suite
    from core.llm import get_client
    from core.qa import coverage, generator, maintainer, report

    def say(t: str) -> None:
        if not args.quiet:
            print(t, file=sys.stderr)
    client = get_client("tests", args.mode or "standard")
    ask = generator.writer(client)
    if args.pr:
        return _qa_pull_request(args, ask, say)
    target = Path(args.qa)
    if not target.exists():
        raise ChangeError(f"{args.qa} does not exist")
    folder = target if target.is_dir() else target.parent
    try:
        root = git(str(folder), "rev-parse", "--show-toplevel").strip()
    except ChangeError:
        root = str(Path(args.repo or (args.qa if target.is_dir() else ".")).resolve())
    if not target.resolve().is_relative_to(Path(root).resolve()):
        root = str(folder.resolve())
    rel = target.resolve().relative_to(Path(root).resolve()).as_posix()
    cfg = config_file.parse(safe_read(root, config_file.FILENAME) or "")
    index = indexer.refresh(root)
    files = sorted({f["file"] for f in index.functions})
    try:
        if args.maintain:
            cs = from_git(root, args.diff or "HEAD")
            plan = suite.plan_for(root, cfg.tests)
            if plan is None:
                raise suite.SuiteError("the project has no tests to maintain")
            with suite.open_suite(root, plan) as s:
                m = maintainer.maintain(root, cs, index, s, plan, ask, say)
            m.notes += cs.notes
            print(report.of_maintenance(m))
            if args.write:
                written = maintainer.write(root, m)
                print("\nWritten: " + (", ".join(written) or "nothing"))
            elif any(u.diff for u in m.updates) or any(g.text for g in m.generated):
                for g in m.generated:
                    print(f"\n--- {g.test_path}\n{g.text}" if g.text else "")
                print("\nNothing was written. --write puts this into the project.")
            return 1 if any(u.left for u in m.updates) or (m.result and not m.result.ok) else 0
        languages = [language_of(f) for f in files if rel in (".", f) or f.startswith(rel + "/")]
        plan = suite.plan_or_default(root, cfg.tests, max(sorted(set(languages)), key=languages.count, default="python"))
        with suite.open_suite(root, plan) as s:
            before = after = None
            if args.coverage is None:
                wanted, notes = generator.wants(index, rel, target.is_file())
            else:
                say("measuring what the tests reach")
                before, _, how = coverage.measure(s, plan, files)
                name = args.coverage or ("" if before is not None else coverage.find_report(root))
                if name:
                    text = Path(name).read_text(encoding="utf-8") if Path(name).is_file() else safe_read(root, name)
                    if text is None:
                        raise ChangeError(f"{name} does not exist")
                    given = coverage.parse(text, files)
                elif before is None:
                    raise suite.SuiteError(how)
                wanted, notes = coverage.wants(given if name else before or {}, index, rel, root)
                notes.append(f"measured with {how}" if before is not None else how)
            made = [generator.for_file(root, w, index, s, ask, say) for w in wanted]
            if args.coverage is not None and before is not None and any(g.text for g in made):
                after = coverage.measure(s, plan, files)[0]
    except (suite.SuiteError, ValueError) as e:
        print(str(e), file=sys.stderr)
        return 2
    print(report.text(made, notes, before, after))
    if any(g.text for g in made):
        if args.dry_run:
            print("".join(f"\n--- {g.test_path}\n{g.text}" for g in made if g.text))
        else:
            print("Written: " + ", ".join(generator.save(root, made)))
    return 0


def _qa_pull_request(args: argparse.Namespace, ask: Callable[[str], str], say: Callable[[str], None]) -> int:
    """Tests for the functions a pull request adds or changes and no test uses."""
    from core import suite
    from core.qa import report, review
    with from_pull_request(args.pr) as cs:
        cfg = config_file.parse(cs.config_text)
        try:
            made, notes, result = review.for_change(cs, cfg.tests, ask, say)
        except suite.SuiteError as e:
            print(str(e), file=sys.stderr)
            return 2
        commit = ""
        if args.push and not args.dry_run and any(g.text for g in made):
            fix = review.as_commit(made, result)
            commit = auto_fix.push(fix, cs.root or "", cs.head, auto_fix.target_of(args.pr, cs.head))
        if args.comment:
            from app.github_bot import TEST_TAG
            from app.host_comment import upsert
            upsert(args.pr, f"{report.comment(made, notes, commit)}\n{TEST_TAG}", TEST_TAG)
        print(report.text(made, notes))
        if commit:
            print(f"Pushed {commit[:10]}")
        else:
            print("".join(f"\n--- {g.test_path}\n{g.text}" for g in made if g.text))
    return 0


def _tickets(args: argparse.Namespace) -> int:
    """--tickets: tickets for the unsolved findings of a stored review, or of a repository the GitHub App reviews (owner/name)."""
    from integrations.base import create, trackers
    wanted = args.severity or ("critical", "high")
    if "/" in args.tickets:
        from app import tickets
        made = tickets.for_repo(args.tickets, wanted)
        if not made:
            raise ChangeError(f"no settings for tickets are known for {args.tickets}: they come from its .codereview.yml with the next review")
        print("\n".join(m.text() for m in made))
        return 1 if any(m.failed for m in made) else 0
    try:
        record = review_store.load(args.tickets)
    except LookupError as e:
        raise ChangeError(str(e)) from e
    root = record["root"] or args.repo or "."
    cfg = config_file.parse(Path(args.config).read_text(encoding="utf-8") if args.config else safe_read(root, config_file.FILENAME) or "")
    found = trackers(cfg.integrations)
    if not found:
        raise ChangeError("no ticket system: .codereview.yml needs integrations with jira or linear")
    ids, rows = record.setdefault("tickets", {}), []
    for _, path, f in review_store.findings(record):
        key = f"{path}|{f.id}"
        if key not in record["dismissed"]:
            rows.append({**post_merge.entry(path, f, record["files"][path]["code"]), "key": key, "ticket": ids.get(key, ""), "suggestion": f.idea or ""})

    def keep(row: dict, url: str) -> None:
        ids[row["key"]] = url
        review_store.save(record)
    made_now = create(found[0][0], rows, wanted, keep, record.get("url") or "", record["label"])
    print(made_now.text())
    return 1 if made_now.failed else 0


def _create_admin(email: str) -> int:
    """--create-admin: an admin, or an existing person made one and given a new password."""
    import getpass

    from app import accounts
    password = os.getenv("ADMIN_PASSWORD") or getpass.getpass("Password (at least 12 characters): ")
    try:
        have = next((u for u in accounts.users() if u.email == email.strip().lower()), None)
        user = accounts.change_user(have.id, "command line", role="admin", active=True, password=password) if have else accounts.add_user(email, "admin", password)
    except accounts.AccountError as e:
        print(str(e), file=sys.stderr)
        return 2
    print(f"{user.email} is an admin." + ("" if accounts.enabled() else " Set ACCOUNTS=true for the server, otherwise nobody has to sign in."))
    return 0


def _sync_tickets() -> int:
    """--sync-tickets: findings whose ticket is closed count as solved."""
    from app import tickets
    n, problems = tickets.sync()
    print("\n".join([f"{n} finding(s) solved by a closed ticket", *problems]))
    return 1 if problems else 0


def _conflicts(args: argparse.Namespace) -> int:
    """Suggestions for merge conflicts; nothing is changed. 1: there are conflicts."""
    from core.llm import get_client
    client = None if args.static_only else lambda: get_client("critic", args.mode or "standard")
    found = conflict_resolver.of_pull_request(args.pr, client) if args.pr else conflict_resolver.in_working_copy(args.repo or ".", client)
    if args.comment:
        from app.github_bot import CONFLICT_TAG
        from app.host_comment import upsert
        print(f"comment {upsert(args.pr, f'{conflict_resolver.comment(found)}{chr(10)}{CONFLICT_TAG}', CONFLICT_TAG)}: {args.pr}", file=sys.stderr)
    print(conflict_resolver.text(found))
    return 1 if found.suggestions or found.notes else 0


def _security_scan(args: argparse.Namespace) -> int:
    """--security without files: the whole repository, without a model."""
    from core import ignore, security_scan
    root = args.repo or "."
    if not Path(root).is_dir():
        print(f"not a folder: {root}", file=sys.stderr)
        return 2
    own, skip = Path(root) / config_file.FILENAME, Path(root) / ignore.FILENAME
    ch = choose(args, own.read_text(encoding="utf-8", errors="replace") if args.config is None and own.is_file() else "")
    rules = ignore.IgnoreRules(skip.read_text(encoding="utf-8", errors="replace") if skip.is_file() else "", ch.ignore)
    live = sys.stderr.isatty() and not args.quiet

    def progress(i: int, n: int) -> None:
        if live and i % 20 == 0:
            print(f"\r{i} of {n} files", end="", file=sys.stderr)
    reviews, status = security_scan.scan_repo(root, args.cve or ch.cve, lambda p: "" if security_scan.cve_checker.MANIFEST.search(p) else rules.match(p), progress)
    if live:
        print("\r" + " " * 30 + "\r", end="", file=sys.stderr)
    mute = dismissals.muter(dismissals.read(root))
    gone = sum(apply_mute(r, mute, safe_read(root, r.filename) or "") for r in reviews) if mute else 0
    reviews = [x for r in reviews if (x := only_severities(r, ch.severities)[0]).findings]
    verdict = gate.combine([gate.evaluate(r.findings, ch.threshold, path=r.filename, policy=ch.policy) for r in reviews] or [gate.evaluate([], ch.threshold, policy=ch.policy)])
    if args.report or args.report_template:
        _write_report(args, reviews, change=Path(root).resolve().name, checks=status)
    if args.format != "text":
        _print_machine(args, reviews, {"reviews": [r.model_dump() for r in reviews], "gate": verdict, "checks": status})
    elif not args.quiet:
        record = review_store.make([(r, safe_read(root, r.filename) or "") for r in reviews], label=f"security scan of {Path(root).resolve().name}", mode="security", root=str(Path(root).resolve()))
        numbers = _numbers(record)
        for r in reviews:
            _print(r, "", numbers.get(r.filename))
        if gone:
            print(f"{C['dim']}{gone} dismissed finding(s) are not shown.{C['x']}")
        for name, state in status.items():
            print(f"{C['dim']}{name}: {state}{C['x']}")
        _print_verdict(verdict)
        _offer_chat(record)
    return 1 if verdict["blocked"] else 0


def _index(root: str) -> int:
    """--index: reads the whole repository again."""
    if not Path(root).is_dir():
        print(f"not a folder: {root}", file=sys.stderr)
        return 2
    store = indexer.store_of(root)
    print(indexer.summary(indexer.refresh(root, store, force=True)) + f"\nwritten to {store}")
    return 0


def _rules_of(rules: tuple[Rule, ...], path: Path, repo: str | None, name: str) -> tuple[Rule, ...]:
    """The rules whose scope has this file. Scopes are written for paths inside the repository, so a file given by another path is looked up there."""
    home = _home_of(path, repo)
    inside = path.resolve().relative_to(home).as_posix() if path.resolve().is_relative_to(home) else name
    return tuple(replace(r, scope=(), exclude=()) for r in rules if r.applies(inside))


def _rules(root: str) -> int:
    """--rules: checks the project's rules and lists them."""
    file = Path(root) / config_file.FILENAME
    try:
        cfg = config_file.of_folder(config_file.parse(file.read_text(encoding="utf-8") if file.is_file() else ""), root)
    except (config_file.ConfigError, OSError) as e:
        print(str(e), file=sys.stderr)
        return 2
    print(describe_rules(cfg.rules))
    return 0


def _files_to_review(args: argparse.Namespace) -> list[Path] | None:
    """The files that can be reviewed; None when that is an error (already explained)."""
    paths = [Path(f) for f in args.files]
    missing = [p for p in paths if not p.is_file()]
    if len(paths) == 1 and missing:
        print(f"File not found: {paths[0]}", file=sys.stderr)
        return None
    if missing and len(missing) == len(paths):   # nothing was reviewed, so nothing may "pass"
        print("None of these files exist: " + ", ".join(map(str, missing)) + "\nUsage: python cli.py path/to/file.py --mode standard",
              file=sys.stderr)
        return None
    paths = [p for p in paths if p.is_file() and is_reviewable(p.name)]
    for p in missing:
        print(f"skipped (not found): {p}", file=sys.stderr)
    empty = [p for p in paths if not p.read_text(encoding="utf-8", errors="replace").strip()]
    if empty and len(args.files) == 1:   # an empty file must not "pass" the gate (laptop: Notepad saved 0 characters)
        print(f"File is empty: {empty[0]} (nothing to review; save the code into it first)", file=sys.stderr)
        return None
    for p in empty:
        print(f"skipped (empty): {p}", file=sys.stderr)
    paths = [p for p in paths if p not in empty]
    if not paths:
        print("Nothing to review: no supported source file in the list.", file=sys.stderr)
    return paths


def _review_files(args: argparse.Namespace) -> int:
    paths = _files_to_review(args)
    if paths is None:
        return 2
    own = Path(args.repo or ".") / config_file.FILENAME
    ch = choose(args, own.read_text(encoding="utf-8", errors="replace") if args.config is None and own.is_file() else "", lambda c: config_file.of_folder(c, args.repo or "."))
    for note in ch.notes:
        print(f"Note: {note}", file=sys.stderr)
    if args.repo and get_settings().code_index:
        indexer.refresh(args.repo, indexer.store_of(args.repo))
    done: list[tuple[Path, str, Review]] = []
    homes: set[str] = set()
    inside: dict[str, str] = {}                    # reviewed name -> path in the repository
    gone, record = 0, None
    results = []
    for path in paths:
        code = path.read_text(encoding="utf-8", errors="replace")
        name = _name(path, args.repo)
        show = _Watcher(args, ch.mode)
        home = _home_of(path, args.repo)
        learned = feedback.learn(feedback.read(str(home)))
        try:
            review = run_static_review(name, code, ch.slop, _rules_of(ch.custom, path, args.repo, name)) if args.static_only else \
                run_review(name, code, repo_dir=args.repo, emit=show.emit, options=Options(mode=ch.mode, rules=ch.rules_for(name), slop=ch.slop, feedback=feedback.critic_notes(learned),
                                                                                              custom=_rules_of(ch.custom, path, args.repo, name), security_only=args.security))
        except LLMError as e:
            show.close()
            print(f"LLM error: {e}", file=sys.stderr)
            return 3
        finally:
            show.close()
        if not args.static_only and not review.cached:
            remember(ch.mode, review.seconds)
        if args.security:
            from core import security_scan
            review = security_scan.only_security(review)
            have = {f.line for f in review.findings if f.category == "secret"}
            review.findings += policy.apply([f for f in security_scan.scan_text(name, code) if f.line not in have or f.category != "secret"], name, code)
            review.risk, review.summary = policy.overall_risk(review.findings), verify.summarize(review.findings, 0, review.tests)
        homes.add(str(home))
        inside[name] = path.resolve().relative_to(home).as_posix() if path.resolve().is_relative_to(home) else path.name
        if mute := dismissals.muter(dismissals.read(str(home))):
            gone += apply_mute(review, mute, code, inside[name])
        if learned:
            gone += learned.apply(review)
        review, hidden = only_severities(review, ch.severities)
        done.append((path, code, review))
        results.append(gate.evaluate(review.findings, ch.threshold, path=name, policy=ch.policy))
        if args.format == "text" and not args.quiet:
            record = review_store.make([(r, c) for _, c, r in done], label=", ".join(r.filename for _, _, r in done)[:200], mode=ch.mode,
                                       root=homes.copy().pop() if len(homes) == 1 else "", paths=inside)
            _print(review, code, _numbers(record).get(name))
            if hidden:
                print(f"{C['dim']}{hidden} finding(s) of other severities are not shown.{C['x']}")

    reviews = [r for _, _, r in done]
    verdict = gate.combine(results) if results else gate.evaluate([], ch.threshold, policy=ch.policy)
    if args.report or args.report_template:
        _write_report(args, reviews)
    if args.format != "text":
        data = [r.model_dump() for r in reviews]
        _print_machine(args, reviews, data[0] if len(data) == 1 and len(args.files) == 1 else {"reviews": data, "gate": verdict})
    elif not args.quiet:
        if gone:
            print(f"{C['dim']}{gone} finding(s) are not shown, because they were dismissed or rated as not helpful.{C['x']}")
        _print_verdict(verdict)
        if record:
            _offer_chat(record)
    if args.fix:
        _apply(done)
    return 1 if verdict["blocked"] else 0


def _state(args: argparse.Namespace) -> str:
    """Changes when something changed that --watch should review again."""
    if args.diff or args.staged:
        text = git(args.repo or ".", *DIFF_ARGS, *(["--cached"] if args.staged else []), args.diff or "HEAD", "--")
        return hashlib.sha256(text.encode()).hexdigest()
    out = []
    for f in args.files:
        try:
            st = Path(f).stat()
            out.append(f"{f}:{st.st_mtime_ns}:{st.st_size}")
        except OSError:
            out.append(f"{f}:missing")
    return "|".join(out)


def watch(run: Callable[[], int], state: Callable[[], str], pause: float = 1.0, rounds: int | None = None) -> int:
    """Runs a review now and after every change until Ctrl+C. A change counts when it has settled: editors write in steps."""
    code, last = 0, None
    try:
        while rounds is None or rounds > 0:
            now = state()
            if now != last:
                while True:
                    time.sleep(min(0.3, pause))
                    if (settled := state()) == now:
                        break
                    now = settled
                code = run()
                if last is None and code == 2:     # a typing mistake in the command: watching it does not help
                    return code
                last = state()                     # after the run: --fix changes the files itself
                rounds = None if rounds is None else rounds - 1
                print(f"{C['dim']}Waiting for changes (Ctrl+C stops) ...{C['x']}", file=sys.stderr)
            time.sleep(pause)
    except KeyboardInterrupt:
        print("stopped", file=sys.stderr)
    return code


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Multi-agent code review")
    ap.add_argument("files", nargs="*", help="files to review (unsupported or missing files are skipped in CI mode); "
                                             "with --diff or --pr: only these files or folders of the change")
    ap.add_argument("--repo", help="repository folder for cross-file context; with --diff: the repository (default: this folder)")
    ap.add_argument("--diff", nargs="?", const="HEAD", metavar="REV",
                    help="review what changed since REV (default HEAD: everything not committed); also main...branch")
    ap.add_argument("--staged", action="store_true", help="with --diff: only staged changes")
    ap.add_argument("--pr", metavar="URL", help="review a GitHub pull request or a GitLab merge request (nothing is posted without --comment)")
    ap.add_argument("--comment", action="store_true", help="with --pr: write the result as one comment on the pull request, or update it "
                    "(needs GITHUB_TOKEN or GITLAB_TOKEN with write access)")
    ap.add_argument("--provider", choices=[*NAMES, "auto"], help="where the models run, for this command (same as LLM_PROVIDER; naming a "
                    "hosted one is the permission to send the reviewed code there)")
    ap.add_argument("--model", metavar="NAME", help="one model for every agent, for this command")
    ap.add_argument("--models", nargs="?", const="", metavar="PROVIDER", help="list the models a provider offers, or the ones in use, and stop")
    ap.add_argument("--mode", choices=["fast", "standard", "deep"], help="default: standard, or `mode` of the config file")
    ap.add_argument("--static-only", action="store_true",
                    help="deterministic tools only (static analysis + code quality), no model calls")
    ap.add_argument("--format", choices=["text", "json", "sarif", "github"], default="text", help="what is printed (github: Actions annotations)")
    ap.add_argument("--json", action="store_const", const="json", dest="format", help="same as --format json")
    ap.add_argument("--severity", type=_severities, metavar="LIST", help="show only these, for example critical,high")
    ap.add_argument("--fail-on", choices=gate.THRESHOLDS, default=None,
                    help="exit 1 when a VERIFIED finding has at least this severity (default: GATE_SEVERITY, high)")
    ap.add_argument("--fix", action="store_true", help="write verified fixes into the reviewed files (a copy of each file is kept)")
    ap.add_argument("--auto-fix", action="store_true", help="with --pr: check the verified fixes together with the project's own tests and show them; security fixes wait for a person")
    ap.add_argument("--push", action="store_true", help="with --auto-fix: commit the fixes that passed and push them to the branch of the pull request (needs GITHUB_TOKEN)")
    ap.add_argument("--dry-run", action="store_true", help="with --auto-fix: never push, only show")
    ap.add_argument("--max-fixes", type=int, metavar="N", help="with --auto-fix: at most N fixes (default 10, or auto_fix: max_fixes)")
    ap.add_argument("--qa", nargs="?", const=".", metavar="PATH", help="write tests for functions without one: of a file, of a folder, or with --pr of the pull request. Only tests that pass are "
                    "written, always into new files")
    ap.add_argument("--coverage", nargs="?", const="", metavar="REPORT", help="with --qa: aim at the lines no test reaches, measured before and after, or taken from a report")
    ap.add_argument("--maintain", action="store_true", help="with --qa: bring the tests up to date with the changes since the last commit (or --diff REV); shows a diff")
    ap.add_argument("--write", action="store_true", help="with --qa --maintain: write it into the project")
    ap.add_argument("--create-admin", metavar="EMAIL", help="make the first admin for a server with ACCOUNTS=true; asks for a password (or reads it from ADMIN_PASSWORD)")
    ap.add_argument("--tickets", metavar="ID", help="make Jira or Linear tickets for the unsolved findings of a review (\"last\") or of a repository the GitHub App reviews (owner/name); "
                    "--severity decides which (default critical,high)")
    ap.add_argument("--sync-tickets", action="store_true", help="look which tickets are closed and count their findings as solved (the server does this by itself)")
    ap.add_argument("--conflicts", action="store_true", help="suggest how to solve the merge conflicts of --pr, or of the working copy during a merge; changes nothing")
    ap.add_argument("--chat", metavar="ID", help="ask about a finished review (\"last\" is the newest): explain a finding, another fix, dismiss it; with a question "
                    "after the id one answer, without it a conversation")
    ap.add_argument("--triage", action="store_true", help="with --diff or --pr: risk from 0 to 100, time to review, labels and suggested reviewers")
    ap.add_argument("--security", action="store_true", help="security review: only security findings, plus secrets, packages and the controls of SOC 2, PCI DSS, HIPAA and GDPR; without "
                    "files or --diff the whole repository, without a model")
    ap.add_argument("--cve", action="store_true", help="with --security: look the packages up at osv.dev (sends their names and versions, no code)")
    ap.add_argument("--rate", nargs="+", metavar=("ID", "SIGN"), help="say which findings helped, for example: --rate last +1 -3 (after a review on a terminal you are asked)")
    ap.add_argument("--after-merge", metavar="ID", help="compare the files as they are now with the findings of a review: fixed, merged as-is or dismissed")
    ap.add_argument("--rules", action="store_true", help="check the project's own rules (custom_rules and .codereview/rules/) and list them")
    ap.add_argument("--stats", action="store_true", help="fix rate and false positive rate of the repository (--repo, default: this folder)")
    ap.add_argument("--index", action="store_true", help="build the code index of --repo (default: this folder) again and stop; reviews keep it up to date by themselves")
    ap.add_argument("--describe", action="store_true", help="with --diff or --pr: also say what the change does, file by file")
    ap.add_argument("--watch", action="store_true", help="review again whenever a reviewed file changes; Ctrl+C stops")
    ap.add_argument("--quiet", action="store_true", help="print only errors; exit code 0 = clean, 1 = findings, 2 = error")
    ap.add_argument("--config", metavar="FILE", help=f"settings file (default: {config_file.FILENAME} of the repository)")
    ap.add_argument("--report", choices=["json", "md", "html", "sarif", "pdf"],
                    help="also write a report in this format (one report for all files)")
    ap.add_argument("--report-template", metavar="PACK", help="also write a report with the template of an installed pack (marketplace)")
    ap.add_argument("--output", help="report file (default: codereview-report.<format>)")
    return ap


def _mistake(args: argparse.Namespace) -> str:
    """Why these options do not go together, or ""."""
    change = bool(args.pr or args.diff or args.staged)
    if args.pr and (args.diff or args.staged):
        return "use --pr or --diff, not both"
    if args.conflicts and (args.diff or args.staged or args.files):
        return "--conflicts works with --pr, or alone in a folder with an unfinished merge"
    if (args.coverage is not None or args.maintain or args.write) and args.qa is None:
        return "--coverage, --maintain and --write work with --qa"
    if args.qa is not None:
        if args.coverage is not None and args.maintain or args.pr and (args.maintain or args.coverage is not None):
            return "--coverage, --maintain and --pr do not go together"
        if args.write and not args.maintain:
            return "--write works with --maintain; new test files are written anyway (--dry-run only shows them)"
        if args.static_only or args.files or args.staged or args.fix or args.auto_fix or (args.diff and not args.maintain):
            return "--qa works alone, with --pr, or as --qa --maintain with --diff REV"
        if args.pr and args.push and not args.dry_run and not github_token():
            return "--push needs GITHUB_TOKEN with write access to the repository"
        return "--push works with --pr" if args.push and not args.pr else ""
    if args.auto_fix and (not args.pr or MR_URL.match(args.pr.strip())):
        return "--auto-fix works with --pr and the address of a GitHub pull request; for files on disk use --fix"
    if args.auto_fix and args.static_only:
        return "--auto-fix needs the agents that make and check fixes: leave --static-only out"
    if (args.push or args.dry_run or args.max_fixes is not None) and not args.auto_fix:
        return "--push, --dry-run and --max-fixes work with --auto-fix"
    if args.max_fixes is not None and not 1 <= args.max_fixes <= 50:
        return "--max-fixes is a number from 1 to 50"
    if args.push and not args.dry_run and not github_token():
        return "--push needs GITHUB_TOKEN with write access to the repository"
    if args.conflicts:
        return ""
    if args.triage and not change:
        return "--triage works with --diff or --pr"
    if args.cve and not args.security:
        return "--cve works with --security"
    if args.security and (args.fix or args.watch):
        return "--security does not work with --fix or --watch"
    if not args.files and not change and not args.security:
        return "Nothing to review. Usage: python cli.py path/to/file.py, or python cli.py --diff"
    if args.comment and not args.pr:
        return "--comment works with --pr"
    if args.fix and (args.pr or args.staged or ".." in (args.diff or "")):
        return "--fix changes files on disk, so it works with file names and with --diff (not with --pr, --staged or a range)"
    if args.fix and args.static_only:
        return "--fix needs the agents that make and check fixes: leave --static-only out"
    if args.watch and (args.pr or ".." in (args.diff or "")):
        return "--watch works with file names and with --diff"
    return ""


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):        # a character the console cannot show must not end the review
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    if (sys.argv[1:] if argv is None else argv)[:1] == ["marketplace"]:
        from marketplace.cli import main as marketplace
        return marketplace((sys.argv[1:] if argv is None else argv)[1:])
    args = _parser().parse_args(argv)
    _set_colours()

    if args.provider:
        _use_provider(args.provider)
    if args.model:
        _use_model(args.model)
    if args.models is not None:
        return _print_models(args.models)
    if args.chat:
        return _chat(args)
    if args.rate:
        try:
            _rate(review_store.load(args.rate[0]), " ".join(args.rate[1:]))
        except LookupError as e:
            print(str(e), file=sys.stderr)
            return 2
        return 0
    if args.after_merge:
        return _after_merge(args.after_merge)
    if args.rules:
        return _rules(args.repo or ".")
    if args.create_admin:
        return _create_admin(args.create_admin)
    if args.tickets or args.sync_tickets:
        try:
            return _tickets(args) if args.tickets else _sync_tickets()
        except (ChangeError, config_file.ConfigError, OSError) as e:
            print(str(e), file=sys.stderr)
            return 2
    if args.stats:
        return _stats(args.repo or ".")
    if args.index:
        return _index(args.repo or ".")
    if (why := _mistake(args)):
        print(why, file=sys.stderr)
        return 2
    whole = args.security and not (args.files or args.pr or args.diff or args.staged)      # needs no model
    if not args.static_only and not whole and chosen_provider() in PRESETS:
        try:
            if missing := get_provider().configured():
                raise LLMError(missing)
        except LLMError as e:                          # better than a review in which every agent fails with the same sentence
            print(str(e), file=sys.stderr)
            return 2

    def run() -> int:
        try:
            code = _qa(args) if args.qa is not None else _conflicts(args) if args.conflicts else _review_change(args) if args.pr or args.diff or args.staged else _security_scan(args) if args.security and not args.files else _review_files(args)
        except (ChangeError, config_file.ConfigError) as e:
            print(str(e), file=sys.stderr)
            return 2
        return 2 if args.quiet and code == 3 else code
    if args.watch:
        try:
            return watch(run, lambda: _state(args))
        except ChangeError as e:
            print(str(e), file=sys.stderr)
            return 2
    try:
        return run()
    except KeyboardInterrupt:
        print("stopped", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
