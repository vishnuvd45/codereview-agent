"""Brings generated Python tests into the one shape the runner and the validator understand: plain `test_` functions.

Models write tests in several styles. Before this step a whole `unittest.TestCase` class was thrown away ("0 of 4 written
tests were found"), a mock of `your_module.os.popen` failed because no such module exists, and a test that wrote to a
temporary file without flushing it made the code read an empty file, which looked like a bug of the code
(cloud run with nine models, 2026-12-22).

Only the form of a test changes, never what it checks. Text that needs no change is returned exactly as it was.
"""
import ast
import copy
import re
import sys

COMPARE = {"assertEqual": ast.Eq, "assertEquals": ast.Eq, "assertNotEqual": ast.NotEq, "assertIs": ast.Is, "assertIsNot": ast.IsNot,
           "assertIn": ast.In, "assertNotIn": ast.NotIn, "assertGreater": ast.Gt, "assertGreaterEqual": ast.GtE, "assertLess": ast.Lt,
           "assertLessEqual": ast.LtE, "assertListEqual": ast.Eq, "assertDictEqual": ast.Eq, "assertTupleEqual": ast.Eq,
           "assertSetEqual": ast.Eq, "assertSequenceEqual": ast.Eq, "assertMultiLineEqual": ast.Eq}
SETUP, TEARDOWN = ("setUp", "setup_method", "setup"), ("tearDown", "teardown_method", "teardown")
CLASS_LEVEL = ("setUpClass", "tearDownClass", "setup_class", "teardown_class")
FunctionNode = ast.FunctionDef | ast.AsyncFunctionDef


class Unsupported(Exception):
    """The class uses something that has no plain-function form."""


def _expr(text: str) -> ast.expr:
    return ast.parse(text, mode="eval").body


def _self_call(node: ast.AST) -> str:
    """`self.name(...)` -> name, else ""."""
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name) and node.func.value.id == "self":
        return node.func.attr
    return ""


def _raises(call: ast.Call) -> ast.Call:
    """self.assertRaises(E) / assertRaisesRegex(E, rx) as a context manager -> pytest.raises(E[, match=rx])."""
    regex = _self_call(call) == "assertRaisesRegex"
    new = _expr("pytest.raises()")
    if not isinstance(new, ast.Call) or not call.args:
        raise Unsupported("assertRaises without an exception type")
    new.args = [call.args[0]]
    if regex and len(call.args) > 1:
        new.keywords = [ast.keyword("match", call.args[1])]
    return new


def _assertion(call: ast.Call) -> list[ast.stmt]:
    """The plain statement(s) for one self.assert...() call."""
    name, a = _self_call(call), list(call.args)
    kw = {k.arg: k.value for k in call.keywords if k.arg}
    if any(k.arg is None for k in call.keywords) or any(isinstance(x, ast.Starred) for x in a):
        raise Unsupported(f"self.{name} is called with unpacked arguments")

    def check(test: ast.expr, used: int) -> list[ast.stmt]:
        return [ast.Assert(test, kw.get("msg") or (a[used] if len(a) > used else None))]
    if name in COMPARE and len(a) >= 2:
        return check(ast.Compare(a[0], [COMPARE[name]()], [a[1]]), 2)
    if name in ("assertTrue", "assert_") and a:
        return check(a[0], 1)
    if name == "assertFalse" and a:
        return check(ast.UnaryOp(ast.Not(), a[0]), 1)
    if name in ("assertIsNone", "assertIsNotNone") and a:
        return check(ast.Compare(a[0], [ast.Is() if name == "assertIsNone" else ast.IsNot()], [ast.Constant(None)]), 1)
    if name in ("assertIsInstance", "assertNotIsInstance") and len(a) >= 2:
        test: ast.expr = ast.Call(ast.Name("isinstance", ast.Load()), a[:2], [])
        return check(test if name == "assertIsInstance" else ast.UnaryOp(ast.Not(), test), 2)
    if name in ("assertRegex", "assertNotRegex") and len(a) >= 2:
        test = ast.Call(_expr("re.search"), [a[1], a[0]], [])
        return check(test if name == "assertRegex" else ast.UnaryOp(ast.Not(), test), 2)
    if name in ("assertAlmostEqual", "assertNotAlmostEqual") and len(a) >= 2:
        places = kw.get("places") or (a[2] if len(a) > 2 else ast.Constant(7))
        if not (isinstance(places, ast.Constant) and (places.value is None or isinstance(places.value, int))):
            raise Unsupported("assertAlmostEqual with a computed number of places")
        limit = kw.get("delta") or ast.Constant(0.5 * 10 ** -(7 if places.value is None else int(places.value)))
        near = ast.Call(_expr("pytest.approx"), [a[1]], [ast.keyword("abs", limit)])
        return check(ast.Compare(a[0], [ast.Eq() if name == "assertAlmostEqual" else ast.NotEq()], [near]), 3)
    if name == "assertCountEqual" and len(a) >= 2:
        def ordered(x: ast.expr) -> ast.expr:
            return ast.Call(ast.Name("sorted", ast.Load()), [x], [ast.keyword("key", ast.Name("repr", ast.Load()))])
        return check(ast.Compare(ordered(a[0]), [ast.Eq()], [ordered(a[1])]), 2)
    if name in ("assertRaises", "assertRaisesRegex"):
        used = 2 if name == "assertRaisesRegex" else 1
        if len(a) <= used:
            raise Unsupported(f"self.{name} is used in an unusual way")
        body = ast.Expr(ast.Call(a[used], a[used + 1:], call.keywords))
        return [ast.With([ast.withitem(_raises(call))], [body])]
    if name == "fail":
        return [ast.Assert(ast.Constant(False), a[0] if a else kw.get("msg"))]
    if name == "skipTest":
        return [ast.Expr(ast.Call(_expr("pytest.skip"), a, []))]
    raise Unsupported(f"self.{name} has no plain form")


class _Plain(ast.NodeTransformer):
    """Rewrites the body of a test method: self.assert...() to assert, self.x to a local name, self.subTest away."""

    def __init__(self, names: dict[str, str], helpers: set[str]):
        self.names, self.helpers, self.contexts = names, helpers, set()

    def visit_Expr(self, node: ast.Expr):
        name = _self_call(node.value)
        if name and name not in self.helpers and isinstance(node.value, ast.Call):
            call = node.value
            call.args = [self.visit(x) for x in call.args]
            for k in call.keywords:
                k.value = self.visit(k.value)
            return _assertion(call)
        return self.generic_visit(node)

    def visit_With(self, node: ast.With):
        if len(node.items) == 1 and _self_call(node.items[0].context_expr) == "subTest":
            out: list[ast.stmt] = []
            for s in node.body:
                r = self.visit(s)
                out += r if isinstance(r, list) else [r]
            return out
        for item in node.items:
            if _self_call(item.context_expr) in ("assertRaises", "assertRaisesRegex") and isinstance(item.context_expr, ast.Call):
                item.context_expr = _raises(item.context_expr)
                if isinstance(item.optional_vars, ast.Name):
                    self.contexts.add(item.optional_vars.id)
        return self.generic_visit(node)

    def visit_Attribute(self, node: ast.Attribute):
        if isinstance(node.value, ast.Name) and node.value.id == "self":
            if node.attr not in self.names:
                raise Unsupported(f"self.{node.attr} is not defined in the class")
            return ast.copy_location(ast.Name(self.names[node.attr], node.ctx), node)
        self.generic_visit(node)
        if isinstance(node.value, ast.Name) and node.value.id in self.contexts and node.attr == "exception":
            node.attr = "value"
        return node


def _body(fn: FunctionNode) -> list[ast.stmt]:
    return copy.deepcopy([s for s in fn.body if not (isinstance(s, ast.Expr) and _is_super_call(s.value))])


def _is_super_call(node: ast.AST) -> bool:
    return isinstance(node, ast.Call) and ast.unparse(node.func).startswith("super(")


def _without_self(fn: FunctionNode) -> ast.arguments:
    args = copy.deepcopy(fn.args)
    if not any(isinstance(d, ast.Name) and d.id == "staticmethod" for d in fn.decorator_list):
        if not args.args or args.args[0].arg != "self":
            raise Unsupported(f"{fn.name} is not a plain method")
        args.args = args.args[1:]
    return args


def plain_functions(cls: ast.ClassDef, taken: set[str], reserved: set[str]) -> str:
    """The tests of one class as source text of plain functions. Raises Unsupported when that would change their meaning."""
    methods = {m.name: m for m in cls.body if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef))}
    if used := [m for m in CLASS_LEVEL if m in methods]:
        raise Unsupported(f"the class uses {used[0]}")
    if any(isinstance(m, ast.AsyncFunctionDef) for m in methods.values()):
        raise Unsupported("the class has async tests")
    tests = [m for n, m in methods.items() if n.startswith("test")]
    setup = next((methods[n] for n in SETUP if n in methods), None)
    teardown = next((methods[n] for n in TEARDOWN if n in methods), None)
    helpers = {n: m for n, m in methods.items() if m not in tests and m is not setup and m is not teardown}
    constants = [s for s in cls.body if isinstance(s, (ast.Assign, ast.AnnAssign))]
    fields = {t.id for s in constants for t in (s.targets if isinstance(s, ast.Assign) else [s.target]) if isinstance(t, ast.Name)}
    out = []
    for m in tests:
        parts = [x for x in (setup, m, teardown) if x is not None]
        stored = {n.attr for p in [*parts, *helpers.values()] for n in ast.walk(p)
                  if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and n.value.id == "self" and isinstance(n.ctx, ast.Store)}
        plain = {n.id for p in [*parts, *helpers.values()] for n in ast.walk(p) if isinstance(n, ast.Name)} | \
                {a.arg for p in parts for a in ast.walk(p) if isinstance(a, ast.arg)}
        names = {f: f if f in fields or (f not in plain and f not in reserved) else f"{f}_" for f in stored | fields | set(helpers)}
        need = [h for h in helpers if any(isinstance(n, ast.Attribute) and n.attr == h for p in [*parts, *helpers.values()] for n in ast.walk(p))]
        if need and stored & {n.attr for h in need for n in ast.walk(helpers[h]) if isinstance(n, ast.Attribute) and isinstance(n.ctx, ast.Store)}:
            raise Unsupported("a helper method changes the object")
        change = _Plain(names, set(helpers))

        def rewrite(stmts: list[ast.stmt]) -> list[ast.stmt]:
            done: list[ast.stmt] = []
            for s in stmts:
                r = change.visit(s)                    # noqa: B023 - called right here, in the same turn of the loop
                done += r if isinstance(r, list) else [r]
            return done
        body = [copy.deepcopy(s) for s in constants]
        first = rewrite(_body(setup)) if setup else []
        inner: list[ast.stmt] = []
        for h in need:
            inner.append(ast.FunctionDef(names[h], _without_self(helpers[h]), rewrite(_body(helpers[h])) or [ast.Pass()], [], None, None))
        main = rewrite(_body(m)) or [ast.Pass()]
        if teardown:
            main = [ast.Try(main, [], [], rewrite(_body(teardown)) or [ast.Pass()])]
        body += first + inner + main
        name = m.name if m.name.startswith("test_") else "test_" + m.name[4:].lstrip("_").lower()
        if name in taken:
            name = f"{name}_{re.sub(r'^Test', '', cls.name).lower() or 'case'}"
        taken.add(name)
        fn = ast.FunctionDef(name, _without_self(m), body, copy.deepcopy(m.decorator_list), None, None)
        for d in [*cls.decorator_list]:
            fn.decorator_list.insert(0, copy.deepcopy(d))
        if any(isinstance(n, ast.Name) and n.id == "self" for n in ast.walk(fn)):
            raise Unsupported("the test uses the test object itself")
        out.append(ast.unparse(ast.fix_missing_locations(fn)))
    return "\n\n\n".join(out)


def _is_test_class(node: ast.stmt) -> bool:
    return isinstance(node, ast.ClassDef) and any(isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef)) and m.name.startswith("test") for m in node.body) \
        and (node.name.startswith("Test") or any("TestCase" in ast.unparse(b) for b in node.bases))


def _start(node: ast.stmt) -> int:
    return min([node.lineno, *(d.lineno for d in getattr(node, "decorator_list", []))])


def flatten_classes(tests: str, reserved: set[str]) -> tuple[str, dict[str, str]]:
    """(tests with every convertible class turned into functions, {test name: reason} for those that could not be)."""
    tree = ast.parse(tests)
    lines = tests.split("\n")
    taken = {n.name for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    lost: dict[str, str] = {}
    for node in reversed(tree.body):
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call) and ast.unparse(node.value.func) in ("unittest.main", "pytest.main"):
            lines[node.lineno - 1:node.end_lineno] = []          # would run (and end) inside the test runner
        elif _is_test_class(node) and isinstance(node, ast.ClassDef):
            try:
                new = plain_functions(node, taken, reserved)
            except Unsupported as e:
                lost |= {m.name: f"the test class {node.name} cannot be run as plain tests: {e}" for m in node.body
                         if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef)) and m.name.startswith("test")}
                continue
            lines[_start(node) - 1:node.end_lineno] = new.split("\n")
    return "\n".join(lines), lost


TEMP_FILE = re.compile(r"(?:^|\.)NamedTemporaryFile$")


def flush_temp_files(tests: str) -> str:
    """`tmp.write(data)` followed by code that opens the file: the data may still sit in the buffer, so the code would read
    an empty file. The missing `tmp.flush()` is added behind the write."""
    tree = ast.parse(tests)
    lines = tests.split("\n")
    names = set()
    for n in ast.walk(tree):
        pairs = [(i.context_expr, i.optional_vars) for i in n.items] if isinstance(n, ast.With) else \
            [(n.value, n.targets[0])] if isinstance(n, ast.Assign) and len(n.targets) == 1 else []
        names |= {v.id for e, v in pairs if isinstance(e, ast.Call) and TEMP_FILE.search(ast.unparse(e.func)) and isinstance(v, ast.Name)}

    def action(s: ast.stmt | None) -> tuple[str, str]:
        c = s.value if isinstance(s, ast.Expr) else None
        if isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute) and isinstance(c.func.value, ast.Name) and c.func.value.id in names:
            return c.func.value.id, c.func.attr
        return "", ""
    add = []
    for n in ast.walk(tree):
        for field in ("body", "orelse", "finalbody"):
            block = getattr(n, field, None)
            if not isinstance(block, list):
                continue
            for i, s in enumerate(block):
                name, what = action(s)
                following = block[i + 1] if i + 1 < len(block) else None
                if what in ("write", "writelines") and following is not None and \
                        action(following) not in {(name, x) for x in ("write", "writelines", "flush", "close", "seek")}:
                    add.append((s.end_lineno or s.lineno, s.col_offset, name))
    for at, indent, name in sorted(add, reverse=True):
        lines.insert(at, " " * indent + f"{name}.flush()")
    return "\n".join(lines)


def _known_module(name: str, code: str) -> bool:
    return name in sys.stdlib_module_names or name in ("pytest", "target", "builtins", "conftest") or \
        bool(re.search(rf"(?m)^\s*(?:import|from)\s+{re.escape(name)}\b", code))


def _names_of(code: str) -> set[str]:
    out: set[str] = set()
    for n in ast.parse(code).body:
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            out.add(n.name)
        elif isinstance(n, (ast.Import, ast.ImportFrom)):
            out |= {(a.asname or a.name).split(".")[0] for a in n.names}
        elif isinstance(n, (ast.Assign, ast.AnnAssign)):
            out |= {x.id for t in (n.targets if isinstance(n, ast.Assign) else [n.target]) for x in ast.walk(t) if isinstance(x, ast.Name)}
    return out


def name_the_target(tests: str, code: str, module: str = "") -> str:
    """Models invent a module name for the reviewed file (`your_module`, `main`, `solution`). Imports and mock targets that
    can only mean the reviewed file are pointed at it: it is loaded as module `target`."""
    own = _names_of(code)
    if not own:
        return tests
    edits: list[tuple[int, int, int, str]] = []            # line, first column, last column, new text

    def ours(name: str) -> bool:
        return name == "__main__" or (name != module and not _known_module(name, code))
    for n in ast.walk(ast.parse(tests)):
        if isinstance(n, ast.ImportFrom) and not n.level and n.module and n.lineno == n.end_lineno \
                and ours(n.module.split(".")[0]) and all(a.name == "*" or a.name in own for a in n.names):
            edits.append((n.lineno, n.col_offset, n.end_col_offset or 0, f"from target import {', '.join(a.name + (f' as {a.asname}' if a.asname else '') for a in n.names)}"))
        elif isinstance(n, ast.Call) and n.args and isinstance(n.args[0], ast.Constant) and isinstance(n.args[0].value, str) \
                and re.search(r"(?:^|\.)(?:patch|patch\.dict|setattr)$", ast.unparse(n.func)):
            head, _, rest = n.args[0].value.partition(".")
            if rest and rest.split(".")[0] in own and ours(head) and n.args[0].lineno == n.args[0].end_lineno:
                edits.append((n.args[0].lineno, n.args[0].col_offset, n.args[0].end_col_offset or 0, repr(f"target.{rest}")))
    lines = tests.split("\n")
    for ln, a, b, new in sorted(edits, reverse=True):
        raw = lines[ln - 1].encode()
        lines[ln - 1] = (raw[:a] + new.encode() + raw[b:]).decode()
    return "\n".join(lines)


def normalize(code: str, tests: str, module: str = "") -> tuple[str, dict[str, str]]:
    """The tests in runnable form, and {test: reason} for tests of a class that cannot be converted. The text must parse."""
    try:
        own = _names_of(code)
    except SyntaxError:
        return tests, {}
    tests, lost = flatten_classes(tests, own)
    return name_the_target(flush_temp_files(tests), code, module), lost
