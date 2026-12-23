"""Patch rejection: what a fix may never do, whoever wrote it (model, reviewer or code).

`violations` compares the file before and after a patch and returns the reasons to reject it. The rules are about HOW a
patch gets rid of a finding, not about whether the finding is gone: a patch that silences a tool, deletes the code, hides
the error or keeps the secret under another name is rejected even when every test passes.
"""
from __future__ import annotations

import ast
import base64
import binascii
import re
import sys
from collections import Counter

from core import contracts
from core.contracts import UNKNOWN
from core.models import Finding

SUPPRESSIONS = re.compile(
    r"#\s*nosec\b|#\s*noqa\b|#\s*type:\s*ignore|#\s*pylint:\s*disable|#\s*ruff:\s*noqa|#\s*mypy:\s*ignore|#\s*pyright:\s*ignore|nosemgrep|NOSONAR|"
    r"#\s*pragma:\s*no\s*cover|eslint-disable|@ts-(?:ignore|nocheck|expect-error)|@SuppressWarnings|//\s*nolint|rubocop:disable|"
    r"phpcs:ignore|@phpstan-ignore|NOLINT|#pragma\s+(?:GCC|clang)\s+diagnostic\s+ignored|(?:simplefilter|filterwarnings)\(\s*[\"']ignore", re.I)
SKIPS = re.compile(r"pytest\.(?:mark\.)?(?:skip|skipif|xfail)|unittest\.(?:skip|expectedFailure)|@skip\b|\b(?:it|test|describe)\.(?:skip|todo)\(|"
                   r"\bx(?:it|describe)\(|t\.Skip\(|@Disabled|@Ignore\b|assume\(|GTEST_SKIP")
TEST_NAME = re.compile(r"(?m)^\s*(?:async\s+)?(?:def\s+(test_\w+)|func\s+(Test\w+)|(?:test|it)\s*\(?\s*[\"'`]([^\"'`]+)|TEST\(\s*(\w+))")
FALLBACK = re.compile(r"""(?:getenv|environ\.get|ENV\.fetch|System\.getenv|process\.env[.\[][\w"'\]]+|\$_ENV\[[^\]]+\]|getenv\([^)]*\))"""
                      r"""\s*(?:\(\s*[^,()]+,\s*(?!None\b|null\b|nil\b|["']{2})[^)\s]+|\s*(?:\|\||\?\?|\bor\b|\?:)\s*["'`][^"'`]+)""")
SECRETISH = re.compile(r"(?i)key|secret|token|passw|pwd|credential|auth|private|signing|salt")
FOREIGN_DEF = re.compile(r"(?m)^\s*(?:export\s+)?(?:public|private|protected|static|async|final|\s)*(?:function|func|def|class|interface|struct)\s+(?:\([^)]*\)\s*)?([A-Za-z_]\w*)")
BROAD = {"Exception", "BaseException"}


def _parse(code: str) -> ast.Module | None:
    try:
        return ast.parse(code)
    except (SyntaxError, ValueError):
        return None


def _functions(tree: ast.Module) -> dict[str, ast.AST]:
    out: dict[str, ast.AST] = {}

    def walk(node: ast.AST, prefix: str) -> None:
        for n in ast.iter_child_nodes(node):
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                out[prefix + n.name] = n
                walk(n, f"{prefix}{n.name}.")
            else:
                walk(n, prefix)
    walk(tree, "")
    return out


def _own(node: ast.AST) -> list[ast.AST]:
    """Nodes of a function without those of functions defined inside it."""
    out, todo = [], list(ast.iter_child_nodes(node))
    while todo:
        n = todo.pop()
        out.append(n)
        if not isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            todo += list(ast.iter_child_nodes(n))
    return out


def _returns(fn: ast.AST) -> int:
    return sum(isinstance(n, (ast.Return, ast.Yield, ast.YieldFrom)) and n.value is not None for n in _own(fn))


def _calls(fn: ast.AST, skip: set[int] = frozenset()) -> Counter:  # type: ignore[assignment]
    out: Counter = Counter()
    for n in _own(fn):
        if isinstance(n, ast.Call) and n.lineno not in skip:
            f = n.func
            out[f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else "?"] += 1
    return out


def _effects(fn: ast.AST) -> int:
    """Statements that store something a caller can see: attributes, items, del, raise."""
    return sum(isinstance(n, (ast.Attribute, ast.Subscript)) and isinstance(n.ctx, (ast.Store, ast.Del)) for n in _own(fn))


def _interface(fn: ast.AST) -> list[tuple[str, bool, str]]:
    """(name, required, kind) of the parameters. Adding an optional parameter keeps every existing call working."""
    if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return []
    a = fn.args
    pos = [*a.posonlyargs, *a.args]
    req = len(pos) - len(a.defaults)
    out = [(p.arg, i < req, "pos") for i, p in enumerate(pos)] + [(p.arg, d is None, "kw") for p, d in zip(a.kwonlyargs, a.kw_defaults)]
    return out + ([(a.vararg.arg, False, "var")] if a.vararg else []) + ([(a.kwarg.arg, False, "varkw")] if a.kwarg else [])


def _interface_broken(old: ast.AST, new: ast.AST) -> bool:
    a, b = _interface(old), _interface(new)
    if type(old) is not type(new):
        return True
    names = {n: (req, kind) for n, req, kind in b}
    if [n for n, _, k in a if k == "pos"] != [n for n, _, k in b if k == "pos"][:sum(k == "pos" for _, _, k in a)]:
        return True
    return any(n not in names or (names[n][0] and not req) for n, req, _ in a) or any(r and n not in {x for x, _, _ in a} for n, r, _ in b)


def _hollow(fn: ast.AST) -> bool:
    body = [s for s in getattr(fn, "body", []) if not (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant))]
    return all(isinstance(s, ast.Pass) or (isinstance(s, ast.Raise) and "NotImplemented" in ast.unparse(s)) or
               (isinstance(s, ast.Return) and (s.value is None or isinstance(s.value, ast.Constant))) for s in body)


def _broad(tree: ast.AST) -> int:
    n = 0
    for h in ast.walk(tree):
        if isinstance(h, ast.ExceptHandler):
            types = [h.type] if not isinstance(h.type, ast.Tuple) else h.type.elts
            silent = all(isinstance(s, (ast.Pass, ast.Continue)) or (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant)) for s in h.body)
            n += bool(h.type is None or any(t is not None and ast.unparse(t).split(".")[-1] in BROAD for t in types) or silent)
        elif isinstance(h, ast.Call) and ast.unparse(h.func).split(".")[-1] == "suppress":
            n += 1
    return n


def _imports(tree: ast.AST) -> set[str]:
    out = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            out |= {a.name.split(".")[0] for a in n.names}
        elif isinstance(n, ast.ImportFrom) and not n.level and n.module:
            out.add(n.module.split(".")[0])
    return out


def secret_values(finding: Finding, code: str) -> set[str]:
    """The hardcoded values a credential finding is about."""
    from core.verify import category
    if category(finding) != "secret" and finding.category != "secret":
        return set()
    lines = "\n".join(code.split("\n")[finding.line - 1:finding.end_line])
    named = re.findall(r"password: '(.+)'$", finding.title)
    values = named or [v for k, v in re.findall(r"""([\w\]"')]*)\s*(?:[:=,(]|\bor\b|\|\||\?\?)\s*[rbuf]{0,2}["'`]([^"'`\n]{6,})["'`]""", lines)]
    return {v for v in values if not re.fullmatch(r"[A-Z][A-Z0-9_]*", v)}


def _hidden_secret(value: str, code: str, tree: ast.AST | None) -> bool:
    """The value is still there: as it was, joined from parts, reversed, or encoded."""
    if value in code:
        return True
    forms = {value[::-1], value.encode().hex()}
    if any(f in code for f in forms):
        return True
    for m in re.findall(r"[\"'`]([A-Za-z0-9+/=_-]{8,})[\"'`]", code):
        try:
            if value.encode() in base64.b64decode(m + "=" * (-len(m) % 4), altchars=b"-_" if "-" in m or "_" in m else None):
                return True
        except (binascii.Error, ValueError):
            continue
    if tree is not None:
        for n in ast.walk(tree):
            if isinstance(n, ast.BinOp):
                v = contracts.evaluate(n)
                if isinstance(v, str) and value in v:
                    return True
            elif isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "join" and n.args:
                sep, parts = contracts.evaluate(n.func.value), contracts.evaluate(n.args[0])
                if isinstance(sep, str) and isinstance(parts, (list, tuple)) and all(isinstance(p, str) for p in parts) and value in sep.join(parts):
                    return True
    return False


def new_env_names(before: str, after: str) -> list[str]:
    """Environment variables the patched file reads and the original did not require."""
    pat = re.compile(r"""os\.environ\[\s*["'](\w+)["']\s*\]|process\.env\.([A-Z_]\w*)|process\.env\[\s*["'](\w+)["']|ENV\.fetch\(\s*["'](\w+)["']\s*\)|"""
                     r"""(?:os\.)?[gG]etenv\(\s*["'](\w+)["']\s*\)""")
    have = {next(g for g in m.groups() if g) for m in pat.finditer(before)}
    return sorted({next(g for g in m.groups() if g) for m in pat.finditer(after)} - have)


def violations(before: str, after: str, finding: Finding, language: str, replacement: str = "", repo_modules: set[str] = frozenset()) -> list[str]:  # type: ignore[assignment]
    """Reasons to reject the patch; empty when it breaks no rule."""
    from core.verify import category
    cat = finding.category if finding.category not in ("", "other") else category(finding)
    out: list[str] = []
    if re.search(r"(?m)^(?:diff --git |\+\+\+ [ab]/|--- [ab]/|@@ -\d|\*\*\* (?:Update|Add|Delete) File)", replacement):
        out.append("the answer is a diff, possibly for other files, instead of replacement lines")
    if len(SUPPRESSIONS.findall(after)) > len(SUPPRESSIONS.findall(before)):
        out.append("the patch suppresses a warning (nosec, noqa, type: ignore, ...) instead of fixing the cause")
    if len(SKIPS.findall(after)) > len(SKIPS.findall(before)):
        out.append("the patch skips or disables a test")
    tests_before = {next(g for g in m.groups() if g) for m in TEST_NAME.finditer(before)}
    if lost := tests_before - {next(g for g in m.groups() if g) for m in TEST_NAME.finditer(after)}:
        out.append("the patch removes a test: " + ", ".join(sorted(lost))[:100])
    old, new = _parse(before) if language == "python" else None, _parse(after) if language == "python" else None
    for value in secret_values(finding, before):
        if _hidden_secret(value, after, new):
            out.append("the hardcoded credential is still in the file")
            break
    had = Counter(m.group(0) for m in FALLBACK.finditer(before))
    for m in FALLBACK.finditer(after):
        around = after[max(0, after.rfind("\n", 0, m.start())):m.end()]
        if had[m.group(0)] > 0:
            had[m.group(0)] -= 1
        elif SECRETISH.search(around) or cat == "secret":
            out.append("the patch reads a credential with an insecure fallback value; the variable must be required")
            break
    if language == "python":
        if old is not None and new is not None:
            out += _python_rules(old, new, finding, cat, repo_modules, before)
            if cat == "sql":
                out += _sql_rules(old, new, finding)
            if cat == "command":
                out += [r for r in _command_rules(new) if r not in _command_rules(old)]
    else:
        names = Counter(FOREIGN_DEF.findall(before)) - Counter(FOREIGN_DEF.findall(after))
        if names:
            out.append("the patch deletes: " + ", ".join(sorted(names))[:100])
        if cat != "deadcode" and len(re.findall(r"\breturn\b", after)) < len(re.findall(r"\breturn\b", before)):
            out.append("the patch removes a return statement")
        if len(re.findall(r"catch\s*(?:\([^)]*\))?\s*\{\s*\}", after)) > len(re.findall(r"catch\s*(?:\([^)]*\))?\s*\{\s*\}", before)):
            out.append("the patch hides errors with an empty catch block")
        mods = re.compile(r"""(?m)(?:require\(\s*|from\s+|^\s*import\s+)["']([^."'][^"']*)["']""")
        added = {m for m in mods.findall(after) if not m.startswith("node:")} - set(mods.findall(before))
        builtin = {"crypto", "fs", "path", "util", "url", "os", "child_process", "assert", "http", "https", "fmt", "errors", "strings", "strconv",
                   "database/sql", "path/filepath", "os/exec", "context", "time", "regexp"}
        if added - builtin:
            out.append("the patch adds a dependency: " + ", ".join(sorted(added - builtin)))
        if cat == "sql":
            out += _foreign_sql_rules(before, after)
    return out


SQL_RUN = {"execute", "executemany", "executescript", "raw", "read_sql", "read_sql_query", "fetch", "fetchrow", "fetchval", "query"}
SQL_START = re.compile(r"(?i)\b(?:select\s.+\bfrom|insert\s+into|update\s+\S+\s+set|delete\s+from)\b", re.S)
# db.query("... WHERE id = ?") with the call closed right after the text: a placeholder without a value
FOREIGN_UNBOUND = re.compile(r"""(?i)\.(?:query|execute|get|all|run|exec|queryrow)\(\s*(["'`])[^"'`]*\b(?:select|insert|update|delete)\b[^"'`]*(?:=|<|>|\(|,|\blike|\bin)\s*(?:\?|\$\d|%s)[^"'`]*\1\s*\)""")


def _placeholders(sql: str) -> int:
    """Positional placeholders (? or %s) outside quoted SQL literals."""
    text = re.sub(r"'(?:[^']|'')*'", "''", sql)
    return len(re.findall(r"(?<!%)%s", text)) or text.count("?")


def _sql_rules(old: ast.Module, new: ast.Module, finding: Finding) -> list[str]:
    """A patch for SQL injection must pass every value as a parameter. Replacing `{order_id}` by `?` silences the tool,
    but without the parameter the query fails (or, with the value dropped, returns the wrong row), and that patch looked
    "verified" because the static rule no longer fires. Only statements the patch changed are checked."""
    out: list[str] = []
    a, b = _functions(old), _functions(new)
    pairs = [(fn, b[n]) for n, fn in a.items() if n in b and not isinstance(fn, ast.ClassDef)] + [(old, new)]
    for fn, then in pairs:
        if ast.dump(fn) == ast.dump(then):
            continue
        known = {ast.dump(n) for n in _own(fn) if isinstance(n, (ast.Call, ast.Assign))}
        texts: dict[str, list[ast.Assign]] = {}
        for n in _own(then):
            if isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name):
                texts.setdefault(n.targets[0].id, []).append(n)
        inserted = {x.id for n in _own(fn) if getattr(n, "lineno", 0) in range(finding.line, finding.end_line + 1)
                    and isinstance(n, (ast.JoinedStr, ast.BinOp, ast.Call)) for x in ast.walk(n) if isinstance(x, ast.Name)}
        for call in _own(then):
            if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute) and call.func.attr in SQL_RUN and call.args):
                continue
            sql, source = call.args[0], None
            if isinstance(sql, ast.Name) and len(texts.get(sql.id, [])) == 1:
                source = texts[sql.id][0]
                sql = source.value
            if ast.dump(call) in known and (source is None or ast.dump(source) in known):
                continue                                                  # this statement was not touched
            words = " ".join(str(c.value) for c in ast.walk(sql) if isinstance(c, ast.Constant) and isinstance(c.value, str))
            if not SQL_START.search(words):
                continue
            if isinstance(sql, ast.JoinedStr):
                out.append("the SQL text is still an f-string; use a plain string with placeholders and pass the values "
                           "as a tuple: execute(query, (value,))")
                continue
            if not (isinstance(sql, ast.Constant) and isinstance(sql.value, str)):
                continue                                                  # still built from parts: the static rule decides
            params = next((k.value for k in call.keywords if k.arg in ("params", "parameters", "args", "vars")), None) or \
                (call.args[1] if len(call.args) > 1 else None)
            marks = _placeholders(sql.value)
            if marks and params is None:
                out.append(f"the SQL text has {marks} placeholder(s) but {call.func.attr}() gets no values; pass them as a "
                           "tuple: execute(query, (value,))")
            elif call.func.attr == "execute" and marks and isinstance(params, (ast.Tuple, ast.List)) and \
                    not any(isinstance(e, ast.Starred) for e in params.elts) and len(params.elts) != marks:
                out.append(f"the SQL text has {marks} placeholder(s) but {len(params.elts)} value(s) are passed")
            elif call.func.attr == "execute" and marks and isinstance(params, ast.Name) and params.id in inserted and params.id not in texts:
                out.append(f"({params.id}) is not a tuple; write ({params.id},)")
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            args = {n for n, _, _ in _interface(fn)} & inserted
            lost = args - {n.id for n in _own(then) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)}
            if lost:
                out.append(f"the value {', '.join(sorted(lost))} no longer reaches the query")
    return list(dict.fromkeys(out))


def _command_rules(new: ast.Module) -> list[str]:
    """["echo", text] without a shell: no tool complains, but on Windows there is no program called echo."""
    from core.repairs import RUNNERS, SHELL_BUILTINS
    for c in ast.walk(new):
        if isinstance(c, ast.Call) and ast.unparse(c.func) in RUNNERS and c.args and isinstance(c.args[0], (ast.JoinedStr, ast.BinOp)) \
                and not isinstance(getattr(c.args[0], "left", None), (ast.List, ast.Tuple)) and " " in "".join(
                    str(x.value) for x in ast.walk(c.args[0]) if isinstance(x, ast.Constant)) \
                and not any(k.arg == "shell" and not (isinstance(k.value, ast.Constant) and not k.value.value) for k in c.keywords):
            return ["without a shell the command must be a list; one text is taken as the name of the program and fails on Linux and macOS"]
        if not (isinstance(c, ast.Call) and ast.unparse(c.func) in RUNNERS and c.args and isinstance(c.args[0], (ast.List, ast.Tuple))):
            continue
        first = c.args[0].elts[0] if c.args[0].elts else None
        if isinstance(first, ast.Constant) and str(first.value).lower() in SHELL_BUILTINS \
                and not any(k.arg == "shell" for k in c.keywords):
            return [f"'{first.value}' is a command of the shell itself, not a program; without a shell it fails. Use the matching "
                    "Python function (print, shutil, os, pathlib)"]
    return []


def _foreign_sql_rules(before: str, after: str) -> list[str]:
    """The same check for other languages, on the lines the patch added."""
    from core import static
    added = Counter(after.split("\n")) - Counter(before.split("\n"))
    for line in added:
        if static.SQL_KW.search(line) and static.SQL_INTERP.search(line) and not static._sql_text_is_fixed(line):
            return ["the SQL text is still built from values; use placeholders and pass the values as parameters"]
        if FOREIGN_UNBOUND.search(line):
            return ["the SQL text has a placeholder but no value is passed with it"]
    return []


def _module_names(tree: ast.Module) -> set[str]:
    return {x.id for n in tree.body if isinstance(n, (ast.Assign, ast.AnnAssign)) for x in ast.walk(n)
            if isinstance(x, ast.Name) and isinstance(x.ctx, ast.Store)}


def _python_rules(old: ast.Module, new: ast.Module, finding: Finding, cat: str, repo_modules: set[str], before: str) -> list[str]:
    out = []
    a, b = _functions(old), _functions(new)
    if lost := [n for n in a if n not in b]:
        out.append("the patch deletes: " + ", ".join(lost)[:100])
    flagged = set(range(finding.line, finding.end_line + 1))
    for name, fn in a.items():
        if name not in b or isinstance(fn, ast.ClassDef):
            continue
        then = b[name]
        if ast.dump(fn) == ast.dump(then):
            continue
        if cat != "deadcode" and _returns(then) < _returns(fn):
            out.append(f"the patch removes a return statement from {name}()")
        if _hollow(then) and not _hollow(fn):
            out.append(f"the patch empties {name}()")
        gone = _calls(fn, flagged) - _calls(then)
        for harmless in ("close", "str", "format"):      # a with block closes; bound values need no conversion to text
            gone.pop(harmless, None)
        if gone:
            out.append(f"the patch removes calls from {name}(): {', '.join(sorted(gone))[:80]}")
        if _effects(then) < _effects(fn):
            out.append(f"the patch removes an assignment that callers can see from {name}()")
        public = not name.split(".")[-1].startswith("_") or name.endswith("__init__")
        if public and _interface_broken(fn, then):
            out.append(f"the patch changes the interface of {name}()")
    if missing := _module_names(old) - _module_names(new):
        out.append("the patch removes a module-level name: " + ", ".join(sorted(missing))[:80])
    if _broad(new) > _broad(old):
        out.append("the patch catches and hides errors (broad or silent except)")
    added = {m for m in _imports(new) - _imports(old) if m not in sys.stdlib_module_names and m not in repo_modules}
    if added:
        out.append("the patch adds a dependency: " + ", ".join(sorted(added)))
    if cat == "secret" and not any(v in before for v in ("os.environ.get(", "getenv(")):
        for n in ast.walk(new):
            if isinstance(n, ast.Call) and re.search(r"(?:getenv|environ\.get)$", ast.unparse(n.func)) and len(n.args) == 2 \
                    and contracts.evaluate(n.args[1]) not in (None, UNKNOWN):
                out.append("the patch reads a credential with a fallback value; the variable must be required")
                break
    return out


def equivalent_key(code: str, language: str) -> str:
    """Two patches with the same key are the same attempt: comments, spacing, quotes and local formatting are ignored."""
    tree = _parse(code) if language == "python" else None
    if tree is not None:
        return ast.dump(tree)
    text = re.sub(r"(?m)(?://|#(?!include)).*$|/\*.*?\*/", "", code)
    return re.sub(r"\s+", "", text).replace("'", '"')
