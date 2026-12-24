"""Phase 15: engineering standards that must not regress (type hints, bounded settings, safe defaults, input
validation, pinned dependencies, secrets kept out of logs)."""
import ast
import logging
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from packaging.requirements import Requirement

from app.config import get_settings
from app.main import app

ROOT = Path(__file__).resolve().parent.parent
client = TestClient(app)


@pytest.fixture
def env(monkeypatch):
    def apply(**values):
        for k, v in values.items():
            monkeypatch.setenv(k, str(v))
        get_settings.cache_clear()
    yield apply
    get_settings.cache_clear()


def _public_functions(path: Path):
    def visit(body, prefix=""):
        for n in body:
            if isinstance(n, ast.ClassDef) and not n.name.startswith("_"):
                yield from visit(n.body, f"{n.name}.")
            elif isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef) and not n.name.startswith("_"):
                yield prefix + n.name, n
    yield from visit(ast.parse(path.read_text()).body)


def test_every_public_function_is_fully_annotated():
    files = [*sorted((ROOT / "app").rglob("*.py")), *sorted((ROOT / "core").rglob("*.py")), ROOT / "cli.py"]
    missing = []
    for path in files:
        for name, fn in _public_functions(path):
            a = fn.args
            params = [*a.posonlyargs, *a.args, *a.kwonlyargs, *(x for x in (a.vararg, a.kwarg) if x)]
            untyped = [p.arg for p in params if p.annotation is None and p.arg not in ("self", "cls")]
            if untyped or fn.returns is None:
                missing.append(f"{path.relative_to(ROOT)}:{fn.lineno} {name} {untyped or ''}{' no return' if fn.returns is None else ''}")
    assert not missing, "\n".join(missing)


def test_loop_and_budget_settings_are_bounded(env):
    env(MAX_CONCURRENT_MODELS=64, FIX_MAX_FINDINGS=999, FIX_MAX_ITERATIONS=50, LLM_RETRIES=100, SANDBOX_TIMEOUT=0,
        RAG_TOP_K=0, JOB_MAX_QUEUE=10**9, MAX_PR_FILES=10**6, REVIEW_WORKERS=100, LLM_TIMEOUT=0,
        LLM_RETRY_MAX_WAIT=10**6, LLM_NUM_CTX=10**7, REPO_CONTEXT_CHARS=-5)
    s = get_settings()
    assert s.llm_max_concurrency == 8 and s.review_workers == 8
    assert s.fix_max_findings == 10 and s.fix_max_iterations == 3 and s.llm_retries == 5
    assert s.sandbox_timeout == 5 and s.rag_top_k == 1 and s.job_max_queue == 1000 and s.max_pr_files == 50
    assert s.llm_timeout == 10 and s.llm_retry_max_wait == 300 and s.llm_num_ctx == 32768 and s.repo_context_chars == 0


def test_safe_defaults(env, monkeypatch):
    for k in ("SANDBOX_MODE", "LLM_MAX_CONCURRENCY", "MAX_CONCURRENT_MODELS", "REVIEW_WORKERS", "ALLOW_HOSTED_CODE", "LLM_PROVIDER",
              "UNLOAD_ON_SWITCH", "SANDBOX_SECCOMP", "GATE_SEVERITY"):
        monkeypatch.delenv(k, raising=False)
    env()
    s = get_settings()
    assert s.sandbox_mode == "docker"              # untrusted code never runs on the host by default
    assert s.llm_max_concurrency == 1 and s.review_workers == 1 and s.unload_on_switch   # no GPU here; 4 GB gives 1 too
    assert s.llm_provider == "ollama" and s.allow_hosted_code is False
    assert s.sandbox_seccomp == "default" and s.gate_severity == "high"
    ps = (ROOT / "scripts/ollama-env.ps1").read_text()
    assert re.search(r'OLLAMA_NUM_PARALLEL\s*=\s*"1"', ps) and re.search(r'OLLAMA_MAX_LOADED_MODELS\s*=\s*"1"', ps)
    example = (ROOT / ".env.example").read_text()
    assert re.search(r"^MAX_CONCURRENT_MODELS=auto\b", example, re.M) and re.search(r"^SANDBOX_MODE=docker\b", example, re.M)


def test_github_bot_comments_never_merges_and_approves_only_on_request():
    src = (ROOT / "app/github_bot.py").read_text()
    events = re.findall(r'event="(\w+)"', src)
    assert sorted(events) == ["APPROVE", "COMMENT"]                     # APPROVE: only with merge_policy.auto_approve_if_clean
    assert not re.search(r"\.merge\(|\.create_git_commit|\.update_file|\.create_file|git\", \"push", src)


def test_fix_approval_never_writes_files(tmp_path, monkeypatch):
    """Approve/reject only record a decision: no file is opened for writing by the decision endpoint."""
    src = (ROOT / "app/api/reviews.py").read_text().split("def _decide", 1)[1].split("\n@router", 1)[0]
    assert "open(" not in src and "write" not in src.replace("store.", "")


@pytest.mark.parametrize("method,url,body", [
    ("get", "/api/reviews/..%2F..%2Fetc", None),
    ("get", "/api/reviews/" + "a" * 65, None),
    ("get", "/api/reviews/bad id!/findings", None),
    ("post", "/api/reviews/abc/fixes/x;drop/approve", {}),
    ("get", "/api/reviews?q=" + "x" * 201, None),
    ("get", "/api/findings?category=" + "x" * 201, None),
    ("post", "/api/estimate", {"filename": "a.py", "code": "x" * 60_001}),
    ("post", "/api/estimate", {"filename": "a.py", "code": "x = 1", "mode": "turbo"}),
    ("post", "/api/reviews", {"filename": "a.py", "code": "x = 1", "repo_path": "r" * 1001}),
    ("post", "/api/reviews/abc/rerun?mode=turbo", None),
    ("get", "/api/feedback/export?review_id=../x", None),
])
def test_invalid_input_is_rejected_before_any_work(method, url, body):
    r = getattr(client, method)(url, **({"json": body} if body is not None else {}))
    assert r.status_code in (404, 422), (url, r.status_code, r.text[:200])
    if r.status_code == 404:          # only acceptable when routing itself did not match (path traversal)
        assert "Review not found" not in r.text


def test_requirements_are_pinned_and_satisfied_by_the_lock():
    lock = {}
    for line in (ROOT / "requirements.lock").read_text().splitlines():
        if "==" in line and not line.startswith("#"):
            name, ver = line.split(";")[0].split("#")[0].strip().split("==")
            lock[name.lower().replace("_", "-")] = ver
    for f in ("requirements.txt", "requirements-deploy.txt"):
        for line in (ROOT / f).read_text().splitlines():
            line = line.split("#")[0].strip()
            if line and not line.startswith("-r"):
                req = Requirement(line)
                name = req.name.lower().replace("_", "-")
                assert name in lock, (f, name)
                assert req.specifier.contains(lock[name], prereleases=True), (f, line, lock[name])
    ci = (ROOT / ".github/workflows/ci.yml").read_text()
    assert f'ruff=={lock["ruff"]}' in ci        # CI lints with the same ruff the lock installs


def test_secrets_are_redacted_from_logs(caplog, monkeypatch):
    from core import observability as obs
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-1234567890abcdef")
    get_settings.cache_clear()
    try:
        record = logging.makeLogRecord({"msg": "connect redis://:hunter2pass@cache:6379/0 with key sk-ant-test-1234567890abcdef",
                                        "levelno": logging.INFO, "levelname": "INFO", "name": "t"})
        for fmt in (obs.JsonFormatter(), obs.RedactingTextFormatter("%(message)s")):
            out = fmt.format(record)
            assert "hunter2pass" not in out and "sk-ant-test-1234567890abcdef" not in out
        health = client.get("/api/health").text
        assert "sk-ant-test-1234567890abcdef" not in health
    finally:
        get_settings.cache_clear()


def test_unreachable_model_is_reported_without_a_traceback(caplog):
    """A model server that is down is an expected condition: the review finishes with static findings, the error is in
    review.errors, and the log has one warning line instead of a stack trace."""
    from core import graph
    from core.llm import LLMError, Usage

    class Down:
        def __init__(self, role):
            self.role, self.model, self.usage = role, "down", Usage()

        def generate(self, prompt, schema):
            raise LLMError("Cannot reach Ollama at http://127.0.0.1:9. Is it running?")

    code = 'import pickle\n\n\ndef load(b):\n    return pickle.loads(b)\n'
    with caplog.at_level(logging.WARNING):
        review = graph.run_review("x.py", code, client=Down, options=graph.Options(mode="fast"))
    assert any("Cannot reach Ollama" in e for e in review.errors)
    assert any(f.rule_id.startswith("bandit") for f in review.findings)
    failed = [r for r in caplog.records if "failed" in r.getMessage() and r.name == "core.graph"]
    assert failed and all(r.exc_info is None for r in failed)


def test_tools_in_an_unactivated_venv_are_found(tmp_path, monkeypatch):
    """Windows laptop bug: setup.ps1 / run.ps1 call .venv\\Scripts\\python.exe without activating the venv, so
    bandit (installed in .venv\\Scripts) was not on PATH and every review silently ran without it."""
    import os
    import sys

    from core.code_utils import tool_path
    scripts = tmp_path / ("Scripts" if os.name == "nt" else "bin")
    scripts.mkdir()
    name = "fake-linter"
    exe = scripts / (name + (".exe" if os.name == "nt" else ""))
    exe.write_text("#!/bin/sh\necho ok\n")
    exe.chmod(0o755)
    monkeypatch.setattr(sys, "executable", str(scripts / "python"))
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    assert os.path.normcase(tool_path(name)) == os.path.normcase(str(exe))   # Windows may report .EXE
    assert tool_path("definitely-not-a-tool-xyz") is None


def _audit(*vulns):
    import importlib.util
    spec = importlib.util.spec_from_file_location("audit_deps", ROOT / "scripts/audit_deps.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.judge({"dependencies": [{"name": n, "version": "1", "vulns": [{"id": i, "aliases": a, "fix_versions": f}]}
                                       for n, i, a, f in vulns]})


def test_dependency_audit_accepts_only_the_listed_advisory_and_only_without_a_fix():
    cve = "CVE-2026-137940"
    assert [len(x) for x in _audit(("pillow", cve, [], []))] == [0, 1]
    assert [len(x) for x in _audit(("pillow", "GHSA-rr9w-vmjp-9cg9", [cve], []))] == [0, 1]
    bad, ok = _audit(("pillow", cve, [], ["13.1.0"]))                    # a fix exists: the exception is over
    assert not ok and "13.1.0" in bad[0] and "ACCEPTED" in bad[0]
    assert [len(x) for x in _audit(("pillow", "CVE-2027-1", [], []), ("httpx", cve, [], []))] == [2, 0]


def test_the_vulnerable_pillow_module_is_not_used():
    """The reason given for the exception in scripts/audit_deps.py."""
    import reportlab
    for root in (ROOT / "app", ROOT / "core", Path(reportlab.__file__).parent):
        for f in root.rglob("*.py"):
            assert "ImageMath" not in f.read_text(encoding="utf-8", errors="ignore"), f
    assert not re.search(r"^\s*(?:from|import) PIL\b", (ROOT / "core/report.py").read_text(encoding="utf-8"), re.M)
