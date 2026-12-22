"""Follow-up of three laptop reviews of orders.py (two deep, one standard), reported 2026-12-22. One section per issue."""
import sqlite3

import pytest

from core import fixes, patchrules, policy, prompts, static
from core.models import Finding, FixSuggestion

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


def b608(code=ORDERS, name="orders.py"):
    found = policy.apply(static.analyze(name, "python", code)[0], name, code)
    return next(f for f in found if f.rule_id == "bandit:B608")


# ---------------- 1. SQL injection fix ----------------

def check_sql(replacement):
    f = fixes.fix_span(b608(), ORDERS)
    return fixes.validate(filename="orders.py", language="python", code=ORDERS, finding=f, replacement=replacement,
                          before_facts=fixes.facts("orders.py", "python", ORDERS), tests_before=[], test_source="",
                          repo_dir=None, iteration=1, source="fix agent")[0]


def test_b608_is_repaired_by_code_and_the_result_works():
    def no_model():
        raise AssertionError("the SQL fix must not need a model")
    fx = fixes.propose(filename="orders.py", language="python", code=ORDERS, finding=b608(), tests=[], test_source="",
                       repo_dir=None, before_facts=fixes.facts("orders.py", "python", ORDERS), client=no_model)
    assert fx.status == "verified" and fx.checks[0].source == "rule"
    assert '+    query = "SELECT * FROM orders WHERE id = ?"' in fx.diff
    assert "+    return db.execute(query, (order_id,)).fetchone()" in fx.diff
    ns = {}
    exec(fixes.apply_patch(ORDERS, fx.line, fx.end_line, fx.replacement).replace("import os", ""), ns)  # noqa: S102
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE orders (id INTEGER)")
    db.execute("INSERT INTO orders VALUES (7)")
    assert ns["find_order"](db, 7) == (7,) and ns["find_order"](db, "7 OR 1=1") is None


@pytest.mark.parametrize("query,call,reason", [
    ("f'SELECT * FROM orders WHERE id = ?'", "query", "still an f-string"),               # the patch from the laptop
    ("f'SELECT * FROM orders WHERE id = ?'", "query, (order_id,)", "still an f-string"),
    ("'SELECT * FROM orders WHERE id = ?'", "query", "gets no values"),                    # were "verified" before
    ("'SELECT * FROM orders WHERE id = 1'", "query", "no longer reaches"),
    ("'SELECT * FROM orders WHERE id = ?'", "query, (order_id, 1)", "2 value(s)"),
    ("'SELECT * FROM orders WHERE id = ?'", "query, (order_id)", "not a tuple")])
def test_incomplete_sql_patches_are_rejected(query, call, reason):
    chk = check_sql(f"    query = {query}\n    return db.execute({call}).fetchone()")
    assert chk.verdict == "failed" and any(reason in r for r in chk.rejected), chk


@pytest.mark.parametrize("body", [
    "    query = 'SELECT * FROM orders WHERE id = ?'\n    return db.execute(query, (order_id,)).fetchone()",
    "    return db.execute('SELECT * FROM orders WHERE id = ?', [order_id]).fetchone()",
    "    params = (order_id,)\n    return db.execute('SELECT * FROM orders WHERE id = ?', params).fetchone()",
    "    return db.execute('SELECT * FROM orders WHERE id = :id', {'id': order_id}).fetchone()"])
def test_correct_sql_patches_are_accepted(body):
    chk = check_sql(body)
    assert chk.verdict == "verified" and not chk.rejected, chk.errors


def test_sql_check_for_other_languages():
    code = 'function find(db, id) {\n  return db.query("SELECT * FROM t WHERE id = " + id);\n}\n'
    f = Finding(agent="Static: rules", line=2, end_line=2, severity="high", title="SQL built from string values", message="",
                status="supported", category="sql")

    def bad(line):
        return patchrules.violations(code, code.replace('db.query("SELECT * FROM t WHERE id = " + id)', line), f, "javascript")
    assert bad("db.query(`SELECT * FROM t WHERE id = ${id}`)") and bad('db.query("SELECT * FROM t WHERE id = ?")')
    assert bad('db.query("SELECT * FROM t WHERE id = ?", [id])') == []


def test_fix_prompt_shows_worked_sql_examples_only_for_sql():
    text = prompts.fix_prompt("orders.py", "python", ORDERS, b608())
    assert "RIGHT" in text and "(name,)" in text and "still an f-string" in text
    other = Finding(agent="x", line=8, end_line=8, severity="low", title="Unused import 'os'", message="", status="confirmed")
    assert "RIGHT" not in prompts.fix_prompt("orders.py", "python", ORDERS, other)
    assert "PreparedStatement" in prompts.fix_prompt("A.java", "java", ORDERS, b608())


def test_rejected_sql_patch_reaches_the_fix_model_as_evidence():
    """When the code-written repair does not fit, the model gets the exact reason and a second try."""
    class Model:
        model, seen = "qwen2.5-coder:3b", []
        answers = ["    query = f'SELECT * FROM orders WHERE id = ?'\n    return db.execute(query).fetchone()",
                   "    query = 'SELECT * FROM orders WHERE id = ?'\n    return db.execute(query, (order_id,)).fetchone()"]

        def generate(self, prompt, schema):
            self.seen.append(prompt)
            return FixSuggestion(replacement=self.answers[len(self.seen) - 1], explanation="", regression_risk="low")
    code = ORDERS.replace("import sqlite3\n", "")                # the driver is not visible: no code-written repair
    f = b608(code)
    from core import repairs
    real, m = repairs.analyze, Model()
    try:
        repairs.analyze = lambda *a, **k: repairs.Analysis("model", "SQL injection")
        fx = fixes.propose(filename="orders.py", language="python", code=code, finding=f, tests=[], test_source="",
                           repo_dir=None, before_facts=fixes.facts("orders.py", "python", code), client=lambda: m)
    finally:
        repairs.analyze = real
    assert fx.status == "verified" and fx.iterations == 2
    assert "still an f-string" in m.seen[1]
