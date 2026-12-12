"""What the reviewed code PROMISES: signatures, defaults, documented exceptions, examples and special cases.

Extracted without a model from the signature and the docstring / doc comment of each function. Used to
- tell the test writer the facts it may rely on (`for_prompt`),
- decide whether a generated test's expectation follows from the documentation, contradicts it, or is simply not
  covered by it (`decide`).

Everything here abstains: a sentence that is not understood gives None ("the documentation does not decide"), never a
guess. `decide` looks at documentation only, never at what the code happens to do, so a test cannot be called right just
because the code agrees with it.
"""
from __future__ import annotations

import ast
import builtins
import re
from collections.abc import Callable
from dataclasses import dataclass, field


class _Unknown:
    def __repr__(self) -> str:
        return "UNKNOWN"


UNKNOWN = _Unknown()


@dataclass
class Param:
    name: str
    default: str | None = None       # source text of the default value
    annotation: str = ""
    kind: str = "pos"                # pos | kwonly | var (*args) | varkw (**kwargs)


@dataclass
class Raise:
    type: str
    when: str = ""                   # the documented condition, as written


@dataclass
class Special:
    """A documented result for a documented case: "or 0.0 for an empty list"."""
    value: object
    when: str


@dataclass
class Contract:
    name: str
    params: list[Param]
    language: str = "python"
    cls: str = ""                    # class name for a method
    returns: str = ""                # documented type: int, str, list, ... ("" = not documented)
    doc: str = ""
    raises: list[Raise] = field(default_factory=list)
    examples: list[tuple[str, str]] = field(default_factory=list)   # (call source, expected source)
    specials: list[Special] = field(default_factory=list)
    line: int = 0
    end_line: int = 0
    raised: list[str] = field(default_factory=list)                 # exception types in raise/throw statements

    @property
    def label(self) -> str:
        return f"{self.cls}.{self.name}" if self.cls else self.name

    def arity(self) -> tuple[int, int | None]:
        pos = [p for p in self.params if p.kind == "pos"]
        return sum(p.default is None for p in pos), None if any(p.kind == "var" for p in self.params) else len(pos)


# ---------------- documentation text ----------------

VALUE = r"None|null|nil|True|False|true|false|-?\d+(?:\.\d+)?|\"\"|''|\[\]|\{\}|an? empty (?:list|array|dict|string|map|slice)"
VALUES = {"none": None, "null": None, "nil": None, "true": True, "false": False, '""': "", "''": "", "[]": [], "{}": {}}


def _value(text: str) -> object:
    t = text.strip().lower()
    if t in VALUES:
        return VALUES[t]
    if t.startswith(("a empty", "an empty")):
        return {"dict": {}, "map": {}, "string": ""}.get(t.rsplit(" ", 1)[-1], [])
    return float(t) if "." in t else int(t)


RAISE_SENTENCE = re.compile(r"\b(?:[Rr]aises?|[Tt]hrows?)\s+(?:an?\s+)?`?([A-Z]\w*(?:Error|Exception|Exit|Interrupt|Iteration)?)`?"
                            r"(?:\s+(?:if|when|for|unless|on)\s+(.+?))?(?:\.(?:\s|$)|;|$)", re.S)
RAISE_SPHINX = re.compile(r":raises?\s+`?([\w.]+)`?\s*:\s*(?:(?:if|when|for)\s+)?(.*)")
RAISE_JAVADOC = re.compile(r"@(?:throws|exception)\s+(?:\{)?([\w.\\]+)\}?\s*(?:(?:if|when|for)\s+)?(.*)")
SPECIAL_OR = re.compile(rf"\bor\s+({VALUE})\s+(?:for|if|when)\s+([^.;]+)", re.I)
SPECIAL_GIVES = re.compile(rf"(?:^|[.;]\s+|\n\s*)((?:An?|The|If|For|When)\b[^.;\n]*?),?\s+(?:gives?|returns?|yields?)\s+({VALUE})(?=[\s.,;]|$)", re.I)
SPECIAL_RETURNS = re.compile(rf"\breturns?\s+({VALUE})\s+(?:if|when|for)\s+([^.;]+)", re.I)
EXAMPLE_WORDS = re.compile(r"(?:e\.g\.|for example|example:?)\s*,?\s*`?(\w+\(.*?\))`?\s*(?:is|->|=>|==|returns|gives)\s*"
                           r"(\"[^\"]*\"|'[^']*'|\[[^\]]*\]|-?[\d.]*\d|true|false|null|nil|None)", re.I)

TYPE_WORDS = {"int": "int", "integer": "int", "str": "str", "string": "str", "list": "list", "dict": "dict", "dictionary": "dict",
              "bool": "bool", "boolean": "bool", "tuple": "tuple", "set": "set", "float": "float"}
RETURN_NOUN = re.compile(r"(?i)\breturns?\b(?:\s+it)?(?:\s+as)?\s+(?:an?|the)?\s*(?:new\s+|sorted\s+)?(int|integer|str|string|list|dict|"
                         r"dictionary|bool|boolean|tuple|set|float)\b(?!\s+(?:number|position))")


def _raises(doc: str) -> list[Raise]:
    out: list[Raise] = []
    flat = re.sub(r"[ \t]*\n[ \t]*(?=\S)", " ", doc)        # sentences may wrap; blank lines still separate
    for m in RAISE_SPHINX.finditer(doc):
        out.append(Raise(m.group(1).split(".")[-1], m.group(2).strip().rstrip(".")))
    for m in RAISE_JAVADOC.finditer(doc):
        out.append(Raise(re.split(r"[.\\]", m.group(1))[-1], m.group(2).strip().rstrip("*/ .")))
    section = re.search(r"(?ms)^\s*Raises:?\s*\n(?:\s*-{3,}\s*\n)?(.*?)(?=^\s*\w+:\s*$|^\s*>>>|\Z)", doc)
    if section:                                              # Google / NumPy style section
        for m in re.finditer(r"(?m)^\s*(\w+(?:Error|Exception))\s*:?\s*\n?\s*(?:if|when|for)?\s+([^\n]*)", section.group(1)):
            out.append(Raise(m.group(1), m.group(2).strip().rstrip(".")))
    for m in MUST_ELSE.finditer(flat):
        out.append(Raise(m.group(3), f"{m.group(1)} is not {m.group(2)}"))
    if not out:
        for m in RAISE_SENTENCE.finditer(flat):
            if re.search(r"(?:Error|Exception)$", m.group(1)):
                out.append(Raise(m.group(1), (m.group(2) or "").strip()))
    return out


MUST_ELSE = re.compile(r"`?(\w+)`?\s+(?:must|has to|needs to|should) be\s+([^.;]+?)[,;]?\s+(?:otherwise|or else|else)\s+(?:an?\s+|raises?\s+)?`?(\w+(?:Error|Exception))`?")
SPECIAL_IF_FIRST = re.compile(rf"\b(?:If|When)\s+([^.;]+?),?\s+(?:(?:it|this|the (?:function|method|\w+))\s+)?(?:returns?|gives?|yields?|is reported as|is)\s+({VALUE})(?=[\s.,;]|$)")
SPECIAL_IF_LAST = re.compile(rf"(?<![\w.-])({VALUE})\s+(?:if\s+|when\s+|(?=until\s))([^.;,)]+)", re.I)
SPECIAL_FOR = re.compile(rf"(?:,|;|\band)\s+({VALUE})\s+for\s+((?:an?|any|the|every|each)\s+[^.;,)]+)", re.I)   # "Units in stock, 0 for an unknown item"
SPECIAL_EMPTY = re.compile(rf"(?:^|[.;]\s+)((?:An? empty|No|Zero)\s+\w+)\s+(?:costs?|counts?(?: as)?|means?|has|have|stays?|scores?|is|are)\s+(?:a \w+ of\s+)?({VALUE})(?=[\s.,;]|$)")


def _specials(doc: str) -> list[Special]:
    text = re.sub(r"(?m)^\s*(?:>>>.*(?:\n(?!\s*\n).*)?)", "", doc)
    text = re.sub(r"``?([^`\n]+)``?|(?<!\w)\*(\w+)\*(?!\w)", lambda m: m.group(1) or m.group(2), text)      # reST / Markdown marks
    flat = re.sub(r"[ \t]*\n[ \t]*(?=\S)", " ", text)
    out = [Special(_value(m.group(1)), m.group(2).strip()) for m in SPECIAL_OR.finditer(flat)]
    out += [Special(_value(m.group(2)), m.group(1).strip()) for m in SPECIAL_GIVES.finditer(flat)]
    out += [Special(_value(m.group(1)), m.group(2).strip()) for m in SPECIAL_RETURNS.finditer(flat)
            if not isinstance(_value(m.group(1)), bool)]
    out += [Special(_value(m.group(2)), m.group(1).strip()) for m in [*SPECIAL_IF_FIRST.finditer(flat), *SPECIAL_EMPTY.finditer(flat)]]
    out += [Special(_value(m.group(1)), m.group(2).strip()) for m in SPECIAL_IF_LAST.finditer(flat) if not isinstance(_value(m.group(1)), bool)]
    out += [Special(_value(m.group(1)), m.group(2).strip()) for m in SPECIAL_FOR.finditer(flat) if not isinstance(_value(m.group(1)), bool)]
    seen: set[tuple[str, str]] = set()
    out = [x for x in out if (repr(x.value), x.when) not in seen and not seen.add((repr(x.value), x.when))]  # type: ignore[func-returns-value]
    return out


def _return_type(annotation: str, doc: str) -> str:
    a = annotation.strip().strip("\"'")
    if a:
        base = re.split(r"[\[<| ]", a)[0].split(".")[-1]
        if "None" in a or "Optional" in a or "Union" in a or "|" in a:
            return ""
        return TYPE_WORDS.get(base.lower(), "")
    first = doc.strip().split("\n\n")[0]
    if re.match(r"(?i)\s*(?:returns?\s+)?true\s+(?:when|if)\b", first) or re.search(r"(?i)\breturns? true\b", first):
        return "bool"
    m = RETURN_NOUN.search(first)
    return TYPE_WORDS[m.group(1).lower()] if m else ""


# ---------------- Python ----------------

def _python_function(fn: ast.FunctionDef | ast.AsyncFunctionDef, cls: str) -> Contract:
    a = fn.args
    pos = [*a.posonlyargs, *a.args]
    static = any(isinstance(d, ast.Name) and d.id == "staticmethod" for d in fn.decorator_list)
    defaults: list[ast.expr | None] = [None] * (len(pos) - len(a.defaults)) + list(a.defaults)
    params = [Param(p.arg, ast.unparse(d) if d is not None else None, ast.unparse(p.annotation) if p.annotation else "")
              for p, d in zip(pos, defaults)]
    if cls and not static:
        params = params[1:]
    if a.vararg:
        params.append(Param(a.vararg.arg, kind="var"))
    params += [Param(p.arg, ast.unparse(d) if d is not None else None, ast.unparse(p.annotation) if p.annotation else "", "kwonly")
               for p, d in zip(a.kwonlyargs, a.kw_defaults)]
    if a.kwarg:
        params.append(Param(a.kwarg.arg, kind="varkw"))
    doc = ast.get_docstring(fn) or ""
    raised = []
    for n in ast.walk(fn):
        if isinstance(n, ast.Raise) and n.exc is not None:
            e = n.exc.func if isinstance(n.exc, ast.Call) else n.exc
            raised.append(ast.unparse(e).split(".")[-1])
    c = Contract(fn.name, params, cls=cls, returns=_return_type(ast.unparse(fn.returns) if fn.returns else "", doc), doc=doc,
                 raises=_raises(doc), specials=_specials(doc), line=fn.lineno, end_line=fn.end_lineno or fn.lineno,
                 raised=raised)
    for m in re.finditer(r"(?m)^\s*>>>\s*(.+)\n\s*(?!>>>)(\S.*)$", doc):
        c.examples.append((m.group(1).strip(), m.group(2).strip()))
    c.examples += [(m.group(1), m.group(2)) for m in EXAMPLE_WORDS.finditer(doc)]
    return c


# ---------------- other languages ----------------

_ID = r"[A-Za-z_]\w*"
SIGNATURES = {
    "javascript": [rf"^\s*(?:export\s+(?:default\s+)?)?(?:async\s+)?function\s*\*?\s*({_ID})\s*(?:<[^>]*>)?\(",
                   rf"^\s*(?:export\s+)?(?:const|let|var)\s+({_ID})\s*(?::[^=]+)?=\s*(?:async\s*)?(?:function\s*)?\("],
    "java": [rf"^\s*(?:(?:public|protected|private|static|final|synchronized)\s+)+(?:<[^>]+>\s+)?[\w<>\[\],.? ]+?\s+({_ID})\s*\("],
    "go": [rf"^func\s+({_ID})\s*(?:\[[^\]]*\])?\("],
    "ruby": [rf"^\s*def\s+(?:self\.)?({_ID}[?!]?)\s*(?:\(|$)"],
    "php": [rf"^\s*(?:(?:public|protected|private|static|final)\s+)*function\s+&?({_ID})\s*\("],
    "c": [rf"^(?!\s*(?:return|else|if|for|while|switch)\b)(?:[\w:<>,&*\[\]]+[\s*&]+)+({_ID})\s*\("],
}
SIGNATURES["typescript"], SIGNATURES["cpp"] = SIGNATURES["javascript"], SIGNATURES["c"]
COMMENT = {"ruby": r"^\s*#", "python": r"^\s*#"}


def balanced(text: str, start: int) -> int:
    """Index just after the bracket that closes the one at `start`; -1 if it is never closed. Skips strings."""
    pairs = {"(": ")", "[": "]", "{": "}"}
    stack, i, quote = [], start, ""
    while i < len(text):
        ch = text[i]
        if quote:
            if ch == "\\":
                i += 1
            elif ch == quote:
                quote = ""
        elif ch in "\"'`":
            quote = ch
        elif ch in pairs:
            stack.append(pairs[ch])
        elif stack and ch == stack[-1]:
            stack.pop()
            if not stack:
                return i + 1
        i += 1
    return -1


def split_args(text: str) -> list[str]:
    """Top-level comma split: 'a, f(b, c), "x,y"' -> ['a', 'f(b, c)', '"x,y"']."""
    out, depth, quote, cur, i = [], 0, "", "", 0
    while i < len(text):
        ch = text[i]
        if quote:
            if ch == "\\" and i + 1 < len(text):
                cur += ch
                i += 1
                ch = text[i]
            elif ch == quote:
                quote = ""
        elif ch in "\"'`":
            quote = ch
        elif ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        if ch == "," and depth == 0 and not quote:
            out.append(cur.strip())
            cur = ""
        else:
            cur += ch
        i += 1
    if cur.strip():
        out.append(cur.strip())
    return out


def _foreign_param(text: str, language: str) -> Param | None:
    t = text.strip()
    if not t or t == "void":
        return None
    left, default = t, None
    m = re.match(r"(.*?[^=!<>])=(?!=|>)\s*(.+)$", t, re.S)
    if m:
        left, default = m.group(1).strip(), m.group(2).strip()
    if language in ("javascript", "typescript"):
        if left.startswith("..."):
            return Param(left[3:].split(":")[0], kind="var")
        name, _, ann = left.partition(":")
        optional = name.strip().endswith("?")
        return Param(re.sub(r"\W", "", name) or "_", default if default is not None else ("undefined" if optional else None), ann.strip())
    if language == "go":
        parts = left.split(None, 1)
        return Param(parts[0], None, parts[1] if len(parts) > 1 else "", "var" if "..." in left else "pos")
    if language == "ruby":
        if left.startswith("**") or left.startswith("&"):
            return Param(left.strip("*&"), kind="varkw")
        if left.startswith("*"):
            return Param(left[1:], kind="var")
        if re.match(rf"{_ID}:", left):
            name, _, dflt = left.partition(":")
            return Param(name, dflt.strip() or None, kind="kwonly")
        return Param(left, default)
    if "..." in left:
        return Param(re.split(r"\W+", left.strip())[-1] or "rest", kind="var")
    words = re.findall(r"\w+", left)
    name = words[-1] if words else "_"
    return Param(name, default, left[:left.rfind(name)].strip().lstrip("$") if words else "")


def _doc_above(lines: list[str], i: int, language: str) -> str:
    out: list[str] = []
    j = i - 1
    while j >= 0 and lines[j].strip().startswith("@") and language in ("java", "typescript", "javascript"):
        j -= 1                                                # annotations / decorators
    if j >= 0 and lines[j].rstrip().endswith("*/"):
        while j >= 0:
            out.insert(0, lines[j])
            if "/*" in lines[j]:
                break
            j -= 1
    else:
        pat = re.compile(COMMENT.get(language, r"^\s*//"))
        while j >= 0 and pat.match(lines[j]):
            out.insert(0, lines[j])
            j -= 1
    return "\n".join(re.sub(r"^\s*(?:/\*+|\*+/|\*|//+|#+)\s?|\s*\*+/\s*$", "", l) for l in out).strip()


def _foreign(code: str, language: str) -> list[Contract]:
    lines = code.split("\n")
    offsets = [0]
    for line in lines:
        offsets.append(offsets[-1] + len(line) + 1)
    out: list[Contract] = []
    for i, line in enumerate(lines):
        for pat in SIGNATURES.get(language, []):
            m = re.match(pat, line)
            if not m or m.group(1) in ("if", "for", "while", "switch", "return", "catch", "main"):
                continue
            if not line[:m.end()].rstrip().endswith("("):
                params: list[Param] = []                      # ruby: def name without parentheses
            else:
                a = offsets[i] + m.end() - 1
                b = balanced(code, a)
                if b < 0:
                    continue
                params = [p for x in split_args(code[a + 1:b - 1]) if (p := _foreign_param(x, language))]
                rest = code[b:b + 200]
                if language in ("c", "cpp") and not re.match(r"\s*(?:const|noexcept|\s)*\{", rest):
                    continue                                  # a prototype or a call, not a definition
            doc = _doc_above(lines, i, language)
            if not doc:                                       # first comment lines inside the body
                body = []
                for l in lines[i + 1:i + 4]:
                    if not re.match(r"^\s*(?://|#)", l):
                        break
                    body.append(re.sub(r"^\s*(?://+|#+)\s?", "", l))
                doc = "\n".join(body)
            c = Contract(m.group(1), params, language=language, doc=doc, raises=_raises(doc), specials=_specials(doc), line=i + 1)
            c.examples = [(x.group(1), x.group(2)) for x in EXAMPLE_WORDS.finditer(doc)]
            out.append(c)
            break
    for c, nxt in zip(out, out[1:] + [None]):
        c.end_line = nxt.line - 1 if nxt else len(lines)
        body = "\n".join(lines[c.line - 1:c.end_line])
        c.raised = [x for x in re.findall(r"\b(?:throw new|throw|raise)\s+([A-Z]\w*)", body)]
    return out


def extract(code: str, language: str = "python") -> list[Contract]:
    if language != "python":
        return _foreign(code, language)
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return []
    out = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            out.append(_python_function(node, ""))
        elif isinstance(node, ast.ClassDef):
            cdoc = ast.get_docstring(node) or ""
            for sub in node.body:
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    c = _python_function(sub, node.name)
                    if sub.name == "__init__" and not c.doc:
                        c.doc, c.raises, c.specials = cdoc, _raises(cdoc), []
                    out.append(c)
    return out


def for_prompt(code: str, language: str, limit: int = 1200) -> str:
    """The facts a test may rely on, one line per function, for the test writer and the judge."""
    out = []
    for c in extract(code, language):
        if c.name.startswith("_") and c.name != "__init__":
            continue
        sig = ", ".join(p.name + (f"={p.default}" if p.default is not None else "") for p in c.params)
        facts = [f"{c.label}({sig})"]
        lo, hi = c.arity()
        facts.append(f"{lo} required argument{'s' if lo != 1 else ''}" + ("" if hi is None else f", at most {hi}"))
        for r in c.raises:
            facts.append(f"raises {r.type}" + (f" if {r.when}" if r.when else ""))
        for s in c.specials:
            facts.append(f"gives {s.value!r} for: {s.when}")
        for call, want in c.examples[:2]:
            facts.append(f"documented example: {call} -> {want}")
        if not c.raises:
            facts.append("no documented exception")
        out.append("- " + "; ".join(facts))
    text = "\n".join(out)
    return text if len(text) <= limit else text[:limit].rsplit("\n", 1)[0]


# ---------------- literal values ----------------

MAX_ITEMS = 10_000


def evaluate(node: ast.AST, env: dict[str, object] | None = None) -> object:
    """The value of a literal-like expression (names from `env`, small arithmetic, list(range(n))); UNKNOWN otherwise.
    Never calls code from the file or the tests."""
    env = env or {}
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Name):
        return env.get(node.id, UNKNOWN)
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        items = [evaluate(e, env) for e in node.elts]
        if any(i is UNKNOWN for i in items):
            return UNKNOWN
        try:
            return {ast.List: list, ast.Tuple: tuple, ast.Set: set}[type(node)](items)
        except TypeError:
            return UNKNOWN
    if isinstance(node, ast.Dict):
        if any(k is None for k in node.keys):
            return UNKNOWN
        ks, vs = [evaluate(k, env) for k in node.keys if k is not None], [evaluate(v, env) for v in node.values]
        if any(x is UNKNOWN for x in [*ks, *vs]):
            return UNKNOWN
        try:
            return dict(zip(ks, vs))
        except TypeError:
            return UNKNOWN
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd, ast.Not)):
        v = evaluate(node.operand, env)
        if isinstance(node.op, ast.Not):
            return UNKNOWN if v is UNKNOWN else not v
        return (-v if isinstance(node.op, ast.USub) else v) if isinstance(v, (int, float)) else UNKNOWN
    if isinstance(node, ast.BinOp):
        a, b = evaluate(node.left, env), evaluate(node.right, env)
        numbers = all(isinstance(x, (int, float)) and abs(x) < 1e9 for x in (a, b))
        if isinstance(node.op, (ast.Add, ast.Sub, ast.Mult, ast.Div)) and numbers:
            try:
                return {ast.Add: lambda: a + b, ast.Sub: lambda: a - b, ast.Mult: lambda: a * b, ast.Div: lambda: a / b}[type(node.op)]()  # type: ignore[operator]
            except ZeroDivisionError:
                return UNKNOWN
        if isinstance(node.op, ast.Mult):
            seq, n = (a, b) if isinstance(a, (str, list, tuple)) else (b, a)
            if isinstance(seq, (str, list, tuple)) and isinstance(n, int) and len(seq) * max(n, 0) <= MAX_ITEMS:
                return seq * n
        if isinstance(node.op, ast.Add) and type(a) is type(b) and isinstance(a, (str, list, tuple)):
            return a + b  # type: ignore[operator]
        return UNKNOWN
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and not node.keywords:
        args = [evaluate(x, env) for x in node.args]
        if node.func.id == "range" and 1 <= len(args) <= 3 and all(isinstance(x, int) and abs(x) <= MAX_ITEMS for x in args):
            try:
                return list(range(*args))  # type: ignore[call-overload]
            except ValueError:
                return UNKNOWN
        if node.func.id in ("list", "tuple", "str", "float", "int") and len(args) == 1 and args[0] is not UNKNOWN:
            try:
                return getattr(builtins, node.func.id)(args[0])
            except (TypeError, ValueError):
                return UNKNOWN
        if node.func.id in ("list", "dict", "set", "tuple") and not args:
            return getattr(builtins, node.func.id)()
    return UNKNOWN


def foreign_value(text: str) -> object:
    """A literal of another language as a Python value: List.of(1, 2), []int{1}, {1, 2}, nil, 'x', 1.5f."""
    t = text.strip().rstrip(";")
    t = re.sub(r"^(?:new\s+)?(?:List\.of|Arrays\.asList|java\.util\.List\.of|Set\.of|array)\s*\((.*)\)$", r"[\1]", t, flags=re.S)
    t = re.sub(r"^(?:new\s+)?(?:\[\][\w.]+|\w+\[\]|std::vector<[^{]*>|vector<[^{]*>)?\s*\{([^:{}]*)\}$", r"[\1]", t, flags=re.S)
    t = re.sub(r"\b(?:null|nil|undefined|NULL|nullptr)\b", "None", t)
    t = re.sub(r"\btrue\b", "True", t)
    t = re.sub(r"\bfalse\b", "False", t)
    t = re.sub(r"(?<![\w\"'])(-?\d+(?:\.\d+)?)[fFLdl]\b", r"\1", t)
    t = re.sub(r"([{,]\s*)([A-Za-z_]\w*)\s*:", r'\1"\2":', t)          # {price: 2} -> {"price": 2}
    t = t.replace("=>", ":")
    try:
        return evaluate(ast.parse(t, mode="eval").body)
    except (SyntaxError, ValueError):
        return UNKNOWN


# ---------------- calls ----------------

@dataclass
class Bound:
    contract: Contract
    values: dict[str, object]              # parameter -> value (UNKNOWN when it is not a literal)
    given: set[str] = field(default_factory=set)    # parameters the call passes itself (the rest use their default)
    source: str = ""


def bind(c: Contract, call: ast.Call, env: dict[str, object]) -> tuple[Bound | None, str, str]:
    """Binds a Python call to the signature. Returns (bound, kind of mistake, reason)."""
    if any(isinstance(a, ast.Starred) for a in call.args) or any(k.arg is None for k in call.keywords):
        return None, "", ""
    pos = [p for p in c.params if p.kind == "pos"]
    var = any(p.kind == "var" for p in c.params)
    names = {p.name for p in c.params if p.kind in ("pos", "kwonly")}
    if len(call.args) > len(pos) and not var:
        return None, "too_many_arguments", (f"the test calls {c.label}() with {len(call.args)} positional arguments, but it "
                                            f"takes at most {len(pos)}")
    values: dict[str, object] = {p.name: evaluate(a, env) for p, a in zip(pos, call.args)}
    for k in call.keywords:
        if k.arg not in names:
            if any(p.kind == "varkw" for p in c.params):
                continue
            return None, "unknown_argument", f"{c.label}() has no parameter '{k.arg}'"
        if k.arg in values:
            return None, "wrong_arguments", f"the test passes '{k.arg}' to {c.label}() twice"
        values[str(k.arg)] = evaluate(k.value, env)
    given = set(values)
    missing = [p.name for p in c.params if p.kind in ("pos", "kwonly") and p.default is None and p.name not in values]
    if missing:
        return None, "missing_argument", f"the test calls {c.label}() without the required argument '{missing[0]}'"
    _fill_defaults(c, values)
    return Bound(c, values, given, ast.unparse(call)), "", ""


def bind_text(c: Contract, args: list[str], source: str) -> tuple[Bound | None, str, str]:
    """Binds a call of another language. JavaScript accepts any number of arguments, so only its values are bound."""
    lo, hi = c.arity()
    if c.language == "ruby" and any(re.match(r"\w+:\s", a) for a in args):
        return None, "", ""
    if c.language not in ("javascript", "typescript") and not any(a.startswith(("*", "...")) for a in args):
        if len(args) < lo:
            return None, "missing_argument", f"the test calls {c.name}() with {len(args)} argument(s), but it needs {lo}"
        if hi is not None and len(args) > hi:
            return None, "too_many_arguments", f"the test calls {c.name}() with {len(args)} arguments, but it takes at most {hi}"
    pos = [p for p in c.params if p.kind == "pos"]
    values = {p.name: foreign_value(a) for p, a in zip(pos, args)}
    given = set(values)
    _fill_defaults(c, values)
    return Bound(c, values, given, source), "", ""


def _fill_defaults(c: Contract, values: dict[str, object]) -> None:
    for p in c.params:
        if p.name not in values and p.default is not None:
            values[p.name] = foreign_value(p.default) if c.language != "python" else _parse_value(p.default)


def _parse_value(src: str) -> object:
    try:
        return evaluate(ast.parse(src, mode="eval").body)
    except (SyntaxError, ValueError):
        return UNKNOWN


# ---------------- documented conditions ----------------

NUM = r"(-?\d+(?:\.\d+)?)"
COMPARE: list[tuple[str, Callable[[float, float], bool]]] = [
    (r"(?:is |are |was )?(?:greater|more|larger|higher|bigger) than or equal to|(?:is |are )?at least|>=", lambda a, b: a >= b),
    (r"(?:is |are |was )?(?:less|fewer|smaller|lower) than or equal to|(?:is |are )?at most|<=", lambda a, b: a <= b),
    (r"(?:is |are |was )?(?:greater|more|larger|higher|bigger) than|(?:is |are )?(?:over|above)|exceeds|>", lambda a, b: a > b),
    (r"(?:is |are |was )?(?:less|fewer|smaller|lower) than|(?:is |are )?(?:under|below)|<", lambda a, b: a < b),
]
SIZED = (str, list, tuple, dict, set)


@dataclass
class Case:
    """Result of evaluating a documented condition for one call: holds (True/False/None) and whether the argument sits
    exactly on the documented limit ("greater than 100" and the test passes 100)."""
    holds: bool | None
    on_limit: bool = False
    params: tuple[str, ...] = ()


def _subject(clause: str, b: Bound, before: str = "") -> str | None:
    """The parameter a clause talks about: the one it names, else the only parameter."""
    named = [p.name for p in b.contract.params if re.search(rf"\b{re.escape(p.name)}\b", clause)]
    if before:
        named = [p.name for p in b.contract.params if re.search(rf"\b{re.escape(p.name)}\b", before)]
    if len(named) == 1:
        return named[0]
    if not named and len(b.contract.params) == 1 and b.contract.params[0].kind == "pos":
        return b.contract.params[0].name
    return None


def _clause(clause: str, b: Bound, carried: str | None) -> tuple[Case, str | None]:
    text = clause.strip().lower() if b.contract.language != "python" else clause.strip()
    vals = {k.lower() if b.contract.language != "python" else k: v for k, v in b.values.items()}

    def number(name: str | None) -> float | None:
        v = vals.get(name or "", UNKNOWN)
        return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None

    for pat, op in COMPARE:
        m = re.search(rf"(?:{pat})\s+{NUM}\b", text) or re.search(rf"(?:{pat})\s+(zero|[a-z_]\w*)\b", text, re.I)
        if not m:
            continue
        head = text[:m.start()]
        subj = _subject(clause, b, head) if re.search(r"\w", head) else None
        subj = subj or (carried if not re.search(r"[a-z]{3,}", re.sub(r"\b(if|when|is|the|it|or)\b", "", head)) else None) \
            or (_subject("", b) if re.fullmatch(r"\s*(?:if |when )?(?:it|the (?:value|number|argument))?\s*(?:is)?\s*", head) else None)
        a = number(subj.lower() if subj and b.contract.language != "python" else subj)
        rhs = m.group(1)
        limit = 0.0 if rhs == "zero" else float(rhs) if re.fullmatch(NUM, rhs) else number(rhs)
        if a is None or limit is None:
            return Case(None), subj or carried
        # "more than n items"-style clauses about a collection never reach here: a is a number
        tail = text[m.end():].strip()
        if tail and not re.match(r"(?:percent|%|items?|seconds?|years?|characters?|days?|,|and\b)", tail):
            return Case(None), subj
        return Case(op(a, limit), a == limit, (subj or "",)), subj
    flat = re.sub(r"\bzero\b", "0", text)
    m = re.search(rf"{NUM}\s+or\s+(less|fewer|lower|below|more|greater|higher|above)\b", flat)
    if m:                                                     # "n is zero or less", "5 or more items"
        subj = _subject(clause, b, flat[:m.start()]) if re.search(r"[a-z]{3,}", flat[:m.start()]) else _subject("", b)
        a = number(subj.lower() if subj and b.contract.language != "python" else subj)
        if a is None:
            return Case(None), subj
        limit_at = float(m.group(1))
        return Case(a <= limit_at if m.group(2) in ("less", "fewer", "lower", "below") else a >= limit_at, a == limit_at, (subj or "",)), subj
    m = re.search(rf"\b(?:(not)\s+(?:in|within|between|from)|(outside|out of)|(between|within|in|from))\s+(?:the\s+)?(?:range\s+)?(?:of\s+)?"
                  rf"{NUM}\s*(?:and|to|-|\.\.)\s*{NUM}", flat)
    if m:                                                     # "month is not between 1 and 12", "outside 0..100"
        subj = _subject(clause, b, flat[:m.start()])
        a = number(subj.lower() if subj and b.contract.language != "python" else subj)
        if a is None:
            return Case(None), subj
        lo, hi = float(m.group(4)), float(m.group(5))
        return Case((lo <= a <= hi) == bool(m.group(3)), a in (lo, hi), (subj or "",)), subj
    m = re.match(r"\s*(?:an?\s+|the\s+|any\s+)?(negative|non-positive|zero|empty)\s+(\w+)", text, re.I)
    if m:                                                     # "raises ValueError for a negative n"
        text = f"{m.group(2)} is {'not positive' if m.group(1).lower() == 'non-positive' else m.group(1)}"
        clause = f"{m.group(2)} is"
        if m.group(1).lower() == "empty" and m.group(2) not in vals:
            text = clause = f"an empty {m.group(2)}"          # handled below: the only text or list argument
        elif m.group(2) not in vals:
            numeric = [k for k, v in vals.items() if isinstance(v, (int, float)) and not isinstance(v, bool)]
            if len(numeric) != 1 or any(v is UNKNOWN for v in vals.values()):
                return Case(None), carried
            text, clause = text.replace(m.group(2), numeric[0], 1), f"{numeric[0]} is"
    m = re.search(r"\b(?:is|are)\s+(not\s+)?(positive|negative|zero|none|empty)\b", text, re.I)
    if m:
        subj = _subject(clause, b, text[:m.start()]) or carried
        v = vals.get((subj or "").lower() if b.contract.language != "python" else subj or "", UNKNOWN)
        word, neg = m.group(2).lower(), bool(m.group(1))
        if v is UNKNOWN or subj is None:
            return Case(None), subj
        holds: bool | None = None
        limit = False
        if word == "none":
            holds = v is None
        elif word == "empty" and isinstance(v, SIZED):
            holds = len(v) == 0
        elif word in ("positive", "negative", "zero") and isinstance(v, (int, float)) and not isinstance(v, bool):
            holds = {"positive": v > 0, "negative": v < 0, "zero": v == 0}[word]
            limit = v == 0
        if holds is None:
            return Case(None), subj
        return Case(holds != neg, limit, (subj,)), subj
    m = re.search(rf"\b(\w+) of {NUM}\b", text)
    if m and m.group(1) in vals:
        a = number(m.group(1))
        return Case(None if a is None else a == float(m.group(2)), False, (m.group(1),)), m.group(1)
    m = re.search(r"\b(?:an?|the)?\s*empty\s+(\w+)", text, re.I)
    if m:
        sized = [k for k, v in vals.items() if isinstance(v, SIZED)]
        named = [k for k in sized if k.lower() == m.group(1).lower()]
        pick = named[0] if named else sized[0] if len(sized) == 1 else None
        if pick is None or any(v is UNKNOWN for k, v in vals.items() if k != pick and not named):
            return Case(None), pick
        return Case(len(vals[pick]) == 0, False, (pick,)), pick  # type: ignore[arg-type]
    return Case(None), carried


def holds(when: str, b: Bound) -> Case:
    """Evaluates "percent is greater than 100", "n is negative or over 12", "an empty list", ... for one call."""
    if not when.strip() or re.search(r"\bunless\b|\bexcept\b", when):
        return Case(None)
    in_range = re.search(rf"(?:between|from|range(?: of)?)\s+{NUM}\s+and\s+{NUM}", when)
    joined = [when] if in_range else re.split(r",?\s+and\s+(?!equal)", when)
    if len(joined) > 1:
        cases, carried = [], None
        for part in joined:
            c, carried = _clause(part, b, carried)
            cases.append(c)
        if any(c.holds is False for c in cases) and not re.search(r"\bor\b", when):
            return Case(False, any(c.on_limit for c in cases), tuple(p for c in cases for p in c.params))
        return Case(True if all(c.holds for c in cases) else None)
    cases, carried = [], None
    for part in re.split(r",?\s+or\s+(?!equal|(?:less|fewer|lower|below|more|greater|higher|above)\b(?!\s+than))", when):
        c, carried = _clause(part, b, carried)
        cases.append(c)
    params = tuple(p for c in cases for p in c.params)
    if any(c.holds for c in cases):
        return Case(True, any(c.on_limit and c.holds for c in cases), params)
    if all(c.holds is False for c in cases):
        return Case(False, any(c.on_limit for c in cases), params)
    return Case(None, params=params)


# ---------------- exception types ----------------

def is_subclass(child: str, parent: str, code: str = "") -> bool:
    """True when `except parent` also catches `child`: built-in hierarchy plus classes defined in the file."""
    if child == parent or parent in ("Exception", "BaseException", "Error", "Throwable", "StandardError", "RuntimeException") \
            and parent != "RuntimeException":
        return True
    a, p = getattr(builtins, child, None), getattr(builtins, parent, None)
    if isinstance(a, type) and isinstance(p, type):
        return issubclass(a, p)
    m = re.search(rf"^\s*class\s+{re.escape(child)}\s*(?:\(\s*([\w.]+)|extends\s+(\w+)|<\s*([\w:]+)|:\s*public\s+([\w:]+))", code, re.M)
    base = next((g for g in m.groups() if g), "") if m else ""
    base = re.split(r"[.:]+", base)[-1]
    if base and base != child:
        return is_subclass(base, parent, code)
    if parent == "RuntimeException":
        return child in ("IllegalArgumentException", "IllegalStateException", "ArithmeticException", "NullPointerException",
                         "IndexOutOfBoundsException", "InvalidArgumentException", "UnexpectedValueException",
                         "OutOfBoundsException", "RangeException", "UnsupportedOperationException", "NumberFormatException")
    return False


# ---------------- does the documentation decide? ----------------

@dataclass
class Expectation:
    kind: str                         # value | length | raises | truthy | falsy
    bound: Bound
    value: object = UNKNOWN           # expected value / length
    exc: str = ""                     # expected exception type for kind "raises" ("" = any)


@dataclass
class Decision:
    verdict: str                      # documented | contradicts | undocumented
    kind: str = ""                    # kind of mistake for "contradicts"
    reason: str = ""


TYPE_OK = {"int": (int, float), "float": (int, float), "str": (str,), "list": (list,), "dict": (dict,), "bool": (bool,),
           "tuple": (tuple,), "set": (set, frozenset)}


def same_value(a: object, b: object) -> bool:
    if isinstance(a, bool) != isinstance(b, bool):
        return False
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return abs(a - b) <= 1e-9 * max(1.0, abs(a), abs(b))
    return type(a) is type(b) and a == b


def _shown(v: object) -> str:
    return repr(v)[:60]


def _special_input(v: object) -> bool:
    """Inputs whose handling must be documented to count as documented: None, negative, zero, empty."""
    if v is None or v is UNKNOWN:
        return True
    if isinstance(v, bool):                 # a False flag is an ordinary value, not "zero"
        return False
    if isinstance(v, (int, float)):
        return v <= 0
    return isinstance(v, SIZED) and len(v) == 0


def raise_case(b: Bound, exc: str, code: str = "") -> Case:
    """Does the documentation say this call raises `exc` (or a subclass of it)? holds=None when it does not decide."""
    cases = [holds(r.when, b) for r in b.contract.raises if not exc or is_subclass(r.type, exc, code)]
    if any(c.holds for c in cases):
        return next(c for c in cases if c.holds)
    if cases and all(c.holds is False for c in cases):
        return Case(False, any(c.on_limit for c in cases), tuple(p for c in cases for p in c.params))
    return Case(None)


def _example_value(b: Bound) -> object:
    """The documented result for exactly this call, from the examples in the documentation."""
    for call_src, want in b.contract.examples:
        if b.contract.language == "python":
            try:
                node = ast.parse(call_src, mode="eval").body
            except SyntaxError:
                continue
            if not isinstance(node, ast.Call) or ast.unparse(node.func).split(".")[-1] != b.contract.name:
                continue
            ex, _, _ = bind(b.contract, node, {})
            value = _parse_value(want)
        else:
            i = call_src.find("(")
            if call_src[:i] != b.contract.name:
                continue
            ex, _, _ = bind_text(b.contract, split_args(call_src[i + 1:call_src.rfind(")")]), call_src)
            value = foreign_value(want)
        if ex and value is not UNKNOWN and all(v is not UNKNOWN for v in [*ex.values.values(), *b.values.values()]) \
                and ex.values.keys() == b.values.keys() and all(same_value(ex.values[k], b.values[k]) for k in ex.values):
            return value
    return UNKNOWN


def decide(e: Expectation, code: str = "") -> Decision | None:
    """Compares one expectation with the documentation. None = the documentation does not decide it."""
    b, c = e.bound, e.bound.contract
    name = c.label
    if e.kind == "raises":
        case = raise_case(b, e.exc, code)
        if case.holds:
            return Decision("documented", reason=f"{name}() documents {e.exc or 'an exception'} for this input")
        any_raise = raise_case(b, "", code)
        if any_raise.holds and e.exc:
            types = ", ".join(sorted({r.type for r in c.raises if holds(r.when, b).holds}))
            return Decision("contradicts", "wrong_exception",
                            f"the documentation of {name}() says {types} for this input, the test expects {e.exc}")
        ex = _example_value(b)
        if ex is not UNKNOWN:
            return Decision("contradicts", "contradicts_example",
                            f"the documentation of {name}() shows the result {_shown(ex)} for exactly this call")
        for s in c.specials:
            if holds(s.when, b).holds:
                return Decision("contradicts", "wrong_exception",
                                f"the documentation of {name}() gives {_shown(s.value)} for \"{s.when}\", not an exception")
        if case.holds is False:
            values = [b.values.get(p) for p in case.params]
            when = "; ".join(r.when for r in c.raises if is_subclass(r.type, e.exc or r.type, code))
            if case.on_limit or not any(_special_input(v) for k, v in b.values.items()):
                return Decision("contradicts", "wrong_boundary",
                                f"{name}() documents {e.exc or 'an exception'} only if {when}; the test passes "
                                f"{', '.join(map(_shown, values)) or 'ordinary values'}")
            return Decision("undocumented", reason=f"{name}() documents {e.exc or 'an exception'} only if {when}; the "
                                                   "documentation does not say what happens for this input")
        # only when no sentence talks about errors at all: one that was not understood must not count as silence
        if not c.raises and not re.search(r"(?i)\b(?:rais\w*|throw\w*|errors?|exceptions?|reject\w*|invalid|fails?)\b", c.doc):
            return Decision("undocumented", reason=f"the documentation of {name}() mentions no exception")
        return None
    # a value is expected
    case = raise_case(b, "", code)
    if case.holds:
        types = ", ".join(sorted({r.type for r in c.raises if holds(r.when, b).holds}))
        return Decision("contradicts", "wrong_return", f"{name}() documents {types} for this input, the test expects a result")
    if e.kind in ("truthy", "falsy"):
        want: object = e.kind == "truthy"
        ex = _example_value(b)
        if ex is not UNKNOWN:
            return Decision("documented", reason=f"documented example of {name}()") if bool(ex) == want else \
                Decision("contradicts", "contradicts_example", f"the documentation of {name}() shows {_shown(ex)} for this call")
        return None
    if e.value is UNKNOWN:
        return None
    documented = [(_example_value(b), "the documented example")]
    documented += [(s.value, f"\"{s.when}\"") for s in c.specials if holds(s.when, b).holds]
    for value, where in documented:
        if value is UNKNOWN:
            continue
        have = len(value) if e.kind == "length" and isinstance(value, SIZED) else value
        if same_value(have, e.value):
            return Decision("documented", reason=f"{name}() documents {_shown(value)} for {where}")
        if type(have) is type(e.value) or not isinstance(have, (list, tuple)):
            return Decision("contradicts", "contradicts_example",
                            f"{name}() documents {_shown(value)} for {where}; the test expects {_shown(e.value)}")
    if e.kind == "value" and c.returns and e.value is not None:
        ok = TYPE_OK[c.returns]
        if not isinstance(e.value, ok) or (isinstance(e.value, bool) and bool not in ok):
            return Decision("contradicts", "wrong_type",
                            f"{name}() is documented to return {c.returns}, the test expects {_shown(e.value)}")
    if e.kind == "value" and not c.returns and e.value is not None and c.examples:
        ex_values = [_parse_value(w) if c.language == "python" else foreign_value(w) for _, w in c.examples]
        kinds = {type(v) for v in ex_values if v is not UNKNOWN and v is not None}
        if len(kinds) == 1 and kinds <= {str, list, dict, bool} and type(e.value) not in kinds:
            return Decision("contradicts", "wrong_type", f"the documented examples of {name}() return "
                            f"{next(iter(kinds)).__name__}, the test expects {_shown(e.value)}")
    return None
