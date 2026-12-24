"""`.codereview.yml`: review settings that belong to a repository.

    mode: standard                       # fast | standard | deep
    severity_threshold: medium           # findings below this are not shown
    fail_on: high                        # exit code 1 from this severity on (default: GATE_SEVERITY)
    ignore_patterns: ["*.test.*", "migrations/", "vendor/"]     # like .codereviewignore
    custom_rules:                        # told to the agents; what they report is checked like every other claim
      - All database queries must use parameterized statements
      - {id: no-print, description: Use logging, pattern: '\\bprint\\(', severity: low}       # a rule with an id: core/rules_engine.py
    path_instructions:                   # what to look for in some files only (patterns as in .gitignore)
      - path: "api/**"
        instructions: Every endpoint must check the user's permission
    checks:                              # for a whole pull request, in words; mode: error blocks, warning only shows
      - {name: Changelog, instructions: "A new option must be described in CHANGELOG.md", mode: warning}
    builtin_checks: {title: warning, description: warning, tests: warning, size: off}
    slop_detection: {enabled: true, min_severity: medium, ignore_patterns: ["test_*.py"]}      # code that says or does nothing
    merge_policy: {block_on: [critical, high], require_all_dismissed: false, auto_approve_if_clean: false}     # what blocks a merge
    history: {weekly_summary: true, monthly_report: true}       # added to the comment after a merge (GitHub App)
    security: {scan: true, cve: false}   # secrets and packages in every review of a change; cve: ask osv.dev (sends names and versions of packages)
    triage: {auto_label: true, auto_assign: true, risk_threshold: 70, team_mapping: {auth: [alice, bob]}}      # core/triage.py
    cross_repo: {type: monorepo, services: [{name: api, path: services/api/, depends_on: [shared]}, ...]}      # core/cross_repo.py
    tests: {command: "python -m pytest -q", setup: "pip install -r requirements.txt", image: "python:3.12"}      # the project's own tests (core/suite.py)
    auto_fix: {enabled: false, max_fixes: 10}       # the GitHub App may push verified fixes; needs ALLOW_AUTO_FIX=true on the server too
    integrations:                        # tickets for findings (integrations/); the token is in the named environment variable
      jira: {url: "https://mycompany.atlassian.net", project: CODE, api_token_env: JIRA_API_TOKEN, auto_create: {on_merge_unresolved: true, severity: [critical, high]}}
    packs: [django-rules]                # installed with `python cli.py marketplace install django-rules`
    llm_provider: ollama                 # hosted providers count only in a file named with --config

The file may come from somebody else's repository. So a mistake in it is an error with a clear message, custom rules are data for
the agents (they cannot change what counts as proof), and it cannot switch on a hosted provider by itself: that would send code
away without the user's decision.
"""
from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, fields, replace
from typing import Any

from core.auto_fix import AutoFixConfig
from core.cross_repo import CrossRepo, ServiceError
from core.cross_repo import configure as configure_services
from core.gate import SEVERITIES, THRESHOLDS, MergePolicy
from core.ignore import IgnoreRules
from core.pr_checks import BUILT_IN, Check
from core.providers import NAMES
from core.rules_engine import Rule, RuleError
from core.rules_engine import combine as combine_rules
from core.rules_engine import make as make_rule
from core.slop import SlopConfig
from core.suite import SuiteConfig
from core.triage import WEIGHTS, TriageConfig
from integrations.base import TOKEN_NAME, AutoCreate, Integrations, JiraConfig, LinearConfig

FILENAME = ".codereview.yml"
MODES = ("fast", "standard", "deep")
PROVIDERS = (*NAMES, "auto")
MAX_RULES, MAX_RULE_CHARS = 20, 300


class ConfigError(ValueError):
    """The file cannot be used; the message names the line or the key."""


@dataclass(frozen=True)
class ReviewConfig:
    mode: str = ""
    severity_threshold: str = ""
    fail_on: str = ""
    ignore_patterns: tuple[str, ...] = ()
    custom_rules: tuple[str, ...] = ()                     # rules in words without an id: hints for the agents
    rules: tuple[Rule, ...] = ()                           # rules with an id (core/rules_engine.py), also from .codereview/rules/
    path_instructions: tuple[tuple[str, str], ...] = ()     # (pattern, instructions)
    checks: tuple[Check, ...] = ()
    builtin_checks: tuple[tuple[str, str], ...] = ()        # (name, mode)
    slop_detection: SlopConfig = SlopConfig()
    merge_policy: MergePolicy = MergePolicy()
    weekly_summary: bool = False
    monthly_report: bool = False
    security_scan: bool = False
    security_cve: bool = False
    triage: TriageConfig = TriageConfig()
    cross_repo: CrossRepo | None = None
    tests: SuiteConfig = SuiteConfig()                      # how the project runs its own tests (core/suite.py)
    auto_fix: AutoFixConfig = AutoFixConfig()               # core/auto_fix.py
    integrations: Integrations = Integrations()             # integrations/: tickets
    packs: tuple[str, ...] = ()                            # installed packs whose rules count here (marketplace/)
    pack_notes: tuple[str, ...] = ()                       # what could not be used
    llm_provider: str = ""

    def rules_for(self, path: str) -> tuple[str, ...]:
        """The rules the agents get for one file: the project's rules, then what is written for its folder."""
        return (*self.custom_rules, *(text for pattern, text in self.path_instructions if IgnoreRules("", [pattern], defaults=False).match(path)))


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


def _entry(key: str, value: Any, needed: tuple[str, ...], optional: tuple[str, ...] = ()) -> dict[str, str]:
    if not isinstance(value, dict) or not all(isinstance(value.get(n), str) and value[n].strip() for n in needed):
        raise ConfigError(f"{key}: every entry needs {' and '.join(needed)}")
    if unknown := sorted(str(k) for k in value if k not in (*needed, *optional)):
        raise ConfigError(f"{key}: unknown {', '.join(unknown)} (known: {', '.join((*needed, *optional))})")
    return value


def _paths(key: str, value: Any) -> tuple[tuple[str, str], ...]:
    if not isinstance(value, list) or len(value) > 50:
        raise ConfigError(f"{key} must be a list of at most 50 entries with path and instructions")
    out = [_entry(key, v, ("path", "instructions")) for v in value]
    if any(len(v["path"]) > 200 or len(v["instructions"]) > 1000 for v in out):
        raise ConfigError(f"{key}: a path has at most 200 characters, instructions at most 1000")
    return tuple((v["path"].strip(), " ".join(v["instructions"].split())) for v in out)


def _mode(key: str, value: Any) -> str:
    text = "off" if value is False else str(value).lower()          # YAML reads a bare `off` as false
    if text not in ("error", "warning", "off"):
        raise ConfigError(f"{key} must be error, warning or off, not {value!r}")
    return text


def _own_checks(key: str, value: Any) -> tuple[Check, ...]:
    if not isinstance(value, list) or len(value) > 10:
        raise ConfigError(f"{key} must be a list of at most 10 entries with name and instructions")
    out = []
    for v in value:
        e = _entry(key, v, ("name", "instructions"), ("mode",))
        if len(e["name"]) > 60 or len(e["instructions"]) > 600:
            raise ConfigError(f"{key}: a name has at most 60 characters, instructions at most 600")
        out.append(Check(name=" ".join(e["name"].split()), instructions=" ".join(e["instructions"].split()), mode=_mode(f"{key}: mode", e.get("mode", "warning"))))
    return tuple(out)


def _built_in(key: str, value: Any) -> tuple[tuple[str, str], ...]:
    if not isinstance(value, dict) or any(k not in BUILT_IN for k in value):
        raise ConfigError(f"{key}: known names are {', '.join(BUILT_IN)}")
    return tuple((k, _mode(f"{key}: {k}", v)) for k, v in value.items())


def _group(key: str, value: Any, known: dict[str, Callable[[str, Any], Any]]) -> dict[str, Any]:
    """A setting that is a group of settings."""
    if not isinstance(value, dict):
        raise ConfigError(f"{key} must hold settings such as `{next(iter(known))}: ...`")
    if unknown := sorted(str(k) for k in value if k not in known):
        raise ConfigError(f"{key}: unknown {', '.join(unknown)} (known: {', '.join(known)})")
    return {k: known[k](f"{key}: {k}", v) for k, v in value.items() if v is not None}


def _custom(key: str, value: Any) -> dict[str, tuple]:
    """Plain texts stay hints for the agents; entries with settings are rules of their own."""
    if not isinstance(value, list):
        raise ConfigError(f"{key} must be a list of texts or rules")
    texts, rules = [x for x in value if not isinstance(x, dict)], [x for x in value if isinstance(x, dict)]
    try:
        return {"custom_rules": _texts(MAX_RULES, MAX_RULE_CHARS)(key, texts), "rules": combine_rules([[make_rule(x) for x in rules]])}
    except RuleError as e:
        raise ConfigError(str(e)) from e


def _yes_no(key: str, value: Any) -> bool:
    if not isinstance(value, bool):
        raise ConfigError(f"{key} must be true or false, not {value!r}")
    return value


def _slop(key: str, value: Any) -> SlopConfig:
    if isinstance(value, bool):
        return SlopConfig(enabled=value)
    return SlopConfig(**_group(key, value, {"enabled": _yes_no, "min_severity": _choice(("medium", "low", "info")), "ignore_patterns": _texts(200, 200)}))


def _severity_list(key: str, value: Any) -> tuple[str, ...]:
    chosen = [value] if isinstance(value, str) else value
    if not isinstance(chosen, list) or any(x not in SEVERITIES for x in chosen):
        raise ConfigError(f"{key} must be a list of {', '.join(SEVERITIES)}")
    return tuple(s for s in SEVERITIES if s in chosen)


def _policy(key: str, value: Any) -> MergePolicy:
    return MergePolicy(**_group(key, value, {"block_on": _severity_list, "require_all_dismissed": _yes_no, "auto_approve_if_clean": _yes_no}))


def _history(key: str, value: Any) -> dict[str, bool]:
    return _group(key, value, {"weekly_summary": _yes_no, "monthly_report": _yes_no})


def _security(key: str, value: Any) -> dict[str, bool]:
    return {f"security_{k}": v for k, v in _group(key, value, {"scan": _yes_no, "cve": _yes_no}).items()}


def _number(low: int, high: int) -> Callable[[str, Any], int]:
    def check(key: str, value: Any) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
            raise ConfigError(f"{key} must be a number from {low} to {high}, not {value!r}")
        return value
    return check


def _teams(key: str, value: Any) -> tuple[tuple[str, tuple[str, ...]], ...]:
    if not isinstance(value, dict) or len(value) > 50:
        raise ConfigError(f"{key} must name people per area, for example auth: [alice, bob]")
    out = []
    for area, people in value.items():
        names = [people] if isinstance(people, str) else people
        if not isinstance(names, list) or not names or not all(isinstance(x, str) and 0 < len(x) <= 80 for x in names):
            raise ConfigError(f"{key}: {area} needs a list of names")
        out.append((str(area).lower(), tuple(x.strip().lstrip("@") for x in names)))
    return tuple(out)


def _weights(key: str, value: Any) -> tuple[tuple[str, int], ...]:
    given = _group(key, value, dict.fromkeys(WEIGHTS, _number(0, 100)))
    if not any({**WEIGHTS, **given}.values()):
        raise ConfigError(f"{key}: at least one weight must be above 0")
    return tuple({**WEIGHTS, **given}.items())


def _triage(key: str, value: Any) -> TriageConfig:
    return TriageConfig(**_group(key, value, {"auto_label": _yes_no, "auto_assign": _yes_no, "risk_threshold": _number(1, 100), "team_mapping": _teams, "weights": _weights}))


def _cross(key: str, value: Any) -> CrossRepo:
    given = _group(key, value, {"type": lambda k, v: v, "services": lambda k, v: v})
    try:
        return configure_services(given.get("type", "monorepo"), given.get("services", []))
    except ServiceError as e:
        raise ConfigError(f"{key}: {e}") from e


def _line(size: int) -> Callable[[str, Any], str]:
    def check(key: str, value: Any) -> str:
        if not isinstance(value, str) or not value.strip() or len(value) > size or "\n" in value.strip():
            raise ConfigError(f"{key} must be one line of at most {size} characters")
        return value.strip()
    return check


def _tests(key: str, value: Any) -> SuiteConfig:
    given = _group(key, value, {"command": _line(500), "setup": _line(500), "image": _line(200), "timeout": _number(10, 3600)})
    if given.get("image", "").startswith("-"):
        raise ConfigError(f"{key}: image is the name of a container image")
    return SuiteConfig(**given)


def _auto_fix(key: str, value: Any) -> AutoFixConfig:
    if isinstance(value, bool):
        return AutoFixConfig(enabled=value)
    return AutoFixConfig(**_group(key, value, {"enabled": _yes_no, "max_fixes": _number(1, 50), "without_tests": _yes_no}))


def _https(key: str, value: Any) -> str:
    text = _line(300)(key, value).rstrip("/")
    if not re.fullmatch(r"https?://[\w.-]+(?::\d+)?(?:/[\w./-]*)?", text):
        raise ConfigError(f"{key} must be an address such as https://mycompany.atlassian.net")
    return text


def _token_env(key: str, value: Any) -> str:
    if not isinstance(value, str) or not TOKEN_NAME.fullmatch(value):
        raise ConfigError(f"{key} is the name of an environment variable that starts with JIRA_ or LINEAR_, not the token itself")
    return value


def _auto_create(key: str, value: Any) -> AutoCreate:
    return AutoCreate(**_group(key, value, {"on_merge_unresolved": _yes_no, "severity": _severity_list}))


def _integrations(key: str, value: Any) -> Integrations:
    word = _line(80)

    def jira(k: str, v: Any) -> JiraConfig:
        given = _group(k, v, {"url": _https, "project": word, "api_token_env": _token_env, "issue_type": word, "labels": _texts(20, 60), "auto_create": _auto_create})
        if missing := [x for x in ("url", "project") if x not in given]:
            raise ConfigError(f"{k} needs {' and '.join(missing)}")
        return JiraConfig(**given)

    def linear(k: str, v: Any) -> LinearConfig:
        given = _group(k, v, {"team": word, "api_key_env": _token_env, "labels": _texts(20, 60), "auto_create": _auto_create})
        if "team" not in given:
            raise ConfigError(f"{k} needs team")
        return LinearConfig(**given)
    return Integrations(**_group(key, value, {"jira": jira, "linear": linear}))


def integrations_of(data: dict) -> Integrations:
    """Settings that were kept as data (app/tickets.py). They are checked again."""
    return _integrations("integrations", data)


def _packs(key: str, value: Any) -> tuple[str, ...]:
    names = _texts(20, 50)(key, value)
    if wrong := [n for n in names if not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,49}", n)]:
        raise ConfigError(f"{key}: {wrong[0]!r} is not the name of a pack")
    return names


CHECKS: dict[str, Callable[[str, Any], Any]] = {
    "mode": _choice(MODES), "severity_threshold": _choice(SEVERITIES), "fail_on": _choice(THRESHOLDS),
    "ignore_patterns": _texts(200, 200), "custom_rules": _custom, "llm_provider": _choice(PROVIDERS),
    "path_instructions": _paths, "checks": _own_checks, "builtin_checks": _built_in, "slop_detection": _slop, "merge_policy": _policy,
    "history": _history, "security": _security, "triage": _triage, "cross_repo": _cross, "tests": _tests, "auto_fix": _auto_fix, "integrations": _integrations, "packs": _packs}
GROUPS = {"history", "custom_rules", "security"}                               # a group whose settings are fields of their own
assert set(CHECKS) - GROUPS == {f.name for f in fields(ReviewConfig)} - {"weekly_summary", "monthly_report", "custom_rules", "rules", "security_scan", "security_cve", "pack_notes"}   # nosec B101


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
        read = {k: CHECKS[k](k, v) for k, v in data.items() if v is not None}
        for group in GROUPS & set(read):
            read.update(read.pop(group))
        return ReviewConfig(**read)
    except ConfigError as e:
        raise ConfigError(f"{name}: {e}") from e


def with_rule_files(cfg: ReviewConfig, names: Iterable[str], read: Callable[[str], str | None]) -> ReviewConfig:
    """The settings together with the rules in .codereview/rules/."""
    from core.rules_engine import load
    names = list(names)
    try:
        return replace(cfg, rules=load(names, read, cfg.rules)) if names else cfg
    except RuleError as e:
        raise ConfigError(str(e)) from e


def with_packs(cfg: ReviewConfig) -> ReviewConfig:
    """The settings together with the rules of the packs they name. A pack that is not installed on this machine is a note, not an error."""
    if not cfg.packs:
        return cfg
    from marketplace.installer import use
    rules, notes = use(cfg.packs, cfg.rules)
    try:
        return replace(cfg, rules=combine_rules([cfg.rules, rules]), pack_notes=tuple(notes))
    except RuleError as e:
        raise ConfigError(str(e)) from e


def of_folder(cfg: ReviewConfig, root: str) -> ReviewConfig:
    """`with_rule_files` for a working copy."""
    from core.change_source import safe_read
    from core.rules_engine import files_of
    return with_packs(with_rule_files(cfg, files_of(root), lambda n: safe_read(root, n)))


def of_change(cfg: ReviewConfig, cs: Any) -> ReviewConfig:
    """`with_rule_files` for a change: from your working copy, and for commits and pull requests from the base commit."""
    from core.dismissals import in_ci
    return of_folder(cfg, cs.own_copy) if cs.own_copy and not in_ci() else with_packs(with_rule_files(cfg, cs.rule_files, cs.before))


def shown_severities(threshold: str) -> tuple[str, ...]:
    """The severities at or above a threshold; all of them without one."""
    return SEVERITIES[:SEVERITIES.index(threshold) + 1] if threshold else SEVERITIES
