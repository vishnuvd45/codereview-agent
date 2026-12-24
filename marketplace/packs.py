"""What a pack is, and reading one. A pack is refused as a whole when anything in it is not what a pack may hold."""
from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath
from typing import Any

from core.rules_engine import Rule, RuleError, make, parse_file

MANIFEST = "codereview-pack.yml"
NAME = re.compile(r"[a-z0-9][a-z0-9-]{1,49}")
VERSION = re.compile(r"\d{1,4}\.\d{1,4}\.\d{1,4}")
KNOWN = {"name", "version", "description", "author", "license", "compatibility", "tags", "homepage"}
MAX_FILES, MAX_FILE, MAX_TOTAL = 100, 200_000, 1_000_000
PLAIN = {"README.md", "LICENSE", "LICENSE.md", "LICENSE.txt", "CHANGELOG.md", ".gitignore"}
CURRENT = (2, 0)                                       # what `compatibility` is compared with


class PackError(ValueError):
    """The pack is not used; the message says why."""


@dataclass
class Pack:
    name: str
    version: str
    description: str
    author: str = ""
    license: str = ""
    tags: list[str] = field(default_factory=list)
    rules: list[Rule] = field(default_factory=list)    # of rules/ and agents/
    agents: list[str] = field(default_factory=list)
    templates: dict[str, str] = field(default_factory=dict)    # name -> text
    files: dict[str, str] = field(default_factory=dict)        # everything, for the installation
    sha256: str = ""


def _yaml(text: str, where: str) -> Any:
    import yaml
    try:
        return yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise PackError(f"{where} is not valid YAML") from e


def _allowed(path: str) -> bool:
    p = PurePosixPath(path)
    if len(p.parts) == 1:
        return path == MANIFEST or path in PLAIN
    return len(p.parts) == 2 and (p.parts[0] in ("rules", "agents") and p.suffix in (".yml", ".yaml") or p.parts[0] == "templates" and p.suffix in (".md", ".html"))


def read_folder(folder: str | Path) -> dict[str, str]:
    """The files of a pack. Links, other kinds of files and too much of anything are refused, not skipped."""
    root, out, total = Path(folder), {}, 0
    if not (root / MANIFEST).is_file():
        raise PackError(f"not a pack: {MANIFEST} is missing")
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root).as_posix()
        if rel == ".git" or rel.startswith(".git/"):
            continue
        if p.is_symlink():
            raise PackError(f"{rel} is a link")
        if p.is_dir():
            continue
        if not _allowed(rel):
            raise PackError(f"{rel} does not belong in a pack: only {MANIFEST}, rules/*.yml, agents/*.yml, templates/*.md and *.html, a README and a LICENSE")
        size = p.stat().st_size
        total += size
        if size > MAX_FILE or total > MAX_TOTAL or len(out) >= MAX_FILES:
            raise PackError(f"the pack is too large ({rel})")
        try:
            out[rel] = p.read_text(encoding="utf-8").replace("\r\n", "\n")
        except UnicodeDecodeError as e:
            raise PackError(f"{rel} is not text") from e
    return out


def digest(files: Mapping[str, str]) -> str:
    """One number for the whole content."""
    h = hashlib.sha256()
    for name in sorted(files):
        h.update(f"{name}\0{len(files[name].encode())}\0".encode() + files[name].encode())
    return h.hexdigest()


def _compatible(text: str) -> bool:
    if not (m := re.fullmatch(r"\s*>=\s*(\d+)(?:\.(\d+))?(?:\.\d+)?\s*", text)):
        raise PackError(f"compatibility looks like \">=2.0\", not {text!r}")
    return (int(m[1]), int(m[2] or 0)) <= CURRENT


def _agent(data: Any, where: str) -> list[Rule]:
    """An agent: instructions as checks in words. The project-rules agent evaluates them: it has to quote a line, and its word alone never blocks."""
    if not isinstance(data, dict) or not isinstance(data.get("checks"), list) or not data["checks"]:
        raise PackError(f"{where}: an agent needs id, description and a list of checks")
    if unknown := sorted(set(data) - {"id", "description", "scope", "exclude", "category", "languages", "checks"}):
        raise PackError(f"{where}: unknown {', '.join(map(str, unknown))}")
    if not isinstance(data.get("id"), str) or not isinstance(data.get("description"), str):
        raise PackError(f"{where}: an agent needs an id and a description")
    shared = {k: data[k] for k in ("scope", "exclude", "category", "languages") if k in data}
    out = [make({**shared, **c} if isinstance(c, dict) else c, where) for c in data["checks"]]
    if wrong := [r.id for r in out if r.kind != "words"]:
        raise PackError(f"{where}: the checks of an agent are in words; patterns and limits belong in rules/ ({', '.join(wrong)})")
    return out


def load(files: Mapping[str, str]) -> Pack:
    """A pack from its files. Raises PackError."""
    data = _yaml(files.get(MANIFEST, ""), MANIFEST)
    if not isinstance(data, dict):
        raise PackError(f"{MANIFEST} needs name, version and description")
    if unknown := sorted(str(k) for k in data if k not in KNOWN):
        raise PackError(f"{MANIFEST}: unknown {', '.join(unknown)} (known: {', '.join(sorted(KNOWN))})")

    def text(key: str, limit: int, needed: bool = False) -> str:
        v = data.get(key, "")
        if not isinstance(v, str) or len(v) > limit or needed and not v.strip() or any(ord(c) < 32 for c in v):
            raise PackError(f"{MANIFEST}: {key} must be a line of at most {limit} characters")
        return v.strip()
    name, version = text("name", 50, True), str(data.get("version", ""))
    if not NAME.fullmatch(name):
        raise PackError(f"{MANIFEST}: a name has 2 to 50 small letters, digits and hyphens")
    if not VERSION.fullmatch(version):
        raise PackError(f"{MANIFEST}: a version looks like 1.0.0")
    if not _compatible(text("compatibility", 20) or ">=2.0"):
        raise PackError(f"{name} needs a newer CodeReview Agent ({data['compatibility']})")
    tags = data.get("tags") or []
    if not isinstance(tags, list) or len(tags) > 20 or not all(isinstance(t, str) and re.fullmatch(r"[\w-]{1,30}", t) for t in tags):
        raise PackError(f"{MANIFEST}: tags are words")
    pack = Pack(name, version, text("description", 300, True), text("author", 100), text("license", 50), tags, files=dict(files), sha256=digest(files))
    try:
        for path, content in sorted(files.items()):
            where = f"{name}/{path}"
            if path.startswith("rules/"):
                pack.rules += parse_file(content, where)
            elif path.startswith("agents/"):
                found = _agent(_yaml(content, where), where)
                pack.agents.append(PurePosixPath(path).stem)
                pack.rules += found
            elif path.startswith("templates/"):
                check_template(content, where)
                pack.templates[PurePosixPath(path).name] = content
    except RuleError as e:
        raise PackError(str(e)) from e
    ids = [r.id.lower() for r in pack.rules]
    if twice := sorted({i for i in ids if ids.count(i) > 1}):
        raise PackError(f"{name}: the rule id {twice[0]} is used twice")
    if not pack.rules and not pack.templates:
        raise PackError(f"{name} is empty")
    # A claim of a model must not block somebody's merge because a pack says so; only the project itself can decide that.
    pack.rules = [replace(r, enforce=False, source=f"pack {name}") for r in pack.rules]
    return pack


# ---------------- templates ----------------

def _environment(html: bool) -> Any:
    """Jinja without a way to Python: attributes that lead out of the data are refused, and nothing can be loaded or included."""
    from jinja2 import StrictUndefined
    from jinja2.sandbox import ImmutableSandboxedEnvironment
    return ImmutableSandboxedEnvironment(autoescape=html, undefined=StrictUndefined, trim_blocks=False)


def check_template(text: str, where: str) -> None:
    from jinja2 import TemplateSyntaxError, nodes
    try:
        tree = _environment(where.endswith(".html")).parse(text)
    except TemplateSyntaxError as e:
        raise PackError(f"{where}: line {e.lineno}: {e.message}") from e
    if next(tree.find_all((nodes.Include, nodes.Import, nodes.FromImport, nodes.Extends)), None):
        raise PackError(f"{where}: a template cannot load other files")
    if where.endswith(".html") and re.search(r"(?i)<script|\son\w+\s*=|javascript:|<iframe|<object|<embed", text):
        raise PackError(f"{where}: a template has no scripts")


def render(pack: Pack, name: str, findings: list[dict], files: list[str]) -> str:
    """A report. `findings`: plain data, texts of the reviewed code included; in HTML they are escaped."""
    from jinja2 import TemplateError
    try:
        return _environment(name.endswith(".html")).from_string(pack.templates[name]).render(findings=findings, files=files)
    except (TemplateError, TypeError, OverflowError) as e:
        raise PackError(f"the template {name} of {pack.name} does not work: {type(e).__name__}: {str(e)[:200]}") from e
