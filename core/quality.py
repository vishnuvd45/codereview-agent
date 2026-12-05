"""Code Quality agent: deterministic maintainability checks, no model call.

Python (the only language radon supports):
- radon cyclomatic complexity per function/method (CC above QUALITY_MAX_CC, default 10)
- radon maintainability index for the file (MI below QUALITY_MIN_MI, default 20 = radon rank C)
- functions longer than QUALITY_MAX_FUNC_LINES (default 60)
- dead code from the AST: statements after return/raise/break/continue in the same block, and private
  module-level functions (leading underscore) that are never referenced in the file

Other languages: only the long-function check (brace-counting) runs; radon is reported as "not applicable".
Every result is a Finding with agent "Quality: <check>". Measured metrics and AST facts are "confirmed";
the unused-private-function check is "supported" (a name could still be used through getattr or an import).
"""
import ast
import os
import re

from core.models import Finding

try:  # radon is in requirements.txt, but the review must still work without it
    from radon.complexity import cc_rank, cc_visit
    from radon.metrics import mi_visit
    RADON = True
except ImportError:  # pragma: no cover - depends on the environment
    RADON = False


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        return default


def _f(check: str, line: int, end: int, sev: str, title: str, message: str, evidence: str, rule: str,
       status: str = "confirmed", cwe: str = "") -> Finding:
    return Finding(agent=f"Quality: {check}", line=line, end_line=max(line, end), severity=sev, title=title,
                   message=message, evidence=evidence, status=status, rule_id=f"quality:{rule}", cwe=cwe)


def _radon(code: str) -> list[Finding]:
    out: list[Finding] = []
    max_cc, min_mi = _int("QUALITY_MAX_CC", 10), _int("QUALITY_MIN_MI", 20)
    try:
        blocks = cc_visit(code)
    except SyntaxError:
        return out
    for b in blocks:
        if type(b).__name__ == "Class":
            continue
        if b.complexity > max_cc:
            name = f"{b.classname}.{b.name}" if getattr(b, "classname", None) else b.name
            sev = "medium" if b.complexity > 2 * max_cc else "low"
            out.append(_f("radon", b.lineno, b.lineno, sev, f"High cyclomatic complexity in {name}()",
                          f"{name}() has cyclomatic complexity {b.complexity} (rank {cc_rank(b.complexity)}); more "
                          f"than {max_cc} independent paths make it hard to test and easy to break.",
                          f"radon cc: {name} complexity {b.complexity}, rank {cc_rank(b.complexity)}", "cc"))
    try:
        mi = mi_visit(code, multi=True)
    except (SyntaxError, ZeroDivisionError):
        return out
    if mi < min_mi and code.count("\n") > 20:
        out.append(_f("radon", 1, 1, "low", "Low maintainability index",
                      f"radon maintainability index is {mi:.0f} (below {min_mi}): the file is hard to maintain; "
                      "split large functions and reduce branching.", f"radon mi: {mi:.1f}", "mi"))
    return out


TERMINAL = (ast.Return, ast.Raise, ast.Break, ast.Continue)


def _unreachable(tree: ast.AST) -> list[Finding]:
    out = []
    for node in ast.walk(tree):
        for field in ("body", "orelse", "finalbody"):
            block = getattr(node, field, None)
            if not isinstance(block, list):
                continue
            for i, stmt in enumerate(block[:-1]):
                if isinstance(stmt, TERMINAL):
                    nxt = block[i + 1]
                    end = block[-1].end_lineno or nxt.lineno
                    kind = type(stmt).__name__.lower()
                    out.append(_f("dead-code", nxt.lineno, end, "low", f"Unreachable code after {kind}",
                                  f"Line {nxt.lineno} can never run because the {kind} on line {stmt.lineno} "
                                  "always leaves this block.",
                                  f"AST: statement after {kind} (line {stmt.lineno}) in the same block",
                                  "unreachable", cwe="CWE-561"))
                    break
    return out


def _unused_private(tree: ast.Module, code: str) -> list[Finding]:
    out = []
    defs = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
            and n.name.startswith("_") and not n.name.startswith("__")]
    if not defs or re.search(r"__all__|getattr\(|globals\(\)", code):
        return out
    used = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)} | \
           {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    for d in defs:
        if d.name not in used:
            out.append(_f("dead-code", d.lineno, d.lineno, "low", f"Unused private function '{d.name}'",
                          f"'{d.name}' is private to this module and never called here, so it is probably dead code.",
                          f"AST: no reference to {d.name} in the file", "unused-private", status="supported",
                          cwe="CWE-561"))
    return out


def _long_python(tree: ast.AST) -> list[Finding]:
    limit = _int("QUALITY_MAX_FUNC_LINES", 60)
    out = []
    for n in ast.walk(tree):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
            size = (n.end_lineno or n.lineno) - n.lineno + 1
            if size > limit:
                out.append(_f("size", n.lineno, n.lineno, "low", f"Function too long: {n.name}() has {size} lines",
                              f"{n.name}() is {size} lines long (limit {limit}); split it into smaller functions.",
                              f"AST: {n.name} spans lines {n.lineno}-{n.end_lineno}", "long-function"))
    return out


BRACE_FUNC = re.compile(r"^\s*(?:(?:public|private|protected|static|async|export|final|func|function)\s+)+"
                        r"[\w<>\[\], *&:]*?(\w+)\s*\([^;]*\)\s*[^;{]*\{\s*$")


def _long_braces(code: str) -> list[Finding]:
    limit = _int("QUALITY_MAX_FUNC_LINES", 60)
    out, lines = [], code.split("\n")
    for i, line in enumerate(lines):
        m = BRACE_FUNC.match(line)
        if not m:
            continue
        depth, j = 0, i
        for j in range(i, len(lines)):
            depth += lines[j].count("{") - lines[j].count("}")
            if depth <= 0 and j > i:
                break
        size = j - i + 1
        if size > limit:
            out.append(_f("size", i + 1, i + 1, "low", f"Function too long: {m.group(1)}() has {size} lines",
                          f"{m.group(1)}() is {size} lines long (limit {limit}); split it into smaller functions.",
                          f"brace count: lines {i + 1}-{j + 1}", "long-function"))
    return out


def analyze(code: str, language: str) -> tuple[list[Finding], dict[str, str]]:
    """Returns (findings, tool status). Status per check: ran | unavailable | not applicable."""
    status: dict[str, str] = {}
    if language != "python":
        status["radon"] = "not applicable"
        status["dead-code"] = "not applicable"
        braces = language in ("javascript", "typescript", "java", "go", "c", "cpp", "php", "csharp", "kotlin", "rust")
        status["function-size"] = "ran" if braces else "not applicable"
        return (_long_braces(code) if braces else []), status
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return [], {"radon": "skipped (syntax error)", "dead-code": "skipped (syntax error)"}
    found: list[Finding] = []
    if RADON:
        found += _radon(code)
        status["radon"] = "ran"
    else:
        status["radon"] = "unavailable (pip install radon)"
    found += _unreachable(tree) + _unused_private(tree, code) + _long_python(tree)
    status["dead-code"] = "ran"
    status["function-size"] = "ran"
    found.sort(key=lambda f: f.line)
    return found, status
