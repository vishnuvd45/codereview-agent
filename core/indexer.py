"""The codebase index: what a repository defines, who calls what, and which tests reach it.

Built on core/repo_index.py (symbols, imports, calls of one file) and kept as readable JSON:

    .codereview/index/functions.json   file, line, params, return type of every function and method
    .codereview/index/calls.json       caller -> callee ("path::name")
    .codereview/index/imports.json     what every file imports, and which file of the repository that is
    .codereview/index/models.json      database models: table, columns, relations
    .codereview/index/endpoints.json   HTTP method, path and handler
    .codereview/index/tests.json       function -> the tests that call it
    .codereview/index/manifest.json    size, time and hash of every file, so that only changed files are read again

It is static: names are matched, nothing is run. A call on an object whose type is unknown (`x.save()`) is only linked when one
class in the repository has that method, and is marked as "possible". Python is read with ast; JavaScript/TypeScript, Go and
Java with tree-sitter when it is installed, else with patterns. Files that may hold secrets are never read.

During the review of a change it answers: who calls a changed function, which new functions no test calls, which HTTP endpoints
changed for their clients, and which functions nothing uses any more.
"""
from __future__ import annotations

import ast
import hashlib
import json
import logging
import os
import re
import warnings
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from core import cache, repo_index
from core.code_utils import language_of
from core.cross_file import Changed, Located, Read, _finding, _first_touched
from core.diff_parser import FileChange
from core.repo_index import FileIndex, RepoIndex, Symbol

log = logging.getLogger(__name__)
VERSION = "code-index-v1"
FOLDER = ".codereview"
LARGE = 1000                                       # from here on only src/ and lib/ are indexed
HARD_LIMIT = 6000
FILES = ("functions", "calls", "imports", "models", "endpoints", "tests")
JS = ("javascript", "typescript")
TEST_PATH = re.compile(r"(^|/)(tests?|__tests__|specs?)/|(^|/)(test_[^/]*|conftest)\.py$|_test\.(py|go)$|[._](test|spec)\.[jt]sx?$|(Test|Tests|IT)\.java$")
COMMON = {"get", "set", "add", "run", "save", "update", "delete", "remove", "close", "open", "read", "write", "start", "stop", "send",
          "create", "find", "list", "items", "keys", "values", "append", "pop", "execute", "commit", "load", "parse", "format", "join",
          "split", "strip", "filter", "map", "then", "push", "test", "match", "search", "sort", "copy", "clear", "handle", "process"}


def is_test(path: str) -> bool:
    return bool(TEST_PATH.search(path.replace("\\", "/")))


# ---------------- facts of one file ----------------

def _params(args: ast.arguments) -> list[dict]:
    pos = [*args.posonlyargs, *args.args]
    first_default = len(pos) - len(args.defaults)
    out = [{"name": a.arg, "type": ast.unparse(a.annotation) if a.annotation else "", "required": i < first_default}
           for i, a in enumerate(pos)]
    if args.vararg:
        out.append({"name": "*" + args.vararg.arg, "type": "", "required": False})
    out += [{"name": a.arg, "type": ast.unparse(a.annotation) if a.annotation else "", "required": d is None}
            for a, d in zip(args.kwonlyargs, args.kw_defaults, strict=True)]
    if args.kwarg:
        out.append({"name": "**" + args.kwarg.arg, "type": "", "required": False})
    return out


HTTP = ("get", "post", "put", "patch", "delete", "head", "options")


def _python_endpoints(fn: ast.FunctionDef | ast.AsyncFunctionDef, prefixes: dict[str, str]) -> list[dict]:
    """FastAPI, Starlette and Flask decorators."""
    out = []
    for d in fn.decorator_list:
        if not (isinstance(d, ast.Call) and isinstance(d.func, ast.Attribute)):
            continue
        verb = d.func.attr
        if verb not in (*HTTP, "route", "api_route", "websocket"):
            continue
        first = d.args[0] if d.args else next((k.value for k in d.keywords if k.arg in ("path", "rule")), None)
        if not (isinstance(first, ast.Constant) and isinstance(first.value, str)):
            continue
        methods = [verb.upper()]
        if verb in ("route", "api_route"):
            given = next((k.value for k in d.keywords if k.arg == "methods"), None)
            methods = sorted({str(e.value).upper() for e in given.elts if isinstance(e, ast.Constant)}) if isinstance(given, (ast.List, ast.Tuple, ast.Set)) else ["GET"]
        owner = d.func.value.id if isinstance(d.func.value, ast.Name) else ""
        out += [{"method": m, "path": prefixes.get(owner, "") + first.value, "handler": fn.name, "line": fn.lineno} for m in methods]
    return out


def _python_model(cls: ast.ClassDef) -> dict | None:
    """SQLAlchemy, SQLModel and Django models. None for other classes."""
    bases = [ast.unparse(b) for b in cls.bases]
    table, columns, relations = "", [], []
    django = any(b in ("models.Model", "Model") or b.endswith(".models.Model") for b in bases)
    sqlmodel = any(k.arg == "table" and isinstance(k.value, ast.Constant) and k.value.value is True for k in cls.keywords)
    for s in cls.body:
        name = value = None
        if isinstance(s, ast.Assign) and len(s.targets) == 1 and isinstance(s.targets[0], ast.Name):
            name, value = s.targets[0].id, s.value
        elif isinstance(s, ast.AnnAssign) and isinstance(s.target, ast.Name):
            name, value = s.target.id, s.value
        if name is None:
            continue
        if name == "__tablename__" and isinstance(value, ast.Constant):
            table = str(value.value)
            continue
        call = ast.unparse(value.func).split(".")[-1] if isinstance(value, ast.Call) else ""
        text = ast.unparse(value) if value is not None else ""
        if call == "relationship" or call in ("ForeignKey", "OneToOneField", "ManyToManyField"):
            first = value.args[0] if isinstance(value, ast.Call) and value.args else None
            target = str(first.value) if isinstance(first, ast.Constant) else ast.unparse(first) if first is not None else ""
            relations.append({"name": name, "to": target or (ast.unparse(s.annotation) if isinstance(s, ast.AnnAssign) else "")})
            if call != "relationship":
                columns.append(name)
        elif call in ("Column", "mapped_column") or django and call.endswith("Field") or (sqlmodel and isinstance(s, ast.AnnAssign)):
            columns.append(name)
            if m := re.search(r"ForeignKey\(\s*['\"]([\w.]+)", text) or re.search(r"foreign_key\s*=\s*['\"]([\w.]+)", text):
                relations.append({"name": name, "to": m.group(1)})
    if not (table or django or sqlmodel):
        return None
    return {"name": cls.name, "table": table or cls.name.lower(), "line": cls.lineno, "columns": columns, "relations": relations}


def _python_facts(source: str) -> dict:
    out: dict = {"functions": [], "models": [], "endpoints": []}
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError):
        return out
    prefixes: dict[str, str] = {}
    for n in tree.body:
        if isinstance(n, ast.Assign) and isinstance(n.value, ast.Call) and isinstance(n.targets[0], ast.Name):
            for k in n.value.keywords:
                if k.arg in ("prefix", "url_prefix") and isinstance(k.value, ast.Constant):
                    prefixes[n.targets[0].id] = str(k.value.value)

    def function(fn: ast.FunctionDef | ast.AsyncFunctionDef, owner: str) -> None:
        out["functions"].append({
            "name": f"{owner}.{fn.name}" if owner else fn.name, "kind": "method" if owner else "function", "line": fn.lineno, "end": fn.end_lineno or fn.lineno,
            "params": _params(fn.args), "returns": ast.unparse(fn.returns) if fn.returns else "",
            "decorated": bool(fn.decorator_list), "async": isinstance(fn, ast.AsyncFunctionDef)})
        out["endpoints"] += [{**e, "handler": f"{owner}.{e['handler']}" if owner else e["handler"]} for e in _python_endpoints(fn, prefixes)]
    for n in tree.body:
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
            function(n, "")
        elif isinstance(n, ast.ClassDef):
            if model := _python_model(n):
                out["models"].append(model)
            for x in n.body:
                if isinstance(x, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    function(x, n.name)
    # Django: path("users/", views.users)
    for m in re.finditer(r"""\b(?:re_)?path\(\s*r?["']([^"']*)["']\s*,\s*([\w.]+)""", source):
        if m.group(2) != "include":
            out["endpoints"].append({"method": "ANY", "path": "/" + m.group(1).lstrip("^/"), "handler": m.group(2), "line": source.count("\n", 0, m.start()) + 1})
    return out


def _signature_text(lines: list[str], start: int, name: str) -> tuple[str, str]:
    """(what is between the brackets of the parameter list, the text around it) of a function in a language with brackets."""
    text = "\n".join(lines[start - 1:start + 14])
    at = text.find(name)
    open_ = text.find("(", at if at >= 0 else 0)
    if open_ < 0:
        return "", text
    depth = 0
    for i in range(open_, len(text)):
        depth += (text[i] in "([{") - (text[i] in ")]}")
        if depth == 0:
            return text[open_ + 1:i], text[:max(at, 0)] + "\0" + text[i + 1:]
    return "", text


def _split(text: str) -> list[str]:
    out, depth, cur = [], 0, ""
    for ch in text:
        depth += (ch in "([{<") - (ch in ")]}>")
        if ch == "," and depth <= 0:
            out.append(cur)
            cur = ""
        else:
            cur += ch
    return [x.strip() for x in [*out, cur] if x.strip()]


def _bracket_function(s: Symbol, lines: list[str], language: str) -> dict:
    short = s.name.split(".")[-1]
    inside, around = _signature_text(lines, s.start, short)
    before, _, after = around.partition("\0")
    params, returns = [], ""
    for p in _split(inside):
        if language in JS:
            bare, _, default = p.partition("=")
            name, _, kind = bare.partition(":")
            params.append({"name": name.strip().rstrip("?"), "type": kind.strip(), "required": not default and not name.strip().endswith("?") and not name.strip().startswith("...")})
        elif language == "go":
            bits = p.split(None, 1)
            params.append({"name": bits[0], "type": bits[1] if len(bits) > 1 else "", "required": True})
        else:
            bits = re.sub(r"@\w+(\([^)]*\))?|\bfinal\b", "", p).split()
            params.append({"name": bits[-1] if bits else p, "type": " ".join(bits[:-1]), "required": True})
    if language in JS and (m := re.match(r"\s*:\s*([^{=]+?)\s*(?:=>|\{)", after)):
        returns = m.group(1).strip()
    elif language == "go" and (m := re.match(r"\s*([^{\n]*?)\s*\{", after)):
        returns = m.group(1).strip()
    elif language == "java" and (m := re.search(r"([\w<>\[\],.? ]+)\s+$", before.split("\n")[-1])):
        returns = m.group(1).split()[-1]
    return {"name": s.name, "kind": s.kind, "line": s.start, "end": s.end, "params": params, "returns": returns, "decorated": False, "async": "async" in before}


JS_ENDPOINT = re.compile(r"""\b(?:app|router|server|api|\w*[Rr]outer)\.(get|post|put|patch|delete|all)\(\s*["'`]([^"'`]*)["'`]\s*,\s*([^\n]*)""")
GO_ENDPOINT = re.compile(r"""\b\w+\.(GET|POST|PUT|PATCH|DELETE|Get|Post|Put|Patch|Delete|HandleFunc|Handle)\(\s*"(?:(GET|POST|PUT|PATCH|DELETE) )?([^"]*)"\s*,\s*([\w.]+)""")
JAVA_ENDPOINT = re.compile(r"""@(Get|Post|Put|Patch|Delete|Request)Mapping(?:\(\s*(?:value\s*=\s*|path\s*=\s*)?(?:\{\s*)?"([^"]*)"[^)]*\)|\(\s*\))?""")
TS_ENTITY = re.compile(r"""@Entity\(\s*(?:\{[^}]*name\s*:\s*)?(?:["'`](\w+)["'`])?[^)]*\)\s*(?:export\s+)?class\s+(\w+)""")
JAVA_ENTITY = re.compile(r"""@Entity\b(?:\([^)]*\))?(?:\s*@\w+(?:\([^)]*\))?)*\s*(?:public\s+)?class\s+(\w+)""")


def _other_facts(source: str, fi: FileIndex) -> dict:
    lines = source.split("\n")
    out: dict = {"functions": [_bracket_function(s, lines, fi.language) for s in fi.symbols if s.kind != "class"], "models": [], "endpoints": []}

    def at(pos: int) -> int:
        return source.count("\n", 0, pos) + 1
    if fi.language in JS:
        for m in JS_ENDPOINT.finditer(source):
            if m.group(2).startswith("/"):
                last = re.findall(r"[\w.$]+(?=\s*\)\s*;?\s*$)", m.group(3))
                out["endpoints"].append({"method": m.group(1).upper(), "path": m.group(2), "handler": last[-1] if last else "(inline)", "line": at(m.start())})
        for m in TS_ENTITY.finditer(source):
            body = source[m.end():source.find("\n}", m.end()) if "\n}" in source[m.end():] else None]
            out["models"].append({"name": m.group(2), "table": m.group(1) or m.group(2).lower(), "line": at(m.start()),
                                  "columns": re.findall(r"@(?:Primary\w*|Create\w*|Update\w*)?Column\([^)]*\)\s*(?:public\s+)?(\w+)", body),
                                  "relations": [{"name": n, "to": t} for t, n in re.findall(r"@(?:Many|One)To(?:Many|One)\(\s*\(\)\s*=>\s*(\w+)[^\n]*\)\s*(\w+)", body)]})
    elif fi.language == "go":
        for m in GO_ENDPOINT.finditer(source):
            verb = m.group(2) or (m.group(1).upper() if m.group(1) not in ("HandleFunc", "Handle") else "ANY")
            out["endpoints"].append({"method": verb, "path": m.group(3), "handler": m.group(4), "line": at(m.start())})
    elif fi.language == "java":
        cls = re.search(r"\bclass\s+\w+", source)
        prefix = ""
        for m in JAVA_ENDPOINT.finditer(source):
            if cls and m.start() < cls.start():
                prefix = (m.group(2) or "").rstrip("/")
                continue
            owner = next((s.name for s in fi.symbols if s.start >= at(m.start())), "")
            out["endpoints"].append({"method": "ANY" if m.group(1) == "Request" else m.group(1).upper(), "path": prefix + (m.group(2) or ""), "handler": owner, "line": at(m.start())})
        for m in JAVA_ENTITY.finditer(source):
            table = re.search(r'@Table\([^)]*name\s*=\s*"(\w+)"', source)
            out["models"].append({"name": m.group(1), "table": table.group(1) if table else m.group(1).lower(), "line": at(m.start()),
                                  "columns": re.findall(r"@Column[^\n]*\n?\s*(?:private|protected|public)\s+[\w<>]+\s+(\w+)", source), "relations": []})
    return out


def facts_of(path: str, source: str, fi: FileIndex | None = None) -> dict:
    """Functions with parameters, database models and HTTP endpoints of one file."""
    fi = fi or repo_index.parse_file(path, source)
    return _python_facts(source) if fi.language == "python" else _other_facts(source, fi)


# ---------------- the index ----------------

class _Lookup(RepoIndex):
    """RepoIndex with tables instead of searches through all files, for repositories with thousands of files."""

    def prepare(self) -> None:
        self._names: dict[str, list[tuple[str, Symbol]]] = {}
        self._tails: dict[str, list[str]] = {}
        for path, fi in self.files.items():
            for s in fi.symbols:
                self._names.setdefault(s.name, []).append((path, s))
            if path.endswith(".py"):
                parts = path.split("/")
                for i in range(len(parts)):
                    self._tails.setdefault("/".join(parts[i:]), []).append(path)

    def definitions(self, name: str) -> list[tuple[str, Symbol]]:
        return self._names.get(name, [])

    def module_file(self, module: str, from_path: str, level: int = 0) -> str | None:
        if module.startswith(".") or level or not module:
            return super().module_file(module, from_path, level)
        tail = module.replace(".", "/")
        for cand in (f"{tail}.py", f"{tail}/__init__.py"):
            if cand in self.files:
                return cand
        hits = self._tails.get(f"{tail}.py", [])
        return hits[0] if len(hits) == 1 else None


@dataclass
class CodeIndex:
    """What is known about a repository. `ref` is always "path::name"."""
    root: str
    functions: list[dict] = field(default_factory=list)       # name, kind, file, line, end, params, returns
    calls: list[dict] = field(default_factory=list)           # {"from": ref, "to": ref, "possible": bool}
    imports: list[dict] = field(default_factory=list)         # {"file", "module", "to"}: `to` is a file of the repository or ""
    models: list[dict] = field(default_factory=list)
    endpoints: list[dict] = field(default_factory=list)
    tests: dict[str, list[str]] = field(default_factory=dict)
    stats: dict[str, Any] = field(default_factory=dict)
    note: str = ""

    def __post_init__(self) -> None:
        self._by_ref: dict[str, dict] = {}
        self._in: dict[str, list[dict]] = {}
        self._out: dict[str, list[dict]] = {}
        self._linked = False

    def _link(self) -> None:
        if self._linked:
            return
        self._by_ref = {f"{f['file']}::{f['name']}": f for f in self.functions}
        for c in self.calls:
            self._in.setdefault(c["to"], []).append(c)
            self._out.setdefault(c["from"], []).append(c)
        self._linked = True

    def function(self, ref: str) -> dict | None:
        self._link()
        return self._by_ref.get(ref)

    def callers(self, ref: str, tests: bool = True) -> list[dict]:
        """Calls of a function: {"from", "to", "possible"}. `tests=False` leaves test files out."""
        self._link()
        return [c for c in self._in.get(ref, []) if tests or not is_test(c["from"].partition("::")[0])]

    def callees(self, ref: str) -> list[dict]:
        self._link()
        return self._out.get(ref, [])

    def reach(self, ref: str, depth: int = 3, limit: int = 40) -> list[tuple[int, str]]:
        """Everything that uses a function directly or through others: (steps, ref), nearest first, without tests."""
        seen, out, level = {ref}, [], [ref]
        for step in range(1, depth + 1):
            following = []
            for r in level:
                for c in self.callers(r, tests=False):
                    if c["from"] not in seen and len(out) < limit:
                        seen.add(c["from"])
                        out.append((step, c["from"]))
                        following.append(c["from"])
            level = following
        return out

    def tests_of(self, ref: str) -> list[str]:
        return self.tests.get(ref, [])

    def tested(self, ref: str, depth: int = 3) -> bool:
        """Whether a test calls the function, also through other functions."""
        seen, level = {ref}, [ref]
        for _ in range(depth):
            following = []
            for r in level:
                if self.tests.get(r):
                    return True
                following += [c["from"] for c in self.callers(r, tests=False) if c["from"] not in seen]
            seen.update(following)
            level = following
        return any(self.tests.get(r) for r in level)

    def endpoint_of(self, ref: str) -> list[dict]:
        path, _, name = ref.partition("::")
        return [e for e in self.endpoints if e["file"] == path and e["handler"] == name]

    def in_file(self, path: str) -> list[dict]:
        return [f for f in self.functions if f["file"] == path]

    def importers(self, path: str) -> list[str]:
        return sorted({i["file"] for i in self.imports if i["to"] == path and i["file"] != path})

    def as_files(self) -> dict[str, Any]:
        return {"functions": self.functions, "calls": self.calls, "imports": self.imports, "models": self.models,
                "endpoints": self.endpoints, "tests": self.tests}


def _source_files(root: Path) -> tuple[list[str], str]:
    """The files to index, and a note when some of them were left out."""
    found = []
    for folder, dirs, names in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in repo_index.SKIP_DIRS and d != FOLDER and not (Path(folder) / d).is_symlink())
        for n in sorted(names):
            p = Path(folder) / n
            rel = p.relative_to(root).as_posix()
            if not p.is_symlink() and repo_index.should_index(rel, p):
                found.append(rel)
    if len(found) < LARGE:
        return found, ""
    main = [p for p in found if {"src", "lib"} & set(PurePosixPath(p).parts[:-1])]
    chosen = main or found
    note = f"Large repository ({len(found)} source files): " + ("only src/ and lib/ are indexed." if main else "there is no src/ or lib/, so all of it is indexed.")
    if len(chosen) > HARD_LIMIT:
        note += f" The index stops at {HARD_LIMIT} files."
    return chosen[:HARD_LIMIT], note


def _parsed(rel: str, text: str, sha: str) -> dict:
    """Symbols and facts of one file, from the cache when this content was read before."""
    k = cache.key(VERSION, repo_index.INDEX_VERSION, rel, sha)
    hit = cache._get("code-index", k)
    if hit:
        return hit
    fi = repo_index.parse_file(rel, text, sha)
    out = {"index": fi.to_dict(), "facts": facts_of(rel, text, fi)}
    cache._put("code-index", k, out)
    return out


def store_of(root: str) -> Path:
    """Where the index of a working copy is kept."""
    return Path(root) / FOLDER / "index"


def private_folder(root: str) -> Path:
    """`.codereview/` with a .gitignore: the index, feedback and history stay out of git, dismissed.json can be committed."""
    folder = Path(root) / FOLDER
    folder.mkdir(parents=True, exist_ok=True)
    own = folder / ".gitignore"
    if not own.exists():
        own.write_text("# written by codereview-agent: only decisions and rules are shared through git\n*\n!dismissed.json\n!rules/\n!rules/**\n", encoding="utf-8")
    return folder


def _load_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def refresh(root: str, store: Path | str | None = None, force: bool = False) -> CodeIndex:
    """The index of a repository, brought up to date. `store`: the folder for the JSON files (None: only in memory). Files whose
    size, time and content did not change since the last call are not parsed again; `force` reads everything again."""
    base = Path(root).resolve()
    where = Path(store) if store else None
    old = (_load_json(where / "manifest.json") if where and not force else None) or {}
    known: dict[str, dict] = old.get("files", {}) if old.get("version") == VERSION and old.get("root") == str(base) else {}
    paths, note = _source_files(base)
    stats = {"files": 0, "parsed": 0, "unchanged": 0, "removed": len(set(known) - set(paths))}
    manifest: dict[str, dict] = {}
    look = _Lookup(root=str(base))
    facts: dict[str, dict] = {}
    for rel in paths:
        p = base / rel
        try:
            st = p.stat()
        except OSError:
            continue
        before = known.get(rel)
        if before and before["size"] == st.st_size and before["mtime"] == st.st_mtime_ns:
            data = cache._get("code-index", cache.key(VERSION, repo_index.INDEX_VERSION, rel, before["sha"]))
            if data:
                manifest[rel], facts[rel], look.files[rel] = before, data["facts"], FileIndex.from_dict(data["index"])
                stats["unchanged"] += 1
                continue
        try:
            text = p.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        if repo_index.PRIVATE_KEY.search(text):
            continue
        sha = hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()
        data = _parsed(rel, text, sha)
        stats["unchanged" if before and before["sha"] == sha else "parsed"] += 1
        manifest[rel] = {"size": st.st_size, "mtime": st.st_mtime_ns, "sha": sha}
        facts[rel], look.files[rel] = data["facts"], FileIndex.from_dict(data["index"])
    stats["files"] = len(manifest)
    out = _assemble(str(base), look, facts)
    out.stats, out.note = {**stats, "functions": len(out.functions), "calls": len(out.calls), "models": len(out.models),
                           "endpoints": len(out.endpoints), "tested": len(out.tests)}, note
    if where:
        try:
            if where == store_of(str(base)):
                private_folder(str(base))
            where.mkdir(parents=True, exist_ok=True)
            for name, value in {**out.as_files(), "manifest": {"version": VERSION, "root": str(base), "stats": out.stats, "note": note, "files": manifest}}.items():
                tmp = where / f".{name}.{os.getpid()}.tmp"
                tmp.write_text(json.dumps(value, indent=1), encoding="utf-8")
                tmp.replace(where / f"{name}.json")
        except OSError as e:                       # a read-only folder: the index still works for this review
            log.warning("the code index could not be saved: %s", e)
    return out


def _assemble(root: str, look: _Lookup, facts: dict[str, dict]) -> CodeIndex:
    """Links the files: calls, imports and tests."""
    look.prepare()
    look.build_edges()
    out = CodeIndex(root=root)
    for path in sorted(facts):
        out.functions += [{**f, "file": path} for f in facts[path]["functions"]]
        out.models += [{**m, "file": path} for m in facts[path]["models"]]
        out.endpoints += [{**e, "file": path} for e in facts[path]["endpoints"]]
        for i in look.files[path].imports:
            to = look.module_file(i["module"], path, i.get("level", 0)) or ""
            out.imports.append({"file": path, "module": "." * i.get("level", 0) + i["module"], "to": to})
            for original in i["names"].values():       # from package import module
                sub = look.module_file(f"{i['module']}.{original}" if i["module"] else original, path, i.get("level", 0))
                if sub and sub != to:
                    out.imports.append({"file": path, "module": f"{i['module']}.{original}".lstrip("."), "to": sub})
    known = {(a, b) for a, b in look.edges}
    methods: dict[str, list[str]] = {}
    for f in out.functions:
        if f["kind"] == "method":
            methods.setdefault(f["name"].split(".")[-1], []).append(f"{f['file']}::{f['name']}")
    possible = set()
    for path, fi in look.files.items():
        for name, called in [(f"{path}::{s.name}", s.calls) for s in fi.symbols] + [(f"{path}::<module>", fi.module_calls)]:
            for c in called:
                last = c.rpartition(".")[2]
                target = methods.get(last, [])
                if "." in c and len(target) == 1 and last not in COMMON and not last.startswith("__") and target[0] != name and (name, target[0]) not in known:
                    possible.add((name, target[0]))
    out.calls = [{"from": a, "to": b, "possible": False} for a, b in sorted(known)] + [{"from": a, "to": b, "possible": True} for a, b in sorted(possible)]
    for c in out.calls:
        if is_test(c["from"].partition("::")[0]) and not is_test(c["to"].partition("::")[0]):
            out.tests.setdefault(c["to"], []).append(c["from"])
    return out


# ---------------- what the agents are told ----------------

def brief(index: CodeIndex, path: str, limit: int = 1200) -> str:
    """A few lines about the place of one file in the repository, for the planner."""
    own = index.in_file(path)
    lines = []
    if users := index.importers(path):
        lines.append(f"Used by {len(users)} file(s): {', '.join(users[:6])}")
    if ends := [f"{e['method']} {e['path']} -> {e['handler']}" for e in index.endpoints if e["file"] == path]:
        lines.append(f"HTTP endpoints: {'; '.join(ends[:8])}")
    if models := [f"{m['name']} (table {m['table']})" for m in index.models if m["file"] == path]:
        lines.append(f"Database models: {', '.join(models[:8])}")
    busy = sorted(((len({c['from'] for c in index.callers(f"{path}::{f['name']}", tests=False)}), f["name"]) for f in own), reverse=True)
    if busy and busy[0][0]:
        lines.append("Most used functions: " + ", ".join(f"{name} ({n} callers)" for n, name in busy[:5] if n))
    handlers = {e["handler"] for e in index.endpoints if e["file"] == path}      # tests reach them over HTTP
    bare = [f["name"] for f in own if f["name"] not in handlers and not f["name"].split(".")[-1].startswith("_") and not index.tested(f"{path}::{f['name']}")]
    if bare and index.tests and not is_test(path):
        lines.append(f"No test reaches: {', '.join(bare[:10])}")
    return "\n".join(lines)[:limit]


def of_repo_index(index: RepoIndex) -> CodeIndex:
    """The same view of an index that is in memory already (core/graph.py builds one per review)."""
    look = _Lookup(root=index.root, files=index.files)
    facts = {}
    for path, fi in index.files.items():
        k = cache.key(VERSION, repo_index.INDEX_VERSION, path, fi.sha)
        hit = cache._get("code-index", k)
        if not hit:
            hit = {"index": fi.to_dict(), "facts": facts_of(path, index.sources[path], fi)}
            cache._put("code-index", k, hit)
        facts[path] = hit["facts"]
    return _assemble(index.root, look, facts)


# ---------------- the effect of a change ----------------

@dataclass
class Impact:
    """What a change means for the rest of the repository."""
    callers: dict[str, list[str]] = field(default_factory=dict)        # changed function -> who calls it from other files
    untested: list[str] = field(default_factory=list)                  # new functions that no test calls
    located: list[Located] = field(default_factory=list)               # problems

    def lines(self, limit: int = 8) -> list[str]:
        """Plain sentences for the report."""
        out = []
        for ref, users in sorted(self.callers.items(), key=lambda x: -len(x[1]))[:limit]:
            path, _, name = ref.partition("::")
            shown = ", ".join(u.replace("::<module>", "").replace("::", ":") for u in users[:4])
            out.append(f"`{name}` ({path}) is called from {len(users)} other place(s): {shown}{' ...' if len(users) > 4 else ''}")
        if self.untested:
            names = ", ".join(f"`{r.partition('::')[2]}`" for r in self.untested[:10])
            out.append(f"No test reaches {len(self.untested)} new function(s): {names}{' ...' if len(self.untested) > 10 else ''}")
        return out


def _touches(f: dict, change: FileChange) -> bool:
    return any(f["line"] <= n <= f["end"] for n in change.added) or any(f["line"] < n <= f["end"] for n in change.touched)


def _path_params(route: str) -> set[str]:
    return set(re.findall(r"[{<](?:\w+:)?(\w+)(?::\w+)?[}>]", route))


SIMPLE = {"", "str", "int", "float", "bool", "date", "datetime", "UUID", "Decimal"}


def _contract_changes(c: Changed, index: CodeIndex) -> Iterable[Located]:
    """Endpoints that clients could call before and cannot call the same way now."""
    old, new = facts_of(c.change.old_path or c.change.path, c.old), facts_of(c.change.path, c.new) if c.new else {"endpoints": [], "functions": []}
    now = {(e["method"], re.sub(r"[{<][^}>]*[}>]|:\w+", "{}", e["path"])) for e in index.endpoints}
    where = c.change.path if c.new else c.change.old_path
    funcs_old, funcs_new = {f["name"]: f for f in old["functions"]}, {f["name"]: f for f in new["functions"]}
    for e in old["endpoints"]:
        key = (e["method"], re.sub(r"[{<][^}>]*[}>]|:\w+", "{}", e["path"]))
        if key not in now and ("ANY", key[1]) not in now:
            same = next((x for x in new["endpoints"] if x["handler"] == e["handler"] and x["handler"] != "(inline)"), None)
            hint = f" `{e['handler']}` answers {same['method']} {same['path']} now." if same else ""
            yield Located(where, _finding("endpoint-removed", "medium", same["line"] if same else _first_touched(c), f"Endpoint {e['method']} {e['path']} is gone",
                                          f"Clients that call {e['method']} {e['path']} get a 404 or 405 after this change.{hint} Keep the old address for a while, or "
                                          "tell the clients first.", "it was served before the change and no file of the repository serves it now", status="supported"))
    if language_of(where) != "python":
        return
    for e in new["endpoints"]:
        if not any(x["method"] == e["method"] and x["path"] == e["path"] for x in old["endpoints"]):
            continue
        a = next((funcs_old.get(x["handler"]) for x in old["endpoints"] if x["method"] == e["method"] and x["path"] == e["path"]), None)
        b = funcs_new.get(e["handler"])
        if not a or not b:
            continue
        before = {p["name"]: p for p in a["params"]}
        added = [p["name"] for p in b["params"] if p["required"] and p["name"] not in ("self", "request", "req") and p["name"] not in _path_params(e["path"])
                 and p["type"].replace("datetime.", "").replace("uuid.", "") in SIMPLE and (p["name"] not in before or not before[p["name"]]["required"])]
        if added and re.search(r"(?i)fastapi|starlette|APIRouter", c.new):
            yield Located(where, _finding("endpoint-required", "medium", b["line"], f"{e['method']} {e['path']} now requires `{added[0]}`",
                                          f"Clients that do not send {', '.join(f'`{x}`' for x in added)} get a 422 after this change. Give it a default value, or change "
                                          "the clients first.", f"`{e['handler']}` had no required parameter with this name before", status="supported",
                                          quote=c.new.split("\n")[b["line"] - 1]))


def _names_called(path: str, code: str) -> set[str]:
    fi = repo_index.parse_file(path, code)
    return {c.rpartition(".")[2] for called in [fi.module_calls, *(s.calls for s in fi.symbols)] for c in called}


def _no_longer_used(done: Sequence[Changed], index: CodeIndex, read: Read, files: Iterable[str]) -> Iterable[Located]:
    """Functions the change stopped calling and nothing else mentions."""
    gone: dict[str, str] = {}
    for c in done:
        if c.old and not is_test(c.change.path):
            for name in _names_called(c.change.old_path, c.old) - (_names_called(c.change.path, c.new) if c.new else set()):
                gone.setdefault(name, c.change.path)
    if not gone:
        return
    texts: dict[str, str] | None = None
    for name, by in sorted(gone.items())[:30]:
        found = [f for f in index.functions if f["name"].split(".")[-1] == name]
        if len(found) != 1 or name.startswith("__") or found[0]["decorated"] or is_test(found[0]["file"]):
            continue
        f = found[0]
        if texts is None:
            texts = {p: t for p in files if (t := read(p))}
        word = re.compile(rf"\b{re.escape(name)}\b")
        uses = sum(len(word.findall(t)) for p, t in texts.items() if not is_test(p))
        if uses != 1:                              # only the definition itself
            continue
        tests = index.tests_of(f"{f['file']}::{f['name']}")
        yield Located(f["file"], _finding("unused-now", "low", f["line"], f"Nothing uses `{f['name']}` any more",
                                          f"This change removed the last call of `{f['name']}` (it was in {by})." + (f" Only {len(tests)} test(s) still call it." if tests else "")
                                          + " Delete it, unless code outside this repository uses it.", "its name appears nowhere else in the repository",
                                          status="supported", quote=(texts.get(f["file"], "").split("\n") + [""] * f["line"])[f["line"] - 1]))


def impact(index: CodeIndex, changes: Sequence[FileChange], read: Read, before: Read) -> Impact:
    """Callers of changed functions, new functions without a test, changed endpoints and functions nobody uses any more."""
    out = Impact()
    done: list[Changed] = []
    for change in changes:
        if change.binary or change.status in ("mode", "unmerged", "copied") or not language_of(change.path):
            continue
        c = Changed(change, (before(change.old_path) or "") if change.old_path else "", (read(change.path) or "") if change.status != "deleted" else "")
        done.append(c)
        if c.old:
            out.located += _contract_changes(c, index)
        if not c.new or is_test(change.path):
            continue
        had = {f["name"] for f in facts_of(change.old_path, c.old)["functions"]} if c.old else set()
        for f in index.in_file(change.path):
            ref = f"{change.path}::{f['name']}"
            if f["name"] in had and _touches(f, change):
                users = sorted({x["from"] for x in index.callers(ref, tests=False) if not x["from"].startswith(change.path + "::")})
                if users:
                    out.callers[ref] = users
            elif f["name"] not in had and index.tests and not index.endpoint_of(ref) and not index.tested(ref) and not f["name"].split(".")[-1].startswith("_") and f["end"] - f["line"] >= 2:
                out.untested.append(ref)
    out.located += _no_longer_used(done, index, read, sorted({f["file"] for f in index.functions}))
    return out


def summary(index: CodeIndex) -> str:
    """What `cli.py --index` prints."""
    s = index.stats
    lines = [f"{s['files']} files: {s['functions']} functions, {s['calls']} calls, {s['endpoints']} endpoints, {s['models']} database models",
             f"{s['parsed']} file(s) read, {s['unchanged']} unchanged since the last time" + (f", {s['removed']} gone" if s["removed"] else "")]
    own = [f for f in index.functions if not is_test(f["file"])]
    if index.tests and own:
        n = sum(1 for f in own if index.tests_of(f"{f['file']}::{f['name']}"))
        lines.append(f"Tests call {n} of {len(own)} functions directly")
    return "\n".join(lines + ([index.note] if index.note else []))


__all__ = ["CodeIndex", "Impact", "brief", "facts_of", "impact", "is_test", "of_repo_index", "refresh", "store_of", "summary"]
