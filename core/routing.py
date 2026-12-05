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

If a model fails for lack of memory, or free RAM is too low before loading the large model, the call falls back
to the next smaller tier (large -> medium -> small).
"""
import os
import re

TIERS = ("small", "medium", "large")
ROLES = ("planner", "single", "bug", "security", "performance", "tests", "critic", "judge", "fix")

DEFAULT_ROUTES: dict[str, dict[str, str]] = {
    "fast": {"planner": "small", "single": "medium", "bug": "medium", "security": "medium", "performance": "medium",
             "tests": "medium", "critic": "medium", "judge": "small", "fix": "medium"},
    "standard": {"planner": "small", "single": "medium", "bug": "medium", "security": "auto", "performance": "medium",
                 "tests": "large", "critic": "medium", "judge": "small", "fix": "large"},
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


def tier_models() -> dict[str, str]:
    if (_env("LLM_PROVIDER") or "ollama") != "ollama":  # hosted API: one model unless tiers are set explicitly
        d = _env("MODEL_DEFAULT") or "llama-3.3-70b-versatile"
        return {t: _env(f"MODEL_{t.upper()}") or d for t in TIERS}
    return {
        "small": _env("MODEL_SMALL") or "qwen2.5-coder:1.5b",
        "medium": _env("MODEL_MEDIUM") or "qwen2.5-coder:3b",
        "large": _env("MODEL_LARGE") or "qwen2.5-coder:7b",
    }


def risk_of(code: str) -> str:
    return "high" if HIGH_RISK.search(code) else "normal"


def tier_for(role: str, mode: str = "standard", risk: str = "normal") -> str:
    """The tier (or explicit model name) for a role. 'auto' resolves by risk."""
    mode = mode if mode in DEFAULT_ROUTES else "standard"
    choice = _env(f"ROUTE_{mode.upper()}_{role.upper()}") or DEFAULT_ROUTES[mode].get(role, "medium")
    if choice == "auto":
        choice = "large" if risk == "high" else "medium"
    return choice


def resolve(role: str, mode: str = "standard", risk: str = "normal") -> str:
    """The model name for a role."""
    explicit = _env("MODEL_FORCE") or _env(f"MODEL_{role.upper()}")  # MODEL_FORCE: one model for every role
    if explicit:
        return explicit
    choice = tier_for(role, mode, risk)
    return tier_models().get(choice, choice)  # a tier name, or a model name written directly


def fallback_chain(model: str) -> list[str]:
    """The model, then smaller tiers. A model outside the tiers falls back to medium, then small."""
    models = tier_models()
    order = [models["large"], models["medium"], models["small"]]
    if _env("MODEL_FORCE"):
        return [model]  # benchmarks must measure exactly the model asked for
    if model in order:
        return order[order.index(model):]
    return [model, models["medium"], models["small"]]


def tier_of(model: str) -> str:
    for tier, name in tier_models().items():
        if name == model:
            return tier
    return "medium"


def routing_table(mode: str, risk: str = "normal") -> dict[str, str]:
    return {role: resolve(role, mode, risk) for role in ROLES}
