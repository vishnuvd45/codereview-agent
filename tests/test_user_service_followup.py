"""Follow-up of three laptop reviews of samples/user_service.py (2026-12-22, one standard, two deep). The failing tests
below are the ones from those runs; the 3B judge had called the wrong ones source bugs."""
import ast
from pathlib import Path

import pytest

import cli
from core import fixes, policy, static, testcheck, testvalidity, verify
from core.models import Finding, Fix, FixEdit, RawFinding, Review, TestResult, TestSuite

ROOT = Path(__file__).resolve().parent.parent
CODE = (ROOT / "samples/user_service.py").read_text(encoding="utf-8")
TESTS = '''import pytest

def test_hash_password_single_character():
    assert hash_password('a') == '5d41402abc4b2a76b9719d911017c592'

def test_ping_host_valid_host():
    host = 'no-such-host.invalid'
    assert ping_host(host) is True

def test_load_session_invalid_cookie():
    assert load_session(b'invalid') is None

def test_withdraw_negative_amount():
    with pytest.raises(ValueError):
        withdraw(100, -50)

def test_average_rating_empty_list():
    assert average_rating([]) == 0

def test_page_multiple_pages():
    assert page([1, 2, 3, 4, 5, 6, 7, 8, 9, 10], 2) == [6, 7, 8, 9, 10]

def test_page_last_page():
    assert page([1, 2, 3, 4, 5, 6, 7, 8, 9, 10], 3) == [10]

def test_page_full():
    assert page([1, 2, 3, 4, 5, 6], 1, 3) == [1, 2, 3]
'''
WANT = {"test_hash_password_single_character": "invalid_test",      # 5d41... is the MD5 of "hello"
        "test_ping_host_valid_host": "environment",                 # needs a program and the network (.invalid never resolves)
        "test_load_session_invalid_cookie": "ambiguous_spec",
        "test_withdraw_negative_amount": "source_bug",              # "The amount must be positive"
        "test_average_rating_empty_list": "source_bug",
        "test_page_multiple_pages": "invalid_test",                 # 10 items, 10 per page: page 2 is empty
        "test_page_last_page": "invalid_test",
        "test_page_full": "source_bug"}                             # the real bug: every page is one item short


def test_the_laptop_tests_get_the_right_outcome_without_a_model():
    run = testvalidity.run_validated(CODE, TESTS, "python")
    assert {r.name: r.outcome for r in run.results} == WANT


def test_correct_functions_are_not_blamed():
    good = CODE.replace("start + size - 1", "start + size").replace("if amount > balance", "if amount <= 0 or amount > balance")
    run = testvalidity.run_validated(good, TESTS, "python")
    got = {r.name: r.outcome for r in run.results}
    assert got["test_page_full"] == got["test_withdraw_negative_amount"] == "passed"
    assert got["test_page_last_page"] == "invalid_test"


# ---------------- a model's opinion is not proof ----------------

SRC = "def label(x):\n    return str(x)\n"
BODY = "def test_label():\n    assert label(1) == 'one'\n"


def suspected():
    t = TestResult(name="test_label", ok=False, error="AssertionError: assert failed", outcome="inconclusive")
    testcheck.apply_verdicts([t], testcheck.Verdicts(verdicts=[testcheck.Verdict(name="test_label", verdict="source_bug", reason="looks wrong")]))
    return t


def test_a_judge_verdict_never_confirms_a_finding():
    t = suspected()
    assert t.outcome == "suspected_bug" and testcheck.failure_class(t.outcome) == "inconclusive"
    assert verify.unreported_test_failures([], [t], BODY, SRC) == []   # and it is no finding of its own
    ai = Finding(agent="Bug hunter", line=2, end_line=2, severity="medium", title="Wrong label", message="label is wrong", status="unverified")
    done = Finding(agent="Static: ruff", line=2, end_line=2, severity="low", title="label", message="label", status="confirmed", evidence="ruff")
    verify.attach_test_evidence([ai], [t], BODY, SRC)
    assert ai.status == "unverified" and "not a check" in ai.evidence
    verify.attach_test_evidence([done], [t], BODY, SRC)
    assert done.evidence == "ruff"                                    # nothing is added to a proven finding
    text = verify.summarize([], 0, [t])
    assert "confirming real bugs" not in text and "not used as proof" in text
    assert fixes.linked_tests(ai, [t]) == []


def test_a_path_claim_needs_a_file_operation_and_a_real_one_is_supported():
    def claim(line, end=None):
        return Finding(agent="Bug hunter", line=line, end_line=end or line, severity="high", title="Path Traversal", message="filename is used in the path",
                       status="unverified")
    kept, removed = verify.verify([claim(26), claim(35, 36)], CODE)
    assert [(f.line, f.status) for f in kept] == [(26, "supported")] and "no file" in removed[0].reason
    safe = CODE.replace("os.path.join(AVATAR_DIR, filename)", "os.path.join(AVATAR_DIR, os.path.basename(filename))")
    assert verify.verify([claim(26)], safe)[0][0].status == "unverified"


# ---------------- fixes ----------------

def tool(rule, code=CODE):
    return next(f for f in policy.apply(static.analyze("user_service.py", "python", code)[0], "user_service.py", code) if f.rule_id == rule)


def propose(finding, code=CODE, client=None):
    return fixes.propose(filename="user_service.py", language="python", code=code, finding=finding, tests=[], test_source="", repo_dir=None,
                         before_facts=fixes.facts("user_service.py", "python", code), client=client)


def test_shell_injection_is_repaired_by_code_and_no_longer_blocked_by_bandit_notes():
    fx = propose(tool("bandit:B602"))
    assert fx.status == "verified" and fx.checks[0].source == "rule"
    assert '+    return subprocess.run(["ping", "-c", "1", str(host)], capture_output=True).returncode == 0' in fx.diff


def test_the_repaired_command_passes_input_as_one_argument(monkeypatch):
    import subprocess
    code = 'import subprocess\n\n\ndef look(host):\n    return subprocess.run(f"nslookup -debug {host}", shell=True, capture_output=True)\n'
    fx = propose(tool("bandit:B602", code), code)
    assert fx.status == "verified"
    seen = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: seen.append((a, k)))      # nothing is started: same result on every system
    ns = {}
    exec(fixes.apply_patch(code, fx.line, fx.end_line, fx.replacement), ns)  # noqa: S102
    ns["look"]("a; echo hacked")
    assert seen == [((["nslookup", "-debug", "a; echo hacked"],), {"capture_output": True})]


@pytest.mark.parametrize("command", ["echo {name}", "dir {name}", "DEL {name}", "copy {name} backup", "type {name}", "source {name}"])
def test_shell_builtins_are_not_turned_into_programs(command):
    """`echo` is no program on Windows: the repaired file would fail with FileNotFoundError (laptop, 2026-12-22)."""
    code = f'import subprocess\n\n\ndef run(name):\n    return subprocess.run(f"{command}", shell=True)\n'
    fx = propose(tool("bandit:B602", code), code)
    assert fx.status != "verified" and not fx.diff and "shell itself" in fx.reason


@pytest.mark.parametrize("command", ["f\"cat {name} | wc -l\"", "f\"grep '{name}' *.log\"", "f\"{name} --version\"", "f\"ls $HOME/{name}\""])
def test_commands_that_need_a_shell_or_choose_the_program_are_left_alone(command):
    code = f"import subprocess\n\n\ndef run(name):\n    return subprocess.run({command}, shell=True)\n"
    fx = propose(tool("bandit:B602", code), code)
    assert fx.status != "verified" and not fx.diff


def test_a_check_in_front_of_shell_true_is_not_a_fix():
    """The suggestion the laptop printed as the fix."""
    f = tool("bandit:B602")
    f.fix = ("    if not host.isnumeric():\n        raise ValueError('Invalid host')\n"
             "    return subprocess.run(f\"ping -c 1 {host}\", shell=True, capture_output=True).returncode == 0")
    chk, _ = fixes.validate(filename="user_service.py", language="python", code=CODE, finding=f, replacement=f.fix,
                            before_facts=fixes.facts("user_service.py", "python", CODE), tests_before=[], test_source="", repo_dir=None,
                            iteration=1, source="reviewer")
    assert chk.verdict == "failed"


def test_pickle_and_password_hashes_ask_a_person_without_model_calls():
    def model():
        raise AssertionError("no model call for a fix that no check could accept")
    for rule, word in (("bandit:B301", "JSON"), ("bandit:B324", "scrypt")):
        fx = propose(tool(rule), client=model)
        assert fx.status == "abstained" and word in fx.reason


def test_only_a_verified_patch_stays_as_the_fix_of_a_finding():
    from app.github_bot import comment_body, place_comments

    def finding(i):
        return Finding(id=i, agent="Security", line=2, end_line=2, severity="high", title=f"t{i}", message="m", fix="    bad()", status="supported")

    def fix(i, status):
        return Fix(id=f"FX-{i}", finding_id=i, finding_title="t", line=2, end_line=2, original="", replacement="    good()", diff="d", status=status,
                   edits=[FixEdit(line=2, end_line=2, replacement="    good()")])
    fs = [finding("a"), finding("b"), finding("c")]
    made = [fix("a", "verified"), fix("b", "failed")]
    fixes.settle_suggestions(fs, made)
    assert [f.fix for f in fs] == ["    good()", "", ""]
    assert [f.idea for f in fs] == ["", "", "    bad()"]
    review = Review(filename="a.py", language="python", risk="high", summary="", findings=fs, fixes=made)
    inline, _ = place_comments(review, "@@ -1,2 +1,3 @@\n a\n+b\n c")
    bodies = [c["body"] for c in inline]
    assert "```suggestion" in bodies[0] and "```suggestion" not in bodies[1] + bodies[2] and "not proven" in bodies[2]
    assert "```suggestion" not in comment_body(fs[2], True, checked=False)


# ---------------- the model server fails ----------------

def _server(monkeypatch, bad_model, status=500, text="llama runner exited"):
    from core import llm
    calls = []

    class R:
        def __init__(self, ok):
            self.status_code, self.text = (200, "") if ok else (status, text)

        def json(self):
            return {"message": {"content": '{"tests": "x"}'}, "done_reason": "stop"}

        def raise_for_status(self):
            pass

    def post(url, json=None, timeout=None, **kw):
        if url.endswith("/api/chat"):
            calls.append((json["model"], json["options"]["num_ctx"]))
        return R(json["model"] != bad_model)
    monkeypatch.setattr(llm.httpx, "post", post)
    monkeypatch.setattr("core.resources.too_tight_for", lambda m: None)
    monkeypatch.setattr(llm, "_GATE", llm.ModelGate(1))
    return llm, calls


def test_a_server_error_falls_back_to_the_smaller_model_instead_of_losing_the_agent(monkeypatch):
    llm, calls = _server(monkeypatch, "big")
    c = llm.RoutedClient("security", ["big", "mid"], lambda m: llm.OllamaClient(model=m, unload_on_switch=False))
    assert c.generate("p", TestSuite).tests == "x" and c.model == "mid"
    assert [m for m, _ in calls] == ["big", "big", "mid"]             # one retry, then the smaller model
    assert "Ollama error 500: llama runner exited" in c.fallbacks[0]   # Ollama's own reason is shown


def test_without_a_smaller_model_the_error_is_reported(monkeypatch):
    llm, _ = _server(monkeypatch, "big")
    with pytest.raises(llm.LLMError, match="llama runner exited"):
        llm.RoutedClient("security", ["big"], lambda m: llm.OllamaClient(model=m, unload_on_switch=False)).generate("p", TestSuite)


# ---------------- command line ----------------

def test_a_review_of_nothing_does_not_pass(capsys, tmp_path):
    assert cli.main(["review", str(tmp_path / "orders.py")]) == 2      # `python -m cli review file`: printed "Passed" before
    out = capsys.readouterr()
    assert "None of these files exist" in out.err and "Passed" not in out.out
    notes = tmp_path / "notes.txt"
    notes.write_text("x")
    assert cli.main([str(notes), str(tmp_path / "gone.py"), "--static-only"]) == 0     # CI: only files it cannot review
    assert "Nothing to review" in capsys.readouterr().err


def test_command_line_shows_verified_patches_and_labels_ideas(capsys):
    f = [Finding(id=i, agent="Security", line=1, end_line=1, severity="high", title=i, message="m", idea="idea()", status="confirmed") for i in ("A", "B", "C")]
    f[0].idea = f[1].idea = ""

    def fix(i, status, **kw):
        return Fix(id=f"FX-{i}", finding_id=i, finding_title=i, line=1, end_line=1, original="", replacement="", diff="+good()", status=status, **kw)
    cli._print(Review(filename="a.py", language="python", risk="high", summary="s", findings=f, seconds=1.0,
                      fixes=[fix("A", "verified", verified_by="rule"), fix("B", "abstained", reason="ask a person")],
                      phases={"start": "warm", "model_calls": 3, "generating_s": 9.5, "fix_s": 4.0}), "x = 1\n")
    out = capsys.readouterr().out
    assert "VERIFIED (rule)" in out and "+good()" in out and "none (abstained: ask a person)" in out
    assert "idea (not proven, check it before use)" in out and "3 model calls" in out and "fixes 4.0s" in out


def test_samples_named_in_the_instructions_exist():
    assert (ROOT / "samples/orders.py").is_file() and "def top_customers" in (ROOT / "samples/orders.py").read_text(encoding="utf-8")


def test_whole_review_of_the_sample_with_a_wrong_judge():
    """End to end with scripted models: a judge that blames the code for everything confirms nothing by itself."""
    from core.graph import Options, run_review
    from core.llm import Usage
    from core.models import SpecialistResult

    class Model:
        def __init__(self, role):
            self.role, self.model, self.usage = role, f"stub-{role}", Usage()

        def generate(self, prompt, schema):
            if schema is SpecialistResult:
                return SpecialistResult(findings=[RawFinding(line=26, end_line=26, severity="high", title="Path Traversal", message="filename is joined")]
                                        if "Security" in prompt[:200] else [])
            if schema is TestSuite:
                return TestSuite(tests=TESTS if "Test ONLY" not in prompt or "hash_password" in prompt.split("Test ONLY")[1][:120] else "")
            if schema is testcheck.Verdicts:
                return testcheck.Verdicts(verdicts=[testcheck.Verdict(name=n, verdict="source_bug", reason="r") for n in WANT])
            return schema()
    review = run_review("user_service.py", CODE, client=Model, options=Options(mode="standard"))
    assert {t.name: t.outcome for t in review.tests} == WANT
    by = {f.line: f for f in review.findings}
    assert "failing test" not in by[12].evidence and "failing test" not in by[31].evidence
    assert (by[26].status, by[26].severity) == ("supported", "high")
    page = by[52]
    assert page.status == "confirmed" and "test_page_full" in page.evidence and "test_page_last_page" not in page.evidence
    status = {f.line: x.status for x in review.fixes for f in review.findings if f.id == x.finding_id}
    assert (status[16], status[31], status[7], status[52], status[4]) == ("verified",) * 5 and status[35] == status[12] == "abstained"


def test_a_model_patch_that_runs_a_shell_builtin_as_a_program_is_rejected():
    code = 'import subprocess\n\n\ndef say(name):\n    return subprocess.run(f"echo {name}", shell=True)\n'

    def check(new):
        return fixes.validate(filename="user_service.py", language="python", code=code, finding=tool("bandit:B602", code), replacement=new,
                              before_facts=fixes.facts("user_service.py", "python", code), tests_before=[], test_source="", repo_dir=None,
                              iteration=1, source="fix agent")[0]
    bad = check('    return subprocess.run(["echo", name])')
    assert bad.verdict == "failed" and "not a program" in bad.rejected[0]
    assert check('    return subprocess.run(["whoami", name])').verdict == "verified"


# ---------------- orders.py, standard mode, 2026-12-22 16:59: 7 right findings and 4 useless ones ----------------

ORDERS = (ROOT / "samples/orders.py").read_text(encoding="utf-8")


def _claim(line, title, message):
    return Finding(agent="Bug hunter", line=line, end_line=line, severity="high", title=title, message=message, status="unverified")


def test_claims_that_the_code_contradicts_are_rejected():
    claims = [_claim(17, "Discount Percentage Greater Than 100", "The function does not handle the case where the discount percentage is greater than 100."),
              _claim(11, "Empty List Handling", "The function does not handle the case where the orders list is empty.")]
    kept, removed = verify.verify(claims, ORDERS)
    assert kept == [] and "already checks this on line 17" in removed[0].reason and "does not work with a list" in removed[1].reason


@pytest.mark.parametrize("line,title,message", [
    (17, "Negative Percentage", "The function does not check for a percent that is negative."),        # really missing
    (17, "Large discount", "The function does not handle a percent greater than 50."),                # another limit
    (8, "Empty List Handling", "The function does not handle the case where the list is empty."),     # really missing
    (22, "Empty List Handling", "The function does not handle the case where the orders list is empty.")])
def test_claims_that_may_be_right_are_kept(line, title, message):
    assert len(verify.verify([_claim(line, title, message)], ORDERS)[0]) == 1


def test_a_check_that_only_logs_does_not_count_as_handling():
    code = "def pay(amount):\n    if amount > 100:\n        print(amount)\n    total = amount * 2\n    x = total\n    return x\n"
    assert len(verify.verify([_claim(2, "Amount above 100", "The function does not reject an amount above 100.")], code)[0]) == 1


def test_wrong_arithmetic_in_an_average_test_is_the_tests_fault():
    tests = "def test_mixed():\n    assert average_order([10, -20, 30]) == 10\n"
    [r] = testvalidity.run_validated(ORDERS, tests, "python").results
    assert r.outcome == "invalid_test" and "6.66667" in r.reason
    broken = ORDERS.replace("sum(totals) / len(totals)", "sum(totals)")
    [r] = testvalidity.run_validated(broken, tests, "python").results
    assert r.outcome != "invalid_test"


def test_unproven_claims_are_not_counted_as_issues(capsys):
    fs = [Finding(id="A", agent="Static: rules", line=1, end_line=1, severity="high", title="Real", message="m", status="confirmed"),
          Finding(id="B", agent="Bug hunter", line=1, end_line=1, severity="medium", title="Guess", message="maybe", status="unverified")]
    text = verify.summarize(fs, 0, [])
    assert text.startswith("1 verified issue (1 high).") and "Guess" not in text and "1 more AI claim is not proven" in text
    assert verify.summarize(fs[1:], 0, []).startswith("No verified problems found.")
    cli._print(Review(filename="a.py", language="python", risk="high", summary=text, findings=fs, raw_count=2, seconds=1.0), "x = 1\n")
    out = capsys.readouterr().out
    assert "1 verified issue + 1 unproven" in out and "[MEDIUM]" not in out and "Not proven (1)" in out and "Guess: maybe" in out


# ---------------- user_service.py again, 2026-12-22 19:47: standard on 3B (7B out of memory) and deep ----------------

def test_all_planted_bugs_but_one_are_found_without_a_model():
    """withdraw() and page() were found by luck only. The path traversal still needs an agent."""
    lines = {f.line for f in policy.apply(static.analyze("user_service.py", "python", CODE)[0], "user_service.py", CODE) if f.severity not in ("info", "low")}
    assert lines == {7, 12, 16, 31, 35, 38, 46, 52}


def rules_of(code):
    return {f.rule_id for f in static.analyze("a.py", "python", code)[0]}


def test_short_slice_rule_and_its_fix():
    fx = propose(tool("rules:short-slice"))
    assert fx.status == "verified" and "+    return items[start:start + size]" in fx.diff
    code = "def f(items, start, size, end):\n    return items[{}]\n"
    assert "rules:short-slice" in rules_of(code.format("start:size + start - 1"))
    for ok in ("start:start + size", "start:end - 1", ":size - 1", "start:start + size - 2", "start:end + size - 1"):
        assert "rules:short-slice" not in rules_of(code.format(ok)), ok


@pytest.mark.parametrize("body,found", [
    ("    return balance - amount\n", True),
    ("    if amount > balance:\n        raise ValueError\n    return balance - amount\n", True),     # only the upper limit
    ("    if amount <= 0:\n        raise ValueError\n    return balance - amount\n", False),
    ("    check_amount(amount)\n    return balance - amount\n", False),
    ("    amount = abs(amount)\n    return balance - amount\n", False),
    ("    if 0 < amount <= balance:\n        return balance - amount\n    raise ValueError\n", False)])
def test_documented_limit_rule(body, found):
    code = 'def pay(balance, amount):\n    """Pay. The amount must be positive."""\n' + body
    def limits(text):
        return [f.rule_id for f in static._documented_limits(ast.parse(text).body)]
    assert limits(code) == (["rules:documented-limit"] if found else [])
    assert limits(code.replace(" The amount must be positive.", "")) == []


def test_general_error_handling_advice_is_rejected_and_cannot_rename_a_real_bug():
    def claim(line, title, message, end=None):
        return Finding(agent="Bug hunter", line=line, end_line=end or line, severity="medium", title=title, message=message, status="unverified")
    junk = [claim(31, "Subprocess Execution Errors", "The function does not handle exceptions that may occur during execution of the subprocess."),
            claim(12, "MD5 Hashing Vulnerability", "The function does not handle exceptions that may occur during encoding or hashing."),
            claim(26, "File Reading Errors", "The function does not handle exceptions that may occur during opening or reading the file.")]
    kept, removed = verify.verify(junk, CODE)
    assert kept == [] and len(removed) == 3
    named = claim(35, "Bad cookie", "The function does not handle the UnpicklingError exception for a broken cookie.")
    assert verify.verify([named], CODE)[0]


def test_the_same_shell_bug_is_listed_once():
    def f(agent, end, rule="", status="supported"):
        return Finding(agent=agent, line=31, end_line=end, severity="critical", title="Command injection", message="", category="command",
                       cwe="CWE-78", rule_id=rule, status=status)
    [one] = verify.dedupe([f("Bug hunter", 31, "bandit:B602", "confirmed"), f("Security", 32)])
    assert one.rule_id == "bandit:B602"


def test_strings_broken_by_a_real_line_break_are_joined():
    broken = "def test_a():\n    x = f\"one\ntwo {1}\"\n    assert x == 'one\ntwo 1'\n\ndef test_b():\n    assert (1\n"
    kept, bad = testvalidity._recover(broken)
    assert "def test_a" in kept and [b.name for b in bad] == ["test_b"]
    ns = {}
    exec(kept, ns)  # noqa: S102
    ns["test_a"]()


def test_memory_is_checked_when_it_is_the_calls_turn(monkeypatch):
    """Deep mode: the check ran while another agent's model filled the GPU, so 7B was skipped although it fitted later."""
    import threading
    llm, calls = _server(monkeypatch, "none")
    busy = {"on": True}
    monkeypatch.setattr("core.resources.too_tight_for", lambda m: "0.2 GB usable VRAM" if m == "big" and busy["on"] else None)
    llm.gate().acquire("other")                                     # another agent is generating
    c = llm.RoutedClient("tests", ["big", "mid"], lambda m: llm.OllamaClient(model=m, unload_on_switch=False))
    t = threading.Thread(target=lambda: c.generate("p", TestSuite))
    t.start()
    t.join(0.3)
    busy["on"] = False                                              # it is done and its memory is free
    llm.gate().release("other")
    t.join(5)
    assert [m for m, _ in calls] == ["big"] and c.fallbacks == []
