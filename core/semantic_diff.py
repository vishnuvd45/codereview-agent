"""What a change does to the logic of a file, not to its text.

    cosmetic    the program is the same: formatting, comments, docstrings, order of imports and functions, renamed local variables
    semantic    the logic changed
    mixed       a hunk that has both

Old and new version are read as syntax trees (Python: ast; JavaScript, TypeScript, Go, Java: tree-sitter) and compared unit by unit (function,
method, class body, module level) in a form without layout, in which local variables are numbered instead of named. A name is only treated as
local when the unit itself assigns it, so renaming a global, an attribute or a parameter stays a change of logic. A changed comment that
tools obey (noqa, nosec, type: ignore, eslint-disable, @ts-ignore, go:build ...) counts as logic as well. A language without a parser, or a
file that does not parse, is compared as text without white space, and everything else is called semantic: the doubt goes to "review it".

A cosmetic file gets the tools and the checks between files, but no AI agents. For the others the agents are told what changed in the logic.
"""
from __future__ import annotations

import ast
import re
import warnings
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any, Literal

from core import treesitter
from core.code_utils import language_of
from core.diff_parser import FileChange

Kind = Literal["semantic", "cosmetic", "mixed"]
DIRECTIVE = re.compile(r"noqa|nosec|type:\s*ignore|pragma|pylint:|mypy:|ruff:|fmt:\s*(?:off|on)|eslint-|@ts-|istanbul|prettier-ignore|go:\w+|\+build|nolint|coding[:=]|@SuppressWarnings|language=|webpackChunk|codereview", re.I)
COMMENT = {"python": r"#", "ruby": r"#", "javascript": r"//|/\*|\*(?!\*?\w)|\*/", "typescript": r"//|/\*|\*(?!\*?\w)|\*/", "go": r"//|/\*", "java": r"//|/\*|\*(?!\*?\w)|\*/"}
MAX_EVENTS = 30


@dataclass(frozen=True)
class Event:
    """One change of the logic. `line` is in the new file (0: only in the old one)."""
    kind: str                                      # signature | control | errors | state | api | calls | logic
    where: str                                     # function or "module level"
    text: str
    line: int = 0


@dataclass
class SemanticDiff:
    kind: Kind = "semantic"
    tags: list[Kind] = field(default_factory=list)             # one per hunk
    events: list[Event] = field(default_factory=list)
    parsed: bool = True                            # False: no syntax tree, compared as text

    def summary(self, limit: int = 1200) -> str:
        """The events for a prompt or a report."""
        return "\n".join(f"- {e.where}{f' (line {e.line})' if e.line else ''}: {e.text}" for e in self.events[:MAX_EVENTS])[:limit]

    def kinds(self) -> set[str]:
        return {e.kind for e in self.events}


@dataclass
class Unit:
    """A piece of a file that is compared on its own."""
    name: str
    form: str                                      # without layout, comments and names of locals
    start: int
    end: int
    node: Any = None


# ---------------- Python ----------------

Func = (ast.FunctionDef, ast.AsyncFunctionDef)


def _tree(code: str) -> ast.Module | None:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            return ast.parse(code)
    except (SyntaxError, ValueError, RecursionError):
        return None


def _strip_docstrings(tree: ast.AST) -> None:
    for n in ast.walk(tree):
        body = getattr(n, "body", None)
        if isinstance(n, (ast.Module, ast.ClassDef, *Func)) and body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) and isinstance(body[0].value.value, str):
            n.body = body[1:] or ([ast.Pass()] if not isinstance(n, ast.Module) else [])


def _locals(fn: ast.AST) -> set[str]:
    """Names a function assigns itself, without parameters: renaming one of these changes nothing outside."""
    names, outer = set(), set()
    for n in ast.walk(fn):
        if isinstance(n, ast.Name) and isinstance(n.ctx, (ast.Store, ast.Del)):
            names.add(n.id)
        elif isinstance(n, (ast.Global, ast.Nonlocal)):
            outer.update(n.names)
        elif isinstance(n, ast.ExceptHandler) and n.name:
            names.add(n.name)
        elif isinstance(n, ast.arg):
            outer.add(n.arg)
        elif isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in ("locals", "eval", "exec", "vars"):
            return set()
    return names - outer


def _outermost(node: ast.AST) -> Iterable[ast.AST]:
    """The functions in a statement that are not inside another function."""
    for n in ast.iter_child_nodes(node):
        if isinstance(n, Func):
            yield n
        else:
            yield from _outermost(n)


def _python_form(node: ast.AST) -> str:
    """The unit as text. Locals become L0, L1 ... in the order they appear."""
    copy = ast.parse(ast.unparse(ast.fix_missing_locations(ast.Module(body=[node], type_ignores=[]))))
    _strip_docstrings(copy)
    for fn in _outermost(copy):
        mine, order = _locals(fn), {}
        for n in ast.walk(fn):
            if isinstance(n, ast.Name) and n.id in mine:
                n.id = order.setdefault(n.id, f"L{len(order)}")
            elif isinstance(n, ast.ExceptHandler) and n.name in mine:
                n.name = order.setdefault(n.name, f"L{len(order)}")
    return ast.dump(copy)


def _span(n: ast.AST) -> tuple[int, int]:
    first = min([n.lineno, *(d.lineno for d in getattr(n, "decorator_list", []))])
    return first, n.end_lineno or n.lineno


def _python_units(code: str) -> list[Unit] | None:
    tree = _tree(code)
    if tree is None:
        return None
    _strip_docstrings(tree)
    out, imports, order = [], [], 0
    for n in tree.body:
        a, b = _span(n) if hasattr(n, "lineno") else (0, 0)
        if isinstance(n, Func):
            out.append(Unit(n.name, _python_form(n), a, b, n))
        elif isinstance(n, ast.ClassDef):
            rest = []
            for x in n.body:
                if isinstance(x, Func):
                    c, d = _span(x)
                    out.append(Unit(f"{n.name}.{x.name}", _python_form(x), c, d, x))
                elif not isinstance(x, ast.Pass):
                    rest.append(x)
            head = ast.dump(ast.ClassDef(name=n.name, bases=n.bases, keywords=n.keywords, body=[], decorator_list=n.decorator_list))
            for x in rest:                         # fields in their order: it matters for dataclasses and enums
                c, d = _span(x)
                out.append(Unit(f"{n.name}:{ast.unparse(x)[:60]}", _python_form(x), c, d, x))
            out.append(Unit(n.name, head, a, a, n))
        elif isinstance(n, (ast.Import, ast.ImportFrom)):
            imports.append((n, a, b))
        else:
            out.append(Unit(f"module level #{order}", _python_form(n), a, b, n))
            order += 1
    for n, a, b in imports:
        module = ("." * n.level + (n.module or "")) if isinstance(n, ast.ImportFrom) else ""
        out += [Unit(f"import {module} {x.name} {x.asname or ''}", "", a, b, n) for x in n.names]
    return out


# ---------------- other languages ----------------

SKIP_LEAVES = {";", ","}
FUNCTIONS = {"function_declaration", "generator_function_declaration", "method_definition", "method_declaration", "constructor_declaration"}
CLASSES = {"class_declaration", "abstract_class_declaration", "interface_declaration", "enum_declaration", "type_alias_declaration", "record_declaration"}
DECLARED = {"variable_declarator", "short_var_declaration", "local_variable_declaration", "range_clause", "for_in_statement", "enhanced_for_statement", "catch_clause", "var_spec"}
IDENT = {"identifier"}


def _names_in(node: Any) -> Iterable[str]:
    """The identifiers a declaration introduces."""
    if node is None:
        return
    if node.type in IDENT:
        yield node.text.decode("utf-8", "replace")
    elif node.type in ("expression_list", "array_pattern", "identifier_list"):
        for c in node.named_children:
            yield from _names_in(c)


def _ts_locals(fn: Any) -> set[str]:
    names, stack = set(), list(fn.children)
    while stack:
        n = stack.pop()
        if n.type in DECLARED:
            for key in ("name", "left", "parameter"):
                names.update(_names_in(n.child_by_field_name(key)))
            if n.type == "local_variable_declaration":
                for c in n.named_children:
                    names.update(_names_in(c.child_by_field_name("name")) if c.type == "variable_declarator" else ())
        stack.extend(n.children)
    params = fn.child_by_field_name("parameters")
    for p in _walk(params) if params is not None else ():
        if p.type in IDENT:
            names.discard(p.text.decode("utf-8", "replace"))
    return names


def _walk(node: Any) -> Iterable[Any]:
    stack = [node]
    while stack:
        n = stack.pop()
        yield n
        stack.extend(reversed(n.children))


def _form(node: Any, mine: set[str]) -> str:
    """The tree of a unit as text: structure and words, without layout, comments, commas and semicolons."""
    out: list[str] = []
    order: dict[str, str] = {}

    def visit(n: Any) -> None:
        if "comment" in n.type:
            return
        if not n.children:
            text = n.text.decode("utf-8", "replace")
            if text in SKIP_LEAVES or not text.strip() and n.type != "jsx_text":
                return
            if n.type in IDENT and text in mine:
                text = order.setdefault(text, f"L{len(order)}")
            elif n.type == "jsx_text":
                rows = text.split("\n")                 # white space counts only within a line, as in React
                text = " ".join(x for x in (("" if i else r[:len(r) - len(r.lstrip())]) + r.strip() + ("" if i < len(rows) - 1 else r[len(r.rstrip()):] if r.strip() else "") for i, r in enumerate(rows)) if x)
                if not text:
                    return
                text = repr(text)
            out.append(text)
            return
        if n.type == "string" and n.text[:1] in (b"'", b'"'):       # quotes are layout, what is between them is not
            out.append(repr(n.text[1:-1].decode("utf-8", "replace")).strip("'\"") if b"\\" not in n.text else n.text.decode("utf-8", "replace"))
            return
        if n.type == "arrow_function" and (p := n.child_by_field_name("parameter")) is not None:   # x => ... is (x) => ...
            out.append(f"(arrow_function (formal_parameters ( {p.text.decode('utf-8', 'replace')} ) ) =>")
            visit(n.child_by_field_name("body"))
            out.append(")")
            return
        if n.is_named:
            out.append(f"({n.type}")
        for c in n.children:
            visit(c)
        if n.is_named:
            out.append(")")
    visit(node)
    return " ".join(out)


def _ts_units(code: str, language: str, path: str) -> list[Unit] | None:
    parser = treesitter.parser(language, path)
    if parser is None:
        return None
    root = parser.parse(code.encode("utf-8")).root_node
    if root.has_error:
        return None
    out: list[Unit] = []
    order = Counter()

    def lines(n: Any) -> tuple[int, int]:
        return n.start_point[0] + 1, n.end_point[0] + 1

    def name_of(n: Any) -> str:
        x = n.child_by_field_name("name")
        return x.text.decode("utf-8", "replace") if x is not None else ""

    def visit(n: Any, cls: str) -> None:
        for c in n.children:
            inner = c
            if c.type == "export_statement":
                inner = next((x for x in c.children if x.type in FUNCTIONS | CLASSES | {"lexical_declaration", "variable_declaration"}), c)
            prefix = "export " if inner is not c and "default" not in {x.type for x in c.children} else "export default " if inner is not c else ""
            decorated = "".join(_form(x, set()) for x in c.children if x.type == "decorator")
            if inner.type in FUNCTIONS and name_of(inner):
                receiver = inner.child_by_field_name("receiver")
                owner = cls or (re.sub(r"[^\w]", " ", receiver.text.decode()).split() or [""])[-1] if receiver is not None or cls else ""
                qual = f"{owner}.{name_of(inner)}" if owner else name_of(inner)
                order[qual] += 1                   # Java: methods with the same name and other parameters
                out.append(Unit(qual if order[qual] == 1 else f"{qual} ({order[qual]})", prefix + decorated + _form(inner, _ts_locals(inner)), *lines(c), inner))
            elif inner.type in CLASSES and (body := inner.child_by_field_name("body")) is not None and inner.type != "interface_declaration" and inner.type != "enum_declaration":
                head = " ".join(_form(x, set()) for x in inner.children if x.id != body.id)
                out.append(Unit(name_of(inner), prefix + decorated + head, lines(c)[0], lines(body)[0], inner))
                visit(body, name_of(inner))
            elif inner.type in ("lexical_declaration", "variable_declaration") and not cls and len([x for x in inner.named_children if x.type == "variable_declarator"]) == 1:
                d = next(x for x in inner.named_children if x.type == "variable_declarator")
                value = d.child_by_field_name("value")
                fn = value is not None and value.type in ("arrow_function", "function_expression", "function")
                out.append(Unit(name_of(d), prefix + _form(inner, _ts_locals(value) if fn else set()), *lines(c), value if fn else inner))
            elif "comment" not in c.type and c.type not in ("{", "}", ";", ","):
                form = _form(c, set())
                if form.strip():
                    kind = "import" if "import" in c.type else (cls or "module level")
                    order[kind] += 1
                    out.append(Unit(f"import {form}" if kind == "import" else f"{kind} #{order[kind]}", form, *lines(c), c))
    visit(root, "")
    return out


def units(code: str, path: str) -> list[Unit] | None:
    """The comparable pieces of a file, None when there is no parser for it or it does not parse."""
    language = language_of(path)
    if language == "python":
        return _python_units(code)
    return _ts_units(code, language, path) if language in ("javascript", "typescript", "go", "java") else None


# ---------------- comparing ----------------

def _changed(old: list[Unit], new: list[Unit]) -> tuple[list[tuple[Unit | None, Unit | None]], set[int], set[int]]:
    """Pairs of units that differ, and the lines of both files that belong to them. Units are matched by name, statements without a name
    by their text in order."""
    def split(us: list[Unit]) -> tuple[dict[str, Unit], list[Unit]]:
        named, loose = {}, []
        for u in us:
            if " #" in u.name or u.name in named:
                loose.append(u)
            else:
                named[u.name] = u
        return named, loose
    (a, la), (b, lb) = split(old), split(new)
    pairs: list[tuple[Unit | None, Unit | None]] = [(a.get(n), b.get(n)) for n in dict.fromkeys([*a, *b]) if (a.get(n).form if n in a else None) != (b.get(n).form if n in b else None)]
    # the order of statements is logic: what is outside the longest common run changed
    import difflib
    m = difflib.SequenceMatcher(None, [u.form for u in la], [u.form for u in lb], autojunk=False)
    for tag, i1, i2, j1, j2 in m.get_opcodes():
        if tag != "equal":
            for k in range(max(i2 - i1, j2 - j1)):
                pairs.append((la[i1 + k] if i1 + k < i2 else None, lb[j1 + k] if j1 + k < j2 else None))
    fields_a, fields_b = [n for n in a if ":" in n], [n for n in b if ":" in n]     # class fields: a new order is a change
    common = [n for n in fields_a if n in b]
    if common != [n for n in fields_b if n in a]:
        pairs += [(a[n], b[n]) for n in common]
    old_lines = {n for u, _ in pairs if u for n in range(u.start, u.end + 1)}
    new_lines = {n for _, u in pairs if u for n in range(u.start, u.end + 1)}
    return pairs, old_lines, new_lines


def _quiet(text: str, language: str) -> bool:
    """A line without code: empty, or a comment that no tool obeys."""
    t = text.strip()
    return not t or bool(re.match(COMMENT.get(language, r"(?!)"), t)) and not DIRECTIVE.search(t)


def _tag(change: FileChange, old_lines: set[int], new_lines: set[int], language: str) -> list[Kind]:
    tags: list[Kind] = []
    for h in change.hunks:
        logic = layout = 0
        for x in h.lines:
            if x.kind == " ":
                continue
            line = x.old if x.kind == "-" else x.new
            if not _quiet(x.text, language) and line in (old_lines if x.kind == "-" else new_lines) or DIRECTIVE.search(x.text) and re.search(r"#|//|/\*|@Suppress", x.text):
                logic += 1
            elif x.text.strip():
                layout += 1
        tags.append("mixed" if logic and layout else "semantic" if logic else "cosmetic")
    return tags


def _directives(code: str, language: str) -> Counter:
    mark = r"#[^\n]*" if language in ("python", "ruby") else r"//[^\n]*|/\*.*?\*/"
    return Counter(" ".join(m.split()) for m in re.findall(mark, code, re.S if language != "python" else 0) if DIRECTIVE.search(m))


# ---------------- what changed ----------------

CONTROL = {"python": {"If": "if branch", "For": "loop", "AsyncFor": "loop", "While": "loop", "Match": "match", "Return": "return", "Break": "break", "Continue": "continue", "IfExp": "conditional value"},
           "": {"if_statement": "if branch", "for_statement": "loop", "for_in_statement": "loop", "enhanced_for_statement": "loop", "while_statement": "loop", "do_statement": "loop",
                "switch_statement": "switch", "expression_switch_statement": "switch", "return_statement": "return", "break_statement": "break", "continue_statement": "continue",
                "ternary_expression": "conditional value"}}
ERRORS = {"python": {"Try": "try block", "TryStar": "try block", "Raise": "raise", "Assert": "assert"},
          "": {"try_statement": "try block", "try_with_resources_statement": "try block", "throw_statement": "throw", "defer_statement": "defer", "assert_statement": "assert"}}


def _nodes(u: Unit | None, language: str) -> list[tuple[str, int, Any]]:
    if u is None or u.node is None:
        return []
    if language == "python":
        return [(type(n).__name__, getattr(n, "lineno", 0), n) for n in ast.walk(u.node)]
    return [(n.type, n.start_point[0] + 1, n) for n in _walk(u.node)]


def _text(n: Any, language: str) -> str:
    return " ".join((ast.unparse(n) if language == "python" else n.text.decode("utf-8", "replace")).split())[:70]


def _conditions(rows: list[tuple[str, int, Any]], language: str) -> dict[str, int]:
    out = {}
    for kind, line, n in rows:
        test = getattr(n, "test", None) if language == "python" else n.child_by_field_name("condition") if kind in ("if_statement", "while_statement") else None
        if test is not None and kind not in ("Assert",):
            out.setdefault(_text(test, language), line)
    return out


def _caught(rows: list[tuple[str, int, Any]], language: str) -> dict[str, int]:
    if language == "python":
        return {_text(n.type, language) if n.type else "everything": line for kind, line, n in rows if kind == "ExceptHandler"}
    return {_text(n, language): line for kind, line, n in rows if kind in ("catch_type",)}


def _state(rows: list[tuple[str, int, Any]], language: str, local: set[str]) -> dict[str, int]:
    """Writes to what lives longer than the function: attributes, items of outer objects, globals."""
    out: dict[str, int] = {}
    for kind, line, n in rows:
        targets: list[Any] = []
        if language == "python":
            targets = n.targets if kind in ("Assign", "Delete") else [n.target] if kind in ("AugAssign", "AnnAssign") else []
            if kind == "Global":
                out.update((f"global {x}", line) for x in n.names)
        elif kind in ("assignment_expression", "augmented_assignment_expression", "assignment_statement"):
            targets = [t for t in [n.child_by_field_name("left")] if t is not None]
        elif kind in ("update_expression", "inc_statement"):
            targets = n.named_children[:1]
        for t in targets:
            text = _text(t, language)
            root = re.split(r"[.\[]", text)[0]
            if re.search(r"[.\[]", text) and root not in local:
                out.setdefault(text, line)
    return out


def _calls(rows: list[tuple[str, int, Any]], language: str) -> dict[str, int]:
    out: dict[str, int] = {}
    for kind, line, n in rows:
        fn = n.func if language == "python" and kind == "Call" else (n.child_by_field_name("function") or n.child_by_field_name("name")) if kind in ("call_expression", "method_invocation") else None
        if fn is not None and len(text := _text(fn, language)) <= 60 and "(" not in text:
            out.setdefault(text, line)
    return out


def _shape(rows: list[tuple[str, int, Any]], language: str) -> dict[str, int]:
    """Keys of the objects a function returns or sends."""
    out: dict[str, int] = {}
    if language == "python":
        for kind, _, n in rows:
            if kind == "Return" and n.value is not None:
                for d in (x for x in ast.walk(n.value) if isinstance(x, ast.Dict)):
                    out.update((str(k.value), k.lineno) for k in d.keys if isinstance(k, ast.Constant))
    else:
        for kind, _, n in rows:
            called = n.child_by_field_name("function") if kind == "call_expression" else None
            if kind == "return_statement" or called is not None and re.search(r"\.(json|send|JSON)$", called.text.decode("utf-8", "replace")):
                for x in _walk(n):
                    if x.type == "pair" and (k := x.child_by_field_name("key")) is not None:
                        out.setdefault(k.text.decode("utf-8", "replace").strip("'\""), x.start_point[0] + 1)
                    elif x.type == "shorthand_property_identifier":
                        out.setdefault(x.text.decode("utf-8", "replace"), x.start_point[0] + 1)
    return out


def _list(names: Iterable[str], limit: int = 5) -> str:
    names = sorted(names)
    return ", ".join(f"`{n}`" for n in names[:limit]) + (" ..." if len(names) > limit else "")


def _signature(where: str, a: dict, b: dict) -> list[Event]:
    pa, pb = [p["name"] for p in a["params"]], [p["name"] for p in b["params"]]
    out = []
    if gone := [p for p in pa if p not in pb]:
        out.append(f"parameter {_list(gone)} removed")
    if new := [p for p in pb if p not in pa]:
        must = {p["name"] for p in b["params"] if p["required"]}
        out.append(f"parameter {_list(new)} added" + (" (required)" if set(new) & must else ""))
    if not gone and not new and pa != pb:
        out.append(f"parameters in another order: {', '.join(pb)}")
    ta, tb = {p["name"]: p for p in a["params"]}, {p["name"]: p for p in b["params"]}
    out += [f"type of `{n}` changed from {ta[n]['type'] or 'nothing'} to {tb[n]['type'] or 'nothing'}" for n in pb if n in ta and ta[n]["type"] != tb[n]["type"]]
    out += [f"`{n}` is {'required' if tb[n]['required'] else 'optional'} now" for n in pb if n in ta and ta[n]["required"] != tb[n]["required"]]
    if a["returns"] != b["returns"]:
        out.append(f"returns {b['returns'] or 'no declared type'} instead of {a['returns'] or 'no declared type'}")
    if a.get("async") != b.get("async"):
        out.append("is async now" if b.get("async") else "is not async any more")
    return [Event("signature", where, t, b["line"]) for t in out]


def _compare(a: Unit | None, b: Unit | None, language: str, sig: dict[str, tuple[dict | None, dict | None]]) -> list[Event]:
    u = b or a
    if u is None:
        return []
    where = "module level" if " #" in u.name or u.name.startswith("import ") else u.name.split(":")[0]
    line = b.start if b else 0
    if u.name.startswith("import "):
        module = " ".join(u.name[7:].split())[:80]
        return [Event("logic", where, f"import {'added' if a is None else 'removed'}: {module}", line)]
    is_fn = u.name in sig
    if a is None or b is None:
        if is_fn or " #" not in u.name:
            return [Event("logic", where, "new" if a is None else "removed", line)]
        return [Event("logic", where, f"{'new' if a is None else 'removed'}: {_text(u.node, language)}", line)]
    events: list[Event] = []
    if is_fn and all(sig[u.name]):
        events += _signature(where, *sig[u.name])  # type: ignore[arg-type]
    ra, rb = _nodes(a, language), _nodes(b, language)
    group = "python" if language == "python" else ""
    for table, kind in ((CONTROL[group], "control"), (ERRORS[group], "errors")):
        ca, cb = Counter(table[k] for k, _, _ in ra if k in table), Counter(table[k] for k, _, _ in rb if k in table)
        for word in dict.fromkeys([*ca, *cb]):
            if ca[word] != cb[word]:
                more = cb[word] - ca[word]
                at = next((n for k, n, _ in rb if table.get(k) == word), line) if more > 0 and not ca[word] else line
                events.append(Event(kind, where, f"{abs(more)} {word}{'s' if abs(more) > 1 and not word.endswith('ch') else ''} {'added' if more > 0 else 'removed'}", at))
    ta, tb = _conditions(ra, language), _conditions(rb, language)
    if (gone := set(ta) - set(tb)) and (new := set(tb) - set(ta)) and len(gone) == len(new) == 1:
        events.append(Event("control", where, f"condition changed from `{next(iter(gone))}` to `{next(iter(new))}`", tb[next(iter(new))]))
    ea, eb = _caught(ra, language), _caught(rb, language)
    if set(ea) != set(eb) and ea and eb:
        events.append(Event("errors", where, f"catches {_list(eb)} instead of {_list(ea)}", min(eb.values())))
    local = (_locals(b.node) if language == "python" and isinstance(b.node, Func) else _ts_locals(b.node) if language != "python" and hasattr(b.node, "child_by_field_name") else set())
    sa, sb = _state(ra, language, local), _state(rb, language, local)
    if new := set(sb) - set(sa):
        events.append(Event("state", where, f"writes {_list(new)} now", min(sb[n] for n in new)))
    if gone := set(sa) - set(sb):
        events.append(Event("state", where, f"does not write {_list(gone)} any more", line))
    ka, kb = _shape(ra, language), _shape(rb, language)
    if (ka or kb) and set(ka) != set(kb):
        parts = ([f"without {_list(set(ka) - set(kb))}"] if set(ka) - set(kb) else []) + ([f"with {_list(set(kb) - set(ka))}"] if set(kb) - set(ka) else [])
        events.append(Event("api", where, "returned data " + " and ".join(parts), line))
    la, lb = _calls(ra, language), _calls(rb, language)
    if gone := set(la) - set(lb):
        events.append(Event("calls", where, f"does not call {_list(gone)} any more", line))
    if new := set(lb) - set(la):
        events.append(Event("calls", where, f"calls {_list(new)} now", min(lb[n] for n in new)))
    return events or [Event("logic", where, "values or expressions changed", line)]


def analyze(path: str, old: str, new: str, change: FileChange | None = None) -> SemanticDiff:
    """Compares two versions of a file. `change`: its hunks get their tags (also written into `Hunk.kind`)."""
    from core.indexer import facts_of
    language = language_of(path)
    a, b = units(old, path), units(new, path)
    if a is None or b is None:                     # no tree: only pure white space counts as cosmetic
        same = not re.search(r"\.(py|ya?ml|mk|haml|pug|sass|md)$|akefile", path) and re.sub(r"\s", "", old) == re.sub(r"\s", "", new)
        out = SemanticDiff("cosmetic" if same else "semantic", parsed=False)
        if change:
            out.tags = ["cosmetic" if same else "semantic"] * len(change.hunks)
            _write(change, out.tags)
        return out
    pairs, old_lines, new_lines = _changed(a, b)
    directives = _directives(old, language) != _directives(new, language)
    out = SemanticDiff("semantic" if pairs or directives else "cosmetic")
    if change:
        out.tags = _tag(change, old_lines, new_lines, language) if pairs or directives else ["cosmetic"] * len(change.hunks)
        _write(change, out.tags)
        if out.kind == "semantic" and any(t != "semantic" for t in out.tags):
            out.kind = "mixed"
    if not pairs:
        return out
    fa, fb = facts_of(path, old), facts_of(path, new)
    names_a, names_b = {f["name"]: f for f in fa["functions"]}, {f["name"]: f for f in fb["functions"]}
    sig = {n: (names_a.get(n), names_b.get(n)) for n in {*names_a, *names_b}}
    ends_a, ends_b = {(e["method"], e["path"]): e for e in fa["endpoints"]}, {(e["method"], e["path"]): e for e in fb["endpoints"]}
    out.events = [Event("api", ends_b[k]["handler"], f"new endpoint {k[0]} {k[1]}", ends_b[k]["line"]) for k in ends_b if k not in ends_a]
    out.events += [Event("api", ends_a[k]["handler"], f"endpoint {k[0]} {k[1]} is gone") for k in ends_a if k not in ends_b]
    removed = {x.name: x for x, y in pairs if x and not y and x.name in sig}
    added = {y.name: y for x, y in pairs if y and not x and y.name in sig}
    renamed = {}
    for name, u in removed.items():                # the same body under another name
        to = next((n for n, v in added.items() if n not in renamed.values() and v.form.replace(n.split(".")[-1], "\0", 1) == u.form.replace(name.split(".")[-1], "\0", 1)), "")
        if to:
            renamed[name] = to
            out.events.append(Event("signature", to, f"renamed from `{name}`", added[to].start))
    for x, y in pairs:
        if x and x.name in renamed and not y or y and y.name in renamed.values() and not x:
            continue
        out.events += _compare(x, y, language, sig)
    out.events = list(dict.fromkeys(out.events))
    return out


def _write(change: FileChange, tags: list[Kind]) -> None:
    for h, t in zip(change.hunks, tags, strict=True):
        h.kind = t
