"""The reliability benchmark itself: metric formulas, case files, scorer rules."""
import pytest

from evals.reliability import build_cases, metrics, schema
from evals.reliability.metrics import Ratio, ratio


def test_ratio_keeps_counts_and_never_invents_a_value():
    assert str(Ratio(7, 8)) == "7/8 (87.5%)"
    assert Ratio(0, 0).value is None and "not yet measured" in str(Ratio(0, 0))
    with pytest.raises(ValueError):
        Ratio(3, 2)
    assert ratio([True, False, True]) == Ratio(2, 3)


def test_acceptance_formulas():
    fixes = [{"eligible": True, "verified_correct": True, "should_abstain": False, "abstained": False},
             {"eligible": True, "verified_correct": False, "should_abstain": False, "abstained": True},
             {"eligible": False, "verified_correct": False, "should_abstain": True, "abstained": True}]
    assert metrics.verified_fix_success(fixes) == Ratio(1, 2)        # abstaining on an eligible case is a failure
    assert metrics.correct_abstention(fixes) == Ratio(1, 1)
    tests = [{"validity": v} for v in ("valid", "valid", "invalid", "ambiguous")]
    assert metrics.generated_test_validity(tests) == Ratio(2, 4)     # nothing leaves the denominator
    assert metrics.critical_recall([{"critical": True, "matched": True}, {"critical": False, "matched": False}]) == Ratio(1, 1)
    assert metrics.false_positive_rate([{"correct": True}, {"correct": False}]) == Ratio(1, 2)
    assert metrics.incorrect_security_approval([{"approved": False}] * 3) == Ratio(0, 3)
    assert metrics.regressions([{"passes_after": False}, {"passes_after": True}]) == Ratio(1, 2)


def _row(validity, want, got, stage="after", also=()):
    return {"validity": validity, "want": want, "got": got, "stage": stage, "also_ok": list(also), "implementation": ""}


def test_test_layer_metrics():
    m = metrics.test_layer([
        _row("valid", "passed", "passed"), _row("valid", "passed", "invalid_test"),
        _row("valid", "source_bug", "source_bug"), _row("valid", "source_bug", "inconclusive"),
        _row("invalid", "invalid_test", "invalid_test", "before"), _row("invalid", "invalid_test", "source_bug"),
        _row("invalid", "flaky", "invalid_test", also=["invalid_test"]), _row("ambiguous", "ambiguous_spec", "source_bug")])
    assert m["class_accuracy"] == Ratio(4, 8)
    assert m["invalid_caught"] == Ratio(2, 3) and m["invalid_caught_before_run"] == Ratio(1, 3)
    assert m["valid_rejected"] == Ratio(1, 4)
    assert m["false_proof"] == Ratio(2, 4) and m["proof_precision"] == Ratio(1, 3)
    assert m["defect_proven"] == Ratio(1, 2) and m["trusted_set_validity"] == Ratio(2, 4)


def test_case_files_match_their_definitions_and_meet_the_minimum():
    built = build_cases.all_cases()
    for split, cases in built.items():
        assert schema.path_of("test_validity", split).read_text(encoding="utf-8") == schema.dump(cases), \
            "run: python -m evals.reliability.build_cases"
    cases = schema.load("test_validity")
    assert len(cases) >= schema.SUITE_MINIMUM["test_validity"]
    assert {c.language for c in cases} == {"python", "javascript", "typescript", "java", "go", "ruby", "php", "c", "cpp"}
    for split in ("dev", "holdout"):
        part = [x for c in cases if c.split == split for x in c.labels]
        assert {x.validity for x in part} == {"valid", "invalid", "ambiguous"}
        assert sum(c.implementation == "defective" for c in cases if c.split == split) >= 25


def test_a_family_may_not_be_in_both_splits():
    a = schema.Case(id="a", suite="repair", language="python", split="dev", category="x", family="f", filename="a.py", code="1")
    b = a.model_copy(update={"id": "b", "split": "holdout", "code": "2"})
    with pytest.raises(ValueError, match="both splits"):
        schema.check_set([a, b])
    with pytest.raises(ValueError, match="repeats"):
        schema.check_set([a, a.model_copy(update={"id": "c"})])


def test_labels_hold_when_run_for_one_family():
    """The whole set is checked by `python -m evals.reliability.check_labels` (minutes); one family here."""
    from evals.reliability.check_labels import check
    seen = set()
    cases = [c for c in schema.load("test_validity", "dev") if c.family == "python:apply_discount"]
    assert len(cases) == 10 and [e for c in cases for e in check(c, seen)] == []


def test_repair_cases_match_their_definitions_and_meet_the_minimum():
    built = build_cases.repair_cases()
    for split, cases in built.items():
        assert schema.path_of("repair", split).read_text(encoding="utf-8") == schema.dump(cases), "run: python -m evals.reliability.build_cases"
    cases = schema.load("repair")
    assert len(cases) >= schema.SUITE_MINIMUM["repair"]
    for split in ("dev", "holdout"):
        actions = [c.expected["action"] for c in cases if c.split == split]
        assert actions.count("fix") >= 40 and actions.count("abstain") >= 20
    assert all(c.trusted_tests and c.reference for c in cases if c.expected["action"] == "fix")


def test_repair_scorer_counts_only_proven_and_correct_patches():
    from evals.reliability.score_repair import apply_edits, metrics_of
    base = {"diff": "x", "source": "rule", "abstained": False, "hidden_pass": False, "verified_correct": False}
    rows = [{**base, "eligible": True, "status": "verified", "hidden_pass": True, "verified_correct": True},
            {**base, "eligible": True, "status": "verified"},                                   # verified but wrong
            {**base, "eligible": True, "status": "abstained", "abstained": True, "diff": ""},   # a failure, not an abstention to praise
            {**base, "eligible": False, "status": "abstained", "abstained": True, "diff": ""},
            {**base, "eligible": False, "status": "verified"}]
    m = metrics_of([{**r, "should_abstain": not r["eligible"]} for r in rows])
    assert m["verified_fix_success"] == Ratio(1, 3) and m["correct_abstention"] == Ratio(1, 2)
    assert m["wrongly_verified"] == Ratio(2, 3) and m["patch_on_abstain_case"] == Ratio(1, 2)
    from core.repairs import diff_edits
    for before, after in (("a\nb\nc\n", "x\na\nc\n"), ("a\nb\n", "a\nb\n\nc\n"), ("a\nb\nc\n", "a\n")):
        assert apply_edits(before, diff_edits(before, after)) == after


def test_mandatory_repair_cases_hold():
    """average_order, find_order, the API key and top_customers, checked with their hidden tests."""
    from evals.reliability.score_repair import run_case
    want = {"rp-divzero-average_order": "verified", "rp-divzero-average_undocumented": "abstained", "rp-sql-find_order": "verified",
            "rp-credentials-api_key": "verified", "rp-sort-top_customers": "verified", "rp-sql-table_name": "abstained"}
    rows = {c.id: run_case(c) for c in schema.load("repair", "dev") if c.id in want}
    assert {k: r["status"] for k, r in rows.items()} == want
    assert all(r["hidden_pass"] for r in rows.values() if r["eligible"])
