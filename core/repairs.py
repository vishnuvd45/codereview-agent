"""Defect analysis and code-written repairs.

`analyze` runs before any patch is written. It names the root cause, the affected function, the expected and the existing
behaviour, and decides:
    repair    a standard repair was written by code (no model call)
    model     the defect is clear but has no standard repair here: the fix model writes the patch
    abstain   no patch: the finding is not proven, the correct behaviour is not documented, or the standard repair would be
              wrong or unsafe in this context. The reason is reported and a person decides.

The repairs work on the syntax tree and change only the text they must: untouched lines, comments and formatting stay as
they are. Each one checks the context it needs and abstains otherwise. Python only; for other languages `analyze` still
applies the gate and leaves the patch to the model.
"""
from __future__ import annotations

import ast
import difflib
import re
from dataclasses import dataclass, field
from pathlib import Path

from core import contracts
from core.contracts import UNKNOWN, Contract
from core.models import Finding

FunctionNode = ast.FunctionDef | ast.AsyncFunctionDef


class Unsafe(Exception):
    """The standard repair does not fit this context. `ask` = a person must decide; otherwise the model may try."""

    def __init__(self, reason: str, ask: bool = True):
        super().__init__(reason)
        self.ask = ask


@dataclass
class Edit:
    """Replace lines line..end_line (1-based, inclusive) with `replacement`. end_line = line - 1 inserts before `line`."""
    line: int
    end_line: int
    replacement: str


@dataclass
class Analysis:
    decision: str                       # repair | model | abstain
    root_cause: str = ""
    function: str = ""
    expected: str = ""
    existing: str = ""
    security_impact: str = ""
    reason: str = ""                    # why abstained, or why the standard repair was not used
    patched: str = ""                   # the whole file after a code-written repair
    edits: list[Edit] = field(default_factory=list)
    explanation: str = ""
    env: list[str] = field(default_factory=list)      # environment variables the repaired file requires

    def text(self) -> str:
        parts = [("Cause", self.root_cause), ("Function", self.function), ("Expected", self.expected),
                 ("Now", self.existing), ("Security impact", self.security_impact)]
        return " ".join(f"{k}: {v}." for k, v in parts if v)


# ---------------- source text ----------------

class Source:
    """Syntax tree plus exact character offsets, and a list of replacements applied in one go."""

    def __init__(self, code: str):
        self.code = code
        self.lines = code.split("\n")
        self.tree = ast.parse(code)
        self.starts = [0]
        for line in self.lines:
            self.starts.append(self.starts[-1] + len(line) + 1)
        self.changes: list[tuple[int, int, str]] = []
        self.parents: dict[ast.AST, ast.AST] = {c: p for p in ast.walk(self.tree) for c in ast.iter_child_nodes(p)}

    def offset(self, line: int, col: int) -> int:          # ast columns count UTF-8 bytes
        return self.starts[line - 1] + len(self.lines[line - 1].encode()[:col].decode(errors="ignore"))

    def span(self, node: ast.AST) -> tuple[int, int]:
        n: ast.expr = node  # type: ignore[assignment]
        return self.offset(n.lineno, n.col_offset), self.offset(n.end_lineno or n.lineno, n.end_col_offset or 0)

    def text(self, node: ast.AST) -> str:
        a, b = self.span(node)
        return self.code[a:b]

    def replace(self, node: ast.AST, new: str) -> None:
        self.changes.append((*self.span(node), new))

    def insert_before(self, stmt: ast.stmt, text: str) -> None:
        """Full lines in front of a statement, with its indentation."""
        pad = self.indent(stmt)
        at = self.starts[stmt.lineno - 1]
        self.changes.append((at, at, "".join(f"{pad}{l}\n" if l else "\n" for l in text.split("\n"))))

    def indent(self, stmt: ast.stmt) -> str:
        line = self.lines[stmt.lineno - 1]
        return line[:len(line) - len(line.lstrip())]

    def apply(self) -> str:
        out = self.code
        for a, b, new in sorted(self.changes, reverse=True):
            out = out[:a] + new + out[b:]
        ast.parse(out)
        return out

    def function_at(self, line: int) -> FunctionNode | None:
        best = None
        for n in ast.walk(self.tree):
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.lineno <= line <= (n.end_lineno or n.lineno):
                best = n if best is None or n.lineno > best.lineno else best
        return best

    def statement(self, node: ast.AST) -> ast.stmt:
        while not isinstance(node, ast.stmt):
            node = self.parents[node]
        return node

    def block_of(self, stmt: ast.stmt) -> list[ast.stmt]:
        parent = self.parents[stmt]
        for name in ("body", "orelse", "finalbody"):
            block = getattr(parent, name, None)
            if isinstance(block, list) and stmt in block:
                return block
        raise Unsafe("the statement is in an unusual place", ask=False)

    def comments_in(self, node: ast.AST) -> bool:
        import io
        import tokenize
        a, b = self.span(node)
        try:
            return any(t.type == tokenize.COMMENT for t in tokenize.generate_tokens(io.StringIO("(" + self.code[a:b] + ")").readline))
        except (tokenize.TokenError, SyntaxError, IndentationError):
            return True


ON_PURPOSE = re.compile(r"(?i)\b(?:intentional\w*|on purpose|deliberate\w*|by design)\b")


def documentation(src: Source, fn: FunctionNode | None, contract: Contract | None) -> str:
    """Everything that documents the function: docstring, comment above it, docstring of its class."""
    if fn is None:
        return ""
    out = [contract.doc if contract else ast.get_docstring(fn) or ""]
    ln = min([fn.lineno, *(d.lineno for d in fn.decorator_list)]) - 1
    above: list[str] = []
    while ln > 0 and src.lines[ln - 1].lstrip().startswith("#"):
        above.insert(0, src.lines[ln - 1].lstrip().lstrip("# "))
        ln -= 1
    owner = src.parents.get(fn)
    return "\n".join([*out, " ".join(above), (ast.get_docstring(owner) or "") if isinstance(owner, ast.ClassDef) else ""]).strip()


def overlaps(node: ast.AST, f: Finding) -> bool:
    lo = getattr(node, "lineno", None)
    return lo is not None and lo <= f.end_line and (getattr(node, "end_lineno", None) or lo) >= f.line


def names_in(node: ast.AST) -> set[str]:
    return {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}


def literal(text: str, quote: str = '"') -> str:
    """A string literal for `text` in the style of the file."""
    if "\n" in text and '"""' not in text and "\\" not in text:
        return f'"""{text}"""' if not text.endswith('"') else repr(text)
    if quote in text:
        quote = "'" if quote == '"' else '"'
    if quote in text or any(c in text for c in "\\\n\r\t"):
        return repr(text)
    return quote + text + quote


def diff_edits(before: str, after: str) -> list[Edit]:
    a, b = before.rstrip("\n").split("\n"), after.rstrip("\n").split("\n")
    out = []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if tag != "equal":
            out.append(Edit(i1 + 1, i2, "\n".join(b[j1:j2])))
    return out


# ---------------- SQL: real parameter binding ----------------

DRIVERS = [(r"\b(?:sqlite3|aiosqlite|duckdb|pyodbc)\b", "?"),
           (r"\b(?:psycopg2?|pymysql|MySQLdb|mysql\.connector|aiomysql|pg8000|django\.db)\b", "%s")]
VALUE_BEFORE = re.compile(r"(?:=|<>|!=|<|>|<=|>=|\+|-|\*|/|%|\blike|\bilike|\bglob|\blimit|\boffset|\bbetween|\bis|\bthen|\belse|\bwhen|\breturn)\s*$", re.I)
CLAUSE = re.compile(r"\b(select|from|join|into|update|table|by|where|set|values|limit|offset|having|on|returning|as|delete|with|index|"
                    r"column|schema|database)\b", re.I)


def placeholder(code: str, repo_dir: str | None = None) -> str:
    """The driver's placeholder, from the imports of this file, else of the repository; "" when it is not known."""
    def look(text: str) -> set[str]:
        imports = "\n".join(re.findall(r"(?m)^\s*(?:import|from)\s+[^\n]+", text))
        return {mark for pat, mark in DRIVERS if re.search(pat, imports)}
    marks = look(code)
    if not marks:                                  # annotations, or other queries of this file that are already bound
        marks = {m for pat, m in DRIVERS if re.search(rf":\s*[\"']?{pat}", code)}
    if not marks:
        used = re.findall(r"""execute(?:many)?\(\s*["'][^"'\n]*?(?:=|\(|,|>|<|like)\s*(\?|%s)[^"'\n]*["']\s*,""", code, re.I)
        marks = set(used)
    if not marks and repo_dir and Path(repo_dir).is_dir():
        from core.repo_index import is_denied
        for n, p in enumerate(sorted(Path(repo_dir).rglob("*.py"))):
            if n >= 400:
                break
            rel = p.relative_to(repo_dir).as_posix()
            if not is_denied(rel) and p.stat().st_size < 400_000:
                marks |= look(p.read_text(encoding="utf-8", errors="ignore"))
    return marks.pop() if len(marks) == 1 else ""


@dataclass
class Piece:
    text: str = ""                                  # literal SQL text
    value: ast.expr | None = None                   # inserted expression
    conversion: str = ""


def sql_pieces(node: ast.expr) -> list[Piece] | None:
    """The literal and inserted parts of a string expression; None when it is not a string built from values."""
    if isinstance(node, ast.Constant):
        return [Piece(node.value)] if isinstance(node.value, str) else None
    if isinstance(node, ast.JoinedStr):
        out = []
        for v in node.values:
            if isinstance(v, ast.Constant):
                out.append(Piece(str(v.value)))
            elif isinstance(v, ast.FormattedValue):
                if v.format_spec is not None and ast.unparse(v.format_spec) not in ("f''", "f'd'", "f's'"):
                    raise Unsafe("the query formats a value with a format specification", ask=False)
                out.append(Piece(value=v.value, conversion="" if v.conversion in (-1, 115) else "r"))
        return out
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = sql_pieces(node.left), sql_pieces(node.right)
        if left is None and right is None:
            return None
        return (left or [Piece(value=node.left)]) + (right or [Piece(value=node.right)])
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod) and isinstance(node.left, ast.Constant) and isinstance(node.left.value, str):
        if isinstance(node.right, ast.Dict):
            raise Unsafe("the query is formatted with named values", ask=False)
        values = list(node.right.elts) if isinstance(node.right, ast.Tuple) else [node.right]
        parts = re.split(r"(%%|%[sdir])", node.left.value)
        if len([p for p in parts if re.fullmatch(r"%[sdir]", p)]) != len(values) or re.search(r"%[^%sdir]", "".join(p for p in parts if not re.fullmatch(r"%%|%[sdir]", p))):
            raise Unsafe("the formatting of the query is not understood", ask=False)
        rest = iter(values)
        return [Piece("%") if p == "%%" else Piece(value=next(rest), conversion="r" if p == "%r" else "") if re.fullmatch(r"%[sdir]", p)
                else Piece(p) for p in parts if p]
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "format" \
            and isinstance(node.func.value, ast.Constant) and isinstance(node.func.value.value, str):
        import string
        named = {k.arg: k.value for k in node.keywords if k.arg}
        out, auto = [], 0
        for text, name, spec, conv in string.Formatter().parse(node.func.value.value):
            if text:
                out.append(Piece(text))
            if name is None:
                continue
            if spec or not re.fullmatch(r"\w*", name):
                raise Unsafe("the formatting of the query is not understood", ask=False)
            if name == "":
                name, auto = str(auto), auto + 1
            value = named.get(name) if not name.isdigit() else node.args[int(name)] if int(name) < len(node.args) else None
            if value is None:
                raise Unsafe("the formatting of the query is not understood", ask=False)
            out.append(Piece(value=value, conversion="r" if conv == "r" else ""))
        return out
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "str" and len(node.args) == 1:
        return [Piece(value=node.args[0])]
    return None


def _plain(node: ast.expr) -> ast.expr:
    """str(x) inside a built query is x once it is bound."""
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "str" and len(node.args) == 1 and not node.keywords:
        return node.args[0]
    return node


def bind_sql(pieces: list[Piece], mark: str, src: Source, existing: list[str] | None) -> tuple[str, list[str]]:
    """SQL text with placeholders, and the parameter expressions in order."""
    merged: list[Piece] = []
    for p in pieces:
        if p.value is None and merged and merged[-1].value is None:
            merged[-1] = Piece(merged[-1].text + p.text)
        else:
            merged.append(p)
    sql, params, i = "", [], 0
    old = list(existing or [])

    def add_text(text: str) -> None:
        nonlocal sql
        if existing:
            for _ in range(len(re.findall(re.escape(mark), text))):
                if not old:
                    raise Unsafe("the existing parameters of the query do not match its placeholders", ask=False)
                params.append(old.pop(0))
        elif mark == "%s":
            text = text.replace("%", "%%")          # a literal % must be doubled once parameters are passed
        elif "?" in re.sub(r"'[^']*'", "", text):
            raise Unsafe("the query already contains placeholders without parameters", ask=False)
        sql += text
    while i < len(merged):
        p = merged[i]
        if p.value is None:
            add_text(p.text)
            i += 1
            continue
        if p.conversion:
            raise Unsafe("the query inserts the repr() of a value", ask=False)
        in_quotes = len(re.findall("'", sql)) % 2 == 1
        if in_quotes:                                # '...{a}...{b}...' is one value made of text and expressions
            head = sql[sql.rindex("'") + 1:]
            sql = sql[:sql.rindex("'")]
            if mark == "%s":
                head = head.replace("%%", "%")
            parts: list[Piece] = [Piece(head)] if head else []
            while True:
                if i >= len(merged):
                    raise Unsafe("the quotes of the query are not balanced", ask=False)
                q = merged[i]
                if q.value is None and "'" in q.text:
                    tail, _, rest = q.text.partition("'")
                    if rest.startswith("'"):
                        raise Unsafe("the query contains escaped quotes", ask=False)
                    if tail:
                        parts.append(Piece(tail))
                    merged[i] = Piece(rest)
                    break
                parts.append(q)
                i += 1
            sql += mark
            if len(parts) == 1 and parts[0].value is not None:
                params.append(src.text(_plain(parts[0].value)))
            else:
                body = "".join(x.text.replace("{", "{{").replace("}", "}}") if x.value is None else
                               "{" + ast.unparse(_plain(x.value)) + "}" for x in parts)
                if any('"' in ast.unparse(x.value) or "'" in ast.unparse(x.value) for x in parts if x.value is not None) or '"' in body or "\\" in body:
                    raise Unsafe("the text around the value is too complex to rewrite", ask=False)
                params.append(f'f"{body}"')
            continue
        before = sql.rstrip()
        clauses = CLAUSE.findall(before)
        last = clauses[-1].lower() if clauses else ""
        follows = merged[i + 1].text if i + 1 < len(merged) and merged[i + 1].value is None else ""
        if re.match(r"[\w.\"`]", follows) or (before == sql and re.search(r"[\w.\"`]$", sql)):
            raise Unsafe("part of a name in the SQL text comes from a variable; names cannot be bound as parameters, they "
                         "need an allow-list")
        if re.search(r"\bin\s*\(?\s*$", before, re.I):
            raise Unsafe("a list of values is inserted into IN (...); binding it to one placeholder would change the result")
        listed = last in ("values", "set") and re.search(r"[(,=]\s*$", before)
        listed = listed or (re.search(r"\w\(\s*$|,\s*$", before) and last in ("where", "having", "on", "values", "limit"))
        if not listed and not VALUE_BEFORE.search(before):
            what = "a table or column name, or the sort order," if last in ("from", "join", "into", "update", "table", "by", "select", "index") \
                else "a piece of SQL"
            raise Unsafe(f"{what} is inserted into the query; only values can be bound as parameters, names need an allow-list")
        if last in ("from", "join", "into", "update", "table", "by") and not re.search(r"[=<>]\s*$", before):
            raise Unsafe("a name is inserted into the query; only values can be bound as parameters")
        if isinstance(p.value, (ast.IfExp, ast.Lambda, ast.Starred)) and any(isinstance(x, ast.Constant) and isinstance(x.value, str)
                                                                            and CLAUSE.search(x.value) for x in ast.walk(p.value)):
            raise Unsafe("a piece of SQL is inserted into the query")
        sql += mark
        params.append(src.text(_plain(p.value)))
        i += 1
    if old:
        raise Unsafe("the existing parameters of the query do not match its placeholders", ask=False)
    return sql, params


def _quote_of(text: str) -> str:
    m = re.search(r"[\"']", text)
    return m.group(0) if m else '"'


def repair_sql(src: Source, f: Finding, contract: Contract | None, repo_dir: str | None) -> Analysis:
    fn = src.function_at(f.line)
    scope: ast.AST = fn or src.tree
    calls = [c for c in ast.walk(scope) if isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute)
             and c.func.attr in ("execute", "executemany", "executescript", "raw", "read_sql", "read_sql_query", "fetch", "fetchrow", "fetchval") and c.args]
    target: ast.expr | None = None
    uses: list[ast.Call] = []
    for c in calls:
        if overlaps(c, f) and not isinstance(c.args[0], ast.Name) and sql_pieces(c.args[0]):
            target, uses = c.args[0], [c]
    assign: ast.Assign | ast.AnnAssign | None = None
    if target is None:
        for a in ast.walk(scope):
            if isinstance(a, (ast.Assign, ast.AnnAssign)) and a.value is not None and overlaps(a, f):
                t = a.targets[0] if isinstance(a, ast.Assign) and len(a.targets) == 1 else a.target if isinstance(a, ast.AnnAssign) else None
                if isinstance(t, ast.Name):
                    assign, target = a, a.value
        if target is None:                              # the finding points at execute(query)
            for c in calls:
                if overlaps(c, f) and isinstance(c.args[0], ast.Name):
                    made = [a for a in ast.walk(scope) if isinstance(a, ast.Assign) and len(a.targets) == 1
                            and isinstance(a.targets[0], ast.Name) and a.targets[0].id == c.args[0].id]
                    if len(made) == 1:
                        assign, target = made[0], made[0].value
        if assign is None or target is None:
            raise Unsafe("the statement that runs this SQL was not found in the function", ask=False)
        var = (assign.targets[0] if isinstance(assign, ast.Assign) else assign.target).id  # type: ignore[union-attr]
        stores = [n for n in ast.walk(scope) if isinstance(n, ast.Name) and n.id == var and isinstance(n.ctx, ast.Store)]
        uses = [c for c in calls if isinstance(c.args[0], ast.Name) and c.args[0].id == var]
        if len(stores) != 1:
            raise Unsafe("the query text is assembled in several steps", ask=False)
        if not uses and any(isinstance(c, ast.Call) and ast.unparse(c.func) in (*RUNNERS, "os.popen", "os.system") and var in names_in(c) for c in ast.walk(scope)):
            raise Unsafe("the query is run by a command-line program, which cannot bind values; it needs a database driver and "
                         "execute(query, (value,)), and that is a new dependency")
        if not uses:
            raise Unsafe("the statement that runs this SQL was not found in the function", ask=False)
    pieces = sql_pieces(target)
    if not pieces or not any(p.value is not None for p in pieces):
        raise Unsafe("the query is not built from values here", ask=False)
    if src.comments_in(target):
        raise Unsafe("the query text contains comments", ask=False)
    if any(c.func.attr != "execute" for c in uses):  # type: ignore[attr-defined]
        raise Unsafe("the query does not run through a plain execute(sql, parameters) call", ask=False)
    mark = placeholder(src.code, repo_dir)
    if not mark:
        raise Unsafe("the database driver is not visible here, so the placeholder style (? or %s) is not known")
    existing: list[str] | None = None
    for c in uses:
        if len(c.args) > 2 or c.keywords:
            raise Unsafe("execute() is called with options that are not understood", ask=False)
        if len(c.args) == 2:
            if not isinstance(c.args[1], (ast.Tuple, ast.List)) or len(uses) > 1 or any(isinstance(e, ast.Starred) for e in c.args[1].elts):
                raise Unsafe("the query already has parameters that cannot be merged", ask=False)
            existing = [src.text(e) for e in c.args[1].elts]
    inserted = set().union(*(names_in(p.value) for p in pieces if p.value is not None))
    if assign is not None:
        for n in ast.walk(scope):
            if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store) and n.id in inserted and assign.lineno < n.lineno <= max(c.lineno for c in uses):
                raise Unsafe(f"'{n.id}' changes between building the query and running it", ask=False)
            if isinstance(n, ast.comprehension) and {x.id for x in ast.walk(n.target) if isinstance(x, ast.Name)} & inserted:
                raise Unsafe("the inserted value belongs to a loop", ask=False)
    for name in inserted:                              # a local that holds SQL text is not a value
        for a in ast.walk(scope):
            if isinstance(a, ast.Assign) and any(isinstance(t, ast.Name) and t.id == name for t in a.targets):
                text = " ".join(str(x.value) for x in ast.walk(a.value) if isinstance(x, ast.Constant) and isinstance(x.value, str))
                if re.search(r"(?i)\b(where|and|or|order by|limit|select|join|asc|desc)\b\s|=\s*['%?]|\bin\b \(", text + " "):
                    raise Unsafe(f"'{name}' holds a piece of SQL, not a value")
    sql, params = bind_sql(pieces, mark, src, existing)
    src.replace(target, literal(sql, _quote_of(src.text(target))))
    packed = "(" + ", ".join(params) + ("," if len(params) == 1 else "") + ")"
    for c in uses:
        if len(c.args) == 2:
            src.replace(c.args[1], packed)
        else:
            _, end = src.span(c.args[0])
            src.changes.append((end, end, f", {packed}"))
    return Analysis("repair", "values are inserted into the SQL text, so input can change the statement",
                    expected="the statement is fixed and the values are passed as parameters",
                    existing="the SQL text is built from " + ", ".join(sorted(params)),
                    explanation=f"The values are bound as parameters ({mark}) instead of being written into the SQL text.")


# ---------------- division by zero ----------------

ZERO_CASE = re.compile(r"(?i)\b(?:no|empty|zero|0(?:\.0)?|nothing|nobody|none|without|until|equals?|equal to)\b")
PURE_CALLS = {"len", "sum", "abs", "max", "min", "float", "int", "round"}


def _documented_zero(src: Source, c: Contract, text: str, divisor: str) -> tuple[str, str] | None:
    """(statement, quoted documentation) for the documented empty / zero case; None when the documentation is silent."""
    found: dict[str, str] = {}
    raises, specials = contracts._raises(text), contracts._specials(text)
    for r in raises:
        if ZERO_CASE.search(r.when) and not re.search(r"(?i)negative|differ|greater|less|than|between|outside", r.when):
            if r.type == "ZeroDivisionError":
                raise Unsafe(f"the documentation of {c.label}() promises ZeroDivisionError for this input")
            if not _type_known(src, r.type):
                raise Unsafe(f"the documented exception {r.type} is not defined in this file", ask=False)
            found[f'raise {r.type}("{_plain_reason(r.when)}")'] = f"{r.type} if {r.when}"
    for x in specials:
        if ZERO_CASE.search(x.when):
            found[f"return {x.value!r}"] = f"{x.value!r} for \"{x.when}\""
    for m in re.finditer(r"\b([A-Z][A-Z0-9_]{2,})\s+(?:is returned\s+)?(?:if|when)\s+([^.;]+)|returns?\s+([A-Z][A-Z0-9_]{2,})\s+(?:if|when|for)\s+([^.;]+)", re.sub("[`*]", "", text)):
        name, when = m.group(1) or m.group(3), m.group(2) or m.group(4)
        if ZERO_CASE.search(when) and _type_known(src, name):
            found[f"return {name}"] = f"{name} for \"{' '.join(when.split())}\""
    if not found:
        return None
    if len(found) > 1:
        raise Unsafe("the documentation describes more than one special case; which one applies here is not clear", ask=False)
    return next(iter(found.items()))


def _plain_reason(when: str) -> str:
    return re.sub(r"[\"\\`*]", "", " ".join(when.split()))[:80]


def _guarded(fn: FunctionNode, statement: str) -> bool:
    """The function already handles a case with exactly this result."""
    want = ast.unparse(ast.parse(statement).body[0]).split("(")[0]
    return any(isinstance(n, ast.If) and n.body and isinstance(n.body[-1], (ast.Return, ast.Raise)) and ast.unparse(n.body[-1]).split("(")[0] == want
               and re.match(r"not |len\(|.* == 0|.* is None", ast.unparse(n.test)) for n in ast.walk(fn))


def repair_division(src: Source, f: Finding, contract: Contract | None, trusted: dict[str, object]) -> Analysis:
    fn = src.function_at(f.line)
    if fn is None or contract is None:
        raise Unsafe("the division is not inside a function", ask=False)
    text = documentation(src, fn, contract)
    bottom = None
    for n in ast.walk(fn):
        if isinstance(n, (ast.BinOp, ast.AugAssign)) and isinstance(n.op, (ast.Div, ast.FloorDiv, ast.Mod)) and overlaps(n, f):
            under = n.right if isinstance(n, ast.BinOp) else n.value
            if not isinstance(under, ast.Constant) and not (isinstance(n, ast.BinOp) and isinstance(n.left, (ast.Constant, ast.JoinedStr))
                                                            and isinstance(getattr(n.left, "value", ""), str) and isinstance(n.op, ast.Mod)):
                bottom = (n, under)
        elif isinstance(n, ast.Call) and ast.unparse(n.func) == "divmod" and len(n.args) == 2 and overlaps(n, f):
            bottom = (n, n.args[1])
    if bottom is None:
        raise Unsafe("no division was found on this line", ask=False)
    div, under = bottom
    calls = [ast.unparse(c.func) for c in ast.walk(under) if isinstance(c, ast.Call)]
    params = {p.name for p in contract.params}
    over = {p.name for p in contract.params if re.search(r"Iterator|Generator", p.annotation)}
    if set(calls) - PURE_CALLS or names_in(under) & over or any(isinstance(n, (ast.GeneratorExp, ast.ListComp, ast.Lambda, ast.Await)) for n in ast.walk(under)):
        raise Unsafe("the divisor is an expression that should not be evaluated twice", ask=False)
    shown = src.text(under)
    if isinstance(under, ast.BinOp) and isinstance(under.op, ast.Sub):
        test = f"{src.text(under.left)} == {src.text(under.right)}"
    else:
        test = f"{shown} == 0"
    case = f"an empty '{shown[4:-1]}'" if re.fullmatch(r"len\([\w.]+\)", shown) else f"{shown} = 0" if len(shown) < 40 else "a divisor of 0"
    wanted = _documented_zero(src, contract, text, shown)
    if wanted is None and fn.name in trusted:
        wanted = (f"return {trusted[fn.name]!r}", "an existing test of the repository")
    if wanted is None:
        raise Unsafe(f"nothing documents what {contract.label}() should do for {case} (0, None, or an error?)"
                     + (f". For an error, `if {test}: raise ValueError(...)` before the division is enough" if isinstance(under, ast.Name) and shown in params else ""),
                     ask=not ZERO_HINT.search(text) or _guard_for_documented_case(fn, text))
    if _guarded(fn, wanted[0]) and names_in(under) - params:
        raise Unsafe(f"the documented case ({wanted[1]}) is already handled; nothing documents what should happen for {case}")
    filtered = any(isinstance(a, ast.Assign) and any(isinstance(t, ast.Name) and t.id in names_in(under) for t in a.targets)
                   and any(c.ifs for c in ast.walk(a.value) if isinstance(c, ast.comprehension)) for a in ast.walk(fn))
    if filtered and re.search(r"(?i)\bempty\b", wanted[1]):
        raise Unsafe("the documentation covers empty input, but the list is also filtered or changed before the division", ask=False)
    if wanted[0] == "return None" and _caller_needs_a_number(src, fn):
        raise Unsafe("the documentation says None, but a caller in this file calculates with the result or formats it as a number")
    ann = ast.unparse(fn.returns) if fn.returns else ""
    if wanted[0] in ("return 0", "return 0.0") and re.fullmatch(r"(?:decimal\.)?Decimal|(?:fractions\.)?Fraction", ann):
        wanted = (f"return {ann}({'0' if ann.endswith('Fraction') else chr(34) + '0' + chr(34)})", wanted[1])
    stmt = src.statement(div)
    inner: ast.AST = stmt                              # the guard must run right before the division, outside any loop
    while src.parents[inner] is not fn:
        inner = src.parents[inner]
        if isinstance(inner, (ast.For, ast.While, ast.AsyncFor, ast.FunctionDef, ast.Lambda, ast.ClassDef, ast.AsyncFunctionDef)):
            raise Unsafe("the division runs inside a loop or an inner function", ask=False)
    if isinstance(stmt, (ast.If, ast.While, ast.For, ast.With)) or any(isinstance(n, (ast.Yield, ast.YieldFrom)) for n in ast.walk(fn)):
        raise Unsafe("the division is part of a larger statement", ask=False)
    comprehension = any(isinstance(n, ast.comprehension) and names_in(n.target) & names_in(under) for n in ast.walk(stmt))
    if comprehension:
        raise Unsafe("the divisor belongs to a loop", ask=False)
    if isinstance(div, ast.AST) and any(isinstance(n, (ast.ListComp, ast.DictComp, ast.SetComp, ast.GeneratorExp, ast.JoinedStr)) and div in ast.walk(n) for n in ast.walk(stmt)):
        raise Unsafe("the division is one part of a larger result", ask=False)
    plain = names_in(under) <= params | {"len"} and not any(isinstance(n, ast.Name) and n.id in names_in(under) and isinstance(n.ctx, ast.Store) for n in ast.walk(fn))
    first = next(s for s in fn.body if not (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant)))
    src.insert_before(first if plain and _safe_first(fn, first, stmt) else stmt, f"if {test}:\n    {wanted[0]}")
    return Analysis("repair", f"the division fails for {case}", expected=f"documented: {wanted[1]}",
                    existing="ZeroDivisionError", explanation=f"{case[0].upper() + case[1:]} is handled first as documented "
                    f"({wanted[1]}); the calculation for all other input is unchanged.")


ZERO_HINT = re.compile(r"(?i)\b(?:no|empty|zero|0(?:\.0)?|nothing|nobody|without|until)\b")


def _guard_for_documented_case(fn: FunctionNode, text: str) -> bool:
    """The function already returns early for an empty or zero input, so what the documentation says about such a case is
    taken care of: the case that fails now is another one, which nobody described."""
    return any(isinstance(n, ast.If) and n.body and isinstance(n.body[-1], (ast.Return, ast.Raise))
               and re.fullmatch(r"not [\w.]+|len\([\w.]+\) == 0|[\w.]+ (?:==|<=) 0(?:\.0)?", ast.unparse(n.test)) for n in ast.walk(fn))


def _caller_needs_a_number(src: Source, fn: FunctionNode) -> bool:
    """Another function of the file calculates with the result or formats it as a number, so None would only move the crash."""
    for n in ast.walk(src.tree):
        if isinstance(n, ast.Call) and ast.unparse(n.func).split(".")[-1] == fn.name:
            up = src.parents.get(n)
            if isinstance(up, ast.BinOp) or (isinstance(up, ast.FormattedValue) and up.format_spec is not None) or \
                    (isinstance(up, ast.Compare) and any(isinstance(o, (ast.Lt, ast.Gt, ast.LtE, ast.GtE)) for o in up.ops)) or \
                    (isinstance(up, ast.Call) and ast.unparse(up.func) in ("round", "float", "int", "sum", "abs")):
                return True
    return False


def _safe_first(fn: FunctionNode, first: ast.stmt, stmt: ast.stmt) -> bool:
    """The guard goes to the top only when nothing before the division could have an effect a caller sees."""
    before = [s for s in fn.body if s.lineno < stmt.lineno]
    return not any(isinstance(n, (ast.Expr, ast.Raise, ast.Return, ast.Yield, ast.Global, ast.Await)) for s in before if s is not fn.body[0]
                   for n in ast.walk(s)) and first.lineno <= stmt.lineno


# ---------------- sort direction ----------------

LARGE_FIRST = re.compile(r"(?i)\b(?:highest|most|largest|biggest|newest|latest|greatest|top|most recent)\b[^.;,]{0,30}\bfirst\b|\bdescending\b")
SMALL_FIRST = re.compile(r"(?i)\b(?:lowest|least|smallest|fewest|oldest|earliest|cheapest|shortest)\b[^.;,]{0,30}\bfirst\b|\bascending\b")
CHEAP = re.compile(r"(?i)\b(?:cheapest|smallest|lowest|fewest|shortest|least|oldest|earliest)\b")
DEAR = re.compile(r"(?i)\b(?:highest|largest|biggest|greatest|newest|latest|longest|most)\b")


def _wanted_order(src: Source, fn: FunctionNode, contract: Contract | None) -> bool | None:
    """True = largest first, False = smallest first, None = the documentation does not say or contradicts itself."""
    text = documentation(src, fn, contract)
    large, small = bool(LARGE_FIRST.search(text)), bool(SMALL_FIRST.search(text))
    if large and small:
        raise Unsafe("the documentation names both orders; which end comes first is not clear")
    return large if large or small else None


def repair_sort(src: Source, f: Finding, contract: Contract | None) -> Analysis:
    from core import static
    fn = src.function_at(f.line)
    if fn is None:
        raise Unsafe("the sort is not inside a function", ask=False)
    text = documentation(src, fn, contract)
    if ON_PURPOSE.search(text + " ".join(src.lines[fn.lineno - 1:fn.end_lineno])):
        raise Unsafe("a comment says the order is intentional")
    wanted = _wanted_order(src, fn, contract)
    for call in ast.walk(fn):                          # heapq.nlargest(...) for "the cheapest"
        if isinstance(call, ast.Call) and overlaps(call, f) and (m := re.fullmatch(r"(?:heapq\.)?(nlargest|nsmallest)", ast.unparse(call.func))):
            promise = f"{fn.name.replace('_', ' ')} {text}"
            cheap, dear = bool(CHEAP.search(promise)), bool(DEAR.search(promise))
            if cheap == dear or cheap == (m.group(1) == "nsmallest"):
                raise Unsafe("the documentation does not say which end is wanted", ask=not (cheap or dear))
            src.replace(call.func, src.text(call.func).replace(m.group(1), "nsmallest" if cheap else "nlargest"))
            return Analysis("repair", "the function takes items from the wrong end", expected="the smallest items" if cheap else "the largest items",
                            existing=m.group(1), explanation="The items now come from the documented end; key and count are unchanged.")
    hit = next((x for x in static.sort_direction(src.code) if x.line <= f.end_line and f.line <= x.end_line), None)
    calls = [c for c in ast.walk(fn) if isinstance(c, ast.Call) and overlaps(c, f) and (ast.unparse(c.func) == "sorted" or
             (isinstance(c.func, ast.Attribute) and c.func.attr == "sort"))]
    if hit is not None:
        calls = [c for c in calls if c.lineno == hit.line and ast.unparse(c.func) == "sorted"] or calls
    if not calls:
        raise Unsafe("no sort was found on this line", ask=False)
    call = calls[0]
    rev = next((k for k in call.keywords if k.arg == "reverse"), None)
    key = next((k.value for k in call.keywords if k.arg == "key"), None)
    if rev is not None and not isinstance(rev.value, ast.Constant):
        raise Unsafe("the direction is chosen by the caller")
    if hit is None:
        if wanted is None:
            silent = not (contract and contract.doc) or not (CHEAP.search(text) or DEAR.search(text))
            raise Unsafe("neither the name nor the documentation says which end of the order comes first", ask=silent)
        negated = key is not None and any(isinstance(n, ast.UnaryOp) and isinstance(n.op, ast.USub) for n in ast.walk(key))
        descending = bool(rev.value.value if rev else False) != negated  # type: ignore[attr-defined]
        if descending == wanted:
            raise Unsafe("the list is already sorted in the documented direction; the finding and the documentation disagree")
    if key is not None and any(isinstance(n, ast.Tuple) for n in ast.walk(key)):
        raise Unsafe("the sort uses several keys; turning it around would also turn the order of ties", ask=False)
    body = "\n".join(src.lines[fn.lineno - 1:fn.end_lineno])
    if re.search(r"\[::-1\]|reversed\(|\[-\w+:\]|\.reverse\(\)", body):
        raise Unsafe("the order is changed again later", ask=False)
    if rev is not None:
        src.replace(rev.value, "False" if isinstance(rev.value, ast.Constant) and rev.value.value else "True")
    elif not call.args and not call.keywords:
        _, end = src.span(call)
        src.changes.append((end - 1, end - 1, "reverse=True"))
    else:
        last = max([*call.args, *(k.value for k in call.keywords)], key=lambda n: src.span(n)[1])
        _, end = src.span(last)
        if call.end_lineno != call.lineno and src.code[end:src.span(call)[1] - 1].strip().startswith(","):
            line = src.lines[last.end_lineno - 1]      # one argument per line: keep that style
            at = src.starts[last.end_lineno]  # type: ignore[index]
            src.changes.append((at, at, f"{line[:len(line) - len(line.lstrip())]}reverse=True,\n"))
        else:
            src.changes.append((end, end, ", reverse=True"))
    return Analysis("repair", "the list is sorted in the wrong direction", expected=hit.message.split(" but ")[0] if hit else
                    ("largest first" if wanted else "smallest first"), existing=hit.evidence if hit else "the opposite order",
                    explanation="The sort direction now matches the documented promise; key, ties and count are unchanged.")


# ---------------- unused imports ----------------

def repair_import(src: Source, f: Finding, filename: str) -> Analysis:
    m = re.search(r"['`\"]([\w.]+)['`\"]", f"{f.title} {f.message}")
    if not m:
        raise Unsafe("the finding does not name the import", ask=False)
    full = m.group(1)
    name = full.split(".")[-1]
    base = filename.replace("\\", "/").rsplit("/", 1)[-1]
    if base == "__init__.py":
        raise Unsafe("an import in __init__.py can be the package's public interface")
    nodes = [n for n in ast.walk(src.tree) if isinstance(n, (ast.Import, ast.ImportFrom)) and overlaps(n, f)]
    hit = None
    for n in nodes:
        for a in n.names:
            if full in (a.asname, a.name) or name in (a.asname, a.name.split(".")[-1]) or name == a.name.split(".")[0]:
                hit = (n, a)
    if hit is None:
        raise Unsafe("the import was not found on this line", ask=False)
    node, alias = hit
    bound = alias.asname or alias.name.split(".")[0]
    if any(isinstance(n, ast.Name) and n.id == bound for n in ast.walk(src.tree)):
        raise Unsafe(f"'{bound}' is used in the file")
    for i, line in enumerate(src.lines, 1):            # uses a syntax tree does not show
        if node.lineno <= i <= (node.end_lineno or node.lineno) or not re.search(rf"\b{re.escape(bound)}\b", line):
            continue
        if re.search(rf">>>.*\b{re.escape(bound)}\b|#.*\b{re.escape(bound)}\b", line):
            raise Unsafe(f"'{bound}' is used or explained in a comment or doctest (line {i})")
    exported = [n for n in ast.walk(src.tree) if isinstance(n, (ast.Assign, ast.AugAssign, ast.AnnAssign)) and "__all__" in ast.unparse(n).split("=")[0]]
    if any(isinstance(c, ast.Constant) and c.value == bound for n in exported for c in ast.walk(n)):
        raise Unsafe(f"'{bound}' is listed in __all__: it is part of the public interface")
    dynamic = {"globals", "locals", "eval", "exec", "vars"} & {c.func.id for c in ast.walk(src.tree) if isinstance(c, ast.Call) and isinstance(c.func, ast.Name)}
    if dynamic:
        raise Unsafe(f"the file looks names up at run time ({', '.join(sorted(dynamic))}), so the import may be used")
    comment = " ".join(l.partition("#")[2] for l in src.lines[max(0, node.lineno - 2):node.end_lineno] if "#" in l and
                       (l.lstrip().startswith("#") or l is not src.lines[node.lineno - 2]))
    if re.search(r"(?i)side.?effect|regist|re-?export|keep|needed|required|noqa|do not remove|on import|plugin|patch", comment):
        raise Unsafe("a comment says the import is there on purpose")
    if bound in ("readline", "antigravity", "this") or alias.name.startswith("__future__"):
        raise Unsafe("the module is imported for its effect")
    up: ast.AST = node
    while up in src.parents:
        up = src.parents[up]
        if isinstance(up, ast.Try) and any(h.type is None or re.search(r"ImportError|ModuleNotFoundError|Exception", ast.unparse(h.type)) for h in up.handlers):
            raise Unsafe("the import is inside try/except ImportError: it checks whether the module is available")
    block = src.block_of(node)
    if len(node.names) > 1:
        _remove_alias(src, node, alias)
    elif len(block) == 1:
        src.replace(node, "pass")
    elif src.lines[node.lineno - 1].strip() and ";" in src.lines[node.lineno - 1]:
        raise Unsafe("several statements share the line", ask=False)
    else:
        src.changes.append((src.starts[node.lineno - 1], src.starts[node.end_lineno or node.lineno], ""))
    return Analysis("repair", f"'{bound}' is imported but never used", expected="only used names are imported",
                    existing=f"unused import of '{bound}'", explanation=f"Only the unused import '{bound}' is removed.")


def _remove_alias(src: Source, node: ast.Import | ast.ImportFrom, alias: ast.alias) -> None:
    a, b = src.span(alias)
    i = node.names.index(alias)
    if i + 1 < len(node.names):
        nxt, _ = src.span(node.names[i + 1])
        own_line = src.code[src.starts[alias.lineno - 1]:a].strip() == "" and node.names[i + 1].lineno > alias.lineno
        src.changes.append((src.starts[alias.lineno - 1], src.starts[alias.end_lineno or alias.lineno], "") if own_line else (a, nxt, ""))
        return
    prev = node.names[i - 1]
    _, prev_end = src.span(prev)
    own_line = src.code[src.starts[alias.lineno - 1]:a].strip() == "" and prev.lineno < alias.lineno
    src.changes.append((src.starts[alias.lineno - 1], src.starts[alias.end_lineno or alias.lineno], "") if own_line else (prev_end, b, ""))


# ---------------- credentials ----------------

NOT_SECRET_NAME = re.compile(r"(?i)_(?:url|uri|endpoint|name|field|header|type|path|file|prefix|suffix|param|parameter|label|regex|pattern|key_name|"
                             r"column|env|var|placeholder|message|error|hint|algorithm|alg|scheme|format|ttl|length)s?$")
WORDS_ONLY = re.compile(r"^[A-Za-z]+(?:[_\- ][A-Za-z]+)*$")


HARMLESS_COMMENT = re.compile(r"(?i)\b(?:public (?:half|key|part)|not (?:a |really )?secret|local(?:ly)? (?:only|development|dev)|development (?:database|default|only)|"
                              r"dev[- ]only|docker-?compose|dummy|sample|placeholder|documentation|shipped with)\b")


def _not_a_secret(name: str, value: str) -> str:
    if re.search(r"(?i)(?:^|_)(?:public|pub)(?:_|$)|publicKey", name):
        return "a public key is not a secret"
    if re.fullmatch(r"[a-z]+(?:[_-][a-z]+)*[_-]?v?\d*", value) and re.search(r"password|token|secret|auth|key", value):
        return "the value is a name, not a credential"
    if re.match(r"(?i)^[a-z][a-z0-9+.-]*://[^@]*$", value):
        return "the value is an address, not a credential"
    if NOT_SECRET_NAME.search(name):
        return f"'{name}' names a setting about the credential, not the credential itself"
    if WORDS_ONLY.match(value) and len(re.split(r"[_\- ]", value)) <= 3 and re.search(r"(?i)password|token|secret|key|auth|bearer|header|x-", value):
        return "the value is a name (field, header or type), not a credential"
    return ""


def _variable(name: str) -> str:
    snake = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name)
    return re.sub(r"\W+", "_", snake).strip("_").upper()


def repair_credential(src: Source, f: Finding, filename: str) -> Analysis:
    path = filename.replace("\\", "/")
    if re.search(r"(?:^|/)(?:tests?|testing|fixtures?|conftest)(?:/|\.py$)|(?:^|/)test_[^/]*\.py$|_test\.py$", path):
        raise Unsafe("the file is a test file: the value looks like dummy data")
    quoted = re.search(r"password: '(.+)'$", f.title)
    consts = [c for c in ast.walk(src.tree) if isinstance(c, ast.Constant) and isinstance(c.value, (str, bytes)) and overlaps(c, f)
              and len(c.value) >= 4 and not isinstance(src.parents.get(c), (ast.Expr, ast.JoinedStr))]
    if quoted:
        exact = [c for c in consts if str(c.value) == quoted.group(1)]
        consts = exact or consts
    found: list[tuple[ast.Constant, str]] = []
    for c in consts:
        name = _secret_name(src, c)
        if name and (quoted or re.search(r"(?i)key|secret|token|passw|pwd|credential|auth", name)):
            found.append((c, name))
    if not found:
        raise Unsafe("the hardcoded value was not found on this line", ask=False)
    if len(found) > 1:
        raise Unsafe("several credentials are on this line", ask=False)
    const, name = found[0]
    unused = _unused_local(src, src.statement(const)) if src.parents.get(const) is src.statement(const) else ""
    value = const.value if isinstance(const.value, str) else const.value.decode(errors="replace")
    if why := _not_a_secret(name, value):
        raise Unsafe(why)
    owner = src.parents.get(src.statement(const))
    if isinstance(owner, ast.ClassDef) and any("Enum" in ast.unparse(b) for b in owner.bases):
        raise Unsafe("the value is the member of an enumeration: a name, not a credential")
    ln = src.statement(const).lineno - 1
    about = src.lines[ln].partition("#")[2]
    while ln > 0 and src.lines[ln - 1].lstrip().startswith("#"):
        about += " " + src.lines[ln - 1]
        ln -= 1
    if HARMLESS_COMMENT.search(about):
        raise Unsafe("a comment says the value is public or only for local development")
    if unused and sum(value in l for l in src.lines) == 1:
        _drop_statement(src, src.statement(const))     # nobody reads it: a required variable would only add a new way to fail
        return Analysis("repair", "a credential is written in the source code", expected="no credential in the source code",
                        existing="everyone who can read the repository or its history knows the value",
                        security_impact="the credential must be treated as leaked: revoke it and issue a new one",
                        explanation=f"The value of '{unused}' is never used, so the line is removed. The credential stays in the history of the "
                                    "repository: replace it with a new one.")
    var = _variable(name)
    new = f'os.environ["{var}"]' + (".encode()" if isinstance(const.value, bytes) else "")
    parent = src.parents[const]
    fn = src.function_at(const.lineno)
    param = _default_of(fn, const)
    others = [c for c in ast.walk(src.tree) if isinstance(c, ast.Constant) and c is not const and c.value == const.value]
    if isinstance(parent, ast.Call) and re.search(r"(?:^|\.)(?:getenv|environ\.get)$", ast.unparse(parent.func)) and len(parent.args) == 2 \
            and parent.args[1] is const and isinstance(parent.args[0], ast.Constant):
        var = str(parent.args[0].value)
        new = f'os.environ["{var}"]'
        src.replace(parent, new)                        # drop the insecure fallback, keep the variable's name
    elif isinstance(parent, ast.BoolOp):
        read = parent.values[0]
        var = str(read.args[0].value)  # type: ignore[attr-defined]
        new = f'os.environ["{var}"]'
        src.replace(parent, new)
        parent = src.parents[parent]
    elif param and fn is not None:
        src.replace(const, "None")
        first = next((s for s in fn.body if not (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant))), None)
        if first is None:
            raise Unsafe("the function has no body", ask=False)
        src.insert_before(first, f"if {param} is None:\n    {param} = {new}")
        if ann := next((a.annotation for a in [*fn.args.args, *fn.args.kwonlyargs] if a.arg == param), None):
            if not re.search(r"None|Optional", src.text(ann)):
                src.replace(ann, f"{src.text(ann)} | None")
    else:
        src.replace(const, new)
    top = isinstance(parent, (ast.Assign, ast.AnnAssign)) and isinstance(src.parents[parent], ast.Module)
    for c in others:                                    # the same value elsewhere in the file would keep the leak
        if isinstance(src.parents.get(c), (ast.Expr, ast.JoinedStr)):
            raise Unsafe("the value also appears inside another text of the file", ask=False)
        src.replace(c, name if top and c.lineno > const.lineno and isinstance(parent, (ast.Assign, ast.AnnAssign)) else new)
    if sum(value in l for l in src.lines) > 1 + len({c.lineno for c in others}):
        raise Unsafe("the value also appears in a comment or another text of the file", ask=False)
    _need_import(src, "os")
    at_start = fn is None
    return Analysis("repair", "a credential is written in the source code", expected=f"the value comes from the environment variable {var}; without it "
                    f"the program {'stops at startup' if at_start else 'raises KeyError when the value is needed'}",
                    existing="everyone who can read the repository or its history knows the value",
                    security_impact="the credential must be treated as leaked: revoke it and issue a new one",
                    explanation=f"The value is read from the required environment variable {var}. There is no fallback: set {var} before starting the "
                                "program, and replace the leaked credential.", env=[var])


def _secret_name(src: Source, c: ast.Constant) -> str:
    """The name the literal is stored or passed under."""
    p = src.parents.get(c)
    if isinstance(p, ast.Assign) and len(p.targets) == 1:
        t = p.targets[0]
        return t.id if isinstance(t, ast.Name) else t.attr if isinstance(t, ast.Attribute) else \
            str(t.slice.value) if isinstance(t, ast.Subscript) and isinstance(t.slice, ast.Constant) else ""
    if isinstance(p, ast.AnnAssign):
        return p.target.id if isinstance(p.target, ast.Name) else p.target.attr if isinstance(p.target, ast.Attribute) else ""
    if isinstance(p, ast.keyword):
        return p.arg or ""
    if isinstance(p, ast.Dict) and c in p.values:
        k = p.keys[p.values.index(c)]
        return str(k.value) if isinstance(k, ast.Constant) else ""
    if isinstance(p, ast.Compare) and len(p.ops) == 1:
        other = p.comparators[0] if p.left is c else p.left
        return other.id if isinstance(other, ast.Name) else other.attr if isinstance(other, ast.Attribute) else ""
    if isinstance(p, ast.Call) and len(p.args) == 2 and p.args[1] is c and isinstance(p.args[0], ast.Constant) \
            and re.search(r"(?:^|\.)(?:getenv|environ\.get)$", ast.unparse(p.func)):
        return str(p.args[0].value)
    if isinstance(p, ast.BoolOp) and isinstance(p.op, ast.Or):
        read = p.values[0]
        if len(p.values) == 2 and isinstance(read, ast.Call) and re.search(r"(?:^|\.)(?:getenv|environ\.get)$", ast.unparse(read.func)) \
                and len(read.args) == 1 and isinstance(read.args[0], ast.Constant):
            return str(read.args[0].value)
        raise Unsafe("the credential is a fallback in an `or` expression", ask=False)
    if isinstance(p, ast.arguments):
        fn = src.parents.get(p)
        return _default_of(fn, c) if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) else ""
    return ""


def _default_of(fn: FunctionNode | None, c: ast.Constant) -> str:
    if fn is None:
        return ""
    pos = [*fn.args.posonlyargs, *fn.args.args]
    if c in fn.args.defaults:
        return pos[len(pos) - len(fn.args.defaults) + fn.args.defaults.index(c)].arg
    return fn.args.kwonlyargs[fn.args.kw_defaults.index(c)].arg if c in fn.args.kw_defaults else ""


def _need_import(src: Source, module: str, names: str = "") -> None:
    """Adds `import module` (or `from module import names`) once, in the file's import block."""
    for n in src.tree.body:
        if not names and isinstance(n, ast.Import) and any(a.name == module and not a.asname for a in n.names):
            return
        if names and isinstance(n, ast.ImportFrom) and n.module == module and any(a.name == names and not a.asname for a in n.names):
            return
    text = f"from {module} import {names}\n" if names else f"import {module}\n"
    imports = [n for n in src.tree.body if isinstance(n, (ast.Import, ast.ImportFrom)) and not (isinstance(n, ast.ImportFrom) and n.module == "__future__")]
    if imports:
        plain = [n for n in imports if isinstance(n, ast.Import)]
        after = [n for n in plain if n.names[0].name < module] if not names else [n for n in imports if isinstance(n, ast.Import) or str(n.module) < module]
        if after:
            at = src.starts[after[-1].end_lineno or after[-1].lineno]
        else:
            at = src.starts[imports[0].lineno - 1]
        src.changes.append((at, at, text))
        return
    body = list(src.tree.body)
    skip = [n for i, n in enumerate(body) if (i == 0 and isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant) and isinstance(n.value.value, str))
            or (isinstance(n, ast.ImportFrom) and n.module == "__future__")]
    if skip:
        at = src.starts[skip[-1].end_lineno or skip[-1].lineno]
        src.changes.append((at, at, "\n" + text))
        return
    first = body[0]
    ln = min([first.lineno, *(d.lineno for d in getattr(first, "decorator_list", []))])
    gap = "\n\n" if isinstance(first, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) else "\n"
    while ln > 1 and src.lines[ln - 2].startswith("#") and not src.lines[ln - 2].startswith("#!"):
        ln -= 1                                         # stay above the comment of the first statement
    src.changes.append((src.starts[ln - 1], src.starts[ln - 1], text + gap))


# ---------------- boundaries ----------------

OPS = {ast.Gt: ">", ast.GtE: ">=", ast.Lt: "<", ast.LtE: "<="}


def _condition_code(when: str, c: Contract) -> str:
    """Python for a documented condition such as "amount is not positive" or "quantity is greater than stock"."""
    params = [p.name for p in c.params]
    parts = []
    subject = ""
    for part in re.split(r",?\s+or\s+(?!equal|(?:less|fewer|lower|below|more|greater|higher|above)\b(?!\s+than))", when):
        text = re.sub(r"\bzero\b(?!\s+or\b)", "0", part)
        m = re.search(r"(\w+)?\s*(?:is|are)\s+(not\s+)?(positive|negative|empty)\b", part) or re.match(r"()(not\s+)?(positive|negative|empty)$", part)
        if m:
            subject = m.group(1) if m.group(1) in params else subject or (params[0] if len(params) == 1 else "")
            if not subject:
                return ""
            neg = bool(m.group(2))
            parts.append({"positive": f"{subject} <= 0" if neg else f"{subject} > 0", "negative": f"{subject} >= 0" if neg else f"{subject} < 0",
                          "empty": f"len({subject}) > 0" if neg else f"len({subject}) == 0"}[m.group(3)])
            continue
        m = re.search(r"(?:not\s+(?:in|within|between)|outside)\s+(?:the\s+)?(?:range\s+)?(?:of\s+)?(-?[\d.]*\d)\s*(?:and|to|-|\.\.)\s*(-?[\d.]*\d)", text)
        if m:
            named = [p for p in params if re.search(rf"\b{p}\b", text[:m.start()])]
            subject = named[0] if len(named) == 1 else params[0] if len(params) == 1 else ""
            if not subject:
                return ""
            parts.append(f"not {m.group(1)} <= {subject} <= {m.group(2)}")
            continue
        m = re.search(r"(-?\d+(?:\.\d+)?|zero)\s+or\s+(less|fewer|lower|below|more|greater|higher|above)\b", text)
        op, rhs, head = "", "", ""
        if m:
            op = "<=" if m.group(2) in ("less", "fewer", "lower", "below") else ">="
            rhs, head = "0" if m.group(1) == "zero" else m.group(1), text[:m.start()]
        else:
            for pat, sign in zip([p for p, _ in contracts.COMPARE], (">=", "<=", ">", "<")):
                m = re.search(rf"(?:{pat})\s+(?:the\s+)?(-?\d+(?:\.\d+)?|\w+)\s*$", text)
                if m:
                    op, rhs, head = sign, m.group(1), text[:m.start()]
                    break
        if not op or not (re.fullmatch(r"-?\d+(?:\.\d+)?", rhs) or rhs in params):
            return ""
        named = [p for p in params if re.search(rf"\b{re.escape(p)}\b", head)]
        subject = named[0] if len(named) == 1 else subject if not re.search(r"[a-z]{3,}", re.sub(r"\b(is|are|the)\b", "", head)) else ""
        if not subject and len(params) == 1:
            subject = params[0]
        if not subject or subject == rhs:
            return ""
        parts.append(f"{subject} {op} {rhs}")
    return " or ".join(parts)


def repair_boundary(src: Source, f: Finding, contract: Contract | None, trusted: dict[str, object]) -> Analysis:
    fn = src.function_at(f.line)
    if fn is None or contract is None:
        raise Unsafe("the code is not inside a function", ask=False)
    # a) an index that always runs past the end
    for n in ast.walk(fn):
        if isinstance(n, ast.Subscript) and isinstance(n.ctx, ast.Load) and overlaps(n, f) and isinstance(n.slice, ast.Call) \
                and ast.unparse(n.slice) == f"len({ast.unparse(n.value)})":
            if not re.search(r"(?i)\blast\b|\bfinal\b|\bnewest\b|\btail\b", f"{contract.name.replace('_', ' ')} {contract.doc}"):
                raise Unsafe("the index is always past the end, and nothing says which item is meant")
            _, end = src.span(n.slice)
            src.changes.append((end, end, " - 1"))
            return Analysis("repair", "the index equals the length, which is always past the end", expected="the last item",
                            existing="IndexError", explanation="The index of the last item is len - 1.")
        if isinstance(n, ast.For) and overlaps(n.iter, f) and isinstance(n.iter, ast.Call) and ast.unparse(n.iter.func) == "range" and n.iter.args:
            stop = n.iter.args[0] if len(n.iter.args) == 1 else n.iter.args[1]
            if isinstance(stop, ast.BinOp) and isinstance(stop.op, ast.Add) and isinstance(stop.right, ast.Constant) and stop.right.value == 1 \
                    and isinstance(stop.left, ast.Call) and ast.unparse(stop.left.func) == "len" and isinstance(n.target, ast.Name):
                seq, i = ast.unparse(stop.left.args[0]), n.target.id
                if any(isinstance(x, ast.Subscript) and ast.unparse(x.value) == seq and ast.unparse(x.slice) == i for x in ast.walk(n)):
                    src.replace(stop, src.text(stop.left))
                    return Analysis("repair", "the loop runs one step past the end of the list", expected="one step per item", existing="IndexError",
                                    explanation="The loop now stops at the last valid index.")
    text = documentation(src, fn, contract)
    _constants_agree(src, fn, text)
    if fixed := _inclusive(src, fn, f, contract, text):
        return fixed
    # b) a check that disagrees with the documented limit, or is missing
    reasons = []
    for r in contract.raises:
        want = _condition_code(r.when, contract)
        if not want:
            reasons.append(r.when)
            continue
        wanted = ast.parse(want, mode="eval").body
        if _has_check(fn, wanted, r.type):
            continue
        if fixed := _wrong_operator(src, fn, wanted, r.type):
            return Analysis("repair", "the check uses the wrong limit", expected=f"documented: {r.type} if {r.when}", existing=fixed,
                            explanation=f"The check now matches the documentation: {r.type} if {r.when}.")
        if any(isinstance(x, ast.Raise) and x.exc is not None and r.type in ast.unparse(x.exc) for x in ast.walk(fn)):
            raise Unsafe(f"{contract.label}() already raises {r.type} under another condition", ask=False)
        if not _type_known(src, r.type):
            raise Unsafe(f"the documented exception {r.type} is not defined in this file", ask=False)
        first = next(s for s in fn.body if not (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant)))
        src.insert_before(first, f'if {want}:\n    raise {r.type}("{_message(want)}")')
        return Analysis("repair", "a documented limit is never checked", expected=f"documented: {r.type} if {r.when}",
                        existing="the value is used without a check",
                        explanation=f"The documented check is added before anything changes: {r.type} if {r.when}.")
    if reasons:
        raise Unsafe("the documented limit could not be turned into a check: " + "; ".join(reasons), ask=False)
    missing = bool(re.search(r"(?i)never validated|not checked|no check|unchecked|not validated|missing (?:check|validation)", f.title))
    if contract.raises and missing:
        raise Unsafe("every limit the documentation names is already checked; another limit is not documented")
    limits = re.search(r"(?i)\d|\b(?:no|empty|none|inclusive|included|at least|at most|between|never below|exactly|every|all|last|first|both)\b", text)
    raise Unsafe("the documentation describes the limit in words no standard repair covers" if limits else
                 f"nothing documents which values {contract.label}() must reject, or how", ask=not limits)


def _constants_agree(src: Source, fn: FunctionNode, text: str) -> None:
    """A documented number and the constant the code checks against must be the same, else one of them is out of date."""
    documented = {float(x) for m in re.finditer(r"(?:\d+(?:\.\d+)?\s*(?:to|and|-|through)\s*|(?:at most|up to|maximum(?: of)?|limit(?: of)?|more than|over)\s+)(\d+(?:\.\d+)?)", text)
                  for x in m.groups()}
    constants = {t.id: contracts.evaluate(n.value) for n in src.tree.body if isinstance(n, ast.Assign) for t in n.targets
                 if isinstance(t, ast.Name) and t.id.isupper()}
    for c in _comparisons(fn):
        for side in (c.left, c.comparators[0]):
            v = constants.get(side.id) if isinstance(side, ast.Name) else None
            if isinstance(v, (int, float)) and documented and float(v) not in documented:
                raise Unsafe(f"the documentation and the constant {side.id} = {v} disagree about the limit")  # type: ignore[attr-defined]


def _inclusive(src: Source, fn: FunctionNode, f: Finding, contract: Contract, text: str) -> Analysis | None:
    """Ranges the documentation calls inclusive, and page numbers that start at 1."""
    plain = re.sub(r"[`*]", "", text)
    for n in ast.walk(fn):
        if isinstance(n, ast.Call) and ast.unparse(n.func) == "range" and len(n.args) == 2 and overlaps(n, f) and isinstance(n.args[1], (ast.Name, ast.Attribute)):
            end = ast.unparse(n.args[1])
            if re.search(rf"(?i)\b(?:to|through|and)\s+{re.escape(end)}\s*,?\s*\(?(?:inclusive|included|including)", plain) or \
                    re.search(rf"(?i)\bthrough\s+{re.escape(end)}\b|\bup to and including\s+{re.escape(end)}\b", plain):
                _, at = src.span(n.args[1])
                src.changes.append((at, at, " + 1"))
                return Analysis("repair", "range() leaves out its end value", expected=f"documented: {end} is included", existing=f"{end} is left out",
                                explanation=f"The range now includes {end}, as documented.")
        if isinstance(n, ast.Compare) and len(n.ops) == 2 and overlaps(n, f) and all(isinstance(o, (ast.Lt, ast.LtE)) for o in n.ops):
            lo, hi = ast.unparse(n.left), ast.unparse(n.comparators[1])
            if any(isinstance(o, ast.Lt) for o in n.ops) and re.search(
                    rf"(?i)\b{re.escape(lo)}\s*(?:to|and|-|through)\s*{re.escape(hi)}\b,?\s*\(?(?:both )?(?:inclusive|included)", plain):
                src.replace(n, f"{src.text(n.left)} <= {src.text(n.comparators[0])} <= {src.text(n.comparators[1])}")
                return Analysis("repair", "the comparison leaves out the limits", expected=f"documented: {lo} and {hi} are included",
                                existing=ast.unparse(n), explanation="Both documented limits are now included.")
        if isinstance(n, ast.Slice) and overlaps(n, f) and isinstance(n.upper, ast.BinOp) and isinstance(n.upper.op, ast.Sub) and isinstance(n.upper.right, ast.Constant) \
                and n.upper.right.value == 1 and isinstance(n.upper.left, ast.Name) and n.upper.left.id in {p.name for p in contract.params} \
                and re.search(r"(?i)\bboth (?:ends? |limits? |bounds? )?(?:are )?(?:included|inclusive)|\binclusive\b", plain) \
                and re.search(r"(?i)(?:begin|start|number|count)\w*\s+(?:at|from|with)\s+1\b|\b1-based", plain):
            src.replace(n.upper, src.text(n.upper.left))
            return Analysis("repair", "the slice ends one item early", expected="documented: the end is included", existing="the last item is left out",
                            explanation="The slice now includes the last documented item.")
        if isinstance(n, ast.BinOp) and isinstance(n.op, ast.Mult) and overlaps(n, f) and isinstance(n.left, ast.Name) and re.search(r"(?i)^(?:page|page_?(?:no|num|number)|number)$", n.left.id) \
                and isinstance(n.right, (ast.Name, ast.Attribute)) and re.search(r"(?i)\b(?:first page is(?: page)? 1|(?:numbered|counted|counting|starts?|starting|begins?|beginning)\s+(?:from|at|with)\s+1)\b", plain):
            src.replace(n.left, f"({n.left.id} - 1)")
            return Analysis("repair", "page numbers start at 1 but are used as if they started at 0", expected="page 1 starts at the first item",
                            existing="page 1 skips the first page", explanation="The offset now counts the pages before this one.")
    return None


def _message(cond: str) -> str:
    text = {"<=": "must be greater than", "<": "must be at least", ">=": "must be less than", ">": "must be at most"}
    first = cond.split(" or ")[0]
    m = re.fullmatch(r"(\w+) (<=|<|>=|>) (\S+)", first)
    if len(cond.split(" or ")) == 1 and m:
        return f"{m.group(1)} must be positive" if (m.group(2), m.group(3)) == ("<=", "0") else \
            f"{m.group(1)} must not be negative" if (m.group(2), m.group(3)) == ("<", "0") else f"{m.group(1)} {text[m.group(2)]} {m.group(3)}"
    names = sorted({w for w in re.findall(r"[a-z_]\w*", cond) if w not in ("or", "not", "len")})
    return f"invalid {', '.join(names)}"


def _comparisons(node: ast.AST) -> list[ast.Compare]:
    return [c for c in ast.walk(node) if isinstance(c, ast.Compare) and len(c.ops) == 1 and type(c.ops[0]) in OPS]


def _has_check(fn: FunctionNode, wanted: ast.expr, exc: str) -> bool:
    have = {ast.unparse(x) for n in ast.walk(fn) if isinstance(n, ast.If) and any(isinstance(b, ast.Raise) for b in n.body)
            for x in [n.test, *ast.walk(n.test)] if isinstance(x, ast.expr)}
    parts = wanted.values if isinstance(wanted, ast.BoolOp) else [wanted]
    simple = {" ".join(v) for v in _violations_of(wanted)}
    return all(ast.unparse(p) in have for p in parts) or (bool(simple) and simple <= have)


def _violations_of(wanted: ast.expr) -> list[tuple[str, str, str]]:
    """The documented rejections as simple comparisons: not 1 <= x <= 5 -> (x, <, 1), (x, >, 5)."""
    out = []
    for p in wanted.values if isinstance(wanted, ast.BoolOp) else [wanted]:
        if isinstance(p, ast.UnaryOp) and isinstance(p.op, ast.Not) and isinstance(p.operand, ast.Compare) and len(p.operand.ops) == 2:
            x = ast.unparse(p.operand.comparators[0])
            out += [(x, "<", ast.unparse(p.operand.left)), (x, ">", ast.unparse(p.operand.comparators[1]))]
        elif isinstance(p, ast.Compare) and len(p.ops) == 1 and type(p.ops[0]) in OPS:
            out.append((ast.unparse(p.left), OPS[type(p.ops[0])], ast.unparse(p.comparators[0])))
    return out


def _wrong_operator(src: Source, fn: FunctionNode, wanted: ast.expr, exc: str) -> str:
    """Corrects `if percent >= 100: raise ...` when the documentation says "greater than 100", and adds the side of a
    documented range that the check forgot."""
    want = _violations_of(wanted)
    for n in ast.walk(fn):
        if not (isinstance(n, ast.If) and n.body and isinstance(n.body[0], ast.Raise) and n.body[0].exc is not None
                and exc in ast.unparse(n.body[0].exc)):
            continue
        have = [(ast.unparse(c.left), OPS[type(c.ops[0])], ast.unparse(c.comparators[0]), c) for c in _comparisons(n.test)]
        for left, op, right, node in have:
            good = next((o for l, o, r in want if (l, r) == (left, right) and o != op and o[0] == op[0]), "")
            if good:
                old = src.text(node)
                new = re.sub(rf"(?<![<>=!]){re.escape(op)}(?!=)", good, old, count=1)
                if new != old:
                    src.replace(node, new)
                    return f"the code checks {old}"
        present = {(l, o, r) for l, o, r, _ in have}
        missing = [w for w in want if w not in present]
        simple = isinstance(n.test, ast.Compare) or (isinstance(n.test, ast.BoolOp) and isinstance(n.test.op, ast.Or))
        if simple and len(want) == 2 and len(missing) == 1 and present & set(want):
            _, end = src.span(n.test)
            src.changes.append((end, end, f" or {' '.join(missing[0])}"))
            return f"the code checks only {src.text(n.test)}"
    return ""


def _type_known(src: Source, name: str) -> bool:
    import builtins
    return hasattr(builtins, name) or any(
        (isinstance(n, ast.ClassDef) and n.name == name) or
        (isinstance(n, (ast.Import, ast.ImportFrom)) and any((a.asname or a.name) == name for a in n.names)) or
        (isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == name for t in n.targets)) for n in src.tree.body)


# ---------------- resources ----------------

OPENERS = re.compile(r"^(?:open|io\.open|codecs\.open|gzip\.open|bz2\.open|lzma\.open|tarfile\.open|zipfile\.ZipFile|"
                     r"(?:urllib\.request\.)?urlopen|tempfile\.(?:NamedTemporaryFile|TemporaryFile)|[\w.]*\.open|[\w.]*connect|socket\.socket)$")
CONTEXT_CLOSES = re.compile(r"(?:^|\.)(?:open|ZipFile|urlopen|NamedTemporaryFile|TemporaryFile|socket)$")
CONSUMES = re.compile(r"(?:^|\.)(?:read(?:line|lines|all|into|_\w+)?|load|loads|fetchall|fetchone|fetchmany|list|tuple|set|dict|frozenset|sum|len|sorted|any|all|max|min|str|bytes|"
                      r"int|float|bool|join|write(?:row|rows|lines|header|str|_\w+)?|getvalue|hexdigest|digest|decode|encode|strip|split|splitlines|Counter|commit|dump|dumps|recv|"
                      r"getnames|namelist|count|rowcount|lastrowid|format|round|abs|parse)$")


def _escapes(expr: ast.AST, tainted: set[str]) -> bool:
    """True when a value that still needs the open resource leaves through this expression."""
    if isinstance(expr, ast.Name):
        return expr.id in tainted
    if isinstance(expr, ast.Call):
        if CONSUMES.search(ast.unparse(expr.func)):
            return False
        return any(_escapes(a, tainted) for a in [*expr.args, *(k.value for k in expr.keywords)]) or \
            (isinstance(expr.func, ast.Attribute) and _escapes(expr.func.value, tainted))
    if isinstance(expr, (ast.ListComp, ast.SetComp, ast.DictComp, ast.Compare, ast.JoinedStr, ast.Constant)):
        return False
    if isinstance(expr, ast.GeneratorExp):
        return bool(names_in(expr) & tainted)
    return any(_escapes(c, tainted) for c in ast.iter_child_nodes(expr))


def repair_resource(src: Source, f: Finding) -> Analysis:
    """The flagged resource, then every other one the same function opens and leaves open."""
    out = _close_one(src, f)
    fn = src.function_at(f.line)
    code = src.apply()
    for _ in range(3):
        step = Source(code)
        then = next((n for n in ast.walk(step.tree) if fn and isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == fn.name), None)
        plain = [a for a in ast.walk(then) if isinstance(a, ast.Assign) and isinstance(a.value, ast.Call) and OPENERS.match(ast.unparse(a.value.func))] if then else []
        if not plain:
            break
        _close_one(step, f.model_copy(update={"line": plain[0].lineno, "end_line": plain[0].lineno}))
        code = step.apply()
    src.changes = [(0, len(src.code), code)]
    return out


def _close_one(src: Source, f: Finding) -> Analysis:
    opened = [c for c in ast.walk(src.tree) if isinstance(c, ast.Call) and overlaps(c, f) and OPENERS.match(ast.unparse(c.func))]
    if not opened:
        raise Unsafe("the statement that opens the resource was not found on this line", ask=False)
    call = opened[0]
    stmt = src.statement(call)
    fn = src.function_at(stmt.lineno)
    if fn is None:
        raise Unsafe("the resource lives as long as the module")
    if any(isinstance(n, (ast.Yield, ast.YieldFrom)) for n in ast.walk(fn)):
        raise Unsafe("the function is a generator: when the resource may be closed depends on its caller", ask=False)
    own_with = bool(CONTEXT_CLOSES.search(ast.unparse(call.func))) and not ast.unparse(call.func).endswith("connect")
    block = src.block_of(stmt)
    pad = src.indent(stmt)
    parent = src.parents[call]
    used = names_in(fn) | {a.arg for a in fn.args.args}
    if isinstance(stmt, ast.Assign) and stmt.value is call and len(stmt.targets) == 1:
        target = stmt.targets[0]
        if not isinstance(target, ast.Name):
            raise Unsafe("the resource is stored in an object or container, which then owns it")
        name = target.id
        if sum(isinstance(n, ast.Name) and n.id == name and isinstance(n.ctx, ast.Store) for n in ast.walk(fn)) != 1:
            raise Unsafe(f"'{name}' is assigned more than once", ask=False)
        rest = block[block.index(stmt) + 1:]
        tainted = {name}
        for _ in range(3):
            for s in ast.walk(fn):
                if isinstance(s, ast.Assign) and _escapes(s.value, tainted):
                    for t in s.targets:
                        if not isinstance(t, (ast.Name, ast.Tuple)):
                            raise Unsafe("the resource is stored in an object or container, which then owns it")
                        tainted |= {x.id for x in ast.walk(t) if isinstance(x, ast.Name)}
        for n in ast.walk(fn):
            if isinstance(n, ast.Return) and n.value is not None and _escapes(n.value, tainted):
                raise Unsafe("the function returns the open resource or something that still reads from it; the caller owns it")
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr in ("append", "add", "put", "setdefault", "insert") \
                    and any(_escapes(a, tainted) for a in n.args):
                raise Unsafe("the resource is stored in an object or container, which then owns it")
        if not rest:
            raise Unsafe("the resource is opened and never used", ask=False)
        uses = [i for i, s in enumerate(rest) if names_in(s) & tainted]
        later = {n.lineno for n in ast.walk(fn) if isinstance(n, ast.Name) and n.id in tainted and n.lineno > (rest[-1].end_lineno or 0)}
        if not uses or later:
            raise Unsafe("the resource is used outside the block that opens it", ask=False)
        last = uses[-1]
        body = rest[:last + 1]
        closes = [s for s in body if isinstance(s, ast.Expr) and ast.unparse(s) == f"{name}.close()"]
        end = body[-1].end_lineno or body[-1].lineno
        if _multiline_text(src, stmt.lineno + 1, end):
            raise Unsafe("a multi-line string would change when it is indented", ask=False)
        lines = src.lines[(stmt.end_lineno or stmt.lineno):end]
        drop = {s.lineno for s in closes} if len(body) > len(closes) else set()
        moved = [("    " + l if l.strip() else l) for i, l in enumerate(lines, (stmt.end_lineno or stmt.lineno) + 1) if i not in drop]
        opener = src.text(call)
        head = f"{pad}with {opener if own_with else f'closing({opener})'} as {name}:"
        comment = src.code[src.span(stmt)[1]:src.starts[stmt.end_lineno or stmt.lineno] - 1]
        src.changes.append((src.starts[stmt.lineno - 1], src.starts[end], "\n".join([head + comment, *moved]) + "\n"))
    elif isinstance(stmt, (ast.Return, ast.Assign, ast.Expr)) and stmt.value is not call and isinstance(parent, (ast.Attribute, ast.Call)):
        if _escapes_call(stmt.value, call, src):
            raise Unsafe("the result still reads from the open resource")
        name = next(n for n in ("f", "handle", "opened_file") if n not in used) if own_with else "conn"
        if name in used:
            raise Unsafe("no free name for the resource", ask=False)
        if _multiline_text(src, stmt.lineno, stmt.end_lineno or stmt.lineno):
            raise Unsafe("a multi-line string would change when it is indented", ask=False)
        a, b = src.span(call)
        start, end_at = src.starts[stmt.lineno - 1], src.starts[stmt.end_lineno or stmt.lineno]
        text = src.code[start:a] + name + src.code[b:end_at]
        opener = src.text(call)
        src.changes.append((start, end_at, f"{pad}with {opener if own_with else f'closing({opener})'} as {name}:\n"
                            + "".join("    " + l + "\n" for l in text.rstrip("\n").split("\n"))))
    else:
        raise Unsafe("the resource is stored in an object or container, or handed to other code, which then owns it")
    if not own_with:
        _need_import(src, "contextlib", "closing")
    return Analysis("repair", "the resource is opened and not closed on every path", expected="it is closed when the block ends, also after an error",
                    existing="it stays open until the garbage collector runs",
                    explanation="The resource is opened in a with block, so it is closed on every path; the statements inside are unchanged.")


def _escapes_call(expr: ast.AST | None, call: ast.Call, src: Source) -> bool:
    """open(p).read() is finished inside the statement; map(f, open(p)) is not."""
    node: ast.AST = call
    while node is not expr:
        node = src.parents[node]
        if isinstance(node, ast.Call) and CONSUMES.search(ast.unparse(node.func)):
            return False
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp)):
            return False
        if isinstance(node, ast.stmt):
            break
    return True


def _multiline_text(src: Source, first: int, last: int) -> bool:
    return any(isinstance(n, (ast.Constant, ast.JoinedStr)) and (n.end_lineno or n.lineno) > n.lineno and first <= n.lineno <= last
               and '"""' in src.text(n) + "" or isinstance(n, (ast.Constant, ast.JoinedStr)) and (n.end_lineno or n.lineno) > n.lineno
               and first <= n.lineno <= last and "'''" in src.text(n) for n in ast.walk(src.tree))


# ---------------- mutable default ----------------

def repair_mutable_default(src: Source, f: Finding) -> Analysis:
    fn = src.function_at(f.line)
    if fn is None:
        raise Unsafe("the default was not found", ask=False)
    pos = [*fn.args.posonlyargs, *fn.args.args]
    pairs = [*zip(pos[len(pos) - len(fn.args.defaults):], fn.args.defaults), *zip(fn.args.kwonlyargs, fn.args.kw_defaults)]
    bad = [(a, d) for a, d in pairs if isinstance(d, (ast.List, ast.Dict, ast.Set)) or
           (isinstance(d, ast.Call) and ast.unparse(d) in ("list()", "dict()", "set()"))]
    if not bad or re.search(r"(?i)cache|memo", " ".join(a.arg for a, _ in bad)):
        raise Unsafe("the shared default looks like a cache" if bad else "the default was not found", ask=bool(bad))
    first = next(s for s in fn.body if not (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant)))
    lines = []
    for a, d in bad:
        lines.append(f"if {a.arg} is None:\n    {a.arg} = {src.text(d)}")
        if a.annotation and not re.search(r"None|Optional", src.text(a.annotation)):
            src.replace(a.annotation, f"{src.text(a.annotation)} | None")
        src.replace(d, "None")
    src.insert_before(first, "\n".join(lines))
    return Analysis("repair", "the default value is created once and shared by all calls", expected="every call gets its own value",
                    existing="changes made in one call are seen by the next", explanation="The default is now created inside each call.")


# ---------------- unsafe yaml ----------------

def repair_yaml(src: Source, f: Finding) -> Analysis:
    call = next((c for c in ast.walk(src.tree) if isinstance(c, ast.Call) and overlaps(c, f) and ast.unparse(c.func) in ("yaml.load", "yaml.load_all")), None)
    if call is None or not call.args:
        raise Unsafe("the yaml.load call was not found on this line", ask=False)
    loader = [ast.unparse(x) for x in [*call.args[1:], *(k.value for k in call.keywords)]]
    if any(not re.fullmatch(r"(?:yaml\.)?(?:Unsafe|Full|C)?Loader", x) for x in loader):
        raise Unsafe("the file uses its own YAML loader; plain safe_load would not know its tags", ask=False)
    if re.search(r"!!python|add_constructor|YAMLObject", src.code):
        raise Unsafe("the file relies on custom YAML tags", ask=False)
    src.replace(call, f"{src.text(call.func).replace('load', 'safe_load', 1)}({src.text(call.args[0])})")
    return Analysis("repair", "yaml.load can create any Python object from the text", expected="only plain data is created", existing="code in the text can run",
                    explanation="safe_load creates only plain data (text, numbers, lists, dicts).")


SHELL_SYNTAX = re.compile(r"[|&;<>()$`\\\"'*?\[\]#~=%!{}\n]")
# not programs but parts of cmd.exe or sh: without a shell they fail with "file not found" (Windows laptop: echo)
SHELL_BUILTINS = frozenset("""assoc break call cd chdir cls color copy date del dir echo endlocal erase exit for ftype goto if md mkdir
    mklink move path pause popd prompt pushd rd rem ren rename rmdir set setlocal shift start time title type ver verify vol
    alias bg command eval exec export fg hash jobs local read readonly return source trap ulimit umask unalias unset wait .""".split())
RUNNERS = ("subprocess.run", "subprocess.call", "subprocess.check_call", "subprocess.check_output", "subprocess.Popen")


def command_words(pieces: list[Piece], src: Source) -> list[str]:
    """The argument list of a command text, as source code: ["mysql", "-e", query]. Quotes around one argument are resolved
    the way a shell does it; anything only a shell can do (pipes, variables, wildcards) raises Unsafe."""
    words: list[list[str | ast.expr]] = [[]]
    quote, quoted = "", False                      # `quoted`: an empty '' is an argument too
    redesign = Unsafe("the command uses shell syntax (pipes, quotes, variables); it needs a redesign, not a small patch", ask=False)
    for p in pieces:
        if p.value is not None:
            if p.conversion:
                raise Unsafe("a value is formatted in a special way", ask=False)
            value = p.value
            if isinstance(value, ast.Call) and ast.unparse(value.func) in ("shlex.quote", "quote") and len(value.args) == 1 and not quote:
                value = value.args[0]              # quoting is for the shell; in a list it would become part of the value
            words[-1].append(value)
            continue
        for ch in p.text:
            if quote:
                if ch == quote:
                    quote = ""
                elif quote == '"' and ch in "$`\\!":
                    raise redesign
                else:
                    words[-1] = [*words[-1][:-1], str(words[-1][-1]) + ch] if words[-1] and isinstance(words[-1][-1], str) else [*words[-1], ch]
            elif ch in "'\"":
                quote, quoted = ch, True
            elif ch in " \t":
                if words[-1] or quoted:
                    words.append([])
                quoted = False
            elif SHELL_SYNTAX.match(ch):
                raise redesign
            else:
                words[-1] = [*words[-1][:-1], str(words[-1][-1]) + ch] if words[-1] and isinstance(words[-1][-1], str) else [*words[-1], ch]
    if quote:
        raise redesign
    if not words[-1] and not quoted:
        words.pop()
    if not words or not words[0] or not isinstance(words[0][0], str) or len(words[0]) != 1:
        raise Unsafe("the program itself comes from a variable: which programs may run?")
    if words[0][0].lower() in SHELL_BUILTINS:
        raise Unsafe(f"'{words[0][0]}' is a command of the shell itself (on Windows or Linux), so it does not run without a shell; "
                     "use the matching Python function (print, shutil, os, pathlib) instead", ask=False)

    def text(x: str | ast.expr) -> str:
        if isinstance(x, str):
            return literal(x)
        return src.text(x) if isinstance(x, (ast.JoinedStr, ast.Name)) and _is_text(src, x) else f"str({src.text(x)})"
    return [" + ".join(text(x) for x in w) if w else '""' for w in words]


def _is_text(src: Source, node: ast.expr) -> bool:
    """A value that is certainly a string: built by an f-string, or a name assigned once from a string expression."""
    if isinstance(node, ast.JoinedStr):
        return True
    fn = src.function_at(node.lineno)
    made = [a.value for a in ast.walk(fn or src.tree) if isinstance(a, ast.Assign) and any(isinstance(t, ast.Name) and t.id == getattr(node, "id", "") for t in a.targets)]
    return len(made) == 1 and isinstance(made[0], (ast.JoinedStr, ast.Constant)) and (isinstance(made[0], ast.JoinedStr) or isinstance(made[0].value, str))


def _command_text(src: Source, call: ast.Call, arg: ast.expr) -> tuple[list[Piece], ast.Assign | None]:
    """The parts of the command text, and the assignment that builds it when the call only gets a variable."""
    if not isinstance(arg, ast.Name):
        pieces = sql_pieces(arg)
        if not pieces or all(p.value is None for p in pieces):
            raise Unsafe("the command is not written as one text with values in the call", ask=False)
        return pieces, None
    fn = src.function_at(call.lineno)
    scope: ast.AST = fn or src.tree
    made = [a for a in ast.walk(scope) if isinstance(a, ast.Assign) and len(a.targets) == 1 and isinstance(a.targets[0], ast.Name) and a.targets[0].id == arg.id]
    names = [n for n in ast.walk(scope) if isinstance(n, ast.Name) and n.id == arg.id]
    if len(made) != 1 or len(names) != 2 or made[0].lineno >= call.lineno or src.function_at(made[0].lineno) is not fn:
        raise Unsafe("the command is not written as one text with values in the call", ask=False)
    pieces = sql_pieces(made[0].value)
    if not pieces or all(p.value is None for p in pieces):
        raise Unsafe("the command is not built from values here", ask=False)
    used = set().union(*(names_in(p.value) for p in pieces if p.value is not None))
    if any(isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store) and n.id in used and made[0].lineno < n.lineno <= call.lineno for n in ast.walk(scope)):
        raise Unsafe("a value changes between building the command and running it", ask=False)
    return pieces, made[0]


def _drop_unused_os(src: Source) -> None:
    """`import os` goes when the replaced call was its only use (a left-over import would be a new finding)."""
    uses = [n for n in ast.walk(src.tree) if isinstance(n, ast.Name) and n.id == "os"]
    node = next((n for n in src.tree.body if isinstance(n, ast.Import) and len(n.names) == 1 and n.names[0].name == "os" and not n.names[0].asname), None)
    if len(uses) == 1 and node is not None and len(src.tree.body) > 1 and ";" not in src.lines[node.lineno - 1] and "#" not in src.lines[node.lineno - 1]:
        src.changes.append((src.starts[node.lineno - 1], src.starts[node.end_lineno or node.lineno], ""))


def repair_command(src: Source, f: Finding) -> Analysis:
    """subprocess.run(f"ping -c 1 {host}", shell=True) -> subprocess.run(["ping", "-c", "1", str(host)]), and the same for
    os.popen(...).read() and os.system(...). Only for a plain command: when the shell is really needed, no patch is written."""
    def starts(c: ast.Call) -> bool:
        return ast.unparse(c.func) in (*RUNNERS, "os.popen", "os.system")
    call = next((c for c in ast.walk(src.tree) if isinstance(c, ast.Call) and overlaps(c, f) and starts(c)), None)
    if call is None:                                   # the finding points at the line that builds the command
        built = next((a for a in ast.walk(src.tree) if isinstance(a, ast.Assign) and overlaps(a, f) and len(a.targets) == 1 and isinstance(a.targets[0], ast.Name)), None)
        name = built.targets[0].id if built is not None and isinstance(built.targets[0], ast.Name) else ""
        call = next((c for c in ast.walk(src.tree) if isinstance(c, ast.Call) and starts(c) and c.args and isinstance(c.args[0], ast.Name)
                     and c.args[0].id == name and src.function_at(c.lineno) is src.function_at(f.line)), None) if name else None
    if call is None or not call.args:
        raise Unsafe("no subprocess call with shell=True on these lines", ask=False)
    runner = ast.unparse(call.func)
    note = ""
    if runner in RUNNERS:
        shell = next((k for k in call.keywords if k.arg == "shell"), None)
        if shell is None or not (isinstance(shell.value, ast.Constant) and shell.value.value is True):
            raise Unsafe("no subprocess call with shell=True on these lines", ask=False)
        if any(k.arg in (None, "executable") for k in call.keywords) or len(call.args) != 1:
            raise Unsafe("the call passes options that depend on the shell", ask=False)
        pieces, made = _command_text(src, call, call.args[0])
        args = f"[{', '.join(command_words(pieces, src))}]"
        keep = [src.text(k) for k in call.keywords if k is not shell]
        whole: ast.AST = call
        new = f"{src.text(call.func)}({', '.join(['{}', *keep])})"
    elif runner == "os.popen":
        read = src.parents.get(call)
        done = src.parents.get(read) if read is not None else None
        if len(call.args) != 1 or call.keywords or not (isinstance(read, ast.Attribute) and read.attr == "read" and isinstance(done, ast.Call) and not done.args):
            raise Unsafe("the output of os.popen() is not read at once with .read()", ask=False)
        pieces, made = _command_text(src, call, call.args[0])
        args = f"[{', '.join(command_words(pieces, src))}]"
        whole, new = done, "subprocess.run({}, stdout=subprocess.PIPE, text=True).stdout"
        note = " A program that is not installed now raises FileNotFoundError instead of returning an empty text."
        _need_import(src, "subprocess")
        _drop_unused_os(src)
    else:
        stmt = src.parents.get(call)
        if not isinstance(stmt, ast.Expr) or len(call.args) != 1:
            raise Unsafe("the result of os.system() is used, and its meaning differs between systems", ask=False)
        pieces, made = _command_text(src, call, call.args[0])
        args = f"[{', '.join(command_words(pieces, src))}]"
        whole, new = call, "subprocess.run({}, check=False)"
        _need_import(src, "subprocess")
        _drop_unused_os(src)
    if made is not None:
        src.replace(made.value, args)
        args = src.text(call.args[0])
    src.replace(whole, new.replace("{}", args, 1))
    words = " ".join(p.text for p in pieces if p.value is None)
    if re.search(r"(?i)(?:^|\s)(?:mysql|psql|sqlite3|sqlcmd)\s", words + " "):
        note += " The SQL text itself is still built from values: use a database driver with bound parameters for that."
    return Analysis("repair", "the command text goes through a shell, so input can add commands", expected="input is one argument of the program",
                    existing="input is part of the shell command",
                    explanation="The program and its arguments are passed as a list without a shell. A value that starts with '-' could "
                                f"still be read as an option of the program; check the allowed values if it comes from users.{note}")


EXPRESSIONS = re.compile(r"(?i)calc|formula|expression|\bexpr|evaluat|arithmetic|\bmath|\brule|condition|script|snippet|\brepl\b|execute")


def repair_eval(src: Source, f: Finding) -> Analysis:
    """eval(text) -> ast.literal_eval(text): the same result for plain data (numbers, texts, lists, dictionaries), an error
    for everything that would run code. Not when the function is meant to calculate with expressions."""
    calls = [c for c in ast.walk(src.tree) if isinstance(c, ast.Call) and overlaps(c, f) and isinstance(c.func, ast.Name) and c.func.id == "eval"]
    if len(calls) != 1 or len(calls[0].args) != 1 or calls[0].keywords:
        raise Unsafe("eval() gets its own variables, so it is used to run expressions", ask=False)
    call = calls[0]
    fn = src.function_at(call.lineno)
    about = " ".join([fn.name.replace("_", " ") if fn else "", (ast.get_docstring(fn) or "") if fn else "", ast.unparse(call.args[0]).replace("_", " "),
                      src.lines[call.lineno - 1].partition("#")[2]])
    if EXPRESSIONS.search(about):
        raise Unsafe("the code is meant to work with expressions; which operations are allowed has to be decided first")
    if pieces := sql_pieces(call.args[0]):
        if any(p.value is not None for p in pieces):
            raise Unsafe("eval() runs an expression that is put together here", ask=False)
    if any(isinstance(n, (ast.FunctionDef, ast.ClassDef, ast.Assign)) and getattr(n, "name", "") == "ast" for n in ast.walk(src.tree)):
        raise Unsafe("the name 'ast' is already used in this file", ask=False)
    src.replace(call.func, "ast.literal_eval")
    _need_import(src, "ast")
    return Analysis("repair", "text is run as Python code", expected="the text is read as data", existing="any code in the text runs with the rights of the program",
                    explanation="ast.literal_eval reads numbers, texts, lists, dictionaries, True, False and None and raises ValueError or SyntaxError for "
                                "anything else, so no code can run. If the text is JSON, json.loads is the better reader (true, false and null).")


def _drop_statement(src: Source, stmt: ast.stmt) -> None:
    """Removes one whole statement; an empty block keeps `pass`."""
    if ";" in src.lines[stmt.lineno - 1]:
        raise Unsafe("several statements share the line", ask=False)
    if len(src.block_of(stmt)) == 1:
        src.replace(stmt, "pass")
    else:
        src.changes.append((src.starts[stmt.lineno - 1], src.starts[stmt.end_lineno or stmt.lineno], ""))


def _unused_local(src: Source, stmt: ast.stmt | None) -> str:
    """The name of a local variable that is assigned here and read nowhere, "" otherwise."""
    fn = src.function_at(stmt.lineno) if stmt is not None else None
    if fn is None or not isinstance(stmt, (ast.Assign, ast.AnnAssign)) or stmt.value is None or src.statement(stmt) is not stmt:
        return ""
    targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
    if len(targets) != 1 or not isinstance(targets[0], ast.Name):
        return ""
    name = targets[0].id
    uses = [n for n in ast.walk(fn) if isinstance(n, ast.Name) and n.id == name]
    dynamic = {"locals", "vars", "exec"} & {c.func.id for c in ast.walk(fn) if isinstance(c, ast.Call) and isinstance(c.func, ast.Name)}
    outer = any(isinstance(n, (ast.Global, ast.Nonlocal)) and name in n.names for n in ast.walk(fn))
    return "" if len(uses) != 1 or dynamic or outer else name


def repair_unused_variable(src: Source, f: Finding) -> Analysis:
    """`x = 1` that nobody reads is removed; `x = work()` keeps the call."""
    stmt = next((n for n in ast.walk(src.tree) if isinstance(n, (ast.Assign, ast.AnnAssign)) and n.lineno == f.line), None)
    name = _unused_local(src, stmt)
    if not name or stmt is None or stmt.value is None:
        raise Unsafe("the variable is not a plain local variable", ask=False)
    if ON_PURPOSE.search(src.lines[stmt.lineno - 1]):
        raise Unsafe("a comment says the variable is there on purpose")
    if any(isinstance(n, (ast.Call, ast.Await, ast.Yield, ast.YieldFrom, ast.Subscript, ast.Attribute, ast.BinOp)) for n in ast.walk(stmt.value)):
        src.replace(stmt, src.text(stmt.value))        # it can have an effect or raise an error: keep it
    else:
        _drop_statement(src, stmt)
    return Analysis("repair", f"'{name}' is assigned but never used", expected="only values that are used are stored",
                    existing=f"unused variable '{name}'", explanation=f"The unused variable '{name}' is removed.")


def needs_decision(src: Source, f: Finding, fn: FunctionNode | None, cat: str) -> str:
    """Defects whose fix changes stored data: no small patch can be right, and no check can prove one."""
    if cat == "deserialize" and re.search(r"(?i)pickle|marshal|shelve|dill", "\n".join(src.lines[f.line - 1:f.end_line])):
        return ("replacing pickle needs another data format (for example JSON) on the writing side too, and data that is already "
                "stored must be converted")
    around = " ".join([fn.name if fn else "", *(a.arg for a in fn.args.args if fn)] if fn else []) + " ".join(src.lines[f.line - 1:f.end_line])
    if cat == "hash" and re.search(r"(?i)passw|passphrase|\bpwd\b", around):
        return ("a password hash needs a salted, slow algorithm (scrypt, bcrypt or argon2) and a matching check function, and passwords "
                "that are already stored must be migrated")
    return ""


# ---------------- JavaScript / TypeScript credentials ----------------

JS_SECRET = re.compile(r"""^(?P<head>(?:export\s+)?(?:const|let|var)\s+(?P<name>[A-Za-z_$][\w$]*)\s*(?::\s*string\s*)?=\s*)(?P<value>["'`][^"'`\n]+["'`])(?P<tail>\s*;?[^\n]*)$""")


def repair_js_credential(code: str, f: Finding, filename: str) -> Analysis:
    """const X = "secret" at the top of a Node file -> process.env.X, and the program stops when it is not set."""
    if re.search(r"(?:^|/)(?:tests?|__tests__|fixtures?)/|\.(?:test|spec)\.[jt]sx?$", filename.replace("\\", "/")):
        raise Unsafe("the file is a test file: the value looks like dummy data")
    lines = code.split("\n")
    m = JS_SECRET.match(lines[f.line - 1])
    if not m:
        raise Unsafe("no standard repair for this form of credential", ask=False)
    if re.search(r"\b(?:window|document|localStorage)\b", code) or not re.search(r"\brequire\(|module\.exports|from\s+[\"']node:|\bprocess\.", code):
        raise Unsafe("the file may run in a browser, where no environment variable can hold a secret")
    value = m.group("value")[1:-1]
    if why := _not_a_secret(m.group("name"), value):
        raise Unsafe(why)
    if code.count(value) > 1:
        raise Unsafe("the value appears more than once in the file", ask=False)
    var = _variable(m.group("name"))
    tail = m.group("tail") if m.group("tail").lstrip().startswith(";") else ";" + m.group("tail")
    lines[f.line - 1] = (f"{m.group('head')}process.env.{var}{tail}\n"
                         f'if (!{m.group("name")}) throw new Error("{var} is not set");')
    patched = "\n".join(lines)
    return Analysis("repair", "a credential is written in the source code", expected=f"the value comes from the environment variable {var}; the program "
                    "stops at startup without it", existing="everyone who can read the repository or its history knows the value",
                    security_impact="the credential must be treated as leaked: revoke it and issue a new one", patched=patched,
                    edits=diff_edits(code, patched), env=[var],
                    explanation=f"The value is read from the required environment variable {var}; there is no fallback. Replace the leaked credential.")


# ---------------- is the defect gone? ----------------

def defect_gone(f: Finding, before: str, after: str, language: str) -> str:
    """Checks the patched FILE for the defect itself, for findings that no tool rule and no test covers. Returns what was
    established, "" when nothing was. Looks only at the result, not at who wrote the patch."""
    from core import patchrules
    from core.verify import category
    cat = f.category if f.category not in ("", "other") else category(f)
    if cat == "secret":
        values = patchrules.secret_values(f, before)
        tree = ast.parse(after) if language == "python" else None
        if values and not any(patchrules._hidden_secret(v, after, tree) for v in values) and patchrules.new_env_names(before, after):
            return "the credential is no longer in the file and its environment variable is required"
    if cat == "resource" and language == "python":
        old, new = Source(before), Source(after)
        fn = old.function_at(f.line)
        then = next((n for n in ast.walk(new.tree) if fn and isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == fn.name), None)
        if fn is None or then is None:
            return ""
        calls = [c for c in ast.walk(then) if isinstance(c, ast.Call) and OPENERS.match(ast.unparse(c.func))]
        managed = {id(x) for w in ast.walk(then) if isinstance(w, (ast.With, ast.AsyncWith)) for i in w.items for x in ast.walk(i.context_expr)}
        plain_connect = [w for w in ast.walk(then) if isinstance(w, ast.With) for i in w.items
                         if isinstance(i.context_expr, ast.Call) and ast.unparse(i.context_expr.func).endswith("connect")]
        if calls and all(id(c) in managed for c in calls) and not plain_connect:
            return "everything the function opens is closed by a with block"
    return ""


# ---------------- analysis ----------------

REPAIRED = ("sql", "command", "eval", "divzero", "emptycrash", "sortorder", "unused", "secret", "validation", "balance", "resource")
SECURITY = {"sql": "input can read or change other data", "command": "input can run commands", "eval": "input can run code",
            "path": "input can reach other files", "deserialize": "input can run code while it is loaded", "secret": "the credential is leaked",
            "xss": "input can run script in a browser", "hash": "the hash can be broken"}
BOUNDARY_TITLE = re.compile(r"(?i)off[- ]by[- ]one|pagination|first page|\bexactly\b|excludes?|boundary|out of (?:range|bounds)|past the end|never validated|index|limit|sufficient")


def trusted_results(repo_dir: str | None, code: str, function: str) -> dict[str, object]:
    """{function: value} when an existing test of the repository (not a generated one) fixes the result for empty input."""
    if not repo_dir or not function or not Path(repo_dir).is_dir():
        return {}
    from core.testvalidity import inspect
    found: set[str] = set()
    for p in sorted(Path(repo_dir).rglob("test_*.py"))[:200]:
        text = p.read_text(encoding="utf-8", errors="ignore") if p.stat().st_size < 400_000 else ""
        if not re.search(rf"\b{re.escape(function)}\s*\(", text):
            continue
        for info in inspect(code, text, "python")[1]:
            for e in info.expectations:
                empty = [v for v in e.bound.values.values() if v in ([], "", 0, ()) and not isinstance(v, bool)]
                if e.kind == "value" and e.bound.contract.name == function and empty and e.value is not UNKNOWN:
                    found.add(repr(e.value))
    return {function: ast.literal_eval(found.pop())} if len(found) == 1 else {}


def analyze(finding: Finding, code: str, language: str, filename: str, repo_dir: str | None = None) -> Analysis:
    """Root cause and decision for one finding. Never raises."""
    from core.verify import category
    cat = finding.category if finding.category not in ("", "other") else category(finding)
    impact = SECURITY.get(cat, "")
    if finding.status not in ("confirmed", "supported"):
        return Analysis("abstain", reason=f"the finding is not proven (status {finding.status}); no patch is written for a claim that may be wrong")
    if language in ("javascript", "typescript") and cat == "secret":
        try:
            return repair_js_credential(code, finding, filename)
        except Unsafe as e:
            return Analysis("abstain" if e.ask else "model", finding.title, security_impact=impact, reason=str(e))
    if language != "python":
        return Analysis("model", finding.title, security_impact=impact, reason=f"no code-written repair for {language}")
    try:
        src = Source(code)
    except (SyntaxError, ValueError):
        return Analysis("model", finding.title, security_impact=impact, reason="the file does not parse")
    fn = src.function_at(finding.line)
    owner = src.parents.get(fn) if fn else None
    label = (f"{owner.name}.{fn.name}" if isinstance(owner, ast.ClassDef) else fn.name) if fn else ""
    found = contracts.extract(code)
    contract = next((c for c in found if fn and c.line == fn.lineno), None)
    try:
        trusted = trusted_results(repo_dir, code, fn.name if fn else "")
        if why := needs_decision(src, finding, fn, cat):
            raise Unsafe(why)
        if cat == "command":
            out = repair_command(src, finding)
        elif cat == "sql":
            out = repair_sql(src, finding, contract, repo_dir)
        elif cat in ("divzero", "emptycrash"):
            out = repair_division(src, finding, contract, trusted)
        elif cat == "sortorder":
            out = repair_sort(src, finding, contract)
        elif cat == "unused" and "import" in finding.title.lower():
            out = repair_import(src, finding, filename)
        elif cat == "unused":
            out = repair_unused_variable(src, finding)
        elif cat == "eval":
            out = repair_eval(src, finding)
        elif cat == "secret":
            out = repair_credential(src, finding, filename)
        elif cat == "resource":
            out = repair_resource(src, finding)
        elif re.search(r"(?i)mutable default", finding.title):
            out = repair_mutable_default(src, finding)
        elif "yaml" in finding.title.lower():
            out = repair_yaml(src, finding)
        elif cat in ("validation", "balance") or (cat in ("other", "offbyone") and finding.rule_id != "rules:short-slice" and BOUNDARY_TITLE.search(f"{finding.title} {finding.message}")):
            out = repair_boundary(src, finding, contract, trusted)
        else:
            return Analysis("model", finding.title, label, security_impact=impact, reason="no standard repair for this kind of defect")
        out.patched = src.apply()
        out.edits = diff_edits(code, out.patched)
        out.function = label
        out.security_impact = out.security_impact or impact
        return out
    except Unsafe as e:
        return Analysis("abstain" if e.ask else "model", finding.title, label, security_impact=impact, reason=str(e))
    except (SyntaxError, ValueError, StopIteration, KeyError, IndexError, RecursionError) as e:
        return Analysis("model", finding.title, label, security_impact=impact, reason=f"the standard repair does not fit ({type(e).__name__})")

