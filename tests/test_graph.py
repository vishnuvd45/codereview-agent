import threading
import time

import pytest
from conftest import SAMPLE, FakeLLM

from core.graph import Cancelled, Options, run_review, run_single_agent

DEEP = Options(mode="deep")


def test_full_pipeline(fake):
    events = []
    review = run_review("helpers.py", SAMPLE, emit=events.append, client=fake, options=DEEP)

    assert review.risk == "medium"
    assert [(f.line, f.agent) for f in review.findings] == [(2, "Bug hunter"), (7, "Test runner"), (1, "Static: ruff")]
    # 3 from the AI specialists + 3 static facts (ruff, division rule, sort-direction rule on top())
    assert review.raw_count == 6
    crash = review.findings[0]
    assert "ZeroDivisionError" in crash.evidence and "len(xs)" in crash.evidence  # test + static proof merged
    assert review.removed[0].title == "Name too short"
    # the AI-written tests really ran: one passes, two expose real bugs
    results = {t.name: t.ok for t in review.tests}
    assert results == {"test_average_empty": False, "test_top_biggest": False, "test_average": True}
    assert review.sandbox_mode == "local"
    # every node reported, in a sensible order
    done = [e["node"] for e in events if e["type"] == "node" and e["status"] != "start"]
    assert done[0] == "retrieve" and done[-2:] == ["critic", "fix"]
    assert set(done) == {"retrieve", "static", "quality", "planner", "bug", "security", "performance", "slop", "rules", "tests",
                         "sandbox", "critic", "fix"}
    assert set(review.timings) >= {"planner", "critic"}


def test_specialists_run_in_parallel(fake):
    start = time.perf_counter()
    # fixes run after the critic by design (sequential, one model at a time); this test measures the fan-out
    run_review("helpers.py", SAMPLE, client=lambda r: FakeLLM(r, delay=0.5), options=Options(mode="deep", use_fixes=False))
    # planner + (4 parallel branches) + critic = ~3 steps of 0.5s, not 6
    assert time.perf_counter() - start < 2.6


def test_line_numbers_are_clamped_and_fix_prefix_removed(fake):
    review = run_review("helpers.py", SAMPLE, client=fake, options=Options(mode="deep", use_critic=False))
    crash = next(f for f in review.findings if f.title == "Crash on empty list")
    assert (crash.fix or crash.idea) == "    return sum(xs) / len(xs) if xs else 0.0"  # "   2| " prefix stripped
    clamped = next(f for f in review.findings if f.title == "Out of range")
    assert clamped.line == clamped.end_line == 7  # 99..120 clamped to the last line


def test_critic_failure_falls_back_to_raw_findings(fake):
    review = run_review("helpers.py", SAMPLE, client=lambda r: FakeLLM(r, delay=0, fail=("CriticResult",)), options=DEEP)
    assert review.raw_count == 6 and len(review.findings) >= 3
    assert "without filtering" in review.summary
    assert any(e.startswith("critic:") for e in review.errors)


def test_failing_specialist_does_not_stop_review(fake):
    review = run_review("helpers.py", SAMPLE, client=lambda r: FakeLLM(r, delay=0, fail=("Plan",)), options=DEEP)
    assert review.findings  # specialists still ran without a plan
    assert any(e.startswith("planner:") for e in review.errors)


def test_javascript_tests_run_in_sandbox(fake):
    import shutil
    if not shutil.which("node"):
        import pytest
        pytest.skip("node not installed")
    review = run_review("auth.js", "function f(a) {\n  return a.b;\n}\n", client=fake, options=DEEP)
    assert review.language == "javascript"
    assert {t.name: t.ok for t in review.tests} == {"f handles missing b": True, "f crashes on null": False}


def test_unsupported_language_skips_tests_with_reason(fake):
    events = []
    review = run_review("lib.rs", "fn add(a: i32, b: i32) -> i32 {\n    a - b\n}\n", emit=events.append, client=fake, options=DEEP)
    assert review.tests == [] and review.language == "rust"
    skip = {e["node"]: e.get("note") for e in events if e["type"] == "node" and e["status"] == "skip"}
    assert "not supported for rust" in skip["tests"]
    assert not any(c[1] == "TestSuite" for c in fake.calls)
    assert review.findings  # the other agents still reviewed it


def test_cancel_stops_the_graph(fake):
    flag = threading.Event()
    threading.Timer(0.1, flag.set).start()
    with pytest.raises(Cancelled):
        run_review("helpers.py", SAMPLE, client=lambda r: FakeLLM(r, delay=0.3), cancelled=flag.is_set, options=DEEP)


def test_single_agent_baseline(fake):
    review = run_single_agent("helpers.py", SAMPLE, client=fake)
    assert review.summary == "single-agent baseline"
