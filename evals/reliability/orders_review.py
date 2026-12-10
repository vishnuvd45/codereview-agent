"""Reproducible `orders.py` review through the real pipeline with a SCRIPTED STAND-IN model (no GPU, no Ollama).

    python -m evals.reliability.orders_review [--json FILE]

Static analysis, verifier, sandbox, test validation and fixes are the real code. The scripted answers imitate what the
3B model did on the laptop on 2026-12-09 (docs/PHASE_LOG.md): a test that expects 1 customer from a call with n=3, a
judge that calls every failure a source bug, and SQL / division patches that delete the following line. The numbers show
whether the PIPELINE handles those answers; they say nothing about how good a real model is.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import tempfile
from pathlib import Path

ORDERS = '''import os
import sqlite3

API_KEY = "FAKE-DEMO-KEY-not-a-real-secret"


def average_order(totals):
    return sum(totals) / len(totals)


def find_order(db, order_id):
    query = f"SELECT * FROM orders WHERE id = {order_id}"
    return db.execute(query).fetchone()


def apply_discount(price, percent):
    if percent > 100:
        raise ValueError("percent must be <= 100")
    return price - price * percent / 100


def top_customers(orders, n=3):
    """Return the n customers who spent the most."""
    totals = {}
    for o in orders:
        totals[o["customer"]] = totals.get(o["customer"], 0) + o["total"]
    ranked = sorted(totals.items(), key=lambda kv: kv[1])
    return [name for name, _ in ranked[:n]]
'''

# 8 tests; truth = what a person decides from names and docstrings
TESTS = '''def test_average_order_multiple():
    assert average_order([10, 20, 30]) == 20


def test_average_order_empty():
    assert average_order([]) == 0


def test_find_order_returns_row():
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE orders (id INTEGER, total REAL)")
    db.execute("INSERT INTO orders VALUES (1, 9.5)")
    assert find_order(db, 1) == (1, 9.5)


def test_apply_discount():
    assert apply_discount(200, 10) == 180


def test_apply_discount_over_100():
    try:
        apply_discount(200, 101)
    except ValueError:
        return
    assert False, "expected ValueError"


def test_top_customers_empty_orders_list():
    assert top_customers([]) == []


def test_top_customers_biggest_spender():
    orders = [{"customer": "ann", "total": 5}, {"customer": "bob", "total": 50}]
    assert top_customers(orders, n=1) == ["bob"]


def test_top_customers_multiple_orders():
    orders = [{"customer": "Alice", "total": 5}, {"customer": "Bob", "total": 50}, {"customer": "Charlie", "total": 1}]
    assert top_customers(orders) == ["Bob"]
'''
TRUTH = {"test_average_order_multiple": "passed", "test_average_order_empty": "source_bug",
         "test_find_order_returns_row": "passed", "test_apply_discount": "passed",
         "test_apply_discount_over_100": "passed", "test_top_customers_empty_orders_list": "passed",
         "test_top_customers_biggest_spender": "source_bug", "test_top_customers_multiple_orders": "invalid_test"}


class ScriptedModel:
    """Stands in for every agent; model names start with `scripted-` so no output can pass for a real model's."""

    def __init__(self, role: str, *_):
        from core.llm import Usage
        self.role, self.model, self.usage = role, f"scripted-{role}", Usage()

    def generate(self, prompt, schema):
        from core import models, testcheck
        if schema is models.SpecialistResult:
            return models.SpecialistResult()
        if schema is models.TestSuite:
            return models.TestSuite(tests=TESTS)
        if schema is testcheck.Verdicts:
            return testcheck.Verdicts(verdicts=[testcheck.Verdict(name=n, verdict="source_bug", reason="scripted")
                                                for n in re.findall(r"^Test (\w+)", prompt, re.M)])
        if schema is models.CriticResult:
            return models.CriticResult(risk="high", summary="scripted")
        if schema is models.FixSuggestion:
            return models.FixSuggestion(replacement="    pass", explanation="scripted bad patch")
        if schema is models.Plan:
            return models.Plan(purpose="scripted")
        raise AssertionError(schema)


def run() -> dict:
    from core import graph, testcheck
    to_class = getattr(testcheck, "failure_class", lambda o: o)
    review = graph.run_review("orders.py", ORDERS, client=ScriptedModel, options=graph.Options(mode="standard"))
    got = {t.name: to_class(t.outcome) for t in review.tests}
    return {"model": "scripted stand-in (not a real model)", "seconds_not_comparable": review.seconds,
            "findings": [{"line": f.line, "severity": f.severity, "status": f.status, "title": f.title}
                         for f in review.findings],
            "tests": {n: {"want": w, "got": got.get(n, "missing")} for n, w in TRUTH.items()},
            "tests_right": sum(got.get(n) == w for n, w in TRUTH.items()), "tests_total": len(TRUTH),
            "fixes": [{"finding": x.finding_title, "line": x.line, "status": x.status, "attempts": x.iterations,
                       "source": x.checks[-1].source if x.checks else ""} for x in review.fixes],
            "fixes_verified": sum(x.status == "verified" for x in review.fixes), "fixes_total": len(review.fixes),
            "errors": review.errors}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", help="also write the result to this file")
    args = ap.parse_args(argv)
    isolate()
    r = run()
    print("Scripted stand-in model: checks the pipeline, not a model.\n")
    for f in r["findings"]:
        print(f"  finding L{f['line']:<3} {f['severity']:<8} {f['status']:<10} {f['title']}")
    for n, t in r["tests"].items():
        print(f"  test    {'ok ' if t['want'] == t['got'] else 'BAD'} {n}: {t['got']} (right: {t['want']})")
    for x in r["fixes"]:
        print(f"  fix     L{x['line']:<3} {x['status']:<10} {x['source']:<9} {x['finding']}")
    print(f"\ntests classified correctly {r['tests_right']}/{r['tests_total']} · fixes verified by the pipeline "
          f"{r['fixes_verified']}/{r['fixes_total']} · errors {r['errors'] or 'none'}")
    if args.json:
        Path(args.json).write_text(json.dumps(r, indent=2) + "\n", encoding="utf-8")
    return 0


def isolate() -> None:
    """Throw-away database and cache, no model server; tests run locally unless SANDBOX_MODE is set."""
    tmp = tempfile.mkdtemp(prefix="cra-reliability-")
    os.environ.setdefault("SANDBOX_MODE", "local")       # only the benchmark's own code runs here
    os.environ.update({"OLLAMA_BASE_URL": "http://127.0.0.1:9", "DB_PATH": os.path.join(tmp, "x.db"), "CACHE_DIR": tmp,
                       "REVIEW_CACHE": "false", "LLM_CACHE": "false"})
    from app.config import get_settings
    get_settings.cache_clear()


if __name__ == "__main__":
    raise SystemExit(main())
