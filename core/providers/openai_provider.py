"""OpenAI, and every server that speaks its chat API (Groq, OpenRouter, LM Studio, vLLM): set OPENAI_BASE_URL."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field

from core.providers.base import CallStats, LLMClient, LLMError, Provider, T, Usage, extract_json, json_instruction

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
    usage: Usage = field(default_factory=Usage)
    stats: CallStats = field(default_factory=CallStats)

    def payload(self, prompt: str, schema: type[T]) -> dict:
        body: dict = {"model": self.model, "messages": [{"role": "system", "content": json_instruction(schema)},
                                                        {"role": "user", "content": prompt}],
                      "response_format": {"type": "json_object"}}
        if REASONING.match(self.model):
            body |= {"max_completion_tokens": self.max_output + THINKING_ROOM,
                     "reasoning_effort": os.getenv("OPENAI_REASONING_EFFORT", "low").strip() or "low"}
        else:
            body |= {"temperature": 0.1, "max_tokens": self.max_output}
        return body

    def generate(self, prompt: str, schema: type[T]) -> T:
        from core import llm
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}

        def parse(data: dict) -> tuple[dict, int, int]:
            u = data.get("usage") or {}
            return (extract_json(data["choices"][0]["message"]["content"]), u.get("prompt_tokens", 0) or 0,
                    u.get("completion_tokens", 0) or 0)
        return llm._hosted_call("openai-compatible", f"{self.base_url}/chat/completions", headers, self.payload(prompt, schema),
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
