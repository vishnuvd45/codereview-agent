"""Phase 4: sandbox run statistics, artifact limits, seccomp handling (Docker command checked without a daemon)."""
import subprocess

import pytest
from conftest import SAMPLE, FakeLLM

from app.config import get_settings
from core import sandbox
from core.graph import Options, run_review

TESTS = ("import unittest\n\ndef test_a():\n    assert f() == 1\n\ndef test_b():\n    assert f() == 2\n\n"
         "def test_c():\n    raise unittest.SkipTest('needs a database')\n")


def test_local_run_statistics():
    r = sandbox.run_tests_report("def f():\n    return 1\n", TESTS)
    st = r.stats
    assert (st["written"], st["collected"], st["executed"], st["passed"], st["failed"], st["skipped"]) == (3, 3, 2, 1, 1, 1)
    assert st["exit_code"] == 1 and st["duration_s"] > 0 and st["mode"] == "local"
    assert st["output_bytes"] > 0 and st["output_truncated"] is False
    assert "none" in st["limits"]["isolation"]
    skipped = next(t for t in r.results if t.name == "test_c")
    assert skipped.ok and skipped.error.startswith("skipped")


def test_phase_failure_counts_nothing_as_executed():
    st = sandbox.run_tests_report("def f(:\n", "def test_a():\n    assert True\n").stats
    assert st["failed_phase"] == "load file" and st["executed"] == 0 and st["collected"] == 0


def test_output_is_bounded(monkeypatch):
    monkeypatch.setattr(sandbox, "MAX_OUTPUT_CHARS", 2000)
    noisy = "def f():\n    return 1\n"
    tests = "import sys\n\ndef test_loud():\n    sys.__stdout__.write('x' * 50000)\n    assert True\n"
    r = sandbox.run_tests_report(noisy, tests)
    assert r.stats["output_truncated"] is True and r.stats["output_bytes"] < 5000
    assert [t.name for t in r.results] == ["test_loud"]  # results marker survives truncation


def _docker(monkeypatch, **overrides):
    s = get_settings()
    cfg = s.__class__(**{**s.__dict__, "sandbox_mode": "docker", **overrides})
    monkeypatch.setattr(sandbox, "get_settings", lambda: cfg)
    monkeypatch.setattr(sandbox, "docker_available", lambda: True)
    monkeypatch.setattr(sandbox, "ensure_image", lambda image: None)
    seen = {}

    def fake_run(cmd, **kw):
        seen["cmd"], seen["input"] = cmd, kw.get("input")
        out = '__CRA_RESULTS__[{"name": "test_a", "ok": true}, {"name": "test_b", "ok": false, "error": "x"}]'
        return subprocess.CompletedProcess(cmd, 1, stdout=out, stderr="")
    monkeypatch.setattr(sandbox.subprocess, "run", fake_run)
    return seen


def test_docker_artifact_limits_and_stats(monkeypatch):
    seen = _docker(monkeypatch, sandbox_tmpfs="128m", sandbox_max_file_mb=10, sandbox_memory="768m")
    r = sandbox.run_tests_report("x = 1\n", "def test_a():\n    pass\n\ndef test_b():\n    pass\n")
    cmd = " ".join(seen["cmd"])
    for flag in ("--tmpfs /tmp:rw,exec,size=128m", f"--ulimit fsize={10 * 1024 * 1024}", "--ulimit nofile=256:256",
                 "--memory 768m", "--memory-swap 768m", "--pids-limit 256", "--network none", "--read-only"):
        assert flag in cmd, flag
    assert "seccomp" not in cmd  # Docker's default seccomp profile applies (it is never disabled)
    st = r.stats
    assert (st["collected"], st["passed"], st["failed"]) == (2, 1, 1) and st["mode"] == "docker"
    assert st["limits"]["memory"] == "768m" and st["limits"]["max_file_mb"] == 10
    assert st["resources"]["cpu_s"] is None and "not measured inside Docker" in st["resources"]["note"]


def test_seccomp_profile_and_unconfined_refused(monkeypatch, tmp_path):
    profile = tmp_path / "strict.json"
    profile.write_text('{"defaultAction": "SCMP_ACT_ERRNO"}')
    seen = _docker(monkeypatch, sandbox_seccomp=str(profile))
    sandbox.run_tests_report("x = 1\n", "def test_a():\n    pass\n")
    assert f"seccomp={profile.resolve()}" in " ".join(seen["cmd"])
    seen = _docker(monkeypatch, sandbox_seccomp="unconfined")
    sandbox.run_tests_report("x = 1\n", "def test_a():\n    pass\n")
    assert "unconfined" not in " ".join(seen["cmd"])
    _docker(monkeypatch, sandbox_seccomp=str(tmp_path / "missing.json"))
    with pytest.raises(RuntimeError, match="profile not found"):
        sandbox.run_tests_report("x = 1\n", "def test_a():\n    pass\n")


def test_review_carries_sandbox_stats(fake):
    review = run_review("helpers.py", SAMPLE, client=lambda r: FakeLLM(r, delay=0), options=Options(mode="deep"))
    st = review.sandbox_stats
    assert st["collected"] == 3 and st["passed"] == 1 and st["failed"] == 2 and st["repairs"] == 0
    assert st["outcomes"] and st["duration_s"] >= 0
