"""LLM clients.

- OllamaClient: free, local (default). Uses Ollama structured outputs so the model
  must produce JSON matching the Pydantic schema.
- OpenAICompatClient: any OpenAI-compatible API (Groq, Gemini, OpenRouter, OpenAI).
  Useful for a fast hosted demo on a free tier.

Both return a validated Pydantic object, retry on bad output, and record token usage.
"""
import json
import logging
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Protocol, TypeVar

import httpx
from pydantic import BaseModel, ValidationError

from app.config import get_settings

log = logging.getLogger(__name__)
T = TypeVar("T", bound=BaseModel)

ROLES = ("planner", "specialist", "tests", "critic")


class LLMError(RuntimeError):
    pass


@dataclass
class Usage:
    calls: int = 0
    prompt_tokens: int = 0
    output_tokens: int = 0
    seconds: float = 0.0


class LLMClient(Protocol):
    model: str
    usage: Usage

    def generate(self, prompt: str, schema: type[T]) -> T: ...


def _extract_json(text: str) -> dict:
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        m = re.search(r"\{[\s\S]*\}", text)
        if not m:
            raise
        return json.loads(m.group(0))


MAX_OUTPUT = {"planner": 500, "specialist": 1000, "tests": 1500, "critic": 1800}


class _CallStats:
    """Per-thread timing of the last call, so parallel agents sharing one client each see their own numbers."""

    def __init__(self):
        self._local = threading.local()

    def set(self, **stats):
        self._local.last = stats

    def last(self) -> dict:
        return getattr(self._local, "last", {})


@dataclass
class OllamaClient:
    model: str
    base_url: str = "http://localhost:11434"
    timeout: float = 300.0
    num_ctx: int = 16384
    retries: int = 2
    max_output: int = 1500
    usage: Usage = field(default_factory=Usage)
    stats: _CallStats = field(default_factory=_CallStats)

    def _ctx_for(self, prompt: str) -> int:
        """Smallest context window that fits the prompt plus the answer. Smaller is much faster."""
        need = len(prompt) // 3 + 2048
        size = 4096
        while size < need and size < self.num_ctx:
            size *= 2
        return min(size, self.num_ctx)

    def generate(self, prompt: str, schema: type[T]) -> T:
        payload = {
            "model": self.model,
            "messages": [{"role": "user", "content": prompt}],
            "format": schema.model_json_schema(),
            "stream": False,
            "options": {"temperature": 0.1, "num_ctx": self._ctx_for(prompt), "num_predict": self.max_output},
            "keep_alive": "30m",  # keep the model in GPU memory between reviews
        }
        last: Exception | None = None
        for attempt in range(self.retries + 1):
            start = time.perf_counter()
            try:
                r = httpx.post(f"{self.base_url}/api/chat", json=payload, timeout=self.timeout)
                if r.status_code == 404:
                    raise LLMError(f"Model '{self.model}' not found. Run: ollama pull {self.model}")
                r.raise_for_status()
                data = r.json()
                result = schema.model_validate(_extract_json(data["message"]["content"]))
                wall = time.perf_counter() - start
                model_s = (data.get("total_duration") or 0) / 1e9
                self.usage.calls += 1
                self.usage.prompt_tokens += data.get("prompt_eval_count", 0) or 0
                self.usage.output_tokens += data.get("eval_count", 0) or 0
                self.usage.seconds += wall
                self.stats.set(wall=round(wall, 1), model=round(model_s, 1),
                               queued=round(max(0.0, wall - model_s), 1) if model_s else None,
                               load=round((data.get("load_duration") or 0) / 1e9, 1),
                               prompt_tokens=data.get("prompt_eval_count", 0), output_tokens=data.get("eval_count", 0),
                               tokens_per_s=round((data.get("eval_count") or 0) / max((data.get("eval_duration") or 1) / 1e9, 1e-3), 1))
                return result
            except LLMError:
                raise
            except httpx.ConnectError as e:
                raise LLMError(f"Cannot reach Ollama at {self.base_url}. Is it running? ({e})") from e
            except (httpx.HTTPError, KeyError, json.JSONDecodeError, ValidationError) as e:
                last = e
                log.warning("%s attempt %d failed: %s", self.model, attempt + 1, str(e)[:200])
        raise LLMError(f"{self.model} gave no valid answer after {self.retries + 1} tries: {str(last)[:200]}")


@dataclass
class OpenAICompatClient:
    model: str
    base_url: str
    api_key: str
    timeout: float = 120.0
    retries: int = 2
    max_output: int = 1500
    usage: Usage = field(default_factory=Usage)
    stats: _CallStats = field(default_factory=_CallStats)

    def generate(self, prompt: str, schema: type[T]) -> T:
        schema_text = json.dumps(schema.model_json_schema())
        messages = [
            {"role": "system", "content": f"Reply with one JSON object that matches this JSON schema, and nothing else:\n{schema_text}"},
            {"role": "user", "content": prompt},
        ]
        last: Exception | None = None
        for attempt in range(self.retries + 1):
            start = time.perf_counter()
            try:
                r = httpx.post(
                    f"{self.base_url}/chat/completions",
                    headers={"Authorization": f"Bearer {self.api_key}"},
                    json={"model": self.model, "messages": messages, "temperature": 0.1, "max_tokens": self.max_output,
                          "response_format": {"type": "json_object"}},
                    timeout=self.timeout,
                )
                if r.status_code == 429:
                    time.sleep(2 + attempt * 3)
                    raise httpx.HTTPError("rate limited")
                r.raise_for_status()
                data = r.json()
                result = schema.model_validate(_extract_json(data["choices"][0]["message"]["content"]))
                u = data.get("usage") or {}
                wall = time.perf_counter() - start
                self.usage.calls += 1
                self.usage.prompt_tokens += u.get("prompt_tokens", 0) or 0
                self.usage.output_tokens += u.get("completion_tokens", 0) or 0
                self.usage.seconds += wall
                self.stats.set(wall=round(wall, 1), model=None, queued=None, prompt_tokens=u.get("prompt_tokens", 0),
                               output_tokens=u.get("completion_tokens", 0))
                return result
            except (httpx.HTTPError, KeyError, IndexError, json.JSONDecodeError, ValidationError) as e:
                last = e
                log.warning("%s attempt %d failed: %s", self.model, attempt + 1, str(e)[:200])
        raise LLMError(f"{self.model} gave no valid answer after {self.retries + 1} tries: {str(last)[:200]}")


def model_for(role: str) -> str:
    s = get_settings()
    return {"planner": s.model_planner, "specialist": s.model_specialist,
            "tests": s.model_tests, "critic": s.model_critic}.get(role, s.model_default)


def get_client(role: str) -> LLMClient:
    """One client per role, so each role can use a different model (model routing)."""
    s = get_settings()
    model = model_for(role)
    if s.llm_provider == "ollama":
        return OllamaClient(model=model, base_url=s.ollama_base_url, timeout=s.llm_timeout, num_ctx=s.llm_num_ctx,
                            max_output=MAX_OUTPUT.get(role, 1500))
    if s.llm_provider == "openai":
        if not s.openai_api_key:
            raise LLMError("LLM_PROVIDER=openai needs OPENAI_API_KEY")
        return OpenAICompatClient(model=model, base_url=s.openai_base_url, api_key=s.openai_api_key,
                                  timeout=min(s.llm_timeout, 180), max_output=MAX_OUTPUT.get(role, 1500))
    raise LLMError(f"Unknown LLM_PROVIDER '{s.llm_provider}' (use 'ollama' or 'openai')")


def embed(texts: list[str]) -> list[list[float]] | None:
    """Embeddings for RAG. Returns None when no embedding model is available (RAG then uses keywords only)."""
    s = get_settings()
    if not texts:
        return []
    try:
        if s.llm_provider == "ollama":
            r = httpx.post(f"{s.ollama_base_url}/api/embed", json={"model": s.embed_model, "input": texts}, timeout=120)
            r.raise_for_status()
            return r.json()["embeddings"]
        r = httpx.post(f"{s.openai_base_url}/embeddings", headers={"Authorization": f"Bearer {s.openai_api_key}"},
                       json={"model": s.embed_model, "input": texts}, timeout=120)
        r.raise_for_status()
        return [d["embedding"] for d in r.json()["data"]]
    except Exception as e:  # embeddings are optional
        log.info("embeddings unavailable (%s); using keyword retrieval", str(e)[:120])
        return None


def check_ollama() -> dict:
    """Used by /api/health: is Ollama up, and are the configured models pulled?"""
    s = get_settings()
    try:
        r = httpx.get(f"{s.ollama_base_url}/api/tags", timeout=5)
        r.raise_for_status()
        have = {m["name"] for m in r.json().get("models", [])}
        have |= {n.split(":")[0] for n in have if n.endswith(":latest")}
        wanted = {s.model_planner, s.model_specialist, s.model_tests, s.model_critic}
        missing = sorted(m for m in wanted if m not in have)
        return {"reachable": True, "missing_models": missing, "embed_model_ready": s.embed_model in have or f"{s.embed_model}:latest" in have}
    except Exception as e:
        return {"reachable": False, "error": str(e)[:200], "missing_models": [], "embed_model_ready": False}
