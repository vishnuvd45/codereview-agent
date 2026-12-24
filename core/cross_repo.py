"""What a change in one service breaks in another one.

    cross_repo:
      type: monorepo                      # or multi-repo
      services:
        - {name: api, path: services/api/, depends_on: [shared]}
        - {name: frontend, path: services/frontend/, depends_on: [api, shared]}
        - {name: shared, path: packages/shared/}
        - {name: billing, repo: https://github.com/acme/billing, depends_on: [api]}      # multi-repo: a folder or an address

Only the services that depend on a changed one, directly or through others, are looked at. Dependencies are the ones written down and the ones that
imports show (from the code index). Four checks, all rules without a model:

    response     an endpoint returns a key no longer, and code of another service that requests this endpoint still reads the key
    endpoint     an endpoint is gone and another service still requests it
    shared       a function that other services call was removed or takes other parameters; a changed body is listed, not reported
    column       a migration adds a column that must have a value, and another service still inserts rows without it
    environment  code needs a new environment variable that the settings of a service using it do not name

The index of every service is kept in `.codereview/cross-index/<name>/`. Other repositories are read from the folder given, or fetched into the cache:
that needs the network, and the GitHub App does it only for repositories of the same owner."""
from __future__ import annotations

import ast
import hashlib
import logging
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from core import indexer, repo_index
from core.code_utils import language_of
from core.cross_file import PREFIX, STRING, Changed, Located, _route_regex, new_columns, routes_of, signature
from core.cross_file import _functions as python_functions
from core.cross_file import _tree as python_tree
from core.diff_parser import FileChange
from core.models import Finding

log = logging.getLogger(__name__)
AGENT = "Cross-service"
JS = ("javascript", "typescript")
Read = Callable[[str], str | None]
NAME = re.compile(r"[A-Za-z0-9][\w.-]{0,59}")
MAX_SERVICES = 60


class ServiceError(ValueError):
    """The configuration of the services cannot be used."""


@dataclass(frozen=True)
class Service:
    name: str
    path: str = ""                                 # folder inside this repository
    repo: str = ""                                 # another repository: a folder or an https address
    depends_on: tuple[str, ...] = ()

    def owns(self, file: str) -> bool:
        return not self.repo and (not self.path or file.startswith(self.path))


@dataclass(frozen=True)
class CrossRepo:
    kind: str = "monorepo"
    services: tuple[Service, ...] = ()


def configure(kind: str, services: Sequence[Mapping]) -> CrossRepo:
    """Checks the services: unique names, known dependencies, paths inside the repository."""
    if kind not in ("monorepo", "multi-repo"):
        raise ServiceError(f"type must be monorepo or multi-repo, not {kind!r}")
    if not isinstance(services, list) or len(services) > MAX_SERVICES:
        raise ServiceError(f"services must be a list of at most {MAX_SERVICES} services")
    out: list[Service] = []
    for s in services:
        if not isinstance(s, dict) or not isinstance(s.get("name"), str) or not NAME.fullmatch(s["name"]):
            raise ServiceError("every service needs a name (letters, digits, - _ .)")
        name = s["name"]
        if unknown := sorted(set(s) - {"name", "path", "repo", "depends_on"}):
            raise ServiceError(f"service {name}: unknown {', '.join(map(str, unknown))}")
        path, repo = str(s.get("path") or "").strip().replace("\\", "/").removeprefix("./"), str(s.get("repo") or "").strip()
        if bool(path) == bool(repo) and (repo or kind == "monorepo"):
            raise ServiceError(f"service {name}: needs either path (a folder of this repository) or repo (another repository)")
        if path.startswith("/") or ".." in path.split("/"):
            raise ServiceError(f"service {name}: path must be inside the repository")
        if "://" in repo and not repo.startswith("https://") or re.match(r"[\w-]+@|-", repo):
            raise ServiceError(f"service {name}: repo must be a folder or an https address")
        needs = s.get("depends_on") or []
        if not isinstance(needs, list) or not all(isinstance(x, str) for x in needs):
            raise ServiceError(f"service {name}: depends_on must be a list of names")
        if name.lower() in {o.name.lower() for o in out}:
            raise ServiceError(f"the service {name} is listed twice")
        out.append(Service(name, path.rstrip("/") + "/" if path else "", repo, tuple(needs)))
    names = {s.name for s in out}
    for svc in out:
        if missing := [d for d in svc.depends_on if d not in names]:
            raise ServiceError(f"service {svc.name} depends on {', '.join(missing)}, which is not listed")
    return CrossRepo(kind, tuple(out))


# ---------------- reading the services ----------------

@dataclass
class Loaded:
    """One service with its code."""
    service: Service
    root: str
    index: indexer.CodeIndex
    sources: dict[str, str] = field(default_factory=dict)      # path as it is shown -> text

    def shown(self, path: str) -> str:
        """The path in findings: inside this repository as it is, of another one with the name of the service in front."""
        return f"{self.service.path}{path}" if not self.service.repo else f"{self.service.name}: {path}"


def fetch(address: str, cache_dir: str, token: str = "") -> str:
    """A shallow copy of another repository in the cache, brought up to date."""
    from core.change_source import _auth_env, git
    dest = Path(cache_dir) / "cross" / hashlib.sha256(address.encode()).hexdigest()[:16]
    env = _auth_env(re.sub(r"^https?://|/.*$", "", address), token)
    if not (dest / ".git").exists():
        dest.mkdir(parents=True, exist_ok=True)
        git(str(dest), "init", "-q")
        git(str(dest), "config", "core.symlinks", "false")
    git(str(dest), "fetch", "-q", "--no-tags", "--depth", "1", address, "HEAD", env=env, timeout=600)
    git(str(dest), "checkout", "-q", "--force", "--detach", "FETCH_HEAD", timeout=600)
    return str(dest)


CONFIG_FILES = re.compile(r"(^|/)(docker-compose[^/]*\.ya?ml|compose[^/]*\.ya?ml|Dockerfile[^/]*|\.env\.(example|sample|template|dist)|env\.example|app\.ya?ml|serverless\.ya?ml|values[^/]*\.ya?ml|Procfile|README\.md|"
                          r"settings[^/]*\.toml|fly\.toml|render\.ya?ml|[^/]*(deployment|configmap|secret|env)[^/]*\.ya?ml)$", re.I)


def load(config: CrossRepo, root: str, wanted: Iterable[str], store: str | None = None, reach: Callable[[Service], str] | None = None) -> tuple[dict[str, Loaded], list[str]]:
    """The services with these names. `reach`: the folder of a service in another repository. Returns notes about the ones that cannot be read."""
    from core.change_source import ChangeError
    out: dict[str, Loaded] = {}
    notes = []
    for s in config.services:
        if s.name not in wanted:
            continue
        try:
            folder = reach(s) if s.repo and reach else str(Path(root) / s.path) if not s.repo else ""
        except (ChangeError, OSError, ServiceError) as e:
            notes.append(f"Service {s.name} was not checked: {str(e)[:200]}")
            continue
        if not folder or not Path(folder).is_dir():
            notes.append(f"Service {s.name} was not checked: {s.repo or s.path} is not there")
            continue
        ix = indexer.refresh(folder, Path(store) / s.name if store else None)
        out[s.name] = Loaded(s, folder, ix)
    return out, notes


def sources_of(loaded: Loaded) -> dict[str, str]:
    """The code of a service, read once."""
    from core.change_source import safe_read
    if not loaded.sources:
        for path in indexer._source_files(Path(loaded.root))[0]:
            if (text := safe_read(loaded.root, path)) is not None:
                loaded.sources[path] = text
    return loaded.sources


def imports_between(config: CrossRepo, index: indexer.CodeIndex) -> dict[str, set[str]]:
    """service -> services whose files it imports, in one repository."""
    def owner(path: str) -> str:
        best = max((s for s in config.services if s.path and s.owns(path)), key=lambda s: len(s.path), default=None)
        return best.name if best else ""
    out: dict[str, set[str]] = {}
    for i in index.imports:
        a, b = owner(i["file"]), owner(i["to"]) if i["to"] else ""
        if a and b and a != b:
            out.setdefault(a, set()).add(b)
    return out


def dependents(config: CrossRepo, changed: Iterable[str], also: Mapping[str, set[str]] | None = None) -> dict[str, list[str]]:
    """Services that depend on the changed ones, each with the way there: {"frontend": ["frontend", "api", "shared"]}."""
    needs = {s.name: set(s.depends_on) | (also or {}).get(s.name, set()) for s in config.services}
    changed = set(changed)
    out: dict[str, list[str]] = {}
    level = {name: [name] for name in changed}
    while level:
        following: dict[str, list[str]] = {}
        for name, deps in needs.items():
            hit = next((d for d in sorted(deps) if d in level), None)
            if hit and name not in out and name not in changed:
                out[name] = [name, *level[hit]]
                following[name] = out[name]
        level = following
    return out


def owner_of(config: CrossRepo, path: str) -> str:
    best = max((s for s in config.services if s.owns(path) and s.path), key=lambda s: len(s.path), default=None)
    if best:
        return best.name
    return next((s.name for s in config.services if not s.path and not s.repo), "")


# ---------------- the checks ----------------

def _finding(rule: str, severity: str, line: int, title: str, message: str, evidence: str, quote: str, related: list[str]) -> Finding:
    return Finding(agent=AGENT, line=line, end_line=line, severity=severity, title=title, message=message, evidence=evidence, status="supported", confidence="medium", rule_id=f"crossrepo:{rule}",
                   category="crossfile", quote=quote.strip(), related=related)


def _requests(code: str, route: str) -> list[int]:
    """Lines that request a route, also behind a prefix or a host. Definitions of routes are not requests."""
    regex = _route_regex(route)
    served = set(routes_of(code, "python").values()) | set(routes_of(code, "javascript").values())
    prefixes = {p.rstrip("/") for m in PREFIX.findall(code) for p in m if p}
    out = []
    lines = code.split("\n")
    for m in STRING.finditer(code):
        line = code.count("\n", 0, m.start()) + 1
        if line in served or lines[line - 1].lstrip().startswith(("#", "//", "*")):
            continue
        target = re.sub(r"\$\{[^}]*\}|\{[^}]*\}", "x", re.sub(r"^https?://[^/]+", "", m.group(1)))
        tails = [target, *(target[len(p):] for p in prefixes if target.startswith(p + "/"))]
        tails += [target[i:] for i in [i for i, c in enumerate(target) if c == "/"][1:4]]                  # /api/v1/users for /users
        if any(regex.match(t) for t in tails):
            out.append(line)
    # `${API}/users/${id}`: the address starts with a variable
    for m in re.finditer(r"""[`"']\$?\{[^}]*\}(/[^`"'\s]*)""", code):
        line = code.count("\n", 0, m.start()) + 1
        if regex.match(re.sub(r"\$?\{[^}]*\}", "x", m.group(1))) and line not in out:
            out.append(line)
    return sorted(set(out))


def _reads(code: str, key: str, near: Sequence[int], language: str) -> int:
    """The line that reads a key of an answer: `.key`, `["key"]`, `{ key }` or `.get("key")`, in the function of a request or in the 40 lines after it. 0 when there is none."""
    k = re.escape(key)
    pattern = re.compile(rf"""\.{k}\b(?!\s*\()|\[\s*["']{k}["']\s*\]|\.get\(\s*["']{k}["']|\{{[^}}\n]*\b{k}\b[^}}\n]*\}}\s*=""")
    from core.verify import _functions
    spans = list(_functions(code).values())
    lines = code.split("\n")
    for n in near:
        a, b = next(((a, b) for a, b in spans if a <= n <= b), (n, n))
        for i in range(max(1, a), min(len(lines), max(b, n + 40)) + 1):
            row = lines[i - 1]
            if not row.lstrip().startswith(("#", "//", "*")) and pattern.search(row):
                return i
    return 0


def lost_keys(c: Changed) -> list[tuple[str, str, set[str], set[str]]]:
    """(method, path, keys that are gone, keys that are new) of the endpoints in a changed file."""
    from core import semantic_diff
    from core.indexer import facts_of
    language = language_of(c.change.path)
    old, new = {e["handler"]: e for e in facts_of(c.change.old_path, c.old)["endpoints"]}, {e["handler"]: e for e in facts_of(c.change.path, c.new)["endpoints"]}
    ua, ub = ({u.name: u for u in semantic_diff.units(t, c.change.path) or []} for t in (c.old, c.new))
    out = []
    for handler, e in old.items():
        a, b = ua.get(handler), ub.get(handler)
        if handler not in new or a is None or b is None:
            continue
        ka, kb = (set(semantic_diff._shape(semantic_diff._nodes(u, language), language)) for u in (a, b))
        if ka - kb and kb:                         # an answer that is not written as a literal any more says nothing
            out.append((e["method"], e["path"], ka - kb, kb - ka))
    # fields of a response model (Pydantic)
    if language == "python" and (ta := python_tree(c.old)) and (tb := python_tree(c.new)):
        def fields(tree: ast.Module) -> dict[str, set[str]]:
            return {n.name: {s.target.id for s in n.body if isinstance(s, ast.AnnAssign) and isinstance(s.target, ast.Name)} for n in tree.body if isinstance(n, ast.ClassDef)
                    and any(ast.unparse(b).endswith(("BaseModel", "SQLModel")) for b in n.bases)}
        fa, fb = fields(ta), fields(tb)
        for name in set(fa) & set(fb):
            if fa[name] - fb[name]:
                for m in re.finditer(rf"""@\s*[\w.]+\.(get|post|put|patch|delete)\(\s*["']([^"']+)["'][^\n]*response_model\s*=\s*(?:list|List)?\[?\s*{name}\b""", c.new):
                    out.append((m.group(1).upper(), m.group(2), fa[name] - fb[name], fb[name] - fa[name]))
    return out


ENV = re.compile(r"""os\.environ\[\s*["'](\w+)["']\s*\]|os\.getenv\(\s*["'](\w+)["']\s*\)|os\.environ\.get\(\s*["'](\w+)["']\s*\)|process\.env\.(\w+)(?!\s*(?:\?\?|\|\|))|process\.env\[\s*["'](\w+)["']\s*\](?!\s*(?:\?\?|\|\|))|"""
                 r"""os\.(?:Getenv|LookupEnv)\("(\w+)"\)|System\.getenv\("(\w+)"\)""")
ENV_COMMON = {"PATH", "HOME", "NODE_ENV", "PORT", "DEBUG", "CI", "TZ", "LANG", "USER", "PWD", "HOSTNAME", "TMPDIR", "SHELL"}


def new_variables(c: Changed) -> dict[str, int]:
    """Environment variables without a default that the added lines read and the old file did not."""
    had = {next(x for x in m if x) for m in ENV.findall(c.old)}
    out: dict[str, int] = {}
    for n, row in enumerate(c.new.split("\n"), 1):
        if n in c.change.added:
            for m in ENV.finditer(row):
                name = next(x for x in m.groups() if x)
                if name not in had and name not in ENV_COMMON:
                    out.setdefault(name, n)
    return out


def _config_text(root: str) -> str:
    """The settings files of a service. Of env examples only the names count, and real .env files are never read."""
    text = []
    for p in sorted(Path(root).rglob("*"))[:20000]:
        rel = p.relative_to(root).as_posix()
        if any(x in repo_index.SKIP_DIRS for x in Path(rel).parts) or not CONFIG_FILES.search("/" + rel) or not p.is_file() or p.is_symlink():
            continue
        try:
            if p.stat().st_size < 300_000:
                body = p.read_text(encoding="utf-8", errors="replace")
                text.append("\n".join(re.findall(r"(?m)^\s*(?:export\s+)?(\w+)\s*=", body)) if ".env" in p.name or "env." in p.name else body)
        except OSError:
            continue
    return "\n".join(text)


def _shared_changes(c: Changed) -> tuple[dict[str, str], set[str]]:
    """({function: what changed for its callers}, functions whose body changed). Python and JavaScript/TypeScript."""
    from core import semantic_diff
    language = language_of(c.change.path)
    broken: dict[str, str] = {}
    diff = semantic_diff.analyze(c.change.path, c.old, c.new) if c.new else None
    if language == "python" and (a := python_tree(c.old)) is not None:
        b = python_tree(c.new) if c.new else ast.Module(body=[], type_ignores=[])
        if b is None:
            return {}, set()
        fa, fb = python_functions(a), python_functions(b)
        for name, (fn, cls) in fa.items():
            if cls or name.startswith("_"):
                continue
            if name not in fb:
                broken[name] = "was removed"
            else:
                x, y = signature(fn, False), signature(fb[name][0], False)
                if x and y and x != y:
                    broken[name] = f"is now {name}{y.text()} (was {name}{x.text()})"
    elif language in JS:
        from core.cross_file import js_exports
        old, new = js_exports(c.old), js_exports(c.new) if c.new else set()
        if old is not None and new is not None:
            broken = {n: "is not exported any more" for n in old - new if n != "default"}
        for e in diff.events if diff else ():
            if e.kind == "signature" and "." not in e.where and e.where not in broken and re.search(r"removed|required|another order", e.text):
                broken[e.where] = e.text
    changed = {e.where for e in diff.events if "." not in e.where and e.where != "module level"} - set(broken) if diff else set()
    return broken, changed


def _python_call_fits(code: str, line: int, name: str, new: str) -> bool:
    """Whether a Python call already fits the new signature."""
    tree, target = python_tree(code), python_tree(f"def {new[new.index(name):].split(' (was')[0]}: pass".replace("=...", "=0"))
    if tree is None or target is None:
        return False
    sig = signature(target.body[0], False)  # type: ignore[arg-type]
    return all(not sig.problem(n) for n in ast.walk(tree) if isinstance(n, ast.Call) and n.lineno == line and ast.unparse(n.func).split(".")[-1] == name) if sig else False


def _package_names(path: str, service: Service) -> set[str]:
    """How other services may import a file: by module name, by folder, by the package name in package.json."""
    stem = Path(path).stem
    parts = [p for p in Path(path).parts[:-1]]
    return {x for x in ([stem] if stem not in ("index", "__init__", "main", "utils") else []) + parts[-2:] + [service.name, service.name.replace("-", "_")] if len(x) > 2}


def check(config: CrossRepo, changes: Sequence[FileChange], read: Read, before: Read, services: dict[str, Loaded], ways: Mapping[str, list[str]], already: set[tuple[str, int]]) -> tuple[list[Located], list[str]]:
    """The findings in other services, and sentences for the report. `already`: (path, line) that the checks inside the repository reported."""
    out: list[Located] = []
    told: list[str] = []
    done = [Changed(c, (before(c.old_path) or "") if c.old_path else "", (read(c.path) or "") if c.status != "deleted" else "") for c in changes
            if not c.binary and c.status not in ("mode", "unmerged", "copied")]

    def put(svc: Loaded, path: str, f: Finding) -> None:
        shown = svc.shown(path)
        if (shown, f.line) not in already and not any(x.path == shown and x.finding.line == f.line and x.finding.rule_id == f.rule_id for x in out):
            out.append(Located(shown, f))
    by = {s.name: s for s in config.services}
    for c in done:
        origin = owner_of(config, c.change.path if c.new else c.change.old_path)
        if not origin or indexer.is_test(c.change.path):
            continue
        where = f"{c.change.path if c.new else c.change.old_path}:{min(c.change.touched, default=1)}"
        users = {n: s for n, s in services.items() if n in ways and origin in ways[n] and n != origin}
        language = language_of(c.change.path)
        lost = lost_keys(c) if c.old and c.new else []
        gone = {r for r in routes_of(c.old, language) if r.startswith("/") and len(r) > 2 and r not in routes_of(c.new, language)} if c.old else set()
        broken, changed = _shared_changes(c) if c.old else ({}, set())
        columns = _needed_columns(c)
        names = _package_names(c.change.path, by[origin])
        used_by: dict[str, set[str]] = {}
        for name, svc in users.items():
            for path, code in sources_of(svc).items():
                lines = code.split("\n")
                lang = language_of(path)
                for method, route, keys, new in lost:
                    if asked := _requests(code, route):
                        for key in sorted(keys):
                            if n := _reads(code, key, asked, lang):
                                hint = f" It has {', '.join(f'`{x}`' for x in sorted(new))} instead." if new else ""
                                put(svc, path, _finding("response", "high", n, f"`{key}` is not in the answer of {method} {route} any more",
                                                        f"The service {name} requests {route} (line {asked[0]}) and reads `{key}`, which {origin} does not return after this change.{hint}",
                                                        f"{origin} returned the key before the change, and this line still reads it", lines[n - 1], [where]))
                for route in gone:
                    for n in _requests(code, route)[:3]:
                        put(svc, path, _finding("endpoint", "high", n, f"{origin} does not answer `{route}` any more", f"The service {name} still requests it, and {origin} removed or renamed it in {where}.",
                                                "the route was served before the change", lines[n - 1], [where]))
                near = bool(re.search(r"(?m)^\s*(?:from|import)\b.*\b(?:%s)\b|(?:from|require\()\s*[\"'][^\"']*\b(?:%s)\b" % (("|".join(map(re.escape, names)),) * 2), code)) if names else False
                for fn, what in broken.items():
                    if not near or not re.search(rf"(?s)import[^;]*?\b{re.escape(fn)}\b|\.{re.escape(fn)}\(", code):
                        continue
                    for n, row in enumerate(lines, 1):
                        if re.search(rf"(?<![\w.]){re.escape(fn)}\(|\b\w+\.{re.escape(fn)}\(", row) and not re.match(r"\s*(?:def|function|class|async def|#|//|\*)", row):
                            if lang == "python" and what.startswith("is now") and _python_call_fits(code, n, fn, what):
                                continue
                            put(svc, path, _finding("shared", "high" if "removed" in what or "not exported" in what else "medium", n, f"`{fn}` of {origin} {what.split(' (was')[0]}",
                                                    f"The service {name} calls it here. In {origin}, `{fn}` {what}.", f"{fn} changed in {where}", row, [where]))
                            break
                if near:
                    for fn in changed:
                        if re.search(rf"(?<![\w.]){re.escape(fn)}\(|\.{re.escape(fn)}\(", code):
                            used_by.setdefault(fn, set()).add(name)
                for table, column, line in columns:
                    for m in re.finditer(rf"(?is)insert\s+into\s+[\"`\[]?(?:\w+\.)?{re.escape(table)}[\"`\]]?\s*\(([^)]*)\)", code):
                        if not re.search(rf"\b{re.escape(column)}\b", m.group(1)):
                            n = code.count("\n", 0, m.start()) + 1
                            put(svc, path, _finding("column", "high", n, f"This INSERT lacks the new column `{column}`", f"{c.change.path} adds `{column}` to `{table}` without a default and it may not be empty, so the "
                                                    f"INSERT of the service {name} fails after the migration.", f"NOT NULL without a default in {c.change.path}:{line}", lines[n - 1], [f"{c.change.path}:{line}"]))
        for fn, who in sorted(used_by.items()):
            told.append(f"The logic of `{fn}` in {origin} changed; it is used by {', '.join(sorted(who))}")
        needs = new_variables(c) if c.new else {}
        for variable, line in needs.items():
            for name in [origin, *sorted(users)]:
                svc = services.get(name)
                if svc is None or name != origin and not (origin in ways.get(name, []) and _imports_from(svc, names)):
                    continue
                text = _config_text(svc.root)
                if text and variable not in text:
                    shown = c.change.path
                    if (shown, line) in already:
                        continue
                    f = _finding("environment", "medium", line, f"`{variable}` is not in the settings of {name}", f"This change needs the environment variable `{variable}`. The settings files of {name} "
                                 "(compose, deployment, env example or README) do not name it, so the service starts without it.", f"new and without a default in {shown}", c.new.split("\n")[line - 1], [])
                    if not any(x.path == shown and x.finding.title == f.title for x in out):
                        out.append(Located(shown, f))
    return out[:60], told


def _imports_from(svc: Loaded, names: set[str]) -> bool:
    pattern = re.compile(r"\b(?:%s)\b" % "|".join(map(re.escape, names))) if names else None
    return bool(pattern and any(pattern.search(i["module"]) for i in svc.index.imports))


def _needed_columns(c: Changed) -> list[tuple[str, str, int]]:
    """New columns that must have a value and have no default."""
    if not c.new or not re.search(r"(?i)migrat|alembic|versions/|\.sql$", c.change.path):
        return []
    lines = c.new.split("\n")
    out = []
    for table, column, line in new_columns(c):
        text = " ".join(lines[line - 1:line + 3])
        text = text[text.find(column):].split(";")[0]
        if re.search(r"(?i)nullable\s*=\s*False|not\s+null", text) and not re.search(r"(?i)default", text):
            out.append((table, column, line))
    return out


def review(config: CrossRepo, root: str, changes: Sequence[FileChange], read: Read, before: Read, already: set[tuple[str, int]], store: str | None = None,
           reach: Callable[[Service], str] | None = None) -> tuple[list[Located], list[str]]:
    """Everything for one change: which services are affected, and what breaks there."""
    touched = {o for c in changes if (o := owner_of(config, c.path if c.status != "deleted" else c.old_path))}
    if not touched:
        return [], []
    derived = imports_between(config, indexer.refresh(root, None)) if any(s.path for s in config.services) else {}
    ways = dependents(config, touched, derived)
    if not ways:
        return [], [f"Changed service: {', '.join(sorted(touched))}. No other service depends on it."]
    services, notes = load(config, root, {*ways, *touched}, store, reach)
    found, told = check(config, changes, read, before, services, {**ways, **{t: [t] for t in touched}}, already)
    return found, [f"Changed: {', '.join(sorted(touched))}. Also checked: {', '.join(' → '.join(w) for w in ways.values())}", *told, *notes]


def local_reach(home: str) -> Callable[[Service], str]:
    """For a review on your own machine: a folder is taken as it is, an address is fetched with your git settings."""
    def reach(s: Service) -> str:
        if "://" in s.repo:
            from app.config import get_settings
            return fetch(s.repo, get_settings().cache_dir)
        return str((Path(home) / s.repo).resolve())
    return reach
