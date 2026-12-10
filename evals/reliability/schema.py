"""Case schema of the reliability benchmarks. One JSON object per line in cases/<suite>/<split>.jsonl.

Every case carries a `reference` (the correct implementation) and `trusted_tests` (hidden tests written for the
benchmark, never shown to the pipeline). They make the labels checkable by machine instead of by opinion:
trusted tests must pass on the reference and fail on a defective implementation (see check_labels.py).
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, model_validator

HERE = Path(__file__).resolve().parent
CASES = HERE / "cases"

Split = Literal["dev", "holdout"]
Suite = Literal["test_validity", "repair", "detection", "clean_code", "bad_patches"]
SUITE_MINIMUM: dict[str, int] = {"test_validity": 200, "repair": 100, "detection": 100, "clean_code": 100,
                                 "bad_patches": 50}
# the eight failure classes of the program (core/testcheck.failure_class maps finer outcomes onto them)
FailureClass = Literal["passed", "source_bug", "invalid_test", "ambiguous_spec", "environment", "timeout", "flaky",
                       "inconclusive"]


class TestLabel(BaseModel):
    """Ground truth for one test of a case."""
    __test__ = False
    name: str
    # valid: the expectation follows from the documented behaviour | invalid: it contradicts it, or the test is broken |
    # ambiguous: the documentation does not say (never counted as valid)
    validity: Literal["valid", "invalid", "ambiguous"]
    outcome: FailureClass                                        # the one right class
    also_ok: list[FailureClass] = Field(default_factory=list)    # fixed with the label, before any result was seen
    seeded: str = ""                                             # kind of seeded mistake, for the per-kind table
    reason: str = ""


class Case(BaseModel):
    id: str
    suite: Suite
    language: str
    split: Split
    category: str
    family: str = ""                        # cases built on the same function share a family; a family has ONE split
    filename: str
    code: str                               # what the pipeline sees
    implementation: Literal["correct", "defective", "not_applicable"] = "not_applicable"
    reference: str = ""                     # correct implementation (hidden from the pipeline)
    tests: str = ""                         # generated-style tests to judge (test_validity)
    labels: list[TestLabel] = Field(default_factory=list)
    expected: dict = Field(default_factory=dict)  # other suites: findings, allowed verdicts, abstain, ...
    trusted_tests: str = ""                 # hidden tests (hidden from the pipeline)

    @model_validator(mode="after")
    def _complete(self):
        if self.suite == "test_validity" and not (self.labels and self.tests and self.reference and self.trusted_tests):
            raise ValueError(f"{self.id}: a test_validity case needs tests, labels, reference and trusted_tests")
        return self


def path_of(suite: str, split: str) -> Path:
    return CASES / suite / f"{split}.jsonl"


def load(suite: str, split: str = "all") -> list[Case]:
    out: list[Case] = []
    for sp in ("dev", "holdout") if split == "all" else (split,):
        p = path_of(suite, sp)
        if p.exists():
            out += [Case.model_validate_json(line) for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]
    check_set(out)
    return out


def check_set(cases: list[Case]) -> None:
    """Ids are unique, no two cases are the same, and no family (same function) is in both splits."""
    ids, bodies, split_of = set(), set(), {}
    for c in cases:
        body = (c.language, c.code, c.tests, json.dumps(c.expected, sort_keys=True))
        if c.id in ids:
            raise ValueError(f"duplicate case id {c.id}")
        if body in bodies:
            raise ValueError(f"{c.id} repeats another case")
        if c.family and split_of.setdefault((c.suite, c.family), c.split) != c.split:
            raise ValueError(f"family {c.family} is in both splits")
        ids.add(c.id)
        bodies.add(body)


def dump(cases: list[Case]) -> str:
    return "".join(json.dumps(c.model_dump(exclude_defaults=True), ensure_ascii=False) + "\n" for c in cases)
