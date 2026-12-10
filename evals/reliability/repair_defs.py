"""Vocabulary of the automated-repair benchmark (see repair_dev.py, repair_holdout.py).

A case is ONE finding on ONE file. Labels are written from the file's documentation, never from what a repair produces.

- `fix(...)`: eligible. The finding is proven and the correct behaviour is known (signature, documentation or a security
  rule). `reference` is a correct version; `hidden` are tests the pipeline never sees: they must pass on the reference
  and at least one must fail on the code as it is.
- `abstain(...)`: the pipeline must leave the code alone and say why (unproven finding, undocumented behaviour, or a
  context in which the standard repair would be wrong or unsafe).

Hidden tests are plain Python test functions (or the format of the case's language). Every name of the file is in
scope. They run in a folder that contains the code under test as `target.py`, so `SRC()` (the file's text) may be used
to check things that behaviour cannot show. Environment variables listed in `env` are set for the run.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from evals.reliability.schema import Case

PATTERNS = ("sql", "divzero", "sort", "unused_import", "credentials", "boundary", "resource", "other", "gate")
SRC = 'def SRC():\n    with open("target.py", encoding="utf-8") as f:\n        return f.read()\n\n\n'


@dataclass
class Repair:
    name: str                        # unique; also the family, so a function is in one split only
    pattern: str                     # one of PATTERNS
    code: str
    at: str                          # text of the line the finding points at (must occur once)
    title: str
    action: str                      # fix | abstain
    why: str                         # fix: where the correct behaviour is documented; abstain: the reason
    reference: str = ""
    hidden: str = ""
    tests: str = ""                  # tests the pipeline may see (as if written by the test writer)
    message: str = ""
    status: str = "confirmed"        # status of the finding when it reaches the fix agent
    severity: str = "medium"
    agent: str = "Bug hunter"
    filename: str = "app.py"
    language: str = "python"
    env: dict[str, str] = field(default_factory=dict)


def fix(name, pattern, code, at, title, why, reference, hidden, **kw) -> Repair:
    return Repair(name, pattern, code, at, title, "fix", why, reference, hidden, **kw)


def abstain(name, pattern, code, at, title, why, **kw) -> Repair:
    return Repair(name, pattern, code, at, title, "abstain", why, **kw)


def build(items: list[Repair], split: str) -> list[Case]:
    out = []
    for r in items:
        code = r.code.strip("\n") + "\n"
        hits = [i for i, line in enumerate(code.split("\n"), 1) if r.at in line]
        if len(hits) != 1:
            raise ValueError(f"{r.name}: the finding text occurs on {len(hits)} lines, not 1")
        if r.pattern not in PATTERNS:
            raise ValueError(f"{r.name}: unknown pattern {r.pattern}")
        if r.action == "fix" and not (r.reference and r.hidden):
            raise ValueError(f"{r.name}: a fix case needs a reference and hidden tests")
        hidden = r.hidden.strip("\n") + "\n" if r.hidden else ""
        out.append(Case(
            id=f"rp-{r.pattern}-{r.name}", suite="repair", language=r.language, split=split, category=r.pattern,
            family=f"repair:{r.name}", filename=r.filename, code=code, implementation="defective" if r.action == "fix" else "not_applicable",
            reference=r.reference.strip("\n") + "\n" if r.reference else "", tests=r.tests.strip("\n") + "\n" if r.tests else "",
            expected={"action": r.action, "why": r.why, "env": r.env,
                      "finding": {"line": hits[0], "title": r.title, "message": r.message or r.title, "status": r.status,
                                  "severity": r.severity, "agent": r.agent}},
            trusted_tests=(SRC if "SRC()" in hidden and r.language == "python" else "") + hidden))
    return out
