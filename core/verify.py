"""Evidence verifier: deterministic checks that every claim is supported by the code it points at.

LLMs sometimes invent problems ("SQL injection" on a parameterized query, "sensitive data" in a loop
that prints numbers). For each kind of claim this module checks the cited lines for the facts that
claim needs. A claim the code cannot support is rejected with a reason, so it never reaches the PR.
Findings from static tools and failing tests are facts and are always kept.
"""
import re

from core.models import Finding, RemovedFinding, TestResult

CATEGORIES = [
    ("unused", r"unused (import|variable)"),
    ("typehint", r"type hint|annotation"),
    ("sql", r"sql[ -]?injection|\bsql\b[^.]*\b(built|concaten|format|interpolat|string value)|"
            r"inject\w*[^.]*\bquer|quer\w*[^.]*\binject|string-based query"),
    ("command", r"command injection|shell|os\.system|subprocess"),
    ("path", r"path traversal|directory traversal"),
    ("secret", r"hard-?coded|secret|api key|credential|token in source|password in source"),
    ("hash", r"md5|sha-?1|weak hash|hashing"),
    ("sensitive", r"sensitive|pii|personal data|data exposure|exposes|leak(s|ed|ing)? (data|information)"),
    ("xss", r"xss|cross-site|innerhtml"),
    ("divzero", r"division by zero|divide by zero|zerodivision|divid\w* by (the )?(len|length|count|zero)"),
    ("eval", r"\beval\b|code execution"),
    ("deserialize", r"pickle|deserializ|yaml\.load"),
    ("resource", r"never closed|not closed|unclosed|leak(s|ed)? (resource|connection|file)|connection leak"),
    ("atomic", r"atomic|transaction|rollback|partial(ly)? (update|write)|inconsistent"),
    ("unique", r"unique constraint|no unique|not unique|uniqueness"),
    ("duplicate", r"duplicate"),
    ("quadratic", r"quadratic|o\(n\^?2\)|o\(n²\)|nested loop|membership test.*list"),
    ("validation", r"validat|negative (amount|value|number|transfer)|must be positive|not checked to be positive"),
    ("balance", r"balance|insufficient|overdraw|sufficient|stock|inventory"),
    ("strbuild", r"string built|concatenat|\+= in a loop|quadratic|string builder|join"),
    ("emptycrash", r"empty (list|input|array)|crash on empty"),
    ("complexity", r"cyclomatic complexity|maintainability index|function too long"),
    ("deadcode", r"unreachable code|dead code|unused private function"),
]

SQL_WORDS = re.compile(r"(?i)\b(select|insert|update|delete|where|values)\b")
INTERPOLATION = re.compile(r"""\bf"[^"\n]*\{|\bf'[^'\n]*\{|["'`]\s*\+\s*[\w(]|[\w)]\s*\+\s*["'`]|["']\s*%\s*[\w(]|\.format\(|\$\{|["']\s*\.\s*\$""")
PLACEHOLDER = re.compile(r"""\?|%s|:\w+|\$\d""")
SENSITIVE_NAMES = re.compile(r"(?i)pass|secret|token|key|ssn|social|credit|card|cvv|email|phone|address|birth|dob|"
                             r"salary|account|iban|auth|session|cookie|credential|private|medical|health")
SHELL_MARKS = re.compile(r"shell\s*=\s*True|os\.system|subprocess|child_process|exec\(|Runtime|system\(|popen|spawn", re.I)
STRING_LITERAL = re.compile(r"""["'`][^"'`]{3,}["'`]""")


def category(f: Finding) -> str:
    text = f"{f.title} {f.message}".lower()
    for name, pattern in CATEGORIES:
        if re.search(pattern, text):
            return name
    return "other"


def _window(lines: list[str], f: Finding, before: int = 2, after: int = 3) -> str:
    return "\n".join(lines[max(0, f.line - 1 - before):min(len(lines), f.end_line + after)])


def check(f: Finding, lines: list[str]) -> str | None:
    """None if the claim is supported; otherwise the reason it is rejected."""
    if f.agent.startswith(("Static:", "Quality:")) or f.status == "confirmed":
        return None
    if f.quote.startswith("__MISSING__"):
        return f"the quoted code \"{f.quote[11:60]}\" is not in the file"
    exact = "\n".join(lines[f.line - 1:f.end_line])
    near = _window(lines, f)
    if not exact.strip():
        return "points at an empty line"
    for ident in re.findall(r"`([A-Za-z_][\w.]*)`", f"{f.title} {f.message}"):
        if ident.split(".")[-1] not in "\n".join(lines):
            return f"mentions `{ident}`, which does not exist in the file"
    cat = category(f)
    if cat == "sql":
        if not SQL_WORDS.search(near):
            return "no SQL statement on or near these lines"
        if not INTERPOLATION.search(near) and PLACEHOLDER.search(near):
            return "the query uses parameters (placeholders), so values cannot change the SQL"
        if not INTERPOLATION.search(near):
            return "no values are inserted into the SQL text on these lines"
    elif cat == "sensitive" and not SENSITIVE_NAMES.search(near):
        return "no sensitive data (passwords, tokens, personal data) appears on these lines"
    elif cat == "secret" and not STRING_LITERAL.search(near):
        return "no hardcoded value on these lines"
    elif cat == "hash" and not re.search(r"(?i)md5|sha-?1|sha1|hash", near):
        return "no hashing on these lines"
    elif cat == "command" and not SHELL_MARKS.search(near):
        return "no shell or process call on these lines"
    elif cat == "divzero" and not re.search(r"/|%|\bdiv\b|divmod", exact + "\n" + near):
        return "no division on these lines"
    elif cat == "xss" and not re.search(r"(?i)innerhtml|html|render|echo|print|write|template|dangerously", near):
        return "no HTML output on these lines"
    elif cat == "unused":
        name = re.search(r"['`\"](\w+)['`\"]", f"{f.title} {f.message}")
        if name and len(re.findall(rf"\b{re.escape(name.group(1))}\b", "\n".join(lines))) > 1:
            return f"'{name.group(1)}' is used elsewhere in the file"
    elif cat == "eval" and not re.search(r"\beval\(|\bexec\(|Function\(", near):
        return "no eval/exec on these lines"
    return None


POSITIVE = {
    "sql": lambda near: bool(SQL_WORDS.search(near) and INTERPOLATION.search(near)),
    "command": lambda near: bool(SHELL_MARKS.search(near)),
    "hash": lambda near: bool(re.search(r"(?i)md5|sha-?1\b", near)),
    "eval": lambda near: bool(re.search(r"\beval\(|\bexec\(", near)),
    "deserialize": lambda near: bool(re.search(r"pickle\.loads?|yaml\.load\(|unserialize\(|ObjectInputStream", near)),
    "secret": lambda near: bool(re.search(r"(?i)(key|secret|token|passw\w*)\s*[:=]\s*[\"'][^\"'\s?%:$]{6,}", near)),
    "divzero": lambda near: bool(re.search(r"/\s*(len\(|\w+\.length|count\(|\w+\.size\(|\w+\b)", near)),
}


def verify(findings: list[Finding], code: str) -> tuple[list[Finding], list[RemovedFinding]]:
    """Reject unsupported claims; mark AI claims whose code shows the needed pattern as 'supported'."""
    lines = code.rstrip("\n").split("\n")
    kept, removed = [], []
    for f in findings:
        reason = check(f, lines)
        if reason:
            f.status = "rejected"
            removed.append(RemovedFinding(agent=f.agent, title=f.title, reason=f"Verifier: {reason}"))
            continue
        if f.quote.startswith("__MISSING__"):
            f.quote = ""
        if f.status == "unverified":
            test = POSITIVE.get(category(f))
            if test and test(_window(lines, f, 1, 2)):
                f.status = "supported"
        kept.append(f)
    return kept, removed


def _related(a: str, b: str) -> bool:
    same = {frozenset({"divzero", "emptycrash"}), frozenset({"validation", "balance"})}
    return a == b or frozenset({a, b}) in same


def _covered(f: Finding, findings: list[Finding]) -> Finding | None:
    cat = category(f)
    words = set(re.findall(r"[a-z]{5,}", f.title.lower()))
    names = set(re.findall(r"'([\w.]+)'", f.title))
    for g in findings:
        overlap = g.line - 2 <= f.end_line and f.line <= g.end_line + 2
        if not overlap:
            continue
        gnames = set(re.findall(r"'([\w.]+)'", g.title))
        if names and gnames and not names & gnames:
            continue  # about different things (e.g. unused 'os' vs unused 'json')
        gcat = category(g)
        if cat != "other" and _related(cat, gcat):
            return g
        if cat == "other" and gcat == "other" and words & set(re.findall(r"[a-z]{5,}", g.title.lower())):
            return g
    return None


DEF = re.compile(r"^\s*(?:def|function|func|fn|sub)\s+(?:\([^)]*\)\s*)?(\w+)|"
                 r"^\s*(?:public|private|protected|static|\w+[\w<>\[\], ]*)\s+(\w+)\s*\([^;]*\)\s*\{?\s*$", re.M)


def _functions(code: str) -> dict[str, tuple[int, int]]:
    """name -> (first line, last line), found with simple patterns for common languages."""
    lines = code.split("\n")
    starts = []
    for i, line in enumerate(lines, start=1):
        m = DEF.match(line)
        if m:
            name = m.group(1) or m.group(2)
            if name and name not in ("if", "for", "while", "switch", "return", "catch"):
                starts.append((name, i))
    out = {}
    for k, (name, start) in enumerate(starts):
        end = starts[k + 1][1] - 1 if k + 1 < len(starts) else len(lines)
        out[name] = (start, end)
    return out


def _test_body(test_source: str, name: str) -> str:
    i = test_source.find(name)
    if i < 0:
        return ""
    rest = test_source[i + len(name):]
    nxt = re.search(r"\n\s*(def test_|test\s*\(|it\s*\(|func Test|public static void test|TEST\s*\(|test\s+[\"'])", rest)
    return rest[:nxt.start()] if nxt else rest


def attach_test_evidence(findings: list[Finding], tests: list[TestResult], test_source: str, code: str) -> None:
    """A failing test without a line number becomes evidence on the finding about the same function and issue."""
    funcs = _functions(code)
    for t in tests:
        if t.ok or t.outcome != "source_bug":
            continue
        if any(t.name in f.evidence for f in findings):
            continue
        body = _test_body(test_source, t.name)
        called = [n for n in funcs if re.search(rf"\b{re.escape(n)}\s*\(", body)]
        words = set(re.findall(r"[a-z]{4,}", (t.name + " " + t.error).lower().replace("_", " ")))
        best, best_score = None, 0
        for f in findings:
            inside = any(funcs[n][0] <= f.line <= funcs[n][1] for n in called)
            if not inside:
                continue
            text = f"{f.title} {f.message}".lower()
            score = sum(1 for w in words if w in text) + 1
            if score > best_score:
                best, best_score = f, score
        if best is not None and best_score > 1:
            best.evidence = (best.evidence + "; " if best.evidence else "") + f"failing test {t.name}: {t.error}"
            best.status = "confirmed"


def summarize(findings: list[Finding], rejected: int, tests: list[TestResult]) -> str:
    """A summary built only from verified findings, so it can never repeat a rejected claim."""
    if not findings:
        text = "No problems found."
    else:
        counts = {s: sum(f.severity == s for f in findings) for s in ("critical", "high", "medium", "low", "info")}
        parts = [f"{n} {s}" for s, n in counts.items() if n]
        top = [f.title for f in findings[:3]]
        text = f"{len(findings)} issues ({', '.join(parts)}). Most important: " + "; ".join(top) + "."
    bugs = [t for t in tests if t.outcome == "source_bug"]
    bad = [t for t in tests if t.outcome in ("invalid_test", "inconclusive")]
    if bugs:
        text += f" {len(bugs)} generated test{'s' if len(bugs) != 1 else ''} failed because of the code, confirming real bugs."
    if bad:
        text += f" {len(bad)} failing test{'s were' if len(bad) != 1 else ' was'} judged invalid or inconclusive and not used as proof."
    if rejected:
        text += f" The verifier rejected {rejected} AI claim{'s' if rejected != 1 else ''} the code does not support."
    return text


def protect(kept: list[Finding], static: list[Finding], tests: list[TestResult], code: str,
            test_source: str = "") -> list[Finding]:
    """Facts the critic may not drop: static-tool findings and failing tests with a line number."""
    out = list(kept)
    for f in static:
        match = _covered(f, out)
        if match is None:
            out.append(f)
        elif not match.evidence:
            match.evidence = f.evidence
        elif f.evidence not in match.evidence:
            match.evidence = f"{match.evidence}; {f.evidence}"
    n = len(code.rstrip("\n").split("\n"))
    for t in tests:
        if t.ok or t.outcome != "source_bug":
            continue
        m = re.search(r"line (\d+)\)", t.error)
        if not m:
            continue
        ln = min(max(1, int(m.group(1))), n)
        probe = Finding(agent="Test runner", line=ln, end_line=ln, severity="medium", title=f"Test {t.name} fails",
                        message=t.error, evidence=f"failing test {t.name}: {t.error}", status="confirmed",
                        rule_id="sandbox-test")
        match = _covered(probe, out)
        if match is None:
            out.append(probe)
        else:
            if t.name not in match.evidence:
                match.evidence = (match.evidence + "; " if match.evidence else "") + f"failing test {t.name}: {t.error}"
            match.status = "confirmed"
    if test_source:
        attach_test_evidence(out, tests, test_source, code)
    from core.policy import SEV_ORDER
    return sorted(out, key=lambda f: (SEV_ORDER[f.severity], f.line))
