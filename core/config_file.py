"""`.codereview.yml`: review settings that belong to a repository.

    mode: standard                       # fast | standard | deep
    severity_threshold: medium           # findings below this are not shown
    fail_on: high                        # exit code 1 from this severity on (default: GATE_SEVERITY)
    ignore_patterns: ["*.test.*", "migrations/", "vendor/"]     # like .codereviewignore
    custom_rules:                        # told to the agents; what they report is checked like every other claim
      - All database queries must use parameterized statements
    llm_provider: ollama                 # hosted providers count only in a file named with --config

The file may come from somebody else's repository. So a mistake in it is an error with a clear message, custom rules are data for
the agents (they cannot change what counts as proof), and it cannot switch on a hosted provider by itself: that would send code
away without the user's decision.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, fields
from typing import Any

from core.gate import SEVERITIES, THRESHOLDS

FILENAME = ".codereview.yml"
MODES = ("fast", "standard", "deep")
PROVIDERS = ("ollama", "openai", "anthropic", "gemini", "auto")
MAX_RULES, MAX_RULE_CHARS = 20, 300


class ConfigError(ValueError):
    """The file cannot be used; the message names the line or the key."""


@dataclass(frozen=True)
class ReviewConfig:
    mode: str = ""
    severity_threshold: str = ""
    fail_on: str = ""
    ignore_patterns: tuple[str, ...] = ()
    custom_rules: tuple[str, ...] = ()
    llm_provider: str = ""


def _choice(allowed: tuple[str, ...]) -> Callable[[str, Any], str]:
    def check(key: str, value: Any) -> str:
        text = str(value).lower() if isinstance(value, (str, bool)) else ""
        if text not in allowed:
            raise ConfigError(f"{key} must be one of {', '.join(allowed)}, not {value!r}")
        return text
    return check


def _texts(limit: int, size: int) -> Callable[[str, Any], tuple[str, ...]]:
    def check(key: str, value: Any) -> tuple[str, ...]:
        if not isinstance(value, list) or not all(isinstance(x, str) and x.strip() for x in value):
            raise ConfigError(f"{key} must be a list of texts (put patterns with * in quotes)")
        if len(value) > limit or any(len(x) > size for x in value):
            raise ConfigError(f"{key}: at most {limit} entries of {size} characters")
        return tuple(" ".join(x.split()) for x in value)
    return check


CHECKS: dict[str, Callable[[str, Any], Any]] = {
    "mode": _choice(MODES), "severity_threshold": _choice(SEVERITIES), "fail_on": _choice(THRESHOLDS),
    "ignore_patterns": _texts(200, 200), "custom_rules": _texts(MAX_RULES, MAX_RULE_CHARS), "llm_provider": _choice(PROVIDERS)}
assert set(CHECKS) == {f.name for f in fields(ReviewConfig)}   # nosec B101


def parse(text: str, name: str = FILENAME) -> ReviewConfig:
    """Reads the text of a config file. Raises ConfigError for anything that is not understood, so that a typing mistake does
    not silently switch a setting off."""
    import yaml
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as e:
        where = getattr(e, "problem_mark", None)
        raise ConfigError(f"{name} is not valid YAML" + (f" (line {where.line + 1})" if where else "")) from e
    if data is None:
        return ReviewConfig()
    if not isinstance(data, dict):
        raise ConfigError(f"{name} must hold settings such as `mode: standard`")
    unknown = sorted(str(k) for k in data if k not in CHECKS)
    if unknown:
        raise ConfigError(f"{name}: unknown setting {', '.join(unknown)} (known: {', '.join(CHECKS)})")
    try:
        return ReviewConfig(**{k: CHECKS[k](k, v) for k, v in data.items() if v is not None})
    except ConfigError as e:
        raise ConfigError(f"{name}: {e}") from e


def shown_severities(threshold: str) -> tuple[str, ...]:
    """The severities at or above a threshold; all of them without one."""
    return SEVERITIES[:SEVERITIES.index(threshold) + 1] if threshold else SEVERITIES
