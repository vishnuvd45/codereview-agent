"""Fix agent and regression validation.

For each verified finding (status confirmed or supported), at most FIX_MAX_FINDINGS per review:

1. Candidate patch. Deterministic first: if the review already carries a replacement for the finding's lines
   (written by a specialist or the critic), that is tried first with no model call. Otherwise, or when it fails,
   the fix agent (role "fix", routed to the large tier in standard/deep) writes a minimal replacement with an
   explanation and a regression-risk estimate.
2. Regression validation in an isolated copy (the patch is applied to an in-memory copy; tests and tools run in
   throw-away temp folders, never in the user's repository):
   - the patched file must still parse (Python) and load (sandbox "load file" phase)
   - static analysis + code-quality checks run before and after; new findings are regressions
   - the generated tests run on the patched copy; a test that passed before and fails now is a regression
3. Verdict:
   verified    a test that failed because of the code (outcome source_bug, linked to the finding) now passes,
               or the static rule behind the finding no longer fires; and no regression appeared
   failed      the patch did not apply, did not parse/load, broke a test, introduced a finding, or the linked
               test still fails
   unverified  nothing broke, but no test or tool rule could prove the fix
4. A failed attempt is fed back to the fix agent with the evidence, up to FIX_MAX_ITERATIONS (default 3) attempts.

Approval is a separate human step (API/UI). Nothing here writes to any repository.
"""
import difflib
import logging
import re
from collections import Counter
from typing import Callable

from core import policy, quality, sandbox, static, testcheck
from core.agents import _clean_fix
from core.models import Finding, Fix, FixCheck, FixSuggestion, TestResult

log = logging.getLogger(__name__)
RISK_ORDER = {"low": 0, "medium": 1, "high": 2}
SKIP_CATEGORIES = {"typehint", "complexity"}  # file-wide or design-level: not a minimal patch
MAX_SPAN = 15


# ---------------- patch helpers ----------------

def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" \t"))


def reindent(replacement: str, original: list[str]) -> str:
    """Small models often drop the leading indentation. Shift the block so its first line matches the original."""
    lines = replacement.split("\n")
    first = next((l for l in lines if l.strip()), "")
    orig_first = next((l for l in original if l.strip()), "")
    missing = _indent(orig_first) - _indent(first)
    if missing <= 0 or not first:
        return replacement
    pad = orig_first[:missing] if orig_first[:missing].strip() == "" else " " * missing
    return "\n".join(pad + l if l.strip() else l for l in lines)


def apply_patch(code: str, line: int, end_line: int, replacement: str) -> str:
    lines = code.rstrip("\n").split("\n")
    if not (1 <= line <= end_line <= len(lines)):
        raise ValueError(f"lines {line}-{end_line} are outside the file (1-{len(lines)})")
    new = lines[:line - 1] + replacement.split("\n") + lines[end_line:]
    return "\n".join(new) + "\n"


def sort_direction_repair(code: str, language: str) -> str:
    """The file with only the proven sort-direction defects corrected ("" when there are none). Needs no test and no
    model: the rule compares the function's name/docstring with its own sorted() call."""
    if language != "python":
        return ""
    found = [f for f in static.sort_direction(code) if f.fix]
    for f in found:
        code = apply_patch(code, f.line, f.end_line, f.fix)
    return code if found else ""


def unified_diff(filename: str, before: str, after: str) -> str:
    name = filename.replace("\\", "/")
    return "".join(difflib.unified_diff(before.splitlines(keepends=True), after.splitlines(keepends=True),
                                        fromfile=f"a/{name}", tofile=f"b/{name}", n=3))


def syntax_error(code: str, language: str) -> str:
    if language != "python":
        return ""  # other languages: the sandbox "load file" phase compiles/loads the patched copy
    try:
        compile(code, "target.py", "exec")
        return ""
    except SyntaxError as e:
        return f"SyntaxError: {e.msg} (line {e.lineno})"


# ---------------- facts before/after ----------------

def facts(filename: str, language: str, code: str) -> list[Finding]:
    found, _ = static.analyze(filename, language, code)
    q, _ = quality.analyze(code, language)
    return found + q


def signature(f: Finding) -> str:
    """Identity of a tool finding that survives line shifts: rule id, or tool + title without numbers."""
    return f.rule_id or f"{f.agent}|{re.sub(r'[0-9]+', '#', f.title.lower())}"


def new_findings(before: list[Finding], after: list[Finding]) -> list[Finding]:
    have = Counter(signature(f) for f in before)
    out = []
    for f in after:
        s = signature(f)
        if have[s] > 0:
            have[s] -= 1
        else:
            out.append(f)
    return out


def related_facts(finding: Finding, before: list[Finding]) -> list[Finding]:
    """Tool findings that back this finding: same lines and same kind of problem (or the finding itself)."""
    from core.verify import category
    cat = finding.category if finding.category != "other" else category(finding)
    out = []
    for f in before:
        overlap = f.line <= finding.end_line and f.end_line >= finding.line
        if not overlap:
            continue
        if finding.agent.startswith(("Static:", "Quality:")) and signature(f) == signature(finding):
            out.append(f)
        elif cat != "other" and category(f) == cat:
            out.append(f)
    return out


def target_resolved(finding: Finding, before: list[Finding], after: list[Finding], new_end: int) -> bool | None:
    """True when every tool rule behind the finding stopped firing in the patched region; None if no rule backs it."""
    backing = related_facts(finding, before)
    if not backing:
        return None
    sigs = {signature(f) for f in backing}
    lo, hi = finding.line - 1, new_end + 1
    still = [f for f in after if signature(f) in sigs and f.line <= hi and f.end_line >= lo]
    return not still


# ---------------- tests before/after ----------------

def linked_tests(finding: Finding, tests: list[TestResult]) -> list[str]:
    """Failing tests that prove this finding (source_bug outcome, named in its evidence)."""
    return [t.name for t in tests if not t.ok and t.outcome == "source_bug" and t.name in (finding.evidence or "")]


def _counts(results: list[TestResult]) -> dict[str, int]:
    ran = [r for r in results if r.name not in sandbox.PHASES]
    return {"ran": len(ran), "passed": sum(r.ok for r in ran), "failed": sum(not r.ok for r in ran)}


def usable(results: list[TestResult]) -> bool:
    return bool(results) and not any(r.name in sandbox.PHASES for r in results)


# ---------------- risk ----------------

SIGNATURE_LINE = re.compile(r"^\s*(def |async def |class |function |func |public |private |protected |export )")


def heuristic_risk(original: list[str], replacement: str) -> str:
    rep = replacement.split("\n")
    changed = sum(1 for l in difflib.ndiff(original, rep) if l[:2] in ("+ ", "- "))
    if any(SIGNATURE_LINE.match(l) for l in original) and \
            [l.strip() for l in original if SIGNATURE_LINE.match(l)] != [l.strip() for l in rep if SIGNATURE_LINE.match(l)]:
        return "high"  # a public signature changed
    if changed > 10 or abs(len(rep) - len(original)) > 6:
        return "high"
    if changed > 4:
        return "medium"
    return "low"


def combine_risk(*risks: str) -> str:
    return max((r for r in risks if r in RISK_ORDER), key=RISK_ORDER.get, default="medium")


# ---------------- validation ----------------

def validate(*, filename: str, language: str, code: str, finding: Finding, replacement: str,
             before_facts: list[Finding], tests_before: list[TestResult], test_source: str,
             repo_dir: str | None, iteration: int, source: str) -> tuple[FixCheck, str]:
    """Applies the patch to a copy and compares tests and static analysis before/after. Returns (check, patched)."""
    chk = FixCheck(iteration=iteration, source=source)
    try:
        patched = apply_patch(code, finding.line, finding.end_line, replacement)
    except ValueError as e:
        chk.patch_applies, chk.verdict = False, "failed"
        chk.errors.append(str(e))
        return chk, code
    if patched == code:
        chk.patch_applies, chk.verdict = False, "failed"
        chk.errors.append("the patch changes nothing")
        return chk, code
    err = syntax_error(patched, language)
    if err:
        chk.syntax_ok, chk.verdict = False, "failed"
        chk.errors.append(f"patched file does not parse: {err}")
        return chk, patched
    new_end = finding.line + len(replacement.split("\n")) - 1
    after_facts = facts(filename, language, patched)
    chk.new_findings = [f"L{f.line} {f.title} ({f.rule_id or f.agent})" for f in new_findings(before_facts, after_facts)]
    chk.target_resolved = target_resolved(finding, before_facts, after_facts, new_end)
    linked = linked_tests(finding, tests_before)
    if test_source and usable(tests_before) and sandbox.mode_for(language) != "off":
        module = filename.replace("\\", "/").rsplit("/", 1)[-1].rsplit(".", 1)[0]
        tests_src = testcheck.prepare_python(patched, test_source)[0] if language == "python" else test_source
        try:
            report = sandbox.run_tests_report(patched, tests_src, repo_dir, module, language=language)
            after = report.results
        except RuntimeError as e:
            after = []
            chk.errors.append(f"tests on the patched copy: {str(e)[:200]}")
        chk.tests_before = _counts(tests_before)
        if after and not usable(after):
            phase = next(r for r in after if r.name in sandbox.PHASES)
            chk.errors.append(f"patched copy fails at '{phase.name}': {phase.error[:200]}")
            chk.verdict = "failed"
            return chk, patched
        chk.tests_after = _counts(after)
        was = {t.name: t.ok for t in tests_before}
        now = {t.name: t.ok for t in after}
        chk.fixed_tests = [n for n, ok in was.items() if not ok and now.get(n)]
        chk.broken_tests = [n for n, ok in was.items() if ok and n in now and not now[n]]
        still = [n for n in linked if not now.get(n)]
        if still:
            errs = {t.name: t.error for t in after}
            chk.errors += [f"linked test {n} still fails: {errs.get(n, 'not run')[:160]}" for n in still]
    elif linked:
        chk.errors.append("tests cannot run (sandbox off), so the linked failing test could not be re-run")
    if chk.broken_tests:
        chk.errors.append("tests that passed before now fail: " + ", ".join(chk.broken_tests))
    if chk.new_findings:
        chk.errors.append("new static findings after the patch: " + "; ".join(chk.new_findings[:5]))
    if chk.target_resolved is False:
        chk.errors.append("the tool rule behind the finding still fires on the patched lines")
    proved_by_test = bool(linked) and all(n in chk.fixed_tests for n in linked)
    if chk.broken_tests or chk.new_findings or chk.target_resolved is False or \
            (linked and chk.tests_after and not proved_by_test):
        chk.verdict = "failed"
    elif proved_by_test or chk.target_resolved:
        chk.verdict = "verified"
    else:
        chk.verdict = "unverified"
    return chk, patched


# ---------------- agent loop ----------------

def candidates(findings: list[Finding], tests: list[TestResult], limit: int, code: str = "") -> list[Finding]:
    """Verified findings worth a minimal patch, most valuable first: proven by a test, then severity.

    `limit` caps the findings that may need the fix MODEL. Findings with a fix written by code (a tool's suggestion
    or `deterministic_fix`) cost no model call and are added on top, at most `limit` of them. Laptop run 2026-12-09:
    the sort-direction finding carried a ready `reverse=True` fix but was never tried, because three findings that
    needed the 3B fix model used up the limit."""
    from core.verify import category
    out = []
    for f in findings:
        cat = f.category if f.category != "other" else category(f)
        if f.status not in ("confirmed", "supported") or f.severity == "info" or cat in SKIP_CATEGORIES:
            continue
        if f.end_line - f.line + 1 > MAX_SPAN:
            continue
        out.append(f)
    out.sort(key=lambda f: (not linked_tests(f, tests), policy.SEV_ORDER[f.severity], f.line))
    free = [f for f in out if f.fix.strip() or (code and deterministic_fix(f, code))]
    paid = [f for f in out if f not in free]
    return (paid[:max(0, limit)] + free[:max(0, limit)]) if code else out[:max(0, limit)]


SQL_FSTRING = re.compile(r"""^(\s*)([A-Za-z_]\w*)\s*=\s*f(["'])(.*)\3\s*$""")
SQL_PLACEHOLDER = re.compile(r"""(['"]?)\{([A-Za-z_][\w.]*)\}\1""")
RETURN_DIV_LEN = re.compile(r"^(\s*)return (.+/\s*len\(([A-Za-z_]\w*)\))\s*$")


def deterministic_fix(finding: Finding, code: str) -> str:
    """A fix written by code for patterns with one standard repair, so no model call is needed (and a 3B model
    cannot delete the line after it, as it did three times on the laptop). Returns the replacement for the lines
    of `fix_span(finding)`, or "" when the pattern does not match exactly. The result is still validated like any
    other patch and still needs human approval.

    - SQL built with an f-string into a variable, then `.execute(var)`: plain string with placeholders and the
      values passed as parameters (`?`, or `%s` for psycopg/pymysql/MySQLdb code).
    - `return expr / len(x)` with no empty check: `... if x else 0`.
    """
    from core.verify import category
    if not code:
        return ""
    cat = finding.category if finding.category != "other" else category(finding)
    lines = code.rstrip("\n").split("\n")
    span = fix_span(finding, code)
    if not (1 <= span.line <= span.end_line <= len(lines)):
        return ""
    block = lines[span.line - 1:span.end_line]
    if cat == "sql" and len(block) == 2:
        m = SQL_FSTRING.match(block[0])
        if not m or not re.search(rf"\.execute\(\s*{re.escape(m.group(2))}\s*\)", block[1]):
            return ""
        indent, var, quote, body = m.groups()
        names = [p.group(2) for p in SQL_PLACEHOLDER.finditer(body)]
        if not names or "{" in SQL_PLACEHOLDER.sub("", body) or "}" in SQL_PLACEHOLDER.sub("", body):
            return ""                       # format specs or expressions: not a pattern with one safe rewrite
        mark = "%s" if re.search(r"\b(psycopg2?|pymysql|MySQLdb)\b", code) else "?"
        sql = SQL_PLACEHOLDER.sub(mark, body)
        params = "(" + ", ".join(names) + ("," if len(names) == 1 else "") + ")"
        call = re.sub(rf"\.execute\(\s*{re.escape(var)}\s*\)", f".execute({var}, {params})", block[1], count=1)
        return f"{indent}{var} = {quote}{sql}{quote}\n{call}"
    if cat in ("divzero", "emptycrash") and len(block) == 1:
        m = RETURN_DIV_LEN.match(block[0])
        if m and " if " not in m.group(2):
            return f"{m.group(1)}return {m.group(2)} if {m.group(3)} else 0"
    return ""


INJECTION = ("sql", "command", "path")
ASSIGN = re.compile(r"^\s*([A-Za-z_]\w*)\s*(?::[^=]+)?=(?!=)")


def fix_span(finding: Finding, code: str) -> Finding:
    """The lines a patch may replace. For an injection finding on a line that builds a query/command into a
    variable, the span grows to the line (≤3 below, same block) that uses the variable: the fix must change both
    (laptop: bandit B608 flags `query = f"..."` on line 12, the fix also needs `db.execute(query, (id,))` on line 13,
    so three 1-line attempts could never pass)."""
    from core.verify import category
    cat = finding.category if finding.category != "other" else category(finding)
    if cat not in INJECTION:
        return finding
    lines = code.rstrip("\n").split("\n")
    m = ASSIGN.match(lines[finding.end_line - 1]) if finding.end_line <= len(lines) else None
    if not m:
        return finding
    var, indent = m.group(1), _indent(lines[finding.end_line - 1])
    for i in range(finding.end_line, min(finding.end_line + 3, len(lines))):
        text = lines[i]
        if text.strip() and _indent(text) < indent:
            break                                   # left the block
        if re.search(rf"\b{re.escape(var)}\b", text):
            return finding.model_copy(update={"end_line": i + 1})
    return finding


def fix_id(finding: Finding) -> str:
    return "FX-" + (finding.id[3:] if finding.id.startswith("CR-") else re.sub(r"\W", "", finding.title)[:8].upper())


def propose(*, filename: str, language: str, code: str, finding: Finding, tests: list[TestResult],
            test_source: str, repo_dir: str | None, before_facts: list[Finding],
            client: Callable[[], object] | None, max_iterations: int = 3,
            log_fn: Callable[[str, str], None] = lambda m, l: None) -> Fix:
    """Generates and verifies a fix for one finding (≤ max_iterations attempts, errors fed back)."""
    from core import prompts
    rule_fix = deterministic_fix(finding, code)   # computed on the finding as reported (it applies fix_span itself)
    finding = fix_span(finding, code)
    src = code.rstrip("\n").split("\n")
    original = src[finding.line - 1:finding.end_line]
    fx = Fix(id=fix_id(finding), finding_id=finding.id, finding_title=finding.title, line=finding.line,
             end_line=finding.end_line, original="\n".join(original), replacement="", diff="")
    history: list[tuple[str, FixCheck]] = []
    tried: set[str] = set()
    best: tuple[FixCheck, str, str, str, str] | None = None  # check, replacement, patched, explanation, risk
    for iteration in range(1, max(1, max_iterations) + 1):
        explanation, model_risk, source = "", "", "reviewer"
        if iteration == 1 and rule_fix:
            replacement, source = rule_fix, "rule"  # standard repair written by code: no model call
            explanation = "Standard repair for this pattern, written by code (no model call)."
        elif iteration == 1 and finding.fix and finding.fix.strip():
            replacement = finding.fix  # deterministic first: the review's own suggestion, no model call
            explanation = "Replacement suggested in the review for these lines."
        elif client is None:
            break
        else:
            source = "fix agent"
            cl = client()
            try:
                sug: FixSuggestion = cl.generate(prompts.fix_prompt(filename, language, code, finding, history),
                                                 FixSuggestion)
            except Exception as e:
                fx.checks.append(FixCheck(iteration=iteration, source=source, patch_applies=False, verdict="failed",
                                          errors=[f"fix agent failed: {str(e)[:200]}"]))
                fx.iterations = iteration
                log_fn(f"{fx.id}: fix agent failed: {str(e)[:150]}", "warn")
                break
            fx.model = getattr(cl, "model", "") or fx.model
            replacement = _clean_fix(sug.replacement, original)
            explanation, model_risk = sug.explanation.strip(), sug.regression_risk
        replacement = reindent(_clean_fix(replacement, original) or "", original)
        if not replacement.strip() or replacement in tried:
            chk = FixCheck(iteration=iteration, source=source, patch_applies=False, verdict="failed",
                           errors=["empty or repeated patch"])
            fx.checks.append(chk)
            fx.iterations = iteration
            history.append((replacement, chk))
            continue
        tried.add(replacement)
        chk, patched = validate(filename=filename, language=language, code=code, finding=finding,
                                replacement=replacement, before_facts=before_facts, tests_before=tests,
                                test_source=test_source, repo_dir=repo_dir, iteration=iteration, source=source)
        fx.checks.append(chk)
        fx.iterations = iteration
        history.append((replacement, chk))
        risk = combine_risk(heuristic_risk(original, replacement), model_risk)
        rank = {"verified": 2, "unverified": 1, "failed": 0}
        if best is None or rank[chk.verdict] > rank[best[0].verdict]:
            best = (chk, replacement, patched, explanation, risk)
        log_fn(f"{fx.id} attempt {iteration} ({source}): {chk.verdict}"
               + (f" — {'; '.join(chk.errors)[:180]}" if chk.errors else ""),
               "info" if chk.verdict != "failed" else "warn")
        if chk.verdict != "failed":
            break  # verified, or nothing more the evidence can tell the agent
    if best is None:
        fx.status = "failed"
        return fx
    chk, replacement, patched, explanation, risk = best
    fx.replacement, fx.explanation, fx.regression_risk = replacement, explanation, risk
    fx.end_line = finding.end_line
    fx.diff = unified_diff(filename, code, patched) if chk.patch_applies else ""
    fx.status = chk.verdict if chk.verdict in ("verified", "unverified") else "failed"
    if fx.status == "verified":
        linked = linked_tests(finding, tests)
        fx.verified_by = (f"failing test now passes: {', '.join(linked)}" if linked and all(n in chk.fixed_tests for n in linked)
                          else "static rule no longer fires") + "; no new findings, no broken tests"
    return fx
