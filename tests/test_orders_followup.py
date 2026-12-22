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


# ---------------- 2. test generation in parts ----------------

class WriterStub:
    """Answers per role; a callable answer gets the prompt."""
    log: list = []

    def __init__(self, role):
        from core.llm import Usage
        self.role, self.model, self.usage = role, f"stub-{role}", Usage()

    def tests_for(self, prompt):
        names = [n for n in ("average_order", "find_order", "apply_discount", "top_customers") if f"{n}" in self.scope(prompt)]
        return "\n\n".join(f"def test_{n}_exists():\n    assert callable({n})" for n in names) + "\n"

    @staticmethod
    def scope(prompt):
        import re
        m = re.search(r"Test ONLY (.*?)\. The other", prompt)
        return m.group(1) if m else "average_order find_order apply_discount top_customers"

    def generate(self, prompt, schema):
        from core.models import Plan, SpecialistResult, TestSuite
        if schema is Plan:
            return Plan(purpose="orders")
        if schema is SpecialistResult:
            return SpecialistResult()
        if schema is TestSuite:
            type(self).log.append(prompt)
            return TestSuite(tests=self.tests_for(prompt))
        return schema()


def run_with(stub, mode="deep"):
    from core.graph import Options, run_review
    stub.log = []
    events = []
    review = run_review("orders.py", ORDERS, client=stub, emit=events.append, options=Options(mode=mode, use_fixes=False, use_critic=False))
    return review, stub.log, [e["msg"] for e in events if e.get("tag") == "tests"]


def test_functions_are_split_into_groups_of_three():
    from core import testwriter
    assert testwriter.functions(ORDERS, "python") == ["average_order", "find_order", "apply_discount", "top_customers"]
    assert testwriter.chunks(["a", "b", "c"]) == [[]]                       # small file: one request, as before
    assert testwriter.chunks(["a", "b", "c", "d"]) == [["a", "b", "c"], ["d"]]
    many = testwriter.chunks([f"f{i}" for i in range(40)])
    assert len(many) == testwriter.MAX_CHUNKS and sum(map(len, many)) == 40   # bounded calls, nothing forgotten
    assert testwriter.functions("class A:\n    def go(self): pass\n    def _x(self): pass\n", "python") == ["A.go"]


def test_tests_are_generated_in_parts_and_merged():
    review, prompts_seen, _ = run_with(WriterStub)
    assert len(prompts_seen) == 2
    assert "Test ONLY average_order, find_order, apply_discount." in prompts_seen[0] and "Test ONLY top_customers." in prompts_seen[1]
    assert len(review.tests) == 4 and all(t.name.endswith("_exists") for t in review.tests)


def test_a_failing_part_falls_back_to_smaller_requests_and_never_leaves_the_review_without_tests():
    """Deep mode on the laptop: the writer hit the output cap and the review had zero tests."""
    from core.llm import LLMError

    class Rambling(WriterStub):
        def tests_for(self, prompt):
            if "find_order" in self.scope(prompt) and "average_order" in self.scope(prompt) and "apply" in self.scope(prompt):
                raise LLMError("qwen2.5-coder:3b answer cut off at the 2500-token cap")
            return super().tests_for(prompt)
    review, seen, log = run_with(Rambling)
    assert len(review.tests) == 4 and not [e for e in review.errors if e.startswith("tests")]
    assert [WriterStub.scope(p) for p in seen] == ["average_order, find_order, apply_discount", "average_order, find_order",
                                                       "apply_discount", "top_customers"]
    assert "Write 2 small tests" in seen[1] and "Write 1 small tests" in seen[2]       # a retry asks for less
    assert any("standard-mode test writer" in m for m in log)


def test_a_writer_that_never_answers_stops_after_a_bounded_number_of_calls():
    from core.llm import LLMError

    class Dead(WriterStub):
        def tests_for(self, prompt):
            raise LLMError("cut off")
    review, seen, _ = run_with(Dead)
    assert len(seen) == 4 and review.tests == [] and any(e.startswith("tests") for e in review.errors)


def test_a_smaller_model_is_asked_for_fewer_tests():
    from core import testwriter
    assert testwriter.how_many(0, "medium", "medium") == "4 to 6"
    assert testwriter.how_many(3, "large", "large") == "4 to 6" and testwriter.how_many(3, "large", "medium") == "2 to 4"
    assert testwriter.how_many(3, "large", "small") == "2" and testwriter.how_many(1, "large", "medium") == "1"


def test_routed_client_sends_the_smaller_prompt_to_the_fallback_model(monkeypatch):
    from core.llm import ResourceError, RoutedClient, Usage, _CallStats
    from core.models import TestSuite
    seen = []

    class C:
        def __init__(self, m):
            self.m, self.model, self.usage, self.stats = m, m, Usage(), _CallStats()

        def generate(self, prompt, schema):
            seen.append((self.m, prompt))
            if self.m == "big":
                raise ResourceError("oom")
            return TestSuite(tests="x")
    monkeypatch.setattr("core.resources.too_tight_for", lambda m: None)
    RoutedClient("tests", ["big", "mid"], C).generate("6 tests", TestSuite, prompt_for=lambda m: f"4 tests for {m}")
    assert seen == [("big", "6 tests"), ("mid", "4 tests for mid")]


def test_a_budget_is_a_hard_limit(monkeypatch):
    from core import llm
    from core.models import TestSuite
    limits = []

    class Resp:
        status_code, text = 200, ""

        def json(self):
            return {"message": {"content": "{"}, "done_reason": "length"}

        def raise_for_status(self):
            pass

    def post(url, json=None, timeout=None, **kw):
        if url.endswith("/api/chat"):
            limits.append(json["options"]["num_predict"])
        return Resp()
    monkeypatch.setattr(llm.httpx, "post", post)
    c = llm.RoutedClient("tests", ["m"], lambda m: llm.OllamaClient(model=m, unload_on_switch=False))
    with pytest.raises(llm.LLMError, match="cap"):
        c.generate("p", TestSuite, budget=1400)
    assert limits == [1400]


def test_merged_tests_with_the_same_name_are_both_kept():
    from core import testwriter
    out = testwriter.merge(["def test_a():\n    assert 1", "def test_a():\n    assert 2\n\ndef test_a_2():\n    assert 3"])
    assert out.count("def test_a():") == 1 and out.count("def test_") == 3 and len(set(__import__("re").findall(r"def (test_\w+)", out))) == 3


def test_a_failed_planner_does_not_switch_off_the_other_agents():
    from core.llm import LLMError
    from core.models import Plan

    class NoPlanner(WriterStub):
        def generate(self, prompt, schema):
            if schema is Plan:
                raise LLMError("planner gave no valid answer")
            return super().generate(prompt, schema)
    review, _, _ = run_with(NoPlanner)
    assert {"security", "tests"} <= set(review.agents_run) and len(review.tests) == 4
    assert any(e.startswith("planner:") for e in review.errors)


# ---------------- 3. a tool's severity never depends on the critic ----------------

def critic_run(kept, raw=(), mode="standard", tests=""):
    """A review of ORDERS where the bug hunter reports `raw` and the critic keeps `kept`."""
    from core.graph import Options, run_review
    from core.models import CriticResult, SpecialistResult, TestSuite

    class Critic(WriterStub):
        def generate(self, prompt, schema):
            if schema is SpecialistResult and "Bug hunter" in prompt:
                return SpecialistResult(findings=list(raw))
            if schema is TestSuite:
                return TestSuite(tests=tests)
            if schema is CriticResult:
                return CriticResult(risk="high", summary="s", kept=list(kept), removed=[])
            return super().generate(prompt, schema)
    return run_review("orders.py", ORDERS, client=Critic, options=Options(mode=mode, use_fixes=False))


def _raw(line, title, severity="medium", end=None, message="m"):
    from core.models import RawFinding
    return RawFinding(line=line, end_line=end or line, severity=severity, title=title, message=message)


def _kept(line, title, severity, agent="Bug hunter", end=None, message="m"):
    from core.models import CriticFinding
    return CriticFinding(agent=agent, line=line, end_line=end or line, severity=severity, title=title, message=message)


DOUBT = _raw(16, "Race condition", message="shared state")       # nothing supports it, so the critic is asked


@pytest.mark.parametrize("severity", ["critical", "high", "medium", "low"])
@pytest.mark.parametrize("agent", ["Bug hunter", "Static: rules"])
def test_division_by_zero_has_the_same_severity_whatever_the_critic_says(severity, agent):
    title = "Division by zero on empty input"
    review = critic_run([_kept(8, title, severity, agent)], raw=[_raw(8, title, severity), DOUBT])
    [f] = [f for f in review.findings if f.line == 8]
    assert (f.severity, f.rule_id) == ("medium", "rules:division-by-zero-on-empty-input")


def test_the_critic_still_rates_ai_findings():
    for severity in ("medium", "low"):
        review = critic_run([_kept(16, "Race condition", severity)], raw=[DOUBT])
        assert next(f for f in review.findings if f.title == "Race condition").severity == "low"   # medium, lowered: unproven
    review = critic_run([_kept(16, "Race condition", "high")], raw=[DOUBT])
    assert next(f for f in review.findings if f.title == "Race condition").severity == "medium"


# ---------------- 4. the critic never adds findings ----------------

def test_repeated_type_hint_finding_is_merged_into_the_ruff_one():
    review = critic_run([_kept(16, "Missing type hints", "low", "Performance"), _kept(16, "Race condition", "medium")],
                        raw=[_raw(16, "Missing type hints", "low"), DOUBT])
    hints = [f for f in review.findings if "type hint" in f.title.lower()]
    assert [(f.agent, f.rule_id) for f in hints] == [("Static: ruff", "ruff:ANN")]
    assert review.counts["final"] < review.counts["total_raw"]


def test_findings_only_the_critic_reports_are_dropped_and_listed():
    review = critic_run([_kept(16, "Race condition", "medium"), _kept(18, "Rounding error in the price", "high"),
                         _kept(16, "Percent may be negative", "high")], raw=[DOUBT])
    titles = [f.title for f in review.findings]
    assert "Race condition" in titles and "Rounding error in the price" not in titles and "Percent may be negative" not in titles
    assert {r.title for r in review.removed if "added by the critic" in r.reason} == {"Rounding error in the price", "Percent may be negative"}
    assert review.counts["final"] <= review.counts["total_raw"] == review.raw_count


def test_same_lines_and_same_cwe_are_one_finding_and_the_tool_wins():
    from core import verify

    def f(agent, line, title, category, cwe="", status="unverified", sev="high", end=None):
        return Finding(agent=agent, line=line, end_line=end or line, severity=sev, title=title, message="", category=category,
                       cwe=cwe, status=status, evidence=agent)
    tool = f("Static: bandit", 12, "Possible SQL injection", "sql", "CWE-89", "confirmed")
    ai = f("Security", 12, "Query built from input", "other", "CWE-89", end=13)
    [one] = verify.dedupe([ai, tool])
    assert one.agent == "Static: bandit" and "Security" in one.evidence
    different = [f("Bug hunter", 5, "'amount' is never validated", "validation"), f("Bug hunter", 5, "'price' is never validated", "validation"),
                 f("Bug hunter", 9, "'amount' is never validated", "validation"), f("Bug hunter", 5, "x", "other"), f("Security", 5, "y", "other")]
    assert len(verify.dedupe(different)) == 5                             # different names, lines or unknown kind: kept
    secrets = [f("Static: rules", n, "Hardcoded secret", "secret", "CWE-798") for n in (4, 5)]
    assert len(verify.dedupe(secrets)) == 2


# ---------------- 5. top_customers sorts the wrong way ----------------

TOP = 'def {name}(items, n=3):\n    """{doc}"""\n    ranked = sorted(items, key=lambda i: i[1]{extra})\n    return ranked[:n]\n'


@pytest.mark.parametrize("word", ["top", "most", "highest", "best", "largest", "maximum"])
def test_every_promise_word_is_detected_in_name_and_docstring(word):
    for code in (TOP.format(name=f"{word}_items", doc="Return n items.", extra=""),
                 TOP.format(name="pick", doc=f"Return the {word} n items.", extra="")):
        [f] = static.sort_direction(code)
        assert (f.severity, f.line, f.rule_id) == ("medium", 3, "rules:sort-direction") and "reverse=True" in f.fix
    assert static.sort_direction(TOP.format(name=f"{word}_items", doc="Return n items.", extra=", reverse=True")) == []


def test_correct_test_of_top_customers_is_proof_even_when_the_judge_calls_it_invalid():
    """In all three laptop runs the judge dismissed the failing tests that showed the bug."""
    from core.testcheck import Verdict, Verdicts
    src = ("def test_top_customers_returns_biggest_spenders():\n"
           "    orders = [{'customer': 'a', 'total': 1}, {'customer': 'b', 'total': 9}, {'customer': 'c', 'total': 5}]\n"
           "    assert top_customers(orders, n=2) == ['b', 'c']\n")

    class WrongJudge(WriterStub):
        def tests_for(self, prompt):
            return src if "top_customers" in self.scope(prompt) else ""

        def generate(self, prompt, schema):
            if schema is Verdicts:
                return Verdicts(verdicts=[Verdict(name="test_top_customers_returns_biggest_spenders", verdict="invalid_test", reason="wrong")])
            return super().generate(prompt, schema)
    review, _, _ = run_with(WrongJudge)
    [t] = review.tests
    assert not t.ok and t.outcome == "source_bug"
    f = next(f for f in review.findings if f.rule_id == "rules:sort-direction")
    assert t.name in f.evidence and f.severity == "medium" and f.status == "confirmed"
