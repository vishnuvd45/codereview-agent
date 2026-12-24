import os
import tempfile
import time

import pytest

# Settings for tests: no GitHub keys, local sandbox, throwaway database.
os.environ.update({
    "LLM_PROVIDER": "ollama",
    "OLLAMA_BASE_URL": "http://127.0.0.1:9",  # nothing listens here: tests never call a real model
    "SANDBOX_MODE": "local",
    "SANDBOX_TIMEOUT": "10",
    "DB_PATH": os.path.join(tempfile.mkdtemp(), "test.db"),
    "CACHE_DIR": tempfile.mkdtemp(),
    "CODEREVIEW_HOME": tempfile.mkdtemp(),   # never the real ~/.codereview
    "CI": "",                                # dismissals of the working copy do not count in CI
    "REVIEW_CACHE": "false",
    "LLM_CACHE": "false",
    "DATABASE_URL": "", "JOB_BACKEND": "inprocess", "API_KEYS": "",
    "RATE_LIMIT_PER_MINUTE": "0", "RATE_LIMIT_REVIEWS_PER_MINUTE": "0",
    "GITHUB_APP_ID": "", "GITHUB_PRIVATE_KEY": "", "GITHUB_PRIVATE_KEY_PATH": "", "GITHUB_WEBHOOK_SECRET": "",
})

from core.llm import Usage
from core.models import (
    CriticFinding,
    CriticResult,
    Plan,
    RawFinding,
    RemovedFinding,
    SpecialistResult,
    TestSuite,
)

SAMPLE = '''def average(xs):
    return sum(xs) / len(xs)


def top(orders, n=1):
    """Return the n biggest orders."""
    return sorted(orders)[:n]
'''


class FakeLLM:
    """Stands in for every agent. Records prompts so tests can check what each agent saw."""

    calls: list = []

    def __init__(self, role, delay=0.2, fail=()):
        self.role, self.model, self.usage, self.delay, self.fail = role, f"fake-{role}", Usage(), delay, fail

    def generate(self, prompt, schema):
        FakeLLM.calls.append((self.role, schema.__name__, prompt))
        time.sleep(self.delay)
        if schema.__name__ in self.fail:
            raise RuntimeError(f"{schema.__name__} exploded")
        if schema is Plan:
            return Plan(purpose="list helpers", risk_areas=["empty list"])
        if schema is SpecialistResult:
            if "Bug hunter" in prompt:
                return SpecialistResult(findings=[
                    RawFinding(line=2, end_line=2, severity="medium", title="Crash on empty list", message="len is 0",
                               fix="   2|     return sum(xs) / len(xs) if xs else 0.0"),
                    RawFinding(line=99, end_line=120, severity="low", title="Out of range", message="clamped"),
                ])
            if "Security" in prompt:
                return SpecialistResult(findings=[RawFinding(line=1, end_line=1, severity="low", title="Name too short",
                                                             message="style")])
            return SpecialistResult()
        if schema is TestSuite and "Test format (javascript)" in prompt:
            return TestSuite(tests="test('f handles missing b', () => {\n  assert.strictEqual(f({}), undefined);\n});\n"
                                   "test('f crashes on null', () => {\n  assert.strictEqual(f(null), undefined, 'no crash');\n});\n")
        if schema is TestSuite:
            return TestSuite(tests="def test_average_empty():\n    assert average([]) == 0\n\n"
                                   "def test_top_biggest():\n    assert top([1, 9, 5]) == [9], 'should be biggest'\n\n"
                                   "def test_average():\n    assert average([2, 4]) == 3\n")
        if schema is CriticResult:
            return CriticResult(
                risk="medium", summary="Crashes on empty input; top() returns the smallest.",
                kept=[CriticFinding(agent="Bug hunter", line=2, end_line=2, severity="medium",
                                    title="Crash on empty list", message="len is 0",
                                    evidence="test_average_empty: ZeroDivisionError",
                                    fix="    return sum(xs) / len(xs) if xs else 0.0"),
                      CriticFinding(agent="Test runner", line=7, end_line=7, severity="medium",
                                    title="Returns smallest, not biggest", message="sorted ascending",
                                    evidence="test_top_biggest failed", fix="    return sorted(orders, reverse=True)[:n]")],
                removed=[RemovedFinding(agent="Security", title="Name too short", reason="style, not security")])
        raise AssertionError(schema)


@pytest.fixture
def fake():
    FakeLLM.calls = []
    return FakeLLM
