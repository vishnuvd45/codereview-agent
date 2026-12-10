"""Phase 2: fix agent helpers, regression validation and the Code Quality agent."""
from core import fixes, quality
from core.models import Finding, TestResult


def finding(**kw):
    base = dict(agent="Bug hunter", line=2, end_line=2, severity="medium", title="Crash on empty list",
                message="len is 0", status="confirmed", id="CR-ABC123")
    base.update(kw)
    return Finding(**base)


def test_patch_diff_and_reindent():
    code = "def f(x):\n    return 1 / x\n"
    rep = fixes.reindent("return 1 / x if x else 0", ["    return 1 / x"])
    assert rep == "    return 1 / x if x else 0"
    patched = fixes.apply_patch(code, 2, 2, rep)
    assert patched == "def f(x):\n    return 1 / x if x else 0\n"
    diff = fixes.unified_diff("a.py", code, patched)
    assert diff.startswith("--- a/a.py\n+++ b/a.py") and "+    return 1 / x if x else 0" in diff
    try:
        fixes.apply_patch(code, 5, 6, "x")
        raise AssertionError("expected ValueError")
    except ValueError:
        pass


def test_regression_risk_heuristic():
    assert fixes.heuristic_risk(["    return a"], "    return a or 0") == "low"
    assert fixes.heuristic_risk(["def f(a):"], "def f(a, b):") == "high"  # public signature changed
    assert fixes.combine_risk("low", "high") == "high" and fixes.combine_risk("medium", "") == "medium"


def test_validate_rejects_syntax_error_and_detects_new_findings():
    code = "def f(x):\n    return 1 / x\n"
    f = finding()
    before = fixes.facts("a.py", "python", code)
    chk, _ = fixes.validate(filename="a.py", language="python", code=code, finding=f, replacement="    return (1 / x",
                            before_facts=before, tests_before=[], test_source="", repo_dir=None, iteration=1,
                            source="reviewer")
    assert chk.verdict == "failed" and not chk.syntax_ok
    chk, _ = fixes.validate(filename="a.py", language="python", code=code, finding=f,
                            replacement="    return eval('1 / x')", before_facts=before, tests_before=[],
                            test_source="", repo_dir=None, iteration=1, source="reviewer")
    assert chk.verdict == "failed" and chk.new_findings


def test_static_rule_resolution_verifies_without_tests():
    code = "import hashlib\n\ndef h(p):\n    return hashlib.md5(p.encode()).hexdigest()\n"
    before = fixes.facts("a.py", "python", code)
    md5 = next(f for f in before if "md5" in (f.title + f.message).lower())
    chk, _ = fixes.validate(filename="a.py", language="python", code=code, finding=md5,
                            replacement="    return hashlib.sha256(p.encode()).hexdigest()", before_facts=before,
                            tests_before=[], test_source="", repo_dir=None, iteration=1, source="fix agent")
    assert chk.target_resolved is True and chk.verdict == "verified"


def test_unproven_fix_stays_unverified():
    code = "def pick(o, n=1):\n    return sorted(o)[:n]\n"   # no name or docstring promise: no rule applies
    f = finding(title="Returns the wrong items", status="supported")
    chk, _ = fixes.validate(filename="a.py", language="python", code=code, finding=f,
                            replacement="    return sorted(o, reverse=True)[:n]", before_facts=fixes.facts("a.py", "python", code),
                            tests_before=[], test_source="", repo_dir=None, iteration=1, source="reviewer")
    assert chk.verdict == "unverified"  # nothing broke, but nothing proved it either


def test_sort_direction_fix_is_verified_by_the_rule_it_silences():
    code = 'def top(o, n=1):\n    """Return the n biggest."""\n    return sorted(o)[:n]\n'
    [f] = [x for x in fixes.facts("a.py", "python", code) if x.rule_id == "rules:sort-direction"]
    chk, _ = fixes.validate(filename="a.py", language="python", code=code, finding=f,
                            replacement="    return sorted(o, reverse=True)[:n]", before_facts=fixes.facts("a.py", "python", code),
                            tests_before=[], test_source="", repo_dir=None, iteration=1, source="reviewer")
    assert chk.verdict == "verified"


def test_candidates_prefer_test_proven_and_skip_unverified():
    proven = finding(evidence="failing test test_x: ZeroDivisionError", line=5, end_line=5, severity="low")
    other = finding(line=1, end_line=1, severity="high", title="SQL injection")
    ai = finding(status="unverified", title="Maybe a bug")
    hints = finding(title="Missing type hints", severity="low")
    tests = [TestResult(name="test_x", ok=False, outcome="source_bug")]
    out = fixes.candidates([other, ai, hints, proven], tests, 3)
    assert out == [proven, other]


def test_fix_agent_failure_is_recorded_not_raised():
    code = "def f(x):\n    return 1 / x\n"

    class Broken:
        model = "m"

        def generate(self, prompt, schema):
            raise RuntimeError("model down")
    fx = fixes.propose(filename="a.py", language="python", code=code, finding=finding(title="Wrong result", message="m"),
                       tests=[], test_source="", repo_dir=None, before_facts=[], client=lambda: Broken(), max_iterations=3)
    assert fx.status == "failed" and "model down" in fx.checks[0].errors[0] and fx.iterations == 1


COMPLEX = "def f(x):\n" + "".join(f"    if x == {i}:\n        return {i}\n" for i in range(12)) + "    return -1\n"


def test_quality_agent_complexity_and_dead_code():
    code = COMPLEX + "\n\ndef _helper():\n    return 1\n\n\ndef g(x):\n    return x\n    print('never')\n"
    found, status = quality.analyze(code, "python")
    titles = [f.title for f in found]
    assert status["radon"] == "ran" and status["dead-code"] == "ran"
    assert "High cyclomatic complexity in f()" in titles
    assert "Unused private function '_helper'" in titles
    assert "Unreachable code after return" in titles
    cc = next(f for f in found if f.rule_id == "quality:cc")
    assert cc.status == "confirmed" and "complexity 13" in cc.evidence


def test_quality_agent_other_languages_report_status():
    js = "function f(a) {\n" + "  a++;\n" * 70 + "  return a;\n}\n"
    found, status = quality.analyze(js, "javascript")
    assert status["radon"] == "not applicable" and found and found[0].title.startswith("Function too long")
