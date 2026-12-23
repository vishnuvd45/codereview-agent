"""Regressions from the laptop review of the orders.py sample (2026-12-09, standard mode, real Ollama models).

1. No agent found that top_customers() returns the customers who spent the LEAST (ascending sort, then [:n]);
   tests that expected ['Bob'] from a call asking for n=3 were judged source bugs.
3. The file had an f-string SQL query and a hardcoded key but was routed as risk 'normal' (security on 3B).
5. Unproven AI findings stayed at medium although passing generated tests contradicted them.
"""
from core import routing, static, testcheck, verify
from core.models import Finding, TestResult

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


def _sort_findings(code):
    found, _, _ = static.analyze_with_status("t.py", "python", code)
    return [f for f in found if f.rule_id == "rules:sort-direction"]


# ---------- 1a. sort direction rule ----------

def test_ascending_sort_in_a_top_function_is_found_with_a_fix():
    [f] = _sort_findings(ORDERS)
    assert f.line == 27 and f.severity == "medium" and f.status == "supported"
    assert f.fix == "    ranked = sorted(totals.items(), key=lambda kv: kv[1], reverse=True)"
    assert verify.category(f) == "sortorder"


def test_correct_or_undecidable_sorts_are_not_flagged():
    ok_desc = ORDERS.replace("key=lambda kv: kv[1])", "key=lambda kv: kv[1], reverse=True)")
    negated = ORDERS.replace("key=lambda kv: kv[1])", "key=lambda kv: -kv[1])")
    tail = ORDERS.replace("ranked[:n]", "ranked[-n:]")
    smallest = ORDERS.replace("spent the most", "spent the least").replace("top_customers", "bottom_customers")
    flag = ORDERS.replace("key=lambda kv: kv[1])", "key=lambda kv: kv[1], reverse=desc)")
    no_promise = ORDERS.replace('    """Return the n customers who spent the most."""\n', "").replace("top_customers", "customers")
    for code in (ok_desc, negated, tail, smallest, flag, no_promise):
        assert _sort_findings(code) == []


def test_descending_sort_where_the_smallest_is_promised_is_flagged():
    code = 'def cheapest(items, n=2):\n    """Return the n cheapest items."""\n' \
           '    return sorted(items, reverse=True)[:n]\n'
    [f] = _sort_findings(code)
    assert "descending" in f.message and f.fix == ""


# ---------- 1b. test expectations that contradict the call's own n ----------

def _failed(name, call, left, right):
    return TestResult(name=name, ok=False, outcome="inconclusive",
                      error=f"AssertionError: assert failed [check: {call} == {right} -> left {left}, right {right}]")


def test_count_contradicting_expectations_are_invalid_tests():
    rs = [_failed("test_multi", "top_customers(orders)", ['Charlie', 'Alice', 'Bob'], ['Bob']),
          _failed("test_more_than_exist", "top_customers(orders, n=3)", ['Alice', 'Bob'], ['Bob']),
          _failed("test_positional", "top_customers(orders, 2)", ['Alice', 'Bob'], ['Bob'])]
    testcheck.check_contracts(rs, ORDERS)
    assert [r.outcome for r in rs] == ["invalid_test"] * 3
    assert "n=3" in rs[0].reason and "returned 3" in rs[0].reason


def test_content_mismatches_still_go_to_the_judge():
    rs = [_failed("test_order", "top_customers(orders)", ['Charlie', 'Alice', 'Bob'], ['Bob', 'Alice', 'Charlie']),
          _failed("test_n1", "top_customers(orders, n=1)", ['Charlie'], ['Bob']),
          _failed("test_too_many", "top_customers(orders, n=1)", ['Charlie', 'Alice'], ['Bob']),
          _failed("test_other_fn", "average_order([1, 2])", [1], [])]
    testcheck.check_contracts(rs, ORDERS)
    assert [r.outcome for r in rs] == ["inconclusive"] * 4


# ---------- 3. routing risk ----------

def test_sql_in_a_variable_or_a_hardcoded_key_routes_as_high_risk():
    assert routing.risk_of(ORDERS) == "high"
    assert routing.risk_of('def q(db, i):\n    sql = "SELECT * FROM t WHERE id = " + str(i)\n    return db.execute(sql)\n') == "high"
    assert routing.risk_of('KEY_ID = 3\nAPI_KEY = "a8Fk29dLq0Zx"\n') == "high"
    assert routing.risk_of("def add(a, b):\n    return a + b\n") == "normal"
    assert routing.risk_of('API_KEY = "your-api-key"\n') == "normal"
    assert routing.resolve("security", "standard", routing.risk_of(ORDERS)) == routing.tier_models()["large"]


def test_static_security_facts_raise_the_risk():
    sql = Finding(agent="Static: bandit", line=12, end_line=12, severity="high", title="SQL injection",
                  message="string-based query construction", status="confirmed")
    unused = Finding(agent="Static: ruff", line=1, end_line=1, severity="low", title="Unused import 'os'",
                     message="", status="confirmed")
    assert routing.escalated_risk("normal", [unused]) == ("normal", "")
    risk, why = routing.escalated_risk("normal", [unused, sql])
    assert risk == "high" and "line 12" in why
    assert routing.escalated_risk("high", [sql]) == ("high", "")


# ---------- 5. unproven findings ----------

def _ai(title, line, end, sev="medium", status="unverified", agent="Bug hunter"):
    return Finding(agent=agent, line=line, end_line=end, severity=sev, title=title, message="", status=status)


def test_unproven_findings_contradicted_by_a_passing_test_are_removed_others_lowered():
    tests = [TestResult(name="test_top_customers_empty_orders_list", ok=True, outcome="passed"),
             TestResult(name="test_apply_discount_negative_percent", ok=True, outcome="passed")]
    findings = [_ai("Empty List Handling", 24, 28, agent="Performance"),
                _ai("Invalid Input Handling", 17, 18),
                _ai("SQL Injection Vulnerability", 12, 12, sev="critical", status="supported", agent="Security"),
                _ai("Unused import 'os'", 1, 1, sev="low", status="confirmed", agent="Static: ruff"),
                _ai("Looks odd", 8, 8, sev="low")]
    kept, removed = verify.settle_unproven(findings, tests, "", ORDERS)
    assert [r.title for r in removed] == ["Empty List Handling"]
    assert "test_top_customers_empty_orders_list" in removed[0].reason and removed[0].reason.startswith("rejected: ")
    by = {f.title: f for f in kept}
    assert by["Invalid Input Handling"].severity == "low" and "lowered from medium" in by["Invalid Input Handling"].evidence
    assert by["SQL Injection Vulnerability"].severity == "critical"     # supported: untouched
    assert by["Unused import 'os'"].severity == "low" and by["Looks odd"].severity == "low"
    assert by["Looks odd"].evidence == ""                                # already low: no note


def test_a_failing_or_unrelated_test_does_not_remove_a_finding():
    tests = [TestResult(name="test_top_customers_empty_orders_list", ok=False, outcome="source_bug"),
             TestResult(name="test_average_order_empty", ok=True, outcome="passed")]
    kept, removed = verify.settle_unproven([_ai("Empty List Handling", 24, 28)], tests, "", ORDERS)
    assert removed == [] and kept[0].severity == "low"


# ---------- end to end through the graph (stub model, local sandbox) ----------

def test_orders_review_end_to_end():
    from core import graph
    from core.llm import Usage
    from core.models import CriticFinding, CriticResult, RawFinding, SpecialistResult, TestSuite
    from core.testcheck import Verdict, Verdicts

    tests_src = (
        "def test_average_order_empty_list_raises_error():\n    assert average_order([]) == 0\n\n"
        "def test_top_customers_empty_orders_list():\n    assert top_customers([]) == []\n\n"
        "def test_top_customers_multiple_orders():\n"
        "    orders = [{'customer': 'Alice', 'total': 5}, {'customer': 'Bob', 'total': 50},"
        " {'customer': 'Charlie', 'total': 1}]\n"
        "    assert top_customers(orders) == ['Bob']\n")

    class Stub:
        def __init__(self, role):
            self.role, self.model, self.usage = role, f"stub-{role}", Usage()

        def generate(self, prompt, schema):
            if schema is SpecialistResult and "Bug hunter" in prompt:
                return SpecialistResult(findings=[RawFinding(line=24, end_line=28, severity="medium",
                                                             title="Empty List Handling", message="no empty check")])
            if schema is SpecialistResult:
                return SpecialistResult()
            if schema is TestSuite:
                return TestSuite(tests=tests_src)
            if schema is Verdicts:   # a wrong judge: calls every failure a source bug
                return Verdicts(verdicts=[Verdict(name="test_top_customers_multiple_orders", verdict="source_bug",
                                                  reason="wrong")])
            if schema is CriticResult:
                return CriticResult(risk="medium", summary="s", kept=[CriticFinding(
                    agent="Bug hunter", line=24, end_line=28, severity="medium", title="Empty List Handling",
                    message="no empty check")], removed=[])
            raise AssertionError(schema)

    events = []
    review = graph.run_review("orders.py", ORDERS, emit=events.append, client=Stub,
                              options=graph.Options(mode="standard", use_fixes=False))
    outcomes = {t.name: t.outcome for t in review.tests}
    assert outcomes["test_top_customers_multiple_orders"] == "invalid_test"   # n=3, 3 returned, 1 expected
    assert outcomes["test_top_customers_empty_orders_list"] == "passed"
    titles = [f.title for f in review.findings]
    assert "Sort order is the opposite of what the function promises" in titles
    assert "Empty List Handling" not in titles
    assert any(r.title == "Empty List Handling" and "passing test" in r.reason for r in review.removed)
    # orders.py is high risk before any model runs, so no escalation is needed or logged
    assert not any(e.get("tag") == "routing" and "raised" in e.get("msg", "") for e in events)


# ---------- answers cut off at the output cap are not retried ----------

def test_answer_cut_off_at_the_cap_is_not_retried(monkeypatch):
    """Laptop, deep mode, 2026-12-09: 'qwen2.5-coder:3b gave no valid answer after 3 tries: answer cut off at 4096
    output tokens; retrying with 4096' — the same 4096-token request was sent again, wasting ~260 s."""
    import httpx
    import pytest

    from core import llm
    from core.models import TestSuite

    class Resp:
        status_code, text = 200, ""

        def json(self):
            return {"message": {"content": '{"tests": "def test_a():\\n    assert'}, "done_reason": "length"}

        def raise_for_status(self):
            pass

    limits = []

    def post(url, json=None, timeout=None, **kw):
        if url.endswith("/api/chat"):
            limits.append(json["options"]["num_predict"])
            return Resp()
        raise httpx.ConnectError("no unload in this test")
    monkeypatch.setattr(llm.httpx, "post", post)
    client = llm.OllamaClient(model="m", base_url="http://x", max_output=2500, unload_on_switch=False)
    with pytest.raises(llm.LLMError, match="cap"):
        client.generate("write tests", TestSuite)
    assert limits == [2500, 4096]       # doubled once, then stopped: never the same 4096 request again


# ---------- fixes written by code (laptop run 2026-12-09, after the first fixes) ----------

def _finding(title, line, end, sev="high", agent="Static: bandit", status="confirmed", fix=""):
    from core import policy
    f = Finding(agent=agent, line=line, end_line=end, severity=sev, title=title, message=title, status=status, fix=fix)
    return policy.apply([f], "orders.py", ORDERS)[0]


def _repair(f, code):
    from core import repairs
    return repairs.analyze(f, code, "python", "orders.py")


def test_sql_fstring_gets_a_parameterized_fix_without_a_model():
    f = _finding("Possible SQL injection vector through string-based query construction", 12, 12)
    assert ('    query = "SELECT * FROM orders WHERE id = ?"\n'
            '    return db.execute(query, (order_id,)).fetchone()\n') in _repair(f, ORDERS).patched
    pg = ORDERS.replace("import sqlite3", "import psycopg2").replace("id = {order_id}", "id = '{order_id}' AND a = {a.b}")
    assert "id = %s AND a = %s" in _repair(f, pg).patched and "(order_id, a.b)" in _repair(f, pg).patched
    expr = ORDERS.replace("{order_id}", "{order_id + 1}")
    assert "db.execute(query, (order_id + 1,))" in _repair(f, expr).patched      # an expression is a value like any other


def test_division_by_len_needs_a_documented_result_for_empty_input():
    """Reliability program, phase 2: the result for empty input comes from a contract, never from a guess."""
    f = _finding("Division by Zero Error", 8, 8, agent="Bug hunter")
    assert _repair(f, ORDERS).decision == "abstain"
    documented = ORDERS.replace("def average_order(totals):", 'def average_order(totals):\n    """Average, or 0 for an empty list."""')
    f = _finding("Division by Zero Error", 9, 9, agent="Bug hunter")
    assert ("    if len(totals) == 0:\n        return 0\n    return sum(totals) / len(totals)\n") in _repair(f, documented).patched


def test_rule_fixes_are_verified_and_need_no_fix_model(tmp_path):
    from core import fixes
    from core.models import TestResult as TR
    tests_src = "def test_empty():\n    assert average_order([]) == 0\n"
    documented = ORDERS.replace("def average_order(totals):", 'def average_order(totals):  # 0 for []\n    """Average, or 0 for an empty list."""')
    for f in (_finding("Possible SQL injection vector through string-based query construction", 13, 13),
              _finding("Division by Zero Error", 9, 9, agent="Bug hunter")):
        def no_model():
            raise AssertionError("the fix model must not be called")
        fx = fixes.propose(filename="orders.py", language="python", code=documented, finding=f,
                           tests=[TR(name="test_empty", ok=False, outcome="source_bug")], test_source=tests_src,
                           repo_dir=None, before_facts=fixes.facts("orders.py", "python", documented), client=no_model)
        assert fx.status == "verified" and fx.checks[0].source == "rule", (f.title, fx.reason)


def test_free_fixes_do_not_use_up_the_fix_limit():
    from core import fixes
    sql = _finding("Possible SQL injection vector through string-based query construction", 12, 12, sev="critical")
    secret = _finding("Hardcoded secret", 4, 4, agent="Static: rules", status="supported")
    other = _finding("Division by Zero Error", 8, 8, agent="Bug hunter")
    [sort] = _sort_findings(ORDERS)
    vague = _finding("Unchecked customer key", 25, 25, agent="Bug hunter", status="supported", sev="medium")
    every = [sql, secret, other, sort, vague]
    # default limit 3: the finding that needs the model (vague), the free fixes, and the abstention on the division
    assert set(map(id, fixes.candidates(every, [], 3, ORDERS))) == set(map(id, every))
    # limit 1: one that needs the model + every fix written by code + one that is reported without a patch
    got = fixes.candidates([*every, _finding("Unchecked name", 27, 27, agent="Bug hunter", status="supported", sev="medium")], [], 1, ORDERS)
    assert got[0] is vague and len(got) == 5 and {id(f) for f in got} == {id(f) for f in every}
    assert fixes.candidates(every, [], 0, ORDERS) == []
    assert fixes.candidates([sql, secret], [], 1) == [sql]                               # old call: unchanged
