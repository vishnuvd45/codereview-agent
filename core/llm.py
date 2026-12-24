"""Model calls for the agents: routing, fallbacks, retries and the answer cache around the providers in core/providers/.

- ollama_provider: free, local (default). Structured outputs, one model call at a time on a small GPU.
- openai_provider: OpenAI and any OpenAI-compatible API (Groq, OpenRouter, LM Studio, vLLM ...).
- anthropic_provider: Anthropic Messages API, the answer is a tool call with the schema of the wanted object.
- gemini_provider: Google Gemini generateContent API with JSON output.

All return a validated Pydantic object, retry a bounded number of times on bad output, timeouts, rate limits
(429, honouring Retry-After up to LLM_RETRY_MAX_WAIT) and server errors, and record tokens and estimated cost.

Code leaves this machine only when the user chose it: LLM_PROVIDER (or LLM_FALLBACK_PROVIDER) must name a hosted provider or
"auto". A key that merely exists in the environment changes nothing, and ALLOW_HOSTED_CODE=false forbids it altogether.
API keys are sent only in request headers and are redacted from every error message and log line.
Every provider plugs into the same routing table (core/routing.py) through RoutedClient; LLM_FALLBACK_PROVIDER
names a second provider used when the first one fails.
"""
import logging
import re
import time
from typing import Callable

import httpx
from pydantic import ValidationError

from app.config import get_settings
from core.providers import NAMES, PRESETS, get_provider, presets
from core.providers.anthropic_provider import AnthropicClient
from core.providers.base import (
    TOO_LONG,
    CallStats,
    LLMClient,
    LLMError,
    NoAnswerError,
    NoRoomError,
    RateLimitError,
    ResourceError,
    T,
    TooLongError,
    Usage,
    extract_json,
    inline_refs,
)
from core.providers.gemini_provider import GeminiClient
from core.providers.ollama_provider import MAX_OUTPUT_RETRY_CAP, ModelGate, OllamaClient, ollama_auth
from core.providers.openai_provider import OpenAICompatClient

__all__ = ["AnthropicClient", "GeminiClient", "LLMClient", "LLMError", "ModelGate", "NoAnswerError", "NoRoomError", "OllamaClient",
           "OpenAICompatClient", "RateLimitError", "ResourceError", "RoutedClient", "TooLongError", "Usage", "check_allowed", "check_ollama", "embed",
           "gate", "get_client", "inline_refs", "is_hosted", "model_for", "providers_status", "redact"]
log = logging.getLogger(__name__)
_CallStats, _extract_json = CallStats, extract_json      # older names, still used by the evals and tests

ROLES = ("planner", "specialist", "tests", "critic")


# Specialists also write a per-function checklist before their findings (core/models.SpecialistResult).
MAX_OUTPUT = {"planner": 500, "single": 2000, "bug": 2200, "security": 2200, "performance": 1400, "specialist": 1600,
              "tests": 2500, "critic": 1800, "judge": 600, "fix": 1500}
HOSTED_PROMPT = 32000   # tokens of one prompt for a hosted model (all of them take more; REVIEW_PART_LINES is reached first)
CACHE_VERSION = "v3"   # v3: keys hold model digest, schema, options and pipeline fingerprint (core/cache.py)


_GATE: ModelGate | None = None


def gate() -> ModelGate:
    global _GATE
    if _GATE is None:
        from core import resources
        _GATE = ModelGate(get_settings().llm_max_concurrency, resources.fit_together)
    return _GATE


LOCAL_HOSTS = re.compile(r"^https?://(localhost|127\.\d+\.\d+\.\d+|\[?::1\]?|0\.0\.0\.0|host\.docker\.internal)(:\d+)?(/|$)")


def is_hosted(provider: str) -> bool:
    """True when the provider sends code off this machine. OpenAI-compatible servers on localhost are local."""
    s = get_settings()
    if provider == "ollama":
        return bool(re.match(r"(?i)^https?://(?:[\w-]+\.)*ollama\.com(?:[:/]|$)", s.ollama_base_url))
    if provider == "openai":
        return not LOCAL_HOSTS.match(s.openai_base_url)
    if provider in PRESETS:
        return not LOCAL_HOSTS.match(presets.base_url(provider))
    return True


def check_allowed(provider: str) -> None:
    """Raises LLMError unless the user explicitly allowed sending code to this hosted provider."""
    if provider not in NAMES:
        raise LLMError(f"Unknown provider '{provider}' (use {', '.join(NAMES)})")
    if is_hosted(provider) and not get_settings().allow_hosted_code:
        raise LLMError(f"Provider '{provider}' is a hosted API: reviewed code would leave this machine. "
                       f"Set LLM_PROVIDER={provider} (or ALLOW_HOSTED_CODE=true) to allow it, or use LLM_PROVIDER=ollama (local, free).")


def _secrets() -> list[str]:
    s = get_settings()
    return [k for k in (s.openai_api_key, s.anthropic_api_key, s.gemini_api_key, s.github_webhook_secret, *presets.keys()) if k]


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


def _adapt(payload: dict, message: str) -> str:
    """Models differ in the parameters they accept, and the answer to a refused request names the parameter. Changes the
    payload to match and returns what changed, or "" when the refusal has another reason."""
    if "max_tokens" in payload and "max_completion_tokens" in message:
        payload["max_completion_tokens"] = payload.pop("max_tokens")
        return "max_completion_tokens instead of max_tokens"
    if "tool_choice" in message and (payload.get("tool_choice") or {}).get("type") == "tool":
        payload["tool_choice"] = {"type": "auto"}
        return "tool_choice auto"
    for key, names in (("temperature", ("temperature",)), ("reasoning_effort", ("reasoning_effort",)),
                       ("output_config", ("output_config", "effort")), ("response_format", ("response_format",))):
        if key in payload and any(n in message for n in names):
            del payload[key]
            return f"no {key}"
    return ""


def _cut_off(data: dict) -> bool:
    """Whether a hosted model stopped at its output limit (OpenAI, Anthropic and Gemini each say so in their own field)."""
    first = ((data.get("choices") or data.get("candidates") or [{}]) + [{}])[0] or {}
    return "length" == first.get("finish_reason") or "max_tokens" == data.get("stop_reason") or "MAX_TOKENS" == first.get("finishReason")


def _hosted_call(label: str, url: str, headers: dict, payload: dict, timeout: float, retries: int,
                 parse: Callable[[dict], tuple[dict, int, int]], schema: type[T], usage: Usage,
                 stats: CallStats, model: str) -> T:
    """POST with bounded retries. parse(json) -> (answer dict, prompt tokens, output tokens)."""
    last = ""
    attempt = adapted = 0
    cut = False
    while attempt <= retries:
        if attempt:
            _count_retry(label, model)
        attempt += 1
        start = time.perf_counter()
        try:
            r = httpx.post(url, headers=headers, json=payload, timeout=timeout)
        except httpx.TimeoutException:
            last = f"timed out after {timeout:.0f}s"
            log.warning("%s %s attempt %d: %s", label, model, attempt, last)
            _sleep(min(2.0 * (2 ** (attempt - 1)), get_settings().llm_retry_max_wait))
            continue
        except httpx.HTTPError as e:
            last = redact(str(e))[:200]
            log.warning("%s %s attempt %d: %s", label, model, attempt, last)
            _sleep(min(2.0 * (2 ** (attempt - 1)), get_settings().llm_retry_max_wait))
            continue
        if r.status_code in (401, 403):
            raise LLMError(f"{label}: authentication failed (HTTP {r.status_code}). Check the API key setting.")
        if r.status_code == 404:
            raise LLMError(f"{label}: model '{model}' or endpoint not found (HTTP 404)")
        if r.status_code == 429:
            wait = _retry_after(r, attempt - 1)
            last = f"rate limited (HTTP 429), waited {wait:.0f}s"
            log.warning("%s %s attempt %d: %s", label, model, attempt, last)
            if attempt <= retries:
                _sleep(wait)
                continue
            raise RateLimitError(f"{label}: {model} is rate limited after {retries + 1} tries")
        if r.status_code >= 500:
            last = f"server error HTTP {r.status_code}"
            log.warning("%s %s attempt %d: %s", label, model, attempt, last)
            _sleep(min(2.0 * (2 ** (attempt - 1)), get_settings().llm_retry_max_wait))
            continue
        if r.status_code == 400 and adapted < 4 and (change := _adapt(payload, r.text)):
            adapted += 1
            attempt -= 1                           # the same try again, not a failed one
            log.info("%s %s: request adapted (%s)", label, model, change)
            continue
        if r.status_code in (400, 413) and TOO_LONG.search(r.text):
            raise TooLongError(f"{label}: {redact(r.text)[:200]}")
        if r.status_code >= 400:
            raise LLMError(f"{label}: request rejected (HTTP {r.status_code}): {redact(r.text)[:200]}")
        try:
            data = r.json()
            cut = _cut_off(data)
            answer, pt, ot = parse(data)
            usage.prompt_tokens += pt              # an answer that does not fit the schema was paid for as well
            usage.output_tokens += ot
            if not LOCAL_HOSTS.match(url):         # a server on this machine costs nothing
                usage.charge(model, pt, ot)
            if cut:                                # half an answer may fit the schema with its findings missing
                raise ValueError("the answer was cut off at the output limit")
            result = schema.model_validate(answer)
        except (KeyError, IndexError, TypeError, ValueError, ValidationError) as e:
            last = f"invalid answer: {redact(str(e))[:160]}"
            log.warning("%s %s attempt %d: %s", label, model, attempt, last)
            continue
        wall = time.perf_counter() - start
        usage.calls += 1
        usage.seconds += wall
        stats.set(wall=round(wall, 1), model=None, queued=None, model_name=model, prompt_tokens=pt, output_tokens=ot)
        return result
    raise (TooLongError if cut else LLMError)(f"{label}: {model} gave no valid answer after {retries + 1} tries: {last}")


class RoutedClient:
    """One agent role: picks its model by routing, falls back to smaller models on memory errors or low RAM,
    and caches answers on disk (same model + same prompt = same answer, no model call)."""

    def __init__(self, role: str, chain: list[str], make: Callable[[str], LLMClient], provider: str = "ollama",
                 fallback: "RoutedClient | None" = None):
        self.role = role
        self.chain = chain
        self.model = chain[0]
        self._make = make
        self._clients: dict[str, LLMClient] = {}
        self.usage = Usage()
        self.stats = CallStats()
        self.fallbacks: list[str] = []
        self.provider = provider
        self._prompt_for: Callable[[str], str] | None = None
        self._budget: int | None = None
        self.priority = False      # security and critical fixes: wait for memory instead of taking a smaller model at once
        self.on_event: Callable[[str, str], None] | None = None
        self.fallback = fallback   # another provider, used when this one fails (LLM_FALLBACK_PROVIDER)

    def prompt_capacity(self) -> int:
        """Tokens a prompt may have so that every model that may answer it (the fallbacks too) can read all of it.
        Hosted models hold far more than one part of a file needs; a server on this machine has LLM_NUM_CTX."""
        from core import windows
        s = get_settings()
        answer = MAX_OUTPUT.get(self.role, 1500)
        sizes = []
        for model in self.chain if s.fallback_enabled else self.chain[:1]:
            cl = self._client(model)
            if isinstance(cl, OllamaClient):
                sizes.append(cl.num_ctx - answer - cl._room - windows.MARGIN)
            else:
                sizes.append(HOSTED_PROMPT if is_hosted(self.provider) else s.llm_num_ctx - answer - windows.MARGIN)
        if self.fallback is not None:
            sizes.append(self.fallback.prompt_capacity())
        return max(1024, min(sizes))

    def _generation(self, model: str) -> dict:
        """Generation options that change the answer: part of the cache identity."""
        from core import routing
        s = get_settings()
        large = self.provider == "ollama" and routing.tier_of(model, "ollama") in ("large", "premium")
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
            self.usage.add(self.fallback.usage)
            stats = dict(self.fallback.stats.last())
            stats["fallbacks"] = list(self.fallbacks)
            self.stats.set(**stats)
            return result

    def _generate(self, prompt: str, schema: type[T]) -> T:
        from core import cache, resources, routing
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
        # Waiting for memory is for the large model. The premium one either fits after the others are unloaded or it does not:
        # no wait frees the 9 GB it needs, and the large model must not lose its turn because of it.
        patient = next((m for m in self.chain if routing.tier_of(m, self.provider) != "premium"), self.chain[0])
        last: Exception | None = None
        for model in chain if s.fallback_enabled else chain[:1]:
            cl = self._client(model)
            if isinstance(cl, OllamaClient):
                cl.max_output = self._budget or MAX_OUTPUT.get(self.role, 1500)
                cl.output_cap = self._budget or MAX_OUTPUT_RETRY_CAP
                cl.on_event = self.on_event
                cl.check_memory = s.fallback_enabled and model != chain[-1]
                cl.memory_wait = float(s.model_memory_wait) if waits and s.fallback_enabled and model == patient and len(chain) > 1 else None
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
            self.usage = Usage()
            for c in self._clients.values():
                self.usage.add(c.usage)
            stats = {**cl.stats.last(), "tier": routing.tier_of(model, self.provider)}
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


def _make_client(model: str, role: str, provider: str | None = None) -> LLMClient:
    from core.providers import get_provider
    return get_provider(provider or "").client(model, MAX_OUTPUT.get(role, 1500))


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
    for p in PRESETS:                              # listed only when it is in use, to keep the answer short
        if p in (s.llm_provider, s.llm_fallback_provider) or presets.api_key(p) and p != "ollama-cloud":
            out[p] = {"configured": not get_provider(p, check=False).configured(), "hosted": is_hosted(p), "allowed": not is_hosted(p) or s.allow_hosted_code}
    return out


def embed(texts: list[str]) -> list[list[float]] | None:
    """Embeddings for RAG. Returns None when no embedding model is available (RAG then uses keywords only)."""
    s = get_settings()
    if not texts:
        return []
    try:
        if s.llm_provider != "openai" or (is_hosted("openai") and not s.allow_hosted_code):
            # local embeddings (also for anthropic/gemini, so code is not sent out just for retrieval)
            r = httpx.post(f"{s.ollama_base_url}/api/embed", json={"model": s.embed_model, "input": texts}, timeout=120, **ollama_auth(s.ollama_base_url))
            r.raise_for_status()
            return r.json()["embeddings"]
        r = httpx.post(f"{s.openai_base_url}/embeddings", headers={"Authorization": f"Bearer {s.openai_api_key}"},  # opted in
                       json={"model": s.embed_model, "input": texts}, timeout=120)
        r.raise_for_status()
        return [d["embedding"] for d in r.json()["data"]]
    except Exception as e:  # embeddings are optional
        log.info("embeddings unavailable (%s); using keyword retrieval", redact(str(e))[:120])
        return None


def _premium_name() -> str:
    from core import routing
    return routing._env("MODEL_PREMIUM") or routing.PREMIUM_DEFAULT


def check_ollama() -> dict:
    """Used by /api/health: is Ollama up, and are the configured models pulled?"""
    s = get_settings()
    try:
        r = httpx.get(f"{s.ollama_base_url}/api/tags", timeout=5, **ollama_auth(s.ollama_base_url))
        r.raise_for_status()
        have = {m["name"] for m in r.json().get("models", [])}
        have |= {n.split(":")[0] for n in have if n.endswith(":latest")}
        from core import routing
        wanted = set(routing.tier_models().values())
        missing = sorted(m for m in wanted if m not in have)
        premium = _premium_name()
        return {"reachable": True, "missing_models": missing, "premium_model": premium if premium in have else None, "embed_model_ready": s.embed_model in have or f"{s.embed_model}:latest" in have}
    except Exception as e:
        return {"reachable": False, "error": str(e)[:200], "missing_models": [], "embed_model_ready": False}
