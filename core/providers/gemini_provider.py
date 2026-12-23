"""Google Gemini (generateContent API) with JSON output."""
from __future__ import annotations

import os
from dataclasses import dataclass, field

from core.providers.base import CallStats, LLMClient, LLMError, Provider, T, Usage, extract_json, json_instruction


@dataclass
class GeminiClient:
    model: str
    api_key: str
    base_url: str = "https://generativelanguage.googleapis.com/v1beta"
    timeout: float = 120.0
    retries: int = 2
    max_output: int = 1500
    usage: Usage = field(default_factory=Usage)
    stats: CallStats = field(default_factory=CallStats)

    def generate(self, prompt: str, schema: type[T]) -> T:
        from core import llm
        config: dict = {"temperature": 0.1, "responseMimeType": "application/json",
                  # thinking models count reasoning tokens against the output limit: leave headroom
                  "maxOutputTokens": self.max_output * 2}
        budget = os.getenv("GEMINI_THINKING_BUDGET", "").strip()
        if budget.lstrip("-").isdigit():
            config["thinkingConfig"] = {"thinkingBudget": int(budget)}
        payload = {"systemInstruction": {"parts": [{"text": json_instruction(schema)}]},
                   "contents": [{"role": "user", "parts": [{"text": prompt}]}], "generationConfig": config}
        headers = {"x-goog-api-key": self.api_key, "content-type": "application/json"}  # key never in the URL

        def parse(data: dict) -> tuple[dict, int, int]:
            parts = data["candidates"][0]["content"]["parts"]
            text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
            u = data.get("usageMetadata") or {}
            return extract_json(text), u.get("promptTokenCount", 0) or 0, u.get("candidatesTokenCount", 0) or 0
        return llm._hosted_call("gemini", f"{self.base_url}/models/{self.model}:generateContent", headers, payload,
                            self.timeout, self.retries, parse, schema, self.usage, self.stats, self.model)


class GeminiProvider(Provider):
    name = "gemini"

    def configured(self) -> str:
        return "" if self.settings.gemini_api_key else "provider gemini needs GEMINI_API_KEY (or GOOGLE_API_KEY)"

    def client(self, model: str, max_output: int) -> LLMClient:
        if (missing := self.configured()):
            raise LLMError(missing)
        s = self.settings
        return GeminiClient(model=model, api_key=s.gemini_api_key, base_url=s.gemini_base_url,
                            timeout=min(s.llm_timeout, 180), retries=s.llm_retries, max_output=max_output)
