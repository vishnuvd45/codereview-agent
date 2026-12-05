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
from typing import Callable, Protocol, TypeVar

import httpx
from pydantic import BaseModel, ValidationError

from app.config import get_settings

log = logging.getLogger(__name__)
T = TypeVar("T", bound=BaseModel)

ROLES = ("planner", "specialist", "tests", "critic")


class LLMError(RuntimeError):
    pass


class ResourceError(LLMError):
    """The model could not run for lack of GPU or system memory."""


OOM_TEXT = re.compile(r"(?i)out of memory|requires more system memory|unable to allocate|cudaMalloc|CUDA error|"
                      r"llama runner process (has )?terminated|not enough memory|insufficient memory")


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


MAX_OUTPUT = {"planner": 500, "single": 1200, "bug": 1000, "security": 1000, "performance": 800, "specialist": 1000,
              "tests": 1500, "critic": 1800, "judge": 600, "fix": 1500}


class ModelGate:
    """Limits simultaneous model calls (default 1 for a 4 GB GPU) and groups calls by model.

    When several agents wait, the next call goes to an agent that needs the model that is already loaded,
    so Ollama does not keep swapping models in and out of memory.
    """

    def __init__(self, limit: int = 1):
        self.limit = max(1, limit)
        self.active = 0
        self.loaded: str | None = None
        self._cv = threading.Condition()
        self._waiting: list[tuple[int, str]] = []
        self._seq = 0
        self.switches = 0

    def _next(self) -> tuple[int, str]:
        same = [t for t in self._waiting if t[1] == self.loaded]
        return (same or self._waiting)[0]

    def acquire(self, model: str) -> None:
        with self._cv:
            self._seq += 1
            ticket = (self._seq, model)
            self._waiting.append(ticket)
            while not (self.active < self.limit and self._next() == ticket):
                self._cv.wait(0.5)
            self._waiting.remove(ticket)
            self.active += 1
            if self.loaded and self.loaded != model:
                self.switches += 1

    def release(self, model: str) -> None:
        with self._cv:
            self.active -= 1
            self.loaded = model
            self._cv.notify_all()


_GATE: ModelGate | None = None


def gate() -> ModelGate:
    global _GATE
    if _GATE is None:
        _GATE = ModelGate(get_settings().llm_max_concurrency)
    return _GATE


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
    num_ctx: int = 8192          # the largest context this model may use
    ctx_start: int = 4096        # every call starts here and grows only when the prompt needs more
    retries: int = 2
    max_output: int = 1500
    keep_alive: str = "5m"
    unload_on_switch: bool = True
    usage: Usage = field(default_factory=Usage)
    stats: _CallStats = field(default_factory=_CallStats)

    def _ctx_for(self, prompt: str) -> int:
        """Smallest context window that fits the prompt plus the answer. Smaller is faster and uses less memory."""
        need = len(prompt) // 3 + self.max_output + 256
        size = self.ctx_start
        while size < need and size < self.num_ctx:
            size *= 2
        return min(size, self.num_ctx)

    def _unload(self, model: str) -> None:
        try:
            httpx.post(f"{self.base_url}/api/generate", json={"model": model, "keep_alive": 0}, timeout=30)
        except httpx.HTTPError:
            pass

    def generate(self, prompt: str, schema: type[T]) -> T:
        ctx = self._ctx_for(prompt)
        payload = {
            "model": self.model,
            "messages": [{"role": "user", "content": prompt}],
            "format": schema.model_json_schema(),
            "stream": False,
            "options": {"temperature": 0.1, "num_ctx": ctx, "num_predict": self.max_output},
            "keep_alive": self.keep_alive,
        }
        g = gate()
        g.acquire(self.model)
        try:
            if self.unload_on_switch and g.loaded and g.loaded != self.model:
                self._unload(g.loaded)  # free GPU/RAM before loading a different model
            return self._call(payload, schema, ctx)
        finally:
            g.release(self.model)

    def _call(self, payload: dict, schema: type[T], ctx: int) -> T:
        last: Exception | None = None
        for attempt in range(self.retries + 1):
            start = time.perf_counter()
            try:
                r = httpx.post(f"{self.base_url}/api/chat", json=payload, timeout=self.timeout)
                if r.status_code == 404:
                    raise LLMError(f"Model '{self.model}' not found. Run: ollama pull {self.model}")
                if r.status_code >= 500 and OOM_TEXT.search(r.text):
                    raise ResourceError(f"{self.model} ran out of memory: {r.text[:200]}")
                r.raise_for_status()
                data = r.json()
                result = schema.model_validate(_extract_json(data["message"]["content"]))
                wall = time.perf_counter() - start
                model_s = (data.get("total_duration") or 0) / 1e9
                self.usage.calls += 1
                self.usage.prompt_tokens += data.get("prompt_eval_count", 0) or 0
                self.usage.output_tokens += data.get("eval_count", 0) or 0
                self.usage.seconds += wall
                self.stats.set(wall=round(wall, 1), model=round(model_s, 1), model_name=self.model, num_ctx=ctx,
                               queued=round(max(0.0, wall - model_s), 1) if model_s else None,
                               load=round((data.get("load_duration") or 0) / 1e9, 1),
                               prompt_tokens=data.get("prompt_eval_count", 0), output_tokens=data.get("eval_count", 0),
                               tokens_per_s=round((data.get("eval_count") or 0) / max((data.get("eval_duration") or 1) / 1e9, 1e-3), 1))
                return result
            except LLMError:
                raise
            except httpx.ConnectError as e:
                raise LLMError(f"Cannot reach Ollama at {self.base_url}. Is it running? ({e})") from e
            except httpx.ReadTimeout as e:
                last = e
                log.warning("%s timed out (attempt %d)", self.model, attempt + 1)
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


class RoutedClient:
    """One agent role: picks its model by routing, falls back to smaller models on memory errors or low RAM,
    and caches answers on disk (same model + same prompt = same answer, no model call)."""

    def __init__(self, role: str, chain: list[str], make: Callable[[str], "LLMClient"]):
        self.role = role
        self.chain = chain
        self.model = chain[0]
        self._make = make
        self._clients: dict[str, LLMClient] = {}
        self.usage = Usage()
        self.stats = _CallStats()
        self.fallbacks: list[str] = []

    def _client(self, model: str):
        if model not in self._clients:
            self._clients[model] = self._make(model)
        return self._clients[model]

    def generate(self, prompt: str, schema: type[T]) -> T:
        from core import cache, resources
        s = get_settings()
        key = cache.key(self.chain[0], schema.__name__, prompt)
        if s.llm_cache:
            hit = cache.get_llm(key)
            if hit is not None:
                try:
                    result = schema.model_validate(hit["result"])
                    self.stats.set(wall=0.0, model=0.0, queued=0.0, model_name=hit.get("model", self.model),
                                   cached=True, prompt_tokens=0, output_tokens=0)
                    return result
                except ValidationError:
                    pass
        chain = list(self.chain)
        if s.fallback_enabled and len(chain) > 1:
            reason = resources.too_tight_for(chain[0])
            if reason:
                self.fallbacks.append(f"{chain[0]} skipped: {reason}")
                log.warning("%s: %s skipped (%s), using %s", self.role, chain[0], reason, chain[1])
                chain = chain[1:]
        last: Exception | None = None
        for model in chain if s.fallback_enabled else chain[:1]:
            cl = self._client(model)
            try:
                result = cl.generate(prompt, schema)
            except ResourceError as e:
                last = e
                self.fallbacks.append(f"{model} out of memory")
                log.warning("%s: %s ran out of memory, trying a smaller model", self.role, model)
                continue
            self.model = model
            for k in ("calls", "prompt_tokens", "output_tokens"):
                setattr(self.usage, k, sum(getattr(c.usage, k) for c in self._clients.values()))
            self.usage.seconds = sum(c.usage.seconds for c in self._clients.values())
            stats = dict(cl.stats.last())
            if self.fallbacks:
                stats["fallbacks"] = list(self.fallbacks)
            self.stats.set(**stats)
            if s.llm_cache:
                cache.put_llm(key, {"model": model, "result": result.model_dump()})
            return result
        raise last or LLMError(f"no model could answer for {self.role}")


def model_for(role: str, mode: str = "standard", risk: str = "normal") -> str:
    from core import routing
    return routing.resolve(role, mode, risk)


def _make_client(model: str, role: str) -> "LLMClient":
    from core import routing
    s = get_settings()
    if s.llm_provider == "ollama":
        large = routing.tier_of(model) == "large"
        return OllamaClient(model=model, base_url=s.ollama_base_url, timeout=s.llm_timeout,
                            num_ctx=s.llm_num_ctx_large if large else s.llm_num_ctx, ctx_start=s.llm_ctx_start,
                            max_output=MAX_OUTPUT.get(role, 1500),
                            keep_alive=s.keep_alive_large if large else s.keep_alive,
                            unload_on_switch=s.unload_on_switch)
    if s.llm_provider == "openai":
        if not s.openai_api_key:
            raise LLMError("LLM_PROVIDER=openai needs OPENAI_API_KEY")
        return OpenAICompatClient(model=model, base_url=s.openai_base_url, api_key=s.openai_api_key,
                                  timeout=min(s.llm_timeout, 180), max_output=MAX_OUTPUT.get(role, 1500))
    raise LLMError(f"Unknown LLM_PROVIDER '{s.llm_provider}' (use 'ollama' or 'openai')")


def get_client(role: str, mode: str = "standard", risk: str = "normal") -> LLMClient:
    """A client for one agent role, with hardware-aware model routing and fallback (see core/routing.py)."""
    from core import routing
    model = model_for(role, mode, risk)
    chain = routing.fallback_chain(model) if get_settings().llm_provider == "ollama" else [model]
    return RoutedClient(role, chain, lambda m: _make_client(m, role))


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
        from core import routing
        wanted = set(routing.tier_models().values())
        missing = sorted(m for m in wanted if m not in have)
        return {"reachable": True, "missing_models": missing, "embed_model_ready": s.embed_model in have or f"{s.embed_model}:latest" in have}
    except Exception as e:
        return {"reachable": False, "error": str(e)[:200], "missing_models": [], "embed_model_ready": False}
