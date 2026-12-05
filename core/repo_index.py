"""Repository intelligence: symbol index, imports, call graph and cross-file retrieval.

- Files: code files under the repo folder, skipping dependency/build folders, files over 200 KB, and a secret-file
  deny-list (.env*, keys and certificates, credential/secret files, files containing a private key block).
  Secrets are never read into the index, the prompts or the UI.
- Parsing: Python with the ast module; JavaScript/TypeScript/Go/Java with tree-sitter when the optional
  `tree-sitter-language-pack` is installed, otherwise with regular expressions. The parser used is recorded.
- Incremental: each file's parse result is cached on disk by content hash (core/cache.py, kind "index"), so an
  unchanged file is never parsed twice. Stats report how many files were parsed vs. taken from the cache.
- Call graph: calls are resolved through imports first (from x import y, import x as m, relative JS imports),
  then to a unique definition with that name elsewhere in the repository. Ambiguous names are not guessed.
- Cross-file retrieval for the reviewed file: definitions it calls in other files, then functions in other files
  that call it (impact), then the hybrid RAG results, all within a character budget (REPO_CONTEXT_CHARS).
  Retrieved code is untrusted data: prompts label it as context only.
"""
import ast
import hashlib
import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from core import cache
from core.code_utils import is_reviewable, language_of
from core.models import ContextChunk

log = logging.getLogger(__name__)
INDEX_VERSION = "repo-index-v1"
SKIP_DIRS = {".git", "node_modules", "venv", ".venv", "env", "__pycache__", "dist", "build", ".mypy_cache",
             ".pytest_cache", ".tox", ".idea", ".vscode", "target", "vendor", "coverage", ".next", "out", "bin", "obj"}
MAX_FILES = 400
MAX_FILE_BYTES = 200_000
DENY = re.compile(
    r"(?i)(^|/)(\.env(\..*)?|.*\.(pem|key|crt|cer|der|p12|pfx|jks|keystore|kdbx|tfstate|tfvars|gpg|asc)|"
    r"id_(rsa|dsa|ecdsa|ed25519)(\.pub)?|\.npmrc|\.pypirc|\.netrc|\.htpasswd|\.git-credentials|"
    r"credentials(\.\w+)?|.*secrets?(\.\w+)?|service[-_]?account.*\.json)$")
PRIVATE_KEY = re.compile(r"-----BEGIN (?:[A-Z ]+ )?PRIVATE KEY-----")
KEYWORDS = {"if", "for", "while", "switch", "catch", "return", "function", "typeof", "new", "super", "sizeof",
            "print", "len", "range", "str", "int", "float", "list", "dict", "set", "tuple", "isinstance", "super",
            "func", "make", "append", "panic", "defer", "go", "select", "require", "import", "await", "yield",
            "elif", "with", "assert", "not", "and", "or", "in", "is", "lambda", "class", "def", "this", "self"}


def is_denied(rel: str) -> bool:
    return bool(DENY.search(rel.replace("\\", "/")))


def should_index(rel: str, path: Path) -> bool:
    parts = PurePosixPath(rel).parts
    if any(p in SKIP_DIRS for p in parts) or is_denied(rel) or not is_reviewable(rel):
        return False
    try:
        return path.stat().st_size <= MAX_FILE_BYTES
    except OSError:
        return False


@dataclass
class Symbol:
    name: str            # qualified: function, Class, Class.method
    kind: str            # function | class | method
    start: int
    end: int
    calls: list[str] = field(default_factory=list)   # raw callee names: "f", "mod.f", "obj.method"


@dataclass
class FileIndex:
    path: str
    sha: str
    language: str
    parser: str
    symbols: list[Symbol] = field(default_factory=list)
    imports: list[dict] = field(default_factory=list)   # {"module", "names": {local: original}, "alias", "level"}
    module_calls: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {"path": self.path, "sha": self.sha, "language": self.language, "parser": self.parser,
                "symbols": [s.__dict__ for s in self.symbols], "imports": self.imports,
                "module_calls": self.module_calls}

    @staticmethod
    def from_dict(d: dict) -> "FileIndex":
        return FileIndex(path=d["path"], sha=d["sha"], language=d["language"], parser=d["parser"],
                         symbols=[Symbol(**s) for s in d["symbols"]], imports=d["imports"],
                         module_calls=d.get("module_calls", []))


# ---------------- Python ----------------

def _call_name(node: ast.Call) -> str | None:
    f = node.func
    if isinstance(f, ast.Name):
        return f.id
    if isinstance(f, ast.Attribute):
        base = f.value.id if isinstance(f.value, ast.Name) else ""
        return f"{base}.{f.attr}" if base else f".{f.attr}"
    return None


def _calls_in(node: ast.AST) -> list[str]:
    out = []
    for n in ast.walk(node):
        if isinstance(n, ast.Call):
            name = _call_name(n)
            if name and name.split(".")[-1] not in KEYWORDS:
                out.append(name)
    return list(dict.fromkeys(out))


def parse_python(path: str, source: str, sha: str) -> FileIndex:
    fi = FileIndex(path=path, sha=sha, language="python", parser="ast")
    try:
        tree = ast.parse(source)
    except SyntaxError:
        fi.parser = "ast (syntax error)"
        return fi
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            fi.symbols.append(Symbol(node.name, "function", node.lineno, node.end_lineno or node.lineno, _calls_in(node)))
        elif isinstance(node, ast.ClassDef):
            fi.symbols.append(Symbol(node.name, "class", node.lineno, node.end_lineno or node.lineno, []))
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    fi.symbols.append(Symbol(f"{node.name}.{item.name}", "method", item.lineno,
                                             item.end_lineno or item.lineno, _calls_in(item)))
        elif isinstance(node, ast.Import):
            for a in node.names:
                fi.imports.append({"module": a.name, "names": {}, "alias": a.asname or a.name, "level": 0})
        elif isinstance(node, ast.ImportFrom):
            fi.imports.append({"module": node.module or "", "names": {a.asname or a.name: a.name for a in node.names},
                               "alias": "", "level": node.level})
        else:
            fi.module_calls += _calls_in(node)
    fi.module_calls = list(dict.fromkeys(fi.module_calls))
    return fi


# ---------------- other languages: tree-sitter (optional) or regex ----------------

TS_LANG = {"javascript": "javascript", "typescript": "typescript", "go": "go", "java": "java"}
TS_SYMBOLS = {"function_declaration", "method_definition", "method_declaration", "class_declaration",
              "generator_function_declaration", "interface_declaration", "type_declaration"}
TS_CALLS = {"call_expression", "method_invocation", "new_expression"}


def _ts_parser(language: str):
    if os.getenv("REPO_INDEX_TREE_SITTER", "true").lower() not in ("1", "true", "yes"):
        return None
    try:
        from tree_sitter_language_pack import get_parser
        return get_parser(TS_LANG[language])
    except Exception:  # noqa: BLE001 - optional dependency, grammar may be missing
        return None


def _ts_text(node, src: bytes) -> str:
    return src[node.start_byte:node.end_byte].decode("utf-8", "replace")


def _ts_callee(node, src: bytes) -> str | None:
    target = node.child_by_field_name("function") or node.child_by_field_name("constructor")
    if node.type == "method_invocation":
        name, obj = node.child_by_field_name("name"), node.child_by_field_name("object")
        if name is None:
            return None
        return (f"{_ts_text(obj, src)}." if obj is not None and obj.type == "identifier" else ".") + _ts_text(name, src)
    if target is None:
        return None
    text = _ts_text(target, src)
    if target.type in ("identifier", "field_identifier"):
        return text
    if target.type in ("member_expression", "selector_expression"):
        parts = re.split(r"\.", text)
        base = parts[0] if re.fullmatch(r"\w+", parts[0]) and len(parts) == 2 else ""
        return f"{base}.{parts[-1]}" if base else f".{parts[-1]}"
    return None


def parse_tree_sitter(path: str, source: str, sha: str, language: str, parser) -> FileIndex:
    fi = FileIndex(path=path, sha=sha, language=language, parser="tree-sitter")
    src = source.encode("utf-8")
    tree = parser.parse(src)

    def calls_under(node) -> list[str]:
        out, stack = [], [node]
        while stack:
            n = stack.pop()
            if n.type in TS_CALLS:
                c = _ts_callee(n, src)
                if c and c.split(".")[-1] not in KEYWORDS:
                    out.append(c)
            stack.extend(reversed(n.children))
        return list(dict.fromkeys(out))

    def visit(node, cls: str = ""):
        for child in node.children:
            t = child.type
            name_node = child.child_by_field_name("name")
            if t in TS_SYMBOLS and name_node is not None:
                name = _ts_text(name_node, src)
                if t in ("class_declaration", "interface_declaration", "type_declaration"):
                    fi.symbols.append(Symbol(name, "class", child.start_point[0] + 1, child.end_point[0] + 1, []))
                    visit(child.child_by_field_name("body") or child, name)
                    continue
                kind = "method" if cls or t in ("method_definition", "method_declaration") else "function"
                if t == "method_declaration" and language == "go":
                    recv = child.child_by_field_name("receiver")
                    m = re.search(r"\*?(\w+)\s*\)", _ts_text(recv, src)) if recv is not None else None
                    cls_name = m.group(1) if m else ""
                    qual = f"{cls_name}.{name}" if cls_name else name
                else:
                    qual = f"{cls}.{name}" if cls else name
                fi.symbols.append(Symbol(qual, kind, child.start_point[0] + 1, child.end_point[0] + 1, calls_under(child)))
            elif t in ("lexical_declaration", "variable_declaration"):
                for d in child.children:
                    value = d.child_by_field_name("value") if d.type == "variable_declarator" else None
                    if value is not None and value.type in ("arrow_function", "function_expression", "function"):
                        fi.symbols.append(Symbol(_ts_text(d.child_by_field_name("name"), src), "function",
                                                 child.start_point[0] + 1, child.end_point[0] + 1, calls_under(value)))
                    elif value is not None:
                        fi.module_calls += calls_under(value)
            elif t in ("export_statement", "class_body", "declaration_list", "program", "source_file"):
                visit(child, cls)
            elif t in ("import_statement", "import_declaration"):
                _ts_import(child, src, fi, language)
            elif not cls:
                fi.module_calls += calls_under(child)
    visit(tree.root_node)
    fi.module_calls = list(dict.fromkeys(fi.module_calls))
    if language in ("javascript", "typescript"):
        _regex_imports(source, fi, language, only_require=True)  # require() is a call, not an import statement
    return fi


def _ts_import(node, src: bytes, fi: FileIndex, language: str) -> None:
    text = _ts_text(node, src)
    if language in ("javascript", "typescript"):
        m = re.search(r"from\s+['\"]([^'\"]+)['\"]|^import\s+['\"]([^'\"]+)['\"]", text)
        if m:
            fi.imports.append({"module": m.group(1) or m.group(2), "names": _js_names(text), "alias": "", "level": 0})
    elif language == "go":
        for path in re.findall(r"\"([^\"]+)\"", text):
            fi.imports.append({"module": path, "names": {}, "alias": path.rsplit("/", 1)[-1], "level": 0})
    elif language == "java":
        m = re.search(r"import\s+(?:static\s+)?([\w.]+)", text)
        if m:
            fi.imports.append({"module": m.group(1), "names": {m.group(1).rsplit(".", 1)[-1]: m.group(1).rsplit(".", 1)[-1]},
                               "alias": "", "level": 0})


def _js_names(text: str) -> dict[str, str]:
    names: dict[str, str] = {}
    braces = re.search(r"\{([^}]*)\}", text)
    if braces:
        for part in braces.group(1).split(","):
            bits = part.strip().split(" as ")
            if bits[0].strip():
                names[(bits[-1] if len(bits) > 1 else bits[0]).strip()] = bits[0].strip()
    default = re.match(r"\s*(?:import|const|let|var)\s+(\w+)\s*(?:,|from|=)", text)
    if default and default.group(1) not in ("type",):
        names.setdefault(default.group(1), "default")
    return names


FUNC_PATTERNS = {
    "javascript": re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s*\*?\s*(\w+)\s*\(|"
                             r"^\s*(?:export\s+)?(?:const|let|var)\s+(\w+)\s*=\s*(?:async\s+)?(?:function\b|\([^)]*\)\s*=>|\w+\s*=>)"),
    "go": re.compile(r"^func\s+(?:\(\s*\w+\s+\*?(\w+)\s*\)\s*)?(\w+)\s*\("),
    "java": re.compile(r"^\s*(?:(?:public|private|protected|static|final|synchronized|abstract)\s+)+[\w<>\[\],\s]+?\s+(\w+)\s*\([^;]*$"),
}
FUNC_PATTERNS["typescript"] = FUNC_PATTERNS["javascript"]
CALL = re.compile(r"(?:\b([A-Za-z_]\w*)\s*\.\s*)?\b([A-Za-z_]\w*)\s*\(")


def _block_end(lines: list[str], i: int) -> int:
    depth, seen = 0, False
    for j in range(i, len(lines)):
        depth += lines[j].count("{") - lines[j].count("}")
        seen = seen or "{" in lines[j]
        if seen and depth <= 0:
            return j + 1
    return min(len(lines), i + 1)


def _regex_imports(source: str, fi: FileIndex, language: str, only_require: bool = False) -> None:
    if language in ("javascript", "typescript"):
        if not only_require:
            for m in re.finditer(r"(?m)^\s*import\s+(.*?)\s*from\s+['\"]([^'\"]+)['\"]", source):
                fi.imports.append({"module": m.group(2), "names": _js_names("import " + m.group(1) + " from"),
                                   "alias": "", "level": 0})
        for m in re.finditer(r"(?m)^\s*(?:const|let|var)\s+(.+?)\s*=\s*require\(\s*['\"]([^'\"]+)['\"]\s*\)", source):
            fi.imports.append({"module": m.group(2), "names": _js_names("const " + m.group(1) + " ="), "alias": "", "level": 0})
    elif language == "go" and not only_require:
        block = re.search(r"(?s)import\s*\((.*?)\)", source)
        paths = re.findall(r"\"([^\"]+)\"", block.group(1)) if block else re.findall(r"(?m)^import\s+\"([^\"]+)\"", source)
        for p in paths:
            fi.imports.append({"module": p, "names": {}, "alias": p.rsplit("/", 1)[-1], "level": 0})


def parse_regex(path: str, source: str, sha: str, language: str) -> FileIndex:
    fi = FileIndex(path=path, sha=sha, language=language, parser="regex")
    pattern = FUNC_PATTERNS.get(language)
    lines = source.split("\n")
    covered: set[int] = set()
    if pattern:
        for i, line in enumerate(lines):
            m = pattern.match(line)
            if not m:
                continue
            groups = [g for g in m.groups() if g]
            if not groups or groups[-1] in KEYWORDS:
                continue
            name = ".".join(groups) if language == "go" and len(groups) == 2 else groups[-1]
            end = _block_end(lines, i)
            body = "\n".join(lines[i + 1:end]) if "{" in line else "\n".join(lines[i:end])
            calls = [f"{b}.{c}" if b else c for b, c in CALL.findall(body) if c not in KEYWORDS]
            fi.symbols.append(Symbol(name, "method" if "." in name else "function", i + 1, end,
                                     list(dict.fromkeys(calls))))
            covered.update(range(i, end))
    rest = "\n".join(l for i, l in enumerate(lines) if i not in covered)
    fi.module_calls = list(dict.fromkeys(f"{b}.{c}" if b else c for b, c in CALL.findall(rest) if c not in KEYWORDS))
    _regex_imports(source, fi, language)
    return fi


def parse_file(path: str, source: str, sha: str | None = None) -> FileIndex:
    sha = sha or hashlib.sha256(source.encode("utf-8", "replace")).hexdigest()
    language = language_of(path)
    if language == "python":
        return parse_python(path, source, sha)
    if language in TS_LANG:
        parser = _ts_parser(language)
        if parser is not None:
            try:
                return parse_tree_sitter(path, source, sha, language, parser)
            except Exception as e:  # noqa: BLE001 - fall back to regex on any parser problem
                log.info("tree-sitter failed on %s (%s); using regex", path, str(e)[:80])
    return parse_regex(path, source, sha, language)


# ---------------- repository index ----------------

@dataclass
class RepoIndex:
    root: str
    files: dict[str, FileIndex] = field(default_factory=dict)
    sources: dict[str, str] = field(default_factory=dict)
    stats: dict = field(default_factory=dict)
    edges: list[tuple[str, str]] = field(default_factory=list)   # ("path::Symbol", "path::Symbol")

    # ---- lookups ----
    def module_file(self, module: str, from_path: str, level: int = 0) -> str | None:
        """Repo file for a Python module name or a relative JS/TS path, if it is in the repository."""
        if not module and not level:
            return None
        if module.startswith("."):  # JS/TS relative import
            base = PurePosixPath(from_path).parent
            target = os.path.normpath(str(base / module)).replace("\\", "/")
            for cand in (target, *(target + e for e in (".js", ".ts", ".jsx", ".tsx", ".mjs")),
                         *(target + "/index" + e for e in (".js", ".ts"))):
                if cand in self.files:
                    return cand
            return None
        parts = module.split(".") if module else []
        if level:
            base = list(PurePosixPath(from_path).parent.parts)
            base = base[:len(base) - (level - 1)] if level > 1 else base
            parts = base + parts
        for cand in ("/".join(parts) + ".py", "/".join(parts) + "/__init__.py"):
            if cand in self.files:
                return cand
        tail = "/".join(parts)  # repo folder may be a sub-folder of the package root
        hits = [p for p in self.files if p.endswith("/" + tail + ".py") or p == tail + ".py"]
        return hits[0] if len(hits) == 1 else None

    def definitions(self, name: str) -> list[tuple[str, Symbol]]:
        return [(p, s) for p, fi in self.files.items() for s in fi.symbols if s.name == name]

    def resolve(self, path: str, call: str) -> tuple[str, Symbol] | None:
        fi = self.files.get(path)
        if fi is None:
            return None
        base, _, attr = call.rpartition(".")
        name = attr or call
        local = {s.name: s for s in fi.symbols}
        if not base and name in local:
            return path, local[name]
        for imp in fi.imports:
            target = None
            if not base and name in imp["names"]:
                target, name = self.module_file(imp["module"], path, imp.get("level", 0)), imp["names"][name]
            elif base and base == imp.get("alias"):
                target = self.module_file(imp["module"], path, imp.get("level", 0))
            elif base and base in imp["names"]:  # from pkg import module; module.f()
                sub = (imp["module"] + "." if imp["module"] else "") + imp["names"][base]
                target = self.module_file(sub, path, imp.get("level", 0))
            if target:
                hit = next((s for s in self.files[target].symbols if s.name == name), None)
                if hit:
                    return target, hit
        if base in ("self", "this") and name:
            owner = next((s.name.split(".")[0] for s in fi.symbols if "." in s.name), None)
            if owner and f"{owner}.{name}" in local:
                return path, local[f"{owner}.{name}"]
        if base or name in KEYWORDS:
            return None  # obj.method(): the receiver type is unknown, do not guess
        defs = [(p, s) for p, s in self.definitions(name) if s.kind != "method"]
        return defs[0] if len(defs) == 1 else None

    def build_edges(self) -> None:
        self.edges = []
        for path, fi in self.files.items():
            for s in fi.symbols:
                for c in s.calls:
                    hit = self.resolve(path, c)
                    if hit and not (hit[0] == path and hit[1].name == s.name):
                        self.edges.append((f"{path}::{s.name}", f"{hit[0]}::{hit[1].name}"))
            for c in fi.module_calls:
                hit = self.resolve(path, c)
                if hit:
                    self.edges.append((f"{path}::<module>", f"{hit[0]}::{hit[1].name}"))
        self.edges = list(dict.fromkeys(self.edges))
        self.stats["edges"] = len(self.edges)

    def callees_of(self, path: str) -> list[tuple[str, str]]:
        return [(a, b) for a, b in self.edges if a.startswith(path + "::") and not b.startswith(path + "::")]

    def callers_of(self, path: str) -> list[tuple[str, str]]:
        return [(a, b) for a, b in self.edges if b.startswith(path + "::") and not a.startswith(path + "::")]

    def chunk(self, ref: str, reason: str, max_chars: int = 1500) -> ContextChunk | None:
        path, _, name = ref.partition("::")
        fi, src = self.files.get(path), self.sources.get(path)
        sym = next((s for s in fi.symbols if s.name == name), None) if fi else None
        if sym is None or src is None:
            return None
        lines = src.split("\n")
        text = "\n".join(lines[sym.start - 1:sym.end])
        if len(text) > max_chars:
            text = text[:max_chars] + "\n... (truncated)"
        return ContextChunk(path=path, start=sym.start, end=sym.end, name=name, text=text, reason=reason)


def build(root: str, extra: dict[str, str] | None = None) -> RepoIndex:
    """Index the repository. `extra` maps a relative path to text that replaces (or adds) that file, e.g. the
    reviewed file as pasted in the UI. Unchanged files come from the file-hash cache."""
    base = Path(root)
    idx = RepoIndex(root=str(base))
    st = {"files": 0, "parsed": 0, "cached": 0, "denied": 0, "skipped": 0, "symbols": 0, "parsers": {}}
    count = 0
    for p in sorted(base.rglob("*")):
        if count >= MAX_FILES:
            st["skipped"] += 1
            continue
        if not p.is_file():
            continue
        rel = p.relative_to(base).as_posix()
        if any(part in SKIP_DIRS for part in PurePosixPath(rel).parts):
            continue
        if is_denied(rel):
            st["denied"] += 1
            continue
        if not should_index(rel, p) or (extra and rel in extra):
            continue
        try:
            text = p.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        if PRIVATE_KEY.search(text):
            st["denied"] += 1
            continue
        count += 1
        _add(idx, rel, text, st)
    for rel, text in (extra or {}).items():
        if not is_denied(rel) and not PRIVATE_KEY.search(text):
            _add(idx, rel.replace("\\", "/"), text, st)
    st["files"] = len(idx.files)
    st["symbols"] = sum(len(f.symbols) for f in idx.files.values())
    idx.stats = st
    idx.build_edges()
    return idx


def _add(idx: RepoIndex, rel: str, text: str, st: dict) -> None:
    sha = hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()
    key = cache.key(INDEX_VERSION, rel, sha)
    hit = cache._get("index", key)
    if hit:
        fi = FileIndex.from_dict(hit)
        st["cached"] += 1
    else:
        fi = parse_file(rel, text, sha)
        cache._put("index", key, fi.to_dict())
        st["parsed"] += 1
    st["parsers"][fi.parser] = st["parsers"].get(fi.parser, 0) + 1
    idx.files[rel] = fi
    idx.sources[rel] = text


def relative_name(filename: str, root: str) -> str:
    """The reviewed file's path inside the repo (absolute or relative input)."""
    name = filename.replace("\\", "/")
    try:
        p = Path(name)
        if p.is_absolute():
            return p.resolve().relative_to(Path(root).resolve()).as_posix()
    except ValueError:
        pass
    return name.removeprefix("./")


def related(index: RepoIndex, path: str, budget_chars: int, rag_chunks: list[ContextChunk] = (),
            max_chunks: int = 8) -> list[ContextChunk]:
    """Cross-file context for the reviewed file within a character budget: what it calls, who calls it, then RAG."""
    out: list[ContextChunk] = []
    seen: set[tuple[str, int]] = set()
    used = 0

    def take(c: ContextChunk | None) -> None:
        nonlocal used
        if c is None or (c.path, c.start) in seen or c.path == path or len(out) >= max_chunks:
            return
        if used + len(c.text) > budget_chars:
            room = budget_chars - used
            if room < 200:
                return
            c = c.model_copy(update={"text": c.text[:room] + "\n... (truncated: context budget)"})
        seen.add((c.path, c.start))
        out.append(c)
        used += len(c.text)

    for caller, callee in index.callees_of(path):
        take(index.chunk(callee, f"called by {caller.split('::')[1]} in this file"))
    for caller, callee in index.callers_of(path):
        take(index.chunk(caller, f"calls {callee.split('::')[1]} defined in this file"))
    for c in rag_chunks:
        take(c.model_copy(update={"reason": c.reason or "similar code (hybrid search)"}))
    return out
