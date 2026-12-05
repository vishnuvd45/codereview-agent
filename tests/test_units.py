import json

import httpx
import pytest

from core import rag
from core.agents import clean_findings, overall_risk
from core.code_utils import is_reviewable, language_of, numbered
from core.diff_utils import commentable_lines
from core.llm import LLMError, OllamaClient
from core.models import Plan, RawFinding
from core.sandbox import run_tests

CODE = "a = 1\nb = 2\nc = a + b\n"


# ---------- code utils ----------

def test_language_and_reviewable():
    assert language_of("x/y/app.py") == "python" and language_of("a.tsx") == "typescript"
    assert is_reviewable("src/app.py") and not is_reviewable("node_modules/x.js") and not is_reviewable("logo.png")
    assert numbered("x\ny").split("\n") == ["   1| x", "   2| y"]


def test_commentable_lines():
    patch = "@@ -1,2 +1,3 @@\n import os\n-import re\n+import sys\n+import json\n"
    assert commentable_lines(patch) == {1, 2, 3}


# ---------- cleaning model output ----------

def test_clean_findings_dedupes_sorts_and_drops_noop_fix():
    raw = [
        RawFinding(line=2, end_line=2, severity="low", title="b", message="m", fix="b = 2"),  # no-op fix
        RawFinding(line=1, end_line=1, severity="high", title="a", message="m"),
        RawFinding(line=1, end_line=1, severity="high", title="A ", message="dup"),
        RawFinding(line=3, end_line=3, severity="medium", title=" ", message="empty title"),
    ]
    out = clean_findings(raw, CODE, agent="X")
    assert [(f.line, f.title) for f in out] == [(1, "a"), (2, "b")]
    assert out[1].fix == ""
    assert overall_risk(out) == "high"


# ---------- sandbox ----------

def test_sandbox_runs_tests_and_reports_errors():
    code = "def div(a, b):\n    return a / b\n"
    tests = "def test_ok():\n    assert div(4, 2) == 2\n\ndef test_zero():\n    assert div(1, 0) == 0\n"
    results, mode = run_tests(code, tests)
    assert mode == "local"
    by = {r.name: r for r in results}
    assert by["test_ok"].ok and not by["test_zero"].ok
    assert "ZeroDivisionError" in by["test_zero"].error and "target.py line 2" in by["test_zero"].error


def test_sandbox_missing_package_is_environment_error():
    results, _ = run_tests("import package_that_does_not_exist\n", "def test_x():\n    pass\n")
    assert results[0].name == "load file" and "ModuleNotFoundError" in results[0].error


def test_sandbox_timeout_is_per_test():
    code = "def spin():\n    while True:\n        pass\n\ndef ok():\n    return 1\n"
    tests = "def test_spin():\n    spin()\n\ndef test_ok():\n    assert ok() == 1\n"
    results, _ = run_tests(code, tests)
    by = {r.name: r for r in results}
    assert by["test_spin"].error.startswith("Timeout") and by["test_ok"].ok


# ---------- RAG ----------

def test_rag_chunks_and_keyword_retrieval(tmp_path):
    (tmp_path / "api").mkdir()
    (tmp_path / "api" / "routes.py").write_text(
        "def get_order(request, db):\n    return find_order(db, request.args['id'])\n\n\nclass Unrelated:\n    pass\n")
    (tmp_path / "db.py").write_text("def connect():\n    return None\n")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "x.js").write_text("find_order()")
    chunks = rag.chunk_repo(str(tmp_path))
    names = {c.name for c in chunks}
    assert {"get_order", "Unrelated", "connect"} <= names and all("node_modules" not in c.path for c in chunks)
    found = rag.retrieve("def find_order(db, order_id):\n    pass\n", "orders.py", chunks, k=2, use_embeddings=False)
    assert found[0].name == "get_order" and found[0].path == "api/routes.py"


# ---------- LLM client ----------

class Resp:
    def __init__(self, status, payload):
        self.status_code, self._p = status, payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise httpx.HTTPStatusError("bad", request=None, response=None)

    def json(self):
        return self._p


def test_ollama_client_validates_and_retries(monkeypatch):
    replies = iter([Resp(200, {"message": {"content": "not json"}}),
                    Resp(200, {"message": {"content": json.dumps({"purpose": "p"})}, "eval_count": 5})])
    monkeypatch.setattr(httpx, "post", lambda *a, **k: next(replies))
    c = OllamaClient(model="m", retries=1)
    assert c.generate("x", Plan).purpose == "p" and c.usage.output_tokens == 5


def test_ollama_client_clear_errors(monkeypatch):
    monkeypatch.setattr(httpx, "post", lambda *a, **k: Resp(404, {}))
    with pytest.raises(LLMError, match="ollama pull m"):
        OllamaClient(model="m").generate("x", Plan)

    def refuse(*a, **k):
        raise httpx.ConnectError("refused")
    monkeypatch.setattr(httpx, "post", refuse)
    with pytest.raises(LLMError, match="Is it running"):
        OllamaClient(model="m").generate("x", Plan)


# ---------- fixes from the first real run ----------

def test_sandbox_allows_importing_the_file_by_name():
    code = "def add(a, b):\n    return a + b\n"
    tests = "from bank import add\nimport bank\n\ndef test_add():\n    assert add(2, 3) == 5 and bank.add(1, 1) == 2\n"
    results, _ = run_tests(code, tests, module_name="bank")
    assert [(r.name, r.ok) for r in results] == [("test_add", True)]


def test_fix_with_explanation_text_keeps_only_code():
    code = "a = 1\nquery = f'{a}'\n"
    raw = [RawFinding(line=2, end_line=2, severity="high", title="t", message="m",
                      fix="Use parameterized queries to prevent SQL injection. Replace line 2 with:\n"
                          "query = 'SELECT ?'")]
    assert clean_findings(raw, code)[0].fix == "query = 'SELECT ?'"


def test_context_window_fits_the_prompt():
    c = OllamaClient(model="m", num_ctx=16384)
    assert c._ctx_for("x" * 3000) == 4096
    assert c._ctx_for("x" * 20000) == 16384
    assert c._ctx_for("x" * 90000) == 16384  # never above the configured maximum
