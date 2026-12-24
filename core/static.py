"""Static analysis: deterministic checks that never hallucinate.

Sources (each optional, used when installed):
- ruff      Python: unused imports and variables, undefined names, bug-prone patterns, missing type hints
- bandit    Python: security issues (weak hashing, SQL built from strings, eval, shell, pickle...)
- mypy      Python: type errors in annotated code (unannotated functions are not checked, to avoid noise)
- semgrep   many languages, with the local rule file sandbox/semgrep/rules.yml (no network needed)
- go vet    Go: printf mistakes, unreachable code, copied locks, bad struct tags ... (needs only the standard library)
- tsc       TypeScript: type errors (missing third-party modules and Node globals are ignored)
- eslint    JavaScript: correctness rules only (unreachable code, NaN comparison, duplicate keys ...), no style
- rules     built-in checks for issues linters miss: connections never closed, division by an empty
            length, multi-step writes that are not atomic, amounts and balances never checked,
            inserts that allow duplicates, strings built with += in loops, secrets, SQL building

Every result is a Finding with agent "Static: <tool>" and the tool's own message as evidence (one common schema).
Tools that apply to the language but are not installed are reported as "unavailable" in the tool status,
never silently skipped or claimed as run.
The critic is not allowed to drop these, because they are facts about the code, not opinions.
"""
import ast
import json
import logging
import re
import subprocess
import tempfile
from functools import lru_cache
from pathlib import Path

from core import linters
from core.code_utils import tool_path
from core.models import Finding

log = logging.getLogger(__name__)
SEMGREP_RULES = Path(__file__).resolve().parent.parent / "sandbox" / "semgrep" / "rules.yml"
EXT = {"python": "py", "javascript": "js", "typescript": "ts", "java": "java", "go": "go", "ruby": "rb",
       "php": "php", "c": "c", "cpp": "cpp", "csharp": "cs", "rust": "rs", "kotlin": "kt", "bash": "sh", "yaml": "yml"}


TOOL_BINARIES = {"ruff": "ruff", "bandit": "bandit", "semgrep": "semgrep", "mypy": "mypy", "go vet": "go",
                 "tsc": "tsc", "eslint": "eslint", **linters.BINARIES}
# which tools apply to which language (radon lives in core/quality.py)
APPLICABLE = {"python": ["bandit", "ruff", "mypy"], "javascript": ["eslint", "semgrep"],
              "typescript": ["tsc", "semgrep"], "go": ["go vet", "semgrep"]}
INSTALL_HINT = {"ruff": "pip install ruff", "bandit": "pip install bandit", "mypy": "pip install mypy",
                "semgrep": "pip install semgrep (Linux/macOS/WSL)", "go vet": "install Go",
                "tsc": "npm install -g typescript", "eslint": "npm install -g eslint", **linters.HINTS}


@lru_cache
def tools_available() -> dict[str, bool]:
    return {t: bool(tool_path(b)) for t, b in TOOL_BINARIES.items()}


def applicable(language: str, filename: str = "") -> list[str]:
    tools = APPLICABLE.get(language)
    if tools is None:
        tools = ["semgrep"] if language in EXT and language not in ("bash", "yaml") else []
    return tools + linters.tools_for(language, filename)


def _f(tool, line, end, sev, title, message, evidence, fix="", rule_id="", cwe="") -> Finding:
    # tool rules are confirmed facts; built-in heuristic rules are strong evidence ("supported")
    status = "supported" if tool == "rules" else "confirmed"
    return Finding(agent=f"Static: {tool}", line=line, end_line=max(line, end), severity=sev, title=title,
                   message=message, evidence=evidence, fix=fix, status=status, rule_id=rule_id, cwe=cwe)


# ---------------- external tools ----------------

RUFF_SEVERITY = {"F821": "high", "F811": "medium", "F841": "low", "F401": "low", "E722": "low", "B006": "medium",
                 "B008": "medium", "B023": "medium", "B904": "low", "PERF401": "low", "PERF203": "low"}
RUFF_TITLES = {"F401": "Unused import", "F841": "Unused variable", "F821": "Undefined name",
               "E722": "Bare except hides errors", "B006": "Mutable default argument",
               "F811": "Name redefined", "B023": "Loop variable captured late"}


def _run(cmd: list[str], cwd: str, timeout: int = 60) -> str:
    cmd = [tool_path(cmd[0]) or cmd[0], *cmd[1:]]   # venv tools are found without activating the venv
    try:
        p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=timeout)
        return p.stdout
    except (subprocess.TimeoutExpired, OSError) as e:
        log.warning("%s failed: %s", cmd[0], e)
        return ""


FRAMEWORK_DEFAULT = re.compile(r"`(?:\w+\.)*(?:Depends|Security|Query|Path|Body|Header|Cookie|File|Form|UploadFile|Option|Argument|Provide|Inject)`")
NIT_LINES = 150              # one remark about the style of a longer file helps nobody and hides the real problems


def run_ruff(path: Path) -> list[Finding]:
    out = _run(["ruff", "check", "--select", "F,E9,E722,B,ANN,PERF", "--ignore", "ANN401,B905",
                "--output-format", "json", "--no-cache", "--exit-zero", path.name], str(path.parent))
    try:
        items = json.loads(out or "[]")
    except json.JSONDecodeError:
        return []
    findings, ann = [], []
    lines = path.read_text(encoding="utf-8").count("\n")
    for d in items:
        code, row = d.get("code") or "", d["location"]["row"]
        if code.startswith("ANN"):
            ann.append(row)
            continue
        if code == "B008" and FRAMEWORK_DEFAULT.search(d["message"]):
            continue                               # how FastAPI, Typer and Celery declare parameters, not a mistake
        if code in ("PERF203", "B904") and (code == "PERF203" or lines > NIT_LINES) or code.startswith("PERF") and lines > NIT_LINES:
            continue                               # try in a loop costs nothing since Python 3.11
        sev = RUFF_SEVERITY.get(code, "medium" if code.startswith("B") else "low")
        title = RUFF_TITLES.get(code, re.split(r"\.(\s|$)", d["message"])[0][:70])
        name = re.search(r"`([^`]+)`", d["message"])
        if name and code in ("F401", "F841", "F821", "F811"):
            title = f"{title} '{name.group(1).split('.')[-1]}'"
        findings.append(_f("ruff", row, d.get("end_location", {}).get("row", row), sev, title, d["message"],
                           f"ruff {code}: {d['message']}", rule_id=f"ruff:{code}"))
    if ann and lines <= NIT_LINES:  # one finding, not one per argument
        findings.append(_f("ruff", min(ann), min(ann), "low", "Missing type hints",
                           f"{len(ann)} function arguments or return values have no type hints, which makes "
                           "the code harder to check and maintain.", f"ruff ANN rules: {len(ann)} missing annotations"))
    return findings


IDENTITY_COL = re.compile(r"(?i)^(user_?name|login|e?mail|email_address|handle|slug|sku|code|account(_?(no|number|id))?|"
                          r"phone|external_id|uuid|name|nickname|title)$")
SQL_TEXT = re.compile(r"(?i)\b(select|insert|update|delete|where|values|from|set)\b")
PLACEHOLDER_VALUES = {"?", "%s", "", "password", "passwd", "pwd", "pass", "secret", "token", "password_hash",
                      "hashed_password", "new_password", "old_password", "none", "null"}


def looks_like_placeholder_secret(value: str) -> bool:
    """SQL text, column names and placeholders are not hardcoded credentials."""
    v = value.strip()
    return (v.lower() in PLACEHOLDER_VALUES or bool(SQL_TEXT.search(v)) or v.startswith((":", "$", "{", "%("))
            or bool(re.fullmatch(r"[A-Z_][A-Z0-9_]*", v)) or len(v) < 4)


def _bandit_false_positive(r: dict, tree: ast.Module | None = None) -> bool:
    if r.get("test_id") in ("B105", "B106", "B107"):
        m = re.search(r"Possible hardcoded password: '(.*)'", r.get("issue_text", ""))
        line = r.get("code", "")
        if (m and looks_like_placeholder_secret(m.group(1))) or SQL_TEXT.search(line) and re.search(r"[\"'].*\b(where|set|values)\b", line, re.I):
            return True
    return r.get("test_id") == "B608" and _only_fixed_parts(tree, r["line_number"], (r.get("line_range") or [r["line_number"]])[-1])


def _is_fixed(node: ast.AST, names: dict[str, list[ast.AST]], depth: int = 0) -> bool:
    """Whether a value inserted into SQL text can only be text from this file: a literal, a constant, a list of placeholders, an
    entry of a fixed table looked up with [] (an unknown key raises), or a number."""
    if isinstance(node, ast.Constant):
        return True
    if isinstance(node, ast.FormattedValue):
        return _is_fixed(node.value, names, depth)
    if isinstance(node, ast.JoinedStr):
        return all(_is_fixed(v, names, depth) for v in node.values)
    if isinstance(node, ast.BinOp):
        return isinstance(node.op, ast.Mult) and _is_fixed(node.left, names, depth) or _is_fixed(node.left, names, depth) and _is_fixed(node.right, names, depth)
    if isinstance(node, ast.IfExp):
        return _is_fixed(node.body, names, depth) and _is_fixed(node.orelse, names, depth)
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return all(_is_fixed(e, names, depth) for e in node.elts)
    if isinstance(node, ast.Dict):
        return all(_is_fixed(v, names, depth) for v in node.values)
    if isinstance(node, (ast.ListComp, ast.GeneratorExp)):
        return _is_fixed(node.elt, names, depth)
    if isinstance(node, ast.Subscript):
        # TABLE[key]: whatever the key is, only an entry of a constant table comes out
        return isinstance(node.value, ast.Name) and node.value.id.isupper() or _is_fixed(node.value, names, depth)
    if isinstance(node, ast.Attribute):
        return _is_fixed(node.value, names, depth)
    if isinstance(node, ast.Call):
        if isinstance(node.func, ast.Attribute) and node.func.attr == "join" and len(node.args) == 1:
            return _is_fixed(node.func.value, names, depth) and _is_fixed(node.args[0], names, depth)
        return isinstance(node.func, ast.Name) and node.func.id in ("int", "len")
    if isinstance(node, ast.Name) and depth < 5:
        return bool(names.get(node.id)) and all(_is_fixed(v, names, depth + 1) for v in names[node.id])
    return False


def _only_fixed_parts(tree: ast.Module | None, first: int, last: int) -> bool:
    """bandit B608 reports every SQL text that is put together. It is no injection when each inserted part is fixed text."""
    if tree is None:
        return False
    scope = next((n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.lineno <= first <= (n.end_lineno or n.lineno)), None)
    names: dict[str, list[ast.AST]] = {}
    unknown: set[str] = {a.arg for a in ast.walk(scope) if isinstance(a, ast.arg)} if scope else set()
    for n in [*tree.body, *(ast.walk(scope) if scope else ())]:
        if isinstance(n, ast.Assign) and all(isinstance(t, ast.Name) for t in n.targets):
            for t in n.targets:
                names.setdefault(t.id, []).append(n.value)
        elif isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name) and n.value is not None:
            names.setdefault(n.target.id, []).append(n.value)
        elif isinstance(n, ast.AugAssign) and isinstance(n.target, ast.Name):
            names.setdefault(n.target.id, []).append(n.value)
        elif isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr in ("append", "extend", "insert") and isinstance(n.func.value, ast.Name):
            names.setdefault(n.func.value.id, []).append(n.args[-1])
        elif isinstance(n, (ast.For, ast.comprehension)):
            unknown |= {t.id for t in ast.walk(n.target) if isinstance(t, ast.Name)}
        elif isinstance(n, ast.withitem) and n.optional_vars is not None:
            unknown |= {t.id for t in ast.walk(n.optional_vars) if isinstance(t, ast.Name)}
    for name in unknown:
        names.pop(name, None)
    texts = [n for n in ast.walk(tree) if isinstance(n, (ast.JoinedStr, ast.BinOp)) and first <= n.lineno <= last]
    return bool(texts) and all(_is_fixed(n, names) for n in texts)


# bandit's own sentences are written for security specialists; these say what is wrong. Rules that are not listed keep bandit's text
BANDIT_TITLES = {
    "B102": "exec() runs text as code", "B108": "Predictable temporary file path", "B110": "Error is caught and ignored (try/except/pass)",
    "B201": "Flask debug mode is on", "B301": "Untrusted data is loaded with pickle", "B306": "Insecure temporary file (mktemp)",
    "B307": "Use of eval", "B311": "random is not safe for security purposes", "B324": "Weak hash (MD5 or SHA-1)",
    "B501": "Certificate check is switched off", "B506": "Use of unsafe yaml load: the text can create any object",
    "B602": "Shell injection risk: subprocess call with shell=True", "B604": "Shell injection risk: call with shell=True",
    "B605": "Shell injection risk: the command runs in a shell", "B608": "SQL injection risk: the query is built from strings",
}


def run_bandit(path: Path) -> list[Finding]:
    out = _run(["bandit", "-q", "-f", "json", "-s", "B101,B403,B404", path.name], str(path.parent))
    try:
        items = json.loads(out or "{}").get("results", [])
    except json.JSONDecodeError:
        return []
    sev = {"HIGH": "high", "MEDIUM": "medium", "LOW": "low"}
    try:
        tree: ast.Module | None = ast.parse(path.read_text(encoding="utf-8"))
    except (SyntaxError, ValueError):
        tree = None
    return [_f("bandit", r["line_number"], (r.get("line_range") or [r["line_number"]])[-1],
               sev.get(r["issue_severity"], "medium"), BANDIT_TITLES.get(r["test_id"]) or r["issue_text"].split(".")[0][:80], r["issue_text"],
               f"bandit {r['test_id']} ({r['test_name']}), confidence {r['issue_confidence'].lower()}",
               rule_id=f"bandit:{r['test_id']}", cwe=f"CWE-{r['issue_cwe']['id']}" if r.get("issue_cwe") else "")
            for r in items if not _bandit_false_positive(r, tree)]


def run_semgrep(path: Path) -> list[Finding]:
    if not SEMGREP_RULES.exists():
        return []
    out = _run(["semgrep", "scan", "--config", str(SEMGREP_RULES), "--json", "--metrics=off",
                "--disable-version-check", "--quiet", path.name], str(path.parent), timeout=120)
    try:
        items = json.loads(out or "{}").get("results", [])
    except json.JSONDecodeError:
        return []
    sev = {"ERROR": "high", "WARNING": "medium", "INFO": "low"}
    code = path.read_text(encoding="utf-8")
    lines = code.split("\n")
    items = [r for r in items if not ("sql" in r["check_id"] and _only_constants("\n".join(lines[r["start"]["line"] - 1:r["end"]["line"]]), code))]
    return [_f("semgrep", r["start"]["line"], r["end"]["line"], sev.get(r["extra"].get("severity"), "medium"),
               r["extra"].get("metadata", {}).get("title", r["check_id"].split(".")[-1].replace("-", " ")),
               r["extra"]["message"], f"semgrep rule {r['check_id'].split('.')[-1]}",
               rule_id=f"semgrep:{r['check_id'].split('.')[-1]}") for r in items]


MYPY_LINE = re.compile(r"^target\.py:(\d+):(?:\d+:)?\s*error:\s*(.+?)(?:\s+\[([\w-]+)\])?$")
MYPY_SEVERITY = {"name-defined": "high", "attr-defined": "medium", "call-arg": "medium", "arg-type": "medium",
                 "return-value": "medium", "index": "medium", "operator": "medium", "union-attr": "medium",
                 "call-overload": "medium", "assignment": "low", "return": "medium", "misc": "low"}
MYPY_IGNORE = {"import-untyped", "import-not-found", "import", "no-redef", "var-annotated", "annotation-unchecked"}


def _cache_dir(name: str) -> str:
    from app.config import get_settings
    d = (Path(get_settings().cache_dir) / name).resolve()
    d.mkdir(parents=True, exist_ok=True)
    return str(d)


def run_mypy(path: Path) -> list[Finding]:
    out = _run(["mypy", "--ignore-missing-imports", "--follow-imports=skip", "--show-column-numbers",
                "--no-error-summary", "--no-color-output", "--hide-error-context", "--no-pretty",
                "--cache-dir", _cache_dir("mypy"), path.name], str(path.parent), timeout=120)
    findings = []
    stops = re.search(r"\babort\(", path.read_text(encoding="utf-8"))      # ends the function, which mypy cannot know without the framework
    for line in out.splitlines():
        m = MYPY_LINE.match(line.strip())
        if not m:
            continue
        row, msg, code = int(m.group(1)), m.group(2).strip(), m.group(3) or "misc"
        if code in MYPY_IGNORE or code == "union-attr" and '"None"' in msg and stops:
            continue
        findings.append(_f("mypy", row, row, MYPY_SEVERITY.get(code, "low"), f"Type error: {msg[:70]}", msg,
                           f"mypy [{code}]: {msg}", rule_id=f"mypy:{code}"))
    return findings


GOVET_LINE = re.compile(r"^\.?/?target\.go:(\d+):(?:\d+:)?\s*(.+)$")
GO_NEEDS_DEPS = re.compile(r"cannot find package|no required module|is not in std|cannot find module|missing go.sum")


def run_go_vet(path: Path) -> tuple[list[Finding], str]:
    work = path.parent
    (work / "go.mod").write_text("module cra\n\ngo 1.22\n", encoding="utf-8")
    import os
    env = {**{k: v for k, v in os.environ.items() if not k.startswith(("GITHUB_", "AWS_", "OPENAI_", "ANTHROPIC_",
                                                                         "GEMINI_", "AZURE_"))},
           "GOFLAGS": "-mod=mod", "GOPROXY": "off", "GOTOOLCHAIN": "local", "CGO_ENABLED": "0",
           "GOCACHE": _cache_dir("gocache"), "GOPATH": str(work / "gopath")}
    try:
        p = subprocess.run(["go", "vet", "./..."], cwd=str(work), capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=120, env=env)
    except (subprocess.TimeoutExpired, OSError) as e:
        return [], f"failed: {str(e)[:80]}"
    text = (p.stdout or "") + (p.stderr or "")
    if GO_NEEDS_DEPS.search(text):
        return [], "skipped (the file imports packages outside the standard library)"
    if re.search(r": undefined: \w+", text):
        return [], "skipped (the file uses names from other files of its package)"
    findings = []
    for line in text.splitlines():
        m = GOVET_LINE.match(line.strip().removeprefix("vet: "))
        if m:
            row, msg = int(m.group(1)), m.group(2).strip()
            findings.append(_f("go vet", row, row, "medium", f"go vet: {msg[:70]}", msg, f"go vet: {msg}",
                               rule_id="govet"))
    if not findings and p.returncode != 0:
        return [], f"failed: {' '.join(text.split())[:120]}"
    return findings, "ran"


TSC_LINE = re.compile(r"^target\.tsx?\((\d+),\d+\):\s*error\s+TS(\d+):\s*(.+)$")
TSC_IGNORE = {"2307", "2580", "2591", "2792", "7016", "2875", "7026"}  # missing modules / Node types: environment, not code
# what follows from a package without its types: everything it returns or calls back with has no type either
UNTYPED = {"7005", "7006", "7031", "7034", "7053", "2347", "18046", "2571"}
NODE_NAMES = re.compile(r"Cannot find name '(require|process|module|exports|__dirname|__filename|Buffer|global)'")


def run_tsc(path: Path) -> tuple[list[Finding], str]:
    out = _run(["tsc", "--noEmit", "--pretty", "false", "--skipLibCheck", "--experimentalDecorators", "--emitDecoratorMetadata", "--target", "es2022",
                "--lib", "es2022,dom,dom.iterable", *(["--jsx", "react-jsx"] if path.suffix == ".tsx" else []), path.name], str(path.parent), timeout=120)
    findings = []
    loose = bool(re.search(r"error TS(?:2307|7016|2792|2875|7026):", out))   # the types of a package are not installed
    global_errors = [l for l in out.splitlines() if re.match(r"^error TS\d+", l.strip())]
    if global_errors:  # a compiler/config problem, not a finding: never claim the tool ran cleanly
        return [], f"failed: {global_errors[0][:120]}"
    for line in out.splitlines():
        m = TSC_LINE.match(line.strip())
        if not m or m.group(2) in TSC_IGNORE or NODE_NAMES.search(m.group(3)):
            continue
        if loose and (m.group(2) in UNTYPED or m.group(2) == "2322" and "'key'" in m.group(3) or m.group(2) == "2322" and " key: " in m.group(3)
                      or m.group(2) in ("2339", "2345", "2322", "2769") and re.search(r"type '(?:\{\}|unknown)'", m.group(3))):
            continue
        row, code, msg = int(m.group(1)), m.group(2), m.group(3).strip()
        findings.append(_f("tsc", row, row, "medium", f"Type error: {msg[:70]}", msg, f"tsc TS{code}: {msg}",
                           rule_id=f"tsc:TS{code}"))
    return findings, "ran"


ESLINT_RULES = {"no-unreachable": "medium", "use-isnan": "medium", "no-dupe-keys": "medium", "no-dupe-args": "medium",
                "no-self-compare": "medium", "no-unsafe-finally": "medium", "valid-typeof": "medium",
                "no-unsafe-negation": "medium", "no-dupe-else-if": "medium", "no-cond-assign": "medium",
                "no-constant-binary-expression": "medium", "no-fallthrough": "low", "no-self-assign": "low",
                "no-unused-vars": "low", "no-loss-of-precision": "medium", "for-direction": "medium",
                "getter-return": "medium", "no-compare-neg-zero": "medium", "no-sparse-arrays": "low"}


def run_eslint(path: Path, code: str) -> tuple[list[Finding], str]:
    module = bool(re.search(r"(?m)^\s*(import|export)\b", code))
    rules = {r: "error" for r in ESLINT_RULES}
    rules["no-unused-vars"] = ["error", {"vars": "local", "args": "none"}]
    out = _run(["eslint", "--no-config-lookup", "--format", "json", "--no-warn-ignored",
                "--parser-options", f"sourceType:{'module' if module else 'script'}",
                "--parser-options", "ecmaVersion:latest", "--rule", json.dumps(rules), path.name],
               str(path.parent), timeout=120)
    try:
        items = json.loads(out)
    except json.JSONDecodeError:
        return [], "failed: eslint gave no JSON output"
    findings, lines = [], code.split("\n")
    if any(m.get("fatal") for f in items for m in f.get("messages", [])):
        return [], "skipped (eslint could not parse the file)"
    for file in items:
        for m in file.get("messages", []):
            rule = m.get("ruleId")
            if not rule or rule not in ESLINT_RULES:
                continue  # parse errors (ruleId null) are not reported as findings
            row = m.get("line", 1)
            src_line = lines[row - 1] if 0 < row <= len(lines) else ""
            if rule == "no-unused-vars" and src_line[:1].strip():
                continue  # a top-level declaration in a pasted file is usually exported or used elsewhere
            findings.append(_f("eslint", row, m.get("endLine", row) or row, ESLINT_RULES[rule],
                               f"{m['message'].rstrip('.')[:70]}", m["message"], f"eslint {rule}: {m['message']}",
                               rule_id=f"eslint:{rule}"))
    return findings, "ran"


# ---------------- built-in rules ----------------

SECRET = re.compile(r"""(?i)\b\w*(api[_-]?key|secret|token|passw(?:or)?d|pwd|credential)\w*\s*[:=]\s*["']([^"'\s]{6,})["']""")
WEAK_HASH = re.compile(r"""(?i)(hashlib\.(md5|sha1)\b|createHash\(\s*["'](md5|sha1)|getInstance\(\s*"(MD5|SHA-?1)"|\bmd5\(|\bsha1\()""")
SQL_KW = re.compile(r"""(?i)["'`][^"'`]*\b(select\s.+\bfrom|insert\s+into|update\s+\w+\s+set|delete\s+from)\b""")
SQL_INTERP = re.compile(r"""\bf"[^"\n]*\{|\bf'[^'\n]*\{|["'`]\s*\+\s*\w|\w\s*\+\s*["'`]|%\s*\(?\w|\.format\(|\$\{""")
SHELL = re.compile(r"""shell\s*=\s*True|os\.system\(|child_process|\bexecSync\(|Runtime\.getRuntime\(\)\.exec|\bsystem\(|\bpassthru\(|\bshell_exec\(""")
EVAL = re.compile(r"""(?<![\w.])eval\(""")
LOOP = re.compile(r"""^\s*(for|while)\b|\bforEach\(""")
EMPTY_STR = re.compile(r"""^\s*(?:let |var |const |String |std::string |\$)?(\w+)\s*(?::\s*\w+)?\s*=\s*(?:""|'')\s*;?\s*$""")
DIV_LEN = re.compile(r"""/\s*(?:len\((\w+)\)|(\w+)\.length\b|(\w+)\.size\(\)|count\(\$?(\w+)\))""")
MONEY = re.compile(r"(?i)^(amount|price|qty|quantity|payment|deposit|withdrawal|fee|cost)$")
STOCK_SUB = re.compile(r"(?i)\b(balance|stock|inventory|credits?|quantity)\s*(?:-=|=\s*\1\s*-|\s-\s*[?%:$\w])")


def _in_string(line: str, pos: int) -> bool:
    """True when position `pos` is inside a quoted literal (e.g. a regex or message that mentions os.system)."""
    head = line[:pos]
    return head.count('"') % 2 == 1 or head.count("'") % 2 == 1 or head.count("`") % 2 == 1


def _code_match(rx: re.Pattern, line: str) -> re.Match | None:
    m = rx.search(line)
    return m if m and not _in_string(line, m.start()) else None


PLAIN_LITERAL = r"""(?<![\w"'])[rRuU]?(?:"[^"\\\n]*"|'[^'\\\n]*')"""
FIXED_SQL_CALL = re.compile(rf"""(?:\.(?:execute|executemany|query|raw|read_sql\w*|fetch\w*)\(|^)\s*((?:{PLAIN_LITERAL}\s*)+),\s*(?P<params>[(\[])""")


def _sql_text_is_fixed(line: str) -> bool:
    """cur.execute("... WHERE name LIKE ?", (f"%{text}%",)): the SQL text is a plain literal, passed to a query method and
    followed by a parameter list, so the value built behind it is bound. Anything else is not fixed: f-strings, +, %,
    .format, `${}` and formatting functions such as fmt.Sprintf("... '%s'", name)."""
    m = FIXED_SQL_CALL.search(line)
    if not m or not SQL_KW.search(m.group(1)) or re.search(r"\$\{|\$\w|['\"]%[sdvq]['\"]|%[dvq]", m.group(1)[1:-1]):
        return False
    return not SQL_KW.search(line[:m.start(1)] + line[m.end(1):])


FORMATS = re.compile(r"(?i)s?printf|format")
SQL_MARK = re.compile(r"%s|%\(\w+\)s|%%")
INSERTED = re.compile(r"\$\{([^{}]*)\}|(?<![$\w])\{([^{}]*)\}")


def _only_constants(text: str, code: str) -> bool:
    """SQL text whose inserted parts are constants of this file (`${ORDER_COLUMNS}`) or lists of placeholders ("$1, $2")."""
    literals = [x for x in re.findall(r"`[^`]*`", text) if SQL_KW.search(x.replace("\n", " "))]
    parts = [(a or b).strip() for a, b in INSERTED.findall("\n".join(literals) or text)]       # the text itself, not the bound values behind it
    if not parts or re.search(r"[\"'`]\s*\+|\+\s*[\"'`]", text):
        return False

    def fixed(part: str) -> bool:
        if re.fullmatch(r"[A-Z][A-Z0-9_]*", part):
            return bool(re.search(rf"(?s)\bimport\b[^;=]*\b{part}\b[^;=]*\bfrom\b|\b{part}\b\s*(?::[^=\n]+)?=\s*[(\[]?\s*(?:[rbuf]?[\"'`]|Object\.freeze)", code))
        listed = re.match(r"(\w+)\.join\(", part)
        return bool(listed and re.search(rf"\b{listed.group(1)}\b(?:\.push\(|\s*=)[^;]{{0,200}}\$\$\{{", code))
    return all(fixed(p) for p in parts)


def _rules_any_language(lines: list[str], language: str) -> list[Finding]:
    out = []
    whole = "\n".join(lines)
    for i, line in enumerate(lines, start=1):
        s = line.strip()
        if s.startswith(("#", "//", "*", "/*")):
            continue
        m = SECRET.search(line)
        inside_string = m and line[:m.start()].count('"') % 2 == 1 or m and line[:m.start()].count("'") % 2 == 1
        if (m and not inside_string and not looks_like_placeholder_secret(m.group(2))
                and not re.search(r"(?i)example|changeme|your[_-]|xxx|<.*>|\{\{", m.group(2))):
            out.append(_f("rules", i, i, "high", "Hardcoded secret",
                          "A secret is written in the source code. Anyone with access to the repo can read it, "
                          "and it stays in git history.", f"line {i} assigns a literal to '{m.group(1)}'"))
        if _code_match(WEAK_HASH, line) and not re.search(r"usedforsecurity\s*=\s*False", line):
            out.append(_f("rules", i, i, "high", "Weak hash (MD5/SHA-1)",
                          "MD5 and SHA-1 are broken for security use. For passwords use bcrypt, scrypt or argon2.",
                          f"line {i}: {s[:90]}"))
        if SQL_KW.search(line) and SQL_INTERP.search(line if FORMATS.search(line) else SQL_MARK.sub("?", line)) and not _sql_text_is_fixed(line) \
                and not _only_constants(line, whole):
            out.append(_f("rules", i, i, "high", "SQL built from string values",
                          "The SQL text is built by inserting values into the string, which allows SQL injection. "
                          "Use parameterized queries.", f"line {i}: {s[:90]}"))
        if _code_match(SHELL, line):
            out.append(_f("rules", i, i, "high", "Shell command execution",
                          "Running shell commands with values from the program can allow command injection.",
                          f"line {i}: {s[:90]}"))
        if _code_match(EVAL, line) and language in ("python", "javascript", "typescript", "php", "ruby"):
            out.append(_f("rules", i, i, "high", "Use of eval",
                          "eval runs arbitrary code. If any part of the input is untrusted, this is remote code execution.",
                          f"line {i}: {s[:90]}"))
    # strings built with += inside a loop
    empties = {}
    for i, line in enumerate(lines, start=1):
        m = EMPTY_STR.match(line)
        if m:
            empties[m.group(1)] = i
    for i, line in enumerate(lines, start=1):
        m = re.match(r"^\s*\$?(\w+)\s*\+=", line)
        if not (m and m.group(1) in empties and empties[m.group(1)] < i):
            continue
        window = lines[max(0, i - 8):i - 1]
        if any(LOOP.search(w) for w in window):
            out.append(_f("rules", i, i, "low", "String built with += in a loop",
                          f"'{m.group(1)}' is rebuilt on every iteration, which is slow (quadratic) for large loops. "
                          "Collect parts in a list and join them, or use a string builder.",
                          f"line {i} appends to '{m.group(1)}' inside a loop"))
    return out


def _guarded(body: str, var: str) -> bool:
    v = re.escape(var)
    return bool(re.search(rf"if\s+(not\s+)?{v}\b|len\({v}\)\s*(==|<=|<|>|!=)|{v}\.length\s*(===?|<|>|!==?)|"
                          rf"{v}\.(isEmpty|empty)\(|if\s*\(\s*!?\s*{v}\b|count\(\$?{v}\)\s*(==|<|>)|\bif\s+{v}\b", body))


def _rules_python(code: str, lines: list[str]) -> list[Finding]:
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return []
    out = []
    funcs = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]

    def body_of(fn) -> str:
        return "\n".join(lines[fn.lineno - 1:fn.end_lineno])

    # connection factories: functions that return something opened with connect()/open()
    factories = set()
    for fn in funcs:
        b = body_of(fn)
        m = re.search(r"(\w+)\s*=\s*\w*\.?(connect|open)\(", b)
        if m and re.search(rf"return\s+{m.group(1)}\b", b):
            factories.add(fn.name)
    opener = re.compile(r"(\w+)\s*=\s*(?:\w+\.)?(?:connect|open|" + "|".join(map(re.escape, factories or {"__none__"})) + r")\(")
    leaks = []
    for fn in funcs:
        if fn.name in factories:
            continue
        b = body_of(fn)
        for m in opener.finditer(b):
            var = m.group(1)
            if not re.search(rf"\b{var}\.close\(\)|with\s+[^\n]*\b{var}\b|closing\({var}\)|return\s+{var}\b", b):
                line_no = fn.lineno + b[:m.start()].count("\n")
                leaks.append((fn.name, line_no))
    if leaks:
        names = ", ".join(n for n, _ in leaks)
        files = all(re.search(r"=\s*open\(", lines[at - 1]) for _, at in leaks)
        out.append(_f("rules", leaks[0][1], leaks[0][1], "medium", "File is never closed" if files else "Connections are never closed",
                      f"A {'file' if files else 'connection or file'} is opened and never closed in {len(leaks)} function(s): {names}. "
                      f"This leaks resources{'' if files else ' and can lock the database'}. Use 'with' or close it in 'finally'.",
                      f"no close() or 'with' for the opened resource in: {names}"))

    for fn in funcs:
        b = body_of(fn)
        params = [a.arg for a in fn.args.args]
        # division by len(x) with no empty check
        for m in DIV_LEN.finditer(b):
            var = next(g for g in m.groups() if g)
            if not _guarded(b, var):
                ln = fn.lineno + b[:m.start()].count("\n")
                out.append(_f("rules", ln, ln, "medium", "Division by zero on empty input",
                              f"'{fn.name}' divides by the length of '{var}' without checking that it is empty.",
                              f"line {ln} divides by len({var}); no empty check in {fn.name}()"))
        # money-like arguments that are never validated
        for p in params:
            changes_state = re.search(rf"execute\([^)]*\b{p}\b|[-+*]=\s*{p}\b|\b(balance|stock|total)\b", b, re.S)
            if MONEY.match(p) and changes_state and re.search(rf"\b{p}\b", b.split("\n", 1)[-1]):
                checked = re.search(rf"\b{p}\s*(<=?|>=?|==)|(<=?|>=?)\s*{p}\b|if\s+not\s+{p}\b|isinstance\({p}", b)
                if not checked:
                    out.append(_f("rules", fn.lineno, fn.lineno, "medium", f"'{p}' is never validated",
                                  f"'{fn.name}' uses '{p}' without checking it is positive, so zero or negative "
                                  "values are accepted (for example a negative transfer moves money the wrong way).",
                                  f"no comparison on '{p}' anywhere in {fn.name}()"))
        # subtracting from a balance/stock with no check that it is enough
        sub = STOCK_SUB.search(b)
        if sub:
            name = sub.group(1).lower()
            if not re.search(rf"(?i)\b{name}\b[^\n]*(<|>|<=|>=)|(<|>|<=|>=)[^\n]*\b{name}\b|insufficient|not enough|\b(?:min|max)\([^\n]*\b{name}\b", b):
                ln = fn.lineno + b[:sub.start()].count("\n")
                out.append(_f("rules", ln, ln, "medium", f"No check that the {name} is sufficient",
                              f"'{fn.name}' subtracts from the {name} without checking it covers the amount, "
                              f"so the {name} can go negative.",
                              f"line {ln} reduces {name}; no comparison on {name} in {fn.name}()"))
        # several writes without one transaction
        writes = re.findall(r"(?i)execute\([^)]*?\b(insert|update|delete)\b", b, re.S)
        commits = len(re.findall(r"\.commit\(\)", b))
        if len(writes) >= 2 and (commits >= 2 or "rollback" not in b) and "with " not in b and "BEGIN" not in b.upper():
            out.append(_f("rules", fn.lineno, fn.end_lineno or fn.lineno, "medium", "Multi-step update is not atomic",
                          f"'{fn.name}' runs {len(writes)} separate writes"
                          f"{' with a commit in between' if commits >= 2 else ''} and no rollback. If a later step "
                          "fails, the earlier change is kept and the data becomes inconsistent.",
                          f"{len(writes)} writes, {commits} commits, no transaction/rollback in {fn.name}()"))

    # lookup columns (WHERE col = ?) that are inserted but have no UNIQUE constraint
    for t in re.finditer(r"(?is)create\s+table\s+(?:if\s+not\s+exists\s+)?(\w+)\s*\((.*?)\)\s*[\"']", code):
        table, cols = t.group(1), t.group(2)
        unique_cols = set()
        for col_def in re.split(r",(?![^()]*\))", cols):
            cd = col_def.strip()
            m = re.match(r"(\w+)\s+\w+.*\b(unique|primary\s+key)\b", cd, re.I)
            if m:
                unique_cols.add(m.group(1).lower())
            mu = re.match(r"(?i)(?:constraint\s+\w+\s+)?(?:unique|primary\s+key)\s*\(([^)]*)\)", cd)
            if mu:
                unique_cols |= {c.strip().lower() for c in mu.group(1).split(",")}
        lookups = {c.lower() for c in re.findall(rf"(?is)from\s+{table}\b[^\"']*?where\s+(\w+)\s*=", code)}
        lookups |= {c.lower() for c in re.findall(rf"(?is)update\s+{table}\b[^\"']*?where\s+(\w+)\s*=", code)}
        for col in sorted(lookups - unique_cols):
            if not IDENTITY_COL.search(col) or not re.search(rf"(?i)\b{col}\b\s+\w+", cols):
                continue
            ln = code[:t.start()].count("\n") + 1
            out.append(_f("rules", ln, ln, "medium", f"No UNIQUE constraint on '{table}.{col}'",
                          f"Rows are looked up by '{col}' (WHERE {col} = ...), but the column has no UNIQUE constraint. "
                          f"Two rows with the same {col} can exist, so lookups and updates can hit the wrong or several "
                          "rows. A check in code is not enough under concurrent requests; add UNIQUE in the schema.",
                          f"CREATE TABLE {table} declares no UNIQUE/PRIMARY KEY on '{col}'; queries filter by it"))

    # quadratic work: nested loops over collections, or list membership / list.count inside a loop
    for fn in funcs:
        for loop in [n for n in ast.walk(fn) if isinstance(n, (ast.For, ast.While))]:
            inner = [n for n in ast.walk(loop) if n is not loop and isinstance(n, (ast.For, ast.comprehension))]
            outer_iter = getattr(loop, "iter", None)
            mine = {t.id for t in ast.walk(loop.target) if isinstance(t, ast.Name)} if isinstance(loop, ast.For) else set()
            for n in inner:
                it = n.iter
                if mine & {x.id for x in ast.walk(it) if isinstance(x, ast.Name)}:
                    continue                       # the parts of one item (the cells of a row): each is visited once
                if not _compares(n, loop, mine):
                    continue                       # two loops alone are often what the task needs (each status for each batch)
                if (isinstance(outer_iter, (ast.Name, ast.Attribute, ast.Call)) and isinstance(it, (ast.Name, ast.Attribute, ast.Call))
                        and not (isinstance(it, ast.Call) and getattr(it.func, "id", "") == "range" and it.args
                                 and isinstance(it.args[-1], ast.Constant))):
                    out.append(_f("rules", loop.lineno, n.lineno if hasattr(n, "lineno") else loop.lineno, "low",
                                  "Quadratic time: nested loops over collections",
                                  f"'{fn.name}' loops over a collection inside another loop, which is O(n²). For large "
                                  "inputs use a set or dict lookup, or sort once.",
                                  f"nested loop at lines {loop.lineno} and {getattr(n, 'lineno', loop.lineno)} in {fn.name}()"))
                    break
            for n in ast.walk(loop):
                if isinstance(n, ast.Compare) and any(isinstance(op, (ast.In, ast.NotIn)) for op in n.ops):
                    target = n.comparators[0]
                    if isinstance(target, ast.Name) and re.search(rf"\b{target.id}\s*=\s*\[", body_of(fn)):
                        out.append(_f("rules", n.lineno, n.lineno, "low", "Quadratic time: list membership in a loop",
                                      f"'{target.id}' is a list, so '{ast.unparse(n)[:40]}' scans it on every iteration "
                                      "(O(n²) overall). Use a set for membership checks.",
                                      f"line {n.lineno}: membership test on list '{target.id}' inside a loop in {fn.name}()"))
                        break
                if (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr in ("count", "index", "remove")
                        and isinstance(n.func.value, ast.Name) and re.search(rf"\b{n.func.value.id}\s*=\s*\[|{n.func.value.id}\s*:\s*list", body_of(fn))):
                    out.append(_f("rules", n.lineno, n.lineno, "low", f"Quadratic time: list.{n.func.attr}() in a loop",
                                  f"list.{n.func.attr}() scans the whole list and runs on every iteration (O(n²)).",
                                  f"line {n.lineno}: {n.func.value.id}.{n.func.attr}() inside a loop in {fn.name}()"))
                    break

    # INSERT into a table that has no UNIQUE key, with no existence check first
    for t in re.finditer(r"(?is)create\s+table\s+(?:if\s+not\s+exists\s+)?(\w+)\s*\((.*?)\)\s*[\"']", code):
        table, cols = t.group(1), t.group(2)
        if re.search(r"(?i)unique|primary\s+key", cols):
            continue
        for fn in funcs:
            b = body_of(fn)
            ins = re.search(rf"(?i)insert\s+into\s+{table}\b", b)
            if ins and not re.search(rf"(?i)select[^\n]*from\s+{table}\b|exists", b):
                ln = fn.lineno + b[:ins.start()].count("\n")
                out.append(_f("rules", ln, ln, "medium", "Duplicate records possible",
                              f"'{fn.name}' inserts into '{table}' without checking for an existing row, and the "
                              f"table has no UNIQUE or PRIMARY KEY, so duplicates (for example the same username) "
                              "can be created.", f"table '{table}' has no UNIQUE key; no SELECT before INSERT in {fn.name}()"))
    out += _sort_direction(funcs, lines)
    out += _short_slice(funcs, lines)
    out += _documented_limits(funcs)
    return out


def _compares(inner: ast.AST, outer: ast.AST, mine: set[str]) -> bool:
    """Whether nested loops search: the same collection twice, or an item of one compared with an item of the other."""
    if isinstance(outer, ast.For) and ast.dump(outer.iter) == ast.dump(inner.iter):
        return True
    theirs = {t.id for t in ast.walk(inner.target) if isinstance(t, ast.Name)}
    for c in ast.walk(outer):
        if isinstance(c, ast.Compare):
            used = {x.id for x in ast.walk(c) if isinstance(x, ast.Name)}
            if used & mine and used & theirs:
                return True
    return False


COUNT_PARAM = re.compile(r"(?i)^(?:n|k|size|count|limit|length|num|page_?size|per_page|chunk_?size|batch_?size|window|width)$")


def _short_slice(funcs: list, lines: list[str]) -> list[Finding]:
    """items[start:start + size - 1]: the end of a Python slice is already exclusive, so this returns size - 1 items.
    Laptop runs 2026-12-22: page() lost the last item of every page, and only luck decided whether a model saw it."""
    out = []
    for fn in funcs:
        params = {a.arg for a in [*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs]}
        for n in ast.walk(fn):
            if not (isinstance(n, ast.Subscript) and isinstance(n.slice, ast.Slice) and n.slice.lower is not None and n.slice.step is None):
                continue
            hi = n.slice.upper
            if not (isinstance(hi, ast.BinOp) and isinstance(hi.op, ast.Sub) and isinstance(hi.right, ast.Constant) and hi.right.value == 1
                    and isinstance(hi.left, ast.BinOp) and isinstance(hi.left.op, ast.Add)):
                continue
            a, b, low = hi.left.left, hi.left.right, ast.dump(n.slice.lower)
            count = b if ast.dump(a) == low else a if ast.dump(b) == low else None
            if not (isinstance(count, ast.Name) and count.id in params and COUNT_PARAM.match(count.id)):
                continue
            fix = ""
            if hi.lineno == hi.end_lineno == n.lineno:
                src = lines[hi.lineno - 1].encode()
                fix = (src[:hi.left.end_col_offset] + src[hi.end_col_offset:]).decode()
            out.append(_f("rules", n.lineno, n.lineno, "medium", "Off-by-one: the slice drops the last item",
                          f"'{fn.name}' cuts {ast.unparse(n)}. The end of a slice is not included, so it returns {count.id} - 1 items "
                          f"instead of {count.id}.", f"line {n.lineno}: slice end is start + {count.id} - 1", fix=fix,
                          rule_id="rules:short-slice"))
    return out


def _documented_limits(funcs: list) -> list[Finding]:
    """The docstring says "amount must be positive", but no line of the function looks at the lower limit of amount."""
    out = []
    for fn in funcs:
        doc = ast.get_docstring(fn) or ""
        for a in [*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs]:
            m = re.search(rf"(?i)\b{re.escape(a.arg)}`?\s+(?:must|has to|needs to)\s+be\s+(positive|non-?negative|greater than (?:0|zero)|at least (?:0|zero))\b", doc)
            if not m or _looks_at_limit(fn, a.arg):
                continue
            out.append(_f("rules", fn.lineno, fn.lineno, "medium", f"'{a.arg}' must be positive but is never checked",
                          f"The documentation of '{fn.name}' says {a.arg} must be {m.group(1).lower()}, but a negative value is accepted.",
                          f"docstring: \"{m.group(0)}\"; no comparison of {a.arg} with 0 in {fn.name}()", rule_id="rules:documented-limit"))
    return out


def _looks_at_limit(fn, name: str) -> bool:
    """True when the function compares `name` with a number, changes it, or hands it to a function that may check it."""
    def has(node) -> bool:
        return any(isinstance(x, ast.Name) and x.id == name for x in ast.walk(node))
    for n in ast.walk(fn):
        if isinstance(n, ast.Compare) and has(n) and any(isinstance(x, (ast.Constant, ast.UnaryOp)) for x in [n.left, *n.comparators]):
            return True
        if isinstance(n, ast.Call) and any(has(x) for x in [*n.args, *(k.value for k in n.keywords)]) and not (
                isinstance(n.func, ast.Attribute) and n.func.attr in ("execute", "append", "format", "info", "debug", "warning")
                or isinstance(n.func, ast.Name) and n.func.id in ("print", "str", "repr", "round", "float", "int", "Decimal")):
            return True
        if isinstance(n, (ast.Assign, ast.AugAssign, ast.AnnAssign)) and any(
                isinstance(t, ast.Name) and t.id == name for t in (n.targets if isinstance(n, ast.Assign) else [n.target])):
            return True
        if isinstance(n, ast.UnaryOp) and isinstance(n.op, ast.Not) and has(n.operand):
            return True
    return False


WANTS_LARGEST = re.compile(r"(?i)\b(most|largest|biggest|highest|greatest|top|best|maximum|max|richest|longest|newest|latest)\b")
WANTS_SMALLEST = re.compile(r"(?i)\b(least|smallest|lowest|fewest|minimum|min|cheapest|shortest|oldest|earliest|worst)\b")


# words that put the other end first, by "wants the largest"
OPPOSITE_ORDER = {True: r"(?i)\bascending\b|\b(?:smallest|lowest|least|fewest|oldest|earliest|cheapest|shortest|worst)\b[^.;,]{0,30}\bfirst\b",
                  False: r"(?i)\bdescending\b|\b(?:largest|highest|most|biggest|newest|latest|longest|best)\b[^.;,]{0,30}\bfirst\b"}


def sort_direction(code: str) -> list[Finding]:
    """The sort-direction rule alone (fast: no external tool)."""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return []
    funcs = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
    return _sort_direction(funcs, code.split("\n"))


def _sort_direction(funcs: list, lines: list[str]) -> list[Finding]:
    """A function that promises the largest items (name or docstring: 'top', 'most', 'highest') but sorts ascending
    and keeps the first n, or the reverse. Laptop run 2026-12-09: no agent saw that top_customers() returns the
    customers who spent the LEAST (sorted(...) without reverse=True, then [:n])."""
    out = []
    for fn in funcs:
        doc = ast.get_docstring(fn) or ""
        promise = f"{fn.name.replace('_', ' ')} {doc.split(chr(10))[0]}"
        want_large = bool(WANTS_LARGEST.search(promise))
        want_small = bool(WANTS_SMALLEST.search(promise))
        if want_large == want_small:
            continue                                   # no promise, or both words: nothing to compare against
        if re.search(OPPOSITE_ORDER[want_large], f"{promise} {doc}"):
            continue                                   # "the highest bids, smallest first": the promise is not clear
        for call in ast.walk(fn):
            if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id == "sorted"):
                continue
            rev = next((k.value for k in call.keywords if k.arg == "reverse"), None)
            if rev is not None and not isinstance(rev, ast.Constant):
                continue                               # reverse=some_flag: decided at run time
            descending = bool(rev.value) if rev is not None else False
            key = next((k.value for k in call.keywords if k.arg == "key"), None)
            if key is not None and any(isinstance(n, ast.UnaryOp) and isinstance(n.op, ast.USub) for n in ast.walk(key)):
                descending = not descending            # key=lambda x: -x[1] flips the order
            body = "\n".join(lines[fn.lineno - 1:fn.end_lineno])
            if re.search(r"\[::-1\]|reversed\(|\[-\w+:\]|\.reverse\(\)", body):
                continue                               # the order is flipped later, or the end of the list is taken
            if not re.search(r"\[:\s*\w+\s*\]|\[0\]|\bnext\(", body):
                continue                               # the result is not cut to the first items
            if want_large and descending or want_small and not descending:
                continue
            ln = call.lineno
            fix = ""
            if call.end_lineno == ln and rev is None:
                src = lines[ln - 1]
                end = call.end_col_offset - 1          # the closing parenthesis of sorted(...)
                if 0 <= end < len(src) and src[end] == ")":
                    fix = src[:end] + ", reverse=True" + src[end:]
            order, wanted = ("ascending", "largest") if want_large else ("descending", "smallest")
            out.append(_f("rules", ln, ln, "medium", "Sort order is the opposite of what the function promises",
                          f"'{fn.name}' promises the {wanted} items ({promise.strip()[:80]!r}) but sorts {order} "
                          f"and keeps the first ones, so it returns the {'smallest' if want_large else 'largest'}.",
                          f"line {ln} sorts {order} (reverse={'True' if descending else 'not set'}); "
                          f"{fn.name}() then takes the first items", fix=fix, rule_id="rules:sort-direction"))
            break
    return out


def _rules_c_like(lines: list[str]) -> list[Finding]:
    out = []
    for i, line in enumerate(lines, start=1):
        if re.search(r"\b(strcpy|strcat|sprintf|gets)\s*\(", line):
            out.append(_f("rules", i, i, "high", "Unsafe C string function",
                          "This function does not check the buffer size and can overflow memory. Use strncpy/snprintf "
                          "or a bounded alternative.", f"line {i}: {line.strip()[:90]}"))
    return out


def _dedupe(findings: list[Finding]) -> list[Finding]:
    """Same issue found by two tools on the same line: keep the first (bandit/ruff/semgrep run before rules)."""
    from core.verify import category
    out: list[Finding] = []
    for f in findings:
        cat = category(f)
        names = set(re.findall(r"'([\w.]+)'", f.title))

        def same_thing(g):
            other = set(re.findall(r"'([\w.]+)'", g.title))
            return not (names and other and not names & other)
        near = 0 if cat == "secret" else 1         # two credentials on neighbouring lines are two findings
        dup = any(abs(f.line - g.line) <= near and same_thing(g) and (f.title == g.title or (cat != "other" and cat == category(g)))
                  for g in out)
        if not dup:
            out.append(f)
    return out


def analyze(filename: str, language: str, code: str) -> tuple[list[Finding], list[str]]:
    """Returns (findings, tools used)."""
    found, used, _ = analyze_with_status(filename, language, code)
    return found, used


def analyze_with_status(filename: str, language: str, code: str) -> tuple[list[Finding], list[str], dict[str, str]]:
    """Returns (findings, tools used, status per applicable tool: ran | unavailable (...) | skipped (...) | failed)."""
    lines = code.split("\n")
    found: list[Finding] = []
    used: list[str] = []
    status: dict[str, str] = {}
    avail = tools_available()
    with tempfile.TemporaryDirectory(prefix="cra-static-") as tmp:
        suffix = "tsx" if filename.lower().endswith(".tsx") else EXT.get(language, "txt")   # JSX in a .ts file does not parse
        path = Path(tmp) / ("Dockerfile" if language == "dockerfile" else f"target.{suffix}")
        path.write_text(code, encoding="utf-8")
        for tool in applicable(language, filename):
            if not avail.get(tool):
                status[tool] = f"unavailable ({INSTALL_HINT[tool]})"
                continue
            try:
                if tool == "bandit":
                    found += run_bandit(path)
                elif tool == "ruff":
                    found += run_ruff(path)
                elif tool == "mypy":
                    found += run_mypy(path)
                elif tool in linters.BINARIES:
                    found += [_f(tool, a, b, sev, title, message, f"{tool} {rule}", rule_id=f"{tool}:{rule}")
                              for a, b, sev, title, message, rule in linters.run(tool, path)]
                elif tool == "semgrep":
                    found += run_semgrep(path)
                elif tool in ("tsc", "eslint", "go vet"):
                    extra, st = (run_tsc(path) if tool == "tsc" else run_eslint(path, code) if tool == "eslint"
                                 else run_go_vet(path))
                    found += extra
                    if st != "ran":
                        status[tool] = st
                        continue
            except Exception as e:
                log.warning("%s failed: %s", tool, e)
                status[tool] = f"failed: {str(e)[:80]}"
                continue
            status[tool] = "ran"
            used.append(tool)
    if language == "python":
        found += _rules_python(code, lines)
    if language in ("c", "cpp"):
        found += _rules_c_like(lines)
    found += _rules_any_language(lines, language)
    used.append("rules")
    status["rules"] = "ran"
    rank = {"Static: bandit": 0, "Static: semgrep": 1, "Static: ruff": 2, "Static: mypy": 3, "Static: tsc": 3,
            "Static: go vet": 3, "Static: eslint": 3, "Static: rules": 4}
    findings = _dedupe(sorted(found, key=lambda f: (rank.get(f.agent, 9), f.line)))
    from core.policy import SEV_ORDER
    findings.sort(key=lambda f: (SEV_ORDER[f.severity], f.line))
    for f in findings:
        if f.agent == "Static: ruff" and not f.rule_id:
            f.rule_id = "ruff:ANN"
        if f.agent == "Static: rules" and not f.rule_id:
            f.rule_id = "rules:" + re.sub(r"[^a-z0-9]+", "-", re.sub(r"'[^']*'", "", f.title.lower())).strip("-")
    return findings, used, status
