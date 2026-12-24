"""Tests for a pull request: for the functions it adds or changes and that no test uses."""
from __future__ import annotations

from collections.abc import Callable

from core import indexer
from core.auto_fix import TESTS_MESSAGE, AutoFix, Item
from core.change_source import ChangeSet
from core.code_utils import language_of
from core.qa import generator
from core.qa.generator import Generated, Want
from core.suite import SuiteConfig, SuiteError, SuiteResult, open_suite, plan_or_default


def missing(cs: ChangeSet, index: indexer.CodeIndex) -> list[Want]:
    """Functions with added lines and without a test."""
    out = []
    for c in cs.files:
        if c.status == "deleted" or indexer.is_test(c.path):
            continue
        names = set(generator.untested(index, c.path))
        chosen = [f["name"] for f in index.in_file(c.path) if f["name"] in names and any(f["line"] <= n <= f["end"] for n in c.added)]
        if chosen:
            out.append(Want(c.path, tuple(chosen[:generator.MAX_FUNCTIONS])))
    return out[:generator.MAX_FILES]


def for_change(cs: ChangeSet, tests: SuiteConfig, ask: Callable[[str], str], say: Callable[[str], None] = lambda _t: None, allow_local: bool = True) -> tuple[list[Generated], list[str], SuiteResult | None]:
    """(tests, notes, the project's tests with the new ones). `cs.root` is a copy of the pull request; nothing is written into it."""
    if not cs.root:
        raise SuiteError("the files of the pull request are not here")
    index = indexer.refresh(cs.root)
    wanted = missing(cs, index)
    if not wanted:
        return [], ["Every function that was added or changed is used by a test."], None
    with open_suite(cs.root, plan_or_default(cs.root, tests, language_of(wanted[0].path)), allow_local) as suite:
        made = [generator.for_file(cs.root, w, index, suite, ask, say) for w in wanted]
        say("running all tests")
        result = suite.run() if any(g.text for g in made) else None
    return made, [] if result is None or result.ok else [f"The project's tests do not pass together with the new ones: {result.summary}"], result


def as_commit(made: list[Generated], result: SuiteResult | None) -> AutoFix:
    """The new test files as one commit; not when the project's tests fail."""
    good = [g for g in made if g.text]
    ok = bool(good) and result is not None and result.ok
    return AutoFix(items=[Item(g.test_path, 1, f"{len(g.passed)} tests for {', '.join(g.functions)}", "info", "applied") for g in good], files={g.test_path: g.text for g in good},
                   tests=result.summary if result else "", may_push=ok, why_not="" if ok else "the project's tests do not pass together with the new ones", message=TESTS_MESSAGE)
