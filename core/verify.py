"""Evidence verifier: deterministic checks that every claim is supported by the code it points at.

LLMs sometimes invent problems ("SQL injection" on a parameterized query, "sensitive data" in a loop
that prints numbers). For each kind of claim this module checks the cited lines for the facts that
claim needs. A claim the code cannot support is rejected with a reason, so it never reaches the PR.
Findings from static tools and failing tests are facts and are always kept.
"""
import re

from core import testcheck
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
    ("divzero", r"(?:division|modulo) by zero|divide by zero|zerodivision|divid\w* by (the )?(len|length|count|zero)"),
    ("eval", r"\beval\b|literal_eval|code execution|code injection"),
    ("deserialize", r"pickle|deserializ|yaml\.load"),
    ("resource", r"never closed|not closed|unclosed|left open|only closed (when|if|on)|leak(s|ed)? (resource|connection|file)|connection leak"),
    ("atomic", r"atomic|transaction|rollback|partial(ly)? (update|write)|inconsistent"),
    ("unique", r"unique constraint|no unique|not unique|uniqueness"),
    ("duplicate", r"duplicate"),
    ("quadratic", r"quadratic|o\(n\^?2\)|o\(n²\)|nested loop|membership test.*list"),
    ("validation", r"validat|negative (amount|value|number|transfer)|must be positive|not checked to be positive"),
    ("balance", r"balance|insufficient|overdraw|sufficient|stock|inventory"),
    ("strbuild", r"string built|concatenat|\+= in a loop|quadratic|string builder|join"),
    ("emptycrash", r"empty (list|input|array)|crash on empty"),
    ("offbyone", r"off[- ]by[- ]one|\bsize ?- ?1\b|drops the last|last (?:item|element) (?:is|of each page is) (?:missing|lost|dropped)"),
    ("sortorder", r"sort order|sort(s|ed)? (ascending|descending)|reverse=true|wrong order|returns? (the )?(smallest|largest|least|lowest|biggest)"),
    ("complexity", r"cyclomatic complexity|maintainability index|function too long"),
    ("deadcode", r"unreachable code|dead code|unused private function"),
]

SQL_WORDS = re.compile(r"(?i)\b(select|insert|update|delete|where|values)\b")
INTERPOLATION = re.compile(r"""\bf"[^"\n]*\{|\bf'[^'\n]*\{|["'`]\s*\+\s*[\w(]|[\w)]\s*\+\s*["'`]|["']\s*%\s*[\w(]|\.format\(|\$\{|["']\s*\.\s*\$""")
INSERTED_TEXT = re.compile(r"""#\{|\{\$|["'][^"'\n]*\$[a-z_]\w*|printf\(|\bf(?:"{3}|'{3})[^"]*?\{""", re.S)
PLACEHOLDER = re.compile(r"""\?|%s|:\w+|\$\d""")
SENSITIVE_NAMES = re.compile(r"(?i)pass|secret|token|key|ssn|social|credit|card|cvv|email|phone|address|birth|dob|"
                             r"salary|account|iban|auth|session|cookie|credential|private|medical|health")
SHELL_MARKS = re.compile(r"shell\s*=\s*True|os\.system|subprocess|child_process|exec\(|Runtime|system\(|popen|spawn|exec\.Command|exec(?:File)?Sync|execFile|"
                         r"ProcessBuilder|proc_open|passthru|Open3|\bsh\b.*-c", re.I)
HTML_MARKS = re.compile(r"(?i)html|render|echo|print|write|template|dangerously|\.send\(|\|\s*(?:safe|raw)\b|mark_safe|markup|</?[a-z]\w*|href|\bsrc=")
LOAD_MARKS = re.compile(r"(?i)pickle|yaml|marshal|unserialize|readObject|ObjectInputStream|deserializ|dill|joblib|BinaryFormatter|loads?\(|parse")
FILE_ACCESS = re.compile(r"(?i)\bopen\(|path|file|\bdir|unlink|remove\(|rmtree|send_from|include|require|copy|move|extract")
STRING_LITERAL = re.compile(r"""["'`][^"'`]{3,}["'`]""")


# Kinds of problems only a reader of the code finds. A finding of an AI agent gets one of them by its TITLE, before the
# older list above is asked: a message explains the consequences ("exposes personal data"), and those are not the problem.
AGENT_CATEGORIES = [
    ("access", r"\bidor\b|direct object|ownership|authori[sz]|unauthori[sz]|authenticat|permission|access control|tenant|privilege|role check|any (?:signed-in |logged-in )?user can|not scoped|guard"),
    ("massassign", r"mass[- ]assign|over-?posting|protected fields"),
    ("race", r"\brace\b|toctou|check-then-|concurren|lost update|not thread|thread[- ]safe|double[- ]spend|without (?:a |its |the )?lock|\block(?:ing|ed)?\b"),
    ("await", r"\bawait|unawaited|floating promise|dangling task|create_task"),
    ("timing", r"timing|constant[- ]time"),
    ("ssrf", r"\bssrf\b|request forgery \(ssrf|server[- ]side request"),
    ("csrf", r"\bcsrf\b|cross-site request|missing state|oauth state|state (?:parameter|check)"),
    ("redirect", r"open redirect|unvalidated redirect|redirect"),
    ("ssti", r"template injection|\bssti\b"),
    ("xxe", r"\bxxe\b|external entit"),
    ("proto", r"prototype pollution"),
    ("idempotent", r"idempoten|processed twice|runs? twice|repeated work|duplicate (?:processing|delivery|charge)|double charge"),
    ("nplus1", r"n\s?\+\s?1|query (?:in|inside) (?:a |the )?loop|per row"),
    ("session", r"session fixation|expir|never expires|without expiry"),
    ("time", r"time ?zone|naive date|date boundar|last day|date range"),
    ("redos", r"redos|backtracking|regular expression"),
    ("money", r"\bfloat|money|\bcents?\b|rounding|wrong unit|wrong amount"),
    ("leak", r"memory leak|listener|interval|timer|unbounded|grows without|never (?:removed|cleared|evicted)|subscription"),
    ("swallow", r"swallow|ignored error|error (?:is )?ignored|silently|hidden from the caller|fails? open"),
    ("migration", r"migration|existing rows|irreversible|before (?:it is |the )?cop"),
    ("logsecret", r"(?:password|secret|token|credential|key|card)s? (?:\w+ ){0,3}log|log\w* (?:\w+ ){0,3}(?:password|secret|token|credential|key)"),
    ("cachekey", r"cache key"),
]


OWN_KINDS = {name for name, _ in AGENT_CATEGORIES} - {"swallow"}


def category(f: Finding) -> str:
    """What a finding is about. Tools and rules have fixed texts; a model's title says more than its message."""
    if f.rule_id.startswith("custom:"):
        return f.category
    if f.rule_id.startswith("slop:") or f.agent == "Slop detector":
        return "slop"
    if f.agent.startswith(("Static:", "Quality:")) or f.rule_id:
        text = f"{f.title} {f.message}".lower()
        return next((name for name, pattern in CATEGORIES if re.search(pattern, text)), "other")
    title = f.title.lower()
    for name, pattern in AGENT_CATEGORIES:
        if re.search(pattern, title):
            return name
    return next((name for text in (title, f.message.lower()) for name, pattern in CATEGORIES if re.search(pattern, text)), "other")


def _claimed(f: Finding) -> str:
    """The category the title itself claims. Only that claim needs its proof on the lines, not a word of the explanation."""
    title = f.title.lower()
    if any(re.search(pattern, title) for _, pattern in AGENT_CATEGORIES):
        return "other"
    return next((name for name, pattern in CATEGORIES if re.search(pattern, title)), "other")


def _window(lines: list[str], f: Finding, before: int = 2, after: int = 3) -> str:
    return "\n".join(lines[max(0, f.line - 1 - before):min(len(lines), f.end_line + after)])


NOT_HANDLED = re.compile(r"(?i)(?:does ?n[o']t|do not|not|never|without|missing|fails? to|lacks?)\b[^.]{0,30}\b(?:handl|check|validat|verif|guard|prevent|reject)")
GUARD = re.compile(r"\bif\b[^\n]*?\b([A-Za-z_]\w*)\s*(>=?|<=?)\s*(-?\d+(?:\.\d+)?)\b")
COLLECTION = re.compile(r"\[|\blen\(|\bfor\b|\b(?:sum|max|min|sorted|next|any|all|map|filter|reduce)\(|\.(?:length|size|count|pop|map|filter|forEach|reduce|shift)\b|\{\s*\}")


# "does not handle exceptions that may occur": true of nearly every function, names no input that fails, proves nothing
GENERIC_ERRORS = re.compile(r"(?i)(?:does ?n[o']t|not|no|without|missing|lacks?)\b[^.]{0,25}\b(?:handl\w*|catch\w*)\b[^.]{0,20}\b(?:exceptions?|errors?|failures?)\b")


def _already_handled(f: Finding, lines: list[str]) -> str:
    """The claim says a case is not handled, but the function handles it or cannot have it (laptop 2026-12-22:
    "does not handle a percentage greater than 100" on the line `if percent > 100:`; "empty list" in a function that has
    no list). "" when the code does not decide it."""
    text = f"{f.title}. {f.message}"
    if not NOT_HANDLED.search(text):
        return ""
    owner = next(((a, b) for a, b in _functions("\n".join(lines)).values() if a <= f.line <= b), None)
    if owner is None:
        return ""
    body = lines[owner[0] - 1:owner[1]]
    for i, line in enumerate(body):
        for name, op, number in GUARD.findall(line):
            if not re.search(r"\b(?:raise|throw|return|panic|abort)\b", "\n".join(body[i:i + 3])) or \
                    not re.search(rf"(?i)\b{re.escape(name)}", text):
                continue
            above = re.search(rf"(?i)(?:greater|more|larger|higher|bigger) than {re.escape(number)}\b|(?:exceed\w*|above|over) {re.escape(number)}\b|> ?{re.escape(number)}\b", text)
            below = re.search(rf"(?i)(?:less|lower|smaller) than {re.escape(number)}\b|below {re.escape(number)}\b|< ?{re.escape(number)}\b", text) or \
                (float(number) == 0 and re.search(r"(?i)\bnegative\b", text))
            if (op[0] == ">" and above) or (op[0] == "<" and below):
                return f"the code already checks this on line {owner[0] + i}: {line.strip()}"
    if re.search(r"(?i)\bempty (?:list|array|collection)|(?:list|array|collection)\w* (?:is|are) empty", text) \
            and not COLLECTION.search("\n".join(body[1:])):
        return "this function does not work with a list"
    return ""


# "Use `compare_digest`", "`clearInterval` is never called", "a client can send `is_admin`": the name is missing because that IS the
# problem. Only a statement that the code CONTAINS a name is disproved when the name is not there.
NAME_BEFORE = re.compile(r"(?i)\b(?:use|using|add|call|return|replace|prefer|compare|check|wrap|store|pass|protect|with|via|like|such as|e\.g\.|for example|including|set|send|"
                         r"should|must|can|could|may|no|not|never|without|missing|lacks?|ignor\w+|instead|raises?|throws?|or)\b[^.;]*$")
NAME_AFTER = re.compile(r"(?i)^(?:\(\))?`?(?:\s*(?:,|and|or)\s*`[^`]+`)*\s*(?:\w+\s)?(?:is|are|was)?\s*(?:never|not|missing)\b(?! used)")


def _invented_name(f: Finding, code: str) -> str:
    """A name the finding says is in the code, although the file does not have it. "" when there is none."""
    text, low = f"{f.title}. {f.message}", code.lower()
    for m in re.finditer(r"`([A-Za-z_][\w.]*)`", text):
        ident = m.group(1)
        root = ident.split(".")[0]
        if ident.split(".")[-1].lower() in low or re.search(r"(?:Error|Exception)$", ident):
            continue
        if "." in ident and root not in ("self", "this") and re.search(rf"\b{re.escape(root)}\b", code):
            continue                               # an attribute of an object from another file: not decidable here
        sentence = re.split(r"(?<=[.;])\s", text[:m.start()])[-1]
        if not (NAME_BEFORE.search(sentence) or NAME_AFTER.search(text[m.end():])):
            return ident
    return ""


DISCARDED = re.compile(r"\b_\s*:?=|except[^\n]*:\s*(?:pass|continue|return\b)|catch\s*(?:\([^)]*\))?\s*\{\s*\}|\.catch\(\s*\(\w*\)\s*=>\s*(?:\{\s*\}|null)")
NAMED_ERROR = re.compile(r"(?i)\berror (?:returned|value|result) (?:by|of|from) `?[\w.]+|swallow|silently|discard")


def _function_text(lines: list[str], line: int) -> str:
    return next(("\n".join(lines[a - 1:b]) for a, b in _functions("\n".join(lines)).values() if a <= line <= b), "")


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
    if ident := _invented_name(f, "\n".join(lines)):
        return f"mentions `{ident}`, which does not exist in the file"
    text = f"{f.title} {f.message}"
    if GENERIC_ERRORS.search(f.message) and not re.search(r"[A-Z]\w+(?:Error|Exception)\b|(?i:injection|traversal|untrusted|arbitrary)", text) \
            and not DISCARDED.search(near) and not NAMED_ERROR.search(text) and category(f) not in OWN_KINDS:
        return "general advice about error handling; it names no input that fails"
    if why := _already_handled(f, lines):
        return why
    cat = _claimed(f)
    if cat == "sql":
        inserted = INTERPOLATION.search(near) or INSERTED_TEXT.search(near) or \
            re.search(r"\{\w", near) and re.search(r"\bf(?:\"{3}|'{3})", _function_text(lines, f.line))      # inside a longer f-string
        if not inserted and SQL_WORDS.search(near) and PLACEHOLDER.search(near):
            return "the query uses parameters (placeholders), so values cannot change the SQL"
        body = "" if inserted and SQL_WORDS.search(near) else _function_text(lines, f.line)      # the text is built on other lines
        if body and not SQL_WORDS.search(body) or not body and not SQL_WORDS.search(near):
            return "no SQL statement on or near these lines"
        if not inserted and not (INTERPOLATION.search(body) or INSERTED_TEXT.search(body)):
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
    elif cat == "deserialize" and not LOAD_MARKS.search(near):
        return "nothing is deserialized on these lines"
    elif cat == "xss" and not HTML_MARKS.search(near):
        return "no HTML output on these lines"
    elif cat == "unused":
        name = re.search(r"['`\"](\w+)['`\"]", f"{f.title} {f.message}")
        if name and len(re.findall(rf"\b{re.escape(name.group(1))}\b", "\n".join(lines))) > 1:
            return f"'{name.group(1)}' is used elsewhere in the file"
    elif cat == "path" and not FILE_ACCESS.search(near if f.line == f.end_line else exact):
        return "no file or path operation on these lines"
    elif cat == "eval" and not re.search(r"\beval\(|\bexec\(|Function\(", near):
        return "no eval/exec on these lines"
    return None


def _path_from_input(near: str) -> bool:
    """A variable joined to a folder or opened directly, with nothing on these lines that cleans it."""
    if re.search(r"basename|realpath|resolve\(|abspath|commonpath|is_relative_to|secure_filename|normalize", near):
        return False
    return bool(re.search(r"(?:path\.join|path\.resolve|filepath\.Join|File\.join|Paths\.get)\([^()\n]*,\s*[a-z_]\w*\s*\)", near))


POSITIVE = {
    "path": _path_from_input,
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


EMPTY_WORDS = {"missing", "potential", "possible", "without", "error", "errors", "check", "checks", "function", "value", "values", "wrong", "incorrect", "issue", "problem", "never", "could"}


def _covered(f: Finding, findings: list[Finding]) -> Finding | None:
    cat = category(f)
    words = set(re.findall(r"[a-z]{5,}", f.title.lower())) - EMPTY_WORDS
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
        if cat == "other" and gcat == "other" and len(words & (theirs := set(re.findall(r"[a-z]{5,}", g.title.lower())) - EMPTY_WORDS)) >= min(2, len(words), len(theirs) or 9):
            return g
    return None


DEF = re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:pub\s+)?(?:async\s+)?(?:def|function|func|fn|sub)\s+(?:\([^)]*\)\s*)?(\w+)|"
                 r"^\s*(?:public|private|protected|static|\w+[\w<>\[\], ]*)\s+(\w+)\s*\([^;]*\)\s*\{?\s*$", re.M)


# "return round(x)" looks like "type name(...)" to the pattern above
NOT_DEF = re.compile(r"^\s*(?:return|await|yield|raise|throw|new|else|elif|assert|del|not|in|and|or|print|case|delete|typeof)\b")


def _functions(code: str) -> dict[str, tuple[int, int]]:
    """name -> (first line, last line), found with simple patterns for common languages."""
    lines = code.split("\n")
    starts = []
    for i, line in enumerate(lines, start=1):
        m = DEF.match(line)
        if m and not NOT_DEF.match(line):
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


OPINION = "a model (not a check) blames the code for the failing test"


def attach_test_evidence(findings: list[Finding], tests: list[TestResult], test_source: str, code: str) -> None:
    """A failing test without a line number becomes evidence on the finding about the same function and issue."""
    funcs = _functions(code)
    for t in tests:
        if t.ok or t.outcome not in ("source_bug", "suspected_bug"):
            continue
        if any(t.name in f.evidence for f in findings):
            continue
        proof = t.outcome == "source_bug"
        body = _test_body(test_source, t.name)
        called = [n for n in funcs if re.search(rf"\b{re.escape(n)}\s*\(", body)]
        words = set(re.findall(r"[a-z]{4,}", (t.name + " " + t.error).lower().replace("_", " ")))
        best, best_score = None, 0
        for f in findings:
            if not proof and f.status == "confirmed":
                continue                               # an opinion adds nothing to a finding that is already proven
            inside = any(funcs[n][0] <= f.line <= funcs[n][1] for n in called)
            if not inside:
                continue
            text = f"{f.title} {f.message}".lower()
            score = sum(1 for w in words if w in text) + 1
            if t.expects == "exception" and category(f) in ("validation", "balance"):
                score += 1                             # "must raise for this input" is what a missing check means
            if score > best_score:
                best, best_score = f, score
        if best is not None and best_score > 1:
            note = f"failing test {t.name}: {t.error}" if proof else f"{OPINION} {t.name}: {t.error[:200]}"
            best.evidence = (best.evidence + "; " if best.evidence else "") + note
            if proof:
                best.status = "confirmed"


def unreported_test_failures(findings: list[Finding], tests: list[TestResult], test_source: str,
                             code: str) -> list[Finding]:
    """Proven failures (outcome source_bug) that no finding mentions become findings on the function the test calls.
    Laptop run 2026-12-07: two failing tests proved the page() off-by-one, but the critic reported nothing there."""
    funcs = _functions(code)
    by_func: dict[str, list[TestResult]] = {}
    for t in tests:
        if t.ok or t.outcome != "source_bug" or any(t.name in f.evidence for f in findings):
            continue                          # a model's opinion about a test (suspected_bug) is no finding of its own
        body = _test_body(test_source, t.name)
        called = [n for n in funcs if re.search(rf"\b{re.escape(n)}\s*\(", body)]
        if len(called) == 1:                  # only when it is unambiguous which function the test proves wrong
            by_func.setdefault(called[0], []).append(t)
    out = []
    for name, ts in by_func.items():
        start, end = funcs[name]
        lines = code.split("\n")
        while end > start and not lines[end - 1].strip():   # no trailing blank lines in the fix target
            end -= 1
        line, end_line = (start, end) if end - start <= 15 else (start, start)
        first = ts[0]
        why = f" ({first.reason})" if first.reason else ""
        out.append(Finding(
            agent="Test runner", line=line, end_line=end_line, severity="medium",
            title=f"{name}() fails {len(ts)} generated test{'s' if len(ts) > 1 else ''}",
            message=f"{first.name}: {first.error[:200]}{why}",
            evidence="; ".join(f"failing test {t.name}: {t.error[:200]}" for t in ts),
            status="confirmed", confidence="high", rule_id="sandbox-test"))
    return out


def summarize(findings: list[Finding], rejected: int, tests: list[TestResult]) -> str:
    """A summary built only from verified findings, so it can never repeat a rejected claim."""
    proven = [f for f in findings if f.status in ("confirmed", "supported")]
    ideas = len(findings) - len(proven)
    if not proven:
        text = "No problems found." if not ideas else "No verified problems found."
    else:
        counts = {s: sum(f.severity == s for f in proven) for s in ("critical", "high", "medium", "low", "info")}
        parts = [f"{n} {s}" for s, n in counts.items() if n]
        top = [f.title for f in proven[:3]]
        text = f"{len(proven)} verified issue{'s' if len(proven) != 1 else ''} ({', '.join(parts)}). Most important: " + "; ".join(top) + "."
    if ideas:
        text += f" {ideas} more AI claim{'s are' if ideas != 1 else ' is'} not proven."
    bugs = [t for t in tests if t.outcome == "source_bug"]
    bad = [t for t in tests if t.outcome in ("suspected_bug", "invalid_test", "ambiguous_spec", "flaky", "inconclusive")]
    if bugs:
        text += f" {len(bugs)} generated test{'s' if len(bugs) != 1 else ''} failed because of the code, confirming real bugs."
    if bad:
        text += f" {len(bad)} failing test{'s were' if len(bad) != 1 else ' was'} judged invalid or inconclusive and not used as proof."
    if rejected:
        text += f" The verifier rejected {rejected} AI claim{'s' if rejected != 1 else ''} the code does not support."
    return text


TOOL_AGENTS = ("Static:", "Quality:")
CRITIC = "Critic"
FILE_WIDE = {"typehint"}      # one finding for the whole file: the line it is reported on says nothing


def disown(kept: list[Finding]) -> list[Finding]:
    """The critic names the agent of every finding it keeps. A tool's name there is a copy, not the tool's own finding,
    so it gets the critic's name: the verifier checks it like any model claim and its severity cannot pass as the tool's."""
    for f in kept:
        if f.agent.startswith(TOOL_AGENTS):
            f.agent = CRITIC
    return kept


def not_reported(kept: list[Finding], raw: list[Finding], facts: list[Finding], tests: list[TestResult]) -> list[Finding]:
    """Findings the critic added itself. It judges findings, it does not report new ones: every kept finding must come
    from its own raw finding, repeat a tool fact, or describe a failing test that proved a bug."""
    proven = [t.name for t in tests if not t.ok and t.outcome == "source_bug"]
    free, open_ = list(raw), []
    for f in kept:
        source = _covered(f, free)
        if source is not None:
            free.remove(source)
        elif _covered(f, facts) is None and not any(n in f.evidence or n in f.title for n in proven):
            open_.append(f)
    added = []
    for f in open_:                                    # reworded: same place, other words
        source = next((g for g in free if g.line - 2 <= f.end_line and f.line <= g.end_line + 2), None)
        if source is not None:
            free.remove(source)
        else:
            added.append(f)
    return added


NIT_KINDS = {"slop", "typehint", "unused", "complexity", "deadcode", "strbuild"}


def may_remove(f: Finding, others: list[Finding], proof: str, code: str) -> str:
    """Whether the critic's wish to remove a finding counts: "" when it does not, otherwise the ground.

    The critic is a model too. It may remove a repetition of a finding that stays, a minor remark, or a finding it
    disproves with a line of the same function that is not the reported line itself (the check that is there after all, the
    bound parameter, the `await`). An opinion ("not proven by the code") removes nothing: a missing check cannot be quoted."""
    kind = category(f)
    if any(g is not f and category(g) == kind and g.line <= f.end_line + 2 and f.line <= g.end_line + 2 for g in others):
        return "repeats another finding"
    if kind in NIT_KINDS or f.severity in ("low", "info"):
        return "a minor remark"
    from core.agents import anchor_line
    lines = code.rstrip("\n").split("\n")
    if len(re.sub(r"\s", "", proof)) < 8:
        return ""
    at = anchor_line(proof, f.line, lines)
    if at is None or f.line <= at <= f.end_line:
        return ""
    owner = next(((a, b) for a, b in _functions(code).values() if a <= f.line <= b), (f.line - 15, f.end_line + 15))
    return f"line {at} disproves it" if owner[0] - 6 <= at <= owner[1] else ""


def _backed(f: Finding) -> bool:
    """A tool's finding, also when it carries an agent's wording after protect()."""
    return f.agent.startswith(TOOL_AGENTS) or f.rule_id not in ("", "sandbox-test")


def _subject(f: Finding) -> set[str]:
    """The words that say what a finding is about, shortened so that "unchecked" and "checks" meet."""
    words = re.findall(r"[a-z]{4,}", re.sub(r"[_./]", " ", f"{f.title} {f.message}".lower()))
    return {w[:5] for w in words if w not in EMPTY_WORDS and w not in ("line", "lines", "with", "from", "that", "this", "which", "when", "every", "each", "user", "users", "request", "requests")}


def same_problem(findings: list[Finding], code: str) -> list[Finding]:
    """Findings of different agents about one problem become one. The bug hunter and the security agent both see the missing
    check in delete(), on the decorator and on the query: the reader wants it once.

    One problem: the same kind in the same function (at most 40 lines apart), or nearly the same words within 8 lines. The more
    severe finding stays, then the one with the better anchor (its own quote); the other lines are named in the evidence."""
    from core.policy import SEV_ORDER
    spans = list(_functions(code).values())

    def owner(f: Finding) -> tuple[int, int] | None:
        return next(((a, b) for a, b in reversed(spans) if a <= f.line <= b), None)
    out: list[Finding] = []
    for f in sorted(findings, key=lambda f: (f.status not in ("confirmed", "supported"), SEV_ORDER[f.severity], bool(f.evidence.startswith("question")), f.line)):
        kind, words = category(f), _subject(f)
        twin = None
        for g in out:
            gap = max(f.line - g.end_line, g.line - f.end_line, 0)
            theirs = _subject(g)
            shared = len(words & theirs) / max(1, min(len(words), len(theirs)))
            same_kind = kind == category(g)
            if same_kind and kind != "other" and kind in OWN_KINDS and gap <= 40 and (gap <= 3 or owner(f) is not None and owner(f) == owner(g)) and shared >= 0.2 \
                    or gap <= 8 and shared >= (0.35 if same_kind else 0.5):
                twin = g
                break
        if twin is None:
            out.append(f)
            continue
        if 0 < abs(f.line - twin.line) <= 6 and (kind in OWN_KINDS or not (twin.fix.strip() or f.fix.strip())):
            twin.fix = ""                              # it replaced other lines than the remark now covers
            twin.line, twin.end_line = min(f.line, twin.line), max(f.end_line, twin.end_line)      # one remark on the lines of both
        elif f.line != twin.line:
            note = f"also reported by {f.agent} at line {f.line}"
            twin.evidence = f"{twin.evidence}; {note}" if twin.evidence else note
        if not twin.fix.strip() and f.fix.strip() and (f.line, f.end_line) == (twin.line, twin.end_line):
            twin.fix = f.fix
    return out


def dedupe(findings: list[Finding]) -> list[Finding]:
    """Last step before the result (after policy.apply, which sets category and CWE): one finding per problem.

    Two findings are the same when they have the same category or CWE and the same lines (for a tool and an AI finding,
    overlapping lines are enough), or when the category describes the whole file. The tool's finding is kept, then the
    better proven one. Two tool findings are never merged here (static._dedupe did that)."""
    def rank(f: Finding) -> tuple[int, int]:
        return (0 if _backed(f) else 1, ("confirmed", "supported", "unverified", "rejected").index(f.status))

    out: list[Finding] = []
    for f in sorted(findings, key=rank):
        tool = _backed(f)
        names = set(re.findall(r"'([\w.]+)'", f.title))
        twin = None
        for g in out:
            g_tool = _backed(g)
            if tool and g_tool:
                continue
            same_kind = (f.category == g.category and f.category != "other") or bool(f.cwe and f.cwe == g.cwe)
            other = set(re.findall(r"'([\w.]+)'", g.title))
            if not same_kind or names and other and not names & other:
                continue
            same_place = (f.line, f.end_line) == (g.line, g.end_line)
            overlap = g_tool and g.line <= f.end_line and f.line <= g.end_line
            if same_place or overlap or f.category in FILE_WIDE:
                twin = g
                break
        if twin is None:
            out.append(f)
            continue
        if f.evidence and f.evidence not in twin.evidence:
            twin.evidence = f"{twin.evidence}; {f.evidence}" if twin.evidence else f.evidence
        if f.fix.strip() and not twin.fix.strip() and (f.line, f.end_line) == (twin.line, twin.end_line):
            twin.fix = f.fix
    from core.policy import SEV_ORDER
    return sorted(out, key=lambda f: (SEV_ORDER[f.severity], f.line))


def protect(kept: list[Finding], static: list[Finding], tests: list[TestResult], code: str,
            test_source: str = "") -> list[Finding]:
    """Facts the critic may not drop: static-tool findings and failing tests with a line number."""
    out = list(kept)
    for f in static:
        match = _covered(f, out)
        if match is None:
            out.append(f)
        elif match.agent.startswith(TOOL_AGENTS) or match.rule_id == f.rule_id:
            if f.evidence not in match.evidence:      # already a tool fact: only add the evidence
                match.evidence = f"{match.evidence}; {f.evidence}" if match.evidence else f.evidence
        else:
            # The critic restated a tool fact. The tool's facts win (exact lines, tool name, rule, status, CWE): a
            # small model stretched spans by a line and relabelled ruff findings "Performance · unverified", which
            # broke the fix patches (laptop run, 2026-12-07). The critic may only contribute wording and a fix that
            # targets exactly the same lines.
            same_span = (match.line, match.end_line) == (f.line, f.end_line)
            # A wider span is kept only when the critic's fix replaces exactly those lines (e.g. a parameterized query
            # rewriting the SQL line and the execute line). A 1-line fix over 2 lines is the stretched-span bug.
            span = match.end_line - match.line + 1
            wider_ok = (bool(match.fix.strip()) and match.line <= f.line and match.end_line >= f.end_line and span <= 4
                        and len(match.fix.rstrip("\n").split("\n")) == span)
            if wider_ok:
                same_span = True
            if not match.evidence or match.evidence in f.evidence:
                evidence = f.evidence
            elif f.evidence in match.evidence:
                evidence = match.evidence
            else:
                evidence = f"{f.evidence}; {match.evidence}"
            restated = match.title.strip().lower() == f.title.strip().lower() or match.agent == CRITIC   # not found independently
            merged = match.model_copy(update={
                "line": match.line if wider_ok else f.line, "end_line": match.end_line if wider_ok else f.end_line,
                "quote": f.quote or match.quote, "status": f.status,
                # a tool's severity never depends on a model: the same division by zero was HIGH in two laptop runs and
                # MEDIUM in the third, because the critic's rating replaced the rule's
                "severity": f.severity,
                "confidence": f.confidence, "rule_id": f.rule_id, "cwe": f.cwe or match.cwe,
                "owasp": f.owasp or match.owasp, "evidence": evidence, "agent": f.agent if restated else match.agent,
                "fix": f.fix or (match.fix if same_span else "")})
            out[next(i for i, g in enumerate(out) if g is match)] = merged
    n = len(code.rstrip("\n").split("\n"))
    for t in tests:
        if t.ok or t.outcome != "source_bug":
            continue
        m = testcheck.LOCATION.search(t.error)         # not "(<string>, line 1)", which is a place inside the text eval() got
        if not m:
            continue
        ln = min(max(1, int(m.group(1) or m.group(2))), n)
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
        out.extend(unreported_test_failures(out, tests, test_source, code))
    from core.policy import SEV_ORDER
    return sorted(out, key=lambda f: (SEV_ORDER[f.severity], f.line))


# words in a finding title that name a concrete input case a generated test can exercise
CASE_WORDS = {"empty", "none", "null", "negative", "zero", "tie", "ties", "overflow",
              "unicode", "whitespace"}
AI_ONLY = ("Static:", "Quality:", "Test runner")


def settle_unproven(findings: list[Finding], tests: list[TestResult], test_source: str,
                    code: str) -> tuple[list[Finding], list[RemovedFinding]]:
    """Run AFTER policy.apply (which clamps severity per category). For AI findings nothing supports:

    - removed, when a PASSING generated test calls the same function with the input case the title names
      ("Empty List Handling" in top_customers() vs a passing test_top_customers_empty_orders_list);
    - otherwise kept, one severity level lower (never below low), with a note saying why.

    Laptop run 2026-12-09: two such findings stayed at medium although passing tests contradicted them.
    Findings from tools and tests, and supported or confirmed ones, are never touched."""
    from core.policy import LEVELS, SEV_ORDER
    funcs = _functions(code)
    passed = [t for t in tests if t.ok and t.outcome == "passed"]
    kept, removed = [], []
    for f in findings:
        if f.status != "unverified" or f.agent.startswith(AI_ONLY):
            kept.append(f)
            continue
        owners = [n for n, (a, b) in funcs.items() if a <= f.line <= b or a <= f.end_line <= b]
        cases = set(re.findall(r"[a-z]+", f.title.lower())) & CASE_WORDS
        proof = None
        if owners and cases:
            for t in passed:
                words = set(t.name.lower().split("_"))
                body = _test_body(test_source, t.name) if test_source else ""
                calls = any(n in t.name or re.search(rf"\b{re.escape(n)}\s*\(", body) for n in owners)
                if calls and words & cases:
                    proof = t
                    break
        if proof is not None:
            removed.append(RemovedFinding(agent=f.agent, title=f.title,
                                          reason=f"rejected: passing test {proof.name} exercises this case in "
                                                 f"{owners[0]}() and the code handles it"))
            continue
        lower = LEVELS[min(SEV_ORDER[f.severity] + 1, SEV_ORDER["low"])]
        if lower != f.severity and SEV_ORDER[f.severity] < SEV_ORDER["low"]:
            note = f"unproven: no tool, test or code pattern supports it, so severity lowered from {f.severity}"
            f.evidence = f"{f.evidence}; {note}" if f.evidence else note
            f.severity = lower
        kept.append(f)
    return sorted(kept, key=lambda x: (SEV_ORDER[x.severity], x.line)), removed
