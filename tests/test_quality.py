"""Quality guarantees from the first real runs: static facts, no hallucinations, tests that really run."""
import json
from pathlib import Path

from core.graph import run_review
from core.llm import Usage
from core.models import (
    CriticFinding,
    CriticResult,
    Finding,
    Plan,
    RawFinding,
    RemovedFinding,
    SpecialistResult,
    TestSuite,
)
from core.sandbox import run_tests_report
from core.static import analyze
from core.testcheck import Verdict, Verdicts
from core.verify import protect, verify
from evals.run_evals import score_case

ROOT = Path(__file__).resolve().parent.parent
CASE = json.loads((ROOT / "evals" / "dataset" / "bank_service.json").read_text())
CODE = CASE["code"]
LINES = CODE.split("\n")
BANK_TESTS = (Path(__file__).parent / "bank_service_tests.py").read_text()


def ln(fragment):
    return next(i + 1 for i, l in enumerate(LINES) if fragment in l)


def test_static_analysis_finds_all_target_issues():
    findings, used = analyze("bank_service.py", "python", CODE)
    assert {"ruff", "bandit", "rules"} <= set(used)
    score = score_case(CASE, [f.model_dump() for f in findings])
    assert score["found"] == 10 and score["hallucinations"] == 0, score["missed"]


def test_verifier_rejects_the_two_reported_false_positives():
    fp1 = Finding(agent="Security", line=ln("(amount, receiver),"), end_line=ln("(amount, receiver),"),
                  severity="high", title="SQL injection", message="receiver is placed in SQL")
    fp2 = Finding(agent="Security", line=ln("report += str(i)"), end_line=ln("report += str(i)"),
                  severity="medium", title="Sensitive data in reports", message="may expose sensitive information")
    real = Finding(agent="Security", line=ln("hashlib.md5"), end_line=ln("hashlib.md5"), severity="high",
                   title="Weak MD5 password hashing", message="md5 is broken")
    ghost = Finding(agent="Bug hunter", line=3, end_line=3, severity="low", title="`ghost_fn` is wrong", message="x")
    kept, removed = verify([fp1, fp2, real, ghost], CODE)
    assert kept == [real]
    reasons = " ".join(r.reason for r in removed)
    assert "parameters" in reasons and "no sensitive data" in reasons and "does not exist" in reasons


def test_critic_cannot_drop_tool_facts():
    concat = Finding(agent="Static: rules", line=ln("report += str(i)"), end_line=ln("report += str(i)"),
                     severity="low", title="String built with += in a loop", message="slow", evidence="rule")
    final = protect([], [concat], [], CODE)
    assert final == [concat]


def test_sandbox_runs_real_database_tests_and_reports_counts():
    report = run_tests_report(CODE, BANK_TESTS, module_name="bank_service", language="python")
    by = {t.name: t.ok for t in report.results}
    assert report.written == 5 and len(report.results) == 5 and report.exit_code == 1  # tests failed -> non-zero
    assert by == {"test_negative_transfer_rejected": False, "test_withdraw_more_than_balance": False,
                  "test_duplicate_username": False, "test_average_empty": False, "test_login": True}


def test_tests_can_patch_module_settings():
    code = 'LIMIT = 10\n\ndef allowed(x):\n    return x <= LIMIT\n'
    tests = "def test_patch():\n    global LIMIT\n    LIMIT = 100\n    assert allowed(50)\n"
    report = run_tests_report(code, tests, language="python")
    assert [(t.name, t.ok) for t in report.results] == [("test_patch", True)]


def test_written_but_not_collected_is_reported():
    report = run_tests_report("def f():\n    return 1\n", "test('wrong format', () => {})\ndef test_ok_name_but_bad(:\n",
                              language="python")
    assert report.results and not report.results[0].ok  # syntax error in tests -> "load tests"
    js = run_tests_report("function f() { return 1; }\n", "it('x', () => {});\n".replace("it(", "describe("), language="javascript")
    assert js.written == 0


class BadRun:
    """Reproduces the reported real run: 2 hallucinations, missed bugs, critic dropping a real finding."""
    judge_says = "source_bug"

    def __init__(self, role):
        self.model, self.usage = f"sim-{role}", Usage()

    def generate(self, prompt, schema):
        if schema is Verdicts:
            names = [n for n in ("test_negative_transfer_rejected", "test_withdraw_more_than_balance",
                                 "test_duplicate_username") if n in prompt]
            return Verdicts(verdicts=[Verdict(name=n, verdict=self.judge_says, reason="docstring: Amount must be positive")
                                      for n in names])
        r, rep = ln("(amount, receiver),"), ln("report += str(i)")
        if schema is Plan:
            return Plan(purpose="bank service", risk_areas=["sql"])
        if schema is SpecialistResult:
            if "Bug hunter" in prompt:
                return SpecialistResult(findings=[RawFinding(line=r, end_line=r, severity="high", title="SQL injection",
                                                             message="receiver goes into SQL")])
            if "Security in a multi" in prompt:
                return SpecialistResult(findings=[RawFinding(line=rep, end_line=rep, severity="medium",
                                                             title="Sensitive data in reports", message="exposes data")])
            return SpecialistResult(findings=[RawFinding(line=rep, end_line=rep, severity="low",
                                                         title="Inefficient string concatenation", message="use join")])
        if schema is TestSuite:
            return TestSuite(tests=BANK_TESTS)
        if schema is CriticResult:
            return CriticResult(risk="high", summary="SQL injection and data exposure.", kept=[
                CriticFinding(agent="Bug hunter", line=r, end_line=r, severity="high", title="SQL injection", message="m"),
                CriticFinding(agent="Security", line=rep, end_line=rep, severity="medium",
                              title="Sensitive data in reports", message="report exposes sensitive information")],
                removed=[RemovedFinding(agent="Performance", title="Inefficient string concatenation", reason="not a bug")])
        raise AssertionError(schema)


def test_replay_of_bad_real_run_now_meets_targets():
    review = run_review("bank_service.py", CODE, client=BadRun)
    score = score_case(CASE, [f.model_dump() for f in review.findings])
    assert score["found"] == 10, score["missed"]
    assert score["hallucinations"] == 0
    assert score["correct"] / score["comments"] >= 0.8
    proofs = [f for f in review.findings if "failing test" in f.evidence]
    assert len(proofs) == 4  # every failing test is attached to the finding it proves
    assert sum(r.reason.startswith("Verifier:") for r in review.removed) == 2


class BadRunWrongTests(BadRun):
    judge_says = "invalid_test"


def test_failing_tests_judged_invalid_are_never_used_as_proof():
    review = run_review("bank_service.py", CODE, client=BadRunWrongTests)
    outcomes = {t.name: t.outcome for t in review.tests}
    assert outcomes["test_negative_transfer_rejected"] == "invalid_test"
    assert outcomes["test_average_empty"] == "source_bug"  # crashed inside the code: proven without a judge
    assert outcomes["test_login"] == "passed"
    proofs = [f for f in review.findings if "failing test" in f.evidence]
    assert [f.line for f in proofs] == [ln("return sum(balances) / len(balances)")]


def test_counts_are_consistent():
    review = run_review("bank_service.py", CODE, client=BadRun)
    c = review.counts
    assert c["final"] == len(review.findings)
    assert c["total_raw"] == c["static"] + c["ai_raw"] + c["from_tests"] >= c["final"]
    assert c["rejected_by_verifier"] == sum(r.reason.startswith("Verifier:") for r in review.removed)
    assert c["total_raw"] - c["rejected_by_verifier"] - c["removed_by_critic"] - c["merged_duplicates"] + c["restored"] == c["final"]


def test_every_finding_has_policy_fields():
    review = run_review("bank_service.py", CODE, client=BadRun)
    for f in review.findings:
        assert f.id.startswith("CR-") and f.status in ("confirmed", "supported") and f.confidence
    md5 = next(f for f in review.findings if "MD5" in f.title)
    assert md5.cwe in ("CWE-327", "CWE-916") and md5.owasp.startswith("A02")  # tool-provided CWE wins and md5.severity == "high"
    typehints = next(f for f in review.findings if "type hints" in f.title)
    assert typehints.severity == "info"
