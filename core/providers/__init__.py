"""Model providers behind one interface (core/providers/base.py). Ollama is the default and runs on this machine."""
from __future__ import annotations

from typing import TYPE_CHECKING

from core.providers.base import LLMError, Provider, ProviderResponse
from core.providers.presets import PRESETS

if TYPE_CHECKING:
    from app.config import Settings

NAMES = ("ollama", "openai", "anthropic", "gemini", *PRESETS)


def get_provider(name: str = "", settings: Settings | None = None, check: bool = True) -> Provider:
    """The provider with this name (default: LLM_PROVIDER). Raises LLMError when sending code to it is not allowed; with
    check=False it is only looked at, not used."""
    from core import llm
    from core.providers.anthropic_provider import AnthropicProvider
    from core.providers.gemini_provider import GeminiProvider
    from core.providers.ollama_provider import OllamaProvider
    from core.providers.openai_provider import OpenAIProvider, PresetProvider
    s = settings or llm.get_settings()
    name = (name or s.llm_provider).lower()
    if check:
        llm.check_allowed(name)
    if name in PRESETS:
        return PresetProvider(s, name)
    classes: dict[str, type[Provider]] = {"ollama": OllamaProvider, "openai": OpenAIProvider, "anthropic": AnthropicProvider,
                                          "gemini": GeminiProvider}
    return classes[name](s)


__all__ = ["NAMES", "PRESETS", "LLMError", "Provider", "ProviderResponse", "get_provider"]
