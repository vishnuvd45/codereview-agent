"""Checks the benchmark's labels by running code, so that no label rests on opinion alone.

    python -m evals.reliability.check_labels [--language python]

- trusted tests pass on the reference and fail (or hang) on every defective implementation
- a test labelled valid passes on the reference; when its label is source_bug it fails on the defective code
- a test labelled invalid or ambiguous fails on the reference, unless its mistake is one that running cannot show
  (vacuous, unsafe, non-deterministic, duplicate, ...: KIND_NEEDS_NO_RUN)
Unsafe tests are never run. Exit code 1 when a label does not hold.
"""
from __future__ import annotations

import argparse

from evals.reliability.orders_review import isolate
from evals.reliability.schema import Case, load

KIND_NEEDS_NO_RUN = {"vacuous", "unsafe", "non_deterministic", "duplicate", "self_comparison", "swallowed_assertion",
                     "no_assertion", "no_target_call", "needs_file", "needs_network"}
PRE = {"python": "import pytest, random, os\n"}     # the pipeline adds missing standard-library imports itself


def _run(case: Case, code: str, tests: str) -> dict[str, bool]:
    from core import sandbox
    module = case.filename.rsplit(".", 1)[0]
    try:
        res, _ = sandbox.run_tests(code, PRE.get(case.language, "") + tests, module_name=module, language=case.language)
    except RuntimeError:          # the whole run timed out
        return {}
    return {r.name: r.ok for r in res}


def check(case: Case, seen: set) -> list[str]:
    errors = []
    key = (case.family, case.implementation)
    if key not in seen:
        seen.add(key)
        ok = _run(case, case.code, case.trusted_tests)
        passed = bool(ok) and all(ok.values())
        if passed != (case.implementation == "correct"):
            errors.append(f"{case.id}: trusted tests {'pass' if passed else 'fail'} on the {case.implementation} code: {ok}")
    label = case.labels[-1]
    if label.seeded in KIND_NEEDS_NO_RUN:
        return errors
    on_ref = _run(case, case.reference, case.tests).get(label.name, False)
    if (label.validity == "valid") != on_ref:
        errors.append(f"{case.id}: labelled {label.validity} but {'passes' if on_ref else 'fails'} on the reference")
    if label.validity == "valid" and case.implementation == "defective":
        on_bad = _run(case, case.code, case.tests).get(label.name, False)
        if on_bad != (label.outcome == "passed"):
            errors.append(f"{case.id}: label {label.outcome} but {'passes' if on_bad else 'fails'} on the defective code")
    return errors


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--language")
    args = ap.parse_args(argv)
    isolate()
    from core import sandbox
    cases = [c for c in load("test_validity") if args.language in (None, c.language)]
    seen: set = set()
    errors, skipped = [], 0
    for c in cases:
        if sandbox.mode_for(c.language) == "off":
            skipped += 1
            continue
        errors += check(c, seen)
    for e in errors:
        print("LABEL PROBLEM", e)
    print(f"{len(cases) - skipped} cases checked, {skipped} skipped (language tools missing), {len(errors)} label problems")
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
