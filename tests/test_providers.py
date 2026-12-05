"""Phase 5: Anthropic / Gemini / OpenAI-compatible adapters, retries, rate limits, opt-in, fallback provider.
All HTTP is mocked: no request leaves the test machine and no real key is used."""
import json

import httpx
import pytest

from app.config import get_settings
from core import llm, routing
from core.models import Plan

KEY = "sk-test-SECRET-1234567890"


class Resp:
    def __init__(self, status=200, body=None, headers=None, text=""):
        self.status_code, self._body, self.headers = status, body, headers or {}
        self.text = text or json.dumps(body or {})

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise httpx.HTTPStatusError(f"HTTP {self.status_code}", request=None, response=None)


@pytest.fixture
def cfg(monkeypatch):
    """Override settings for core.llm (get_settings is cached) and record sleeps instead of waiting."""
    def apply(**kw):
        s = get_settings()
        new = s.__class__(**{**s.__dict__, **kw})
        monkeypatch.setattr(llm, "get_settings", lambda: new)
        monkeypatch.setenv("LLM_PROVIDER", new.llm_provider)
        import core.graph
        monkeypatch.setattr(core.graph, "get_settings", lambda: new)
        return new
    sleeps = []
    monkeypatch.setattr(llm, "_sleep", sleeps.append)
    apply.sleeps = sleeps
    return apply


def mock_post(monkeypatch, responses):
    calls = []

    def post(url, headers=None, json=None, timeout=None):  # noqa: A002
        calls.append({"url": url, "headers": headers or {}, "json": json})
        r = responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r
    monkeypatch.setattr(llm.httpx, "post", post)
    return calls


ANTHROPIC_OK = {"content": [{"type": "text", "text": "ok"},
                            {"type": "tool_use", "name": "answer", "input": {"purpose": "adds numbers"}}],
                "usage": {"input_tokens": 120, "output_tokens": 15}}
GEMINI_OK = {"candidates": [{"content": {"parts": [{"text": "thinking...", "thought": True},
                                                   {"text": '{"purpose": "adds numbers"}'}]}}],
             "usageMetadata": {"promptTokenCount": 90, "candidatesTokenCount": 10}}


def test_anthropic_adapter_uses_forced_tool_and_header_key(cfg, monkeypatch):
    cfg(llm_provider="anthropic", anthropic_api_key=KEY, allow_hosted_code=True)
    calls = mock_post(monkeypatch, [Resp(200, ANTHROPIC_OK)])
    cl = llm.get_client("planner", "deep")
    plan = cl.generate("describe", Plan)
    assert plan.purpose == "adds numbers" and cl.usage.prompt_tokens == 120 and cl.usage.output_tokens == 15
    c = calls[0]
    assert c["url"] == "https://api.anthropic.com/v1/messages" and c["headers"]["x-api-key"] == KEY
    assert c["json"]["tool_choice"] == {"type": "tool", "name": "answer"}
    assert "$ref" not in json.dumps(c["json"]["tools"][0]["input_schema"])  # references inlined
    assert c["json"]["model"] == routing.tier_models("anthropic")["small"]   # planner -> small tier


def test_gemini_adapter_key_in_header_not_url(cfg, monkeypatch):
    cfg(llm_provider="gemini", gemini_api_key=KEY, allow_hosted_code=True)
    calls = mock_post(monkeypatch, [Resp(200, GEMINI_OK)])
    cl = llm.get_client("critic", "standard")
    assert cl.generate("x", Plan).purpose == "adds numbers"   # "thought" parts ignored
    c = calls[0]
    assert KEY not in c["url"] and c["headers"]["x-goog-api-key"] == KEY
    assert c["url"].endswith(f"/models/{routing.tier_models('gemini')['medium']}:generateContent")
    assert c["json"]["generationConfig"]["responseMimeType"] == "application/json"


def test_rate_limit_honours_retry_after_with_cap_then_succeeds(cfg, monkeypatch):
    cfg(llm_provider="anthropic", anthropic_api_key=KEY, allow_hosted_code=True, llm_retry_max_wait=10.0)
    mock_post(monkeypatch, [Resp(429, {}, {"retry-after": "3"}), Resp(429, {}, {"retry-after": "120"}),
                            Resp(200, ANTHROPIC_OK)])
    assert llm.get_client("planner").generate("x", Plan).purpose == "adds numbers"
    assert cfg.sleeps == [3.0, 10.0]  # Retry-After honoured, capped at LLM_RETRY_MAX_WAIT


def test_rate_limit_exhausted_and_bounded_retries(cfg, monkeypatch):
    cfg(llm_provider="anthropic", anthropic_api_key=KEY, allow_hosted_code=True, llm_retries=2)
    calls = mock_post(monkeypatch, [Resp(429, {})] * 3)
    with pytest.raises(llm.RateLimitError):
        llm.get_client("planner").generate("x", Plan)
    assert len(calls) == 3  # retries + 1, never more


def test_server_errors_and_timeouts_retry_then_succeed(cfg, monkeypatch):
    cfg(llm_provider="gemini", gemini_api_key=KEY, allow_hosted_code=True)
    mock_post(monkeypatch, [Resp(503, {}), httpx.ReadTimeout("slow"), Resp(200, GEMINI_OK)])
    assert llm.get_client("planner").generate("x", Plan).purpose == "adds numbers"
    assert len(cfg.sleeps) == 2


def test_auth_error_not_retried_and_key_never_in_messages(cfg, monkeypatch, caplog):
    cfg(llm_provider="anthropic", anthropic_api_key=KEY, allow_hosted_code=True)
    calls = mock_post(monkeypatch, [Resp(401, {"error": f"bad key {KEY}"}, text=f"invalid x-api-key {KEY}")])
    with pytest.raises(llm.LLMError) as e:
        llm.get_client("planner").generate("x", Plan)
    assert len(calls) == 1 and KEY not in str(e.value)
    mock_post(monkeypatch, [Resp(400, {}, text=f"bad request for key {KEY}")])
    with pytest.raises(llm.LLMError) as e:
        llm.get_client("planner").generate("x", Plan)
    assert KEY not in str(e.value) and "***" in str(e.value)
    assert KEY not in caplog.text
    assert llm.redact(f"Authorization: Bearer {KEY}") == "Authorization: Bearer ***"


def test_hosted_provider_requires_explicit_opt_in(cfg, monkeypatch):
    cfg(llm_provider="anthropic", anthropic_api_key=KEY, allow_hosted_code=False)
    calls = mock_post(monkeypatch, [Resp(200, ANTHROPIC_OK)])
    with pytest.raises(llm.LLMError, match="ALLOW_HOSTED_CODE=true"):
        llm.get_client("planner").generate("x", Plan)
    from core.graph import run_review
    with pytest.raises(llm.LLMError, match="ALLOW_HOSTED_CODE"):
        run_review("a.py", "x = 1\n")
    assert calls == []  # nothing was sent
    cfg(llm_provider="openai", openai_base_url="http://localhost:1234/v1", openai_api_key="", allow_hosted_code=False)
    assert llm.is_hosted("openai") is False  # a local OpenAI-compatible server (LM Studio, vLLM) needs no opt-in
    cfg(llm_provider="openai", openai_base_url="https://api.groq.com/openai/v1", allow_hosted_code=False)
    assert llm.is_hosted("openai") is True


def test_fallback_provider_takes_over_on_failure(cfg, monkeypatch):
    cfg(llm_provider="anthropic", anthropic_api_key=KEY, allow_hosted_code=True, llm_retries=1,
        llm_fallback_provider="ollama", ollama_base_url="http://127.0.0.1:9")
    ollama_ok = {"message": {"content": '{"purpose": "from ollama"}'}, "prompt_eval_count": 5, "eval_count": 3}
    calls = mock_post(monkeypatch, [Resp(500, {}), Resp(500, {}), Resp(200, ollama_ok)])
    monkeypatch.setattr(llm, "gate", lambda: llm.ModelGate(1))
    cl = llm.get_client("planner", "deep")
    assert cl.generate("x", Plan).purpose == "from ollama"
    assert calls[-1]["url"] == "http://127.0.0.1:9/api/chat"
    assert calls[-1]["json"]["model"] == routing.tier_models("ollama")["small"]  # same routing table, ollama tiers
    assert cl.model == routing.tier_models("ollama")["small"] and "used ollama" in cl.fallbacks[0]
    assert cl.usage.calls == 1


def test_provider_specific_tier_overrides(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "ollama")
    monkeypatch.setenv("ANTHROPIC_MODEL_LARGE", "claude-custom")
    monkeypatch.setenv("MODEL_SECURITY", "qwen2.5-coder:7b")
    assert routing.tier_models("anthropic")["large"] == "claude-custom"
    assert routing.resolve("security", "standard", "high", "ollama") == "qwen2.5-coder:7b"
    # MODEL_<ROLE> pins the primary provider only; the fallback provider keeps its own tiers
    assert routing.resolve("security", "standard", "high", "anthropic") == "claude-custom"


def test_health_never_returns_keys(monkeypatch):
    from fastapi.testclient import TestClient

    from app import main
    s = get_settings()
    new = s.__class__(**{**s.__dict__, "anthropic_api_key": KEY, "gemini_api_key": KEY})
    monkeypatch.setattr(main, "get_settings", lambda: new)
    monkeypatch.setattr(llm, "get_settings", lambda: new)
    body = TestClient(main.app).get("/api/health").text
    assert KEY not in body
    h = json.loads(body)
    assert h["providers"]["anthropic"] == {"configured": True, "hosted": True, "allowed": False}
