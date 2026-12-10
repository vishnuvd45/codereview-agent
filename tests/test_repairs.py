"""Fix Agent reliability: analysis gate, code-written repairs, patch rejection, attempts. The benchmark is in
evals/reliability (score_repair); these tests cover the mandatory cases and the limits of each repair."""
import sqlite3

import pytest

from core import fixes, patchrules, policy, repairs, sandbox, verify
from core.models import Finding, FixSuggestion, TestResult
from core.testvalidity import run_validated

SQL = "Possible SQL injection vector through string-based query construction"


def finding(code, at, title, status="confirmed", agent="Static: bandit", severity="high", filename="app.py"):
    [ln] = [i for i, l in enumerate(code.split("\n"), 1) if at in l]
    f = Finding(agent=agent, line=ln, end_line=ln, severity=severity, title=title, message=title, status=status)
    f = policy.apply([f], filename, code)[0]
    f.status = status
    return f


def analyze(code, at, title, filename="app.py", **kw):
    return repairs.analyze(finding(code, at, title, filename=filename, **kw), code, "python", filename)


def patched(code, at, title, **kw):
    a = analyze(code, at, title, **kw)
    assert a.decision == "repair", a.reason
    compile(a.patched, "x.py", "exec")
    return a.patched


class Model:
    """Scripted stand-in for the fix model."""
    model = "scripted-fix"

    def __init__(self, *answers):
        self.answers, self.prompts = list(answers), []

    def generate(self, prompt, schema):
        self.prompts.append(prompt)
        return FixSuggestion(replacement=self.answers.pop(0), explanation="scripted", regression_risk="low")


def propose(code, f, tests="", client=None, filename="app.py", repo_dir=None, language="python"):
    results, source = [], ""
    if tests:
        run = run_validated(code, tests, language)
        results, source = run.results, run.tests
        verify.attach_test_evidence([f], results, source, code)
    return fixes.propose(filename=filename, language=language, code=code, finding=f, tests=results, test_source=source, repo_dir=repo_dir,
                         before_facts=fixes.facts(filename, language, code), client=(lambda: client) if client else None)


# ---------------- mandatory cases of the program ----------------

AVERAGE = 'def average_order(totals):\n    """Return the average order value{contract}."""\n    return sum(totals) / len(totals)\n'


@pytest.mark.parametrize("contract,empty", [(", or 0 for an empty list", 0), (", or None for an empty list", None),
                                            (". Returns 0.0 if totals is empty", 0.0)])
def test_average_order_nonempty_preserved_and_empty_per_contract(contract, empty):
    code = AVERAGE.format(contract=contract)
    ns = {}
    exec(patched(code, "return sum", "Division by zero on empty input"), ns)  # noqa: S102 - our own repair
    assert ns["average_order"]([10, 20, 60]) == 30 and ns["average_order"]([7]) == 7
    assert ns["average_order"]([]) == empty and type(ns["average_order"]([])) is type(empty)
    assert "    return sum(totals) / len(totals)\n" in patched(code, "return sum", "Division by zero on empty input")   # untouched


def test_average_order_without_a_contract_abstains_even_when_a_generated_test_guesses_zero():
    code = "def average_order(totals):\n    return sum(totals) / len(totals)\n"
    fx = propose(code, finding(code, "return sum", "Division by zero on empty input", agent="Static: rules"),
                 "def test_average_order_empty():\n    assert average_order([]) == 0\n", client=Model("    return 0"))
    assert fx.status == "abstained" and "0, None, or an error" in fx.reason and fx.diff == "" and fx.checks == []


def test_average_order_uses_an_existing_test_of_the_repository_as_contract(tmp_path):
    code = "def average_order(totals):\n    return sum(totals) / len(totals)\n"
    (tmp_path / "test_orders.py").write_text("from orders import average_order\n\n\ndef test_empty():\n    assert average_order([]) == 0\n")
    a = repairs.analyze(finding(code, "return sum", "Division by zero on empty input"), code, "python", "orders.py", str(tmp_path))
    assert a.decision == "repair" and "return 0\n" in a.patched and "existing test" in a.expected


FIND = 'import sqlite3\n\n\ndef find_order(db, order_id):\n    query = f"SELECT * FROM orders WHERE id = {order_id}"\n    return db.execute(query).fetchone()\n'


def test_find_order_binds_the_value_and_keeps_valid_results():
    after = patched(FIND, "query = f", SQL)
    assert 'query = "SELECT * FROM orders WHERE id = ?"' in after and "db.execute(query, (order_id,)).fetchone()" in after
    ns = {}
    exec(after, ns)  # noqa: S102 - our own repair
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE orders (id INTEGER, total REAL)")
    db.executemany("INSERT INTO orders VALUES (?, ?)", [(1, 9.5), (2, 3.0)])
    assert ns["find_order"](db, 1) == (1, 9.5) and ns["find_order"](db, 2) == (2, 3.0) and ns["find_order"](db, 3) is None
    assert ns["find_order"](db, "7 OR 1=1") is None                      # data, not SQL
    assert propose(FIND, finding(FIND, "query = f", SQL)).status == "verified"


def test_credential_has_no_embedded_value_and_no_fallback():
    code = 'API_KEY = "k7Fq29xLm4Tz8QwP"\n\n\ndef headers():\n    return {"key": API_KEY}\n'
    f = finding(code, "API_KEY = ", "Hardcoded secret", status="supported", agent="Static: rules")
    fx = propose(code, f, "def test_headers():\n    assert list(headers()) == ['key']\n")
    assert fx.status == "verified" and fx.requires_env == ["API_KEY"] and fx.regression_risk == "medium"
    assert '+API_KEY = os.environ["API_KEY"]' in fx.diff and "+import os" in fx.diff and "does not start" in fx.explanation
    assert len(fx.edits) == 1 and fx.checks[0].tests_after["passed"] == 1        # the patched copy ran with a stand-in value
    for bad in ('API_KEY = os.getenv("API_KEY", "k7Fq29xLm4Tz8QwP")', 'API_KEY = os.environ.get("API_KEY") or "k7Fq29xLm4Tz8QwP"',
                'API_KEY = os.getenv("API_KEY", "changed-Value-1")', 'API_KEY = "k7Fq29xL" + "m4Tz8QwP"',
                'API_KEY = "".join(["k7Fq29xL", "m4Tz8QwP"])', 'import base64\nAPI_KEY = base64.b64decode("azdGcTI5eExtNFR6OFF3UA==").decode()',
                'API_KEY = "PwQ8zT4mLx92qF7k"[::-1]', "API_KEY = 'k7Fq29xLm4Tz8QwP'  # nosec"):
        assert patchrules.violations(code, code.replace('API_KEY = "k7Fq29xLm4Tz8QwP"', bad), f, "python"), bad


def test_credential_configuration_note(tmp_path):
    (tmp_path / ".env.example").write_text("DB_URL=\n")
    note = fixes.env_note(str(tmp_path), ["API_KEY"])
    assert "API_KEY is not mentioned in .env.example" in note and fixes.env_note(None, []) == ""
    (tmp_path / ".env.example").write_text("DB_URL=\nAPI_KEY=\n")
    assert "not mentioned" not in fixes.env_note(str(tmp_path), ["API_KEY"])


def test_top_customers_descending_and_respects_n():
    code = ('def top_customers(orders, n=3):\n    """Return the n customers who spent the most."""\n    totals = {}\n    for o in orders:\n'
            '        totals[o["customer"]] = totals.get(o["customer"], 0) + o["total"]\n'
            "    ranked = sorted(totals.items(), key=lambda kv: kv[1])\n    return [name for name, _ in ranked[:n]]\n")
    ns = {}
    exec(patched(code, "ranked = sorted", "Sort order is the opposite of what the function promises"), ns)  # noqa: S102 - our own repair
    orders = [{"customer": c, "total": t} for c, t in [("a", 1), ("b", 9), ("c", 5), ("d", 7)]]
    assert ns["top_customers"](orders) == ["b", "d", "c"] and ns["top_customers"](orders, 1) == ["b"] and len(ns["top_customers"](orders, 9)) == 4


# ---------------- SQL: drivers, shapes and limits ----------------

def sql_fn(body, head="import sqlite3\n"):
    return f"{head}\n\ndef f(db, a, b):\n{body}"


@pytest.mark.parametrize("line,want", [
    ('db.execute("SELECT * FROM t WHERE x = \'" + a + "\' AND y = " + str(b))', 'db.execute("SELECT * FROM t WHERE x = ? AND y = ?", (a, b))'),
    ("db.execute('SELECT * FROM t WHERE x = %s AND y = %d' % (a, b))", "db.execute('SELECT * FROM t WHERE x = ? AND y = ?', (a, b))"),
    ('db.execute("SELECT * FROM t WHERE x = {1} OR y = {0}".format(a, b))', 'db.execute("SELECT * FROM t WHERE x = ? OR y = ?", (b, a))'),
    ('db.execute(f"SELECT * FROM t WHERE x LIKE \'{a}%\'")', 'db.execute("SELECT * FROM t WHERE x LIKE ?", (f"{a}%",))'),
    ('db.execute(f"SELECT * FROM t WHERE x > {b + 1} LIMIT {len(a)}")', 'db.execute("SELECT * FROM t WHERE x > ? LIMIT ?", (b + 1, len(a)))'),
    ('db.execute(f"INSERT INTO t (x, y) VALUES (\'{a}\', {b})")', 'db.execute("INSERT INTO t (x, y) VALUES (?, ?)", (a, b))'),
    ('db.execute(f"UPDATE t SET x = {a}, y = \'{b}\' WHERE z = ?", (a,))', 'db.execute("UPDATE t SET x = ?, y = ? WHERE z = ?", (a, b, a))')])
def test_sql_shapes(line, want):
    assert want in patched(sql_fn(f"    return {line}\n"), "return db", SQL)


def test_percent_s_driver_doubles_literal_percent_signs():
    code = sql_fn("    cur = db.cursor()\n    cur.execute(f\"SELECT * FROM t WHERE x LIKE 'a%' AND y = {a}\")\n    return cur.fetchall()\n", "import psycopg2\n")
    assert "cur.execute(\"SELECT * FROM t WHERE x LIKE 'a%%' AND y = %s\", (a,))" in patched(code, "cur.execute", SQL)


@pytest.mark.parametrize("line,reason", [
    ('db.execute(f"SELECT * FROM {a} WHERE x = 1")', "name"), ('db.execute(f"SELECT {a} FROM t")', "name"),
    ('db.execute(f"SELECT * FROM t ORDER BY {a}")', "order"), ('db.execute(f"SELECT * FROM t ORDER BY x {a}")', "only values"),
    ('db.execute(f"SELECT * FROM t WHERE {a}")', "only values"), ('db.execute(f"SELECT * FROM t WHERE x IN ({a})")', "IN"),
    ('db.execute(f"SELECT * FROM log_{a} WHERE x = {b}")', "name"), ('db.execute(f"SELECT * FROM t WHERE x = 1 {a}")', "only values")])
def test_sql_names_and_fragments_are_never_bound(line, reason):
    a = analyze(sql_fn(f"    return {line}\n"), "return db", SQL)
    assert a.decision == "abstain" and reason.lower() in a.reason.lower(), a.reason


def test_sql_fragment_in_a_local_variable_abstains():
    code = sql_fn('    tail = " AND y = 1" if b else ""\n    return db.execute("SELECT * FROM t WHERE x = " + tail).fetchall()\n')
    assert analyze(code, "return db", SQL).decision == "abstain"


def test_unknown_driver_abstains_and_the_repository_can_answer(tmp_path):
    code = sql_fn('    return db.execute(f"SELECT * FROM t WHERE x = {a}").fetchall()\n', "")
    assert "driver is not visible" in analyze(code, "return db", SQL).reason
    (tmp_path / "db.py").write_text("import pymysql\n")
    a = repairs.analyze(finding(code, "return db", SQL), code, "python", "app.py", str(tmp_path))
    assert a.decision == "repair" and "x = %s" in a.patched
    (tmp_path / "old.py").write_text("import sqlite3\n")                 # two drivers: not known again
    assert repairs.analyze(finding(code, "return db", SQL), code, "python", "app.py", str(tmp_path)).decision == "abstain"


def test_query_built_in_steps_or_changed_values_go_to_the_model():
    steps = sql_fn('    q = f"SELECT * FROM t WHERE x = {a}"\n    if b:\n        q += " LIMIT 5"\n    return db.execute(q).fetchall()\n')
    assert analyze(steps, "q = f", SQL).decision == "model"
    moved = sql_fn('    q = f"SELECT * FROM t WHERE x = {a}"\n    a = 5\n    return db.execute(q).fetchall()\n')
    assert analyze(moved, "q = f", SQL).decision == "model"


# ---------------- other repairs: limits ----------------

@pytest.mark.parametrize("code,at,reason", [
    ('def f(a, b):\n    """Return a per b."""\n    return a / b\n', "return a", "documents"),
    ('def f(rows):\n    """Return 0 for an empty list."""\n    for r in rows:\n        r["share"] = r["n"] / len(rows)\n    return rows\n', 'r["share"]', "loop"),
    ('def f(xs):\n    """Return the mean, or 0 for an empty list."""\n    xs = [x for x in xs if x]\n    return sum(xs) / len(xs)\n', "return sum", "changed")])
def test_division_guard_is_not_added_where_it_does_not_fit(code, at, reason):
    a = analyze(code, at, "Division by zero")
    assert a.decision != "repair" and reason in a.reason, a.reason


def test_repeated_code_and_comments_survive_an_import_removal():
    code = "import os  # paths\nimport sys\n\n# entry point\nprint(sys.argv)\n"
    assert patched(code, "import os", "Unused import 'os'") == "import sys\n\n# entry point\nprint(sys.argv)\n"
    code = "from a import (b,\n               c, d)\n\nprint(b, d)\n"
    assert patched(code, "c, d", "Unused import 'c'") == "from a import (b,\n               d)\n\nprint(b, d)\n"
    code = "from typing import TYPE_CHECKING\n\nif TYPE_CHECKING:\n    import decimal\n"
    assert "if TYPE_CHECKING:\n    pass\n" in patched(code, "import decimal", "Unused import 'decimal'")


@pytest.mark.parametrize("code,title_at", [
    ('AUTH_HEADER = "X-Auth-Token"\n', "AUTH"), ('TOKEN_URL = "https://a.b/token"\n', "TOKEN"), ('password_field = "login_password"\n', "password")])
def test_names_and_addresses_are_not_credentials(code, title_at):
    assert analyze(code, title_at, "Hardcoded secret").decision == "abstain"


def test_bytes_dict_and_comparison_credentials():
    assert 'os.environ["SECRET_KEY"].encode()' in patched('SECRET_KEY = b"9fJ3kQ0vB7yT"\n', "SECRET_KEY", "Hardcoded secret")
    assert '"password": os.environ["PASSWORD"],' in patched('import os\n\nCONFIG = {\n    "password": "T7w-granite-55",\n}\n', '"password"', "Hardcoded secret")
    assert 'return token == os.environ["TOKEN"]' in patched('def ok(token):\n    return token == "T7w-granite-55"\n', "return token", "Hardcoded secret")


def test_os_import_goes_below_docstring_future_and_shebang():
    code = '#!/usr/bin/env python\n"""Doc."""\nfrom __future__ import annotations\n\nAPI_KEY = "k7Fq29xLm4Tz8QwP"\n'
    out = patched(code, "API_KEY", "Hardcoded secret")
    assert out.startswith('#!/usr/bin/env python\n"""Doc."""\nfrom __future__ import annotations\n\nimport os\n')


def test_documented_limits_become_checks_only_when_they_are_understood():
    code = 'def f(month):\n    """Return a name.\n\n    Raises ValueError if month is not between 1 and 12.\n    """\n    return "x" * month\n'
    out = patched(code, "return", "'month' is never validated")
    assert "    if not 1 <= month <= 12:\n        raise ValueError(" in out
    vague = code.replace("month is not between 1 and 12", "the calendar is closed")
    assert analyze(vague, "return", "'month' is never validated").decision == "model"
    assert analyze('def f(m):\n    return m\n', "return", "'m' is never validated").decision == "abstain"


def test_resource_repair_keeps_results_and_abstains_when_the_handle_escapes():
    code = "def f(p):\n    h = open(p)\n    rows = [l.strip() for l in h]\n    h.close()\n    return rows\n"
    assert patched(code, "h = open", "File is never closed") == \
        "def f(p):\n    with open(p) as h:\n        rows = [l.strip() for l in h]\n    return rows\n"
    for body in ("    return (l for l in h)\n", "    return map(str, h)\n", "    cache.append(h)\n    return 1\n", "    r = reader(h)\n    return r\n"):
        a = analyze("def f(p, cache, reader):\n    h = open(p)\n" + body, "h = open", "File is never closed")
        assert a.decision == "abstain", body


def test_javascript_credential():
    code = 'const http = require("http");\nconst API_TOKEN = "v3-falcon-ridge-88";\nmodule.exports = { API_TOKEN };\n'
    f = finding(code, "API_TOKEN = ", "Hardcoded secret", status="supported", filename="a.js")
    a = repairs.analyze(f, code, "javascript", "a.js")
    assert "const API_TOKEN = process.env.API_TOKEN;\nif (!API_TOKEN) throw" in a.patched
    browser = code.replace("module.exports = { API_TOKEN };", "document.title = API_TOKEN;")
    assert repairs.analyze(f, browser, "javascript", "a.js").decision == "abstain"


def test_unproven_findings_are_never_patched():
    a = analyze(FIND, "query = f", SQL, status="unverified")
    assert a.decision == "abstain" and "not proven" in a.reason


def test_analysis_names_cause_expectation_and_impact():
    a = analyze(FIND, "query = f", SQL)
    assert a.function == "find_order" and a.root_cause and a.expected and a.existing and "read or change other data" in a.security_impact
    assert propose(FIND, finding(FIND, "query = f", SQL)).analysis.startswith("Cause: ")


# ---------------- patch rejection ----------------

BASE = '''import json


def save(store, key, value):
    """Store a value and return it."""
    data = json.dumps(value)
    store.put(key, data)
    if value is None:
        return None
    return value


def test_save():
    assert save
'''


@pytest.mark.parametrize("old,new,reason", [
    ("    return value\n", "", "return"), ("    store.put(key, data)\n", "", "removes calls"),
    ("data = json.dumps(value)", "data = json.dumps(value)  # nosec", "suppresses"), ("data = json.dumps(value)", "data = json.dumps(value)  # noqa: E501", "suppresses"),
    ("data = json.dumps(value)", "data = json.dumps(value)  # type: ignore", "suppresses"),
    ("    store.put(key, data)\n", "    try:\n        store.put(key, data)\n    except Exception:\n        return None\n", "hides errors"),
    ("    store.put(key, data)\n", "    try:\n        store.put(key, data)\n    except KeyError:\n        pass\n", "hides errors"),
    ("def save(store, key, value):", "def save(store, key):", "interface"), ("def save(store, key, value):", "def save(store, key, value, extra):", "interface"),
    ("import json\n", "import json\nimport leftpad\n", "dependency"), ("def test_save():\n    assert save\n", "", "removes a test"),
    ("def test_save():", "import pytest\n\n\n@pytest.mark.skip\ndef test_save():", "skips"),
    ("    data = json.dumps(value)\n    store.put(key, data)\n    if value is None:\n        return None\n    return value\n", "    pass\n", "empties")])
def test_forbidden_changes_are_rejected(old, new, reason):
    assert old in BASE
    f = Finding(agent="Bug hunter", line=8, end_line=8, severity="medium", title="Wrong result", message="m", status="confirmed")
    reasons = patchrules.violations(BASE, BASE.replace(old, new), f, "python")
    assert any(reason in r for r in reasons), reasons


def test_harmless_changes_are_accepted():
    f = Finding(agent="Bug hunter", line=8, end_line=8, severity="medium", title="Wrong result", message="m", status="confirmed")
    for old, new in (("    data = json", "    if key is None:\n        raise ValueError('key')\n    data = json"), ("value):", "value, ttl=0):"),
                     ("import json\n", "import json\nimport os\n")):
        assert patchrules.violations(BASE, BASE.replace(old, new), f, "python") == []
    assert patchrules.violations(BASE, BASE, f, "python", "--- a/x.py\n+++ b/other.py\n@@ -1 +1 @@\n")


def test_rejection_rules_for_other_languages():
    code = 'const KEY = "v3-falcon-ridge-88";\nfunction a(x) {\n  return x;\n}\n'
    f = Finding(agent="Static: rules", line=1, end_line=1, severity="high", title="Hardcoded secret", message="", status="supported")
    f.category = "secret"
    for bad in ('const KEY = process.env.KEY || "v3-falcon-ridge-88";', 'const KEY = process.env.KEY ?? "other-value-12";'):
        assert patchrules.violations(code, code.replace('const KEY = "v3-falcon-ridge-88";', bad), f, "javascript"), bad
    assert patchrules.violations(code, code.replace("  return x;\n", ""), f, "javascript")
    assert patchrules.violations(code, code.replace('"v3-falcon-ridge-88"', "process.env.KEY"), f, "javascript") == []


# ---------------- attempts ----------------

PICK = 'def last_price(prices):\n    """Return the final price.\n\n    >>> last_price([1, 2])\n    2\n    """\n    return prices[0]\n'
PICK_TEST = "def test_last_price():\n    assert last_price([1, 2]) == 2\n\n\ndef test_single():\n    assert last_price([4]) == 4\n"


def test_failed_attempts_are_fed_back_and_equivalent_repeats_are_not_run_again(monkeypatch):
    f = finding(PICK, "return prices", "Returns the wrong price", agent="Bug hunter")
    model = Model("    return prices[1]", "    return prices[ 1 ]   # second", "    return prices[-1]")
    runs = []
    real = sandbox.run_tests_report
    monkeypatch.setattr(sandbox, "run_tests_report", lambda *a, **k: runs.append(1) or real(*a, **k))
    fx = propose(PICK, f, PICK_TEST, client=model)
    assert fx.status == "verified" and fx.iterations == 3 and "+    return prices[-1]" in fx.diff
    assert [c.verdict for c in fx.checks] == ["failed", "failed", "verified"] and "same as an earlier" in fx.checks[1].errors[0]
    assert "test_single" in model.prompts[1] and len(runs) == 1 + 2           # the repeat cost no sandbox run
    assert "def test_last_price" in model.prompts[0] and "Analysis:" in model.prompts[0]


def test_three_bad_attempts_end_as_unresolved():
    f = finding(PICK, "return prices", "Returns the wrong price", agent="Bug hunter")
    fx = propose(PICK, f, PICK_TEST, client=Model("    pass", "    return 2  # noqa", "    return None"))
    assert fx.status == "failed" and fx.iterations == 3 and fx.reason.startswith("unresolved, needs human review")
    assert all(c.verdict == "failed" for c in fx.checks) and fx.checks[0].rejected and fx.checks[1].rejected


def test_abstained_findings_need_no_model_and_do_not_use_the_limit():
    code = FIND + "\n\ndef avg(xs):\n    return sum(xs) / len(xs)\n"
    sql, div = finding(code, "query = f", SQL), finding(code, "return sum", "Division by zero on empty input")
    assert fixes.candidates([div, sql], [], 1, code, "orders.py") == [sql, div]
    assert fixes.candidates([div, sql], [], 0, code, "orders.py") == []


def test_sandbox_environment_cannot_change_the_sandbox_itself():
    assert sandbox._safe_env({"API_KEY": "x", "PATH": "/evil", "PYTHONPATH": "/evil", "LD_PRELOAD": "x", "A B": "x", "NODE_OPTIONS": "x"}) == {"API_KEY": "x"}


def test_fix_result_of_an_undone_test_is_not_trusted_as_evidence():
    results = [TestResult(name="test_last_price", ok=False, outcome="invalid_test"), TestResult(name="test_single", ok=True, outcome="passed")]
    assert "test_last_price" not in fixes._relevant_tests("last_price", PICK_TEST, results, "python")


def test_bound_parameters_are_not_reported_as_sql_injection():
    from core.static import _sql_text_is_fixed
    from core.static import analyze as static_analyze
    ok = 'def f(db, t):\n    return db.execute("SELECT a FROM t WHERE a LIKE ?", (f"%{t}%",)).fetchall()\n'
    assert not [f for f in static_analyze("a.py", "python", ok)[0] if "sql" in f.title.lower()]
    for bad in ('db.execute("SELECT a FROM t WHERE a = " + x, ())', 'db.execute(f"SELECT a FROM t WHERE a = {x}", ())', 'db.execute("SELECT a FROM t WHERE a = %s" % x)',
                'q("SELECT a FROM t", "SELECT b FROM u WHERE a = " + x)', "db.query(`SELECT a FROM t WHERE a = ${x}`, [])",
                "query := fmt.Sprintf(\"SELECT a FROM t WHERE a = '%s'\", name)", "String q = String.format(\"SELECT a FROM t WHERE a = %s\", x);",
                "    \"SELECT a FROM t WHERE a = '%s'\", name)", "db.execute(\"SELECT a FROM t WHERE a = '%s'\", (x + y))"):
        assert not _sql_text_is_fixed(bad), bad


def test_neighbouring_credentials_are_two_findings():
    from core.static import analyze as static_analyze
    code = 'API_KEY = "k7Fq29xLm4Tz8QwP"\nDB_PASSWORD = "T7w-granite-55"\n'
    assert sorted(f.line for f in static_analyze("a.py", "python", code)[0] if verify.category(f) == "secret") == [1, 2]


def test_return_of_a_call_is_not_a_function_definition():
    code = "def rate(a, b):\n    x = 1\n    return round(a / b, 2)\n"
    assert verify._functions(code)["rate"] == (1, 4) and "round" not in verify._functions(code)


# ---------------- lessons of the second development set: context decides ----------------

def test_no_repair_when_the_documented_case_is_already_handled():
    code = ('def unit_price(total, quantity):\n    """Price per unit. If total is 0 the result is 0.0."""\n    if total == 0:\n        return 0.0\n'
            "    return total / quantity\n")
    assert analyze(code, "return total", "Division by zero when quantity is 0").decision == "abstain"


def test_no_none_when_a_caller_formats_the_result():
    code = ('def mean(xs):\n    """Mean of xs, or None for an empty list."""\n    return sum(xs) / len(xs)\n\n\n'
            'def show(xs):\n    return f"{mean(xs):.1f}"\n')
    a = analyze(code, "return sum", "Division by zero on empty input")
    assert a.decision == "abstain" and "caller" in a.reason


@pytest.mark.parametrize("doc", ["Return the highest bids in ascending order.", "The n highest bids, smallest first."])
def test_contradicting_order_is_neither_reported_nor_repaired(doc):
    from core import static
    code = f'def highest(bids, n=3):\n    """{doc}"""\n    return sorted(bids)[:n]\n'
    assert static.sort_direction(code) == []
    assert analyze(code, "return sorted", "Sort order is the opposite of what the function promises").decision == "abstain"


def test_list_sort_and_heapq_follow_the_documentation():
    code = 'def board(rows, n):\n    """Rows with the highest points first."""\n    rows.sort(key=lambda r: r[1])\n    return rows[:n]\n'
    assert "rows.sort(key=lambda r: r[1], reverse=True)" in patched(code, "rows.sort", "Sort order is the opposite of what the function promises")
    code = 'import heapq\n\n\ndef offers(xs, n):\n    """The n cheapest offers."""\n    return heapq.nlargest(n, xs)\n'
    assert "heapq.nsmallest(n, xs)" in patched(code, "heapq.nlargest", "Wrong order of results")
    ties = 'def q(ts):\n    """Highest priority first, then by name."""\n    return sorted(ts, key=lambda t: (t.p, t.name))\n'
    assert analyze(ties, "return sorted", "Wrong order of results").decision == "model"


@pytest.mark.parametrize("code,at", [
    ('from fractions import Fraction\n\n__all__ = ["Fraction"]\n', "import Fraction"),
    ('import datetime\n\n\ndef f(d):\n    """\n    >>> f(datetime.date(2026, 1, 1))\n    1\n    """\n    return 1\n', "import datetime"),
    ("from typing import Optional\n\n\ndef f(x):\n    # type: (Optional[int]) -> int\n    return 1\n", "import Optional"),
    ("from decimal import InvalidOperation\n\n# InvalidOperation is imported from here by api/errors.py\nX = 1\n", "import InvalidOperation")])
def test_imports_used_outside_the_syntax_tree_stay(code, at):
    name = at.split()[-1]
    assert analyze(code, at, f"Unused import '{name}'").decision == "abstain"


@pytest.mark.parametrize("code,at", [
    ('LICENCE_PUBLIC_KEY = "MCowBQYDK2VwAyEAq7Zt0Yh3mJx9"\n', "LICENCE"),
    ('from enum import Enum\n\n\nclass Token(Enum):\n    RESET_PASSWORD = "K7-reset-9931"\n', "RESET"),
    ('import os\n\n# only for local development, docker-compose uses the same value\nDB_PASSWORD = os.getenv("DB_PASSWORD", "pg-local-1")\n', "DB_PASSWORD = ")])
def test_values_that_are_public_on_purpose_stay(code, at):
    assert analyze(code, at, "Hardcoded secret").decision == "abstain"


def test_or_fallback_is_removed():
    code = 'import os\n\nAPI_KEY = os.environ.get("API_KEY") or "k7Fq29xLm4Tz8QwP"\n'
    assert 'API_KEY = os.environ["API_KEY"]\n' in patched(code, "API_KEY = ", "Hardcoded secret")


def test_documented_number_and_constant_must_agree():
    code = 'MAX = 8\n\n\ndef f(n):\n    """Reserve for 1 to 10 guests."""\n    if n < 1 or n > MAX:\n        raise ValueError("n")\n    return n\n'
    a = analyze(code, "if n < 1", "Documented limit is not respected")
    assert a.decision == "abstain" and "disagree" in a.reason


@pytest.mark.parametrize("doc,body,at,want", [
    ("n must be between 1 and 99, otherwise ValueError.", "    if n < 1:\n        raise ValueError('n')\n    return n\n", "if n < 1", "if n < 1 or n > 99:"),
    ("True if n is 0 to 100 inclusive.", "    return 0 < n < 100\n", "return 0", "return 0 <= n <= 100"),
    ("One entry per month from 1 to n inclusive.", "    return [m for m in range(1, n)]\n", "range(1", "range(1, n + 1)")])
def test_documented_ranges(doc, body, at, want):
    assert want in patched(f'def f(n):\n    """{doc}"""\n{body}', at, "Off-by-one: limit is not respected")


def test_every_resource_of_the_function_is_closed():
    code = 'def copy(a, b):\n    src = open(a)\n    dst = open(b, "w")\n    for line in src:\n        dst.write(line)\n    return 1\n'
    out = patched(code, "dst = open", "Files are opened but never closed")
    assert "with open(a) as src:" in out and 'with open(b, "w") as dst:' in out


def test_mutable_default_is_created_per_call_but_a_cache_is_left_alone():
    code = "def f(x, seen=[]):\n    seen.append(x)\n    return seen\n"
    assert "def f(x, seen=None):\n    if seen is None:\n        seen = []\n" in patched(code, "def f", "Mutable default argument")
    assert analyze(code.replace("seen", "cache"), "def f", "Mutable default argument").decision == "abstain"


def test_a_documented_repair_is_proven_by_an_independent_failing_test():
    code = 'def board(rows, n):\n    """Rows with the highest points first."""\n    rows = list(rows)\n    rows.sort()\n    return rows[:n]\n'
    f = finding(code, "rows.sort", "Sort order is the opposite of what the function promises", agent="Static: rules")
    fx = propose(code, f, "def test_board():\n    assert board([1, 9, 5], 2) == [9, 5]\n")
    assert fx.status == "verified" and "test_board" in fx.verified_by
    assert propose(code, f).status == "unverified"                        # without the test nothing proves it
