"""Feature 5: DeepSeek-R1 14B as a tier above 7B. Ollama is a stub: what is tested is the choice of the model, the request, the
handling of <think>, and the way back to 7B. How much better its reviews are has not been measured."""
import json

import httpx
import pytest

from core import llm, resources, routing
from core.graph import Options, run_review
from core.models import Plan
from core.report import build, to_markdown

R1 = "deepseek-r1:14b"
LARGE = routing.tier_models("ollama")["large"]
ANSWER = '<think>\nIs it {"purpose": "wrong"}? No.\n</think>\n\n{"purpose": "right"}'


class Resp:
    def __init__(self, status=200, body=None, text=""):
        self.status_code, self._body, self.text = status, body or {}, text or json.dumps(body or {})

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise httpx.HTTPStatusError("x", request=None, response=None)


@pytest.fixture
def ollama(monkeypatch):
    """An Ollama with these models installed. `asked` holds the chat requests."""
    class Fake:
        def __init__(self):
            self.models, self.asked, self.answer = {LARGE: 4.7, R1: 9.0}, [], lambda body: Resp(200, {
                "message": {"content": ANSWER}, "prompt_eval_count": 10, "eval_count": 5})
    fake = Fake()

    def get(url, **kw):
        if url.endswith("/api/tags"):
            return Resp(200, {"models": [{"name": n, "size": int(gb * 2**30)} for n, gb in fake.models.items()]})
        return Resp(200, {"models": []})

    def post(url, json=None, **kw):
        if url.endswith("/api/chat"):
            fake.asked.append({**json, "options": dict(json["options"]), "timeout": kw.get("timeout")})
            return fake.answer(json)
        return Resp(200)
    monkeypatch.setattr(httpx, "get", get)
    monkeypatch.setattr(httpx, "post", post)
    monkeypatch.setattr(resources, "_INSTALLED", {})
    monkeypatch.setattr(resources, "too_tight_for", lambda m: None)
    monkeypatch.setattr(llm, "_GATE", llm.ModelGate(1))
    for name in ("MODEL_PREMIUM", "MODEL_FORCE", "MODEL_BUG", "MODEL_SECURITY", "MODEL_CRITIC"):
        monkeypatch.delenv(name, raising=False)
    return fake


def test_used_where_the_table_says_large_and_only_for_three_agents(ollama):
    deep = routing.routing_table("deep")
    assert {r for r, m in deep.items() if m == R1} == {"bug", "security", "critic"} and deep["tests"] == LARGE and deep["fix"] == LARGE
    standard = routing.routing_table("standard", "high")
    assert standard["security"] == R1 and standard["bug"] == routing.tier_models("ollama")["medium"]
    assert routing.fallback_chain(R1)[:2] == [R1, LARGE] and routing.tier_of(R1) == "premium"


def test_routing_is_unchanged_without_the_model(ollama, monkeypatch):
    del ollama.models[R1]
    assert R1 not in routing.routing_table("deep").values() and routing.resolve("bug", "deep") == LARGE
    ollama.models[R1] = 9.0
    resources._INSTALLED.clear()
    monkeypatch.setenv("MODEL_PREMIUM", "off")
    assert routing.resolve("bug", "deep") == LARGE
    monkeypatch.setenv("MODEL_PREMIUM", "qwq:32b")                              # another one, not installed
    assert routing.resolve("bug", "deep") == LARGE


def test_can_be_asked_for_in_standard_mode_and_pins_still_win(ollama, monkeypatch):
    monkeypatch.setenv("ROUTE_STANDARD_BUG", "premium")
    assert routing.resolve("bug", "standard") == R1
    monkeypatch.setenv("MODEL_BUG", "qwen2.5-coder:3b")
    assert routing.resolve("bug", "deep") == "qwen2.5-coder:3b"
    monkeypatch.delenv("MODEL_BUG")
    monkeypatch.setenv("MODEL_PREMIUM", "off")
    assert routing.resolve("bug", "standard") == LARGE                          # "premium" without a premium model


def test_reasoning_is_requested_given_room_and_removed(ollama):
    cl = llm.get_client("bug", "deep")
    assert cl.generate("p", Plan).purpose == "right" and cl.model == R1
    asked = ollama.asked[0]
    assert asked["model"] == R1 and asked["think"] is True and asked["options"]["num_predict"] == llm.MAX_OUTPUT["bug"] + 3000 and asked["timeout"] >= 1200
    assert cl.stats.last()["tier"] == "premium"
    llm.get_client("tests", "deep").generate("p", Plan)
    assert ollama.asked[1]["model"] == LARGE and "think" not in ollama.asked[1] and ollama.asked[1]["options"]["num_predict"] == 2500


def test_server_without_the_think_option(ollama):
    def answer(body):
        return Resp(400, {}, text='"deepseek-r1:14b" does not support thinking') if "think" in body else \
            Resp(200, {"message": {"content": '{"purpose": "ok"}'}})
    ollama.answer = answer
    assert llm.get_client("bug", "deep").generate("p", Plan).purpose == "ok" and len(ollama.asked) == 2


@pytest.mark.parametrize("trouble", ["no room", "out of memory", "too slow", "no json"])
def test_goes_back_to_the_large_model(ollama, monkeypatch, trouble):
    def answer(body):
        if body["model"] == LARGE:
            return Resp(200, {"message": {"content": '{"purpose": "from 7B"}'}})
        if trouble == "out of memory":
            return Resp(500, {}, text="model requires more system memory")
        if trouble == "too slow":
            raise httpx.ReadTimeout("slow")
        return Resp(200, {"message": {"content": "<think>thinking without an end"}})
    ollama.answer = answer
    if trouble == "no room":
        monkeypatch.setattr(resources, "too_tight_for", lambda m: "only 2 GB RAM free" if m == R1 else None)
    cl = llm.get_client("security", "deep")
    assert cl.generate("p", Plan).purpose == "from 7B" and cl.model == LARGE and cl.fallbacks and R1 in cl.fallbacks[0]
    assert sum(a["model"] == R1 for a in ollama.asked) == {"no room": 0, "out of memory": 1, "too slow": 1, "no json": 3}[trouble]


def test_memory_estimate_uses_the_size_of_the_model(ollama):
    assert resources.ram_needed_gb(R1, None)[0] > 9 and resources.ram_needed_gb(LARGE, None)[0] < 7


def test_review_shows_the_tier_per_agent(ollama, monkeypatch):
    def answer(body):
        fields = body["format"]["properties"]
        out = {"checks": [], "findings": []} if "checks" in fields else {"tests": ""} if "tests" in fields else {"purpose": "x"}
        return Resp(200, {"message": {"content": "<think>x</think>" + json.dumps(out)}, "eval_count": 3})
    ollama.answer = answer
    r = run_review("a.py", "def f(x):\n    return 1 / x\n", options=Options(mode="deep", use_tests=False, use_fixes=False))
    assert r.profile["bug"]["tier"] == "premium" and r.routing["bug"] == R1
    assert f"{R1} (premium)" in to_markdown([build(r)])
    assert llm.check_ollama()["premium_model"] == R1
