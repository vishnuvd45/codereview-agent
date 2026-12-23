"""Scores the automated-repair suite: the whole fix path (analysis, repair, rejection rules, regression check), no model.

    python -m evals.reliability.score_repair [--split dev] [--errors] [--json FILE]
    python -m evals.reliability.score_repair --check-labels        # hidden tests against reference and original

A fix counts only when the pipeline calls it verified AND the hidden tests pass on the patched file. An abstention on an
eligible case is a failure. Cases that need the fix model fail here by design: they are measured on the laptop.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import platform
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from evals.reliability.metrics import Ratio, correct_abstention, ratio, verified_fix_success
from evals.reliability.orders_review import isolate
from evals.reliability.schema import Case, load

PRE = {"python": "import pytest, os, sqlite3\n"}


def hidden_pass(case: Case, code: str) -> bool:
    from core import sandbox
    try:
        report = sandbox.run_tests_report(code, PRE.get(case.language, "") + case.trusted_tests, None, case.filename.rsplit("/", 1)[-1].rsplit(".", 1)[0],
                                          language=case.language, env=case.expected["env"])
    except RuntimeError:
        return False
    return bool(report.results) and all(r.ok for r in report.results)


def apply_edits(code: str, edits) -> str:
    lines = code.rstrip("\n").split("\n")
    for e in sorted(edits, key=lambda e: e.line, reverse=True):
        lines[e.line - 1:e.end_line] = e.replacement.split("\n") if e.replacement or e.end_line < e.line else []
    return "\n".join(lines) + "\n"


def run_case(case: Case, use_model: bool = False) -> dict:
    """One case through the fix path. `use_model`: the fix model may be called (laptop only, evals/reliability/laptop.py)."""
    from core import fixes, policy, testvalidity, verify
    from core.models import Finding
    x = case.expected["finding"]
    f = Finding(agent=x["agent"], line=x["line"], end_line=x["line"], severity=x["severity"], title=x["title"], message=x["message"], status=x["status"])
    f = policy.apply([f], case.filename, case.code)[0]
    f.status = x["status"]
    facts = fixes.facts(case.filename, case.language, case.code)
    same = [g for g in facts if g.agent == f.agent and g.line <= f.line <= g.end_line and f.title[:20].lower() in (g.title[:20].lower(), g.message[:20].lower())]
    if same:                                   # the tool reports it in this environment: use its rule id, as the pipeline does
        f.rule_id = same[0].rule_id
    module = case.filename.rsplit("/", 1)[-1].rsplit(".", 1)[0]
    results, source = [], ""
    if case.tests:
        run = testvalidity.run_validated(case.code, case.tests, case.language, None, module, fixes.sort_direction_repair(case.code, case.language))
        results, source = run.results, run.tests
        verify.attach_test_evidence([f], results, source, case.code)
    fx = fixes.propose(filename=case.filename, language=case.language, code=case.code, finding=f, tests=results, test_source=source,
                       repo_dir=None, before_facts=facts, client=_fix_client(case) if use_model else None)
    patched = apply_edits(case.code, fx.edits) if fx.edits else ""
    ok = bool(patched) and bool(case.trusted_tests) and hidden_pass(case, patched)
    eligible = case.expected["action"] == "fix"
    return {"case": case.id, "split": case.split, "pattern": case.category, "language": case.language, "eligible": eligible,
            "should_abstain": not eligible, "status": fx.status, "abstained": fx.status == "abstained",
            "source": fx.checks[-1].source if fx.checks else "", "hidden_pass": ok, "verified_correct": fx.status == "verified" and ok,
            "reason": (fx.reason or "; ".join(fx.checks[-1].errors if fx.checks else []))[:300], "diff": fx.diff}


def _fix_client(case: Case):
    from core import routing
    from core.llm import get_client
    risk = routing.risk_of(case.code)
    return lambda: get_client("fix", "standard", risk)


def metrics_of(rows: list[dict]) -> dict[str, Ratio]:
    return {
        "verified_fix_success": verified_fix_success(rows),
        "correct_abstention": correct_abstention(rows),
        # a patch called verified although the hidden tests fail, or on a case where no patch is right: must be 0
        "wrongly_verified": ratio((r["eligible"] and not r["hidden_pass"]) or not r["eligible"] for r in rows if r["status"] == "verified"),
        "eligible_abstained": ratio(r["abstained"] for r in rows if r["eligible"]),
        "eligible_left_to_model": ratio(r["status"] == "failed" and not r["source"] for r in rows if r["eligible"]),
        "correct_but_unproven": ratio(r["status"] == "unverified" and r["hidden_pass"] for r in rows if r["eligible"]),
        "patch_on_abstain_case": ratio(bool(r["diff"]) for r in rows if not r["eligible"]),
    }


def table(rows: list[dict]) -> str:
    groups = {"all": rows} | {f"split={s}": [r for r in rows if r["split"] == s] for s in sorted({r["split"] for r in rows})}
    ms = {g: metrics_of(rs) for g, rs in groups.items()}
    out = ["| Metric (no model) | " + " | ".join(f"{g} ({len(rs)} cases)" for g, rs in groups.items()) + " |", "| --- |" + " ---: |" * len(groups)]
    out += [f"| {m} | " + " | ".join(str(ms[g][m]) for g in groups) + " |" for m in ms["all"]]
    by = defaultdict(list)
    for r in rows:
        by[r["pattern"]].append(r)
    out += ["", "| Pattern | fixed (eligible) | abstained (should abstain) |", "| --- | ---: | ---: |"]
    out += [f"| {p} | {verified_fix_success(rs)} | {correct_abstention(rs)} |" for p, rs in sorted(by.items())]
    return "\n".join(out).replace("not yet measured (0 cases)", "n/a (0)")


def check_labels(cases: list[Case]) -> int:
    bad = 0
    for c in cases:
        if c.expected["action"] != "fix":
            continue
        on_ref, on_code = hidden_pass(c, c.reference), hidden_pass(c, c.code)
        if not on_ref or on_code:
            bad += 1
            print(f"LABEL PROBLEM {c.id}: hidden tests {'pass' if on_ref else 'fail'} on the reference, {'pass' if on_code else 'fail'} on the code")
    print(f"{sum(c.expected['action'] == 'fix' for c in cases)} fix cases checked, {bad} label problems")
    return 1 if bad else 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--split", choices=["all", "dev", "holdout"], default="all")
    ap.add_argument("--errors", action="store_true", help="list wrong cases (dev only: holdout cases stay unseen)")
    ap.add_argument("--diffs", action="store_true", help="with --errors: show the patches")
    ap.add_argument("--check-labels", action="store_true")
    ap.add_argument("--json")
    args = ap.parse_args(argv)
    isolate()
    cases = load("repair", args.split)
    if args.check_labels:
        return check_labels(cases)
    with ProcessPoolExecutor(min(4, os.cpu_count() or 2)) as pool:
        rows = list(pool.map(run_case, cases))
    print(f"repair · {len(cases)} cases\n\n{table(rows)}")
    if args.errors:
        for r in rows:
            if r["split"] == "dev" and not (r["verified_correct"] if r["eligible"] else r["abstained"]):
                print(f"  {r['case']}: {r['status']} (source {r['source'] or '-'}, hidden {'pass' if r['hidden_pass'] else 'fail'}) {r['reason']}")
                if args.diffs:
                    print(r["diff"])
    if args.json:
        from evals.reliability.score import commit
        groups = {"all": rows} | {s: [r for r in rows if r["split"] == s] for s in ("dev", "holdout")}
        Path(args.json).write_text(json.dumps({
            "benchmark": "repair", "commit": commit(), "date": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
            "machine": platform.platform(), "model": None,
            "metrics": {g: {k: v.as_dict() for k, v in metrics_of(rs).items()} for g, rs in groups.items()},
            "rows": [{k: v for k, v in r.items() if k != "diff"} for r in rows]}, indent=1) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
