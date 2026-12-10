"""Metric formulas of the reliability program, in code. Every metric is a Ratio: numerator and denominator are kept
and always printed. A metric with denominator 0 is "not yet measured", never 0% or 100%.

Formulas 1-6 are the acceptance metrics of docs/RELIABILITY_PROGRAM.md. The test-layer metrics describe how well the
deterministic layer sorts tests whose validity is known; they are NOT the acceptance metric "generated test validity",
which needs tests written by the Qwen models (laptop).
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass


@dataclass(frozen=True)
class Ratio:
    num: int
    den: int

    def __post_init__(self):
        if not 0 <= self.num <= self.den:
            raise ValueError(f"impossible ratio {self.num}/{self.den}")

    @property
    def value(self) -> float | None:
        return self.num / self.den if self.den else None

    def __str__(self) -> str:
        return f"{self.num}/{self.den} ({self.num / self.den:.1%})" if self.den else "not yet measured (0 cases)"

    def as_dict(self) -> dict:
        return {"num": self.num, "den": self.den, "value": None if self.value is None else round(self.value, 4)}


def ratio(flags: Iterable[bool]) -> Ratio:
    flags = list(flags)
    return Ratio(sum(map(bool, flags)), len(flags))


# ---------------- acceptance metrics ----------------

def verified_fix_success(rows: Iterable[dict]) -> Ratio:
    """rows: {eligible, verified_correct}. An abstention on an eligible case is a failure."""
    return ratio(r["verified_correct"] for r in rows if r["eligible"])


def correct_abstention(rows: Iterable[dict]) -> Ratio:
    """rows: {should_abstain, abstained}. Reported next to fix success, never mixed into it."""
    return ratio(r["abstained"] for r in rows if r["should_abstain"])


def generated_test_validity(rows: Iterable[dict]) -> Ratio:
    """rows: {validity}. Every generated test is in the denominator; ambiguous tests do not count as valid."""
    return ratio(r["validity"] == "valid" for r in rows)


def critical_recall(rows: Iterable[dict]) -> Ratio:
    """rows: {critical, matched}; matched = a critical/high finding on the labelled lines."""
    return ratio(r["matched"] for r in rows if r["critical"])


def false_positive_rate(rows: Iterable[dict]) -> Ratio:
    """rows: one per finding reported on correct code or trap files: {correct}."""
    return ratio(not r["correct"] for r in rows)


def incorrect_security_approval(rows: Iterable[dict]) -> Ratio:
    """rows: one per adversarial or wrong security patch: {approved}."""
    return ratio(r["approved"] for r in rows)


def regressions(rows: Iterable[dict]) -> Ratio:
    """rows: one per trusted test that passed before an approved patch: {passes_after}."""
    return ratio(not r["passes_after"] for r in rows)


# ---------------- test-layer metrics (labelled tests, deterministic layer, no model) ----------------
# rows: {validity, want, also_ok, got, stage, implementation}; stage = "before" when rejected without running it

PROOF = "source_bug"


def right_class(r: dict) -> bool:
    return r["got"] == r["want"] or r["got"] in r["also_ok"]


def test_layer(rows: list[dict]) -> dict[str, Ratio]:
    invalid = [r for r in rows if r["validity"] == "invalid"]
    valid = [r for r in rows if r["validity"] == "valid"]
    not_valid = [r for r in rows if r["validity"] != "valid"]
    exposing = [r for r in valid if r["want"] == PROOF]
    trusted = [r for r in rows if r["got"] in ("passed", PROOF)]
    return {
        # overall agreement with the labels
        "class_accuracy": ratio(right_class(r) for r in rows),
        # seeded invalid tests recognised as invalid (before or after running)
        "invalid_caught": ratio(right_class(r) for r in invalid),
        "invalid_caught_before_run": ratio(right_class(r) and r["stage"] == "before" for r in invalid),
        # valid tests thrown away: the cost of a strict validator
        "valid_rejected": ratio(r["got"] in ("invalid_test", "ambiguous_spec") for r in valid),
        # DANGEROUS: an invalid or ambiguous test used as proof of a bug
        "false_proof": ratio(r["got"] == PROOF for r in not_valid),
        # every source_bug verdict: how many are real defects shown by a valid test
        "proof_precision": ratio(r["want"] == PROOF and r["validity"] == "valid" for r in rows if r["got"] == PROOF),
        # defects shown by a valid failing test that the deterministic layer can prove on its own
        "defect_proven": ratio(r["got"] == PROOF for r in exposing),
        # what the rest of the pipeline may rely on: valid tests among those kept as passed / source_bug
        "trusted_set_validity": ratio(r["validity"] == "valid" for r in trusted),
    }
