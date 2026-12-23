"""Decides which generated tests may be trusted. Deterministic: no model is called here.

1. Before running (`inspect`): every test is checked on its own against the signatures and the documentation of the file
   (core/contracts.py). A test that cannot be right is removed and reported with a reason, the others still run:
   broken syntax, unsafe calls, random input, nothing checked, wrong arguments, unknown methods, or an expectation that
   contradicts the documentation.
2. Run (`run_validated`): the remaining tests run in the sandbox. A test that stops the whole file from compiling is
   removed and the rest is run again. Code or tests that use random values or the clock run twice (flaky tests).
3. After running (`settle`): a failure becomes `source_bug` only with proof (the documentation decides the case, or the
   code crashed), `ambiguous_spec` when the documentation does not say what should happen, and stays `inconclusive` for
   the judge when neither is known.
"""
from __future__ import annotations

import ast
import hashlib
import math
import re
from dataclasses import dataclass, field

from core import contracts, sandbox, testcheck, testshape
from core.contracts import UNKNOWN, Bound, Contract, Decision, Expectation
from core.models import TestResult

MAX_ISOLATIONS = 3
NONDETERMINISTIC = re.compile(r"\b(?:random|secrets|uuid)\b|\btime\.time\(|\bnow\(\)|\btoday\(\)|Math\.random|new Date\(\)|"
                              r"Date\.now|\brand\b|\bmt_rand\b|\bSecureRandom\b|\bsystem_clock\b")


@dataclass
class TestInfo:
    """Structured facts about one generated test."""
    __test__ = False
    name: str
    source: str
    start: int = 0                    # first and last line in the test file (1-based)
    end: int = 0
    targets: list[str] = field(default_factory=list)          # functions of the file it calls
    expectations: list[Expectation] = field(default_factory=list)
    decisions: list[Decision | None] = field(default_factory=list)
    problem: str = ""                 # kind of mistake; "" = may run
    reason: str = ""

    @property
    def expects(self) -> str:
        kinds = {e.kind for e in self.expectations}
        return "exception" if kinds == {"raises"} else "value" if kinds and "raises" not in kinds else "mixed" if kinds else ""

    @property
    def basis(self) -> str:
        if self.decisions and all(d and d.verdict == "documented" for d in self.decisions):
            return "documented"
        if any(d and d.verdict == "undocumented" for d in self.decisions):
            return "undocumented"
        return "not decided"

    def reject(self, kind: str, reason: str) -> None:
        if not self.problem:
            self.problem, self.reason = kind, reason


# ---------------- finding the tests in the file ----------------

START = {
    "javascript": r"^[ \t]*(?:test|it)\s*\(\s*([\"'`])(?P<name>.+?)\1\s*,",
    "java": r"^[ \t]*(?:@\w+\s+)*public\s+static\s+void\s+(?P<name>test\w*)\s*\(\s*\)[^{]*\{",
    "go": r"^func\s+(?P<name>Test\w*)\s*\([^)]*\)\s*\{",
    "ruby": r"^(?P<indent>[ \t]*)(?:test|it)\s+([\"'])(?P<name>.+?)\2\s+do\b",
    "php": r"^[ \t]*test\s*\(\s*([\"'])(?P<name>.+?)\1\s*,",
    "c": r"^[ \t]*TEST\(\s*(?P<name>\w+)\s*\)\s*\{",
}
START["typescript"], START["cpp"] = START["javascript"], START["c"]


def blocks(tests: str, language: str) -> list[tuple[str, int, int]]:
    """(name, start offset, end offset) of every test of a non-Python test file."""
    out = []
    for m in re.finditer(START[language], tests, re.M):
        if language == "ruby":
            end = re.compile(rf"^{m.group('indent')}end\b.*$", re.M).search(tests, m.end())
            stop = end.end() if end else -1
            if end is None and re.search(r"\bend\s*$", tests[m.end():].split("\n", 1)[0]):
                stop = m.end() + len(tests[m.end():].split("\n", 1)[0])
        elif language in ("javascript", "typescript", "php"):
            stop = contracts.balanced(tests, tests.index("(", m.start()))
            stop = stop + 1 if 0 < stop < len(tests) and tests[stop] == ";" else stop
        else:
            stop = contracts.balanced(tests, m.end() - 1)
        if stop > 0:
            out.append((m.group("name"), m.start(), stop))
    return out


def remove_tests(tests: str, names: set[str], language: str) -> str:
    """The test file without the named tests; everything else (imports, helpers) stays."""
    if not names:
        return tests
    if language == "python":
        try:
            tree = ast.parse(tests)
        except SyntaxError:
            return tests
        lines = tests.split("\n")
        drop: set[int] = set()
        for n in tree.body:
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in names:
                first = min([n.lineno, *(d.lineno for d in n.decorator_list)])
                drop |= set(range(first, (n.end_lineno or n.lineno) + 1))
        return "\n".join(l for i, l in enumerate(lines, 1) if i not in drop)
    out, last = "", 0
    for name, a, b in blocks(tests, language):
        if name in names:
            out += tests[last:a]
            last = b
    return out + tests[last:]


# ---------------- Python: one test ----------------

BROAD = {"Exception", "BaseException", "AssertionError"}
UNSAFE_CALLS = re.compile(r"^(?:os\.(?:system|popen|kill|killpg|exec\w*|spawn\w*|fork|removedirs|chown|setuid)|subprocess\.\w+|"
                          r"shutil\.(?:rmtree|move|disk_usage)|socket\.\w+|requests\.\w+|httpx\.\w+|urllib\.request\.\w+|"
                          r"ctypes\.\w+|eval|exec|compile|__import__|sys\.exit|os\._exit|exit|quit)$")
FILE_REMOVE = re.compile(r"^os\.(?:remove|unlink|rmdir|rename|replace)$")
RANDOM_CALLS = re.compile(r"^(?:random\.(?!seed|Random)\w+|secrets\.\w+|uuid\.uuid[14]|os\.urandom)$")


def _dotted(node: ast.AST) -> str:
    try:
        return ast.unparse(node)
    except Exception:  # noqa: BLE001 - only used for pattern matching
        return ""


def _is_true_literal(node: ast.AST) -> bool:
    v = contracts.evaluate(node)
    return v is not UNKNOWN and bool(v)


def _cannot_fail(node: ast.AST, built: dict[str, str] | None = None) -> bool:
    """Assertions that hold for every value: True, `x or True`, `len(x) >= 0`, isinstance(x, object), `x == x`,
    `x is None or x is not None`. `built` maps names bound to `SomeClass(...)` of the file to the class: such an object
    is never None and always an instance of its class (`r = RateLimiter(3); assert r is not None`)."""
    built = built or {}
    if _is_true_literal(node):
        return True
    if isinstance(node, ast.Compare) and len(node.ops) == 1 and isinstance(node.left, ast.Name) and node.left.id in built \
            and isinstance(node.ops[0], (ast.IsNot, ast.NotEq)) and isinstance(node.comparators[0], ast.Constant) \
            and node.comparators[0].value is None:
        return True
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "isinstance" and len(node.args) == 2 \
            and isinstance(node.args[0], ast.Name) and node.args[0].id in built and ast.unparse(node.args[1]) == built[node.args[0].id]:
        return True
    if isinstance(node, ast.BoolOp):
        if isinstance(node.op, ast.And):
            return all(_cannot_fail(v, built) for v in node.values)
        texts = {ast.unparse(v) for v in node.values}
        negated = {ast.unparse(v.operand) for v in node.values if isinstance(v, ast.UnaryOp) and isinstance(v.op, ast.Not)}
        nones = {(ast.unparse(v.left), type(v.ops[0])) for v in node.values if isinstance(v, ast.Compare) and len(v.ops) == 1
                 and isinstance(v.comparators[0], ast.Constant) and v.comparators[0].value is None}
        return any(_cannot_fail(v, built) for v in node.values) or bool(texts & negated) or \
            any((x, ast.Is) in nones and (x, ast.IsNot) in nones for x, _ in nones)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "isinstance" and len(node.args) == 2:
        return ast.unparse(node.args[1]) == "object"
    if isinstance(node, ast.Compare) and len(node.ops) == 1:
        left, op, right = node.left, node.ops[0], node.comparators[0]
        if isinstance(left, ast.Call) and ast.unparse(left.func) == "len":
            return isinstance(right, ast.Constant) and ((isinstance(op, ast.GtE) and right.value == 0) or (isinstance(op, ast.Gt) and right.value == -1))
        return isinstance(op, (ast.Eq, ast.Is)) and isinstance(left, (ast.Name, ast.Attribute)) and ast.dump(left) == ast.dump(right)
    return False


def _calls(node: ast.AST) -> list[ast.Call]:
    return [n for n in ast.walk(node) if isinstance(n, ast.Call)]


class _PythonTest:
    """Reads one test function: literal variables, objects created from the file's classes, calls and expectations."""

    def __init__(self, fn: ast.FunctionDef | ast.AsyncFunctionDef, known: dict[str, Contract], classes: set[str], defined: set[str],
                 code: str):
        self.fn, self.known, self.classes, self.defined, self.code = fn, known, classes, defined, code
        self.env: dict[str, object] = {}
        self.objects: dict[str, str] = {}
        self.results: dict[str, ast.Call] = {}
        counts: dict[str, int] = {}
        for n in ast.walk(fn):
            if isinstance(n, ast.Name) and isinstance(n.ctx, (ast.Store, ast.Del)):
                counts[n.id] = counts.get(n.id, 0) + 1
        for n in ast.walk(fn):                       # in source order for straight-line tests
            if isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name):
                name = n.targets[0].id
                if counts.get(name) != 1:
                    continue
                v = contracts.evaluate(n.value, self.env)
                if v is not UNKNOWN:
                    self.env[name] = v
                elif isinstance(n.value, ast.Call):
                    if isinstance(n.value.func, ast.Name) and n.value.func.id in classes:
                        self.objects[name] = n.value.func.id
                    else:
                        self.results[name] = n.value
        self.mutated = {n.func.value.id for n in _calls(fn) if isinstance(n.func, ast.Attribute)
                        and isinstance(n.func.value, ast.Name)
                        and n.func.attr in ("append", "extend", "insert", "pop", "remove", "clear", "update", "sort", "reverse", "add")}
        self.mutated |= {n.value.id for n in ast.walk(fn) if isinstance(n, ast.Subscript) and isinstance(n.ctx, (ast.Store, ast.Del))
                         and isinstance(n.value, ast.Name)}
        for name in self.mutated:
            self.env.pop(name, None)

    def contract_of(self, call: ast.Call) -> tuple[Contract | None, str]:
        """(contract, unknown method). Replaced names (mock, monkeypatch) are not looked at: see `local_names`."""
        f = call.func
        if isinstance(f, ast.Name):
            if f.id in self.local:
                return None, ""
            if f.id in self.classes:
                return self.known.get(f"{f.id}.__init__"), ""
            return self.known.get(f.id), ""
        if isinstance(f, ast.Attribute):
            owner = ""
            if isinstance(f.value, ast.Name):
                owner = self.objects.get(f.value.id, "") or (f.value.id if f.value.id in self.classes else "")
            elif isinstance(f.value, ast.Call) and isinstance(f.value.func, ast.Name) and f.value.func.id in self.classes:
                owner = f.value.func.id
            if owner:
                c = self.known.get(f"{owner}.{f.attr}")
                return c, "" if c or f.attr in self.members(owner) else f"{owner}.{f.attr}"
        return None, ""

    def members(self, cls: str) -> set[str]:
        """Names an object of the class may have; '*' semantics (everything) when the class has bases or __getattr__."""
        for n in ast.walk(ast.parse(self.code)):
            if isinstance(n, ast.ClassDef) and n.name == cls:
                if n.bases or n.keywords or n.decorator_list or any(isinstance(m, ast.FunctionDef) and m.name == "__getattr__" for m in n.body):
                    return _Everything()
                names = {x.attr for x in ast.walk(n) if isinstance(x, ast.Attribute)} | set(dir(object))
                names |= {x.name for x in n.body if isinstance(x, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))}
                names |= {x.id for x in ast.walk(n) if isinstance(x, ast.Name) and isinstance(x.ctx, ast.Store)}
                return names
        return _Everything()

    @property
    def local(self) -> set[str]:
        names = {a.arg for a in self.fn.args.args}
        for n in ast.walk(self.fn):
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and n is not self.fn:
                names.add(n.name)
            elif isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store):
                names.add(n.id)
        return names

    # ---- expectations ----

    def bound(self, call: ast.Call) -> Bound | None:
        c, _ = self.contract_of(call)
        return contracts.bind(c, call, self.env)[0] if c else None

    def target_call(self, node: ast.AST) -> tuple[ast.Call | None, str]:
        """(call to the file, kind) when the expression is such a call, len(call), or a variable holding its result."""
        if isinstance(node, ast.Name) and node.id in self.results and node.id not in self.mutated:
            return self.target_call(self.results[node.id])
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id == "len" and len(node.args) == 1:
                inner, kind = self.target_call(node.args[0])
                return (inner, "length") if kind == "value" else (None, "")
            if self.contract_of(node)[0]:
                return node, "value"
        return None, ""

    def expectations(self) -> list[Expectation]:
        out: list[Expectation] = []
        for n in ast.walk(self.fn):
            if isinstance(n, ast.Assert):
                out += self._from_assert(n.test)
            elif isinstance(n, (ast.With, ast.AsyncWith)):
                for item in n.items:
                    exc = _raises_arg(item.context_expr)
                    if exc is not None:
                        out += self._raises_in(n.body, exc)
            elif isinstance(n, ast.Try):
                exc = _try_expects(n, self.fn)
                if exc:
                    out += self._raises_in(n.body, exc)
        return out

    def _raises_in(self, body: list[ast.stmt], exc: str) -> list[Expectation]:
        calls = [c for s in body for c in _calls(s) if self.contract_of(c)[0]]
        # the call that ends last: earlier ones are setup, and Cart().add(x) ends after Cart()
        b = self.bound(max(calls, key=lambda c: (c.end_lineno or 0, c.end_col_offset or 0))) if calls else None
        return [Expectation("raises", b, exc=exc)] if b else []

    def _from_assert(self, test: ast.AST) -> list[Expectation]:
        if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.And):
            return [e for v in test.values for e in self._from_assert(v)]
        negated = isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not)
        inner = test.operand if isinstance(test, ast.UnaryOp) and negated else test
        call, kind = self.target_call(inner)
        if call and kind == "value":
            b = self.bound(call)
            return [Expectation("falsy" if negated else "truthy", b)] if b else []
        if isinstance(test, ast.Compare) and len(test.ops) == 1 and isinstance(test.ops[0], (ast.Eq, ast.Is)):
            left, right = test.left, test.comparators[0]
            for a, other in ((left, right), (right, left)):
                call, kind = self.target_call(a)
                if not call:
                    continue
                b = self.bound(call)
                if isinstance(other, ast.Call) and _dotted(other.func).endswith("approx") and other.args:
                    other = other.args[0]
                return [Expectation("length" if kind == "length" else "value", b, contracts.evaluate(other, self.env))] if b else []
        return []


class _Everything(set):
    def __contains__(self, item: object) -> bool:
        return True


def _raises_arg(node: ast.AST) -> str | None:
    """'ValueError' for pytest.raises(ValueError) / self.assertRaises(ValueError); '' for a tuple of types."""
    if isinstance(node, ast.Call) and re.search(r"(?:^|\.)(?:raises|assertRaises\w*)$", _dotted(node.func)) and node.args:
        a = node.args[0]
        return "" if isinstance(a, ast.Tuple) else _dotted(a).split(".")[-1]
    return None


def _try_expects(node: ast.Try, fn: ast.AST) -> str:
    """The exception type of "try: call() / except ValueError: return / assert False" style tests, else ''."""
    if len(node.handlers) != 1 or node.handlers[0].type is None:
        return ""
    h = node.handlers[0]
    if not all(isinstance(s, (ast.Return, ast.Pass)) or (isinstance(s, ast.Assert) and _is_true_literal(s.test)) for s in h.body):
        return ""
    fails = [n for n in ast.walk(fn) if (isinstance(n, ast.Assert) and contracts.evaluate(n.test) is False)
             or (isinstance(n, ast.Raise) and "AssertionError" in _dotted(n))
             or (isinstance(n, ast.Call) and _dotted(n.func).endswith((".fail", "pytest.fail")))]
    name = _dotted(h.type).split(".")[-1]
    return name if fails and name.isidentifier() else ""


def _random_guess(fn: ast.AST) -> bool:
    """True when the test uses unseeded random values and compares them with something fixed."""
    calls = [_dotted(c.func) for c in _calls(fn)]
    if any(c in ("random.seed", "random.Random") for c in calls) or not any(RANDOM_CALLS.match(c) for c in calls):
        return False
    tainted = {"random", "secrets", "uuid"}
    for _ in range(3):
        for n in ast.walk(fn):
            if isinstance(n, ast.Assign) and tainted & {x.id for x in ast.walk(n.value) if isinstance(x, ast.Name)}:
                tainted |= {x.id for t in n.targets for x in ast.walk(t) if isinstance(x, ast.Name)}
    for n in ast.walk(fn):
        if isinstance(n, ast.Assert) and isinstance(n.test, ast.Compare):
            sides = [n.test.left, *n.test.comparators]
            hit = [bool(tainted & {x.id for x in ast.walk(s) if isinstance(x, ast.Name)}) for s in sides]
            if any(hit) and not all(hit):
                return True                        # a random value against a constant
    return False


def _unsafe_python(t: _PythonTest) -> str:
    temp = {n.targets[0].id for n in ast.walk(t.fn) if isinstance(n, ast.Assign) and isinstance(n.targets[0], ast.Name)
            and "tempfile" in _dotted(n.value)}
    for c in _calls(t.fn):
        name = _dotted(c.func)
        root = name.split(".")[0]
        if root in t.defined or root in t.local:      # the file's own function, or a stand-in made by the test
            continue
        literal = contracts.evaluate(c.args[0], t.env) if c.args else UNKNOWN
        if name == "shutil.rmtree" and c.args and isinstance(c.args[0], ast.Name) and c.args[0].id in temp:
            continue
        if UNSAFE_CALLS.match(name):
            return f"{name}()"
        outside = isinstance(literal, str) and (literal.startswith(("/", "~", "\\")) or ".." in literal or re.match(r"[A-Za-z]:", literal))
        if FILE_REMOVE.match(name) and outside:
            return f"{name}({literal!r})"
        if name == "open" and outside and len(c.args) > 1 and str(contracts.evaluate(c.args[1])).strip("bt+")[:1] in ("w", "a", "x"):
            return f"open({literal!r}, 'w')"
    return ""


def _inspect_python(info: TestInfo, fn: ast.FunctionDef | ast.AsyncFunctionDef, known: dict[str, Contract], classes: set[str],
                    defined: set[str], code: str) -> None:
    t = _PythonTest(fn, known, classes, defined, code)
    names = {n.id for n in ast.walk(fn) if isinstance(n, ast.Name)}
    info.targets = sorted({c.label for x in _calls(fn) if (c := t.contract_of(x)[0])})
    if why := _unsafe_python(t):
        info.reject("unsafe", f"the test calls {why}; generated tests may not run commands, delete folders or use the network")
    asserts = [n for n in ast.walk(fn) if isinstance(n, ast.Assert)]
    unittest_style = [c for c in _calls(fn) if re.search(r"(?:^self\.assert\w+|\.assert_(?:called|any|has)\w*|pytest\.fail|raises)$",
                                                         _dotted(c.func))]
    raising = [n for n in ast.walk(fn) if isinstance(n, ast.Raise)]
    helpers = {n for n in names if re.match(r"(?:assert|check|verify|expect)", n) and n not in defined}
    if not asserts and not unittest_style and not raising and not helpers:
        info.reject("no_assertion", "the test checks nothing: it has no assertion")
    elif defined and not names & defined and "target" not in names:
        info.reject("no_target_call", "the test never uses anything from the reviewed file")
    elif asserts and not unittest_style and not raising and not helpers:
        built = {t.id: n.value.func.id for n in ast.walk(fn) if isinstance(n, ast.Assign) and isinstance(n.value, ast.Call)
                 and isinstance(n.value.func, ast.Name) and n.value.func.id in classes for t in n.targets if isinstance(t, ast.Name)}
        rebound = [t.id for n in ast.walk(fn) if isinstance(n, (ast.Assign, ast.AugAssign, ast.AnnAssign))
                   for t in (n.targets if isinstance(n, ast.Assign) else [n.target]) if isinstance(t, ast.Name)]
        built = {k: v for k, v in built.items() if rebound.count(k) == 1}
        useful = [a for a in asserts if not _cannot_fail(a.test, built)]
        if not useful:
            info.reject("vacuous", "every assertion is true by itself, so the test can never fail")
        elif all(isinstance(a.test, ast.Compare) and len(a.test.ops) == 1 and isinstance(a.test.ops[0], (ast.Eq, ast.Is))
                 and ast.dump(a.test.left) == ast.dump(a.test.comparators[0]) for a in useful):
            info.reject("self_comparison", "the test compares an expression with itself")
    for n in ast.walk(fn):
        if not isinstance(n, ast.Try):
            continue
        checks = [x for s in n.body for x in ast.walk(s) if isinstance(x, ast.Assert)]
        for h in n.handlers:
            types = [_dotted(x).split(".")[-1] for x in (h.type.elts if isinstance(h.type, ast.Tuple) else [h.type])] if h.type else ["BaseException"]
            handled = any(isinstance(x, (ast.Raise, ast.Assert)) for s in h.body for x in ast.walk(s))
            if checks and set(types) & BROAD and not handled:
                info.reject("swallowed_assertion", f"a failed assertion is caught by 'except {types[0]}', so the test cannot fail")
    if _random_guess(fn):
        info.reject("non_deterministic", "the test compares random input with a fixed expectation")
    tolerant = [c for n in ast.walk(fn) if isinstance(n, (ast.With, ast.AsyncWith))
                for i in n.items if _raises_arg(i.context_expr) in ("TypeError", "AttributeError", "Exception", "") for c in _calls(n)]
    for c in _calls(fn):
        contract, missing = t.contract_of(c)
        if c in tolerant:
            continue                                   # the wrong call is the point of the test
        if missing:
            info.reject("unknown_method", f"{missing} does not exist in the file")
        elif contract:
            _, kind, reason = contracts.bind(contract, c, t.env)
            if kind:
                info.reject(kind, reason)
    info.expectations = t.expectations()


# ---------------- other languages: one test ----------------

UNSAFE_FOREIGN = {
    "javascript": r"child_process|process\.exit|\beval\(|new Function\(|\bfetch\(|require\(\s*[\"'](?:node:)?(?:net|http|https|dgram)[\"']|rmSync|rmdirSync",
    "java": r"Runtime\.getRuntime|ProcessBuilder|System\.exit|java\.net\.|HttpClient",
    "go": r"exec\.Command|os\.RemoveAll|\"net(?:/http)?\"|os\.Exit|syscall\.",
    "ruby": r"\bsystem\(|\bsystem\s+[\"']|`[^`]+`|\bexec\b|FileUtils\.rm|Net::HTTP|\beval\b|\bexit\b|TCPSocket",
    "php": r"\b(?:shell_exec|exec|system|passthru|proc_open|popen|eval|unlink|rmdir|curl_exec|fsockopen|exit|die)\s*\(",
    "c": r"\b(?:system|popen|exec[lv]\w*|fork|remove|unlink|socket|exit|abort)\s*\(",
}
UNSAFE_FOREIGN["typescript"], UNSAFE_FOREIGN["cpp"] = UNSAFE_FOREIGN["javascript"], UNSAFE_FOREIGN["c"]
CHECK_CALL = {
    "javascript": r"\bassert(?:\.\w+)?\s*\(|\bexpect\s*\(", "java": r"\bCheck\.\w+\s*\(|\bthrow\b|\bassert\b",
    "go": r"\bt\.(?:Error|Errorf|Fatal|Fatalf|Fail|FailNow)\s*\(", "ruby": r"\bassert\w*\b|\brefute\w*\b|\braise\b|\bflunk\b",
    "php": r"\bassert\w*\s*\(|\bthrow\b", "c": r"\bCHECK\w*\s*\(|\bthrow\b",
}
CHECK_CALL["typescript"], CHECK_CALL["cpp"] = CHECK_CALL["javascript"], CHECK_CALL["c"]
ALWAYS = re.compile(r"\|\|\s*true\b|\bor\s+true\b|(?:\.length|\.size\(\)|\.size|\.count|len\([^()]*\)|count\([^()]*\))\s*>=\s*0\s*$|"
                    r"^(?P<x>[$\w.]+)\s*={2,3}\s*(?P=x)$")
CONSTANT = re.compile(r"^(?:true|false|!true|!false|1|0|\d+\s*==\s*\d+|([\"']).*?\1\s*==\s*\1.*?\1|(\S+)\s*===?\s*\2)$")


def _foreign_call(text: str, known: dict[str, Contract]) -> tuple[Contract, list[str], str] | None:
    """(contract, argument texts, source) when the text is exactly one call to a function of the file."""
    t = text.strip().rstrip(";")
    m = re.match(r"^(?:await\s+)?(?:[A-Z]\w*(?:\.|::))?\$?([A-Za-z_]\w*[?!]?)\s*\(", t)
    if m and m.group(1) in known:
        end = contracts.balanced(t, m.end() - 1)
        if end > 0 and not re.sub(r"^\.(?:c_str|toString)\(\)", "", t[end:]).strip():
            return known[m.group(1)], contracts.split_args(t[m.end():end - 1]), t[:end]
    return None


def _assertions(body: str, language: str) -> list[tuple[str, list[str]]]:
    out = []
    for m in re.finditer(CHECK_CALL[language], body):
        head = re.split(r"[\s(]", m.group(0).strip())[0]
        if body[m.end() - 1] == "(":
            end = contracts.balanced(body, m.end() - 1)
            if end > 0:
                out.append((head, contracts.split_args(body[m.end():end - 1])))
        elif language == "ruby":
            line = body[m.end():].split("\n", 1)[0]
            if line.lstrip().startswith("("):
                a = m.end() + line.index("(")
                end = contracts.balanced(body, a)
                args = contracts.split_args(body[a + 1:end - 1]) if end > 0 else []
                block = re.match(r"\s*\{(.*?)\}\s*$", body[end:].split("\n", 1)[0]) if end > 0 else None
                out.append((head, args + ([block.group(1)] if block else [])))
            else:
                out.append((head, contracts.split_args(line)))
    return out


def _foreign_expectations(body: str, language: str, known: dict[str, Contract]) -> list[Expectation]:
    out: list[Expectation] = []

    def value(call_text: str, want: str) -> None:
        length = re.match(r"^(?:len|count|strlen)\((.*)\)$|^(.*?)\.(?:length|size\(\)|size|count)$", call_text.strip(), re.S)
        inner = next((g for g in length.groups() if g), "") if length else call_text
        hit = _foreign_call(inner, known)
        if hit:
            b, _, _ = contracts.bind_text(*hit)
            if b:
                out.append(Expectation("length" if length else "value", b, contracts.foreign_value(want)))

    def raises(call_text: str, exc: str) -> None:
        inner = re.sub(r"^\s*(?:\(\)\s*(?:=>|->)|function\s*\(\)[^{]*)\s*\{?\s*|\s*;?\s*\}?\s*$", "", call_text.strip())
        hit = _foreign_call(inner, known)
        if hit:
            b, _, _ = contracts.bind_text(*hit)
            if b:
                out.append(Expectation("raises", b, exc=exc))

    for head, args in _assertions(body, language):
        if language in ("javascript", "typescript"):
            if head.endswith((".throws", ".rejects")) and args:
                raises(args[0], args[1] if len(args) > 1 and re.fullmatch(r"[A-Z]\w*", args[1]) else "")
            elif re.search(r"\.(?:strictEqual|equal|deepEqual|deepStrictEqual)$", head) and len(args) >= 2:
                value(args[0], args[1])
        elif language == "java":
            if head == "Check.eq" and len(args) >= 2:
                value(args[1], args[0])
            elif head == "Check.throwsAny" and args:
                raises(args[0], "")
        elif language == "ruby":
            if head == "assert_equal" and len(args) >= 2:
                value(args[1], args[0])
            elif head == "assert_raises" and len(args) >= 2:
                raises(args[-1], args[0])
        elif language == "php":
            if head == "assert_equal" and len(args) >= 2:
                value(args[1], args[0])
            elif head == "assert_throws" and args:
                raises(args[0], "")
        elif language in ("c", "cpp"):
            if head.startswith("CHECK_EQ") and len(args) >= 2:
                value(args[1], args[0])
            elif head == "CHECK" and args and "==" in args[0]:
                left, _, right = args[0].partition("==")
                value(left, right)
    if language == "go":
        var = {m.group(1): m.group(2) for m in re.finditer(r"(\w+)(?:\s*,\s*\w+)?\s*:=\s*([^;\n{]+)", body)}
        for m in re.finditer(r"if\s+(?:[^;{]*;\s*)?(\w+)\s*!=\s*([^{&|]+?)\s*\{", body):
            if m.group(1) in var and m.group(2) != "nil":
                value(var[m.group(1)], m.group(2))
    return out


def _inspect_foreign(info: TestInfo, language: str, known: dict[str, Contract], names: set[str]) -> None:
    body = re.sub(r"(?m)^\s*(?://|#(?!include)).*$", "", info.source)
    if m := re.search(UNSAFE_FOREIGN[language], body):
        if re.split(r"\W", m.group(0))[0] not in names:
            info.reject("unsafe", f"the test uses {m.group(0).strip('( ')}; generated tests may not run commands, stop the "
                                  "program, delete files or use the network")
    used = {n for n in names if re.search(rf"(?<![\w$]){re.escape(n)}(?![\w])", body)}
    info.targets = sorted(used & set(known)) or sorted(used)
    checks = _assertions(body, language)
    if not re.search(CHECK_CALL[language], body):
        info.reject("no_assertion", "the test checks nothing: it has no assertion")
    elif names and not used:
        info.reject("no_target_call", "the test never uses anything from the reviewed file")
    elif checks and language != "go":
        def constant(head: str, args: list[str]) -> bool:
            if args and re.search(r"(?:ok|assert|isTrue|assert_true|CHECK|assert\.ok)$", head) and ALWAYS.search(args[0].strip()):
                return True
            if not args or any(re.search(rf"(?<![\w$]){re.escape(n)}(?![\w])", a) for a in args for n in names):
                return False
            if re.search(r"(?:ok|assert|isTrue|assert_true|CHECK|assert\.ok)$", head):
                return bool(CONSTANT.match(args[0].strip()))
            return len(args) >= 2 and contracts.foreign_value(args[0]) is not UNKNOWN and contracts.foreign_value(args[0]) == contracts.foreign_value(args[1])
        if all(constant(h, a) for h, a in checks):
            info.reject("vacuous", "every assertion is true by itself, so the test can never fail")
        elif all(len(a) >= 2 and a[0].strip() == a[1].strip() and "(" in a[0] for _, a in checks):
            info.reject("self_comparison", "the test compares an expression with itself")
    for m in re.finditer(r"(?<![\w$.:])(?:[A-Z]\w*(?:\.|::))?([A-Za-z_]\w*[?!]?)\(", body):
        c = known.get(m.group(1))
        if c is None:
            continue
        end = contracts.balanced(body, m.end() - 1)
        if end < 0:
            continue
        _, kind, reason = contracts.bind_text(c, contracts.split_args(body[m.end():end - 1]), body[m.start():end])
        tolerated = language in ("php", "ruby") and re.search(r"assert_(?:throws|raises)", body[:m.start()].rsplit("\n", 1)[-1])
        if kind and not tolerated:
            info.reject(kind, reason)
    info.expectations = _foreign_expectations(body, language, known)


# ---------------- inspect all tests ----------------

def _defined_names(code: str) -> set[str]:
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return set()
    out: set[str] = set()
    for n in tree.body:
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            out.add(n.name)
        elif isinstance(n, (ast.Assign, ast.AnnAssign)):
            for t in n.targets if isinstance(n, ast.Assign) else [n.target]:
                out |= {x.id for x in ast.walk(t) if isinstance(x, ast.Name)}
    return out


def _unique(items: list[Contract]) -> dict[str, Contract]:
    """Functions by name; overloaded names are left out, because a call may mean any of them."""
    count: dict[str, int] = {}
    for c in items:
        count[c.label] = count.get(c.label, 0) + 1
    return {c.label: c for c in items if count[c.label] == 1}


def _join_broken_strings(part: str) -> str:
    """A model that writes \\n once inside a JSON answer produces a real line break in the middle of a string
    (laptop: "unterminated f-string literal"). Joining the two lines with \\n gives back what it wrote. The text is only
    changed when the whole test parses afterwards."""
    lines = part.split("\n")
    for _ in range(12):
        try:
            ast.parse("\n".join(lines))
            return "\n".join(lines)
        except SyntaxError as e:
            i = (e.lineno or 0) - 1
            if "unterminated" not in str(e.msg) or "triple" in str(e.msg) or not 0 <= i < len(lines) - 1:
                return part
            lines[i:i + 2] = [lines[i] + "\\n" + lines[i + 1]]
    return part


def _recover(tests: str) -> tuple[str, list[TestInfo]]:
    """One test with broken syntax must not cost the others: keep every block that parses on its own."""
    parts = re.split(r"(?m)^(?=(?:@|(?:async )?def |class |import |from |[A-Za-z_]\w*\s*=))", tests)
    keep, bad = "", []
    for p in parts:
        p = _join_broken_strings(p)
        try:
            ast.parse(p)
            keep += p
            continue
        except SyntaxError as e:
            m = re.search(r"def\s+(test_\w+)", p)
            if m:
                bad.append(TestInfo(m.group(1), p, problem="syntax_error", reason=f"the test does not parse: {e.msg}"))
    return keep, bad


def inspect(code: str, tests: str, language: str, module: str = "") -> tuple[str, list[TestInfo]]:
    """Facts and verdict for every test, plus the test source to run (the caller removes the rejected tests)."""
    found = contracts.extract(code, language)
    known = _unique(found)
    infos: list[TestInfo] = []
    if language == "python":
        broken: list[TestInfo] = []
        try:
            tree = ast.parse(tests)
        except SyntaxError:
            tests, broken = _recover(tests)
            try:
                tree = ast.parse(tests)
            except SyntaxError:
                return tests, broken
        if code:
            tests, lost = testshape.normalize(code, tests, module)      # classes to functions, flushed files, real module name
            broken += [TestInfo(n, "", problem="unsupported_class", reason=why) for n, why in lost.items()]
        before = tests.count("\n")
        tests, problems = testcheck.prepare_python(code, tests)
        added = tests.count("\n") - before                 # import lines prepare_python put in front
        tree = ast.parse(tests)
        undefined = [(int(m.group(1)), p) for p in problems if (m := re.match(r"tests line (\d+)", p))]
        defined, classes = _defined_names(code), {c.cls for c in found if c.cls}
        classes |= {n.name for n in ast.parse(code).body if isinstance(n, ast.ClassDef)} if defined else set()
        lines = tests.split("\n")
        seen: dict[str, str] = {}
        for fn in tree.body:
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) or not fn.name.startswith("test_"):
                continue
            info = TestInfo(fn.name, "\n".join(lines[fn.lineno - 1:fn.end_lineno]), fn.lineno, fn.end_lineno or fn.lineno)
            _inspect_python(info, fn, known, classes, defined, code)
            for ln, why in undefined:
                if fn.lineno <= ln + added <= info.end:
                    info.reject("undefined_name", re.sub(r"^tests line \d+ uses", "the test uses", why))
            body = "\n".join(ast.dump(s) for s in fn.body if not (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant)))
            if body in seen:
                info.reject("duplicate", f"the test is identical to {seen[body]}")
            seen.setdefault(body, fn.name)
            infos.append(info)
        infos += broken
    else:
        names = set(known) | {c.name for c in found}
        names |= set(re.findall(r"(?m)^\s*(?:export\s+)?(?:public\s+|final\s+|abstract\s+)*(?:class|struct|interface|module|type)\s+([A-Za-z_]\w*)", code))
        seen = {}
        for name, a, b in blocks(tests, language):
            info = TestInfo(name, tests[a:b], tests[:a].count("\n") + 1, tests[:b].count("\n") + 1)
            _inspect_foreign(info, language, known, names)
            body = re.sub(r"\s+", " ", tests[a:b].replace(name, "", 1))
            if body in seen:
                info.reject("duplicate", f"the test is identical to {seen[body]}")
            seen.setdefault(body, name)
            infos.append(info)
    for info in infos:
        info.decisions = [contracts.decide(e, code) for e in info.expectations]
        for d in info.decisions:
            if d and d.verdict == "contradicts":
                info.reject(d.kind, d.reason)
    return tests, infos


# ---------------- after running ----------------

NOT_RAISED = re.compile(r"DID NOT RAISE|expected \w*(?:Error|Exception)|should have (?:raised|thrown)|Missing expected exception|"
                        r"no exception|nothing was (?:raised|thrown)|did not throw", re.I)
OTHER_TYPE = re.compile(r"instance of \"(?P<want>\w+)\"\. Received \"(?P<got>\w+)\"")
RETURNED = re.compile(r"\[returned: (?P<value>.*)\]")
ERROR_TYPE = re.compile(r"^(?:[\w.\\:]*[.\\:])?([A-Z]\w*)\b")
DEFINITION = re.compile(r"^\s*(?:async\s+)?(?:def|function|func|fn|public|private|protected|static)\b")
ARITY_ERROR = re.compile(r"wrong number of arguments|Too few arguments|Too many arguments|takes \d+ positional|missing \d+ required")
MENTIONS_MISSING = re.compile(r"(?i)\b(missing|unknown|not found|does not exist|doesn't exist|absent|not in|no such|not exist)\b")


DECODE_ERRORS = ("SyntaxError", "UnpicklingError", "JSONDecodeError", "UnicodeDecodeError", "BinasciiError", "BadZipFile", "ParserError")


def _literal(text: str) -> object:
    try:
        return ast.literal_eval(text)
    except (ValueError, SyntaxError):
        return UNKNOWN


def _wrong_input(info: TestInfo, error: str) -> str:
    """Why a crash comes from input the documentation never promised to handle; "" when it does not."""
    kind = (ERROR_TYPE.match(error) or [None, ""])[1]
    for e in info.expectations:
        c = e.bound.contract
        values = {k: v for k, v in e.bound.values.items() if k in e.bound.given}
        if kind == "KeyError" and not MENTIONS_MISSING.search(c.doc):
            key = re.match(r"KeyError: (.+?)(?: \(target|$)", error)
            k = _literal(key.group(1)) if key else UNKNOWN
            if k is not UNKNOWN and any(v is not UNKNOWN and type(v) is type(k) and v == k for v in values.values()):
                return f"the test passes {k!r}, a key that its own data does not contain; {c.label}() does not document this case"
        if kind in DECODE_ERRORS and not re.search(r"(?i)invalid|corrupt|malformed|broken|\berrors?\b", c.doc):
            return f"the input cannot be decoded ({kind}); {c.label}() does not document what happens then"
        if kind in ("TypeError", "AttributeError"):
            for name, v in values.items():
                ann = next((p.annotation for p in c.params if p.name == name), "")
                if v is None and not re.search(r"None|Optional|\bnull\b", f"{ann} {c.doc}"):
                    return f"the test passes None for '{name}'; {c.label}() does not document this case"
                want = contracts.TYPE_WORDS.get(ann.strip().lower(), "")
                if want and v is not UNKNOWN and v is not None and not isinstance(v, contracts.TYPE_OK[want]):
                    return f"the test passes {v!r} for '{name}', which is annotated {ann}"
    return ""


def settle(results: list[TestResult], infos: list[TestInfo], code: str) -> None:
    """Uses the documentation to finish what `testcheck.classify` could not decide, and corrects two of its guesses:
    an exception the code raises on purpose is a bug when the documentation rules it out, and a crash on input that the
    documentation does not cover is not proof of a bug."""
    by = {i.name: i for i in infos}
    for r in results:
        info = by.get(r.name)
        if info:
            r.target, r.expects, r.basis = ", ".join(info.targets)[:120], info.expects, info.basis
        if r.ok or info is None or r.name in testcheck.PHASES or r.outcome in ("environment", "dependency", "timeout", "skipped"):
            continue
        error, located = r.error, testcheck.LOCATION.search(r.error)
        src = testcheck._source_line(code, error)
        if ARITY_ERROR.search(error) and (not src or DEFINITION.match(src)):
            r.outcome, r.reason = "invalid_test", "the test calls the code with the wrong number of arguments"
            continue
        decided = [(e, d) for e, d in zip(info.expectations, info.decisions) if d]
        failed = _failed_expectation(info, error)
        documented = [(e, d) for e, d in decided if d.verdict == "documented" and (failed is None or e is failed)]
        all_documented = bool(info.expectations) and len(info.decisions) == len([d for d in info.decisions if d and d.verdict == "documented"])
        kind = (ERROR_TYPE.match(error) or [None, ""])[1]
        raised_on_purpose = bool(re.search(r"\b(raise|throw|panic\(|abort\(|die\()", src))
        ours = error.startswith("AssertionError") or NOT_RAISED.search(error) or located or failed is not None
        if ours and documented and (failed is not None or all_documented):
            r.outcome, r.reason = "source_bug", documented[0][1].reason + ", and the code does not do it"
            continue
        if raised_on_purpose:
            bug = _raise_against_docs(info, kind, code)
            if bug:
                r.outcome, r.reason = bug
            continue
        if located and r.outcome == "source_bug":
            if any(kind and contracts.is_subclass(kind, x.type, code) and contracts.holds(x.when, e.bound).holds is not False
                   for e in info.expectations for x in e.bound.contract.raises):
                r.outcome, r.reason = "invalid_test", f"the documentation allows {kind} here; the test did not expect it"
            elif why := _wrong_input(info, error):
                r.outcome, r.reason = "ambiguous_spec", why
            elif any(e.kind == "raises" and d and d.verdict == "undocumented" for e, d in zip(info.expectations, info.decisions)):
                r.outcome, r.reason = "ambiguous_spec", next(d.reason for d in info.decisions if d and d.verdict == "undocumented")
            continue
        if NOT_RAISED.search(error) and r.outcome in ("inconclusive", "ambiguous_spec") and (why := _must_be_violated(info)):
            r.outcome, r.reason = "source_bug", why
            continue
        if r.outcome != "inconclusive":
            continue
        if m := OTHER_TYPE.search(error):
            for e in info.expectations:
                documented_types = [x.type for x in e.bound.contract.raises]
                if e.kind == "raises" and m.group("got") in documented_types and m.group("want") not in documented_types:
                    r.outcome = "invalid_test"
                    r.reason = f"{e.bound.contract.label}() documents {m.group('got')}, the test expects {m.group('want')}"
        back = RETURNED.search(error)
        if back and NOT_RAISED.search(error):
            value = _literal(back.group("value"))
            for e in info.expectations:
                for s in e.bound.contract.specials:
                    if value is not UNKNOWN and contracts.same_value(value, s.value) and contracts.holds(s.when, e.bound).holds is not False:
                        r.outcome = "invalid_test"
                        r.reason = (f"the code returned {value!r}, the result {e.bound.contract.label}() documents for "
                                    f"\"{s.when}\"; the test expects an exception")
        if r.outcome == "inconclusive":
            _settle_value(r, info, error)
        if r.outcome == "inconclusive" and info.targets and not located:
            body = "\n".join("\n".join(code.split("\n")[c.line - 1:c.end_line]) for c in {id(e.bound.contract): e.bound.contract
                             for e in info.expectations}.values())
            if OUTSIDE.search(body):
                r.outcome = "environment"
                r.reason = "the function runs a program or uses the network, which the sandbox does not have"
        if r.outcome == "inconclusive":
            why = next((d.reason for d in info.decisions if d and d.verdict == "undocumented"), "")
            if why:
                r.outcome, r.reason = "ambiguous_spec", why


def _raise_against_docs(info: TestInfo, kind: str, code: str) -> tuple[str, str] | None:
    """The code raised `kind` on purpose although the test expected something else."""
    for e, d in zip(info.expectations, info.decisions):
        if d and d.verdict == "documented" and e.kind != "raises":
            return "source_bug", d.reason + f", but the code raises {kind}"
        c = e.bound.contract
        if e.kind == "raises" or not any(contracts.is_subclass(x.type, kind, code) for x in c.raises):
            continue
        case = contracts.raise_case(e.bound, kind, code)
        if case.holds is False:
            when = "; ".join(x.when for x in c.raises)
            if case.on_limit or not any(contracts._special_input(v) for v in e.bound.values.values()):
                return "source_bug", f"{c.label}() documents {kind} only if {when}, but the code raises it for this input"
            return "ambiguous_spec", f"{c.label}() documents {kind} only if {when}; this input is not covered"
    return None


def _failed_expectation(info: TestInfo, error: str) -> Expectation | None:
    """The expectation whose call is named in the runner's "[check: call == expected -> ...]" note."""
    m = testcheck.CHECK.search(error)
    if not m:
        return info.expectations[0] if len(info.expectations) == 1 else None
    squeeze = re.sub(r"[\s\"']+", "", m.group("call"))
    for e in info.expectations:
        have = re.sub(r"[\s\"']+", "", e.bound.source)
        if have and (have.startswith(squeeze[:70]) or squeeze.startswith(have) or have in squeeze):
            return e
    return info.expectations[0] if len(info.expectations) == 1 else None


HEX = re.compile(r"[0-9a-f]{32,128}")
# the function runs a program or uses the network: neither exists in the sandbox, so a wrong RESULT proves nothing
OUTSIDE = re.compile(r"\b(?:subprocess\.|os\.(?:system|popen)\(|socket\.|requests\.|urllib|httpx\.|aiohttp|smtplib|paramiko|"
                     r"child_process|fetch\(|axios|exec\.Command|http\.Get|HttpClient|Net::HTTP|curl_exec|shell_exec)")
PAGE_NUMBER = re.compile(r"(?i)^(?:page|number|page_?(?:number|num|no|index))$")
PAGE_SIZE = re.compile(r"(?i)^(?:size|per_page|page_?size|limit)$")
MUST_BE = r"\b{name}`?\s+(?:must|has to|needs to|should)\s+be\s+(?:an?\s+)?(?P<what>positive|greater than (?:0|zero)|non-?negative|at least (?:0|zero))"


def _known_digest(call_values: list[object], actual: object) -> str:
    """Name of the hash when `actual` really is the digest of one of the arguments."""
    if not isinstance(actual, str):
        return ""
    for v in call_values:
        data = v.encode() if isinstance(v, str) else v if isinstance(v, bytes) else None
        if data is None:
            continue
        for algo in ("md5", "sha1", "sha224", "sha256", "sha384", "sha512"):
            if hashlib.new(algo, data, usedforsecurity=False).hexdigest() == actual.lower():
                return algo
    return ""


def _must_be_violated(info: TestInfo) -> str:
    """The documentation says "amount must be positive", the test passes -50 and expects an error."""
    for e in info.expectations:
        if e.kind != "raises":
            continue
        for name, v in e.bound.values.items():
            m = re.search(MUST_BE.format(name=re.escape(name)), e.bound.contract.doc, re.I)
            if m and isinstance(v, (int, float)) and not isinstance(v, bool):
                strict = m.group("what").lower().startswith(("positive", "greater"))
                if v < 0 or (v == 0 and strict):
                    return f"{e.bound.contract.label}() documents that {name} must be {m.group('what')}, but accepts {v}"
    return ""


def _page_of(e: Expectation) -> tuple[list, int, int] | None:
    """(the right page, page number, size) for a documented pagination function: page `number` of `items`, counted from
    1 or 0 as the documentation says. None when any part of it is not documented or not known."""
    c, vals = e.bound.contract, e.bound.values
    start = re.search(r"(?i)(?:start(?:s|ing)?(?: at| from| with)?|first page is|counted from|\bpages? from)\s+([01])\b|\b([01])-based", c.doc)
    if not start or not re.search(r"(?i)\bpage\b", f"{c.name} {c.doc}") \
            or testcheck.documented_filter(re.sub(r"(?i)\bwith\b[^.,;]*\b(?:items?|entries|rows|results|elements)\b", "", c.doc)):
        return None
    number = [vals.get(p.name) for p in c.params if PAGE_NUMBER.match(p.name)]
    size = [vals.get(p.name) for p in c.params if PAGE_SIZE.match(p.name)]
    items = [v for v in vals.values() if isinstance(v, (list, tuple))]
    if not (len(number) == len(size) == len(items) == 1) or not all(isinstance(x, int) and not isinstance(x, bool) for x in (number[0], size[0])):
        return None
    k = number[0] - int(start.group(1) or start.group(2))
    if k < 0 or size[0] < 1:
        return None
    return list(items[0])[k * size[0]:(k + 1) * size[0]], number[0], size[0]


LENGTH_PARAM = re.compile(r"(?i)^(length|width|digits)$")
PAGE_LIKE = re.compile(r"(?i)\b(page|batch|at most|up to|limit)")


def _settle_value(r: TestResult, info: TestInfo, error: str) -> None:
    """Failed value checks the signature or the documented return type decides."""
    e = _failed_expectation(info, error)
    if e is None or e.kind not in ("value", "length"):
        return
    c = e.bound.contract
    actual, want = _actual_and_expected(error)
    if isinstance(want, str) and HEX.fullmatch(want.lower()) and (algo := _known_digest(list(e.bound.values.values()), actual)):
        r.outcome = "invalid_test"
        r.reason = f"the code returned the correct {algo} value of the input; the expected value in the test is made up"
        return
    if e.kind == "value" and re.search(r"(?i)(?:^|_)(?:average|avg|mean)(?:_|$)", c.name) and len(e.bound.values) == 1:
        nums = next(iter(e.bound.values.values()))
        if isinstance(nums, (list, tuple)) and nums and all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in nums) \
                and isinstance(actual, (int, float)) and isinstance(want, (int, float)):
            mean = sum(nums) / len(nums)
            if math.isclose(actual, mean, rel_tol=1e-9, abs_tol=1e-9) and not math.isclose(want, mean, rel_tol=1e-3, abs_tol=1e-3) \
                    and not re.search(r"(?i)weight|trim|without|ignor|exclud|only|round|geometric|harmonic|positive", f"{c.name} {c.doc}"):
                r.outcome = "invalid_test"
                r.reason = f"the average of {str(list(nums))[:60]} is {mean:g}, which the code returned; the test expects {want}"
                return
    if e.kind == "value" and isinstance(want, (list, tuple)) and isinstance(actual, (list, tuple)) and (paged := _page_of(e)):
        right, number, size = paged
        shown = f"page {number} with {size} items per page is {str(right)[:80]}"
        if list(want) == right != list(actual):
            r.outcome, r.reason = "source_bug", f"by the documentation of {c.label}(), {shown}, but the code returned {str(actual)[:80]}"
            return
        if list(want) != right:
            r.outcome, r.reason = "invalid_test", f"by the documentation of {c.label}(), {shown}; the test expects {str(want)[:80]}"
            return
    if actual is UNKNOWN or want is UNKNOWN:
        if (m := re.search(r"-> left (\w+)\(", error)) and c.returns and m.group(1) != c.returns and e.value is not UNKNOWN \
                and isinstance(e.value, contracts.TYPE_OK[c.returns]):
            r.outcome, r.reason = "source_bug", f"{c.label}() is documented to return {c.returns}, but returned {m.group(1)}"
        return
    if c.returns and actual is not None and not isinstance(actual, contracts.TYPE_OK[c.returns]) \
            and isinstance(want, contracts.TYPE_OK[c.returns]) and e.kind == "value":
        r.outcome, r.reason = "source_bug", f"{c.label}() is documented to return {c.returns}, but returned {type(actual).__name__}"
        return
    have_n = actual if e.kind == "length" and isinstance(actual, int) else len(actual) if isinstance(actual, (list, tuple, str)) else None
    want_n = want if e.kind == "length" and isinstance(want, int) else len(want) if isinstance(want, (list, tuple, str)) else None
    if have_n is None or want_n is None or have_n == want_n:
        return
    sizes = [p for p in c.params if testcheck.COUNT_PARAMS.match(p.name)]
    if len(sizes) > 1:                                # page(items, number, size): "number" is the page, not a count
        sizes = [p for p in sizes if not re.match(r"(?i)num(?:ber)?$", p.name)]
    for p in [*sizes, *(p for p in c.params if LENGTH_PARAM.match(p.name))]:
        n = e.bound.values.get(p.name)
        if not isinstance(n, int) or isinstance(n, bool) or n < 0:
            continue
        if LENGTH_PARAM.match(p.name) and re.search(rf"\b(?:of|with)\s+(?:the given\s+)?`?{p.name}\b|\b{p.name}\b", c.doc):
            if have_n == n:
                r.outcome, r.reason = "invalid_test", f"the call asks for {p.name}={n} and the code returned {n}; the test expects {want_n}"
            elif want_n == n:
                r.outcome, r.reason = "source_bug", f"{c.label}() is asked for {p.name}={n} but returned {have_n}"
            return
        counting = p in sizes and len(sizes) == 1 and (p.name.lower() != "size" or PAGE_LIKE.search(f"{c.name} {c.doc}"))
        if counting and have_n <= n < want_n:
            r.outcome = "invalid_test"
            r.reason = f"the test expects {want_n} items although the call asks for at most {p.name}={n}"
            return
        # fewer than n returned: only when the documentation names no filter ("up to limit products in stock" may
        # leave fewer items, and then a smaller expected count may be right)
        if counting and want_n < have_n <= n and not isinstance(actual, str) \
                and (have_n == n or not testcheck.documented_filter(c.doc)):
            r.outcome = "invalid_test"
            r.reason = (f"the test expects {want_n} item(s) but the call asks for {p.name}={n} and the code returned {have_n}; "
                        "the expected value contradicts the function's own argument")
            return


def _actual_and_expected(error: str) -> tuple[object, object]:
    if m := testcheck.CHECK.search(error):
        return _literal(m.group("left")), _literal(m.group("right"))
    if m := re.search(r"\(expected (.+), got (.+)\)$", error):
        return contracts.foreign_value(m.group(2)), contracts.foreign_value(m.group(1))
    if m := re.search(r"got (.+?), want (.+)$", error):
        return contracts.foreign_value(m.group(1)), contracts.foreign_value(m.group(2))
    return UNKNOWN, UNKNOWN


# ---------------- run ----------------

@dataclass
class ValidatedRun:
    results: list[TestResult]
    tests: str                        # the tests that ran (rejected tests removed)
    infos: list[TestInfo]
    report: sandbox.SandboxReport | None
    rejected: int = 0

    @property
    def repair_reasons(self) -> list[str]:
        """What the test writer must fix. Empty while at least one usable test ran: a repair costs a whole model call."""
        usable = [r for r in self.results if r.outcome in ("passed", "source_bug", "inconclusive", "ambiguous_spec")
                  and r.name not in testcheck.PHASES]
        if usable:
            return []
        bad = [f"{r.name}: {r.reason or r.error}" for r in self.results
               if r.outcome == "invalid_test" or r.name in ("load tests", "collect tests")]
        return bad


def _rejected(info: TestInfo) -> TestResult:
    return TestResult(name=info.name, ok=False, error=f"not run: {info.reason}", outcome="invalid_test", reason=info.reason,
                      target=", ".join(info.targets)[:120], expects=info.expects, basis="rejected before running")


def _guilty(error: str, infos: list[TestInfo]) -> TestInfo | None:
    """The test that contains the first compile error of the test file."""
    for m in re.finditer(r"(?:GeneratedTests\.java|target_test\.go|tests_gen\.\w+)[:,]?\s*(?:line )?(\d+)", error):
        ln = int(m.group(1))
        hit = next((i for i in infos if not i.problem and i.start <= ln <= i.end), None)
        if hit:
            return hit
    return None


def run_validated(code: str, tests: str, language: str, repo_dir: str | None = None, module: str = "",
                  sort_repair: str = "") -> ValidatedRun:
    """Validates, runs and classifies generated tests. Raises RuntimeError when the sandbox itself fails."""
    tests, infos = inspect(code, tests, language, module)
    source = remove_tests(tests, {i.name for i in infos if i.problem}, language)
    report = None
    for _ in range(MAX_ISOLATIONS + 1):
        if infos and all(i.problem for i in infos):
            break
        infos = _relocate(source, infos, language)
        try:
            report = sandbox.run_tests_report(code, source, repo_dir, module, language=language)
        except RuntimeError as e:
            if "timed out" not in str(e) or not infos:
                raise
            return _timed_out(infos, source, str(e))
        stuck = next((r for r in report.results if r.name == "load tests"), None)
        bad = _guilty(stuck.error, infos) if stuck else None
        if not stuck or not bad:
            break
        bad.reject("does_not_compile", "the test does not compile: " + " ".join(stuck.error.split())[:200])
        source = remove_tests(source, {bad.name}, language)
        report = None
    results = list(report.results) if report else []
    testcheck.classify(results, code)
    settle(results, infos, code)
    testcheck.check_contracts(results, code)
    if report and NONDETERMINISTIC.search(code + source):
        _find_flaky(results, code, source, repo_dir, module, language)
    if sort_repair and report:
        _prove_by_repair(results, infos, code, sort_repair, source, repo_dir, module, language)
    order = {i.name: n for n, i in enumerate(infos)}
    rejected = [_rejected(i) for i in infos if i.problem]
    results = sorted(results + rejected, key=lambda r: order.get(r.name, -1))
    return ValidatedRun(results, source, infos, report, len(rejected))


def _relocate(source: str, infos: list[TestInfo], language: str) -> list[TestInfo]:
    """Line ranges after tests were removed (needed to find the test behind a compile error)."""
    if language != "python":
        at = {n: (source[:a].count("\n") + 1, source[:b].count("\n") + 1) for n, a, b in blocks(source, language)}
        for i in infos:
            if not i.problem and i.name in at:
                i.start, i.end = at[i.name]
    return infos


def _timed_out(infos: list[TestInfo], source: str, error: str) -> ValidatedRun:
    running = [i for i in infos if not i.problem]
    out = []
    for i in infos:
        if i.problem:
            out.append(_rejected(i))
        else:
            alone = len(running) == 1
            out.append(TestResult(name=i.name, ok=False, error=f"Timeout: {error}", outcome="timeout" if alone else "inconclusive",
                                  reason="the test ran longer than the sandbox limit" if alone else
                                  "the run was stopped at its time limit; another test may be the one that hangs",
                                  target=", ".join(i.targets)[:120], expects=i.expects, basis=i.basis))
    return ValidatedRun(out, source, infos, None, len(infos) - len(running))


def _find_flaky(results: list[TestResult], code: str, source: str, repo_dir, module: str, language: str) -> None:
    """Runs the same tests again; a test whose verdict or returned value changes proves nothing."""
    try:
        again = {r.name: r for r in sandbox.run_tests_report(code, source, repo_dir, module, language=language).results}
    except RuntimeError:
        return
    for r in results:
        other = again.get(r.name)
        if other is None or r.name in testcheck.PHASES or r.outcome not in ("passed", "source_bug", "inconclusive", "ambiguous_spec"):
            continue
        if other.ok != r.ok or (not r.ok and other.error != r.error):
            r.outcome, r.reason = "flaky", "two runs of the same test on the same code gave different results"


def _prove_by_repair(results: list[TestResult], infos: list[TestInfo], code: str, repaired: str, source: str, repo_dir,
                     module: str, language: str) -> None:
    """`repaired` is the file with the standard fix for a defect that a static rule proved without any test (sort
    direction). A failing test that passes there is right about the defect; a passing test that fails there asserts it."""
    changed = {c.label for c in contracts.extract(code, language)
               if code.split("\n")[c.line - 1:c.end_line] != repaired.split("\n")[c.line - 1:c.end_line]}
    touched = {i.name for i in infos if not i.problem and set(i.targets) & changed}
    if not any(r.name in touched and r.outcome in ("passed", "inconclusive") for r in results):
        return
    try:
        after = {r.name: r.ok for r in sandbox.run_tests_report(repaired, source, repo_dir, module, language=language).results}
    except RuntimeError:
        return
    for r in results:
        if r.name not in touched or r.name not in after:
            continue
        if r.outcome == "inconclusive" and after[r.name]:
            r.outcome = "source_bug"
            r.reason = "fails because of the wrong sort direction that static analysis proved; passes once only that is corrected"
        elif r.outcome == "passed" and not after[r.name]:
            r.outcome = "invalid_test"
            r.reason = "the test expects the wrong sort order that static analysis proved to be a defect"
