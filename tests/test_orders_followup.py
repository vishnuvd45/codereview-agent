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


# ---------------- 6. memory: security and critical fixes get 7B, load times in the trace ----------------

SMALL, MID, BIG = "qwen2.5-coder:1.5b", "qwen2.5-coder:3b", "qwen2.5-coder:7b"


class FakeOllama:
    """An Ollama server with memory: loading a model takes RAM, unloading gives it back after `lag` polls."""

    def __init__(self, monkeypatch, other_ram=0.0, vram=None, lag=2, limit=1, think=0.0, loaded=()):
        import threading

        from core import llm, resources, routing
        self.free, self.lag, self.think = 4.0 - other_ram, lag, think
        self.loaded = dict.fromkeys(loaded, 0)          # model -> polls until gone (0 = stays)
        self.calls, self.log, self.now, self.peak, self.slept = [], [], [], 0, 0.0
        self.lock = threading.Lock()
        for k in ("MODEL_FORCE", "MODEL_FIX", "MODEL_SECURITY", "ROUTE_STANDARD_FIX", "ROUTE_DEEP_FIX"):
            monkeypatch.delenv(k, raising=False)
        monkeypatch.setattr(llm.httpx, "post", self.post)
        monkeypatch.setattr(resources, "ollama_loaded", self.ps)
        monkeypatch.setattr(resources, "_sleep", self.sleep)
        monkeypatch.setattr(resources, "_last_failed_wait", None)
        monkeypatch.setattr(resources, "STALL_S", 0.05)
        monkeypatch.setattr(resources, "vram_total_mb", lambda: vram)
        monkeypatch.setattr(resources, "ollama_model_sizes", lambda: {})
        monkeypatch.setattr(resources, "too_tight_for", lambda m: None if routing.tier_of(m) != "large" or m in self.loaded
                            or self.ram() >= 3.0 else f"only {self.ram():.1f} GB RAM free")
        monkeypatch.setattr(resources, "snapshot", lambda include_ollama=True: {
            "ram_free_gb": self.ram(), "gpu": None, "cpu_pct": None, "ram_used_gb": None, "ram_total_gb": None})
        self.gate = llm.ModelGate(limit, resources.fit_together)
        monkeypatch.setattr(llm, "_GATE", self.gate)

    def ram(self):
        return self.free - 2.0 * len(self.loaded)

    def ps(self):
        for m, left in list(self.loaded.items()):
            if left == 1:
                del self.loaded[m]
            elif left > 1:
                self.loaded[m] = left - 1
        return [{"model": m, "size_mb": 0, "vram_mb": 0} for m in self.loaded]

    def sleep(self, s):
        import time
        self.slept += s
        time.sleep(0.005)

    def post(self, url, json=None, timeout=None, **kw):
        import time
        model = json["model"]
        if url.endswith("/api/generate"):
            self.log.append(("unload", model))
            if model in self.loaded:
                self.loaded[model] = self.lag

            class Done:
                status_code = 200
            return Done()
        with self.lock:
            self.now.append(model)
            self.peak = max(self.peak, len(self.now))
            self.calls.append(model)
            fresh = model not in self.loaded
            self.loaded[model] = 0
        time.sleep(self.think)
        with self.lock:
            self.now.remove(model)
        body = {"message": {"content": '{"replacement": "x", "explanation": "", "regression_risk": "low"}'}, "done_reason": "stop",
                "load_duration": 12.3e9 if fresh else 0, "total_duration": 13e9, "eval_count": 5, "eval_duration": 1e9}

        class Answer:
            status_code, text = 200, ""

            def json(self):
                return body

            def raise_for_status(self):
                pass
        return Answer()


def _ask(client, events=None):
    client.on_event = lambda m, lvl: (events if events is not None else []).append(m)
    return client.generate("fix it", FixSuggestion)


def test_priority_call_unloads_other_models_and_gets_7b(monkeypatch):
    from core.llm import get_client
    o = FakeOllama(monkeypatch, loaded=(MID,))                  # 3B from an earlier run holds the memory
    events, c = [], get_client("fix", "standard", "high", need="priority")
    _ask(c, events)
    assert o.calls == [BIG] and ("unload", MID) in o.log and c.fallbacks == []
    assert any("made room" in e and MID in e for e in events) and any(f"loaded {BIG} in 12.3s" in e for e in events)
    assert c.stats.last()["load"] == 12.3 and "unload" in c.stats.last()


def test_ordinary_call_does_not_wait(monkeypatch):
    from core.llm import get_client
    o = FakeOllama(monkeypatch, loaded=(MID,))
    c = get_client("fix", "standard", "high")
    _ask(c)
    assert o.calls == [MID] and o.log == [] and "only" in c.fallbacks[0]


def test_memory_held_by_other_programs_ends_in_the_fallback_after_one_short_wait(monkeypatch):
    """Laptop: 0.96-2.62 GB free. Waiting cannot free what a browser or Docker holds, so the wait is bounded and not repeated."""
    from core.llm import get_client
    o = FakeOllama(monkeypatch, other_ram=2.5)
    c = get_client("fix", "standard", "high", need="priority")
    _ask(c)
    assert o.calls == [MID] and c.fallbacks[0].startswith(f"{BIG} skipped: only") and o.slept > 0
    before = o.slept
    _ask(get_client("security", "standard", "high"))
    assert o.calls == [MID, MID] and o.slept - before <= 0.5     # polls for the 3B unload only, no second wait


def test_low_fixes_use_3b_and_security_fixes_7b(monkeypatch):
    from core import routing
    from core.llm import get_client
    for k in ("MODEL_FORCE", "MODEL_FIX", "ROUTE_STANDARD_FIX"):
        monkeypatch.delenv(k, raising=False)
    assert [routing.fix_need(*a) for a in (("critical", "sql"), ("high", "other"), ("medium", "hash"), ("medium", "divzero"), ("low", "unused"),
                                           ("info", "other"))] == ["priority", "priority", "priority", "", "minor", "minor"]
    assert get_client("fix", need="minor").chain[0] == MID and get_client("fix", need="priority").chain[0] == BIG
    assert get_client("security", "standard", "high").priority and not get_client("bug").priority
    monkeypatch.setenv("ROUTE_STANDARD_FIX", "large")
    assert get_client("fix", need="minor").chain[0] == BIG         # an explicit setting wins


# ---------------- 7. parallel model calls by VRAM ----------------

@pytest.mark.parametrize("vram,want", [(None, 1), (4096, 1), (6144, 1), (8188, 2), (10240, 2), (12288, 3), (24576, 3)])
def test_concurrency_follows_vram(monkeypatch, vram, want):
    from app.config import get_settings
    from core import resources
    monkeypatch.setattr(resources, "vram_total_mb", lambda: vram)
    for k in ("MAX_CONCURRENT_MODELS", "LLM_MAX_CONCURRENCY"):
        monkeypatch.delenv(k, raising=False)
    try:
        get_settings.cache_clear()
        assert get_settings().llm_max_concurrency == want
        monkeypatch.setenv("LLM_MAX_CONCURRENCY", "1")                      # the old name still works
        get_settings.cache_clear()
        assert get_settings().llm_max_concurrency == 1
        monkeypatch.setenv("MAX_CONCURRENT_MODELS", "4")                    # the new one wins
        get_settings.cache_clear()
        assert get_settings().llm_max_concurrency == 4
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()


def _parallel(monkeypatch, limit, vram, models):
    import threading

    from core.llm import OllamaClient
    o = FakeOllama(monkeypatch, limit=limit, vram=vram, think=0.15)
    threads = [threading.Thread(target=lambda m=m: OllamaClient(model=m).generate("p", FixSuggestion)) for m in models]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert len(o.calls) == len(models)
    return o


def test_calls_overlap_only_when_the_limit_and_the_vram_allow_it(monkeypatch):
    assert _parallel(monkeypatch, 1, 4096, [MID] * 4).peak == 1
    assert _parallel(monkeypatch, 2, 8188, [MID] * 4).peak == 2
    assert _parallel(monkeypatch, 3, 12288, [MID] * 6).peak == 3
    assert _parallel(monkeypatch, 2, 8188, [SMALL, MID]).peak == 2          # both fit in 8 GB
    assert _parallel(monkeypatch, 2, 8188, [BIG, MID]).peak == 1            # 7B + 3B do not
    assert _parallel(monkeypatch, 2, 12288, [BIG, MID]).peak == 2


def test_a_model_in_use_is_never_unloaded(monkeypatch):
    from core.llm import ModelGate
    g = ModelGate(2, lambda models: len(models) <= 2)
    assert g.acquire("a") == [] and g.acquire("b") == []                     # both running
    g.release("a")
    assert g.acquire("c") == ["a"]                                           # "b" still answers: only idle "a" goes
    one = ModelGate(1)
    one.acquire("a")
    one.release("a")
    assert one.acquire("b") == ["a"]                                         # one call at a time: never two models


def test_review_branches_run_in_parallel_when_allowed(monkeypatch):
    """The graph fans out to four model branches; the gate decides how many run at once."""
    import json as js

    from core import cache, graph
    peaks = {}
    for limit, vram in ((1, 4096), (3, 12288)):
        o = FakeOllama(monkeypatch, limit=limit, vram=vram, think=0.2)
        real = o.post

        def post(url, json=None, timeout=None, _real=real, **kw):
            r = _real(url, json=json, timeout=timeout)
            if url.endswith("/api/chat"):
                props = json["format"].get("properties", {})
                answer = {"tests": ""} if "tests" in props else {"purpose": "p", "risk_areas": [], "focus": {}} if "purpose" in props else \
                    {"risk": "low", "summary": "", "kept": [], "removed": []} if "kept" in props else {"checks": [], "findings": []}
                body = {**r.json(), "message": {"content": js.dumps(answer)}}
                r.json = lambda: body
            return r
        monkeypatch.setattr("core.llm.httpx.post", post)
        monkeypatch.setattr(cache, "get_review", lambda k: None)
        review = graph.run_review("orders.py", ORDERS, options=graph.Options(mode="deep", use_fixes=False))
        assert review.findings and not [e for e in review.errors if e.startswith(("bug", "security", "performance", "planner"))], review.errors
        peaks[limit] = o.peak
    assert peaks[1] == 1 and peaks[3] >= 2
