"""Static analysis: deterministic checks that never hallucinate.

Sources (each optional, used when installed):
- ruff      Python: unused imports and variables, undefined names, bug-prone patterns, missing type hints
- bandit    Python: security issues (weak hashing, SQL built from strings, eval, shell, pickle...)
- semgrep   many languages, with the local rule file sandbox/semgrep/rules.yml (no network needed)
- rules     built-in checks for issues linters miss: connections never closed, division by an empty
            length, multi-step writes that are not atomic, amounts and balances never checked,
            inserts that allow duplicates, strings built with += in loops, secrets, SQL building

Every result is a Finding with agent "Static: <tool>" and the tool's own message as evidence.
The critic is not allowed to drop these, because they are facts about the code, not opinions.
"""
import ast
import json
import logging
import re
import shutil
import subprocess
import tempfile
from functools import lru_cache
from pathlib import Path

from core.models import Finding

log = logging.getLogger(__name__)
SEMGREP_RULES = Path(__file__).resolve().parent.parent / "sandbox" / "semgrep" / "rules.yml"
EXT = {"python": "py", "javascript": "js", "typescript": "ts", "java": "java", "go": "go", "ruby": "rb",
       "php": "php", "c": "c", "cpp": "cpp", "csharp": "cs", "rust": "rs", "kotlin": "kt"}


@lru_cache
def tools_available() -> dict[str, bool]:
    return {t: bool(shutil.which(t)) for t in ("ruff", "bandit", "semgrep")}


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
    try:
        p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=timeout)
        return p.stdout
    except (subprocess.TimeoutExpired, OSError) as e:
        log.warning("%s failed: %s", cmd[0], e)
        return ""


def run_ruff(path: Path) -> list[Finding]:
    out = _run(["ruff", "check", "--select", "F,E9,E722,B,ANN,PERF", "--ignore", "ANN401,B905",
                "--output-format", "json", "--no-cache", "--exit-zero", path.name], str(path.parent))
    try:
        items = json.loads(out or "[]")
    except json.JSONDecodeError:
        return []
    findings, ann = [], []
    for d in items:
        code, row = d.get("code") or "", d["location"]["row"]
        if code.startswith("ANN"):
            ann.append(row)
            continue
        sev = RUFF_SEVERITY.get(code, "medium" if code.startswith("B") else "low")
        title = RUFF_TITLES.get(code, re.split(r"\.(\s|$)", d["message"])[0][:70])
        name = re.search(r"`([^`]+)`", d["message"])
        if name and code in ("F401", "F841", "F821", "F811"):
            title = f"{title} '{name.group(1).split('.')[-1]}'"
        findings.append(_f("ruff", row, d.get("end_location", {}).get("row", row), sev, title, d["message"],
                           f"ruff {code}: {d['message']}", rule_id=f"ruff:{code}"))
    if ann:  # one finding, not one per argument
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


def _bandit_false_positive(r: dict) -> bool:
    if r.get("test_id") in ("B105", "B106", "B107"):
        m = re.search(r"Possible hardcoded password: '(.*)'", r.get("issue_text", ""))
        line = r.get("code", "")
        if (m and looks_like_placeholder_secret(m.group(1))) or SQL_TEXT.search(line) and re.search(r"[\"'].*\b(where|set|values)\b", line, re.I):
            return True
    return False


def run_bandit(path: Path) -> list[Finding]:
    out = _run(["bandit", "-q", "-f", "json", "-s", "B101,B403,B404", path.name], str(path.parent))
    try:
        items = json.loads(out or "{}").get("results", [])
    except json.JSONDecodeError:
        return []
    sev = {"HIGH": "high", "MEDIUM": "medium", "LOW": "low"}
    return [_f("bandit", r["line_number"], (r.get("line_range") or [r["line_number"]])[-1],
               sev.get(r["issue_severity"], "medium"), r["issue_text"].split(".")[0][:80], r["issue_text"],
               f"bandit {r['test_id']} ({r['test_name']}), confidence {r['issue_confidence'].lower()}",
               rule_id=f"bandit:{r['test_id']}", cwe=f"CWE-{r['issue_cwe']['id']}" if r.get("issue_cwe") else "")
            for r in items if not _bandit_false_positive(r)]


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
    return [_f("semgrep", r["start"]["line"], r["end"]["line"], sev.get(r["extra"].get("severity"), "medium"),
               r["extra"].get("metadata", {}).get("title", r["check_id"].split(".")[-1].replace("-", " ")),
               r["extra"]["message"], f"semgrep rule {r['check_id'].split('.')[-1]}",
               rule_id=f"semgrep:{r['check_id'].split('.')[-1]}") for r in items]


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


def _rules_any_language(lines: list[str], language: str) -> list[Finding]:
    out = []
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
        if WEAK_HASH.search(line):
            out.append(_f("rules", i, i, "high", "Weak hash (MD5/SHA-1)",
                          "MD5 and SHA-1 are broken for security use. For passwords use bcrypt, scrypt or argon2.",
                          f"line {i}: {s[:90]}"))
        if SQL_KW.search(line) and SQL_INTERP.search(line):
            out.append(_f("rules", i, i, "high", "SQL built from string values",
                          "The SQL text is built by inserting values into the string, which allows SQL injection. "
                          "Use parameterized queries.", f"line {i}: {s[:90]}"))
        if SHELL.search(line):
            out.append(_f("rules", i, i, "high", "Shell command execution",
                          "Running shell commands with values from the program can allow command injection.",
                          f"line {i}: {s[:90]}"))
        if EVAL.search(line) and language in ("python", "javascript", "typescript", "php", "ruby"):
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
        out.append(_f("rules", leaks[0][1], leaks[0][1], "medium", "Connections are never closed",
                      f"A connection or file is opened and never closed in {len(leaks)} function(s): {names}. "
                      "This leaks resources and can lock the database. Use 'with' or close it in 'finally'.",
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
            if not re.search(rf"(?i)\b{name}\b[^\n]*(<|>|<=|>=)|(<|>|<=|>=)[^\n]*\b{name}\b|insufficient|not enough", b):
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
            for n in inner:
                it = n.iter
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
        dup = any(abs(f.line - g.line) <= 1 and same_thing(g) and (f.title == g.title or (cat != "other" and cat == category(g)))
                  for g in out)
        if not dup:
            out.append(f)
    return out


def analyze(filename: str, language: str, code: str) -> tuple[list[Finding], list[str]]:
    """Returns (findings, tools used)."""
    lines = code.split("\n")
    found: list[Finding] = []
    used: list[str] = []
    avail = tools_available()
    with tempfile.TemporaryDirectory(prefix="cra-static-") as tmp:
        path = Path(tmp) / f"target.{EXT.get(language, 'txt')}"
        path.write_text(code, encoding="utf-8")
        if language == "python":
            if avail["bandit"]:
                found += run_bandit(path)
                used.append("bandit")
            if avail["ruff"]:
                found += run_ruff(path)
                used.append("ruff")
        if avail["semgrep"] and language in EXT and language != "python":  # bandit covers these for Python
            found += run_semgrep(path)
            used.append("semgrep")
    if language == "python":
        found += _rules_python(code, lines)
    if language in ("c", "cpp"):
        found += _rules_c_like(lines)
    found += _rules_any_language(lines, language)
    used.append("rules")
    rank = {"Static: bandit": 0, "Static: semgrep": 1, "Static: ruff": 2, "Static: rules": 3}
    findings = _dedupe(sorted(found, key=lambda f: (rank.get(f.agent, 9), f.line)))
    from core.policy import SEV_ORDER
    findings.sort(key=lambda f: (SEV_ORDER[f.severity], f.line))
    for f in findings:
        if f.agent == "Static: ruff" and not f.rule_id:
            f.rule_id = "ruff:ANN"
        if f.agent == "Static: rules" and not f.rule_id:
            f.rule_id = "rules:" + re.sub(r"[^a-z0-9]+", "-", re.sub(r"'[^']*'", "", f.title.lower())).strip("-")
    return findings, used
