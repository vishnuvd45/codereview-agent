"""Run the real server and pipeline with a scripted stand-in model (no Ollama, no GPU).

For automated browser tests of the dashboard ONLY (scripts/ui_smoke.py); never for results or screenshots. Static analysis, the verifier, the policy, the test sandbox
(local mode), fixes, storage, reports and the dashboard are the real code; only the model answers are scripted for
the Python sample (`orders.py` in web/samples.js). Every model name starts with `stub-` so nothing produced here can be
mistaken for a real model result, and the stub reports 0 tokens.

    python scripts/ui_test_server.py [--port 8765]
"""
from __future__ import annotations

import argparse
import os
import re
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_tmp = tempfile.mkdtemp(prefix="cra-uitest-")
os.environ.update({
    "LLM_PROVIDER": "ollama", "OLLAMA_BASE_URL": "http://127.0.0.1:9",  # nothing listens: no real model is called
    "MODEL_SMALL": "stub-1.5b", "MODEL_MEDIUM": "stub-3b", "MODEL_LARGE": "stub-7b",
    "SANDBOX_MODE": "local", "DB_PATH": os.path.join(_tmp, "demo.db"), "CACHE_DIR": os.path.join(_tmp, "cache"),
    "REVIEW_CACHE": "false", "LLM_CACHE": "false", "RAG_ENABLED": "false", "LOG_FORMAT": "text",
    "API_KEYS": "", "DATABASE_URL": "", "JOB_BACKEND": "inprocess",
})

from core.llm import Usage  # noqa: E402
from core.models import (  # noqa: E402
    CriticFinding,
    CriticResult,
    FixSuggestion,
    Plan,
    RawFinding,
    RemovedFinding,
    SpecialistResult,
    TestSuite,
)
from core.testcheck import Verdict, Verdicts  # noqa: E402

# Scripted answers for the Python sample (orders.py). Line numbers refer to that file.
_BUG = [
    RawFinding(quote="return sum(totals) / len(totals)", line=8, end_line=8, severity="medium",
               title="Crash on empty order list", message="len(totals) is 0 for an empty list: ZeroDivisionError.",
               fix="    return sum(totals) / len(totals) if totals else 0.0"),
    RawFinding(quote="ranked = sorted(totals.items(), key=lambda kv: kv[1])", line=27, end_line=27,
               severity="medium", title="Returns lowest spenders, not top",
               message="sorted() is ascending, so ranked[:n] are the customers who spent the least.",
               fix="    ranked = sorted(totals.items(), key=lambda kv: kv[1], reverse=True)"),
]
_SEC = [
    RawFinding(quote='query = f"SELECT * FROM orders WHERE id = {order_id}"', line=12, end_line=13,
               severity="critical", title="SQL injection in find_order",
               message="order_id is interpolated into the SQL text; a crafted id can read or change any row.",
               fix='    query = "SELECT * FROM orders WHERE id = ?"\n    return db.execute(query, (order_id,)).fetchone()'),
    RawFinding(quote='API_KEY = "FAKE-DEMO-KEY-not-a-real-secret"', line=4, end_line=4, severity="high",
               title="Hard-coded API key", message="The key is in source control; anyone with the repo can use it.",
               fix='API_KEY = os.environ["API_KEY"]'),
    # A deliberate hallucination: there is no SQL on this line. The deterministic verifier must reject it.
    RawFinding(quote="return price - price * percent / 100", line=19, end_line=19, severity="high",
               title="SQL injection in apply_discount", message="percent flows into a query."),
]
_TESTS = '''def test_average_order_empty():
    assert average_order([]) == 0


def test_top_customers_returns_biggest_spender():
    orders = [{"customer": "ann", "total": 5}, {"customer": "bob", "total": 50}]
    assert top_customers(orders, n=1) == ["bob"], "should return the biggest spender"


def test_apply_discount():
    assert apply_discount(100, 10) == 90
'''


class StubLLM:
    def __init__(self, role: str, *_):
        self.role, self.usage = role, Usage()
        self.model = {"planner": "stub-1.5b", "judge": "stub-1.5b", "tests": "stub-7b", "fix": "stub-7b"}.get(role, "stub-3b")

    def generate(self, prompt, schema):
        if schema is Plan:
            return Plan(purpose="Order helpers: averages, lookups, discounts, top customers",
                        risk_areas=["SQL built from input", "empty lists", "secrets in code"])
        if schema is SpecialistResult:
            return SpecialistResult(findings={"bug": _BUG, "security": _SEC, "single": _BUG + _SEC}.get(self.role, []))
        if schema is TestSuite:
            return TestSuite(tests=_TESTS)
        if schema is Verdicts:
            names = re.findall(r"^Test (\w+)", prompt, re.M)
            return Verdicts(verdicts=[Verdict(name=n, verdict="source_bug", reason="the test name states the intended behaviour")
                                      for n in names])
        if schema is CriticResult:
            kept = [CriticFinding(agent="Bug hunter", **f.model_dump()) for f in _BUG]
            kept += [CriticFinding(agent="Security", **f.model_dump()) for f in _SEC]
            return CriticResult(risk="critical", summary="SQL injection in find_order and a hard-coded live key; "
                                "average_order crashes on empty input and top_customers returns the lowest spenders.",
                                kept=kept, removed=[RemovedFinding(agent="Performance", title="Use a generator",
                                                                   reason="style only, no measurable cost")])
        if schema is FixSuggestion:
            return FixSuggestion(replacement="", explanation="stub: no new patch", regression_risk="low")
        raise ValueError(f"stub has no answer for {schema.__name__}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--port", type=int, default=8765)
    args = ap.parse_args()

    import uvicorn

    from app.api import system
    from core import graph
    graph.get_client = lambda role, *a: StubLLM(role)
    system.check_ollama = lambda: {"reachable": True, "missing_models": [], "embed_model_ready": False,
                                   "note": "stub model (scripts/ui_test_server.py): no Ollama"}
    from app.main import app
    print(f"STUB MODEL demo on http://127.0.0.1:{args.port} (data in {_tmp})", flush=True)
    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
