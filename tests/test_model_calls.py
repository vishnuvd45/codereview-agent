"""Phase 5: fewer model calls without losing what they find (performance agent only on real loop work, no critic
call when it could not change the result). Security analysis and verification are never skipped."""
from core import supervisor
from core.graph import Options, run_review
from core.llm import Usage
from core.models import CriticResult, RawFinding, SpecialistResult, TestSuite

ORDERS = '''import sqlite3

API_KEY = "sk-live-9f2a71c0"


def average_order(totals):
    return sum(totals) / len(totals)


def find_order(db, order_id):
    query = f"SELECT * FROM orders WHERE id = {order_id}"
    return db.execute(query).fetchone()


def top_customers(orders, n=3):
    """Return the n customers who spent the most."""
    totals = {}
    for o in orders:
        totals[o["customer"]] = totals.get(o["customer"], 0) + o["total"]
    ranked = sorted(totals.items(), key=lambda kv: kv[1])
    return [name for name, _ in ranked[:n]]
'''


def test_orders_py_skips_the_performance_call_but_keeps_security():
    p = supervisor.plan(ORDERS, "python", "standard")
    assert "performance" not in p.agents and "security" in p.agents and "bug" in p.agents
    assert p.reasons["performance"].startswith("skipped")


def test_performance_call_runs_for_real_loop_work_in_every_style():
    cases = {
        "python membership on a list": ("def vip(orders, ids):\n    out = []\n    for o in orders:\n"
                                        "        if o['id'] in ids:\n            out.append(o)\n    return out\n", "python"),
        "string concatenation in a loop": ("def report():\n    r = ''\n    for i in range(10):\n        r += str(i)\n"
                                           "    return r\n", "python"),
        "query inside a loop": ("def load(db, ids):\n    for i in ids:\n        db.execute('SELECT 1 WHERE id=?', (i,))\n",
                                "python"),
        "nested loops": ("func dup(xs []int) bool {\n\tfor i := range xs {\n\t\tfor j := range xs {\n"
                         "\t\t\tif i != j && xs[i] == xs[j] {\n\t\t\t\treturn true\n\t\t\t}\n\t\t}\n\t}\n\treturn false\n}\n", "go"),
        "map inside filter on one line": ("function missing(c, o) {\n  return o.filter((s) => !c.map((p) => p.sku).includes(s));\n}\n",
                                          "javascript"),
        "await inside a loop": ("export async function load(ids: string[], f: (id: string) => Promise<object>) {\n"
                                "  const out = [];\n  for (const id of ids) {\n    out.push(await f(id));\n  }\n  return out;\n}\n",
                                "typescript"),
    }
    for name, (code, lang) in cases.items():
        assert "performance" in supervisor.plan(code, lang, "standard").agents, name


def test_a_plain_loop_does_not_cost_a_performance_call():
    code = "def total(xs):\n    t = 0\n    for x in xs:\n        t = t + x\n    return t\n"
    assert "performance" not in supervisor.plan(code, "python", "standard").agents
    assert "performance" in supervisor.plan(code, "python", "deep").agents       # deep mode runs everything


def test_medium_sized_files_with_loops_keep_the_performance_agent():
    code = "\n".join(f"def f{i}(xs):\n    for x in xs:\n        print(x)\n" for i in range(45))
    assert supervisor.plan(code, "python", "standard").complexity == "medium"
    assert "performance" in supervisor.plan(code, "python", "standard").agents


class Scripted:
    """A stand-in model that returns supported findings only (lines that show the pattern the claim needs)."""
    calls: list = []

    def __init__(self, role):
        self.role, self.model, self.usage = role, f"fake-{role}", Usage()

    def generate(self, prompt, schema):
        Scripted.calls.append(self.role)
        if schema is SpecialistResult and "Bug hunter" in prompt:
            return SpecialistResult(findings=[RawFinding(line=7, end_line=7, severity="medium", title="Division by zero",
                                                         message="len(totals) is 0 for an empty list")])
        if schema is SpecialistResult:
            return SpecialistResult()
        if schema is TestSuite:
            return TestSuite(tests="")
        if schema is CriticResult:
            return CriticResult(risk="low", summary="s", kept=[], removed=[])
        return schema()


def test_critic_is_not_called_when_every_ai_finding_is_supported_by_the_code():
    Scripted.calls = []
    review = run_review("orders.py", ORDERS, client=Scripted, options=Options(mode="standard", use_fixes=False))
    assert "critic" not in Scripted.calls
    assert any("zero" in f.title.lower() or "division" in f.title.lower() for f in review.findings)
    assert any("sql" in f.title.lower() for f in review.findings)               # tool facts are still there
    assert "security" in Scripted.calls                                         # never skipped on risky code


def test_critic_is_still_called_for_an_unsupported_ai_claim():
    class Doubtful(Scripted):
        def generate(self, prompt, schema):
            if schema is SpecialistResult and "Bug hunter" in prompt:
                Scripted.calls.append(self.role)
                return SpecialistResult(findings=[RawFinding(line=16, end_line=16, severity="high",
                                                             title="Race condition", message="totals shared")])
            return super().generate(prompt, schema)
    Scripted.calls = []
    run_review("orders.py", ORDERS, client=Doubtful, options=Options(mode="standard", use_fixes=False))
    assert "critic" in Scripted.calls
