"""Model providers behind one interface (core/providers/base.py). Ollama is the default and runs on this machine."""
from __future__ import annotations

from typing import TYPE_CHECKING

from core.providers.base import LLMError, Provider, ProviderResponse

if TYPE_CHECKING:
    from app.config import Settings

NAMES = ("ollama", "openai", "anthropic", "gemini")


def get_provider(name: str = "", settings: Settings | None = None) -> Provider:
    """The provider with this name (default: LLM_PROVIDER). Raises LLMError when sending code to it is not allowed."""
    from core import llm
    from core.providers.anthropic_provider import AnthropicProvider
    from core.providers.gemini_provider import GeminiProvider
    from core.providers.ollama_provider import OllamaProvider
    from core.providers.openai_provider import OpenAIProvider
    s = settings or llm.get_settings()
    name = (name or s.llm_provider).lower()
    llm.check_allowed(name)
    classes: dict[str, type[Provider]] = {"ollama": OllamaProvider, "openai": OpenAIProvider, "anthropic": AnthropicProvider,
                                          "gemini": GeminiProvider}
    return classes[name](s)


__all__ = ["NAMES", "LLMError", "Provider", "ProviderResponse", "get_provider"]
