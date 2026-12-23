"""Feature 2: provider choice, opt-in, tiers, request shapes of current models, cost. All HTTP is mocked."""
import json

import pytest
from test_providers import ANTHROPIC_OK, KEY, Resp, mock_post

from app import config
from core import llm, routing
from core.graph import cost_of, run_review
from core.models import Plan
from core.providers import get_provider
from core.providers.base import PRICES, extract_json, price_of, strip_thinking
from core.report import money

OPENAI_OK = {"choices": [{"message": {"content": '{"purpose": "adds numbers"}'}}], "usage": {"prompt_tokens": 1000, "completion_tokens": 200}}
KEYS = ("LLM_PROVIDER", "LLM_FALLBACK_PROVIDER", "ALLOW_HOSTED_CODE", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY",
        "GOOGLE_API_KEY", "OPENAI_BASE_URL", "MODEL_SMALL", "MODEL_MEDIUM", "MODEL_LARGE", "MODEL_DEFAULT", "MODEL_PRICES")


@pytest.fixture
def env(monkeypatch):
    """Real settings from the given environment only (never from the developer's .env)."""
    def apply(**kw):
        for k in KEYS:
            monkeypatch.setenv(k, kw.get(k, ""))
        config.get_settings.cache_clear()
        return config.get_settings()
    monkeypatch.setattr(llm, "_sleep", lambda s: None)
    yield apply
    monkeypatch.undo()
    config.get_settings.cache_clear()


# ---------------- who gets the code ----------------

def test_a_key_alone_never_sends_code_anywhere(env):
    s = env(OPENAI_API_KEY=KEY, ANTHROPIC_API_KEY=KEY)
    assert s.llm_provider == "ollama" and s.allow_hosted_code is False
    with pytest.raises(llm.LLMError, match="hosted API"):
        llm.check_allowed("openai")
    s = env(LLM_PROVIDER="ollama", OPENAI_API_KEY=KEY)
    assert s.llm_provider == "ollama" and not s.allow_hosted_code


def test_auto_takes_the_provider_with_a_key_and_falls_back_to_ollama(env):
    s = env(LLM_PROVIDER="auto")
    assert s.llm_provider == "ollama" and s.llm_fallback_provider == "" and routing.primary_provider() == "ollama"
    s = env(LLM_PROVIDER="auto", ANTHROPIC_API_KEY=KEY)
    assert (s.llm_provider, s.llm_fallback_provider, s.allow_hosted_code) == ("anthropic", "ollama", True)
    assert env(LLM_PROVIDER="auto", ANTHROPIC_API_KEY=KEY, OPENAI_API_KEY=KEY).llm_provider == "openai"


def test_naming_a_provider_is_the_opt_in_and_false_still_forbids(env, monkeypatch):
    env(LLM_PROVIDER="anthropic", ANTHROPIC_API_KEY=KEY)
    llm.check_allowed("anthropic")
    env(LLM_PROVIDER="auto", ANTHROPIC_API_KEY=KEY, ALLOW_HOSTED_CODE="false")
    calls = mock_post(monkeypatch, [Resp(200, ANTHROPIC_OK)])
    with pytest.raises(llm.LLMError, match="hosted API"):
        run_review("a.py", "x = 1\n")
    assert calls == []


def test_openai_address_follows_the_key(env):
    assert env(LLM_PROVIDER="openai", OPENAI_API_KEY=KEY).openai_base_url == "https://api.openai.com/v1"
    assert env(LLM_PROVIDER="openai", OPENAI_API_KEY="gsk_abc").openai_base_url == "https://api.groq.com/openai/v1"
    assert routing.tier_models("openai")["large"] == routing.GROQ_DEFAULT
    assert env(OPENAI_BASE_URL="http://localhost:1234/v1/").openai_base_url == "http://localhost:1234/v1"


# ---------------- tiers and requests ----------------

def test_ollama_names_in_the_env_file_are_not_sent_to_a_hosted_provider(env, monkeypatch):
    names = {"MODEL_SMALL": "qwen2.5-coder:1.5b", "MODEL_MEDIUM": "qwen2.5-coder:3b", "MODEL_LARGE": "qwen2.5-coder:7b"}
    env(LLM_PROVIDER="openai", OPENAI_API_KEY=KEY, **names)
    assert set(routing.tier_models().values()) == {"gpt-6-luna", "gpt-6.2-sol"}
    monkeypatch.setenv("MODEL_SECURITY", "qwen2.5-coder:7b")
    assert routing.resolve("security", "deep") == "gpt-6.2-sol" and routing.tier_models("ollama")["large"] == "qwen2.5-coder:7b"
    monkeypatch.setenv("OPENAI_MODEL_LARGE", "gpt-4o")
    assert routing.resolve("bug", "deep") == "gpt-4o"
    env(LLM_PROVIDER="openai", OPENAI_API_KEY=KEY, MODEL_LARGE="vendor/model:free")
    monkeypatch.delenv("OPENAI_MODEL_LARGE")
    assert routing.resolve("bug", "deep") == "vendor/model:free"


def test_tiers_and_provider_interface(env, monkeypatch):
    env(LLM_PROVIDER="openai", OPENAI_API_KEY=KEY)
    assert routing.resolve("planner", "deep") == "gpt-6-luna" and routing.resolve("bug", "deep") == "gpt-6.2-sol"
    calls = mock_post(monkeypatch, [Resp(200, OPENAI_OK), Resp(200, {"choices": [{"message": {"content": '{"text": "hi"}'}}]})])
    r = get_provider().generate("p", model_tier="heavy", max_tokens=700, schema=Plan)
    assert r.result.purpose == "adds numbers" and r.model == "gpt-6.2-sol" and r.usage.cost == pytest.approx(0.004)
    assert get_provider("openai").generate("p", "light", 100).text == "hi" and calls[1]["json"]["model"] == "gpt-6-luna"
    with pytest.raises(llm.LLMError, match="unknown model tier"):
        get_provider("openai").generate("p", "huge")
    env(LLM_PROVIDER="anthropic")
    with pytest.raises(llm.LLMError, match="ANTHROPIC_API_KEY"):
        get_provider().generate("p")


@pytest.mark.parametrize("model, thinks", [("gpt-6-luna", True), ("gpt-6.2-sol", True), ("o3", True), ("gpt-5.6-luna", True),
                                           ("gpt-4o", False), ("gpt-4o-mini", False), ("llama-3.3-70b-versatile", False)])
def test_openai_request_fits_the_model(model, thinks):
    body = llm.OpenAICompatClient(model, "u", KEY, max_output=500).payload("p", Plan)
    assert ("max_completion_tokens" in body) is thinks and ("max_tokens" in body) is not thinks and ("temperature" in body) is not thinks


@pytest.mark.parametrize("model, forced, temperature", [("claude-haiku-5-5", True, False), ("claude-sonnet-5-6", False, False),
                                                        ("claude-opus-5-6", False, False), ("claude-haiku-4-5", True, True)])
def test_anthropic_request_fits_the_model(model, forced, temperature):
    body = llm.AnthropicClient(model, KEY, max_output=500).payload("p", Plan)
    assert (body["tool_choice"]["type"] == "tool") is forced and ("temperature" in body) is temperature
    assert body["max_tokens"] == 500 if forced else body["max_tokens"] > 5000             # room to think


def test_anthropic_answer_as_text_or_empty(env, monkeypatch):
    env(LLM_PROVIDER="anthropic", ANTHROPIC_API_KEY=KEY)
    text = {"content": [{"type": "thinking", "thinking": "..."}, {"type": "text", "text": 'Here: {"purpose": "adds"}'}], "usage": {}}
    mock_post(monkeypatch, [Resp(200, {"content": [], "stop_reason": "max_tokens"}), Resp(200, text)])
    assert llm.AnthropicClient("claude-sonnet-5-6", KEY).generate("p", Plan).purpose == "adds"


def test_a_refused_parameter_is_taken_out_and_the_request_repeated(env, monkeypatch):
    env(LLM_PROVIDER="openai", OPENAI_API_KEY=KEY)
    calls = mock_post(monkeypatch, [
        Resp(400, {}, text="Unsupported parameter: 'max_tokens' is not supported with this model. Use 'max_completion_tokens' instead."),
        Resp(400, {}, text="'temperature' does not support 0.1 with this model."), Resp(200, OPENAI_OK)])
    cl = llm.OpenAICompatClient("future-model", "https://x/v1", KEY, retries=0)
    assert cl.generate("p", Plan).purpose == "adds numbers"
    assert calls[2]["json"]["max_completion_tokens"] == 1500 and "temperature" not in calls[2]["json"] and "max_tokens" not in calls[2]["json"]
    calls = mock_post(monkeypatch, [Resp(400, {}, text="tool_choice: type \"tool\" and \"any\" are not supported"), Resp(200, ANTHROPIC_OK)])
    llm.AnthropicClient("claude-haiku-5-9", KEY).generate("p", Plan)
    assert calls[1]["json"]["tool_choice"] == {"type": "auto"}
    mock_post(monkeypatch, [Resp(400, {}, text="credit balance too low")])
    with pytest.raises(llm.LLMError, match="credit balance"):
        cl.generate("p", Plan)


def test_auto_uses_ollama_when_the_hosted_provider_fails(env, monkeypatch):
    env(LLM_PROVIDER="auto", OPENAI_API_KEY=KEY)
    ollama = {"message": {"content": '{"purpose": "local"}'}, "prompt_eval_count": 5, "eval_count": 3}
    mock_post(monkeypatch, [Resp(401, {}), Resp(200, ollama)])
    monkeypatch.setattr(llm, "gate", lambda: llm.ModelGate(1))      # no model of an earlier test to unload
    cl = llm.get_client("planner", "deep")
    assert cl.generate("x", Plan).purpose == "local" and "used ollama" in cl.fallbacks[0] and cl.usage.cost == 0


# ---------------- cost ----------------

def test_cost_per_review(env, monkeypatch):
    env(LLM_PROVIDER="openai", OPENAI_API_KEY=KEY)
    mock_post(monkeypatch, [Resp(200, {**OPENAI_OK, "choices": [{"message": {"content": "{}"}}]}), Resp(200, OPENAI_OK)])
    cl = llm.get_client("planner", "deep")
    cl.generate("x", Plan)
    assert cl.usage.calls == 1 and cl.usage.prompt_tokens == 2000           # the answer that did not fit was paid for too
    assert cl.usage.cost == pytest.approx(2 * (1000 * 0.10 + 200 * 0.50) / 1e6)
    assert cost_of({"a": {"cost_usd": 0.01}, "b": {"cost_usd": 0.02}}) == pytest.approx(0.03)
    assert cost_of({"a": {"cost_usd": 0.01, "unpriced": 1}}) is None
    assert money(0.0123) == "$0.0123 (estimate from list prices)" and money(0) == "$0" and "unknown" in money(None)


def test_prices_can_be_overridden(monkeypatch):
    assert price_of("gpt-4o-2024-11-20") == PRICES["gpt-4o"] and price_of("no-such-model") is None
    monkeypatch.setenv("MODEL_PRICES", json.dumps({"no-such-model": [1, 2]}))
    assert price_of("no-such-model") == (1.0, 2.0)
    monkeypatch.setenv("MODEL_PRICES", "not json")
    assert price_of("claude-haiku-5-5") == (0.10, 0.50)


def test_review_says_where_code_goes(env, monkeypatch):
    env(LLM_PROVIDER="openai", OPENAI_API_KEY=KEY, MODEL_LARGE="gpt-4o")
    events = []
    monkeypatch.setattr(llm.httpx, "post", lambda *a, **k: Resp(401, {}))
    run_review("a.py", "def f(x):\n    return 1 / x\n", emit=events.append)
    said = " | ".join(e["msg"] for e in events if e.get("tag") == "provider")
    assert "code is sent to openai" in said and "gpt-4o is switched off by its provider on 2027-01-14" in said


# ---------------- reasoning text ----------------

@pytest.mark.parametrize("text", ['<think>a {"purpose": "no"} b</think>\n{"purpose": "yes"}', 'thoughts</think>{"purpose": "yes"}',
                                  '<think>\n\n</think>\n```json\n{"purpose": "yes"}\n```', '{"purpose": "yes"}'])
def test_thinking_is_removed_before_the_json(text):
    assert extract_json(text) == {"purpose": "yes"}


def test_unfinished_thinking_leaves_no_answer():
    assert strip_thinking("<think>still going") == ""
    with pytest.raises(json.JSONDecodeError):
        extract_json('<think>maybe {"purpose": "no"}')
