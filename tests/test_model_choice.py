"""Named hosts and local servers (core/providers/presets.py), larger Ollama models, Ollama on another machine. Stand-in answers:
no request leaves the test."""

import httpx
import pytest

import cli
from app.config import get_settings
from core import llm, resources, routing
from core.models import Plan
from core.providers import NAMES, PRESETS, get_provider, presets
from core.providers.openai_provider import list_models

KEY = "sk-test-1234567890abcdef"


@pytest.fixture
def env(monkeypatch):
    def delete(name, **_):                               # set first, so that what a test or cli.main sets is undone afterwards
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)
    for n in PRESETS:
        for suffix in ("API_KEY", "MODEL", "MODEL_SMALL", "MODEL_MEDIUM", "MODEL_LARGE", "BASE_URL"):
            delete(presets.variable(n, suffix))
        delete(PRESETS[n].key_env or "NOTHING")
    for name in ("LLM_PROVIDER", "LLM_FALLBACK_PROVIDER", "ALLOW_HOSTED_CODE", "MODEL_FORCE", "MODEL_PROFILE", "MODEL_PREMIUM", "OLLAMA_BASE_URL",
                 "MODEL_SMALL", "MODEL_MEDIUM", "MODEL_LARGE", "MODEL_DEFAULT"):
        delete(name)

    def apply(**kw):
        for k, v in kw.items():
            monkeypatch.setenv(k, v)
        get_settings.cache_clear()
    get_settings.cache_clear()
    yield apply
    get_settings.cache_clear()


class Answer:
    text, headers = "", {}

    def __init__(self, data, status=200):
        self.data, self.status_code = data, status

    def json(self):
        return self.data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise httpx.HTTPStatusError("refused", request=httpx.Request("GET", "http://x"), response=httpx.Response(self.status_code))


def _record(monkeypatch):
    sent = []

    def post(url, headers=None, json=None, timeout=None):
        sent.append((url, headers or {}, json, timeout))
        return Answer({"choices": [{"message": {"content": '{"purpose": "ok"}'}}], "usage": {"prompt_tokens": 1, "completion_tokens": 1},
                       "message": {"content": '{"purpose": "ok"}'}, "done_reason": "stop"})
    monkeypatch.setattr(httpx, "post", post)
    return sent


@pytest.mark.parametrize("name", [n for n in PRESETS if PRESETS[n].key_env])
def test_every_hosted_name_reaches_its_own_address_with_its_own_key(env, monkeypatch, name):
    env(LLM_PROVIDER=name, **{PRESETS[name].key_env: KEY, presets.variable(name, "MODEL"): "some/model"})
    sent = _record(monkeypatch)
    c = get_provider().client(routing.resolve("security", "deep", "high"), 1000)
    assert c.generate("p", Plan).purpose == "ok"
    url, headers, body, _ = sent[0]
    assert url == PRESETS[name].url + "/chat/completions" and headers == {"Authorization": f"Bearer {KEY}"} and body["model"] == "some/model"
    assert KEY not in llm.redact(f"failed with {KEY}")


def test_a_key_alone_never_sends_code_anywhere(env):
    env(OPENROUTER_API_KEY=KEY, OPENROUTER_MODEL="a/b")
    assert get_settings().llm_provider == "ollama"
    with pytest.raises(llm.LLMError, match="leave this machine"):
        get_provider("openrouter")
    env(LLM_PROVIDER="openrouter", ALLOW_HOSTED_CODE="false")
    with pytest.raises(llm.LLMError, match="leave this machine"):
        get_provider()


def test_a_local_server_needs_no_key_and_no_permission_but_a_rented_one_does(env, monkeypatch):
    env(LMSTUDIO_MODEL="qwen2.5-coder-14b", LLM_PROVIDER="lmstudio", ALLOW_HOSTED_CODE="false")
    sent = _record(monkeypatch)
    c = get_provider().client("qwen2.5-coder-14b", 1000)
    c.generate("p", Plan)
    assert sent[0][0] == "http://localhost:1234/v1/chat/completions" and sent[0][1] == {} and c.usage.unpriced == 0
    assert sent[0][2]["response_format"]["json_schema"]["schema"]["properties"]        # the server is told the exact shape
    env(LMSTUDIO_BASE_URL="https://gpu.example.com/v1")
    with pytest.raises(llm.LLMError, match="leave this machine"):
        get_provider()


def test_missing_settings_are_named_before_a_review_starts(env, capsys, tmp_path):
    f = tmp_path / "a.py"
    f.write_text("x = 1\n")
    assert cli.main([str(f), "--provider", "groq"]) == 2 and "GROQ_API_KEY" in capsys.readouterr().err
    env(GROQ_API_KEY=KEY)
    assert cli.main([str(f), "--provider", "groq"]) == 2 and "GROQ_MODEL" in capsys.readouterr().err


def test_one_model_or_one_per_tier(env):
    env(LLM_PROVIDER="mistral", MISTRAL_MODEL="m")
    assert set(routing.tier_models().values()) == {"m"}
    env(MISTRAL_MODEL_LARGE="big")
    assert routing.tier_models() == {"small": "m", "medium": "m", "large": "big"}


def test_the_list_of_models_comes_from_the_host(env, monkeypatch, capsys):
    env(TOGETHER_API_KEY=KEY)
    seen = []
    monkeypatch.setattr(httpx, "get", lambda url, headers=None, timeout=None: seen.append((url, headers)) or Answer([{"id": "b"}, {"id": "a"}]))
    assert list_models("together") == ["a", "b"] and seen == [("https://api.together.ai/v1/models", {"Authorization": f"Bearer {KEY}"})]
    monkeypatch.setattr(httpx, "get", lambda *a, **k: Answer({}, 401))
    assert cli.main(["--models", "together"]) == 2
    out = capsys.readouterr().err
    assert "could not be read" in out and KEY not in out


def test_profiles_only_change_the_models_when_asked(env, monkeypatch):
    assert routing.tier_models()["large"] == "qwen2.5-coder:7b" and routing.profile_name() == "laptop"
    env(MODEL_PROFILE="80GB")
    assert routing.tier_models()["large"] == "llama3.3:70b"
    assert routing.fallback_chain("llama3.3:70b") == ["llama3.3:70b", "qwen2.5-coder:32b", "qwen2.5-coder:14b"]
    env(MODEL_LARGE="my-model:1b")
    assert routing.tier_models()["large"] == "my-model:1b"                       # a name of the user always wins
    env(MODEL_PROFILE="huge")
    with pytest.raises(ValueError, match="16gb"):
        routing.tier_models()
    for vram, wanted in ((4, "laptop"), (16, "16gb"), (24, "24gb"), (48, "48gb"), (80, "80gb"), (None, "laptop")):
        monkeypatch.setattr(resources, "vram_total_mb", lambda vram=vram: vram and vram * 1024)
        env(MODEL_PROFILE="auto")
        assert routing.profile_name() == wanted


def test_a_smaller_thinking_model_does_not_replace_a_70b_by_itself(env, monkeypatch):
    monkeypatch.setattr(resources, "installed_models", lambda: frozenset({"deepseek-r1:14b", "deepseek-r1:70b"}))
    assert routing.premium_model() == "deepseek-r1:14b"
    env(MODEL_PROFILE="80gb")
    assert routing.premium_model() == ""
    env(MODEL_PREMIUM="deepseek-r1:70b")
    assert routing.premium_model() == "deepseek-r1:70b"


def test_ollama_on_a_rented_gpu(env, monkeypatch):
    env(OLLAMA_BASE_URL="http://gpu-box:11434", OLLAMA_API_KEY=KEY)
    monkeypatch.setattr(resources, "ollama_loaded", lambda: pytest.fail("the memory of this machine does not matter"))
    assert resources.too_tight_for("qwen2.5-coder:7b") is None and resources.auto_concurrency() == 1
    sent = _record(monkeypatch)
    llm.OllamaClient(model="m", base_url="http://gpu-box:11434", unload_on_switch=False).generate("p", Plan)
    assert sent[0][1]["Authorization"] == f"Bearer {KEY}"
    from core.providers.ollama_provider import ollama_auth
    assert ollama_auth("http://localhost:11434") == {}


def test_a_cloud_model_behind_a_local_ollama_needs_permission(env, monkeypatch):
    env()
    with pytest.raises(llm.LLMError, match="Ollama's servers"):
        get_provider("ollama").client("gpt-oss:120b-cloud", 100)
    env(ALLOW_HOSTED_CODE="true")
    sent = _record(monkeypatch)
    get_provider("ollama").client("gpt-oss:120b-cloud", 100).generate("p", Plan)
    chat = [s for s in sent if s[0].endswith("/api/chat")][0]
    assert "format" not in chat[2] and "JSON schema" in chat[2]["messages"][0]["content"]
    env(ALLOW_HOSTED_CODE="", OLLAMA_BASE_URL="https://ollama.com")
    with pytest.raises(llm.LLMError, match="leave this machine"):
        get_provider("ollama")


def test_names_in_the_settings_file_of_a_repository_cannot_send_code_away(env):
    from core import config_file
    assert "openrouter" in NAMES and config_file.parse("llm_provider: openrouter\n", "x").llm_provider == "openrouter"
    out = cli.choose(cli._parser().parse_args(["a.py"]), "llm_provider: openrouter\n")
    assert get_settings().llm_provider == "ollama" and "ignored" in out.notes[0]


def test_model_overview(env, capsys):
    env(MODEL_PROFILE="24gb")
    assert cli.main(["--models"]) == 0
    out = capsys.readouterr().out
    assert "profile: 24gb" in out and "qwen2.5-coder:32b" in out and "this machine" in out
