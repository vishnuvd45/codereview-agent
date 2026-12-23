"""Ollama: free, local, the default. The model must answer in JSON that fits the schema (Ollama's structured outputs)."""
from __future__ import annotations

import logging
import os
import re
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

import httpx
from pydantic import ValidationError

from core.providers.base import (
    TOO_LONG,
    CallStats,
    LLMClient,
    LLMError,
    NoAnswerError,
    NoRoomError,
    Provider,
    ResourceError,
    T,
    TooLongError,
    Usage,
    extract_json,
    json_instruction,
)

log = logging.getLogger("core.llm")
OOM_TEXT = re.compile(r"(?i)out of memory|requires more system memory|unable to allocate|cudaMalloc|CUDA error|"
                      r"llama runner process (has )?terminated|not enough memory|insufficient memory")

# When Ollama stops an answer at num_predict (done_reason "length") the JSON is cut off; the retry doubles the limit
# instead of repeating the same request (laptop: the 7B test writer failed twice with "Unterminated string").
MAX_OUTPUT_RETRY_CAP = 4096


# Models that write their reasoning before the answer. It needs output tokens and time of its own.
THINKS = re.compile(r"(?i)^(?:.*/)?(?:deepseek-r1|deepseek-v3\.1|qwq|magistral|phi4-reasoning|qwen3(?!-coder|-embedding|-reranker|[\w.:-]*instruct)|gpt-oss|exaone-deep|"
                    r"cogito|openthinker|smallthinker)|(?i:thinking)")
CLOUD_TAG = re.compile(r"(?i)[:-]cloud$")   # a local Ollama sends the prompts for these models to ollama.com (gpt-oss:120b-cloud)
LEARNED: set[str] = set()                  # models whose answer showed reasoning although the name does not say so
THINKING_TOKENS = 3000
THINKING_TIMEOUT = 1200.0                  # seconds: a 14B model that partly runs on the CPU writes a few tokens per second


def ollama_auth(base_url: str) -> dict:
    """httpx arguments for an Ollama that wants a key (behind a proxy on a rented GPU, or ollama.com). Never sent to localhost."""
    from core import llm
    key = os.getenv("OLLAMA_API_KEY", "").strip()
    return {"headers": {"Authorization": f"Bearer {key}"}} if key and not llm.LOCAL_HOSTS.match(base_url) else {}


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
    stats: CallStats = field(default_factory=CallStats)

    @property
    def _room(self) -> int:
        """Extra output tokens for the reasoning of a thinking model."""
        return THINKING_TOKENS if self.model in LEARNED or THINKS.search(self.model) else 0

    def prompt_capacity(self) -> int:
        """Tokens a prompt may have so that the answer still fits into the largest allowed context."""
        from core import windows
        return self.num_ctx - self.max_output - self._room - windows.MARGIN

    def _ctx_for(self, prompt: str) -> int:
        """Smallest context window that fits the prompt plus the answer. Smaller is faster and uses less memory."""
        from core import windows
        need = windows.tokens(prompt) + self.max_output + self._room + windows.MARGIN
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
        from core import llm
        ctx = self._ctx_for(prompt)
        payload = {
            "model": self.model,
            "messages": [{"role": "user", "content": prompt}],
            "format": schema.model_json_schema(),
            "stream": False,
            # Ollama's default is to drop the start of a prompt that is too long, or of the context while it writes, without
            # saying so. With these it refuses instead (older versions ignore them; the prompts are measured before, too).
            "truncate": False,
            "shift": False,
            "options": {"temperature": 0.1, "num_ctx": ctx, "num_predict": self.max_output + self._room},
            "keep_alive": self.keep_alive,
        }
        if CLOUD_TAG.search(self.model):
            # Ollama's documentation: cloud models do not support structured outputs, so the schema goes into the prompt
            payload["messages"] = [{"role": "system", "content": json_instruction(schema)}, *payload["messages"]]
            del payload["format"]
        if self._room:
            payload["think"] = True                # newer Ollama versions return the reasoning apart from the answer
        g = llm.gate()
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
        from core import llm
        last: Exception | None = None
        server_errors = 0
        cap = self.output_cap + self._room
        for attempt in range(self.retries + 1):
            if attempt:
                llm._count_retry("ollama", self.model)
            start = time.perf_counter()
            try:
                r = httpx.post(f"{self.base_url}/api/chat", json=payload, timeout=self.timeout, **ollama_auth(self.base_url))
                if r.status_code == 404:
                    raise LLMError(f"Model '{self.model}' not found. Run: ollama pull {self.model}")
                if r.status_code in (400, 413) and TOO_LONG.search(r.text):
                    raise TooLongError(f"{self.model}: the prompt does not fit into its context of {payload['options']['num_ctx']} tokens")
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
                if r.status_code == 400 and "think" in payload and "think" in r.text:
                    del payload["think"]                       # an Ollama version or model without this option
                    raise ValueError("the server refused the think option; asked again without it")
                r.raise_for_status()
                data = r.json()
                if data.get("done_reason") == "length":
                    limit = payload["options"]["num_predict"]
                    if not self._room and (data.get("message") or {}).get("thinking"):
                        # the whole budget went into reasoning nobody knew about: give this model room from now on
                        LEARNED.add(self.model)
                        cap += THINKING_TOKENS
                        self.timeout = max(self.timeout, THINKING_TIMEOUT)
                    if limit >= cap:
                        # A retry would repeat the identical request. Laptop (deep mode): the 3B test writer was cut
                        # off at 4096 tokens three times (~260 s) while the other agents waited for their turn.
                        raise TooLongError(f"{self.model} answer cut off at the {limit}-token cap (the model kept writing; "
                                       "usually repetition). Not retried.")
                    from core import windows
                    prompt = data.get("prompt_eval_count") or windows.tokens(payload["messages"][-1]["content"])
                    free = self.num_ctx - prompt - windows.MARGIN
                    if limit < cap and free < limit * 1.2:
                        raise TooLongError(f"{self.model} answer cut off at {limit} tokens, and its context of {self.num_ctx} tokens has no "
                                           "room for a longer one")
                    if limit < cap:
                        payload["options"]["num_predict"] = min(limit * 2, cap, free)
                        payload["options"]["num_ctx"] = min(max(payload["options"]["num_ctx"],
                                                                ctx + payload["options"]["num_predict"] - limit),
                                                            self.num_ctx)
                    raise ValueError(f"answer cut off at {limit} output tokens; retrying with "
                                     f"{payload['options']['num_predict']}")
                result = schema.model_validate(extract_json(data["message"]["content"]))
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
                if self._room:                                 # 20 minutes were not enough: a second try would not be either
                    raise NoAnswerError(f"{self.model} gave no answer in {self.timeout:.0f}s") from e
            except (httpx.HTTPError, KeyError, ValueError, ValidationError) as e:   # JSONDecodeError is a ValueError
                last = e
                log.warning("%s attempt %d failed: %s", self.model, attempt + 1, str(e)[:200])
        raise NoAnswerError(f"{self.model} gave no valid answer after {self.retries + 1} tries: {str(last)[:200]}")


class OllamaProvider(Provider):
    name = "ollama"

    def configured(self) -> str:
        return ""

    def client(self, model: str, max_output: int) -> LLMClient:
        from core import routing
        s = self.settings
        if CLOUD_TAG.search(model) and not s.allow_hosted_code:
            raise LLMError(f"{model} runs on Ollama's servers, not on this machine: reviewed code would leave it. "
                           "Set ALLOW_HOSTED_CODE=true to allow that, or choose a model without 'cloud' in its name.")
        large = routing.tier_of(model, "ollama") in ("large", "premium")
        return OllamaClient(model=model, base_url=s.ollama_base_url,
                            timeout=max(s.llm_timeout, THINKING_TIMEOUT) if THINKS.search(model) else s.llm_timeout,
                            num_ctx=s.llm_num_ctx_large if large else s.llm_num_ctx, ctx_start=s.llm_ctx_start,
                            max_output=max_output, keep_alive=s.keep_alive_large if large else s.keep_alive,
                            unload_on_switch=s.unload_on_switch)
