"""Review files from the terminal or in CI.

    python cli.py path/to/file.py
    python cli.py path/to/file.py --repo .            # add repository context
    python cli.py a.py b.py --json                    # machine-readable output (a list when several files)
    python cli.py $(git diff --name-only main) --static-only --fail-on high   # CI quality gate, no model needed
    python cli.py src/*.py --static-only --report sarif --output results.sarif  # upload to code scanning
    python cli.py app.py --report pdf --output review.pdf                       # json | md | html | sarif | pdf

Exit codes: 0 = quality gate passed, 1 = gate blocked (a VERIFIED finding at or above --fail-on),
2 = bad input (file not found), 3 = model error. Unverified AI claims never fail the gate.
"""
import argparse
import json
import sys
from pathlib import Path

from app.config import get_settings
from core import gate
from core.code_utils import is_reviewable
from core.graph import Options, run_review, run_static_review
from core.llm import LLMError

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
        if 0 < f.line <= len(lines):
            print(f"    {C['dim']}{lines[f.line - 1].strip()}{C['x']}")
        print(f"    {f.message}")
        if f.evidence:
            print(f"    evidence: {f.evidence}")
        fx = fixed.get(f.id)
        if fx and fx.status == "verified":
            print(f"    fix {fx.id}: VERIFIED ({fx.verified_by})\n" + "\n".join("      " + x for x in fx.diff.rstrip().split("\n")))
        elif fx:
            print(f"    fix {fx.id}: none ({fx.status}: {fx.reason or 'nothing could prove the patch'})")
        elif f.fix:
            print("    idea from the model (not checked):\n" + "\n".join("      " + x for x in f.fix.split("\n")))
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
                print(f"{C['dim']}  {n:<12} {secs}s · {v.get('model_name', '')} · {v.get('output_tokens', 0)} tokens · "
                      f"{v.get('tokens_per_s') or '?'} tokens/s{C['x']}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Multi-agent code review")
    ap.add_argument("files", nargs="+", help="files to review (unsupported or missing files are skipped in CI mode)")
    ap.add_argument("--repo", help="repository folder for cross-file context")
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
        from core import report
        out = Path(args.output or f"codereview-report.{args.report}")
        out.write_bytes(report.render(args.report, [report.build(r, source="cli") for r in reviews]))
        print(f"report written: {out}", file=sys.stderr)
    if args.json:
        data = [r.model_dump() for r in reviews]
        print(json.dumps(data[0] if len(data) == 1 and len(args.files) == 1 else
                         {"reviews": data, "gate": verdict}, indent=2))
    else:
        print(("\033[91m" if verdict["blocked"] else "\033[92m") + gate.describe(verdict) + C["x"])
        for b in verdict["blocking"]:
            print(f"  {b['severity']:<8} {b['path']}:{b['line']} {b['title']} ({b['status']}, {b['rule_id']})")
    return 1 if verdict["blocked"] else 0


if __name__ == "__main__":
    sys.exit(main())
