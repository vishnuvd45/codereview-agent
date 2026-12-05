"""Review a file from the terminal.

    python cli.py path/to/file.py
    python cli.py path/to/file.py --repo .        # add RAG context from a repo folder
    python cli.py path/to/file.py --json          # machine-readable output
"""
import argparse
import json
import sys
from pathlib import Path

from core.graph import Options, run_review
from core.llm import LLMError

C = {"critical": "\033[95m", "high": "\033[91m", "medium": "\033[93m", "low": "\033[96m", "info": "\033[37m",
     "dim": "\033[2m", "b": "\033[1m", "x": "\033[0m"}


def main() -> int:
    ap = argparse.ArgumentParser(description="Multi-agent code review")
    ap.add_argument("file")
    ap.add_argument("--repo", help="repository folder for RAG context")
    ap.add_argument("--json", action="store_true", help="print the review as JSON")
    ap.add_argument("--mode", choices=["fast", "standard", "deep"], default="standard")
    args = ap.parse_args()

    path = Path(args.file)
    if not path.is_file():
        print(f"File not found: {path}", file=sys.stderr)
        return 2
    code = path.read_text(encoding="utf-8")
    name = path.as_posix() if not args.repo else path.resolve().relative_to(Path(args.repo).resolve()).as_posix() \
        if path.resolve().is_relative_to(Path(args.repo).resolve()) else path.name

    def emit(e):
        if args.json:
            return
        if e["type"] == "node" and e["status"] in ("done", "error", "skip"):
            extra = e.get("count") or e.get("note") or ""
            print(f"{C['dim']}  {e['node']:<12} {e['status']:<6} {extra}{C['x']}")

    try:
        review = run_review(name, code, repo_dir=args.repo, emit=emit, options=Options(mode=args.mode))
    except LLMError as e:
        print(f"LLM error: {e}", file=sys.stderr)
        return 1

    if args.json:
        print(review.model_dump_json(indent=2))
        return 0

    lines = code.split("\n")
    print(f"\n{C['b']}{name}{C['x']}  risk: {C[review.risk]}{review.risk}{C['x']}  ·  {len(review.findings)} comments "
          f"(from {review.raw_count} raw)  ·  {review.seconds}s")
    print(review.summary + "\n")
    for f in review.findings:
        where = f"L{f.line}" if f.line == f.end_line else f"L{f.line}-{f.end_line}"
        print(f"{C[f.severity]}{C['b']}[{f.severity.upper()}]{C['x']} {C['b']}{f.title}{C['x']}  {C['dim']}{where} · {f.agent}{C['x']}")
        print(f"    {C['dim']}{lines[f.line - 1].strip()}{C['x']}")
        print(f"    {f.message}")
        if f.evidence:
            print(f"    evidence: {f.evidence}")
        if f.fix:
            print("    fix:\n" + "\n".join("      " + l for l in f.fix.split("\n")))
        print()
    if review.tests:
        passed = sum(t.ok for t in review.tests)
        print(f"Sandbox ({review.sandbox_mode}): {passed}/{len(review.tests)} tests passed")
        for t in review.tests:
            if not t.ok:
                print(f"  FAIL {t.name}: {t.error}")
    return 1 if review.risk in ("critical", "high") else 0


if __name__ == "__main__":
    sys.exit(main())
