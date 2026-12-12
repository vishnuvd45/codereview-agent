"""Test Writer reliability: contracts taken from the code, checks before running, classification after running."""
import pytest

from core import contracts, fixes, graph, sandbox, testcheck, testvalidity
from core.contracts import Expectation, bind_text, decide, extract, holds
from core.models import TestSuite
from core.testvalidity import inspect, run_validated

ORDERS = '''def top_customers(orders, n=3):
    """Return the n customers who spent the most."""
    totals = {}
    for o in orders:
        totals[o["customer"]] = totals.get(o["customer"], 0) + o["total"]
    ranked = sorted(totals.items(), key=lambda kv: kv[1])
    return [name for name, _ in ranked[:n]]
'''
DISCOUNT = '''def discount(price, percent=10):
    """Return the reduced price.

    Raises ValueError if percent is negative or greater than 100.

    >>> discount(200, 25)
    150.0
    """
    if percent < 0 or percent > 100:
        raise ValueError("percent")
    return price - price * percent / 100
'''


def outcomes(code, tests, language="python", module="m"):
    run = run_validated(code, tests, language, module=module, sort_repair=fixes.sort_direction_repair(code, language))
    return {r.name: r.outcome for r in run.results}


# ---------------- contracts ----------------

def test_contract_has_defaults_exceptions_examples_and_special_cases():
    [c] = extract(DISCOUNT)
    assert [(p.name, p.default) for p in c.params] == [("price", None), ("percent", "10")] and c.arity() == (1, 2)
    assert [(r.type, r.when) for r in c.raises] == [("ValueError", "percent is negative or greater than 100")]
    assert c.examples == [("discount(200, 25)", "150.0")]
    [c] = extract('def mean(xs):\n    """Return the mean, or 0.0 for an empty list."""\n    return 0.0\n')
    assert [(s.value, s.when) for s in c.specials] == [(0.0, "an empty list")]


@pytest.mark.parametrize("style", [
    "Raises ValueError if n is less than 1.", ":raises ValueError: if n is less than 1",
    "Raises:\n        ValueError: if n is less than 1.", "Raises\n    ------\n    ValueError\n        If n is less than 1."])
def test_documented_exceptions_in_every_docstring_style(style):
    [c] = extract(f'def f(n):\n    """Do it.\n\n    {style}\n    """\n')
    assert [r.type for r in c.raises] == ["ValueError"] and "less than 1" in c.raises[0].when


@pytest.mark.parametrize("language,code,params", [
    ("javascript", "function f(a, rate = 0.1, ...rest) {}", [("a", None), ("rate", "0.1"), ("rest", None)]),
    ("java", "class A {\n  public static int f(List<Integer> xs, int n) { return 1; }\n}", [("xs", None), ("n", None)]),
    ("go", "func f(xs []int, n int) int { return 1 }", [("xs", None), ("n", None)]),
    ("ruby", "def f(price, percent = 10)\nend", [("price", None), ("percent", "10")]),
    ("php", "<?php\nfunction f(string $a, int $n = 3): string { return ''; }", [("a", None), ("n", "3")]),
    ("cpp", 'int f(const std::vector<int>& xs, int n = 2) { return 1; }', [("xs", None), ("n", "2")])])
def test_signatures_of_other_languages(language, code, params):
    [c] = extract(code, language)
    assert [(p.name, p.default) for p in c.params] == params


@pytest.mark.parametrize("when,percent,want,limit", [
    ("percent is greater than 100", 101, True, False), ("percent is greater than 100", 100, False, True),
    ("percent is over 100", 5, False, False), ("percent is at least 100", 100, True, True),
    ("percent is not positive", 0, True, True), ("percent is negative or over 100", 120, True, False),
    ("percent is negative or over 100", 50, False, False), ("percent exceeds the credit limit", 5, None, False),
    ("percent is zero or less", 0, True, True), ("percent is 90 or more", 89, False, False),
    ("percent is not between 1 and 12", 13, True, False), ("percent is not between 1 and 12", 12, False, True),
    ("percent is outside 0..100", 101, True, False), ("a negative percent", -1, True, False),
    ("a negative percent", 3, False, False), ("a negative value", 3, None, False), ("a non-positive percent", 0, True, True),
    ("the server is down", 5, None, False), ("", 5, None, False)])
def test_documented_conditions_are_evaluated_or_left_open(when, percent, want, limit):
    b, _, _ = bind_text(extract(DISCOUNT)[0], ["10", str(percent)], "discount()")
    case = holds(when, b)
    assert case.holds is want and (want is None or case.on_limit is limit)


def test_decide_compares_with_the_documentation_only():
    b, _, _ = bind_text(extract(DISCOUNT)[0], ["10", "100"], "discount(10, 100)")
    assert decide(Expectation("raises", b, exc="ValueError")).kind == "wrong_boundary"
    b, _, _ = bind_text(extract(DISCOUNT)[0], ["10", "101"], "discount(10, 101)")
    assert decide(Expectation("raises", b, exc="ValueError")).verdict == "documented"
    assert decide(Expectation("raises", b, exc="KeyError")).kind == "wrong_exception"
    assert decide(Expectation("value", b, 0)).kind == "wrong_return"
    b, _, _ = bind_text(extract(DISCOUNT)[0], ["10", "20"], "discount(10, 20)")
    assert decide(Expectation("value", b, 7)) is None                 # arithmetic is not checked here: left to the judge


# ---------------- before running ----------------

@pytest.mark.parametrize("body,kind", [
    ("assert discount(10, 20, 30) == 8", "too_many_arguments"), ("assert discount() == 8", "missing_argument"),
    ("assert discount(10, rate=3) == 8", "unknown_argument"), ("discount(10)", "no_assertion"),
    ("discount(10)\n    assert True", "vacuous"), ("assert discount(10) == discount(10)", "self_comparison"),
    ("assert discount(10) or True", "vacuous"), ("r = discount(10)\n    assert r == r", "vacuous"),
    ("assert isinstance(discount(10), object)", "vacuous"), ("r = discount(10)\n    assert r is None or r is not None", "vacuous"),
    ("assert len(str(discount(10))) >= 0", "vacuous"),
    ("assert 1 + 1 == 2", "no_target_call"), ("assert discount(helper()) == 2", "undefined_name"),
    ("import os\n    os.system('ls')\n    assert discount(10) == 9", "unsafe"),
    ("import subprocess\n    subprocess.run(['ls'])\n    assert discount(10) == 9", "unsafe"),
    ("assert discount(random.randint(1, 9)) == 4", "non_deterministic"),
    ("try:\n        assert discount(10) == 3\n    except Exception:\n        pass", "swallowed_assertion"),
    ("assert discount(200, 25) == 175", "contradicts_example"), ("assert discount(", "syntax_error"),
    ("with pytest.raises(ValueError):\n        discount(10, 100)", "wrong_boundary")])
def test_invalid_tests_are_rejected_before_running(body, kind):
    _, infos = inspect(DISCOUNT, f"def test_x():\n    {body}\n", "python")
    assert [(i.name, i.problem) for i in infos] == [("test_x", kind)] and infos[0].reason


@pytest.mark.parametrize("body", [
    "assert discount(10) == 9", "assert discount(price=10, percent=0) == 10",
    "with pytest.raises(ValueError):\n        discount(10, 101)",
    "with pytest.raises(TypeError):\n        discount()",                              # the wrong call is the point
    "try:\n        discount(10, 101)\n    except ValueError:\n        return\n    assert False, 'expected ValueError'",
    "price = random.randint(1, 9)\n    assert discount(price, 0) == price",             # holds for every random value
    "os.remove('a.txt') if os.path.exists('a.txt') else None\n    assert discount(10) == 9",
    "assert discount(200, 25) == 150", "args = (10, 20)\n    assert discount(*args) == 8"])
def test_valid_tests_are_not_rejected(body):
    _, infos = inspect(DISCOUNT, f"def test_x():\n    {body}\n", "python")
    assert [i.problem for i in infos] == [""]


@pytest.mark.parametrize("language,code,test", [
    ("javascript", "function f(a) { return [a]; }", 'test("x", () => { assert.ok(f(1).length >= 0); });'),
    ("javascript", "function f(a) { return a; }", 'test("x", () => { assert.ok(f(1) || true); });'),
    ("ruby", "def f(a)\n  a\nend", 'test "x" do\n  r = f(1)\n  assert(r == r, "same")\nend'),
    ("php", "<?php\nfunction f($a) { return $a; }", "test('x', function () { $r = f(1); assert_true($r === $r, 'same'); });"),
    ("cpp", "int f(int a) { return a; }", 'TEST(x) { int r = f(1); CHECK(r == r, "same"); }')])
def test_assertions_that_cannot_fail_in_other_languages(language, code, test):
    assert [i.problem for i in inspect(code, test, language)[1]] == ["vacuous"]


def test_stand_ins_and_class_members_are_understood():
    code = ('import subprocess\n\n\nclass Box:\n    def __init__(self, size=2):\n        self.size = size\n\n'
            '    def put(self, item):\n        return subprocess.run(item)\n')
    tests = '''def test_stand_in(monkeypatch):
    b = Box()
    assert b.size == 2


def test_wrong_method():
    assert Box().take() == 1


def test_wrong_constructor():
    assert Box(1, 2).size == 1


def test_inherited():
    b = Box(size=3)
    assert b.__class__.__name__ == "Box"
'''
    _, infos = inspect(code, tests, "python")
    assert {i.name: i.problem for i in infos} == {"test_stand_in": "", "test_wrong_method": "unknown_method",
                                                  "test_wrong_constructor": "too_many_arguments", "test_inherited": ""}


def test_one_broken_test_does_not_cost_the_others():
    tests = "def test_bad():\n    assert discount(1, 2] == 3\n\n\ndef test_good():\n    assert discount(10) == 9\n"
    assert outcomes(DISCOUNT, tests) == {"test_bad": "invalid_test", "test_good": "passed"}


def test_unsafe_tests_never_reach_the_sandbox(monkeypatch):
    monkeypatch.setattr(sandbox, "run_tests_report", lambda *a, **k: pytest.fail("the test was run"))
    run = run_validated(DISCOUNT, "def test_x():\n    os.system('x')\n    assert discount(10) == 9\n", "python")
    assert [r.outcome for r in run.results] == ["invalid_test"] and run.report is None and run.repair_reasons


# ---------------- after running ----------------

def test_top_customers_case_from_the_laptop_is_classified_correctly():
    """2026-12-09: the count-contradicting test was called a source bug, the real sort-order defect was not proven."""
    tests = '''def test_multiple_orders():
    orders = [{"customer": "Alice", "total": 5}, {"customer": "Bob", "total": 50}, {"customer": "Charlie", "total": 1}]
    assert top_customers(orders) == ["Bob"]


def test_biggest_first():
    orders = [{"customer": "ann", "total": 5}, {"customer": "bob", "total": 50}]
    assert top_customers(orders, n=1) == ["bob"]


def test_enshrines_the_defect():
    orders = [{"customer": "ann", "total": 5}, {"customer": "bob", "total": 50}]
    assert top_customers(orders, n=1) == ["ann"]


def test_no_orders():
    assert top_customers([]) == []
'''
    assert outcomes(ORDERS, tests) == {"test_multiple_orders": "invalid_test", "test_biggest_first": "source_bug",
                                       "test_enshrines_the_defect": "invalid_test", "test_no_orders": "passed"}


def test_documented_promises_prove_bugs_and_undocumented_cases_do_not():
    broken = DISCOUNT.replace("percent < 0 or percent > 100", "percent >= 100")
    tests = '''def test_negative():
    with pytest.raises(ValueError):
        discount(10, -1)


def test_hundred():
    assert discount(10, 100) == 0


def test_text():
    assert discount(None) == 0


def test_example():
    assert discount(200, 25) == 150
'''
    assert outcomes(broken, tests) == {"test_negative": "source_bug", "test_hundred": "source_bug",
                                       "test_text": "ambiguous_spec", "test_example": "passed"}


def test_random_code_is_run_twice():
    code = "import random\n\n\ndef token():\n    return random.random()\n"
    assert outcomes(code, "def test_token():\n    assert token() == 0.5\n") == {"test_token": "flaky"}


def test_hanging_test_is_a_timeout():
    code = "def spin(n):\n    while n:\n        pass\n    return 0\n"
    got = outcomes(code, "def test_spin():\n    assert spin(1) == 0\n\n\ndef test_zero():\n    assert spin(0) == 0\n")
    assert got == {"test_spin": "timeout", "test_zero": "passed"}


@pytest.mark.skipif(sandbox.mode_for("go") == "off", reason="go not installed")
def test_a_test_that_does_not_compile_is_isolated():
    code = "package p\n\n// Half returns x/2.\nfunc Half(x float64) float64 {\n\treturn x / 2\n}\n"
    tests = ('package p\n\nimport "testing"\n\nfunc TestBad(t *testing.T) {\n\tvar s string = Half(2)\n\tif s != "1" { t.Error(s) }\n}\n\n'
             'func TestGood(t *testing.T) {\n\tif got := Half(2); got != 1 { t.Errorf("got %v, want 1", got) }\n}\n')
    assert outcomes(code, tests, "go") == {"TestBad": "invalid_test", "TestGood": "passed"}


def test_every_outcome_maps_to_one_of_the_eight_classes():
    eight = {"passed", "source_bug", "invalid_test", "ambiguous_spec", "environment", "timeout", "flaky", "inconclusive"}
    assert {testcheck.failure_class(o) for o in (*eight, "dependency", "skipped", "")} == eight


# ---------------- pipeline ----------------

def _sandbox_node(tests_by_call, code=DISCOUNT):
    calls = []

    class Client:
        model, usage = "stub", None

        def generate(self, prompt, schema):
            calls.append(prompt)
            return TestSuite(tests=tests_by_call[len(calls)])
    rt = graph.Runtime(emit=lambda e: None, client=lambda role: Client(), cancelled=lambda: False)
    out = graph.sandbox_node({"filename": "pricing.py", "language": "python", "code": code, "test_source": tests_by_call[0],
                              "selected": ["tests"]}, {"configurable": {"runtime": rt}})
    return out, calls


def test_no_repair_call_while_a_usable_test_is_left():
    tests = "def test_good():\n    assert discount(10) == 9\n\n\ndef test_bad():\n    assert discount() == 9\n"
    out, calls = _sandbox_node([tests])
    assert calls == [] and {t.name: t.outcome for t in out["tests"]} == {"test_good": "passed", "test_bad": "invalid_test"}
    assert "test_bad" not in out["test_source"] and out["sandbox_stats"]["rejected"] == 1


def test_repair_gets_the_reasons_when_no_test_is_usable():
    out, calls = _sandbox_node(["def test_bad():\n    assert discount() == 9\n", "def test_good():\n    assert discount(10) == 9\n"])
    assert len(calls) == 1 and "without the required argument 'price'" in calls[0]
    assert [t.outcome for t in out["tests"]] == ["passed"]


def test_prompt_lists_the_facts_a_test_may_rely_on():
    from core.prompts import test_writer_prompt
    p = test_writer_prompt("pricing.py", "python", DISCOUNT, None)
    assert "discount(price, percent=10)" in p and "raises ValueError if percent is negative or greater than 100" in p
    assert "documented example: discount(200, 25) -> 150.0" in p


def test_metadata_is_stored_with_each_result():
    run = run_validated(DISCOUNT, "def test_x():\n    with pytest.raises(ValueError):\n        discount(10, 101)\n", "python")
    [r] = run.results
    assert (r.target, r.expects, r.basis, r.outcome) == ("discount", "exception", "documented", "passed")


def test_remove_tests_keeps_helpers_in_every_language():
    js = 'const x = 1;\ntest("a (1)", () => { assert.ok(f("})")); });\ntest("b", () => { assert.ok(f(x)); });\n'
    assert testvalidity.remove_tests(js, {"a (1)"}, "javascript") == 'const x = 1;\n\ntest("b", () => { assert.ok(f(x)); });\n'
    rb = 'test "a" do\n  assert f(1)\nend\n\ntest "b" do\n  assert f(2)\nend\n'
    assert "f(1)" not in testvalidity.remove_tests(rb, {"a"}, "ruby") and "f(2)" in testvalidity.remove_tests(rb, {"a"}, "ruby")


def test_evaluate_has_limits():
    import ast
    assert contracts.evaluate(ast.parse("'a' * 10**9", mode="eval").body) is contracts.UNKNOWN
    assert contracts.evaluate(ast.parse("list(range(3))", mode="eval").body) == [0, 1, 2]
    assert contracts.evaluate(ast.parse("open('x')", mode="eval").body) is contracts.UNKNOWN


def test_expected_exception_belongs_to_the_method_not_to_the_constructor():
    code = ('class Cart:\n    def put(self, n):\n        """Add n items.\n\n        n must be between 1 and 99, otherwise ValueError.\n        """\n'
            "        return n\n")
    run = run_validated(code, "def test_x():\n    with pytest.raises(ValueError):\n        Cart().put(100)\n", "python")
    assert run.results[0].outcome == "source_bug" and run.results[0].target == "Cart.put"


@pytest.mark.parametrize("doc,value,when", [
    ("Mean, or ``None`` if *xs* is empty", None, "xs is empty"), ("If there are no samples, returns None.", None, "there are no samples"),
    ("An empty basket costs 0.", 0, "An empty basket"), ("None until the first value arrives.", None, "until the first value arrives"),
    ("float: the ratio, 0.0 when total is 0.", 0.0, "total is 0")])
def test_special_cases_in_many_phrasings(doc, value, when):
    [c] = extract(f'def f(xs):\n    """Do it.\n\n    {doc}\n    """\n')
    assert (value, when) in [(s.value, s.when) for s in c.specials]


# ---------------- session of 2026-12-12: causes found on the retired holdout ----------------

LIMITER = '''class RateLimiter:
    """Allows at most limit calls per window seconds."""

    def __init__(self, limit, window=60):
        self.limit, self.window = limit, window
'''


@pytest.mark.parametrize("body", ["r = RateLimiter(3)\n    assert r is not None\n    assert True",
                                  "r = RateLimiter(3)\n    assert isinstance(r, RateLimiter)",
                                  "r = RateLimiter(3)\n    assert r != None and True"])
def test_a_new_object_is_never_none(body):
    _, infos = inspect(LIMITER, f"def test_x():\n    {body}\n", "python")
    assert [i.problem for i in infos] == ["vacuous"]


@pytest.mark.parametrize("body", ["r = RateLimiter(3)\n    assert r is not None\n    assert r.limit == 3",
                                  "r = RateLimiter(3)\n    r = None\n    assert r is not None"])
def test_a_new_object_with_a_real_check_is_not_vacuous(body):
    _, infos = inspect(LIMITER, f"def test_x():\n    {body}\n", "python")
    assert [i.problem for i in infos] == [""]


SHIPPING = '''def shipping_cost(weight_kg, express=False):
    """Shipping price in euros: 5 up to 2 kg, 9 above 2 kg. Express doubles the price.

    :param weight_kg: parcel weight, must be positive
    :raises ValueError: if weight_kg is not positive
    """
    if weight_kg <= 0:
        raise ValueError("weight_kg must be positive")
    price = 5 if weight_kg <= 2 else 9
    return price * 2 if express else price
'''


def test_a_false_flag_is_not_a_special_input():
    """express=False (the default) made every call look like a 'zero' input, so the documented raise condition was
    never used against the test."""
    _, infos = inspect(SHIPPING, "def test_x():\n    with pytest.raises(ValueError):\n        shipping_cost(0.5)\n", "python")
    assert infos[0].problem == "wrong_boundary"
    _, infos = inspect(SHIPPING, "def test_x():\n    with pytest.raises(ValueError):\n        shipping_cost(0)\n", "python")
    assert infos[0].problem == ""
    assert not contracts._special_input(False) and contracts._special_input(0)


def test_value_for_a_condition_is_a_documented_result():
    code = ('class Inventory:\n    def __init__(self):\n        self.stock = {}\n\n'
            '    def count(self, item) -> int:\n        """Units in stock, 0 for an unknown item."""\n'
            '        return self.stock.get(item, 0)\n')
    count = next(c for c in extract(code) if c.name == "count")
    assert (0, "an unknown item") in [(s.value, s.when) for s in count.specials]
    tests = "def test_x():\n    with pytest.raises(KeyError):\n        Inventory().count('ghost')\n"
    assert outcomes(code, tests) == {"test_x": "invalid_test"}


def test_fewer_items_than_the_limit_can_be_right():
    """'up to limit products in stock': the filter may leave fewer than limit items, so expecting fewer is no
    contradiction of the argument. The top_customers case (the code returned exactly n) stays invalid."""
    code = ('def best_sellers(products, limit=2):\n    """Return the names of up to limit products in stock, best selling first."""\n'
            '    available = [p for p in products if p["stock"] >= 0]\n'
            '    available.sort(key=lambda p: p["sold"], reverse=True)\n    return [p["name"] for p in available[:limit]]\n')
    tests = 'def test_x():\n    assert best_sellers([{"name": "a", "sold": 3, "stock": 0}]) == []\n'
    assert outcomes(code, tests) != {"test_x": "invalid_test"}


@pytest.mark.parametrize("doc,filtered", [("Return the n customers who spent the most.", False),
                                          ("Return the names of up to limit products in stock, best selling first.", True),
                                          ("Return the n most recent active users.", True), ("", True)])
def test_documented_filter(doc, filtered):
    assert testcheck.documented_filter(doc) is filtered
