"""Model hosts and local servers that speak OpenAI's chat API, by name: LLM_PROVIDER=openrouter, groq, lmstudio, vllm ...

One entry is an address, the name of its key variable and how it wants JSON. Every entry has its own settings:

    <NAME>_API_KEY      the key (local servers need none)
    <NAME>_MODEL        one model for every tier, or <NAME>_MODEL_SMALL / _MEDIUM / _LARGE
    <NAME>_BASE_URL     another address, e.g. a vLLM server on a rented GPU

There are no default model names, because the hosts change their lists often: `python cli.py --models <name>` prints what the
host offers now. Naming a hosted entry in LLM_PROVIDER is the permission to send code there, as for every other provider.
Addresses checked in the hosts' documentation or in lists of compatible hosts on 2026-12-22. No request was sent to them.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Preset:
    label: str
    url: str
    key_env: str = ""
    json_mode: str = "object"        # object: {"type": "json_object"} · schema: the full JSON schema (local servers follow it exactly)


PRESETS: dict[str, Preset] = {
    # hosted
    "openrouter": Preset("OpenRouter", "https://openrouter.ai/api/v1", "OPENROUTER_API_KEY"),
    "groq": Preset("Groq", "https://api.groq.com/openai/v1", "GROQ_API_KEY"),
    "together": Preset("Together AI", "https://api.together.ai/v1", "TOGETHER_API_KEY"),
    "deepseek": Preset("DeepSeek", "https://api.deepseek.com/v1", "DEEPSEEK_API_KEY"),
    "mistral": Preset("Mistral", "https://api.mistral.ai/v1", "MISTRAL_API_KEY"),
    "xai": Preset("xAI", "https://api.x.ai/v1", "XAI_API_KEY"),
    "fireworks": Preset("Fireworks AI", "https://api.fireworks.ai/inference/v1", "FIREWORKS_API_KEY"),
    "cerebras": Preset("Cerebras", "https://api.cerebras.ai/v1", "CEREBRAS_API_KEY"),
    "nvidia": Preset("NVIDIA NIM", "https://integrate.api.nvidia.com/v1", "NVIDIA_API_KEY"),
    "huggingface": Preset("Hugging Face", "https://router.huggingface.co/v1", "HF_TOKEN"),
    "ollama-cloud": Preset("Ollama cloud", "https://ollama.com/v1", "OLLAMA_API_KEY"),
    # on this machine, or on a GPU server of your own (<NAME>_BASE_URL)
    "lmstudio": Preset("LM Studio", "http://localhost:1234/v1", "", "schema"),
    "vllm": Preset("vLLM", "http://localhost:8001/v1", "", "schema"),
    "llamacpp": Preset("llama.cpp server", "http://localhost:8080/v1", "", "schema"),
}


def _env(name: str) -> str:
    return os.getenv(name, "").strip()


def variable(name: str, suffix: str) -> str:
    """The settings variable of a preset: ("ollama-cloud", "MODEL") -> OLLAMA_CLOUD_MODEL."""
    return f"{re.sub(r'[^A-Z0-9]', '_', name.upper())}_{suffix}"


def base_url(name: str) -> str:
    return (_env(variable(name, "BASE_URL")) or PRESETS[name].url).rstrip("/")


def api_key(name: str) -> str:
    return _env(variable(name, "API_KEY")) or (_env(PRESETS[name].key_env) if PRESETS[name].key_env else "")


def tier_model(name: str, tier: str) -> str:
    """The configured model for a tier, "" when none is set."""
    return _env(variable(name, f"MODEL_{tier.upper()}")) or _env(variable(name, "MODEL"))


def keys() -> list[str]:
    """Every configured key, for the redaction of logs."""
    return [k for n in PRESETS if (k := api_key(n))]
