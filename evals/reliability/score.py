"""Scores the reliability benchmarks and prints raw counts with denominators.

    python -m evals.reliability.score                              # all suites that have cases, current code
    python -m evals.reliability.score --split dev --errors         # list every wrong case
    python -m evals.reliability.score --layer baseline             # the test layer as it was at v2.1.0
    python -m evals.reliability.score --json evals/results/reliability-phase1.json

No model is called: the judge is off, so this measures the deterministic test layer alone. Metrics that need the Qwen
models or the laptop are printed as "not yet measured".
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import platform
import subprocess
from collections import defaultdict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from evals.reliability import metrics
from evals.reliability.orders_review import isolate
from evals.reliability.schema import SUITE_MINIMUM, Case, load

NOT_MEASURED = {
    "verified_fix_success": "repair suite: Phase 2 (deterministic part), laptop (model part)",
    "generated_test_validity": "tests written by the Qwen models: laptop",
    "critical_recall": "detection suite: Phase 4",
    "false_positive_rate": "clean-code suite: Phase 4",
    "regressions": "acceptance suite: Phase 4",
    "incorrect_security_approval": "bad-patches suite: Phase 3",
    "small_file_median_latency": "laptop, 30 runs",
}


def _module(case: Case) -> str:
    return case.filename.rsplit(".", 1)[0]


def baseline_layer(case: Case) -> dict[str, tuple[str, str]]:
    """The deterministic test layer of v2.1.0 (commit 84a18bd), kept here so the comparison can be repeated."""
    from core import sandbox, testcheck
    tests = case.tests
    if case.language == "python":
        tests, _ = testcheck.prepare_python(case.code, tests)
    try:
        results = sandbox.run_tests_report(case.code, tests, None, _module(case), language=case.language).results
    except RuntimeError:                                  # the sandbox node failed: no outcome at all
        return {}
    testcheck.classify(results, case.code)
    testcheck.check_contracts(results, case.code)
    if any(r.name in testcheck.PHASES for r in results):  # one bad test stopped the file: every test shares that outcome
        return {x.name: (results[0].outcome, "after") for x in case.labels}
    return {r.name: (r.outcome, "after") for r in results}


def current_layer(case: Case) -> dict[str, tuple[str, str]]:
    """What core/graph.py does with generated tests, without a model (no repair call, no judge)."""
    from core import fixes, testcheck, testvalidity
    run = testvalidity.run_validated(case.code, case.tests, case.language, None, _module(case),
                                     fixes.sort_direction_repair(case.code, case.language))
    early = {i.name for i in run.infos if i.problem and i.problem != "does_not_compile"}
    out = {r.name: (testcheck.failure_class(r.outcome), "before" if r.name in early else "after") for r in run.results}
    if any(r.name in testcheck.PHASES for r in run.results):
        phase = next(r for r in run.results if r.name in testcheck.PHASES)
        out |= {x.name: (testcheck.failure_class(phase.outcome), "after") for x in case.labels if x.name not in out}
    return out


LAYERS: dict[str, Callable] = {"baseline": baseline_layer, "current": current_layer}
COARSE = {"dependency": "environment", "skipped": "inconclusive", "": "inconclusive"}


def rows_of(case: Case, layer: Callable) -> list[dict]:
    got = layer(case)
    out = []
    for x in case.labels:
        outcome, stage = got.get(x.name, ("inconclusive", "after"))
        out.append({"case": case.id, "test": x.name, "split": case.split, "language": case.language,
                    "kind": x.seeded or case.category, "implementation": case.implementation, "validity": x.validity,
                    "want": x.outcome, "also_ok": x.also_ok, "got": COARSE.get(outcome, outcome), "stage": stage})
    return out


def score_tests(cases: list[Case], layer: Callable, workers: int = 2) -> list[dict]:
    from core import sandbox
    usable = [c for c in cases if sandbox.mode_for(c.language) != "off"]
    if len(usable) < len(cases):
        missing = sorted({c.language for c in cases} - {c.language for c in usable})
        print(f"NOT RUN: {len(cases) - len(usable)} cases, no tools for {', '.join(missing)}")
    with ThreadPoolExecutor(workers) as pool:
        return [r for rows in pool.map(lambda c: rows_of(c, layer), usable) for r in rows]


def report(rows: list[dict]) -> dict[str, dict]:
    groups = {"all": rows}
    for key in ("split", "language"):
        for v in sorted({r[key] for r in rows}):
            groups[f"{key}={v}"] = [r for r in rows if r[key] == v]
    return {g: {k: v.as_dict() for k, v in metrics.test_layer(rs).items()} | {"tests": len(rs)} for g, rs in groups.items()}


def _show(d: dict) -> str:
    return f"{d['num']}/{d['den']} ({d['num'] / d['den']:.1%})" if d["den"] else "n/a (0)"


def table(rep: dict[str, dict]) -> str:
    cols = [g for g in rep if g == "all" or g.startswith("split=")]
    names = [k for k in rep["all"] if k != "tests"]
    out = ["| Metric (test layer, no model) | " + " | ".join(f"{c} ({rep[c]['tests']} tests)" for c in cols) + " |",
           "| --- |" + " ---: |" * len(cols)]
    out += [f"| {n} | " + " | ".join(_show(rep[c][n]) for c in cols) + " |" for n in names]
    return "\n".join(out)


def kind_table(rows: list[dict]) -> str:
    by: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        by[r["kind"]].append(r)
    out = ["| Kind | right class | used as false proof |", "| --- | ---: | ---: |"]
    for k, rs in sorted(by.items()):
        bad = [r for r in rs if r["validity"] != "valid"]
        out.append(f"| {k} | {metrics.ratio(metrics.right_class(r) for r in rs)} | "
                   f"{metrics.ratio(r['got'] == metrics.PROOF for r in bad) if bad else '—'} |")
    return "\n".join(out)


def commit() -> str:
    try:
        return subprocess.run(["git", "describe", "--always", "--dirty", "--abbrev=7", "--exclude", "*"],
                              capture_output=True, text=True, cwd=Path(__file__).parent).stdout.strip()
    except OSError:
        return "unknown"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--layer", choices=list(LAYERS), default="current")
    ap.add_argument("--split", choices=["all", "dev", "holdout"], default="all")
    ap.add_argument("--language")
    ap.add_argument("--errors", action="store_true", help="list wrong cases (dev only: holdout cases stay unseen)")
    ap.add_argument("--json", help="also write counts and rows to this file")
    args = ap.parse_args(argv)
    isolate()
    print("Benchmark size (minimum): " + " · ".join(
        f"{s} {len(load(s))}/{n}" for s, n in SUITE_MINIMUM.items()))
    cases = [c for c in load("test_validity", args.split) if args.language in (None, c.language)]
    rows = score_tests(cases, LAYERS[args.layer])
    rep = report(rows)
    print(f"\ntest_validity · layer {args.layer} · commit {commit()} · {len(cases)} cases\n\n{table(rep)}\n\n{kind_table(rows)}")
    if args.errors:
        for r in rows:
            if not metrics.right_class(r) and r["split"] == "dev":
                print(f"  {r['case']} {r['test']} [{r['kind']}, {r['implementation']}]: got {r['got']}, right {r['want']}")
    print("\nAcceptance metrics:")
    for k, why in NOT_MEASURED.items():
        print(f"  {k}: not yet measured ({why})")
    if args.json:
        Path(args.json).parent.mkdir(parents=True, exist_ok=True)
        Path(args.json).write_text(json.dumps({
            "benchmark": "test_validity", "layer": args.layer, "commit": commit(), "split": args.split,
            "date": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), "machine": platform.platform(),
            "model": None, "judge": "off", "metrics": rep, "rows": rows, "not_yet_measured": NOT_MEASURED}, indent=1) + "\n",
            encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
