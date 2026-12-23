"""Cross-file checks: what a change breaks in OTHER files.

A review of one file at a time cannot see that file A renamed a function which file B still calls. These checks compare
the code before and after the change and look at the whole repository. They are rules, not model opinions:

- removed or renamed function, class or module that another file still imports or calls;
- a call that fitted the old signature of a function and does not fit the new one (Python);
- a package that is imported now but declared in no dependency file (Python, JavaScript/TypeScript);
- an HTTP route that is gone while other code, usually tests or clients, still requests it;
- a database migration that adds a column the model class does not have;
- merge-conflict markers left in a file.

Python imports and calls are read with the ast module; JavaScript/TypeScript uses named relative imports. For other
languages only the conflict check runs, and the agents still get callers and callees as context (core/repo_index.py).
When something cannot be decided (star imports, decorators that may change a signature, *args), nothing is reported.
"""
from __future__ import annotations

import ast
import difflib
import importlib.metadata
import json
import re
import sys
import tomllib
import warnings
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from core.code_utils import language_of
from core.diff_parser import FileChange
from core.models import Finding
from core.repo_index import RepoIndex

AGENT = "Cross-file"
MAX_PER_CAUSE = 10                                 # places listed for one cause; the message says how many more there are
JS = ("javascript", "typescript")
Func = ast.FunctionDef | ast.AsyncFunctionDef
Read = Callable[[str], str | None]


@dataclass
class Located:
    """A finding and the file it is in (a `Finding` itself does not know its file)."""
    path: str
    finding: Finding


@dataclass
class Changed:
    """What one file defined before and after the change."""
    change: FileChange
    old: str
    new: str
    renamed: dict[str, str] = field(default_factory=dict)      # removed name -> its likely new name ("" = just removed)


def _finding(rule: str, severity: str, line: int, title: str, message: str, evidence: str, *, status: str = "confirmed",
             category: str = "crossfile", quote: str = "", related: list[str] | None = None, fix: str = "") -> Finding:
    return Finding(agent=AGENT, line=line, end_line=line, severity=severity, title=title, message=message, evidence=evidence,
                   status=status, confidence="high" if status == "confirmed" else "medium", rule_id=f"crossfile:{rule}",
                   category=category, quote=quote.strip(), related=related or [], fix=fix)


def _tree(code: str) -> ast.Module | None:
    try:
        with warnings.catch_warnings():                        # "invalid escape sequence" in the reviewed code
            warnings.simplefilter("ignore")
            return ast.parse(code)
    except (SyntaxError, ValueError, RecursionError):
        return None


# ---------------- what a file defines ----------------

def _targets(node: ast.expr) -> Iterator[str]:
    if isinstance(node, ast.Name):
        yield node.id
    elif isinstance(node, (ast.Tuple, ast.List)):
        for e in node.elts:
            yield from _targets(e)
    elif isinstance(node, ast.Starred):
        yield from _targets(node.value)


def module_names(tree: ast.Module) -> set[str] | None:
    """Every name a Python module has at its top level, also inside if/try/with/for blocks. None when that cannot be
    known: a star import, a module-level __getattr__, or names set through globals()."""
    names: set[str] = set()

    def walk(body: list[ast.stmt]) -> bool:
        for n in body:
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                if n.name == "__getattr__":
                    return False
                names.add(n.name)
                continue
            if isinstance(n, (ast.Import, ast.ImportFrom)):
                for a in n.names:
                    if a.name == "*":
                        return False
                    names.add(a.asname or a.name.split(".")[0])
                continue
            if isinstance(n, ast.Assign):
                for t in n.targets:
                    names.update(_targets(t))
            elif isinstance(n, (ast.AnnAssign, ast.AugAssign)):
                names.update(_targets(n.target))
            elif isinstance(n, (ast.For, ast.AsyncFor)):
                names.update(_targets(n.target))
            elif isinstance(n, (ast.With, ast.AsyncWith)):
                names.update(x for i in n.items if i.optional_vars for x in _targets(i.optional_vars))
            elif type(n).__name__ == "TypeAlias":
                names.update(_targets(n.name))                 # type: ignore[attr-defined]
            for attr in ("body", "orelse", "finalbody"):
                if not walk(getattr(n, attr, []) or []):
                    return False
            for h in getattr(n, "handlers", []) or []:
                if not walk(h.body):
                    return False
        return True
    if not walk(tree.body) or "__getattr__" in names or "globals()" in ast.unparse(tree):
        return None
    return names


JS_EXPORT = re.compile(r"(?m)^\s*export\s+(?:default\s+)?(?:declare\s+)?(?:abstract\s+)?(?:async\s+)?"
                       r"(?:function\s*\*?|class|const\s+enum|const|let|var|interface|type|enum|namespace)\s+([A-Za-z_$][\w$]*)")


def js_exports(code: str) -> set[str] | None:
    """Names a JavaScript/TypeScript module exports; None when it re-exports everything of another module."""
    if re.search(r"(?m)^\s*export\s+\*\s+from|module\.exports\s*=\s*(?!\{)|\.\.\.\s*require\(|export\s+(?:const|let|var)\s*[\{\[]", code):
        return None
    names = set(JS_EXPORT.findall(code))
    for body in re.findall(r"export\s+(?:type\s+)?\{([^}]*)\}", code):
        for part in body.split(","):
            bits = re.sub(r"^\s*type\s+", "", part).strip().split(" as ")
            if bits[-1].strip():
                names.add(bits[-1].strip())
    m = re.search(r"module\.exports\s*=\s*\{([^}]*)\}", code)
    if m:
        if "..." in m.group(1):
            return None
        names.update(re.findall(r"(?:^|,)\s*([A-Za-z_$][\w$]*)", m.group(1)))
    names.update(re.findall(r"(?:module\.)?exports\.([A-Za-z_$][\w$]*)\s*=", code))
    if re.search(r"(?m)^\s*export\s+default\b", code):
        names.add("default")
    return names


def _functions(tree: ast.Module) -> dict[str, tuple[Func, str]]:
    """Qualified name -> (function, class name or "")."""
    out: dict[str, tuple[Func, str]] = {}
    for n in tree.body:
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
            out[n.name] = (n, "")
        elif isinstance(n, ast.ClassDef):
            for x in n.body:
                if isinstance(x, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    out[f"{n.name}.{x.name}"] = (x, n.name)
    return out


def _body_text(node: ast.AST) -> str:
    return "\n".join(ast.unparse(s) for s in getattr(node, "body", []))


def likely_new_name(old: str, old_code: str, new_code: str) -> str:
    """The function or class that replaced `old`: new in this file, of the same kind, and with a similar body."""
    a, b = _tree(old_code), _tree(new_code)
    if a is None or b is None:
        return ""
    defs = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
    before = {n.name: n for n in a.body if isinstance(n, defs)}
    after = {n.name: n for n in b.body if isinstance(n, defs)}
    node = before.get(old)
    if node is None:
        return ""
    best, score = "", 0.0
    for name, cand in after.items():
        if name in before or isinstance(node, ast.ClassDef) != isinstance(cand, ast.ClassDef):
            continue
        s = difflib.SequenceMatcher(None, _body_text(node), _body_text(cand)).ratio()
        if s > score:
            best, score = name, s
    return best if score >= 0.7 else ""


# ---------------- calls against a signature ----------------

@dataclass(frozen=True)
class Signature:
    positional: tuple[str, ...]
    required: tuple[str, ...]                      # without a default, positional or keyword-only
    keyword: tuple[str, ...]                       # accepted by keyword
    varargs: bool
    kwargs: bool

    def text(self) -> str:
        parts = [p if p in self.required else p + "=..." for p in self.positional]
        only = [k for k in self.keyword if k not in self.positional]
        parts += ["*args"] if self.varargs else (["*"] if only else [])
        parts += [k if k in self.required else k + "=..." for k in only]
        return "(" + ", ".join(parts + (["**kwargs"] if self.kwargs else [])) + ")"

    def problem(self, call: ast.Call) -> str:
        """Why this call does not fit, "" when it does (or when *args/**kwargs make that unknown)."""
        if any(isinstance(a, ast.Starred) for a in call.args) or any(k.arg is None for k in call.keywords):
            return ""
        if len(call.args) > len(self.positional) and not self.varargs:
            return f"passes {len(call.args)} positional argument(s), at most {len(self.positional)} are accepted"
        given = set(self.positional[:len(call.args)])
        for k in call.keywords:
            if k.arg not in self.keyword and not self.kwargs:
                return f"passes `{k.arg}=`, which is not a parameter"
            if k.arg in given:
                return f"passes `{k.arg}` twice"
            given.add(k.arg or "")
        missing = [p for p in self.required if p not in given]
        return f"does not pass {', '.join(f'`{m}`' for m in missing)}" if missing else ""


def signature(fn: Func, in_class: bool) -> Signature | None:
    """None when a decorator may change what the function accepts."""
    known = {"staticmethod", "classmethod", "override", "abstractmethod", "cache", "lru_cache", "wraps", "final"}
    deco = [ast.unparse(d).split("(")[0].split(".")[-1] for d in fn.decorator_list]
    if any(d not in known for d in deco):
        return None
    a = fn.args
    pos = [x.arg for x in a.posonlyargs + a.args]
    n_default = len(a.defaults)
    required = pos[:len(pos) - n_default] if n_default else list(pos)
    if in_class and "staticmethod" not in deco and pos:
        required = [r for r in required if r != pos[0]]
        pos = pos[1:]
    only = [x.arg for x in a.kwonlyargs]
    required += [x.arg for x, d in zip(a.kwonlyargs, a.kw_defaults) if d is None]
    return Signature(tuple(pos), tuple(required), tuple([p for p in pos if p not in {x.arg for x in a.posonlyargs}] + only),
                     a.vararg is not None, a.kwarg is not None)


# ---------------- who uses a file ----------------

@dataclass
class Use:
    """How one Python file refers to another one."""
    path: str
    names: dict[str, str]                          # local name -> name in the module
    modules: set[str]                              # local names that stand for the whole module


def _users(index: RepoIndex, target: str) -> Iterator[Use]:
    for path, fi in index.files.items():
        if path == target or fi.language != "python":
            continue
        names: dict[str, str] = {}
        modules: set[str] = set()
        for imp in fi.imports:
            level = imp.get("level", 0)
            if index.module_file(imp["module"], path, level) == target:
                if imp["names"]:
                    names.update({k: v for k, v in imp["names"].items() if v != "*"})
                elif imp.get("alias"):
                    modules.add(imp["alias"])
            for local, original in imp["names"].items():       # from package import module
                sub = (imp["module"] + "." if imp["module"] else "") + original
                if index.module_file(sub, path, level) == target:
                    modules.add(local)
                    names.pop(local, None)
        if names or modules:
            yield Use(path, names, modules)


def _line_of_import(tree: ast.Module, name: str) -> int:
    for n in ast.walk(tree):
        if isinstance(n, ast.ImportFrom) and any(a.name == name for a in n.names):
            return next((a.lineno for a in n.names if a.name == name and getattr(a, "lineno", 0)), n.lineno)
    return 1


def _shadowed(tree: ast.Module, name: str) -> bool:
    """The importing file defines the name itself, or imports it inside try/except: then a missing name is handled."""
    for n in ast.walk(tree):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and n.name == name:
            return True
        if isinstance(n, ast.Try) and any(isinstance(x, ast.ImportFrom) and any(a.name == name for a in x.names)
                                          for s in n.body for x in ast.walk(s)):
            return True
    return False


def _cap(items: list[Located]) -> list[Located]:
    if len(items) > MAX_PER_CAUSE:
        items[MAX_PER_CAUSE - 1].finding.message += f" ({len(items) - MAX_PER_CAUSE} more place(s) are not listed.)"
    return items[:MAX_PER_CAUSE]


def _line(code: str, n: int) -> str:
    lines = code.split("\n")
    return lines[n - 1] if 0 < n <= len(lines) else ""


# ---------------- the checks ----------------

def removed_names(c: Changed, index: RepoIndex) -> list[Located]:
    """Python: names that other files import from this module or use as module.name, and that no longer exist."""
    before, after = _tree(c.old), _tree(c.new)
    if before is None or after is None:
        return []
    had, has = module_names(before), module_names(after)
    if had is None or has is None:
        return []
    gone = had - has
    if not gone:
        return []
    c.renamed = {n: likely_new_name(n, c.old, c.new) for n in gone}
    out: list[Located] = []
    for use in _users(index, c.change.path):
        code = index.sources.get(use.path, "")
        tree = _tree(code)
        if tree is None:
            continue
        for local, original in use.names.items():
            if original in gone and not _shadowed(tree, local):
                line = _line_of_import(tree, original)
                out.append(Located(use.path, _gone(c, original, line, "imports", code)))
        for n in ast.walk(tree):
            if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and n.value.id in use.modules and n.attr in gone \
                    and isinstance(n.ctx, ast.Load):
                out.append(Located(use.path, _gone(c, n.attr, n.lineno, "uses", code)))
    return _cap(_unique(out))


def _gone(c: Changed, name: str, line: int, verb: str, code: str) -> Finding:
    new = c.renamed.get(name, "")
    what = f"renamed it to `{new}`" if new else "removed it"
    title = f"`{name}` was renamed to `{new}`" if new else f"`{name}` no longer exists"
    text = _line(code, line)
    fix = re.sub(rf"\b{re.escape(name)}\b", new, text) if new and len(re.findall(rf"\b{re.escape(name)}\b", text)) == 1 and verb == "uses" else ""
    return _finding("removed-name", "high", line, title,
                    f"This line still {verb} `{name}` from {c.change.path}, but this change {what}. "
                    f"It fails with {'ImportError' if verb == 'imports' else 'AttributeError'} when it runs.",
                    f"{c.change.path} defined `{name}` before the change and does not define it now", quote=text,
                    related=[f"{c.change.path}:{_def_line(c.new, new) or _first_touched(c)}"], fix=fix)


def _def_line(code: str, name: str) -> int:
    if not name:
        return 0
    m = re.search(rf"(?m)^\s*(?:async\s+)?(?:def|class)\s+{re.escape(name)}\b|^.*\bfunction\s+{re.escape(name)}\b", code)
    return code.count("\n", 0, m.end()) + 1 if m else 0


def _first_touched(c: Changed) -> int:
    return min(c.change.touched, default=1)


def _unique(items: list[Located]) -> list[Located]:
    seen: dict[tuple[str, int, str], Located] = {}
    for x in items:
        seen.setdefault((x.path, x.finding.line, x.finding.title), x)
    return list(seen.values())


def removed_module(c: Changed, index: RepoIndex) -> list[Located]:
    """A Python file that was deleted or moved while other files still import it under the old name."""
    old_path = c.change.old_path
    if not old_path.endswith(".py") or any(p == old_path or p.endswith("/" + old_path) for p in index.files):
        return []                                              # still there, or the package moved as a whole (into src/)
    parts = PurePosixPath(old_path).with_suffix("").parts
    parts = parts[:-1] if parts and parts[-1] == "__init__" else parts
    if not parts:
        return []
    dotted = ".".join(parts)
    out = []
    for path, fi in index.files.items():
        if fi.language != "python":
            continue
        code = index.sources.get(path, "")
        tree = _tree(code)
        if tree is None:
            continue
        guarded = {id(x) for t in ast.walk(tree) if isinstance(t, ast.Try) for s in t.body for x in ast.walk(s)}
        for n in ast.walk(tree):
            if id(n) in guarded:
                continue
            found = ""
            if isinstance(n, ast.Import):
                found = next((a.name for a in n.names if a.name == dotted or a.name.startswith(dotted + ".")), "")
            elif isinstance(n, ast.ImportFrom):
                base = n.module or ""
                if n.level:
                    folder = PurePosixPath(path).parent.parts
                    folder = folder[:len(folder) - (n.level - 1)] if n.level > 1 else folder
                    base = ".".join([*folder, *([base] if base else [])])
                if base == dotted:
                    found = base
                else:
                    found = next((f"{base}.{a.name}" for a in n.names if f"{base}.{a.name}" == dotted), "")
            if found and index.module_file(found, path) is None:
                moved = c.change.status == "renamed"
                out.append(Located(path, _finding(
                    "removed-module", "high", n.lineno, f"`{found}` was {'moved' if moved else 'deleted'}",
                    f"This line imports `{found}`, but this change {f'moved the file to {c.change.path}' if moved else f'deleted {old_path}'}. "
                    "It fails with ModuleNotFoundError when it runs.", f"{old_path} is not in the repository after the change",
                    quote=_line(code, n.lineno), related=[c.change.path] if moved else [])))
    return _cap(_unique(out))


def changed_signatures(c: Changed, index: RepoIndex) -> list[Located]:
    """Calls that fitted the old parameters and do not fit the new ones, in every file (also in the changed one)."""
    before, after = _tree(c.old), _tree(c.new)
    if before is None or after is None:
        return []
    old_f, new_f = _functions(before), _functions(after)
    changed: dict[str, tuple[Signature, Signature, int]] = {}
    for name, (fn, cls) in new_f.items():
        if name not in old_f:
            continue
        a, b = signature(old_f[name][0], bool(old_f[name][1])), signature(fn, bool(cls))
        if a and b and a != b:
            changed[name] = (a, b, fn.lineno)
    if not changed:
        return []
    out: list[Located] = []

    def check(path: str, code: str, call: ast.Call, name: str) -> None:
        a, b, line = changed[name]
        why = b.problem(call)
        if not why or a.problem(call):                         # a call that never fitted is not this change's fault
            return
        shown = name.split(".")[0] if name.endswith(".__init__") else name.split(".")[-1]
        out.append(Located(path, _finding(
            "signature", "high", call.lineno, f"Call does not match the new `{shown}`",
            f"This change turned `{shown}{a.text()}` into `{shown}{b.text()}` in {c.change.path}, but this call {why}. "
            "It raises TypeError when it runs.", f"the call fitted {shown}{a.text()} and does not fit {shown}{b.text()}",
            quote=_line(code, call.lineno), related=[f"{c.change.path}:{line}"])))

    def own_scope(tree: ast.Module) -> None:
        for cls_name, node in [("", tree), *((n.name, n) for n in tree.body if isinstance(n, ast.ClassDef))]:
            for n in ast.walk(node):
                if not isinstance(n, ast.Call):
                    continue
                f = n.func
                if not cls_name and isinstance(f, ast.Name):
                    for name in (f.id, f"{f.id}.__init__"):
                        if name in changed:
                            check(c.change.path, c.new, n, name)
                elif cls_name and isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and f.value.id in ("self", "cls") \
                        and f"{cls_name}.{f.attr}" in changed:
                    check(c.change.path, c.new, n, f"{cls_name}.{f.attr}")
    own_scope(after)
    for use in _users(index, c.change.path):
        code = index.sources.get(use.path, "")
        tree = _tree(code)
        if tree is None:
            continue
        for n in ast.walk(tree):
            if not isinstance(n, ast.Call):
                continue
            target = ""
            if isinstance(n.func, ast.Name) and n.func.id in use.names and not _shadowed(tree, n.func.id):
                target = use.names[n.func.id]
            elif isinstance(n.func, ast.Attribute) and isinstance(n.func.value, ast.Name) and n.func.value.id in use.modules:
                target = n.func.attr
            for name in (target, f"{target}.__init__"):
                if target and name in changed:
                    check(use.path, code, n, name)
    return _cap(_unique(out))


def removed_exports(c: Changed, index: RepoIndex) -> list[Located]:
    """JavaScript/TypeScript: named imports from a module that no longer exports them."""
    had, has = js_exports(c.old), js_exports(c.new)
    if had is None or has is None or not had - has:
        return []
    gone, out = had - has, []
    for path, fi in index.files.items():
        if fi.language not in JS or path == c.change.path:
            continue
        code = index.sources.get(path, "")
        for imp in fi.imports:
            if index.module_file(imp["module"], path) != c.change.path:
                continue
            for original in imp["names"].values():
                if original not in gone or (original == "default" and "require(" in code):
                    continue
                line = next((i for i, t in enumerate(code.split("\n"), 1)
                             if imp["module"] in t and (original in t or original == "default")), 0) or \
                    next((i for i, t in enumerate(code.split("\n"), 1) if re.search(rf"\b{re.escape(original)}\b", t)), 1)
                new = [n for n in has - had if difflib.SequenceMatcher(None, n, original).ratio() > 0.5]
                hint = f" It now exports `{new[0]}`." if len(new) == 1 else ""
                out.append(Located(path, _finding(
                    "removed-export", "high", line, f"`{original}` is no longer exported",
                    f"This file imports `{original}` from {c.change.path}, but this change removed that export.{hint}",
                    f"{c.change.path} exported `{original}` before the change and does not export it now",
                    quote=_line(code, line), related=[f"{c.change.path}:{_first_touched(c)}"])))
    return _cap(_unique(out))


# import name -> name on PyPI, where the two differ
PYPI = {"yaml": "pyyaml", "cv2": "opencv-python", "PIL": "pillow", "sklearn": "scikit-learn", "skimage": "scikit-image",
        "bs4": "beautifulsoup4", "dotenv": "python-dotenv", "dateutil": "python-dateutil", "jwt": "pyjwt", "github": "pygithub",
        "git": "gitpython", "psycopg2": "psycopg2-binary", "MySQLdb": "mysqlclient", "Crypto": "pycryptodome", "OpenSSL": "pyopenssl",
        "serial": "pyserial", "docx": "python-docx", "pptx": "python-pptx", "fitz": "pymupdf", "magic": "python-magic",
        "jose": "python-jose", "multipart": "python-multipart", "socks": "pysocks", "usb": "pyusb", "zmq": "pyzmq",
        "win32api": "pywin32", "win32con": "pywin32", "attr": "attrs", "pkg_resources": "setuptools", "ldap": "python-ldap",
        "telegram": "python-telegram-bot", "discord": "discord.py", "slugify": "python-slugify", "websocket": "websocket-client",
        "rest_framework": "djangorestframework", "corsheaders": "django-cors-headers", "environ": "django-environ",
        "flask_cors": "flask-cors", "flask_sqlalchemy": "flask-sqlalchemy", "faiss": "faiss-cpu", "tree_sitter": "tree-sitter"}
PY_MANIFEST = re.compile(r"(^|/)([^/]*requirements[^/]*\.(txt|in)|requirements/.+\.(txt|in)|pyproject\.toml|setup\.py|setup\.cfg|"
                         r"tox\.ini|noxfile\.py|Pipfile|environment\.ya?ml)$")
NOT_SHIPPED = re.compile(r"(?i)(^|/)(examples?|samples?|demos?|docs?|tutorials?|benchmarks?|scripts)/")


def _norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def declared_python(manifests: dict[str, str]) -> set[str] | None:
    """Normalised package names in the dependency files; None when one of them points somewhere this cannot follow."""
    names: set[str] = set()
    req = re.compile(r"^\s*([A-Za-z0-9][\w.\-]*)")
    for path, text in manifests.items():
        file = PurePosixPath(path).name
        if file == "pyproject.toml":
            try:
                data = tomllib.loads(text)
            except tomllib.TOMLDecodeError:
                return None
            project = data.get("project", {})
            if "dependencies" in project.get("dynamic", []) and not any(p.endswith((".txt", ".in")) for p in manifests):
                return None
            groups = [project.get("dependencies", []), *project.get("optional-dependencies", {}).values(),
                      *[g for g in data.get("dependency-groups", {}).values()]]
            names.update(_norm(m.group(1)) for g in groups for r in g if isinstance(r, str) and (m := req.match(r)))
            poetry = data.get("tool", {}).get("poetry", {})
            tables = [poetry.get("dependencies", {}), poetry.get("dev-dependencies", {}),
                      *[g.get("dependencies", {}) for g in poetry.get("group", {}).values()]]
            names.update(_norm(k) for t in tables for k in t)
            if project.get("name"):
                names.add(_norm(project["name"]))
        elif file == "Pipfile":
            try:
                data = tomllib.loads(text)
            except tomllib.TOMLDecodeError:
                return None
            names.update(_norm(k) for t in ("packages", "dev-packages") for k in data.get(t, {}))
        elif file.endswith((".txt", ".in")):
            for line in text.split("\n"):
                line = line.split("#")[0].strip()
                if line.startswith(("-r", "--requirement", "-c", "--constraint")):
                    continue                                   # the other file is read too when it is in the repository
                egg = re.search(r"#egg=([\w.\-]+)|/([\w.\-]+?)(?:\.git)?(?:@|$)", line) if "://" in line else None
                m = req.match(line)
                if egg:
                    names.add(_norm(egg.group(1) or egg.group(2)))
                elif m:
                    names.add(_norm(m.group(1)))
        else:                                                  # setup.py, setup.cfg, tox.ini ...: any word may be a package
            names.update(_norm(x) for x in re.findall(r"[A-Za-z][\w.\-]+", text))
    return names


def _distributions(module: str) -> set[str]:
    """Packages that provide this import name: the table above, and what is installed next to this program."""
    try:
        installed = importlib.metadata.packages_distributions().get(module, [])
    except Exception:                                          # broken metadata of an unrelated package
        installed = []
    return {_norm(x) for x in [module, PYPI.get(module, module), *installed]}


def missing_python_packages(c: Changed, index: RepoIndex, manifests: dict[str, str]) -> list[Located]:
    tree = _tree(c.new)
    before = _tree(c.old) if c.old else None
    names = declared_python(manifests) if manifests else None
    if tree is None or names is None or NOT_SHIPPED.search(c.change.path):
        return []

    def imported(t: ast.Module) -> dict[str, int]:
        """Packages imported when the module loads. Imports inside a function, try/except or `if TYPE_CHECKING` are
        optional on purpose."""
        skip = {id(x) for n in ast.walk(t) if isinstance(n, (ast.Try, ast.FunctionDef, ast.AsyncFunctionDef))
                or (isinstance(n, ast.If) and "TYPE_CHECKING" in ast.unparse(n.test)) for s in n.body for x in ast.walk(s)}
        out: dict[str, int] = {}
        for n in ast.walk(t):
            if id(n) in skip:
                continue
            if isinstance(n, ast.Import):
                for a in n.names:
                    out.setdefault(a.name, n.lineno)
            elif isinstance(n, ast.ImportFrom) and not n.level and n.module:
                out.setdefault(n.module, n.lineno)
        return out
    known = {m.split(".")[0] for m in imported(before)} if before else set()
    local = {p for path in index.files for p in (*PurePosixPath(path).parts[:-1], PurePosixPath(path).stem)}
    where = ", ".join(sorted(manifests))[:120]
    out = []
    for module, line in imported(tree).items():
        top = module.split(".")[0]
        if top in known or top in sys.stdlib_module_names or top in local or top == "__future__":
            continue
        known.add(top)
        namespace = _norm(module)                              # google.cloud.storage is google-cloud-storage
        if _distributions(top) & names or any(namespace.startswith(n) or n.startswith(_norm(top) + "-") for n in names if "-" in n):
            continue
        package = PYPI.get(top, top)
        out.append(Located(c.change.path, _finding(
            "undeclared-package", "medium", line, f"`{top}` is not in the dependency files",
            f"This change imports `{top}`, but {'no dependency file lists' if len(manifests) > 1 else where + ' does not list'} `{package}`. "
            "The import works only where another package happens to bring it in.", f"checked: {where}", status="supported",
            quote=_line(c.new, line), related=[sorted(manifests)[0]])))
    return out


NODE = set("assert async_hooks buffer child_process cluster console constants crypto dgram diagnostics_channel dns domain events fs "
           "http http2 https inspector module net os path perf_hooks process punycode querystring readline repl stream "
           "string_decoder sys test timers tls trace_events tty url util v8 vm wasi worker_threads zlib".split())
JS_IMPORT = re.compile(r"""(?m)^\s*(?:import\s+(?!type\b)(?:[^'"();]*?\s+from\s+)?|export\s+[^'"();]*?\s+from\s+|(?:const|let|var)\s+[^=]+=\s*require\(\s*)['"]([^'"]+)['"]""")


def missing_js_packages(c: Changed, manifests: dict[str, str]) -> list[Located]:
    """`manifests`: every package.json of the repository."""
    folder = PurePosixPath(c.change.path).parent
    own = [m for m in manifests if PurePosixPath(m).parent == folder or PurePosixPath(m).parent in folder.parents]
    if not own:
        return []
    names: set[str] = set()
    for path, text in manifests.items():
        try:
            data = json.loads(text)
        except ValueError:
            return []
        if not isinstance(data, dict):
            return []
        names.add(str(data.get("name", "")))                   # another package of the same workspace
        if path in own:
            for t in ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies"):
                names.update(data.get(t) or {})
            names.update(k.rstrip("/*") for k in data.get("imports") or {})
    before = {m for m in JS_IMPORT.findall(c.old)}
    out = []
    for m in JS_IMPORT.finditer(c.new):
        spec = m.group(1)
        if spec in before or spec.startswith((".", "/", "@/", "~", "#", "$", "node:", "http:", "https:", "virtual:", "bun:")):
            continue
        name = "/".join(spec.split("/")[:2]) if spec.startswith("@") else spec.split("/")[0]
        if name in names or name in NODE or f"@types/{name}" in names and c.change.path.endswith((".ts", ".tsx")):
            continue
        names.add(name)
        line = c.new.count("\n", 0, m.start(1)) + 1
        out.append(Located(c.change.path, _finding(
            "undeclared-package", "medium", line, f"`{name}` is not in package.json",
            f"This change imports `{name}`, but {own[-1]} does not list it. The import fails after a clean install.",
            f"checked: {', '.join(sorted(own))}", status="supported", quote=_line(c.new, line), related=[own[-1]])))
    return out


PY_ROUTE = re.compile(r"""@\s*[\w.]+\.(route|get|post|put|patch|delete|head|options|websocket|api_route)\(\s*(?:path\s*=\s*)?[rf]?["']([^"']*)["']""")
JS_ROUTE = re.compile(r"""\b(?:app|router|server|api|\w+Router)\.(get|post|put|patch|delete|all|use)\(\s*["'`](/[^"'`]*)["'`]\s*,""")
STRING = re.compile(r"""["'`]((?:https?://[^/"'`\s]+)?/[^"'`\s]*)["'`]""")
PREFIX = re.compile(r"""(?:url_)?prefix\s*=\s*["'](/[^"']*)["']|\.use\(\s*["'`](/[^"'`]+)["'`]""")


def routes_of(code: str, language: str) -> dict[str, int]:
    """Route path -> line, for Flask/FastAPI/Starlette-style decorators and Express-style calls."""
    pattern = PY_ROUTE if language == "python" else JS_ROUTE if language in JS else None
    if pattern is None:
        return {}
    return {m.group(2): code.count("\n", 0, m.start()) + 1 for m in pattern.finditer(code) if m.group(1) != "use"}


def _route_regex(route: str) -> re.Pattern[str]:
    """`/users/{id}`, `/users/<int:id>` and `/users/:id` match any value, and also the same pattern written elsewhere."""
    parts = re.split(r"(\{[^}]*\}|<[^>]*>|:[A-Za-z_]\w*)", route.rstrip("/") or "/")
    return re.compile("".join(r"[^/?#]+" if i % 2 else re.escape(p) for i, p in enumerate(parts)) + r"/?(?:[?#].*)?\Z")


def removed_routes(changes: list[Changed], index: RepoIndex) -> list[Located]:
    """Requests for a route that this change removed or renamed. Only when no route of the repository serves the path."""
    lang = {c.change.path: language_of(c.change.path) for c in changes}
    now = {r for path, code in index.sources.items() for r in routes_of(code, language_of(path))}
    alive = [_route_regex(r) for r in now]
    prefixes = {p.rstrip("/") for code in index.sources.values() for m in PREFIX.findall(code) for p in m if p}
    out: list[Located] = []
    for c in changes:
        language = lang[c.change.path] if c.new else language_of(c.change.old_path)
        gone = {r: n for r, n in routes_of(c.old, language).items() if r not in now and len(r) > 2 and r.startswith("/")}
        added = [r for r in routes_of(c.new, language) if r not in routes_of(c.old, language)]
        found: list[Located] = []
        for route in gone:
            regex = _route_regex(route)
            for path, code in index.sources.items():
                served = set(routes_of(code, language_of(path)).values())
                for m in STRING.finditer(code):
                    line = code.count("\n", 0, m.start()) + 1
                    if line in served or _line(code, line).lstrip().startswith(("#", "//", "*")):
                        continue
                    target = re.sub(r"^https?://[^/]+", "", m.group(1))
                    bare = next((target[len(p):] for p in sorted(prefixes, key=len, reverse=True)
                                 if p and target.startswith(p + "/") and regex.match(target[len(p):])), target)
                    if not regex.match(bare) or any(a.match(bare) or a.match(target) for a in alive):
                        continue
                    hint = f" The change adds `{added[0]}`." if len(added) == 1 else ""
                    test = bool(re.search(r"(^|/)(tests?|__tests__|spec)/|(^|/)test_|[._](test|spec)\.", path))
                    found.append(Located(path, _finding(
                        "removed-route", "medium", line, f"Route `{route}` no longer exists",
                        f"This {'test' if test else 'code'} still requests `{m.group(1)}`, but this change removed the route `{route}` from "
                        f"{c.change.path if c.new else c.change.old_path}.{hint} The request gets a 404.",
                        "no route in the repository serves this path after the change", status="supported", quote=_line(code, line),
                        related=[f"{c.change.path}:{_first_touched(c)}"])))
        out += _cap(_unique(found))
    return out


ALEMBIC = re.compile(r"""op\.add_column\(\s*["'](\w+)["']\s*,\s*(?:sa\.|sqlalchemy\.)?Column\(\s*["'](\w+)["']""")
BATCH = re.compile(r"""batch_alter_table\(\s*["'](\w+)["'][^)]*\)\s*as\s+(\w+)""")
SQL_ADD = re.compile(r"""(?is)alter\s+table\s+(?:if\s+exists\s+)?(?:only\s+)?["`\[]?(?:\w+["`\]]?\.["`\[]?)?(\w+)["`\]]?\s+add\s+(?:column\s+)?(?:if\s+not\s+exists\s+)?["`\[]?(\w+)["`\]]?""")
SQL_NOT_COLUMN = {"constraint", "primary", "foreign", "unique", "index", "check", "key", "column", "partition"}


def new_columns(c: Changed) -> list[tuple[str, str, int]]:
    """(table, column, line) that the added lines of a migration create."""
    text = "\n".join(line if n in c.change.added else "" for n, line in enumerate(c.new.split("\n"), 1))
    found = [(m.group(1), m.group(2), text.count("\n", 0, m.start()) + 1) for p in (ALEMBIC, SQL_ADD) for m in p.finditer(text)]
    for b in BATCH.finditer(c.new):
        found += [(b.group(1), m.group(1), text.count("\n", 0, m.start()) + 1)
                  for m in re.finditer(rf"""{b.group(2)}\.add_column\(\s*(?:sa\.)?Column\(\s*["'](\w+)["']""", text)]
    return [x for x in dict.fromkeys(found) if x[1].lower() not in SQL_NOT_COLUMN]


def missing_model_columns(c: Changed, index: RepoIndex) -> list[Located]:
    """SQLAlchemy model classes (`__tablename__`) that lack a column which a migration of this change adds. Django writes
    its migrations from the models, so the two cannot differ this way there."""
    if not re.search(r"(?i)migrat|alembic|versions/|\.sql$", c.change.path) or not c.new:
        return []
    down = c.new.find("def downgrade")
    limit = c.new.count("\n", 0, down) + 1 if down >= 0 else 10**9
    out = []
    for table, column, line in new_columns(c):
        if line > limit:
            continue
        for path, code in index.sources.items():
            if language_of(path) != "python" or path == c.change.path or "__tablename__" not in code:
                continue
            tree = _tree(code)
            for cls in (n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)) if tree else ():
                named = any(isinstance(s, ast.Assign) and any(t == "__tablename__" for x in s.targets for t in _targets(x))
                            and isinstance(s.value, ast.Constant) and s.value.value == table for s in cls.body)
                if not named or "automap" in code or "autoload" in code or re.search(rf"\b{re.escape(column)}\b", ast.unparse(cls)):
                    continue
                bases = [ast.unparse(b) for b in cls.bases]    # a mixin defined in the same file may bring the column
                if any(re.search(rf"\b{re.escape(column)}\b", ast.unparse(n)) for n in ast.walk(tree)
                       if isinstance(n, ast.ClassDef) and n.name in bases):
                    continue
                out.append(Located(path, _finding(
                    "missing-column", "medium", cls.lineno, f"Model lacks the new column `{column}`",
                    f"{c.change.path} adds `{column}` to the table `{table}`, but the class `{cls.name}` does not have it, so the "
                    "application cannot read or write the new column.", f"`{column}` does not appear in class {cls.name}",
                    status="supported", quote=_line(code, cls.lineno), related=[f"{c.change.path}:{line}"])))
    return _cap(_unique(out))


def one_per_package(items: list[Located]) -> list[Located]:
    """A package missing from the dependency files is one problem, however many files import it."""
    first: dict[str, Located] = {}
    out = []
    for x in items:
        if x.finding.rule_id != "crossfile:undeclared-package":
            out.append(x)
        elif x.finding.title in first:
            first[x.finding.title].finding.related.append(f"{x.path}:{x.finding.line}")
        else:
            first[x.finding.title] = x
            out.append(x)
    return out


def conflict_markers(change: FileChange) -> list[Located]:
    lines = change.conflict_markers()
    if not lines:
        return []
    f = _finding("conflict-marker", "high", lines[0], "Merge conflict was not resolved",
                 f"The change contains merge-conflict markers (line{'s' if len(lines) > 1 else ''} {', '.join(map(str, lines[:6]))}). "
                 "The file still holds both versions of the code.", "conflict markers in added lines")
    f.end_line = lines[0]
    return [Located(change.path, f)]


def check(changes: list[FileChange], read: Read, before: Read, index: RepoIndex | None,
          manifests: dict[str, str] | None = None) -> list[Located]:
    """All checks for one change. `index`: the repository after the change; None = only what the diff alone shows."""
    out = [x for c in changes if not c.binary for x in conflict_markers(c)]
    if index is None:
        return out
    manifests = manifests or {}
    py = {p: t for p, t in manifests.items() if not p.endswith("package.json")}
    js = {p: t for p, t in manifests.items() if p.endswith("package.json")}
    done: list[Changed] = []
    for change in changes:
        if change.binary or change.status in ("mode", "unmerged", "copied"):
            continue
        c = Changed(change, (before(change.old_path) or "") if change.old_path else "",
                    (read(change.path) or "") if change.status != "deleted" else "")
        done.append(c)
        language = language_of(change.path)
        if language == "python":
            if change.status in ("deleted", "renamed"):
                out += removed_module(c, index)
            if c.old and c.new:
                out += removed_names(c, index) + changed_signatures(c, index)
            if c.new:
                out += missing_python_packages(c, index, py)
        elif language in JS:
            if c.old and c.new:
                out += removed_exports(c, index)
            if c.new:
                out += missing_js_packages(c, js)
        out += missing_model_columns(c, index)
    return one_per_package(out) + removed_routes(done, index)


def describe_changes(changes: list[FileChange], read: Read, before: Read) -> dict[str, str]:
    """One line per file about functions it renamed, removed or gave other parameters: told to the agents that review
    files using them."""
    out: dict[str, str] = {}
    for change in changes:
        if change.binary or language_of(change.path) != "python" or not change.old_path:
            continue
        old, new = before(change.old_path) or "", (read(change.path) or "") if change.status != "deleted" else ""
        a, b = _tree(old), _tree(new)
        if a is None or b is None:
            continue
        fa, fb = _functions(a), _functions(b)
        notes = []
        for name, (fn, cls) in fa.items():
            if name not in fb:
                to = likely_new_name(name, old, new) if not cls else ""
                notes.append(f"{name} renamed to {to}" if to else f"{name} removed")
            else:
                x, y = signature(fn, bool(cls)), signature(fb[name][0], bool(cls))
                if x and y and x != y:
                    notes.append(f"{name}{x.text()} is now {name}{y.text()}")
        if notes:
            out[change.path] = "; ".join(notes)[:600]
    return out


__all__ = ["AGENT", "Located", "check", "describe_changes"]
