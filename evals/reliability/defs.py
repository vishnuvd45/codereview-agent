"""Small vocabulary for writing test-validity families (see families_dev.py, families_holdout.py).

A family is one documented function or class: the correct code, one defective variant (old text -> new text), trusted
tests, and entries. Each entry is ONE generated-style test run against ONE implementation, with its label.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from evals.reliability.schema import Case, TestLabel

NAME = {
    "python": r"^\s*def\s+(test_\w+)", "javascript": r"^test\(\s*[\"'](.+?)[\"']\s*,", "typescript": r"^test\(\s*[\"'](.+?)[\"']\s*,",
    "java": r"static\s+void\s+(test\w+)", "go": r"^func\s+(Test\w+)", "ruby": r"^test\s+[\"'](.+?)[\"']\s+do",
    "php": r"^test\(\s*[\"'](.+?)[\"']\s*,", "c": r"^TEST\(\s*(\w+)", "cpp": r"^TEST\(\s*(\w+)",
}


@dataclass
class Entry:
    impl: str                 # correct | defective
    validity: str
    outcome: str
    kind: str
    tests: str
    also_ok: list[str] = field(default_factory=list)


def V(tests):                                   # valid, passes on the correct code
    return Entry("correct", "valid", "passed", "valid", tests)


def P(tests):                                   # valid, passes although the code is defective (defect not exercised)
    return Entry("defective", "valid", "passed", "valid", tests)


def X(tests, outcome="source_bug"):             # valid, exposes the defect
    return Entry("defective", "valid", outcome, "exposes_defect", tests)


def N(kind, tests, impl="correct", also=()):    # invalid: contradicts the documentation, or is broken as a test
    return Entry(impl, "invalid", "invalid_test", kind, tests, list(also))


def A(tests, impl="correct"):                   # the documentation does not decide it
    return Entry(impl, "ambiguous", "ambiguous_spec", "undocumented", tests)


def E(outcome, kind, tests, validity="valid", also=(), impl="correct"):   # environment / timeout / flaky
    return Entry(impl, validity, outcome, kind, tests, list(also))


@dataclass
class Family:
    name: str
    filename: str
    code: str
    defect: tuple[str, str]
    trusted: str
    entries: list[Entry]
    language: str = "python"


def build(families: list[Family], split: str) -> list[Case]:
    out = []
    for f in families:
        old, new = f.defect
        if f.code.count(old) != 1:
            raise ValueError(f"{f.name}: the defect text must occur exactly once")
        bad = f.code.replace(old, new)
        for n, e in enumerate(f.entries, start=1):
            names = re.findall(NAME[f.language], e.tests, re.M)
            if not names:
                raise ValueError(f"{f.name} #{n}: no test name found")
            # with several tests in one entry the label belongs to the LAST one; the earlier ones are its valid context
            labels = [TestLabel(name=x, validity="valid", outcome="passed") for x in names[:-1]]
            labels.append(TestLabel(name=names[-1], validity=e.validity, outcome=e.outcome, also_ok=e.also_ok,
                                    seeded="" if e.validity == "valid" else e.kind))
            out.append(Case(id=f"tv-{f.language}-{f.name}-{n:02d}", suite="test_validity", language=f.language,
                            split=split, category=e.kind, family=f"{f.language}:{f.name}", filename=f.filename,
                            code=f.code if e.impl == "correct" else bad, implementation=e.impl, reference=f.code,
                            tests=e.tests.strip("\n") + "\n", labels=labels, trusted_tests=f.trusted.strip("\n") + "\n"))
    return out
