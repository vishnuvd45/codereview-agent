"""The team's own review rules: `custom_rules` in .codereview.yml, and every .yml file in .codereview/rules/.

    custom_rules:
      - id: no-raw-sql                                    # needed: letters, digits, - _ .
        description: All database queries must use the ORM
        pattern: 'execute\\(.*(SELECT|INSERT|UPDATE|DELETE)'     # a regular expression, or `check`
        severity: high                                    # critical | high | medium (default) | low | info
        category: security                                # a word of your choice
        scope: "api/**/*.py"                              # optional: only these files (a list works too)
        exclude: ["tests/", "scripts/"]                   # optional
        fix: Use session.query(...)                       # optional: what to do instead
      - id: max-function-length
        description: Functions should not exceed 50 lines
        check: function_length <= 50                      # also: parameters, complexity, file_length, class_length
      - id: require-error-handling
        description: Endpoints answer errors properly
        check: every function decorated with @app.route has a try/except block      # in words: a model decides
        enforce: false                                    # true: a violation found by the model may block a merge

Three kinds. `pattern` and measured checks are deterministic: no model, and a violation is a fact, so it can block a merge. A check in words is
evaluated by a model, which has to quote the line that breaks it; without a quote that is really in the file the claim is dropped. It is shown as
not proven and does not block, unless the rule says `enforce: true`. A plain text in the list is what it always was: a hint for the agents.

Patterns look at code, not at comments and docstrings (`include_comments: true` changes that). Rules are checked when they are loaded: a mistake is an
error with the rule's name, not a rule that silently does nothing. Patterns that could take for ever (nested repeats) are refused.
"""
from __future__ import annotations

import ast
import io
import re
import tokenize
import warnings
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from core.code_utils import language_of
from core.gate import SEVERITIES
from core.ignore import IgnoreRules
from core.models import Finding

FOLDER = ".codereview/rules"
AGENT, MODEL_AGENT = "Quality: project rules", "Project rules"
MAX_RULES, MAX_PATTERN, MAX_HITS, MAX_LINE = 200, 500, 10, 2000
ID = re.compile(r"[A-Za-z0-9][\w.-]{1,59}")
MEASURE = re.compile(r"^\s*(function_length|class_length|file_length|parameters|complexity)\s*(<=|<)\s*(\d{1,6})\s*$")
KEYS = {"id", "description", "pattern", "check", "severity", "category", "scope", "exclude", "fix", "enforce", "include_comments", "languages"}
LANGUAGES = {"python", "javascript", "typescript", "java", "go", "c", "cpp", "csharp", "php", "ruby", "rust", "kotlin", "shell"}


class RuleError(ValueError):
    """A rule that cannot be used. The message names the rule and the file."""


@dataclass(frozen=True)
class Rule:
    id: str
    description: str
    severity: str = "medium"
    category: str = "project"
    pattern: str = ""
    check: str = ""
    scope: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()
    fix: str = ""
    enforce: bool = False
    include_comments: bool = False
    languages: tuple[str, ...] = ()
    source: str = ""

    @property
    def kind(self) -> str:
        """pattern | measure | words"""
        return "pattern" if self.pattern else "measure" if MEASURE.match(self.check) else "words"

    def applies(self, path: str) -> bool:
        """Whether a file is in the scope of the rule."""
        def hit(patterns: tuple[str, ...]) -> bool:
            return bool(IgnoreRules("", patterns, defaults=False).match(path))
        return (not self.scope or hit(self.scope)) and not (self.exclude and hit(self.exclude)) and (not self.languages or language_of(path) in self.languages)


# ---------------- loading ----------------

def _nested_repeat(pattern: str) -> bool:
    """A repeat without an upper limit inside another one, as in (a+)+ : such a pattern can need minutes for one line."""
    try:
        from re import _parser as sre  # Python 3.11+
    except ImportError:  # pragma: no cover
        import sre_parse as sre  # type: ignore[no-redef]

    def walk(items: Any, inside: bool) -> bool:
        for op, arg in items:
            name = str(op)
            if name in ("MAX_REPEAT", "MIN_REPEAT", "POSSESSIVE_REPEAT"):
                low, high, sub = arg
                endless = high >= 100
                # one fixed item such as \s* inside a group that starts with something else is harmless only outside of a repeat
                if endless and inside or walk(sub, inside or endless):
                    return True
            elif name == "SUBPATTERN":
                if walk(arg[-1], inside):
                    return True
            elif name == "BRANCH":
                if any(walk(x, inside) for x in arg[1]):
                    return True
            elif name in ("ASSERT", "ASSERT_NOT"):
                if walk(arg[1], inside):
                    return True
            elif name == "GROUPREF_EXISTS" and any(walk(x, inside) for x in arg[1:] if x):
                return True
        return False
    return walk(sre.parse(pattern), False)


def _texts(where: str, key: str, value: Any) -> tuple[str, ...]:
    rows = [value] if isinstance(value, str) else value
    if not isinstance(rows, list) or not rows or len(rows) > 50 or not all(isinstance(x, str) and 0 < len(x.strip()) <= 200 for x in rows):
        raise RuleError(f"{where}: {key} must be a text or a list of texts")
    return tuple(x.strip() for x in rows)


def make(data: Any, source: str = "") -> Rule:
    """One rule from its YAML form. Raises RuleError with the reason."""
    if not isinstance(data, dict):
        raise RuleError(f"{source}: a rule needs settings such as id, description and pattern")
    name = data.get("id")
    where = f"{source}: rule {name}" if source else f"rule {name}"
    if not isinstance(name, str) or not ID.fullmatch(name):
        raise RuleError(f"{source}: every rule needs an id of 2 to 60 letters, digits, - _ or . (got {name!r})")
    if unknown := sorted(str(k) for k in data if k not in KEYS):
        raise RuleError(f"{where}: unknown {', '.join(unknown)} (known: {', '.join(sorted(KEYS))})")

    def text(key: str, limit: int, needed: bool = False) -> str:
        v = data.get(key, "")
        if v in ("", None) and not needed:
            return ""
        if not isinstance(v, str) or not v.strip() or len(v) > limit:
            raise RuleError(f"{where}: {key} must be a text of at most {limit} characters")
        return v if key == "pattern" else " ".join(v.split())
    pattern, check = text("pattern", MAX_PATTERN), text("check", 500)
    if bool(pattern) == bool(check):
        raise RuleError(f"{where}: needs either pattern (a regular expression) or check (a limit, or a rule in words)")
    if pattern:
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                re.compile(pattern)
        except re.error as e:
            hint = " A bracket that is meant as a character needs a backslash: \\(" if re.search(r"parenthes|subpattern", str(e)) else ""
            raise RuleError(f"{where}: the pattern is not a valid regular expression: {e}.{hint}") from e
        if re.search(pattern, ""):
            raise RuleError(f"{where}: the pattern matches the empty text, so it would report every line")
        if _nested_repeat(pattern):
            raise RuleError(f"{where}: the pattern has a repeat inside a repeat, which can take minutes on one line. Write it without, for example [^)]* instead of (.*)*")
    severity = str(data.get("severity", "medium")).lower()
    if severity not in SEVERITIES:
        raise RuleError(f"{where}: severity must be one of {', '.join(SEVERITIES)}, not {data.get('severity')!r}")
    category = str(data.get("category", "project")).strip().lower()
    if not re.fullmatch(r"[a-z][a-z0-9 _-]{1,39}", category):
        raise RuleError(f"{where}: category must be a word")
    for key in ("enforce", "include_comments"):
        if not isinstance(data.get(key, False), bool):
            raise RuleError(f"{where}: {key} must be true or false")
    languages = tuple(x.lower() for x in _texts(where, "languages", data["languages"])) if data.get("languages") else ()
    if wrong := [x for x in languages if x not in LANGUAGES]:
        raise RuleError(f"{where}: unknown language {', '.join(wrong)}")
    return Rule(name, text("description", 300, True), severity, category, pattern, check,
                _texts(where, "scope", data["scope"]) if data.get("scope") else (), _texts(where, "exclude", data["exclude"]) if data.get("exclude") else (),
                text("fix", 500), data.get("enforce", False), data.get("include_comments", False), languages, source)


def combine(groups: Iterable[Sequence[Rule]]) -> tuple[Rule, ...]:
    """All rules together. The same id twice is an error: nobody could tell which one was meant."""
    out: dict[str, Rule] = {}
    for rules in groups:
        for r in rules:
            if (first := out.get(r.id.lower())) is not None:
                raise RuleError(f"the rule id {r.id} is used twice, in {first.source or '.codereview.yml'} and in {r.source or '.codereview.yml'}")
            out[r.id.lower()] = r
    if len(out) > MAX_RULES:
        raise RuleError(f"at most {MAX_RULES} rules, found {len(out)}")
    return tuple(out.values())


def parse_file(text: str, source: str) -> tuple[Rule, ...]:
    """The rules of one file in .codereview/rules/: a list of rules, `custom_rules: [...]`, `rules: [...]`, or a single rule."""
    import yaml
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as e:
        mark = getattr(e, "problem_mark", None)
        raise RuleError(f"{source} is not valid YAML" + (f" (line {mark.line + 1})" if mark else "")) from e
    if data is None:
        return ()
    if isinstance(data, dict):
        data = data.get("custom_rules", data.get("rules", [data]))
    if not isinstance(data, list):
        raise RuleError(f"{source} must hold a list of rules")
    return combine([[make(x, source) for x in data]])


def load(names: Iterable[str], read: Callable[[str], str | None], own: Sequence[Rule] = ()) -> tuple[Rule, ...]:
    """The rules of .codereview.yml (`own`) and of the rule files `names`, read with `read`."""
    return combine([own, *(parse_file(read(n) or "", n) for n in sorted(names) if n.endswith((".yml", ".yaml")))])


def files_of(root: str) -> list[str]:
    """The rule files of a working copy."""
    base = Path(root)
    return sorted(p.relative_to(base).as_posix() for p in (base / FOLDER).glob("*.y*ml") if p.is_file() and not p.is_symlink())


# ---------------- deterministic rules ----------------

def _blank(text: str) -> str:
    return re.sub(r"[^\n]", " ", text)


def without_comments(code: str, language: str) -> str:
    """The code with comments and docstrings replaced by spaces, so that lines and columns stay."""
    if language == "python":
        lines = code.split("\n")
        spans: list[tuple[int, int, int, int]] = []
        try:
            spans += [(*t.start, *t.end) for t in tokenize.generate_tokens(io.StringIO(code).readline) if t.type == tokenize.COMMENT]
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                tree = ast.parse(code)
            for n in ast.walk(tree):
                body = getattr(n, "body", None)
                if isinstance(n, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and body and isinstance(body[0], ast.Expr) \
                        and isinstance(body[0].value, ast.Constant) and isinstance(body[0].value.value, str):
                    s = body[0]
                    a, b = lines[s.lineno - 1].encode()[:s.col_offset].decode(), lines[(s.end_lineno or s.lineno) - 1].encode()[:s.end_col_offset].decode()
                    spans.append((s.lineno, len(a), s.end_lineno or s.lineno, len(b)))
        except (SyntaxError, tokenize.TokenError, IndentationError, ValueError, RecursionError):
            pass
        for a, i, b, j in spans:
            for n in range(a, b + 1):
                row = lines[n - 1]
                start, end = i if n == a else 0, j if n == b else len(row)
                lines[n - 1] = row[:start] + " " * (end - start) + row[end:]
        return "\n".join(lines)
    if language in ("ruby", "shell"):
        return re.sub(r"(?m)(^|\s)#(?![!{]).*$", lambda m: _blank(m.group()), code)
    # one pass that knows strings, so that "http://..." is not a comment
    token = re.compile(r"""//[^\n]*|/\*.*?(?:\*/|\Z)|"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'|`(?:\\.|[^`\\])*`""", re.S)
    return token.sub(lambda m: _blank(m.group()) if m.group()[:2] in ("//", "/*") else m.group(), code)


def _finding(rule: Rule, line: int, end: int, message: str, evidence: str, quote: str = "", *, model: bool = False, idea: str = "") -> Finding:
    return Finding(agent=MODEL_AGENT if model else AGENT, line=line, end_line=max(line, end), severity=rule.severity, title=f"{rule.description.rstrip('.')} ({rule.id})", message=message,
                   evidence=evidence, idea=idea or rule.fix, status=("supported" if rule.enforce else "unverified") if model else "confirmed", rule_id=f"custom:{rule.id}",
                   category=rule.category, confidence="high" if not model else "medium" if rule.enforce else "low", quote=quote.strip())


def _pattern(rule: Rule, code: str, bare: str) -> list[Finding]:
    text = code if rule.include_comments else bare
    lines = code.split("\n")
    regex = re.compile(rule.pattern)
    hits: list[tuple[int, int, str]] = []
    if "\\n" in rule.pattern or "(?s" in rule.pattern:
        hits = [(text.count("\n", 0, m.start()) + 1, text.count("\n", 0, max(m.start(), m.end() - 1)) + 1, m.group()) for m in regex.finditer(text)]
    else:
        for n, row in enumerate(text.split("\n"), 1):
            if m := regex.search(row[:MAX_LINE]):
                hits.append((n, n, m.group()))
    found = []
    for n, end, what in hits[:MAX_HITS]:
        shown = " ".join(what.split())[:120]
        more = f" {len(hits) - MAX_HITS} more line(s) break this rule: {', '.join(str(h[0]) for h in hits[MAX_HITS:MAX_HITS + 10])}{' ...' if len(hits) > MAX_HITS + 10 else ''}." \
            if n == hits[min(len(hits), MAX_HITS) - 1][0] and len(hits) > MAX_HITS else ""
        found.append(_finding(rule, n, end, f"`{shown}` breaks a rule of this project: {rule.description}{'' if rule.description.endswith('.') else '.'}{more}",
                              f"matched by the pattern of {rule.id}", lines[n - 1]))
    return found


def _measured(rule: Rule, path: str, code: str) -> list[Finding]:
    m = MEASURE.match(rule.check)
    if m is None:
        return []
    what, sign, limit = m.group(1), m.group(2), int(m.group(3)) - (m.group(2) == "<")
    lines = code.rstrip("\n").split("\n")
    rows: list[tuple[str, int, int, int]] = []                              # name, line, end, value
    if what == "file_length":
        rows = [(path, 1, 1, len(lines))]
    elif what == "complexity":
        try:
            from radon.complexity import cc_visit
            rows = [(b.fullname, b.lineno, b.endline, b.complexity) for b in cc_visit(code) if b.letter in ("F", "M")] if language_of(path) == "python" else []
        except (ImportError, SyntaxError, ValueError, RecursionError):
            rows = []
    elif what == "class_length":
        from core.repo_index import parse_file as symbols
        rows = [(s.name, s.start, s.end, s.end - s.start + 1) for s in symbols(path, code).symbols if s.kind == "class"]
    else:
        from core.indexer import facts_of
        for f in facts_of(path, code)["functions"]:
            n = len([p for p in f["params"] if p["name"] not in ("self", "cls")]) if what == "parameters" else f["end"] - f["line"] + 1
            rows.append((f["name"], f["line"], f["end"], n))
    unit = {"parameters": "parameters", "complexity": "as its complexity"}.get(what, "lines")
    return [_finding(rule, line, line, f"`{name}` has {n} {unit}; the limit of this project is {limit}.", f"measured: {what} = {n}, rule: {what} {sign} {m.group(3)}", lines[line - 1])
            for name, line, _end, n in rows if n > limit]


def check(path: str, code: str, rules: Sequence[Rule]) -> list[Finding]:
    """Violations of patterns and limits. Rules in words are left to `ask`."""
    mine = [r for r in rules if r.applies(path) and r.kind != "words"]
    if not mine:
        return []
    bare = without_comments(code, language_of(path))
    out = [f for r in mine for f in (_pattern(r, code, bare) if r.kind == "pattern" else _measured(r, path, code))]
    return sorted(out, key=lambda f: (SEVERITIES.index(f.severity), f.line))


def in_words(path: str, rules: Sequence[Rule]) -> list[Rule]:
    """The rules a model has to decide for this file."""
    return [r for r in rules if r.kind == "words" and r.applies(path)]


def describe(rules: Sequence[Rule]) -> str:
    """The table of `cli.py --rules`."""
    if not rules:
        return "No rules with an id. Put them into custom_rules of .codereview.yml or into .codereview/rules/*.yml."
    kinds = {"pattern": "pattern", "measure": "limit", "words": "in words (a model decides" }
    width = max(len(r.id) for r in rules)
    return "\n".join(f"{r.id:<{width}}  {r.severity:<8} {kinds[r.kind] + (', can block)' if r.enforce else ', never blocks)') if r.kind == 'words' else kinds[r.kind]}: "
                     f"{r.pattern or r.check}" + (f"  [{', '.join(r.scope)}]" if r.scope else "") for r in rules)
