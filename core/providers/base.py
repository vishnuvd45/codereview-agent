"""What every model provider shares: errors, token and cost accounting, JSON handling, and the provider interface.

A provider turns a tier into a model name and answers one prompt:

    get_provider("anthropic").generate(prompt, model_tier="heavy", max_tokens=1500, schema=Plan) -> ProviderResponse

The review pipeline does not call providers directly: core/llm.py wraps them with routing, fallbacks and the answer cache.
"""
from __future__ import annotations

import json
import re
import threading
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol, TypeVar

from pydantic import BaseModel

if TYPE_CHECKING:
    from app.config import Settings

T = TypeVar("T", bound=BaseModel)
# the names used in the documentation of the providers, and the tiers of core/routing.py
TIER_NAMES = {"light": "small", "medium": "medium", "heavy": "large", "small": "small", "large": "large", "premium": "premium"}


class LLMError(RuntimeError):
    pass


class ResourceError(LLMError):
    """The model could not run for lack of GPU or system memory."""


class NoAnswerError(LLMError):
    """The model answered every try with a server error or unusable text. A smaller model may still manage."""


class TooLongError(LLMError):
    """The prompt or the answer does not fit into the model's context: ask about a smaller part of the file (core/windows.py).
    The same request would fail again, so it is not repeated."""


class NoRoomError(ResourceError):
    """The model was not started: there is not enough free memory for it."""


class RateLimitError(LLMError):
    """The provider kept answering 429 after the allowed retries."""


# ---------------- tokens and money ----------------

PRICES_CHECKED = "2026-12-22"
# US dollars per million tokens (input, output), list prices for normal requests on the date above. Sources: Anthropic's
# pricing page; OpenAI's model page (Sol) and aipricing.guru (Luna, Terra). Prices change, and long prompts, caching or
# contracts change them too, so costs are estimates: override with MODEL_PRICES={"model": [input, output]}.
PRICES: dict[str, tuple[float, float]] = {
    "gpt-6-luna": (0.10, 0.50), "gpt-6.1-terra": (1.00, 5.00), "gpt-6.2-sol": (2.00, 10.00),
    "gpt-4o": (2.50, 10.00), "gpt-4o-mini": (0.15, 0.60),
    "claude-haiku-5-5": (0.10, 0.50), "claude-sonnet-5-6": (2.00, 10.00), "claude-sonnet-5-5": (2.00, 10.00),
    "claude-opus-5-6": (4.00, 20.00), "claude-haiku-4-5": (1.00, 5.00), "claude-sonnet-4-5": (3.00, 15.00),
}
# models that a provider has announced to switch off: name -> (date, replacement)
RETIRING = {"gpt-4o": ("2027-01-14", "gpt-6.2-sol"), "gpt-4o-mini": ("2027-01-14", "gpt-6-luna")}


def price_of(model: str) -> tuple[float, float] | None:
    """Dollars per million input and output tokens; None when unknown. Dated names (gpt-4o-2024-11-20) use the plain one."""
    import os
    try:
        own = json.loads(os.getenv("MODEL_PRICES", "") or "{}")
        table = {**PRICES, **{k: (float(v[0]), float(v[1])) for k, v in own.items()}}
    except (ValueError, TypeError, IndexError, KeyError, AttributeError):
        table = PRICES
    return table.get(model) or table.get(re.sub(r"-(\d{4}-\d{2}-\d{2}|\d{8}|latest)$", "", model))


TOO_LONG = re.compile(r"(?i)context[ _]length|context window|prompt is (?:too long|longer than)|input token count|too many (?:input )?tokens|"
                      r"exceeds? the (?:available )?context|maximum context")


@dataclass
class Usage:
    calls: int = 0
    prompt_tokens: int = 0
    output_tokens: int = 0
    seconds: float = 0.0
    cost: float = 0.0                              # US dollars, estimated from list prices; local models cost 0
    unpriced: int = 0                              # calls to a hosted model whose price is not known

    FIELDS = ("calls", "prompt_tokens", "output_tokens", "seconds", "cost", "unpriced")

    def add(self, other: Usage) -> None:
        for k in self.FIELDS:
            setattr(self, k, getattr(self, k) + getattr(other, k, 0))

    def charge(self, model: str, prompt_tokens: int, output_tokens: int) -> None:
        price = price_of(model)
        if price is None:
            self.unpriced += 1
        else:
            self.cost += (prompt_tokens * price[0] + output_tokens * price[1]) / 1_000_000


class CallStats:
    """Per-thread timing of the last call, so parallel agents sharing one client each see their own numbers."""

    def __init__(self) -> None:
        self._local = threading.local()

    def set(self, **stats: Any) -> None:
        self._local.last = stats

    def last(self) -> dict:
        return getattr(self._local, "last", {})


# ---------------- answers ----------------

THINK = re.compile(r"(?is)<think(?:ing)?>.*?</think(?:ing)?>\s*")


def strip_thinking(text: str) -> str:
    """Removes the reasoning that models such as DeepSeek-R1 write before their answer. A block without an end (the answer
    was cut off, or the server removed the opening tag) is handled too."""
    text = THINK.sub("", text)
    if re.search(r"(?i)</think(?:ing)?>", text):
        text = re.split(r"(?i)</think(?:ing)?>", text)[-1]
    return re.sub(r"(?is)<think(?:ing)?>.*\Z", "", text).strip()


def extract_json(text: str) -> dict:
    text = strip_thinking(text.strip())
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        m = re.search(r"\{[\s\S]*\}", text)
        if not m:
            raise
        return json.loads(m.group(0))


def inline_refs(schema: dict) -> dict:
    """JSON schema with $ref/$defs inlined (some provider APIs do not resolve references)."""
    defs = schema.get("$defs", {})

    def walk(node: Any) -> Any:
        if isinstance(node, dict):
            if "$ref" in node:
                return walk(defs[node["$ref"].split("/")[-1]])
            return {k: walk(v) for k, v in node.items() if k != "$defs"}
        if isinstance(node, list):
            return [walk(v) for v in node]
        return node
    return walk(schema)


def json_instruction(schema: type[BaseModel]) -> str:
    return ("Reply with one JSON object that matches this JSON schema, and nothing else:\n"
            + json.dumps(inline_refs(schema.model_json_schema())))


# ---------------- the interface ----------------

class LLMClient(Protocol):
    """One model, ready to be asked. `generate` returns a validated object of the schema."""
    model: str
    usage: Usage

    def generate(self, prompt: str, schema: type[T]) -> T: ...


class TextAnswer(BaseModel):
    text: str


@dataclass
class ProviderResponse:
    result: BaseModel
    model: str
    usage: Usage = field(default_factory=Usage)

    @property
    def text(self) -> str:
        return self.result.text if isinstance(self.result, TextAnswer) else self.result.model_dump_json()


class Provider(ABC):
    """One place that answers prompts: a local model server or a hosted API."""
    name: str = ""

    def __init__(self, settings: Settings):
        self.settings = settings

    @abstractmethod
    def configured(self) -> str:
        """"" when the provider can be used, else what is missing (never a key)."""

    @abstractmethod
    def client(self, model: str, max_output: int) -> LLMClient:
        """A client for one model name."""

    def model_for(self, model_tier: str) -> str:
        from core import routing
        tier = TIER_NAMES.get(model_tier)
        if tier is None:
            raise LLMError(f"unknown model tier '{model_tier}' (use light, medium or heavy)")
        return routing.tier_models(self.name).get(tier) or routing.tier_models(self.name)["large"]

    def generate(self, prompt: str, model_tier: str = "medium", max_tokens: int = 1500,
                 schema: type[BaseModel] = TextAnswer) -> ProviderResponse:
        """One answer without the pipeline's cache and fallbacks."""
        client = self.client(self.model_for(model_tier), max_tokens)
        result = client.generate(prompt, schema)
        return ProviderResponse(result, client.model, client.usage)
