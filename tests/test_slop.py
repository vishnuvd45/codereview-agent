"""Phase 2, feature 2: the slop detector (core/slop.py)."""
import pytest
from conftest import FakeLLM

from core import config_file, slop
from core.graph import Options, run_review, run_static_review
from core.models import RawFinding, SpecialistResult
from core.slop import SlopConfig

ALL = SlopConfig(min_severity="low")

GENERATED = '''"""User service module."""
import logging

logger = logging.getLogger(__name__)
counter = 0


def get_user_name(user):
    """Get the user name."""
    # Return the user name
    return user.name


def calculate_total(items: list, tax: float) -> float:
    """Calculate total.

    Args:
        items: The items.
        tax: The tax.
    """
    if not isinstance(items, list):
        raise TypeError("items must be a list")
    if not isinstance(tax, float):
        raise TypeError("tax must be a float")
    # Initialize total
    total = 0
    # Loop through each item
    for item in items:
        # Add item price to total
        total += item.price
    # Return the total
    return total * (1 + tax)


def fetch_data(url, timeout):
    return download(url, timeout)


def process_payment(order):
    # TODO: implement payment
    raise NotImplementedError("later")


def send_report(address):
    pass


class UserValidatorInterface(Protocol):
    def validate(self, user): ...


class UserValidator(UserValidatorInterface):
    def validate(self, user):
        return bool(user.name)


class UserFactory:
    def create(self, name):
        return User(name)


class ServiceFactoryFactory:
    def create(self):
        return UserFactory()


def export_users(rows, path):
    out = []
    for row in rows:
        if row.active and row.email:
            out.append({"id": row.id, "email": row.email, "name": row.name})
    with open(path, "w") as f:
        f.write(json.dumps(out))
    logger.info("wrote %s rows", len(out))
    return len(out)


def export_admins(admins, target):
    result = []
    for admin in admins:
        if admin.active and admin.email:
            result.append({"id": admin.id, "email": admin.email, "name": admin.name})
    with open(target, "w") as f:
        f.write(json.dumps(result))
    logger.info("saved %s admins", len(result))
    return len(result)


def status(code):
    if code == 1:
        return "new"
    elif code == 2:
        return "paid"
    elif code == 1:
        return "sent"
    if False:
        return "never"
    return ""
'''

CLEAN = '''"""Prices in cents."""
from abc import ABC, abstractmethod


class Gateway(ABC):
    @abstractmethod
    def charge(self, cents: int) -> str:
        """Returns the id of the charge."""


class Card(Gateway):
    def charge(self, cents: int) -> str:
        # The bank rejects amounts below 50 cents, so they are collected first
        return self.bank.charge(max(cents, 50))


class Invoice(Gateway):
    def charge(self, cents: int) -> str:
        return self.book(cents, days=30)


class Reader:
    def close(self):
        """Nothing to close; kept so that callers can treat all readers alike."""

    def on_event(self, event):
        pass


def cents(amount: str) -> int:
    """Cents of an amount such as "12.50". Raises ValueError for more than two decimals."""
    whole, _, part = amount.partition(".")
    # pad: "12.5" means 50 cents
    return int(whole) * 100 + int((part + "00")[:2])


def total(prices, rate=0.0):
    return round(sum(prices) * (1 + rate))
'''


def rules(code, name="a.py", language="python"):
    return {}.__class__((f.rule_id.split(":")[1] + ":" + f.title, f) for f in slop.structural(name, code, language))


def kinds(code, **kw):
    return {k.split(":")[0] for k in rules(code, **kw)}


def test_generated_code_is_recognised():
    found = rules(GENERATED)
    assert kinds(GENERATED) == {"comment", "docstring", "guard", "wrapper", "placeholder", "abstraction", "duplicate", "dead"}
    titles = " | ".join(found)
    for text in ("5 comment(s) only repeat", "2 docstring(s) only repeat", "2 type checks repeat", "`fetch_data` only calls `download`", "`process_payment` is not written yet",
                 "`send_report` is not written yet", "`UserValidatorInterface` has one implementation", "`UserFactory` only calls `User`", "`ServiceFactoryFactory` builds",
                 "`export_admins` is a copy of `export_users`", "`elif code == 1` never runs", "This block never runs", "1 open TODO(s)"):
        assert text in titles, text
    assert all(f.idea and f.severity in ("low", "medium") and f.status in ("confirmed", "supported") for f in found.values())


def test_ordinary_code_is_left_alone():
    assert rules(CLEAN) == {}


@pytest.mark.parametrize(("comment", "code", "says_nothing"), [
    ("increment counter by 1", "counter += 1", True), ("Loop through users", "for user in users:", True), ("open the file", "f = open(path)", True),
    ("return the result", "return result", True), ("Initialize the empty list", "names = []", True), ("Check if user is None", "if user is None:", True),
    ("retry once, the server drops idle connections", "send(request)", False), ("users without an address are guests", "for user in users:", False),
    ("cents, not euros", "total = 100", False), ("section 2", "x = 1", False), ("because the API counts from 1", "page += 1", False), ("noqa", "import x", False)])
def test_comments(comment, code, says_nothing):
    assert slop.restates(comment, code) is says_nothing


@pytest.mark.parametrize(("language", "name", "code", "kind"), [
    ("typescript", "a.ts", "export function pay(o: Order) {\n  throw new Error('Not implemented yet');\n}\n", "placeholder"),
    ("go", "a.go", 'func Pay() {\n\tpanic("not implemented")\n}\n', "placeholder"),
    ("java", "A.java", "class A {\n  void a() {\n    // increment the counter\n    counter++;\n  }\n}\n", "comment"),
    ("javascript", "a.js", "\n".join(["function a() {", *[f"  const value{i} = compute(input.field{i}, options);" for i in range(9)], "  send(value1);", "}",
                                      "function b() {", *[f"  const value{i} = compute(input.field{i}, options);" for i in range(9)], "  store(value1);", "}"]), "duplicate")])
def test_other_languages(language, name, code, kind):
    assert kinds(code, name=name, language=language) == {kind}
    assert kinds("function a() {\n  return new Error('not found');\n}\n", name=name, language=language) == set()


def test_tests_may_repeat_themselves():
    assert kinds(GENERATED, name="tests/test_users.py") <= {"comment", "dead"}


def test_static_review_and_settings():
    def of(**kw):
        return {f.rule_id for f in run_static_review("svc.py", GENERATED, SlopConfig(**kw) if kw else None).findings if f.rule_id.startswith("slop:")}
    assert of() == set()                                                # the benchmark runs without it
    assert of(min_severity="medium") == {"slop:comment", "slop:placeholder", "slop:duplicate", "slop:abstraction", "slop:dead"}
    assert {"slop:wrapper", "slop:docstring", "slop:guard"} <= of(min_severity="low")
    assert of(ignore_patterns=("svc.*",)) == set() == of(enabled=False)
    f = next(f for f in run_static_review("svc.py", GENERATED, ALL).findings if f.rule_id == "slop:duplicate")
    assert f.category == "slop" and f.cwe == "" and f.severity == "medium"


def test_config_file():
    c = config_file.parse('slop_detection: {enabled: true, min_severity: low, ignore_patterns: ["test_*.py"]}')
    assert c.slop_detection == SlopConfig(True, "low", ("test_*.py",)) and not c.slop_detection.applies("a/test_x.py") and c.slop_detection.applies("a/x.py")
    assert config_file.parse("slop_detection: false").slop_detection.enabled is False and config_file.parse("mode: fast").slop_detection == SlopConfig()
    for bad in ("slop_detection: {min_severity: critical}", "slop_detection: {enable: true}", "slop_detection: {enabled: 'yes please'}", "slop_detection: 3"):
        with pytest.raises(config_file.ConfigError, match="slop_detection"):
            config_file.parse(bad)


class SlopLLM(FakeLLM):
    def generate(self, prompt, schema):
        if self.role == "slop":
            FakeLLM.calls.append((self.role, schema.__name__, prompt))
            return SpecialistResult(findings=[RawFinding(line=8, end_line=11, severity="high", title="Accessor adds nothing", message="callers can read user.name", fix="")])
        return super().generate(prompt, schema)


@pytest.mark.parametrize(("mode", "code", "config", "asked"), [
    ("standard", GENERATED, ALL, True), ("standard", CLEAN, ALL, False), ("deep", CLEAN, ALL, True), ("fast", GENERATED, ALL, False), ("standard", GENERATED, None, False)],
                         ids=["generated", "clean", "clean-deep", "fast", "off"])
def test_the_model_is_asked_only_when_it_is_worth_it(mode, code, config, asked, fake):
    r = run_review("svc.py", code, client=lambda role: SlopLLM(role, delay=0), options=Options(mode=mode, use_tests=False, slop=config))
    assert any(c[0] == "slop" for c in fake.calls) is asked
    assert r.errors == []
    mine = [f for f in r.findings if f.agent == slop.MODEL_AGENT]
    assert all(f.severity in ("medium", "low") and f.category == "slop" for f in mine)          # never higher
    if config and mode != "fast" and code is GENERATED:
        assert {"slop:duplicate", "slop:placeholder"} <= {f.rule_id for f in r.findings}
        assert next(f for f in r.findings if f.rule_id == "slop:duplicate").idea.startswith("Keep one function")
        assert not [x for x in r.fixes if x.finding_id in {f.id for f in r.findings if f.category == "slop"}]
