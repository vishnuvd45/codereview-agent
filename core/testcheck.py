"""Test validation: make AI-written tests trustworthy before and after they run.

Before running (deterministic):
  - syntax check (Python: ast), undefined names found with ruff F821 on code + tests together
  - missing standard-library imports are added automatically; other unknown names are reported
After running:
  - every failing test gets an outcome:
      source_bug    the code under test crashed or broke a documented promise
      ambiguous_spec  the documentation does not say what should happen for this input
      flaky         two runs of the same test gave different results
      invalid_test  the test itself is wrong (bad call, missing name, expects behaviour the code documents otherwise)
      environment   the sandbox cannot run the file (e.g. it needs a config file or a service)
      dependency    a library is missing
      timeout       the test ran too long
      skipped       the test did not run (an earlier test crashed the runner)
      inconclusive  an assertion failed and nothing proves who is wrong (yet)
      suspected_bug a model thinks the code is wrong; an opinion, never proof (laptop 2026-12-22: the 3B judge called
                    six wrong expectations "source bugs", e.g. a made-up MD5 value, and they were reported as confirmed)
  - assertion failures are then judged by a model against the code's names, docstrings and comments.
A failing AI-written test is never treated as proof of a bug unless its outcome is source_bug.
"""
import ast
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

from pydantic import BaseModel, Field

from core.code_utils import tool_path
from core.models import TestResult

PHASES = {"load file", "load tests", "collect tests"}
CRASH_TYPES = re.compile(r"^(ZeroDivisionError|KeyError|IndexError|TypeError|AttributeError|NameError|"
                         r"UnboundLocalError|RecursionError|OverflowError|ArithmeticException|NullPointerException|"
                         r"ArrayIndexOutOfBounds\w*|IndexOutOfBounds\w*|ClassCastException|DivisionByZeroError|"
                         r"ErrorException|NoMethodError|ZeroDivisionError|FloatDomainError|RangeError|Exception|"
                         r"SIGFPE|SIGSEGV|SIGBUS|SIGABRT|panic)\b")
BAD_CALL = re.compile(r"takes \d+ positional|missing \d+ required|unexpected keyword|got multiple values|"
                      r"is not a function|is not defined|wrong number of arguments|cannot find symbol|"
                      r"has no attribute|undefined method .* for main|Call to undefined function|no such method")
LOCATION = re.compile(r"\((?:target\.\w+|[\w]+\.java) line (\d+)\)|target\.go line (\d+)")


# ---------------- before running ----------------

def _undefined_names(code: str, tests: str) -> list[tuple[str, int]]:
    """Names the tests use that neither the tests nor the file define (ruff F821)."""
    ruff = tool_path("ruff")
    if not ruff:
        return []
    offset = code.count("\n") + 2
    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp) / "combined.py"
        p.write_text(code.rstrip("\n") + "\n\n" + tests, encoding="utf-8")
        out = subprocess.run([ruff, "check", "--select", "F821", "--output-format", "json", "--no-cache",
                              "--exit-zero", p.name], cwd=tmp, capture_output=True, text=True, encoding="utf-8")
    try:
        items = json.loads(out.stdout or "[]")
    except json.JSONDecodeError:
        return []
    names = []
    for d in items:
        row = d["location"]["row"]
        m = re.search(r"`(\w+)`", d["message"])
        if m and row > offset - 1:
            names.append((m.group(1), row - offset + 1))
    return names


def prepare_python(code: str, tests: str) -> tuple[str, list[str]]:
    """Returns (possibly fixed tests, problems that still make the tests invalid)."""
    try:
        ast.parse(tests)
    except SyntaxError as e:
        return tests, [f"syntax error in tests line {e.lineno}: {e.msg}"]
    problems, add = [], []
    for name, line in _undefined_names(code, tests):
        if name in sys.stdlib_module_names or name == "pytest":
            if name not in add:
                add.append(name)
        else:
            problems.append(f"tests line {line} uses '{name}', which is not defined in the tests or the file")
    if add:
        tests = "".join(f"import {m}\n" for m in add) + tests
    return tests, sorted(set(problems))


def needs_repair(results: list[TestResult], problems: list[str]) -> list[str]:
    errors = list(problems)
    errors += [f"{r.name}: {r.error}" for r in results if r.name in ("load tests", "collect tests")]
    errors += [f"{r.name}: {r.error}" for r in results if not r.ok and r.name not in PHASES and BAD_CALL.search(r.error)
               and not LOCATION.search(r.error)]
    return errors


# ---------------- after running ----------------

def _source_line(code: str, error: str) -> str:
    m = LOCATION.search(error)
    if not m:
        return ""
    n = int(m.group(1) or m.group(2))
    lines = code.split("\n")
    return lines[n - 1] if 0 < n <= len(lines) else ""


# Failures caused by what the sandbox does not have (no files outside the work folder, no network, empty databases).
# Seen on the laptop: FileNotFoundError for '/srv/app/avatars/...' was reported as a source bug.
ENV_ERROR = re.compile(r"^(FileNotFoundError|PermissionError|IsADirectoryError|NotADirectoryError|ConnectionError|"
                       r"ConnectionRefusedError|ConnectionResetError|TimeoutError|socket\.gaierror|gaierror|URLError|"
                       r"(?:sqlite3\.)?OperationalError: (?:no such table|unable to open database))|"
                       r"^ENOENT|^EACCES|^ECONNREFUSED|java\.io\.FileNotFoundException|no such file or directory",
                       re.I)


def classify(results: list[TestResult], code: str) -> None:
    for r in results:
        e = r.error
        if r.ok and e.startswith("skipped"):
            r.outcome, r.reason = "skipped", "the test skipped itself"
        elif r.ok:
            r.outcome, r.reason = "passed", ""
        elif r.name == "load file":
            if "environment problem" in e or re.search(r"No module named|Cannot find module|cannot load such file|"
                                                       r"package .* does not exist|cannot find module", e):
                r.outcome, r.reason = "dependency", "the file needs a library the sandbox does not have"
            elif re.search(r"SyntaxError|ParseError|error:|expected", e):
                r.outcome, r.reason = "source_bug", "the reviewed file does not compile or parse"
            else:
                r.outcome, r.reason = "environment", "the file could not be loaded in the sandbox"
        elif r.name in ("load tests", "collect tests"):
            r.outcome, r.reason = "invalid_test", "the generated tests do not load"
        elif e.startswith("Timeout"):
            r.outcome, r.reason = "timeout", "the test ran longer than its limit"
        elif e.startswith("not run"):
            r.outcome, r.reason = "skipped", "an earlier test stopped the runner"
        elif re.search(r"ModuleNotFoundError|ImportError|Cannot find module|LoadError", e) and not LOCATION.search(e):
            r.outcome, r.reason = "dependency", "a library is missing"
        elif ENV_ERROR.search(e):
            r.outcome, r.reason = "environment", "the sandbox lacks a file, database table, network or permission the code needs"
        elif LOCATION.search(e) or re.search(r"^(SIGFPE|SIGSEGV|SIGBUS|panic)", e):
            src = _source_line(code, e)
            if re.search(r"\b(raise|throw|panic\(|abort\(|die\()", src):
                r.outcome = "invalid_test"
                r.reason = "the code raised this error on purpose; the test did not expect it"
            elif BAD_CALL.search(e) and not src:
                r.outcome, r.reason = "invalid_test", "the test calls the code incorrectly"
            else:
                r.outcome, r.reason = "source_bug", "the code under test crashed"
        elif BAD_CALL.search(e):
            r.outcome, r.reason = "invalid_test", "the test calls the code incorrectly"
        elif e.startswith("AssertionError") or "got" in e or "want" in e or "expected" in e.lower():
            r.outcome, r.reason = "inconclusive", "an expectation failed; needs a judgement"
        elif CRASH_TYPES.search(e):
            r.outcome, r.reason = "inconclusive", "the test crashed outside the reviewed code"
        else:
            r.outcome, r.reason = "inconclusive", "could not tell why the test failed"


CHECK = re.compile(r"\[check: (?P<call>.+?) == .+ -> left (?P<left>.+), right (?P<right>.+)\]")
COUNT_PARAMS = re.compile(r"(?i)^(n|k|count|limit|top|top_n|topn|num|number|size|how_many|max_items|max_results)$")


# words that restrict which items a "top n" function returns ("up to limit products in stock", "the active users");
# with one of them, fewer than n items can be right, so a smaller expected count is not a contradiction
FILTERED = re.compile(r"(?i)\b(?:in stock|available|only|that|which|whose|where|with|without|except|excluding|unless|"
                      r"active|valid|matching|enabled|visible|open|unread|non[- ]\w+|not)\b")


def documented_filter(doc: str) -> bool:
    """Does the documentation say that some items are left out? (unknown documentation counts as yes)"""
    return not doc or bool(FILTERED.search(doc.strip().split("\n\n")[0]))


def _function_doc(code: str, call_src: str) -> str:
    try:
        call = ast.parse(call_src.strip(), mode="eval").body
        tree = ast.parse(code)
    except SyntaxError:
        return ""
    if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Name):
        return ""
    fn = next((n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == call.func.id), None)
    return (ast.get_docstring(fn) or "") if fn else ""


def _count_arg(code: str, call_src: str) -> int | None:
    """The value of the 'how many items' argument of a call like top(orders, n=3), using the function's default
    when the call leaves it out. None when the function has no such parameter or the value is not a literal."""
    try:
        call = ast.parse(call_src.strip(), mode="eval").body
        tree = ast.parse(code)
    except SyntaxError:
        return None
    if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Name):
        return None
    fn = next((n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
               and n.name == call.func.id), None)
    if fn is None:
        return None
    params = [a.arg for a in fn.args.args]
    defaults = dict(zip(params[len(params) - len(fn.args.defaults):], fn.args.defaults))
    name = next((p for p in params if COUNT_PARAMS.match(p)), None)
    if name is None:
        return None
    value = next((k.value for k in call.keywords if k.arg == name), None)
    if value is None and params.index(name) < len(call.args):
        value = call.args[params.index(name)]
    if value is None:
        value = defaults.get(name)
    return value.value if isinstance(value, ast.Constant) and isinstance(value.value, int) else None


def check_contracts(results: list[TestResult], code: str) -> None:
    """Marks failed list-length expectations that contradict the call's own 'n' argument as invalid tests, before
    the judge sees them. Laptop run 2026-12-09: three tests expected ['Bob'] from top_customers(orders) with n=3
    (default) while 3 customers existed, and the 3B judge called them source bugs. A function asked for n items that
    returns n (or every item when fewer exist) cannot be wrong about the COUNT; only the content can be. Fewer than n
    counts only when the documentation names no filter: "up to n products in stock" can leave fewer items, and then a
    smaller expected count may be right."""
    for r in results:
        if r.ok or r.outcome != "inconclusive":
            continue
        m = CHECK.search(r.error)
        if not m:
            continue
        try:
            left, right = ast.literal_eval(m.group("left")), ast.literal_eval(m.group("right"))
        except (ValueError, SyntaxError):
            continue
        if not (isinstance(left, (list, tuple)) and isinstance(right, (list, tuple))):
            continue
        n = _count_arg(code, m.group("call"))
        if n is None or len(left) > n or len(right) >= len(left):
            continue
        if len(left) < n and documented_filter(_function_doc(code, m.group("call"))):
            continue
        r.outcome = "invalid_test"
        r.reason = (f"the test expects {len(right)} item(s) but the call asks for n={n} and the code returned "
                    f"{len(left)}; the expected value contradicts the function's own argument")


class Verdict(BaseModel):
    name: str
    verdict: str = Field(description="source_bug or invalid_test")
    reason: str = Field(description="One sentence quoting the name, docstring or comment that decides it")


class Verdicts(BaseModel):
    verdicts: list[Verdict] = Field(default_factory=list)


def judge_prompt(filename: str, code: str, items: list[tuple[TestResult, str]], listing: str | None = None) -> str:
    """`listing`: the tested functions, for a file that is too long for one prompt."""
    from core.code_utils import numbered
    blocks = "\n\n".join(f"Test {t.name}\nError: {t.error}\n{body.strip()[:1200]}" for t, body in items)
    from core.code_utils import language_of
    from core.contracts import for_prompt
    facts = for_prompt(code, language_of(filename))
    return f"""You judge failed tests that an AI wrote for this file. Decide for each test who is wrong.

File: {filename}
{numbered(code) if listing is None else listing}

Documented facts:
{facts or "none"}

{blocks}

How to decide each test:
1. Find the function the test calls and write down what its name, docstring or comments promise.
2. "[check: ... -> left X, right Y]" in the error shows what both sides of the failed assert REALLY evaluated
   to: usually left = what the code returned, right = what the test expected. Compare both with the promise.
3. source_bug: the expected value is what the promise (or an obvious domain rule such as "a balance must not go
   negative" or "a transfer must not create money") requires, and the code returned something else.
   Example: docstring "Return the n customers who spent the most", left ['ann'] (spent 5), right ['bob']
   (spent 50) -> source_bug: the code returns the customers who spent the least.
4. invalid_test: the expected value contradicts the promise, is a guess the promise does not support, or the
   test builds its input or calls the function wrongly (wrong arguments, wrong arithmetic in the test).
- In "reason", quote the promise and name the returned and expected values.

Answer with JSON: {{"verdicts": [{{"name", "verdict", "reason"}}]}}"""


def apply_verdicts(results: list[TestResult], verdicts: Verdicts) -> None:
    by_name = {r.name: r for r in results}
    for v in verdicts.verdicts:
        r = by_name.get(v.name)
        if r and r.outcome == "inconclusive" and v.verdict in ("source_bug", "invalid_test"):
            r.outcome = "suspected_bug" if v.verdict == "source_bug" else v.verdict
            r.reason = f"judge: {v.reason}"[:300]


FAILURE_CLASS = {"dependency": "environment", "skipped": "inconclusive", "suspected_bug": "inconclusive", "": "inconclusive"}


def failure_class(outcome: str) -> str:
    """The eight classes of the reliability program: passed, source_bug, invalid_test, ambiguous_spec, environment,
    timeout, flaky, inconclusive. `dependency` and `skipped` are finer outcomes kept for the user interface."""
    return FAILURE_CLASS.get(outcome, outcome)


def outcome_counts(results: list[TestResult]) -> dict[str, int]:
    out: dict[str, int] = {}
    for r in results:
        out[r.outcome or "unknown"] = out.get(r.outcome or "unknown", 0) + 1
    return out
