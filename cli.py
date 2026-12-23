"""Review files from the terminal or in CI.

    python cli.py path/to/file.py
    python cli.py path/to/file.py --repo .            # add repository context
    python cli.py a.py b.py --json                    # machine-readable output (a list when several files)
    python cli.py $(git diff --name-only main) --static-only --fail-on high   # CI quality gate, no model needed
    python cli.py src/*.py --static-only --report sarif --output results.sarif  # upload to code scanning
    python cli.py app.py --report pdf --output review.pdf                       # json | md | html | sarif | pdf

Review a change instead of whole files (core/pr_reviewer.py):

    python cli.py --diff                              # everything that is not committed yet
    python cli.py --diff --staged                     # what `git commit` would record now
    python cli.py --diff HEAD~1                       # since a commit, tag or branch; also main...my-branch
    python cli.py --pr https://github.com/owner/repo/pull/123    # nothing is posted; private repositories: GITHUB_TOKEN

Exit codes: 0 = quality gate passed, 1 = gate blocked (a VERIFIED finding at or above --fail-on),
2 = bad input (file not found, not a git repository), 3 = model error. Unverified AI claims never fail the gate.
"""
import argparse
import json
import sys
from pathlib import Path

from app.config import get_settings
from core import gate
from core.change_source import ChangeError, ChangeSet, from_git, from_pull_request
from core.code_utils import is_reviewable
from core.graph import Options, run_review, run_static_review
from core.llm import LLMError
from core.pr_reviewer import ChangeReview, review_change
from core.report import money

C = {"critical": "\033[95m", "high": "\033[91m", "medium": "\033[93m", "low": "\033[96m", "info": "\033[37m",
     "dim": "\033[2m", "b": "\033[1m", "x": "\033[0m"}


def _name(path: Path, repo: str | None) -> str:
    if repo and path.resolve().is_relative_to(Path(repo).resolve()):
        return path.resolve().relative_to(Path(repo).resolve()).as_posix()
    return path.as_posix() if not repo else path.name


def _print(review, code: str) -> None:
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
        print(f"{C[f.severity]}{C['b']}[{f.severity.upper()}]{C['x']} {C['b']}{f.title}{C['x']}  "
              f"{C['dim']}{where} · {f.agent} · {f.status}{C['x']}")
        if f.diff and f.severity not in ("low", "info"):
            colour = {"-": "\033[31m", "+": "\033[32m"}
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
        elif f.fix:
            print(f"    {'suggested line' if f.rule_id else 'idea from the model'} (not checked):\n" + "\n".join("      " + x for x in f.fix.split("\n")))
        print()
    if ideas:                                          # one line each: no tool, test or code pattern supports them
        print(f"{C['dim']}Not proven ({len(ideas)}): claims from the model that nothing confirms. They never block; ignore them or check by hand.")
        for f in ideas:
            print(f"  L{f.line} {f.title}: {f.message}")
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


def _print_change(r: ChangeReview) -> None:
    """A change, grouped by file: findings first, then what was left out and why."""
    head = f"{r.title} ({r.label})" if r.title else r.label
    print(f"\n{C['b']}Change: {head}{C['x']}")
    for f in r.files:
        if f.review:
            _print(f.review, "")
            if f.outside:
                print(f"{C['dim']}{f.outside} finding(s) on lines this change did not touch are not listed (PR_REVIEW_SCOPE=file lists them).{C['x']}")
        elif f.error:
            print(f"\n{C['b']}{f.path}{C['x']}  {C['high']}not reviewed: {f.error}{C['x']}")
    if r.affected:
        print(f"\n{C['b']}Broken by this change in files it does not touch{C['x']}")
        for review in r.affected:
            _print(review, "")
    skipped = [f for f in r.files if f.skipped]
    if skipped:
        print(f"{C['dim']}Not reviewed: " + ", ".join(f"{f.path} ({f.skipped})" for f in skipped[:12])
              + (f" and {len(skipped) - 12} more" if len(skipped) > 12 else "") + C["x"])
    for note in r.notes:
        print(f"{C['dim']}Note: {note}{C['x']}")
    done = sum(1 for f in r.files if f.review)
    listed = r.findings
    print(f"\n{done} file(s) reviewed · {sum(f.status in gate.VERIFIED for _, f in listed)} verified issue(s)"
          f" + {sum(f.status not in gate.VERIFIED for _, f in listed)} unproven · {r.seconds}s"
          + (f" · {r.tokens} tokens · cost {money(r.cost_usd)}" if r.tokens else ""))


def _change_source(args: argparse.Namespace) -> ChangeSet:
    cs = from_pull_request(args.pr) if args.pr else from_git(args.repo or ".", args.diff or "HEAD", args.staged)
    if args.files:                                 # only these files or folders of the change
        wanted = [Path(f).as_posix().rstrip("/") for f in args.files]
        cs.files = [c for c in cs.files if any(c.path == w or c.path.startswith(w + "/") for w in wanted)]
    return cs


def _review_change(args: argparse.Namespace, threshold: str) -> int:
    def emit(e: dict) -> None:
        if args.json:
            return
        if e["type"] == "file" and e["status"] != "start":
            print(f"{C['dim']}  [{e['done']}/{e['total']}] {e['path']} {e['status']} in {e['seconds']}s{C['x']}")
        elif e["type"] == "node" and e["status"] in ("done", "error") and not args.static_only:
            print(f"{C['dim']}      {e['file']}: {e['node']} {e['status']} {e.get('count') or ''}{C['x']}")
        elif e["type"] == "log" and e.get("tag") == "batch":
            print(f"{C['dim']}  {e['msg']}{C['x']}")
    try:
        with _change_source(args) as cs:
            r = review_change(cs, mode=args.mode, static_only=args.static_only, emit=emit, threshold=threshold)
    except ChangeError as e:
        print(str(e), file=sys.stderr)
        return 2
    if args.report:
        _write_report(args, r.reviews, change=r.label)
    if args.json:
        print(json.dumps(r.model_dump(), indent=2))
    elif not r.files:
        print(f"No changes: {r.label}")
        for note in r.notes:
            print(f"Note: {note}")
    else:
        _print_change(r)
        _print_verdict(r.gate)
    if any(f.error for f in r.files) and not any(f.review for f in r.files):
        return 3
    return 1 if r.gate["blocked"] else 0


def _write_report(args: argparse.Namespace, reviews: list, change: str = "") -> None:
    from core import report
    out = Path(args.output or f"codereview-report.{args.report}")
    out.write_bytes(report.render(args.report, [report.build(r, source="cli", change=change) for r in reviews]))
    print(f"report written: {out}", file=sys.stderr)


def _print_verdict(verdict: dict) -> None:
    print(("\033[91m" if verdict["blocked"] else "\033[92m") + gate.describe(verdict) + C["x"])
    for b in verdict["blocking"]:
        print(f"  {b['severity']:<8} {b['path']}:{b['line']} {b['title']} ({b['status']}, {b['rule_id']})")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Multi-agent code review")
    ap.add_argument("files", nargs="*", help="files to review (unsupported or missing files are skipped in CI mode); "
                                             "with --diff or --pr: only these files or folders of the change")
    ap.add_argument("--repo", help="repository folder for cross-file context; with --diff: the repository (default: this folder)")
    ap.add_argument("--diff", nargs="?", const="HEAD", metavar="REV",
                    help="review what changed since REV (default HEAD: everything not committed); also main...branch")
    ap.add_argument("--staged", action="store_true", help="with --diff: only staged changes")
    ap.add_argument("--pr", metavar="URL", help="review a GitHub pull request (nothing is posted to GitHub)")
    ap.add_argument("--json", action="store_true", help="print the review(s) as JSON")
    ap.add_argument("--mode", choices=["fast", "standard", "deep"], default="standard")
    ap.add_argument("--static-only", action="store_true",
                    help="deterministic tools only (static analysis + code quality), no model calls")
    ap.add_argument("--fail-on", choices=gate.THRESHOLDS, default=None,
                    help="exit 1 when a VERIFIED finding has at least this severity (default: GATE_SEVERITY, high)")
    ap.add_argument("--report", choices=["json", "md", "html", "sarif", "pdf"],
                    help="also write a report in this format (one report for all files)")
    ap.add_argument("--output", help="report file (default: codereview-report.<format>)")
    args = ap.parse_args(argv)
    threshold = args.fail_on or get_settings().gate_severity
    if threshold not in gate.THRESHOLDS:
        threshold = "high"

    if args.pr and (args.diff or args.staged):
        print("use --pr or --diff, not both", file=sys.stderr)
        return 2
    if args.pr or args.diff or args.staged:
        return _review_change(args, threshold)
    if not args.files:
        print("Nothing to review. Usage: python cli.py path/to/file.py, or python cli.py --diff", file=sys.stderr)
        return 2
    paths = [Path(f) for f in args.files]
    missing = [p for p in paths if not p.is_file()]
    if len(paths) == 1 and missing:
        print(f"File not found: {paths[0]}", file=sys.stderr)
        return 2
    if missing and len(missing) == len(paths):   # nothing was reviewed, so nothing may "pass"
        print("None of these files exist: " + ", ".join(map(str, missing)) + "\nUsage: python cli.py path/to/file.py --mode standard",
              file=sys.stderr)
        return 2
    paths = [p for p in paths if p.is_file() and is_reviewable(p.name)]
    for p in missing:
        print(f"skipped (not found): {p}", file=sys.stderr)
    empty = [p for p in paths if not p.read_text(encoding="utf-8", errors="replace").strip()]
    if empty and len(args.files) == 1:   # an empty file must not "pass" the gate (laptop: Notepad saved 0 characters)
        print(f"File is empty: {empty[0]} (nothing to review; save the code into it first)", file=sys.stderr)
        return 2
    for p in empty:
        print(f"skipped (empty): {p}", file=sys.stderr)
    paths = [p for p in paths if p not in empty]

    def emit(e):
        if args.json:
            return
        if e["type"] == "node" and e["status"] in ("done", "error", "skip"):
            extra = e.get("count") or e.get("note") or ""
            print(f"{C['dim']}  {e['node']:<12} {e['status']:<6} {extra}{C['x']}")

    if not paths:
        print("Nothing to review: no supported source file in the list.", file=sys.stderr)
    reviews, results = [], []
    for path in paths:
        code = path.read_text(encoding="utf-8", errors="replace")
        name = _name(path, args.repo)
        try:
            review = run_static_review(name, code) if args.static_only else \
                run_review(name, code, repo_dir=args.repo, emit=emit, options=Options(mode=args.mode))
        except LLMError as e:
            print(f"LLM error: {e}", file=sys.stderr)
            return 3
        reviews.append(review)
        results.append(gate.evaluate(review.findings, threshold, path=name))
        if not args.json:
            _print(review, code)

    verdict = gate.combine(results) if results else gate.evaluate([], threshold)
    if args.report:
        _write_report(args, reviews)
    if args.json:
        data = [r.model_dump() for r in reviews]
        print(json.dumps(data[0] if len(data) == 1 and len(args.files) == 1 else
                         {"reviews": data, "gate": verdict}, indent=2))
    else:
        _print_verdict(verdict)
    return 1 if verdict["blocked"] else 0


if __name__ == "__main__":
    sys.exit(main())
