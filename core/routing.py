"""Hardware-aware model routing.

Three tiers, sized for a 4 GB VRAM laptop GPU (RTX 3050 Ti) with 16 GB RAM:
    small   qwen2.5-coder:1.5b   planning, classification (test judge)       fits in VRAM, fast
    medium  qwen2.5-coder:3b     standard code analysis, critic             fits in VRAM
    large   qwen2.5-coder:7b     complex security, test writing, fixes,     ~4.7 GB: spills into system RAM,
                                 and every analysis agent in deep mode       several times slower

Each agent role gets a tier per review mode. Security uses the large model only when the file is high risk
(SQL built from values, shell, deserialization, eval, auth/crypto). Everything is configurable:

    MODEL_SMALL / MODEL_MEDIUM / MODEL_LARGE      which model each tier uses
    ROUTE_<MODE>_<ROLE>=small|medium|large|<name> one role in one mode, e.g. ROUTE_STANDARD_SECURITY=large
    MODEL_<ROLE>=<name>                           one role in every mode (older setting, still honoured)

Above them, optional: premium (deepseek-r1:14b, about 9 GB). When it is installed in Ollama, the bug, security and critic
agents use it wherever this table says "large" (deep mode, and security on risky code). ROUTE_STANDARD_BUG=premium asks for
it elsewhere; MODEL_PREMIUM=off never uses it. Without the model, or without the memory for it, "large" is used as before.

If a model fails for lack of memory, or free RAM is too low before loading the large model, the call falls back
to the next smaller tier (large -> medium -> small).
"""
import os
import re

from core.providers import presets
from core.providers.presets import PRESETS

TIERS = ("small", "medium", "large")
ROLES = ("planner", "single", "bug", "security", "performance", "tests", "critic", "judge", "fix")

DEFAULT_ROUTES: dict[str, dict[str, str]] = {
    "fast": {"planner": "small", "single": "medium", "bug": "medium", "security": "medium", "performance": "medium",
             "tests": "medium", "critic": "medium", "judge": "small", "fix": "medium"},
    # standard: the test writer runs on 3B (Phase 5). In every reported laptop run the 7B test writer fell back to 3B
    # anyway, so the measured standard-mode results already came from 3B; a 7B test writer on a 4 GB GPU spills to
    # system RAM and writes the longest answer of the review. Generated tests are checked by the deterministic validator
    # (core/testvalidity.py) whoever writes them. ROUTE_STANDARD_TESTS=large restores 7B; deep mode keeps 7B.
    # Security keeps "auto" (7B for risky code): security accuracy comes before speed.
    "standard": {"planner": "small", "single": "medium", "bug": "medium", "security": "auto", "performance": "medium",
                 "tests": "medium", "critic": "medium", "judge": "medium", "fix": "large"},
    "deep": {"planner": "small", "single": "large", "bug": "large", "security": "large", "performance": "medium",
             "tests": "large", "critic": "large", "judge": "medium", "fix": "large"},
}

HIGH_RISK = re.compile(
    r"(?i)(execute|query|executeQuery|Exec)\s*\(\s*f?[\"'`].*(\{|\+|%|\$\{)|subprocess|os\.system|shell\s*=\s*True|"
    r"child_process|Runtime\.getRuntime|ProcessBuilder|\beval\(|\bexec\(|pickle\.loads?|yaml\.load\(|unserialize\(|"
    r"ObjectInputStream|jwt|bcrypt|hashlib|crypto|createHash|MessageDigest|passw|login|authenticate|session|"
    r"innerHTML|dangerouslySetInnerHTML|\$_(GET|POST|REQUEST)|req\.(body|query|params)")


def _env(name: str) -> str:
    return os.getenv(name, "").strip()


# Defaults per provider and tier. Hosted names change over time: override with <PROVIDER>_MODEL_<TIER>.
PROVIDER_DEFAULTS = {
    "ollama": {"small": "qwen2.5-coder:1.5b", "medium": "qwen2.5-coder:3b", "large": "qwen2.5-coder:7b"},
    # GPT-4o and GPT-4o mini leave OpenAI's API on 2027-01-14, so their successors at the same or a lower price are used
    "openai": {"small": "gpt-6-luna", "medium": "gpt-6-luna", "large": "gpt-6.2-sol"},
    "anthropic": {"small": "claude-haiku-5-5", "medium": "claude-haiku-5-5", "large": "claude-sonnet-5-6"},
    "gemini": {"small": "gemini-2.5-flash-lite", "medium": "gemini-2.5-flash", "large": "gemini-2.5-pro"},
}


# Ollama models for larger GPUs: MODEL_PROFILE=16gb | 24gb | 48gb | 80gb, or auto (by the memory of the first GPU). Without it the
# laptop defaults above stay. The sizes are what Ollama downloads (4-bit): 14B 9 GB, 32B 20 GB, 70B 43 GB; the rest is context.
PROFILES = {
    "laptop": PROVIDER_DEFAULTS["ollama"],
    "16gb": {"small": "qwen2.5-coder:3b", "medium": "qwen2.5-coder:7b", "large": "qwen2.5-coder:14b"},
    "24gb": {"small": "qwen2.5-coder:7b", "medium": "qwen2.5-coder:14b", "large": "qwen2.5-coder:32b"},
    "48gb": {"small": "qwen2.5-coder:7b", "medium": "qwen2.5-coder:14b", "large": "llama3.3:70b"},
    "80gb": {"small": "qwen2.5-coder:14b", "medium": "qwen2.5-coder:32b", "large": "llama3.3:70b"},
}
PROFILE_FROM_GB = (("80gb", 76), ("48gb", 47), ("24gb", 22), ("16gb", 15))


def profile_name() -> str:
    """The profile in use. An unknown name is an error, because the wrong models would be loaded silently."""
    name = _env("MODEL_PROFILE").lower().replace(" ", "") or "laptop"
    if name == "auto":
        from core.resources import vram_total_mb
        have = (vram_total_mb() or 0) / 1024
        return next((p for p, need in PROFILE_FROM_GB if have >= need), "laptop")
    if name not in PROFILES:
        raise ValueError(f"MODEL_PROFILE={name} is unknown (use {', '.join(PROFILES)} or auto)")
    return name


def profile_models() -> dict[str, str]:
    """The Ollama model of every tier for this machine."""
    return PROFILES[profile_name()]


GROQ_DEFAULT = "llama-3.3-70b-versatile"


def primary_provider() -> str:
    from app.config import chosen_provider
    return chosen_provider()


OLLAMA_TAG = re.compile(r"^[\w.\-]+:[\w.\-]+$")


def _for(provider: str, name: str) -> str:
    """A model name from a general setting, unless it cannot belong to this provider: .env files made from .env.example
    hold Ollama names (qwen2.5-coder:7b), which a hosted API answers with "model not found"."""
    return "" if provider not in ("ollama", "ollama-cloud") and OLLAMA_TAG.match(name) else name


def tier_models(provider: str | None = None) -> dict[str, str]:
    """Model name per tier for a provider (default: LLM_PROVIDER).

    Precedence for Ollama: MODEL_<TIER> > OLLAMA_MODEL_<TIER> > built-in default. For a hosted provider:
    <PROVIDER>_MODEL_<TIER> > MODEL_<TIER> and MODEL_DEFAULT (primary provider, not when they are Ollama names) > default.
    """
    provider = (provider or primary_provider()).lower()
    primary = provider == primary_provider()
    if provider in PRESETS:
        named = {t: presets.tier_model(provider, t) for t in TIERS}
        some = next((named[t] for t in ("large", "medium", "small") if named[t]), "")     # one name is enough for all tiers
        return {t: named[t] or some for t in TIERS}
    defaults = profile_models() if provider == "ollama" else PROVIDER_DEFAULTS.get(provider, PROVIDER_DEFAULTS["openai"])
    if provider == "openai":
        from app.config import _openai_url
        if "groq.com" in _openai_url():
            defaults = dict.fromkeys(TIERS, GROQ_DEFAULT)
    out = {}
    for t in TIERS:
        generic = _for(provider, _env(f"MODEL_{t.upper()}")) if (primary or provider == "ollama") else ""
        specific = _env(f"{provider.upper()}_MODEL_{t.upper()}")
        default = _for(provider, _env("MODEL_DEFAULT")) if primary and provider != "ollama" else ""
        out[t] = (generic or specific if provider == "ollama" else specific or generic or default) or defaults[t]
    return out


# A tier above "large" for machines that have the memory: used for the hardest judgements when the model is installed in Ollama
PREMIUM_DEFAULT = "deepseek-r1:14b"
PREMIUM_ROLES = ("bug", "security", "critic")


def premium_model() -> str:
    """The premium model for local reviews, "" when it is switched off (MODEL_PREMIUM=off) or not installed. Nothing has to be
    configured: `ollama pull deepseek-r1:14b` is enough, and without it the routing is what it was before."""
    name = _env("MODEL_PREMIUM") or (PREMIUM_DEFAULT if profile_name() == "laptop" else "off")   # above a 32B or 70B, 14B is no step up
    if name.lower() in ("off", "none", "false", "0"):
        return ""
    from core.resources import installed_models
    return name if name in installed_models() else ""


def risk_of(code: str) -> str:
    """'high' when the file shows a pattern the large model should review. Besides HIGH_RISK this uses the same
    line rules static analysis uses: SQL text built from values into a variable (query = f"SELECT ... {id}", then
    execute(query)) and a hardcoded secret. Laptop run 2026-12-09: orders.py had both, was routed as 'normal' and
    its security agent ran on 3B, while the review ended with risk 'critical'."""
    if HIGH_RISK.search(code):
        return "high"
    from core import static  # local import: static is heavier and not needed for routing tables
    for line in code.split("\n"):
        if line.lstrip().startswith(("#", "//")):
            continue
        if static.SQL_KW.search(line) and static.SQL_INTERP.search(line):
            return "high"
        m = static.SECRET.search(line)
        if (m and not static.looks_like_placeholder_secret(m.group(2))
                and not re.search(r"(?i)example|changeme|your[_-]|xxx|<.*>|\{\{", m.group(2))):
            return "high"
    return "normal"


ESCALATING_CATEGORIES = ("sql", "command", "eval", "deserialize", "path", "secret")


def escalated_risk(risk: str, static_findings: list) -> tuple[str, str]:
    """Raises the routing risk after static analysis: a high or critical security fact found by a tool means the
    security agent (which starts after static analysis) should get the large model. Returns (risk, reason)."""
    if risk == "high":
        return risk, ""
    from core.verify import category
    for f in static_findings:
        if f.severity in ("critical", "high") and category(f) in ESCALATING_CATEGORIES:
            return "high", f"static analysis found '{f.title}' on line {f.line}"
    return risk, ""


def tier_for(role: str, mode: str = "standard", risk: str = "normal") -> str:
    """The tier (or explicit model name) for a role. 'auto' resolves by risk."""
    mode = mode if mode in DEFAULT_ROUTES else "standard"
    choice = _env(f"ROUTE_{mode.upper()}_{role.upper()}") or DEFAULT_ROUTES[mode].get(role, "medium")
    if choice == "auto":
        choice = "large" if risk == "high" else "medium"
    return choice


PRIORITY_CATEGORIES = ("sql", "command", "eval", "deserialize", "path", "secret", "xss", "hash", "sensitive")


def fix_need(severity: str, category: str) -> str:
    """How much a fix needs the large model: "priority", "" (the routing table decides) or "minor"."""
    if severity in ("critical", "high") or category in PRIORITY_CATEGORIES:
        return "priority"
    return "minor" if severity in ("low", "info") else ""


def resolve(role: str, mode: str = "standard", risk: str = "normal", provider: str | None = None, minor: bool = False) -> str:
    """The model name for a role. The same routing table serves every provider; only the tier names differ.
    `minor`: the work does not need the large model (low and info fixes), so a large route becomes medium."""
    provider = (provider or primary_provider()).lower()
    if provider == primary_provider():
        explicit = _for(provider, _env("MODEL_FORCE") or _env(f"MODEL_{role.upper()}"))  # MODEL_FORCE: one model for every role
        if explicit:
            return explicit
    choice = tier_for(role, mode, risk)
    if minor and choice == "large" and not _env(f"ROUTE_{mode.upper()}_{role.upper()}"):
        choice = "medium"
    models = tier_models(provider)
    if choice in ("large", "premium") and provider == "ollama" and role in PREMIUM_ROLES and (best := premium_model()):
        return best
    if choice == "premium":
        choice = "large"
    if choice not in models and provider != primary_provider():
        choice = "medium"  # a model name written for the primary provider does not exist on the fallback
    return models.get(choice, choice)  # a tier name, or a model name written directly


def fallback_chain(model: str, provider: str | None = None) -> list[str]:
    """The model, then smaller tiers. A model outside the tiers falls back to medium, then small."""
    models = tier_models(provider)
    order = [models["large"], models["medium"], models["small"]]
    if provider in (None, "ollama") and model == (_env("MODEL_PREMIUM") or PREMIUM_DEFAULT):
        order.insert(0, model)                    # no room for it, or no answer: the large model, as without a premium model
    if _env("MODEL_FORCE"):
        return [model]  # benchmarks must measure exactly the model asked for
    if model in order:
        return list(dict.fromkeys(order[order.index(model):]))
    return list(dict.fromkeys([model, models["medium"], models["small"]]))


def tier_of(model: str, provider: str | None = None) -> str:
    """small | medium | large | premium"""
    for tier, name in tier_models(provider).items():
        if name == model:
            return tier
    if (provider or primary_provider()) == "ollama" and model == (_env("MODEL_PREMIUM") or PREMIUM_DEFAULT):
        return "premium"
    return "medium"


def next_tier(tier: str) -> str:
    return {"large": "medium"}.get(tier, "small")


def lower_tier(a: str, b: str) -> str:
    """The smaller of two tiers."""
    return min(a, b, key=(*TIERS, "premium").index)


def routing_table(mode: str, risk: str = "normal", provider: str | None = None) -> dict[str, str]:
    return {role: resolve(role, mode, risk, provider) for role in ROLES}
