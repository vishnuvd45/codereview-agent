"""One regression test per problem found in the 132-line benchmark run (see BENCHMARK_BASELINE.md).
Problems not yet addressed are skipped with the phase that will address them, never faked."""
import subprocess

import pytest

from app.config import get_settings
from core import sandbox, supervisor
from core.agents import clean_findings
from core.graph import Options, run_review
from core.llm import Usage
from core.models import (CriticResult, Finding, Plan, RawFinding, SpecialistResult, TestResult, TestSuite)
from core.policy import apply
from core.static import analyze
from core.testcheck import classify, prepare_python
from core.verify import verify

USERS = '''import sqlite3

def setup(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS users (
        id INTEGER PRIMARY KEY,
        username TEXT,
        password TEXT
    )""")

def login(conn, username, password):
    row = conn.execute("SELECT id FROM users WHERE username = ? AND password = ?", (username, password)).fetchone()
    return row is not None

def change_password(conn, username, new_password):
    conn.execute("UPDATE users SET password = ? WHERE username = ?", (new_password, username))
    return conn.execute("SELECT * FROM users WHERE password = 'x'").fetchall()

def find_common(a, b):
    out = []
    for x in a:
        for y in b:
            if x == y:
                out.append(x)
    return out

def unique_names(names):
    seen = []
    for n in names:
        if n not in seen:
            seen.append(n)
    return seen

ADMIN_PASSWORD = "S3cretAdmin!"
'''
LINES = USERS.split("\n")


def ln(fragment):
    return next(i + 1 for i, l in enumerate(LINES) if fragment in l)


def titles(findings):
    return [f.title for f in findings]


# 1. False-positive hardcoded password inside SQL expressions
def test_01_no_hardcoded_password_inside_sql_text():
    found, _ = analyze("users.py", "python", USERS)
    secret_lines = [f.line for f in found if "password" in f.title.lower() and "hardcoded" in f.title.lower()]
    assert secret_lines == [ln("ADMIN_PASSWORD")]  # the real one is still caught


# 2. AI-generated tests with missing imports
def test_02_missing_stdlib_imports_are_added():
    tests, problems = prepare_python("def area(r):\n    return 3.14159 * r * r\n",
                                     "def test_area():\n    assert math.isclose(area(1), 3.14159)\n")
    assert tests.startswith("import math\n") and problems == []
    _, problems = prepare_python("def f():\n    return 1\n", "def test_x():\n    assert g() == 1\n")
    assert problems and "'g'" in problems[0]


# 3 + 4. Incorrect assertions / test failures misclassified as source bugs
def test_03_04_failures_are_classified_not_assumed_bugs():
    code = "def withdraw(b, a):\n    if a < 0:\n        raise ValueError('negative')\n    return b - a\n\ndef avg(x):\n    return sum(x) / len(x)\n"
    results = [
        TestResult(name="t_raise", ok=False, error="ValueError: negative (target.py line 3)"),
        TestResult(name="t_crash", ok=False, error="ZeroDivisionError: division by zero (target.py line 7)"),
        TestResult(name="t_badcall", ok=False, error="TypeError: withdraw() missing 1 required positional argument: 'a'"),
        TestResult(name="t_assert", ok=False, error="AssertionError: expected 5"),
        TestResult(name="t_dep", ok=False, error="ModuleNotFoundError: No module named 'requests'"),
        TestResult(name="t_ok", ok=True),
    ]
    classify(results, code)
    assert [r.outcome for r in results] == ["invalid_test", "source_bug", "invalid_test", "inconclusive",
                                            "dependency", "passed"]


# 5. Exit code 0 despite failed tests
def test_05_failed_tests_give_nonzero_exit_code():
    report = sandbox.run_tests_report("def f():\n    return 1\n", "def test_f():\n    assert f() == 2\n")
    assert report.exit_code == 1
    report = sandbox.run_tests_report("def f():\n    return 1\n", "def test_f():\n    assert f() == 1\n")
    assert report.exit_code == 0


# 6. Incorrect severity classification
def test_06_severity_policy_clamps_model_output():
    code = "import os\n\ndef q(c, n):\n    return c.execute(f\"SELECT * FROM t WHERE n = '{n}'\")\n"
    f1 = Finding(agent="Security", line=4, end_line=4, severity="low", title="SQL injection", message="f-string in SQL")
    f2 = Finding(agent="Bug hunter", line=1, end_line=1, severity="high", title="Unused import 'os'", message="unused")
    verified, _ = verify([f1, f2], code)
    out = {f.title: f for f in apply(verified, "q.py", code)}
    assert out["SQL injection"].severity == "high" and out["SQL injection"].cwe == "CWE-89"
    assert out["SQL injection"].status == "supported" and out["SQL injection"].confidence == "medium"
    assert out["Unused import 'os'"].severity == "low"


# 7. Valid findings removed by the critic
class DroppingCritic:
    def __init__(self, role):
        self.model, self.usage = f"sim-{role}", Usage()

    def generate(self, prompt, schema):
        if schema is Plan:
            return Plan(purpose="p")
        if schema is SpecialistResult:
            if "Security in a multi" in prompt:
                return SpecialistResult(findings=[RawFinding(quote="return c.execute(f\"SELECT * FROM t WHERE n = '{n}'\")",
                                                             line=9, end_line=9, severity="high", title="SQL injection",
                                                             message="n is placed into the SQL text")])
            return SpecialistResult()
        if schema is TestSuite:
            return TestSuite(tests="")
        if schema is CriticResult:
            return CriticResult(risk="low", summary="Looks fine.", kept=[], removed=[])
        raise AssertionError(schema)


def test_07_critic_cannot_drop_a_finding_the_code_supports():
    code = "import sqlite3\n\n\ndef q(c, n):\n    return c.execute(f\"SELECT * FROM t WHERE n = '{n}'\")\n"
    review = run_review("q.py", code, client=DroppingCritic, options=Options(mode="standard", use_tests=False))
    sql = [f for f in review.findings if f.category == "sql"]
    assert sql and sql[0].line == 5  # restored, and its line anchored from the quote (model said 9)
    assert review.counts["restored"] >= 0 and review.risk in ("high", "critical")


# 8. Quadratic time complexity not detected
def test_08_quadratic_loops_detected():
    found, _ = analyze("users.py", "python", USERS)
    quad = [f for f in found if f.title.startswith("Quadratic")]
    assert {f.line for f in quad} == {ln("for x in a:"), ln("if n not in seen:")}


# 9. Missing database uniqueness constraints
def test_09_missing_unique_constraint_detected():
    found, _ = analyze("users.py", "python", USERS)
    assert "No UNIQUE constraint on 'users.username'" in titles(found)
    assert not any("users.password" in t for t in titles(found))  # passwords are not identity columns


# 10. Inaccurate line numbers
def test_10_line_numbers_anchored_to_quoted_code():
    raw = [RawFinding(quote="return seen", line=3, end_line=3, severity="low", title="t", message="m"),
           RawFinding(quote="this code does not exist anywhere", line=5, end_line=5, severity="high",
                      title="Invented", message="m")]
    out = clean_findings(raw, USERS, agent="Bug hunter")
    assert out[1].line == ln("return seen") or out[0].line == ln("return seen")
    kept, removed = verify(out, USERS)
    assert [f.title for f in kept] == ["t"] and "not in the file" in removed[0].reason


# 11. Inconsistent finding counts -> tests/test_quality.py::test_counts_are_consistent


# 12 + 13. Excessive inference time and tokens: only the agents a file needs are called
def test_12_13_supervisor_skips_unneeded_agents():
    simple = "def add(a, b):\n    return a + b\n"
    std = supervisor.plan(simple, "python", "standard")
    assert "security" not in std.agents and "performance" not in std.agents and "planner" not in std.agents
    fast = supervisor.plan(USERS, "python", "fast")
    assert fast.agents == ["bug"] and fast.model_calls == 1
    deep = supervisor.plan(simple, "python", "deep")
    assert {"security", "performance", "planner", "critic"} <= set(deep.agents)


# 14. Insufficient sandbox isolation
def test_14_no_silent_fallback_to_host_execution(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(sandbox, "get_settings", lambda: s.__class__(**{**s.__dict__, "sandbox_mode": "docker"}))
    monkeypatch.setattr(sandbox, "docker_available", lambda: False)
    assert sandbox.mode_for("python") == "off"
    assert "never run directly on this machine" in sandbox.why_off("python")


def test_14_docker_container_is_hardened(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(sandbox, "get_settings", lambda: s.__class__(**{**s.__dict__, "sandbox_mode": "docker"}))
    monkeypatch.setattr(sandbox, "docker_available", lambda: True)
    seen = {}

    def fake_run(cmd, **kw):
        seen["cmd"] = cmd
        return subprocess.CompletedProcess(cmd, 0, stdout='__CRA_RESULTS__[{"name": "test_a", "ok": true}]', stderr="")
    monkeypatch.setattr(sandbox.subprocess, "run", fake_run)
    sandbox.run_tests_report("x = 1\n", "def test_a():\n    pass\n")
    cmd = " ".join(seen["cmd"])
    for flag in ("--network none", "--read-only", "--cap-drop ALL", "--security-opt no-new-privileges",
                 "--user 65534:65534", "--pids-limit", "--memory 512m", "--cpus 1"):
        assert flag in cmd
    assert "/var/run/docker.sock" not in cmd


@pytest.mark.skip(reason="planned: Phase 3 (repository intelligence with symbol index and call graph)")
def test_15_validated_repository_level_reasoning():
    pass


# 16. Automatic fix verification: patch in an isolated copy, re-run tests + static analysis, feed failures back
AVG = "def average(xs):\n    return sum(xs) / len(xs)\n\n\ndef total(xs):\n    return sum(xs)\n"
AVG_TESTS = ("def test_average_empty():\n    assert average([]) == 0.0, 'empty list gives 0.0'\n\n"
             "def test_average():\n    assert average([2, 4]) == 3\n\n"
             "def test_total():\n    assert total([1, 2]) == 3\n")


class FixingRun:
    """Reviewer suggests a fix that breaks a passing test; the fix agent's first try adds eval (new bandit finding);
    its second try is correct. The loop must reject the first two with evidence and verify the third."""
    prompts: list = []

    def __init__(self, role):
        self.model, self.usage, self.role = f"sim-{role}", Usage(), role

    def generate(self, prompt, schema):
        from core.models import FixSuggestion
        quote = "return sum(xs) / len(xs)"
        if schema is SpecialistResult:
            if "Bug hunter" in prompt:
                return SpecialistResult(findings=[RawFinding(quote=quote, line=2, end_line=2, severity="medium",
                                                             title="Crash on empty list", message="len(xs) is 0",
                                                             fix="    return 0.0")])
            return SpecialistResult()
        if schema is TestSuite:
            return TestSuite(tests=AVG_TESTS)
        if schema is CriticResult:
            from core.models import CriticFinding
            return CriticResult(risk="medium", summary="crash", kept=[CriticFinding(
                agent="Bug hunter", quote=quote, line=2, end_line=2, severity="medium", title="Crash on empty list",
                message="len(xs) is 0", fix="    return 0.0")])
        if schema is FixSuggestion:
            FixingRun.prompts.append(prompt)
            if len(FixingRun.prompts) == 1:
                return FixSuggestion(replacement="    return eval('sum(xs) / len(xs)') if xs else 0.0",
                                     explanation="guard empty input", regression_risk="low")
            return FixSuggestion(replacement="return sum(xs) / len(xs) if xs else 0.0",  # indentation dropped
                                 explanation="Return 0.0 for an empty list instead of dividing by zero.",
                                 regression_risk="low")
        raise AssertionError(schema)


def test_16_automatic_fix_verification(tmp_path):
    FixingRun.prompts = []
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "stats.py").write_text(AVG)
    review = run_review("stats.py", AVG, repo_dir=str(repo), client=FixingRun, options=Options(mode="standard"))
    assert len(review.fixes) == 1
    fx = review.fixes[0]
    assert [c.verdict for c in fx.checks] == ["failed", "failed", "verified"] and fx.iterations == 3
    first, second, third = fx.checks
    assert first.source == "reviewer" and first.broken_tests == ["test_average"]       # behaviour regression caught
    assert second.source == "fix agent" and any("eval" in n.lower() for n in second.new_findings)  # new vuln caught
    assert "test_average" in FixingRun.prompts[0] and "eval" in FixingRun.prompts[1]  # evidence fed back
    assert third.fixed_tests == ["test_average_empty"] and not third.broken_tests and not third.new_findings
    assert fx.status == "verified" and "test_average_empty" in fx.verified_by
    assert fx.replacement == "    return sum(xs) / len(xs) if xs else 0.0"         # indentation restored
    assert "-    return sum(xs) / len(xs)\n+    return sum(xs) / len(xs) if xs else 0.0" in fx.diff
    assert fx.approval == "pending"
    assert (repo / "stats.py").read_text() == AVG  # the user's files are never modified
