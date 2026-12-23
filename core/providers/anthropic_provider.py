"""Anthropic's Messages API. The answer is a call of one tool whose input has the schema of the wanted object."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field

from core.providers.base import CallStats, LLMClient, LLMError, Provider, T, Usage, extract_json, inline_refs

# Up to Claude 4.6 a request may set the temperature and force a tool call. Later models refuse the temperature, and all but
# Haiku refuse a forced tool; they think first, and that counts as output. (Anthropic's migration guides, 2026-12-22.)
CLASSIC = re.compile(r"^claude-(?:3|(?:haiku|sonnet|opus)-4)")
FORCED_TOOL = re.compile(r"^claude-(?:3|(?:haiku|sonnet|opus)-4|haiku-5)")
THINKING_ROOM = 6000


@dataclass
class AnthropicClient:
    model: str
    api_key: str
    base_url: str = "https://api.anthropic.com"
    timeout: float = 120.0
    retries: int = 2
    max_output: int = 1500
    usage: Usage = field(default_factory=Usage)
    stats: CallStats = field(default_factory=CallStats)

    def payload(self, prompt: str, schema: type[T]) -> dict:
        body: dict = {
            "model": self.model, "max_tokens": self.max_output,
            "system": "You are one agent in a code review system. Answer only by calling the `answer` tool.",
            "messages": [{"role": "user", "content": prompt}],
            "tools": [{"name": "answer", "description": "Return the structured answer. Call it exactly once.",
                       "input_schema": inline_refs(schema.model_json_schema())}],
        }
        if CLASSIC.match(self.model):
            body["temperature"] = 0.1
        if FORCED_TOOL.match(self.model):
            body["tool_choice"] = {"type": "tool", "name": "answer"}
        else:
            body["tool_choice"] = {"type": "auto"}
            body["max_tokens"] = self.max_output + THINKING_ROOM
            body["output_config"] = {"effort": os.getenv("ANTHROPIC_EFFORT", "low").strip() or "low"}
        return body

    def generate(self, prompt: str, schema: type[T]) -> T:
        from core import llm
        headers = {"x-api-key": self.api_key, "anthropic-version": "2023-06-01", "content-type": "application/json"}

        def parse(data: dict) -> tuple[dict, int, int]:
            u = data.get("usage") or {}
            tokens = u.get("input_tokens", 0) or 0, u.get("output_tokens", 0) or 0
            block = next((b for b in data["content"] if b.get("type") == "tool_use"), None)
            if block is not None:
                return block["input"], *tokens
            text = "".join(b.get("text", "") for b in data["content"] if b.get("type") == "text")
            if not text:
                raise ValueError(f"no answer (stop reason: {data.get('stop_reason')})")
            return extract_json(text), *tokens         # without a forced call the model may write the JSON as text
        return llm._hosted_call("anthropic", f"{self.base_url}/v1/messages", headers, self.payload(prompt, schema), self.timeout,
                                self.retries, parse, schema, self.usage, self.stats, self.model)


class AnthropicProvider(Provider):
    name = "anthropic"

    def configured(self) -> str:
        return "" if self.settings.anthropic_api_key else "provider anthropic needs ANTHROPIC_API_KEY"

    def client(self, model: str, max_output: int) -> LLMClient:
        if (missing := self.configured()):
            raise LLMError(missing)
        s = self.settings
        return AnthropicClient(model=model, api_key=s.anthropic_api_key, base_url=s.anthropic_base_url,
                               timeout=min(s.llm_timeout, 180), retries=s.llm_retries, max_output=max_output)
