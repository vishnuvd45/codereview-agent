"""Fix agent and regression validation.

For each verified finding (status confirmed or supported), at most FIX_MAX_FINDINGS per review:

0. Defect analysis (core/repairs.py): root cause, function, expected and existing behaviour, security impact. Findings
   that are not proven are never patched. When the correct behaviour is not documented, or the standard repair would be
   unsafe in this context, the agent abstains and says why.
1. Candidate patch. A standard repair written by code is tried first (no model call), then the replacement the review
   already carries, then the fix agent (role "fix", routed to the large tier in standard/deep).
   A patch that breaks a rejection rule (core/patchrules.py: deleted code, suppressed warnings, kept credentials, hidden
   errors, changed interfaces, new dependencies ...) fails, whatever the tests say. The same patch is never tried twice.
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
   After that the finding is reported as unresolved: it needs human review.

Approval is a separate human step (API/UI). Nothing here writes to any repository.
"""
import difflib
import logging
import re
from collections import Counter
from pathlib import Path
from typing import Callable

from core import patchrules, policy, quality, repairs, sandbox, static, testcheck, windows
from core.agents import _clean_fix
from core.models import Finding, Fix, FixCheck, FixEdit, FixSuggestion, TestResult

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


def patched_region(finding: Finding, code: str, patched: str) -> tuple[int, int]:
    """Where the finding's lines are in the patched file (an added import or guard moves them down)."""
    first, last = finding.line, finding.end_line
    lines: list[int] = []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, code.split("\n"), patched.split("\n"), autojunk=False).get_opcodes():
        lo, hi = max(i1 + 1, first), min(i2, last)
        if tag == "equal" and lo <= hi:
            lines += [lo - i1 + j1, hi - i1 + j1]
        elif tag != "equal" and (lo <= hi or (i1 == i2 and first <= i1 + 1 <= last)):
            lines += [j1 + 1, max(j1 + 1, j2)]
    return (min(lines), max(lines)) if lines else (first, last)


def target_resolved(finding: Finding, before: list[Finding], after: list[Finding], region: tuple[int, int]) -> bool | None:
    """True when every tool rule behind the finding stopped firing in the patched region; None if no rule backs it."""
    backing = related_facts(finding, before)
    if not backing:
        return None
    sigs = {signature(f) for f in backing}
    lo, hi = region[0] - 1, region[1] + 1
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


def _independent_tests(fixed: list[str], before: list[TestResult], finding: Finding, code: str, language: str) -> list[str]:
    """Tests of the finding's function that nobody could judge (no documentation parsed, no judge) and that a documented
    repair turned from failing to passing. Tests known to be invalid, ambiguous or flaky do not count."""
    if language != "python":
        return []
    from core import verify
    inside = [n for n, (a, b) in verify._functions(code).items() if a <= finding.line <= b]
    by = {t.name: t for t in before}
    return [n for n in fixed if by[n].outcome in ("inconclusive", "suspected_bug", "source_bug") and any(re.search(rf"(?:^|[.\s]){re.escape(i)}\b", by[n].target) for i in inside)]


# ---------------- validation ----------------

STAND_IN = "stand-in-value-set-by-the-sandbox"


def validate(*, filename: str, language: str, code: str, finding: Finding, replacement: str,
             before_facts: list[Finding], tests_before: list[TestResult], test_source: str,
             repo_dir: str | None, iteration: int, source: str, patched: str = "") -> tuple[FixCheck, str]:
    """Applies the patch to a copy and compares tests and static analysis before/after. Returns (check, patched).
    `patched`: the whole patched file, for repairs that change more than one place; else `replacement` is applied."""
    chk = FixCheck(iteration=iteration, source=source)
    if not patched:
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
    chk.rejected = patchrules.violations(code, patched, finding, language, replacement, _repo_modules(repo_dir))
    if chk.rejected:                                  # no test run can make up for a forbidden change
        chk.verdict = "failed"
        chk.errors += chk.rejected
        return chk, patched
    after_facts = facts(filename, language, patched)
    from core.verify import category
    if (finding.category if finding.category not in ("", "other") else category(finding)) == "command":
        # the right fix (an argument list, no shell) still starts a process, and bandit asks a human to look at every
        # process start: counted as "new findings", these notes made every shell-injection fix fail
        after_facts = [f for f in after_facts if f.rule_id not in policy.ADVISORY_RULES or f in before_facts]
    chk.new_findings = [f"L{f.line} {f.title} ({f.rule_id or f.agent})" for f in new_findings(before_facts, after_facts)]
    chk.target_resolved = target_resolved(finding, before_facts, after_facts, patched_region(finding, code, patched))
    env = {name: STAND_IN for name in patchrules.new_env_names(code, patched)}
    linked = linked_tests(finding, tests_before)
    if test_source and usable(tests_before) and sandbox.mode_for(language) != "off":
        module = filename.replace("\\", "/").rsplit("/", 1)[-1].rsplit(".", 1)[0]
        tests_src = testcheck.prepare_python(patched, test_source)[0] if language == "python" else test_source
        try:
            report = sandbox.run_tests_report(patched, tests_src, repo_dir, module, language=language, env=env)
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
    elif source == "rule" and (agreed := _independent_tests(chk.fixed_tests, tests_before, finding, code, language)):
        # the repair was derived from the documentation, the test was written without knowing it, and both agree
        chk.verdict, chk.proof = "verified", f"tests that failed before pass now: {', '.join(agreed)}"
    elif gone := repairs.defect_gone(finding, code, patched, language):
        chk.verdict, chk.proof = "verified", gone
    else:
        chk.verdict = "unverified"
    return chk, patched


def _repo_modules(repo_dir: str | None) -> set[str]:
    """Top-level modules and packages of the repository: importing them adds no dependency."""
    root = Path(repo_dir) if repo_dir else None
    if root is None or not root.is_dir():
        return set()
    return {p.stem for p in root.glob("*.py")} | {p.name for p in root.iterdir() if p.is_dir()}


def env_note(repo_dir: str | None, names: list[str]) -> str:
    """Start-up check for a repair that makes an environment variable required: is it configured anywhere?"""
    if not names:
        return ""
    note = f"The program does not start (or the function fails) until {', '.join(names)} is set."
    root = Path(repo_dir) if repo_dir else None
    if root is None or not root.is_dir():
        return note
    files = [root / n for n in (".env.example", ".env.sample", "docker-compose.yml", "docker-compose.yaml", "compose.yml", "Dockerfile")]
    present = [p for p in files if p.is_file()]
    missing = [n for n in names if not any(re.search(rf"\b{re.escape(n)}\b", p.read_text(encoding="utf-8", errors="ignore")) for p in present)]
    if missing and present:
        note += f" {', '.join(missing)} is not mentioned in {', '.join(p.name for p in present)}: add it there."
    return note


# ---------------- agent loop ----------------

MAX_REPAIRS = 8          # fixes written by code per review; each costs one sandbox run, no model call


def candidates(findings: list[Finding], tests: list[TestResult], limit: int, code: str = "", filename: str = "",
               language: str = "python", repo_dir: str | None = None) -> list[Finding]:
    """Verified findings worth a minimal patch, most valuable first: proven by a test, then severity.

    `limit` caps the findings that may need the fix MODEL. Findings with a fix written by code (a tool's suggestion
    or a standard repair) cost no model call and are added on top, at most MAX_REPAIRS of them (a reviewer model's own
    suggestion may still end at the fix model, so at most `limit` of those); so are findings the agent
    abstains from, which are reported with the reason (at most 10). Laptop run 2026-12-09: the sort-direction finding carried a ready
    `reverse=True` fix but was never tried, because three findings that needed the 3B fix model used up the limit."""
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
    if not code:
        return out[:max(0, limit)]
    decision = {id(f): repairs.analyze(f, code, language, filename or "file.py", repo_dir).decision for f in out}
    asks = [f for f in out if decision[id(f)] == "abstain"]
    free = [f for f in out if f not in asks and (f.fix.strip() or decision[id(f)] == "repair")]
    paid = [f for f in out if f not in asks and f not in free]
    by_code = [f for f in free if decision[id(f)] == "repair" or f.agent.startswith("Static:")]
    ideas = [f for f in free if f not in by_code]
    return (paid[:limit] + by_code[:MAX_REPAIRS] + ideas[:limit] + asks[:10]) if limit > 0 else []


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


UNRESOLVED = "unresolved, needs human review"


def propose(*, filename: str, language: str, code: str, finding: Finding, tests: list[TestResult],
            test_source: str, repo_dir: str | None, before_facts: list[Finding],
            client: Callable[[], object] | None, max_iterations: int = 3,
            log_fn: Callable[[str, str], None] = lambda m, l: None) -> Fix:
    """Generates and verifies a fix for one finding (≤ max_iterations distinct attempts, errors fed back), or abstains."""
    from core import prompts
    src = code.rstrip("\n").split("\n")
    fx = Fix(id=fix_id(finding), finding_id=finding.id, finding_title=finding.title, line=finding.line,
             end_line=finding.end_line, original="\n".join(src[finding.line - 1:finding.end_line]), replacement="", diff="")
    plan = repairs.analyze(finding, code, language, filename, repo_dir)
    fx.analysis = plan.text()
    if plan.decision == "abstain":
        fx.status, fx.reason = "abstained", plan.reason
        fx.explanation = f"No patch was written: {plan.reason}. A person has to decide."
        log_fn(f"{fx.id}: abstained — {plan.reason[:200]}", "info")
        return fx
    ready = repairs.Edit(*_cover(plan.edits, src)) if plan.decision == "repair" else None
    span = fix_span(finding, code)
    original = src[span.line - 1:span.end_line]
    history: list[tuple[str, FixCheck]] = []
    tried: set[str] = set()
    best: tuple[FixCheck, str, str, str, str] | None = None  # check, replacement, patched, explanation, risk
    for iteration in range(1, max(1, max_iterations) + 1):
        explanation, model_risk, source, patched = "", "", "reviewer", ""
        if iteration == 1 and ready:
            replacement, source, patched = ready.replacement, "rule", plan.patched   # written by code: no model call
            explanation, model_risk = plan.explanation, "medium" if plan.env else ""
        elif finding.fix and finding.fix.strip() and not any(c.source == "reviewer" for c in fx.checks):
            replacement = finding.fix  # the review's own suggestion, no model call
            explanation = "Replacement suggested in the review for these lines."
        elif client is None:
            break
        else:
            source = "fix agent"
            cl = client()
            wanted = _relevant_tests(plan.function, test_source, tests, language)

            def ask(listing: str, span: Finding = span, wanted: str = wanted) -> str:
                return prompts.fix_prompt(filename, language, code, span, history, plan.text(), wanted, listing)
            try:
                room = windows.capacity(cl) - windows.tokens(ask(""))
                sug: FixSuggestion = cl.generate(ask(windows.around(code, range(span.line - 8, span.end_line + 9), room)), FixSuggestion)
            except Exception as e:
                fx.checks.append(FixCheck(iteration=iteration, source=source, patch_applies=False, verdict="failed",
                                          errors=[f"fix agent failed: {str(e)[:200]}"]))
                fx.iterations = iteration
                log_fn(f"{fx.id}: fix agent failed: {str(e)[:150]}", "warn")
                break
            fx.model = getattr(cl, "model", "") or fx.model
            replacement = _clean_fix(sug.replacement, original)
            explanation, model_risk = sug.explanation.strip(), sug.regression_risk
        where = finding if source == "reviewer" else span
        if not patched:
            lines = src[where.line - 1:where.end_line]
            replacement = reindent(_clean_fix(replacement, lines) or "", lines)
            if replacement.strip():
                try:
                    patched = apply_patch(code, where.line, where.end_line, replacement)
                except ValueError:
                    patched = ""
        key = patchrules.equivalent_key(patched, language) if patched else ""
        empty = not replacement.strip() and source != "rule"           # a repair may delete a line (unused import)
        if empty or not patched or key in tried:
            chk = FixCheck(iteration=iteration, source=source, patch_applies=False, verdict="failed",
                           errors=["this patch does the same as an earlier, rejected attempt" if key in tried else "empty patch"])
            fx.checks.append(chk)
            fx.iterations = iteration
            history.append((replacement, chk))
            continue
        tried.add(key)
        chk, patched = validate(filename=filename, language=language, code=code, finding=finding,
                                replacement=replacement, before_facts=before_facts, tests_before=tests,
                                test_source=test_source, repo_dir=repo_dir, iteration=iteration, source=source, patched=patched)
        fx.checks.append(chk)
        fx.iterations = iteration
        history.append((replacement, chk))
        risk = combine_risk(heuristic_risk(src[where.line - 1:where.end_line], replacement) if source != "rule" else "low", model_risk)
        rank = {"verified": 2, "unverified": 1, "failed": 0}
        if best is None or rank[chk.verdict] > rank[best[0].verdict]:
            best = (chk, replacement, patched, explanation, risk)
            if source == "rule" and ready:
                fx.line, fx.end_line = ready.line, ready.end_line
            else:
                fx.line, fx.end_line = where.line, where.end_line
        log_fn(f"{fx.id} attempt {iteration} ({source}): {chk.verdict}"
               + (f" — {'; '.join(chk.errors)[:180]}" if chk.errors else ""),
               "info" if chk.verdict != "failed" else "warn")
        if chk.verdict != "failed":
            break  # verified, or nothing more the evidence can tell the agent
    if best is None:
        fx.status = "failed"
        fx.reason = UNRESOLVED + (f": {plan.reason}" if plan.reason else "")
        return fx
    chk, replacement, patched, explanation, risk = best
    fx.original = "\n".join(src[fx.line - 1:fx.end_line])
    fx.replacement, fx.explanation, fx.regression_risk = replacement, explanation, risk
    fx.diff = unified_diff(filename, code, patched) if chk.patch_applies else ""
    fx.edits = [FixEdit(line=e.line, end_line=e.end_line, replacement=e.replacement) for e in repairs.diff_edits(code, patched)]
    fx.requires_env = patchrules.new_env_names(code, patched)
    if note := env_note(repo_dir, fx.requires_env):
        fx.explanation = f"{fx.explanation} {note}".strip()
    fx.status = chk.verdict if chk.verdict in ("verified", "unverified") else "failed"
    if fx.status == "failed":
        fx.reason = f"{UNRESOLVED}: {len(fx.checks)} attempt(s) failed, last evidence: {'; '.join(chk.errors)[:200]}"
    if fx.status == "verified":
        linked = linked_tests(finding, tests)
        fx.verified_by = (f"failing test now passes: {', '.join(linked)}" if linked and all(n in chk.fixed_tests for n in linked)
                          else chk.proof or "static rule no longer fires") + "; no new findings, no broken tests"
    return fx


MAX_IDEAS = 6            # suggestions checked per review; each costs one run of the static tools, no model call


def settle_suggestions(findings: list[Finding], made: list[Fix], filename: str = "", language: str = "", code: str = "",
                       before_facts: list[Finding] | None = None) -> None:
    """Decides what stands next to each finding as its fix. `finding.fix` is only ever a replacement that was verified.
    Everything else a model or a tool suggested moves to `finding.idea`, and an idea that is wrong by itself (it does not
    parse, breaks a patch rule, adds a new tool finding or leaves the old one) is dropped.
    Laptop 2026-12-22: a shell-injection "fix" that still used shell=True was printed as the fix. Cloud run 2026-12-22:
    `if y == 0: return None; return x / y` (None for every other y) was printed for findings the fix step had not tried."""
    by = {fx.finding_id: fx for fx in made}
    checked = 0
    for f in findings:
        fx = by.get(f.id)
        raw, f.fix = f.fix, ""
        if fx:
            f.patch, f.fix_note = (fx.diff, fx.verified_by) if fx.status == "verified" else ("", fx.reason or "nothing could prove the patch")
        if fx and fx.status == "verified":
            if len(fx.edits) == 1 and (fx.edits[0].line, fx.edits[0].end_line) == (f.line, f.end_line):
                f.fix = fx.edits[0].replacement
            continue
        if fx and fx.status == "unverified" and fx.replacement.strip() and (fx.line, fx.end_line) == (f.line, f.end_line):
            f.idea = fx.replacement                    # nothing broke, but nothing could prove it either
            continue
        if fx and fx.status != "abstained" or not raw.strip() or f.category in ("deserialize", "hash") or f.status not in ("confirmed", "supported"):
            continue                                   # tried and not good enough, no small patch can be right, or the finding is not proven
        if not code:
            f.idea = raw
            continue
        if checked >= MAX_IDEAS:
            continue
        checked += 1
        lines = code.rstrip("\n").split("\n")[f.line - 1:f.end_line]
        replacement = reindent(_clean_fix(raw, lines) or "", lines)
        if not replacement.strip():
            continue
        if before_facts is None:
            before_facts = facts(filename, language, code)
        chk, _ = validate(filename=filename, language=language, code=code, finding=f, replacement=replacement, before_facts=before_facts,
                          tests_before=[], test_source="", repo_dir=None, iteration=1, source="reviewer")
        if chk.verdict != "failed":
            f.idea = replacement


def _cover(edits: list[repairs.Edit], src: list[str]) -> tuple[int, int, str]:
    """One (line, end_line, replacement) for the main change, for displays that show a single place: the largest edit."""
    e = max(edits, key=lambda x: (x.end_line - x.line + 1, len(x.replacement)))
    if e.end_line >= e.line:
        return e.line, e.end_line, e.replacement
    return e.line, e.line, e.replacement + "\n" + src[e.line - 1]      # an insertion: show it with the line below it


def _relevant_tests(function: str, test_source: str, tests: list[TestResult], language: str) -> str:
    """Generated tests that may be trusted (they passed, or proved the bug) and call the function being fixed."""
    if not test_source:
        return ""
    from core import testvalidity
    trusted = {t.name for t in tests if t.outcome in ("passed", "source_bug")}
    name = function.split(".")[-1]
    if language == "python":
        try:
            found = [(i.name, i.source) for i in testvalidity.inspect("", test_source, "python")[1]]
        except SyntaxError:
            return ""
    else:
        found = [(n, test_source[a:b]) for n, a, b in testvalidity.blocks(test_source, language)]
    return "\n\n".join(body for n, body in found if n in trusted and (not name or re.search(rf"\b{re.escape(name)}\b", body)))[:1500]
