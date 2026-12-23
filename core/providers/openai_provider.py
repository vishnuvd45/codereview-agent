"""OpenAI, and every server that speaks its chat API (Groq, OpenRouter, LM Studio, vLLM): set OPENAI_BASE_URL."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from core.providers import presets
from core.providers.base import (
    CallStats,
    LLMClient,
    LLMError,
    Provider,
    T,
    Usage,
    extract_json,
    inline_refs,
    json_instruction,
)
from core.providers.ollama_provider import THINKING_TOKENS, THINKS

if TYPE_CHECKING:
    from app.config import Settings

# Models that think before they answer. They refuse `max_tokens` and any temperature but 1, and their thinking counts as
# output. (OpenAI's documentation and reports of rejected requests, checked 2026-12-22.)
REASONING = re.compile(r"^(?:openai/)?(?:gpt-(?:[5-9]|\d\d)|o\d)")
THINKING_ROOM = 6000


@dataclass
class OpenAICompatClient:
    model: str
    base_url: str
    api_key: str
    timeout: float = 120.0
    retries: int = 2
    max_output: int = 1500
    label: str = "openai-compatible"
    json_mode: str = "object"                      # see core/providers/presets.py
    usage: Usage = field(default_factory=Usage)
    stats: CallStats = field(default_factory=CallStats)

    def payload(self, prompt: str, schema: type[T]) -> dict:
        body: dict = {"model": self.model, "messages": [{"role": "system", "content": json_instruction(schema)},
                                                        {"role": "user", "content": prompt}],
                      "response_format": {"type": "json_object"}}
        if self.json_mode == "schema":
            body["response_format"] = {"type": "json_schema", "json_schema": {"name": schema.__name__, "strict": True,
                                                                              "schema": inline_refs(schema.model_json_schema())}}
        if REASONING.match(self.model):
            body |= {"max_completion_tokens": self.max_output + THINKING_ROOM,
                     "reasoning_effort": os.getenv("OPENAI_REASONING_EFFORT", "low").strip() or "low"}
        else:
            body |= {"temperature": 0.1, "max_tokens": self.max_output + (THINKING_TOKENS if THINKS.search(self.model) else 0)}
        return body

    def generate(self, prompt: str, schema: type[T]) -> T:
        from core import llm
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}

        def parse(data: dict) -> tuple[dict, int, int]:
            u = data.get("usage") or {}
            return (extract_json(data["choices"][0]["message"]["content"]), u.get("prompt_tokens", 0) or 0,
                    u.get("completion_tokens", 0) or 0)
        return llm._hosted_call(self.label, f"{self.base_url}/chat/completions", headers, self.payload(prompt, schema),
                                self.timeout, self.retries, parse, schema, self.usage, self.stats, self.model)


class OpenAIProvider(Provider):
    name = "openai"

    def configured(self) -> str:
        from core import llm
        return "" if self.settings.openai_api_key or not llm.is_hosted("openai") else "LLM_PROVIDER=openai needs OPENAI_API_KEY"

    def client(self, model: str, max_output: int) -> LLMClient:
        if (missing := self.configured()):
            raise LLMError(missing)
        s = self.settings
        return OpenAICompatClient(model=model, base_url=s.openai_base_url, api_key=s.openai_api_key,
                                  timeout=min(s.llm_timeout, 180), retries=s.llm_retries, max_output=max_output)


class PresetProvider(Provider):
    """A named host or local server from core/providers/presets.py."""

    def __init__(self, settings: Settings, name: str):
        super().__init__(settings)
        self.name = name

    def configured(self) -> str:
        from core import llm, routing
        p = presets.PRESETS[self.name]
        if llm.is_hosted(self.name) and p.key_env and not presets.api_key(self.name):
            return f"LLM_PROVIDER={self.name} needs {p.key_env}"
        if not routing.tier_models(self.name).get("large"):
            return (f"no model is set for {p.label}: set {presets.variable(self.name, 'MODEL')}=<name>. "
                    f"`python cli.py --models {self.name}` lists what it offers")
        return ""

    def client(self, model: str, max_output: int) -> LLMClient:
        if (missing := self.configured()):
            raise LLMError(missing)
        from core import llm
        s, p = self.settings, presets.PRESETS[self.name]
        return OpenAICompatClient(model=model, base_url=presets.base_url(self.name), api_key=presets.api_key(self.name), label=self.name,
                                  json_mode=p.json_mode, timeout=min(s.llm_timeout, 180) if llm.is_hosted(self.name) else s.llm_timeout,
                                  retries=s.llm_retries, max_output=max_output)


def list_models(name: str) -> list[str]:
    """Model names the host offers right now (GET /models). No code is sent, so no permission is needed."""
    import httpx

    from core import llm
    if name == "openai":
        s = llm.get_settings()
        url, key = s.openai_base_url, s.openai_api_key
    elif name in presets.PRESETS:
        url, key = presets.base_url(name), presets.api_key(name)
    else:
        raise LLMError(f"unknown host '{name}' (use openai, {', '.join(presets.PRESETS)})")
    try:
        r = httpx.get(f"{url}/models", headers={"Authorization": f"Bearer {key}"} if key else {}, timeout=20)
        r.raise_for_status()
        data = r.json()
        return sorted(str(m["id"]) for m in (data["data"] if isinstance(data, dict) else data))
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as e:
        raise LLMError(f"{name}: the model list could not be read from {url}/models ({llm.redact(str(e))[:160]})") from e
