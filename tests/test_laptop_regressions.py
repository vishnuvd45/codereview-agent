"""Regressions from the first real-model reviews on the laptop (2026-12-07, qwen2.5-coder 3B, user_service.py)."""
from core import testcheck, verify
from core.models import Finding, TestResult

CODE = '''import hashlib
import os
import pickle
import sqlite3
import subprocess

ADMIN_PASSWORD = "Sup3rS3cret!"
AVATAR_DIR = "/srv/app/avatars"


def read_avatar(filename):
    with open(os.path.join(AVATAR_DIR, filename), "rb") as f:
        return f.read()


def page(items, number, size=10):
    """Return page `number` (starting at 1) with `size` items."""
    start = (number - 1) * size
    return items[start:start + size - 1]
'''

TESTS = '''def test_page_first_page():
    assert page(list(range(1, 21)), 1) == list(range(1, 11))


def test_page_second_page():
    assert page(list(range(1, 21)), 2) == list(range(11, 21))


def test_read_avatar():
    assert read_avatar("avatar.jpg")
'''


def _tool(line, title, rule, evidence, status="confirmed"):
    return Finding(agent=f"Static: {rule.split(':')[0]}", line=line, end_line=line, severity="low", title=title,
                   message=evidence, evidence=evidence, status=status, confidence="high", rule_id=rule)


def test_critic_cannot_relabel_or_stretch_a_tool_fact():
    """The 3B critic re-emitted ruff F401 as 'Performance · unverified · low confidence' over lines 4-5 and stretched
    bandit B105 to lines 7-8; the fix agent then replaced line 8 too and deleted AVATAR_DIR."""
    static = [_tool(4, "Unused import 'sqlite3'", "ruff:F401", "ruff F401: `sqlite3` imported but unused"),
              _tool(7, "Possible hardcoded password: 'Sup3rS3cret!'", "bandit:B105", "bandit B105", "supported")]
    critic = [Finding(agent="Performance", line=4, end_line=5, severity="low", title="Unused import 'sqlite3'",
                      message="Consider removing it to improve performance.", evidence="ruff F401: `sqlite3` imported "
                      "but unused", status="unverified", confidence="low"),
              Finding(agent="Security", line=7, end_line=8, severity="high",
                      title="Possible hardcoded password: 'Sup3rS3cret!'", message="Use an environment variable.",
                      fix='ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD")', status="unverified", confidence="low")]
    out = verify.protect(critic, static, [], CODE)
    by_rule = {f.rule_id: f for f in out}
    imp, pwd = by_rule["ruff:F401"], by_rule["bandit:B105"]
    assert (imp.line, imp.end_line, imp.agent, imp.status, imp.confidence) == (4, 4, "Static: ruff", "confirmed", "high")
    assert (pwd.line, pwd.end_line, pwd.status) == (7, 7, "supported")
    assert pwd.fix == ""                       # the critic's fix targeted lines 7-8: dropped, never applied to line 7
    assert pwd.message == "Use an environment variable."   # the critic's wording is kept
    assert len(out) == 2


def test_independent_ai_finding_keeps_its_agent_but_takes_the_tool_facts():
    static = [_tool(19, "Division by zero on empty input", "rules:divzero", "line 19 divides")]
    ai = [Finding(agent="Bug hunter", line=19, end_line=20, severity="medium", title="Crash on empty list",
                  message="len is 0", status="unverified")]
    (f,) = verify.protect(ai, static, [], CODE)
    assert (f.agent, f.line, f.end_line, f.status, f.rule_id) == ("Bug hunter", 19, 19, "confirmed", "rules:divzero")


def test_proven_failing_tests_are_never_dropped():
    """Two source_bug tests proved the page() off-by-one, but no finding was reported for page()."""
    tests = [TestResult(name="test_page_first_page", ok=False, error="AssertionError: assert failed",
                        outcome="source_bug", reason="judge: the docstring says size items"),
             TestResult(name="test_page_second_page", ok=False, error="AssertionError: assert failed",
                        outcome="source_bug")]
    out = verify.protect([], [], tests, CODE, test_source=TESTS)
    (f,) = [f for f in out if f.agent == "Test runner"]
    assert (f.line, f.end_line) == (16, 19)            # the whole page() function, no trailing blank lines
    assert f.status == "confirmed" and "page()" in f.title and "2 generated tests" in f.title
    assert "test_page_first_page" in f.evidence and "test_page_second_page" in f.evidence


def test_already_reported_failures_add_no_duplicate():
    tests = [TestResult(name="test_page_first_page", ok=False, error="AssertionError", outcome="source_bug")]
    existing = Finding(agent="Bug hunter", line=19, end_line=19, severity="medium", title="Off-by-one in page",
                       message="returns size-1 items", evidence="failing test test_page_first_page: AssertionError",
                       status="confirmed")
    out = verify.protect([existing], [], tests, CODE, test_source=TESTS)
    assert len(out) == 1


def test_missing_files_and_tables_are_environment_not_bugs():
    rs = [TestResult(name="test_read_avatar", ok=False,
                     error="FileNotFoundError: [Errno 2] No such file or directory: '/srv/app/avatars/avatar.jpg' "
                           "(target.py line 12)"),
          TestResult(name="test_find_order", ok=False, error="OperationalError: no such table: orders"),
          TestResult(name="test_ping", ok=False, error="ConnectionRefusedError: [Errno 111] Connection refused"),
          TestResult(name="test_avg", ok=False, error="ZeroDivisionError: division by zero (target.py line 19)")]
    testcheck.classify(rs, CODE)
    assert [r.outcome for r in rs] == ["environment", "environment", "environment", "source_bug"]


def test_wider_span_is_kept_when_the_fix_replaces_exactly_those_lines():
    code = 'def find(db, oid):\n    q = f"SELECT * FROM t WHERE id = {oid}"\n    return db.execute(q).fetchone()\n'
    static = [_tool(2, "Possible SQL injection vector", "bandit:B608", "bandit B608", "supported")]
    fix = '    q = "SELECT * FROM t WHERE id = ?"\n    return db.execute(q, (oid,)).fetchone()'
    critic = [Finding(agent="Security", line=2, end_line=3, severity="critical", title="SQL injection in find",
                      message="oid is interpolated", fix=fix, status="unverified")]
    (f,) = verify.protect(critic, static, [], code)
    assert (f.line, f.end_line, f.fix, f.status, f.rule_id) == (2, 3, fix, "supported", "bandit:B608")


def test_cli_refuses_an_empty_file(tmp_path, capsys):
    """Laptop: Notepad saved user_service.py with 0 characters and the CLI printed 'Passed'."""
    import cli
    empty = tmp_path / "user_service.py"
    empty.write_text("")
    assert cli.main([str(empty), "--static-only"]) == 2
    assert "File is empty" in capsys.readouterr().err


def test_large_model_check_counts_memory_freed_by_unloading_the_current_model(monkeypatch):
    """Laptop: 2.4 GB free while qwen2.5-coder:3b was loaded (part of it in RAM); 7B was skipped although the 3B
    model is unloaded before 7B loads."""
    from app.config import get_settings
    from core import resources
    snap = {"ram_free_gb": 2.4, "gpu": {"vram_free_mb": 1600.0}}
    monkeypatch.setattr(resources, "snapshot", lambda include_ollama=True: snap)
    monkeypatch.setattr(resources, "ollama_loaded",
                        lambda: [{"model": "qwen2.5-coder:3b", "size_mb": 4200, "vram_mb": 2400}])
    big = get_settings().model_large if hasattr(get_settings(), "model_large") else "qwen2.5-coder:7b"
    monkeypatch.setattr("core.routing.tier_of", lambda m: "large" if m == big else "medium")
    assert resources.too_tight_for(big) is None                      # 2.4 + 1.76 GB back = 4.16 GB >= 4 GB
    snap["ram_free_gb"] = 1.0
    reason = resources.too_tight_for(big)
    assert reason and "counting 1.8 GB from unloading" in reason      # still too tight, and says why
    monkeypatch.setattr(resources, "ollama_loaded", lambda: None)    # Ollama unreachable: no credit, plain check
    assert "only 1.0 GB RAM free (needs" in resources.too_tight_for(big)
