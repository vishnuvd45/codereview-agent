"""LLM clients.

- OllamaClient: free, local (default). Uses Ollama structured outputs so the model
  must produce JSON matching the Pydantic schema.
- OpenAICompatClient: any OpenAI-compatible API (Groq, OpenRouter, OpenAI, LM Studio, vLLM ...).
- AnthropicClient: Anthropic Messages API; the schema is enforced with a forced tool call.
- GeminiClient: Google Gemini generateContent API with JSON output.

All return a validated Pydantic object, retry a bounded number of times on bad output, timeouts, rate limits
(429, honouring Retry-After up to LLM_RETRY_MAX_WAIT) and server errors, and record token usage.
Hosted providers need ALLOW_HOSTED_CODE=true: code is never sent off the machine without that explicit opt-in.
API keys are sent only in request headers and are redacted from every error message and log line.
Every provider plugs into the same routing table (core/routing.py) through RoutedClient; LLM_FALLBACK_PROVIDER
names a second provider used when the first one fails.
"""
import json
import logging
import os
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Protocol, Sequence, TypeVar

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


class NoAnswerError(LLMError):
    """The model answered every try with a server error or unusable text. A smaller model may still manage."""


class NoRoomError(ResourceError):
    """The model was not started: there is not enough free memory for it."""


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


# Specialists also write a per-function checklist before their findings (core/models.SpecialistResult).
MAX_OUTPUT = {"planner": 500, "single": 2000, "bug": 1600, "security": 1600, "performance": 1200, "specialist": 1600,
              "tests": 2500, "critic": 1800, "judge": 600, "fix": 1500}
# When Ollama stops an answer at num_predict (done_reason "length") the JSON is cut off; the retry doubles the limit
# instead of repeating the same request (laptop: the 7B test writer failed twice with "Unterminated string").
MAX_OUTPUT_RETRY_CAP = 4096
CACHE_VERSION = "v3"   # v3: keys hold model digest, schema, options and pipeline fingerprint (core/cache.py)


class ModelGate:
    """Limits simultaneous model calls (1 for a 4 GB GPU, more with more VRAM) and groups calls by model.

    When several agents wait, the next call goes to an agent that needs a model that is already loaded, so Ollama does
    not keep swapping models in and out of memory. With a limit above 1, two calls may run together when they use the same
    model or when both models fit into VRAM (`fits`).
    """

    def __init__(self, limit: int = 1, fits: Callable[[set[str]], bool] = lambda models: False):
        self.limit = max(1, limit)
        self.fits = fits
        self.running: dict[str, int] = {}
        self.loaded: str | None = None
        self.resident: set[str] = set()          # models this process has loaded and not unloaded
        self._cv = threading.Condition()
        self._waiting: list[tuple[int, str]] = []
        self._seq = 0
        self.switches = 0

    @property
    def active(self) -> int:
        return sum(self.running.values())

    def _may_join(self, model: str) -> bool:
        return not self.running or model in self.running or self.fits({*self.running, model})

    def _next(self) -> tuple[int, str] | None:
        ready = [t for t in self._waiting if self._may_join(t[1])]
        same = [t for t in ready if t[1] in self.running or t[1] == self.loaded]
        return (same or ready or [None])[0]

    def acquire(self, model: str) -> list[str]:
        """Waits for a turn. Returns the idle models that should be unloaded before this one is used."""
        with self._cv:
            self._seq += 1
            ticket = (self._seq, model)
            self._waiting.append(ticket)
            while not (self.active < self.limit and self._next() == ticket):
                self._cv.wait(0.5)
            self._waiting.remove(ticket)
            self.running[model] = self.running.get(model, 0) + 1
            if self.loaded and self.loaded != model:
                self.switches += 1
                from core import observability as obs
                obs.count(obs.MODEL_SWITCHES)
            idle = self.resident - set(self.running)
            stay = set(self.running)
            drop = []
            for m in sorted(idle):
                if self.limit > 1 and self.fits(stay | {m}):
                    stay.add(m)
                else:
                    drop.append(m)
            self._cv.notify_all()                 # with a limit above 1 the next call may start right away
            return drop

    def dropped(self, models: Sequence[str]) -> None:
        with self._cv:
            self.resident -= set(models) - set(self.running)

    def release(self, model: str, loaded: bool = True) -> None:
        with self._cv:
            self.running[model] -= 1
            if not self.running[model]:
                del self.running[model]
            if loaded:
                self.loaded = model
                self.resident.add(model)
            self._cv.notify_all()


_GATE: ModelGate | None = None


def gate() -> ModelGate:
    global _GATE
    if _GATE is None:
        from core import resources
        _GATE = ModelGate(get_settings().llm_max_concurrency, resources.fit_together)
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
    output_cap: int = MAX_OUTPUT_RETRY_CAP   # a cut-off answer is asked again with twice the budget, up to this many tokens
    keep_alive: str = "5m"
    unload_on_switch: bool = True
    check_memory: bool = False               # look at the free memory when it is this call's turn, not while others still run
    memory_wait: float | None = None         # set for priority calls: make room for this model, wait this long at most
    on_event: Callable[[str, str], None] | None = None   # (message, level): model load and unload times for the trace
    usage: Usage = field(default_factory=Usage)
    stats: _CallStats = field(default_factory=_CallStats)

    def _ctx_for(self, prompt: str) -> int:
        """Smallest context window that fits the prompt plus the answer. Smaller is faster and uses less memory."""
        need = len(prompt) // 3 + self.max_output + 256
        size = self.ctx_start
        while size < need and size < self.num_ctx:
            size *= 2
        return min(size, self.num_ctx)

    def _event(self, msg: str, level: str = "info") -> None:
        log.info("%s", msg)
        if self.on_event:
            self.on_event(msg, level)

    def _switch(self, drop: list[str], g: ModelGate) -> float:
        """Unloads models nobody uses, and for a priority call makes room for this one. Returns the seconds it took."""
        from core import resources
        start = time.perf_counter()
        if self.check_memory and self.memory_wait is None and (reason := resources.too_tight_for(self.model)):
            raise NoRoomError(reason)               # before anything is unloaded: the smaller model may still be there
        if drop:
            for m in drop:
                resources.unload(m)
            if self.memory_wait is not None:
                resources.wait_unloaded(set(drop))
            g.dropped(drop)
            self._event(f"unloaded {', '.join(drop)} in {time.perf_counter() - start:.1f}s to load {self.model}")
        if self.memory_wait is not None:
            reason, freed, spent = resources.make_room(self.model, self.memory_wait, keep=set(g.running) - {self.model})
            if freed:
                g.dropped(freed)
            if freed or spent >= 0.5:
                self._event(f"made room for {self.model}: " + (f"unloaded {', '.join(freed)}, " if freed else "")
                            + f"waited {spent}s, " + (f"still {reason}" if reason else "it fits now"), "warn" if reason else "info")
            if reason:
                raise NoRoomError(reason)
        return round(time.perf_counter() - start, 1)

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
        t_wait = time.perf_counter()
        drop = g.acquire(self.model)
        turn_wait = round(time.perf_counter() - t_wait, 1)   # waiting for this process's turn at the gate
        started = False
        try:
            switch = self._switch(drop if self.unload_on_switch else [], g)
            started = True
            result = self._call(payload, schema, ctx)
            stats = {**self.stats.last(), "turn_wait": turn_wait, "unload": switch}
            self.stats.set(**stats)
            if (stats.get("load") or 0) >= 0.5:
                self._event(f"loaded {self.model} in {stats['load']}s")
            return result
        finally:
            g.release(self.model, loaded=started)

    def _call(self, payload: dict, schema: type[T], ctx: int) -> T:
        last: Exception | None = None
        server_errors = 0
        for attempt in range(self.retries + 1):
            if attempt:
                _count_retry("ollama", self.model)
            start = time.perf_counter()
            try:
                r = httpx.post(f"{self.base_url}/api/chat", json=payload, timeout=self.timeout)
                if r.status_code == 404:
                    raise LLMError(f"Model '{self.model}' not found. Run: ollama pull {self.model}")
                if r.status_code >= 500 and OOM_TEXT.search(r.text):
                    raise ResourceError(f"{self.model} ran out of memory: {r.text[:200]}")
                if r.status_code >= 500:
                    # Laptop, deep mode: 7B answered 500 twice after its output budget (and context) had grown, and the
                    # review went on without a security agent. Ollama's own message says why, so it is kept; the retry
                    # uses the starting context again, and two failures mean: take the next smaller model.
                    server_errors += 1
                    payload["options"]["num_ctx"] = ctx
                    why = f"Ollama error {r.status_code}: {' '.join(r.text.split())[:200] or 'no message'}"
                    if server_errors >= 2:
                        raise NoAnswerError(f"{self.model}: {why}")
                    raise ValueError(why)
                r.raise_for_status()
                data = r.json()
                if data.get("done_reason") == "length":
                    limit = payload["options"]["num_predict"]
                    if limit >= self.output_cap:
                        # A retry would repeat the identical request. Laptop (deep mode): the 3B test writer was cut
                        # off at 4096 tokens three times (~260 s) while the other agents waited for their turn.
                        raise LLMError(f"{self.model} answer cut off at the {limit}-token cap (the model kept writing; "
                                       "usually repetition). Not retried.")
                    if limit < self.output_cap:
                        payload["options"]["num_predict"] = min(limit * 2, self.output_cap)
                        payload["options"]["num_ctx"] = min(max(payload["options"]["num_ctx"],
                                                                ctx + payload["options"]["num_predict"] - limit),
                                                            self.num_ctx)
                    raise ValueError(f"answer cut off at {limit} output tokens; retrying with "
                                     f"{payload['options']['num_predict']}")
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
            except (httpx.HTTPError, KeyError, ValueError, ValidationError) as e:   # JSONDecodeError is a ValueError
                last = e
                log.warning("%s attempt %d failed: %s", self.model, attempt + 1, str(e)[:200])
        raise NoAnswerError(f"{self.model} gave no valid answer after {self.retries + 1} tries: {str(last)[:200]}")


LOCAL_HOSTS = re.compile(r"^https?://(localhost|127\.\d+\.\d+\.\d+|\[?::1\]?|0\.0\.0\.0|host\.docker\.internal)(:\d+)?(/|$)")


class RateLimitError(LLMError):
    """The provider kept answering 429 after the allowed retries."""


def is_hosted(provider: str) -> bool:
    """True when the provider sends code off this machine. OpenAI-compatible servers on localhost are local."""
    s = get_settings()
    if provider == "ollama":
        return False
    if provider == "openai":
        return not LOCAL_HOSTS.match(s.openai_base_url)
    return True


def check_allowed(provider: str) -> None:
    """Raises LLMError unless the user explicitly allowed sending code to this hosted provider."""
    if provider not in ("ollama", "openai", "anthropic", "gemini"):
        raise LLMError(f"Unknown provider '{provider}' (use ollama, openai, anthropic or gemini)")
    if is_hosted(provider) and not get_settings().allow_hosted_code:
        raise LLMError(f"Provider '{provider}' is a hosted API: reviewed code would leave this machine. "
                       "Set ALLOW_HOSTED_CODE=true to allow it, or use LLM_PROVIDER=ollama (local, free).")


def _secrets() -> list[str]:
    s = get_settings()
    return [k for k in (s.openai_api_key, s.anthropic_api_key, s.gemini_api_key, s.github_webhook_secret) if k]


def redact(text: str) -> str:
    """Remove API keys from any text that may be logged or returned."""
    for k in _secrets():
        if len(k) >= 4:
            text = text.replace(k, "***")
    return re.sub(r"(?i)(api[_-]?key|x-api-key|x-goog-api-key|authorization|bearer)([\"':= ]+)[\w\-.]{12,}", r"\1\2***", text)


def _count_retry(provider: str, model: str) -> None:
    from core import observability as obs
    obs.count(obs.LLM_RETRIES, provider, model)


def _sleep(seconds: float) -> None:  # replaced in tests
    time.sleep(seconds)


def _retry_after(r: httpx.Response, attempt: int) -> float:
    cap = get_settings().llm_retry_max_wait
    try:
        return min(cap, max(0.0, float(r.headers.get("retry-after", ""))))
    except ValueError:
        return min(cap, 2.0 * (2 ** attempt))


def _hosted_call(label: str, url: str, headers: dict, payload: dict, timeout: float, retries: int,
                 parse: Callable[[dict], tuple[dict, int, int]], schema: type[T], usage: "Usage",
                 stats: "_CallStats", model: str) -> T:
    """POST with bounded retries. parse(json) -> (answer dict, prompt tokens, output tokens)."""
    last = ""
    for attempt in range(retries + 1):
        if attempt:
            _count_retry(label, model)
        start = time.perf_counter()
        try:
            r = httpx.post(url, headers=headers, json=payload, timeout=timeout)
        except httpx.TimeoutException:
            last = f"timed out after {timeout:.0f}s"
            log.warning("%s %s attempt %d: %s", label, model, attempt + 1, last)
            _sleep(min(2.0 * (2 ** attempt), get_settings().llm_retry_max_wait))
            continue
        except httpx.HTTPError as e:
            last = redact(str(e))[:200]
            log.warning("%s %s attempt %d: %s", label, model, attempt + 1, last)
            _sleep(min(2.0 * (2 ** attempt), get_settings().llm_retry_max_wait))
            continue
        if r.status_code in (401, 403):
            raise LLMError(f"{label}: authentication failed (HTTP {r.status_code}). Check the API key setting.")
        if r.status_code == 404:
            raise LLMError(f"{label}: model '{model}' or endpoint not found (HTTP 404)")
        if r.status_code == 429:
            wait = _retry_after(r, attempt)
            last = f"rate limited (HTTP 429), waited {wait:.0f}s"
            log.warning("%s %s attempt %d: %s", label, model, attempt + 1, last)
            if attempt < retries:
                _sleep(wait)
                continue
            raise RateLimitError(f"{label}: {model} is rate limited after {retries + 1} tries")
        if r.status_code >= 500:
            last = f"server error HTTP {r.status_code}"
            log.warning("%s %s attempt %d: %s", label, model, attempt + 1, last)
            _sleep(min(2.0 * (2 ** attempt), get_settings().llm_retry_max_wait))
            continue
        if r.status_code >= 400:
            raise LLMError(f"{label}: request rejected (HTTP {r.status_code}): {redact(r.text)[:200]}")
        try:
            answer, pt, ot = parse(r.json())
            result = schema.model_validate(answer)
        except (KeyError, IndexError, TypeError, ValueError, ValidationError) as e:
            last = f"invalid answer: {redact(str(e))[:160]}"
            log.warning("%s %s attempt %d: %s", label, model, attempt + 1, last)
            continue
        wall = time.perf_counter() - start
        usage.calls += 1
        usage.prompt_tokens += pt
        usage.output_tokens += ot
        usage.seconds += wall
        stats.set(wall=round(wall, 1), model=None, queued=None, model_name=model, prompt_tokens=pt, output_tokens=ot)
        return result
    raise LLMError(f"{label}: {model} gave no valid answer after {retries + 1} tries: {last}")


def inline_refs(schema: dict) -> dict:
    """JSON schema with $ref/$defs inlined (some provider APIs do not resolve references)."""
    defs = schema.get("$defs", {})

    def walk(node):
        if isinstance(node, dict):
            if "$ref" in node:
                return walk(defs[node["$ref"].split("/")[-1]])
            return {k: walk(v) for k, v in node.items() if k != "$defs"}
        if isinstance(node, list):
            return [walk(v) for v in node]
        return node
    return walk(schema)


def _json_instruction(schema: type[BaseModel]) -> str:
    return ("Reply with one JSON object that matches this JSON schema, and nothing else:\n"
            + json.dumps(inline_refs(schema.model_json_schema())))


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
        messages = [{"role": "system", "content": _json_instruction(schema)}, {"role": "user", "content": prompt}]
        payload = {"model": self.model, "messages": messages, "temperature": 0.1, "max_tokens": self.max_output,
                   "response_format": {"type": "json_object"}}
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}

        def parse(data):
            u = data.get("usage") or {}
            return (_extract_json(data["choices"][0]["message"]["content"]), u.get("prompt_tokens", 0) or 0,
                    u.get("completion_tokens", 0) or 0)
        return _hosted_call("openai-compatible", f"{self.base_url}/chat/completions", headers, payload,
                            self.timeout, self.retries, parse, schema, self.usage, self.stats, self.model)


@dataclass
class AnthropicClient:
    model: str
    api_key: str
    base_url: str = "https://api.anthropic.com"
    timeout: float = 120.0
    retries: int = 2
    max_output: int = 1500
    usage: Usage = field(default_factory=Usage)
    stats: _CallStats = field(default_factory=_CallStats)

    def generate(self, prompt: str, schema: type[T]) -> T:
        payload = {
            "model": self.model, "max_tokens": self.max_output, "temperature": 0.1,
            "system": "You are one agent in a code review system. Answer only by calling the `answer` tool.",
            "messages": [{"role": "user", "content": prompt}],
            "tools": [{"name": "answer", "description": "Return the structured answer.",
                       "input_schema": inline_refs(schema.model_json_schema())}],
            "tool_choice": {"type": "tool", "name": "answer"},
        }
        headers = {"x-api-key": self.api_key, "anthropic-version": "2023-06-01", "content-type": "application/json"}

        def parse(data):
            block = next(b for b in data["content"] if b.get("type") == "tool_use")
            u = data.get("usage") or {}
            return block["input"], u.get("input_tokens", 0) or 0, u.get("output_tokens", 0) or 0
        return _hosted_call("anthropic", f"{self.base_url}/v1/messages", headers, payload, self.timeout,
                            self.retries, parse, schema, self.usage, self.stats, self.model)


@dataclass
class GeminiClient:
    model: str
    api_key: str
    base_url: str = "https://generativelanguage.googleapis.com/v1beta"
    timeout: float = 120.0
    retries: int = 2
    max_output: int = 1500
    usage: Usage = field(default_factory=Usage)
    stats: _CallStats = field(default_factory=_CallStats)

    def generate(self, prompt: str, schema: type[T]) -> T:
        config = {"temperature": 0.1, "responseMimeType": "application/json",
                  # thinking models count reasoning tokens against the output limit: leave headroom
                  "maxOutputTokens": self.max_output * 2}
        budget = os.getenv("GEMINI_THINKING_BUDGET", "").strip()
        if budget.lstrip("-").isdigit():
            config["thinkingConfig"] = {"thinkingBudget": int(budget)}
        payload = {"systemInstruction": {"parts": [{"text": _json_instruction(schema)}]},
                   "contents": [{"role": "user", "parts": [{"text": prompt}]}], "generationConfig": config}
        headers = {"x-goog-api-key": self.api_key, "content-type": "application/json"}  # key never in the URL

        def parse(data):
            parts = data["candidates"][0]["content"]["parts"]
            text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
            u = data.get("usageMetadata") or {}
            return _extract_json(text), u.get("promptTokenCount", 0) or 0, u.get("candidatesTokenCount", 0) or 0
        return _hosted_call("gemini", f"{self.base_url}/models/{self.model}:generateContent", headers, payload,
                            self.timeout, self.retries, parse, schema, self.usage, self.stats, self.model)


class RoutedClient:
    """One agent role: picks its model by routing, falls back to smaller models on memory errors or low RAM,
    and caches answers on disk (same model + same prompt = same answer, no model call)."""

    def __init__(self, role: str, chain: list[str], make: Callable[[str], "LLMClient"], provider: str = "ollama",
                 fallback: "RoutedClient | None" = None):
        self.role = role
        self.chain = chain
        self.model = chain[0]
        self._make = make
        self._clients: dict[str, LLMClient] = {}
        self.usage = Usage()
        self.stats = _CallStats()
        self.fallbacks: list[str] = []
        self.provider = provider
        self._prompt_for: Callable[[str], str] | None = None
        self._budget: int | None = None
        self.priority = False      # security and critical fixes: wait for memory instead of taking a smaller model at once
        self.on_event: Callable[[str, str], None] | None = None
        self.fallback = fallback   # another provider, used when this one fails (LLM_FALLBACK_PROVIDER)

    def _generation(self, model: str) -> dict:
        """Generation options that change the answer: part of the cache identity."""
        from core import routing
        s = get_settings()
        large = self.provider == "ollama" and routing.tier_of(model, "ollama") == "large"
        return {"temperature": 0.1, "max_output": self._budget or MAX_OUTPUT.get(self.role, 1500),
                "num_ctx": s.llm_num_ctx_large if large else s.llm_num_ctx}

    def _client(self, model: str):
        if model not in self._clients:
            self._clients[model] = self._make(model)
        return self._clients[model]

    def generate(self, prompt: str, schema: type[T], prompt_for: Callable[[str], str] | None = None,
                 budget: int | None = None) -> T:
        """`prompt_for(model)`: the prompt to use when a smaller model than the planned one has to answer (for example
        with fewer tests to write). Without it every model gets the same prompt. `budget`: output tokens for this call,
        a hard limit (a cut-off answer is not asked again with more)."""
        self._prompt_for, self._budget = prompt_for, budget
        from core import observability as obs
        with obs.span("llm.generate", role=self.role, provider=self.provider, model=self.chain[0],
                      schema=schema.__name__) as sp:
            try:
                result = self._generate_with_fallback(prompt, schema)
            except LLMError as e:
                obs.count(obs.LLM_FAILURES, self.role, self.provider)
                sp.record_exception(e)
                raise
            last = self.stats.last()
            sp.set_attribute("model_used", self.model)
            sp.set_attribute("cached", bool(last.get("cached")))
            sp.set_attribute("prompt_tokens", last.get("prompt_tokens") or 0)
            sp.set_attribute("output_tokens", last.get("output_tokens") or 0)
            return result

    def _generate_with_fallback(self, prompt: str, schema: type[T]) -> T:
        if self.fallback is None:
            return self._generate(prompt, schema)
        try:
            return self._generate(prompt, schema)
        except LLMError as e:
            msg = f"provider {self.provider} failed ({redact(str(e))[:120]}); used {self.fallback.provider}"
            log.warning("%s: %s", self.role, msg)
            self.fallbacks.append(msg)
            result = self.fallback.generate(prompt, schema)
            self.model = self.fallback.model
            for k in ("calls", "prompt_tokens", "output_tokens", "seconds"):
                setattr(self.usage, k, getattr(self.usage, k) + getattr(self.fallback.usage, k))
            stats = dict(self.fallback.stats.last())
            stats["fallbacks"] = list(self.fallbacks)
            self.stats.set(**stats)
            return result

    def _generate(self, prompt: str, schema: type[T]) -> T:
        from core import cache, resources
        from core import observability as obs
        s = get_settings()
        # v2: v1 stored the answer of whichever model replied under the REQUESTED model's key, so 3B fallback answers
        # ("no findings") were replayed as 7B answers in 0 s on every later review (laptop, deep mode).
        # Phase 5: the key also holds the provider, the model's digest, the full answer schema, the generation options
        # and the pipeline's source fingerprint (core/cache.py), so a re-pulled model or a changed schema never replays.
        key = cache.llm_key(self.provider, self.chain[0], schema, prompt, self._generation(self.chain[0]))
        if s.llm_cache:
            hit = cache.get_llm(key)
            obs.count(obs.CACHE, "llm", "hit" if hit is not None else "miss")
            if hit is not None:
                try:
                    result = schema.model_validate(hit["result"])
                    self.stats.set(wall=0.0, model=0.0, queued=0.0, model_name=hit.get("model", self.model),
                                   cached=True, prompt_tokens=0, output_tokens=0)
                    return result
                except ValidationError:
                    pass
        chain = list(self.chain)
        waits = self.priority and s.unload_on_switch and s.model_memory_wait > 0 and isinstance(self._client(chain[0]), OllamaClient)
        # an Ollama call checks the memory at its turn: earlier, the model of another agent still fills the GPU (deep mode,
        # 2026-12-22: "0.2 GB usable VRAM", 7B skipped although it fitted a moment later)
        if s.fallback_enabled and len(chain) > 1 and not isinstance(self._client(chain[-1]), OllamaClient):
            reason = resources.too_tight_for(chain[0])
            if reason:
                self.fallbacks.append(f"{chain[0]} skipped: {reason}")
                log.warning("%s: %s skipped (%s), using %s", self.role, chain[0], reason, chain[1])
                chain = chain[1:]
        last: Exception | None = None
        for model in chain if s.fallback_enabled else chain[:1]:
            cl = self._client(model)
            if isinstance(cl, OllamaClient):
                cl.max_output = self._budget or MAX_OUTPUT.get(self.role, 1500)
                cl.output_cap = self._budget or MAX_OUTPUT_RETRY_CAP
                cl.on_event = self.on_event
                cl.check_memory = s.fallback_enabled and model != chain[-1]
                cl.memory_wait = float(s.model_memory_wait) if waits and s.fallback_enabled and model == self.chain[0] and len(chain) > 1 else None
            try:
                result = cl.generate(self._prompt_for(model) if self._prompt_for and model != self.chain[0] else prompt, schema)
            except NoAnswerError as e:
                last = e
                self.fallbacks.append(f"{model} failed: {str(e)[:160]}")
                log.warning("%s: %s failed (%s), trying a smaller model", self.role, model, str(e)[:160])
                continue
            except ResourceError as e:
                last = e
                self.fallbacks.append(f"{model} skipped: {e}" if isinstance(e, NoRoomError) else f"{model} out of memory")
                log.warning("%s: %s %s, trying a smaller model", self.role, model,
                            f"has no room ({e})" if isinstance(e, NoRoomError) else "ran out of memory")
                continue
            self.model = model
            for k in ("calls", "prompt_tokens", "output_tokens"):
                setattr(self.usage, k, sum(getattr(c.usage, k) for c in self._clients.values()))
            self.usage.seconds = sum(c.usage.seconds for c in self._clients.values())
            stats = dict(cl.stats.last())
            if self.fallbacks:
                stats["fallbacks"] = list(self.fallbacks)
            self.stats.set(**stats)
            if s.llm_cache and model == self.chain[0]:   # never cache a fallback answer as the intended model's
                cache.put_llm(key, {"model": model, "result": result.model_dump()})
            return result
        raise last or LLMError(f"no model could answer for {self.role}")


def model_for(role: str, mode: str = "standard", risk: str = "normal") -> str:
    from core import routing
    return routing.resolve(role, mode, risk)


def _make_client(model: str, role: str, provider: str | None = None) -> "LLMClient":
    from core import routing
    s = get_settings()
    provider = provider or s.llm_provider
    check_allowed(provider)
    max_output = MAX_OUTPUT.get(role, 1500)
    hosted_timeout = min(s.llm_timeout, 180)
    if provider == "ollama":
        large = routing.tier_of(model, "ollama") == "large"
        return OllamaClient(model=model, base_url=s.ollama_base_url, timeout=s.llm_timeout,
                            num_ctx=s.llm_num_ctx_large if large else s.llm_num_ctx, ctx_start=s.llm_ctx_start,
                            max_output=max_output, keep_alive=s.keep_alive_large if large else s.keep_alive,
                            unload_on_switch=s.unload_on_switch)
    if provider == "openai":
        if not s.openai_api_key and is_hosted("openai"):
            raise LLMError("LLM_PROVIDER=openai needs OPENAI_API_KEY")
        return OpenAICompatClient(model=model, base_url=s.openai_base_url, api_key=s.openai_api_key,
                                  timeout=hosted_timeout, retries=s.llm_retries, max_output=max_output)
    if provider == "anthropic":
        if not s.anthropic_api_key:
            raise LLMError("provider anthropic needs ANTHROPIC_API_KEY")
        return AnthropicClient(model=model, api_key=s.anthropic_api_key, base_url=s.anthropic_base_url,
                               timeout=hosted_timeout, retries=s.llm_retries, max_output=max_output)
    if provider == "gemini":
        if not s.gemini_api_key:
            raise LLMError("provider gemini needs GEMINI_API_KEY (or GOOGLE_API_KEY)")
        return GeminiClient(model=model, api_key=s.gemini_api_key, base_url=s.gemini_base_url,
                            timeout=hosted_timeout, retries=s.llm_retries, max_output=max_output)
    raise LLMError(f"Unknown LLM_PROVIDER '{provider}' (use ollama, openai, anthropic or gemini)")


def _routed(role: str, mode: str, risk: str, provider: str, need: str = "") -> RoutedClient:
    """One provider's client for a role, using the shared routing table (core/routing.py)."""
    from core import routing
    model = routing.resolve(role, mode, risk, provider, minor=need == "minor")
    chain = routing.fallback_chain(model, provider) if provider == "ollama" else [model]
    return RoutedClient(role, chain, lambda m: _make_client(m, role, provider), provider=provider)


def get_client(role: str, mode: str = "standard", risk: str = "normal", need: str = "") -> LLMClient:
    """A client for one agent role, with hardware-aware model routing and fallback (see core/routing.py).
    `need`: "priority" (security, critical and high fixes) waits for memory to get the large model; "minor" (low and info
    fixes) takes the medium model right away. The security agent always has priority.
    With LLM_FALLBACK_PROVIDER set, a second provider takes over when the first one fails."""
    s = get_settings()
    primary = _routed(role, mode, risk, s.llm_provider, need)
    primary.priority = need == "priority" or role == "security"
    fb = s.llm_fallback_provider
    if fb and fb != s.llm_provider:
        primary.fallback = _routed(role, mode, risk, fb, need)
    return primary


def providers_status() -> dict:
    """For /api/health: which providers are configured. Booleans only, never a key."""
    s = get_settings()
    out = {}
    for p, key in (("ollama", True), ("openai", bool(s.openai_api_key) or not is_hosted("openai")),
                   ("anthropic", bool(s.anthropic_api_key)), ("gemini", bool(s.gemini_api_key))):
        out[p] = {"configured": key, "hosted": is_hosted(p),
                  "allowed": not is_hosted(p) or s.allow_hosted_code}
    return out


def embed(texts: list[str]) -> list[list[float]] | None:
    """Embeddings for RAG. Returns None when no embedding model is available (RAG then uses keywords only)."""
    s = get_settings()
    if not texts:
        return []
    try:
        if s.llm_provider != "openai" or (is_hosted("openai") and not s.allow_hosted_code):
            # local embeddings (also for anthropic/gemini, so code is not sent out just for retrieval)
            r = httpx.post(f"{s.ollama_base_url}/api/embed", json={"model": s.embed_model, "input": texts}, timeout=120)
            r.raise_for_status()
            return r.json()["embeddings"]
        r = httpx.post(f"{s.openai_base_url}/embeddings", headers={"Authorization": f"Bearer {s.openai_api_key}"},  # opted in
                       json={"model": s.embed_model, "input": texts}, timeout=120)
        r.raise_for_status()
        return [d["embedding"] for d in r.json()["data"]]
    except Exception as e:  # embeddings are optional
        log.info("embeddings unavailable (%s); using keyword retrieval", redact(str(e))[:120])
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
