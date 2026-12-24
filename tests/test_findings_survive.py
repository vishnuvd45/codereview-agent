"""A correct finding of an agent must reach the user, whatever words the model chose; a wrong one must still be stopped.

Before 2026-12-23 the verifier dropped 58 of the 85 correct findings below, most of them because they named the missing
function ("use `hmac.compare_digest`") and the file does not contain that name, which is the very problem."""
import pytest
from findings_corpus import BAD, FRESH, GOOD, S

from core import policy, verify
from core.agents import clean_findings
from core.graph import Options, run_review
from core.models import CriticFinding, CriticResult, Finding, RawFinding, RemovedFinding, SpecialistResult


def survives(case) -> bool:
    code = S[case.file]
    [f] = clean_findings([case.raw.model_copy()], code, agent="Bug hunter")
    kept, _ = verify.verify([f], code)
    kept = verify.dedupe(policy.apply(verify.same_problem(kept, code), case.file, code))
    kept, _ = verify.settle_unproven(kept, [], "", code)
    return bool(kept) and case.line - 5 <= kept[0].line <= case.last + 5


def test_correct_findings_survive_and_wrong_ones_do_not():
    lost = [(c.kind, c.title) for c in GOOD if not survives(c)]
    assert len(lost) <= 1, lost
    passed = [(c.kind, c.title) for c in BAD if survives(c)]
    assert len(passed) <= 1, passed


def test_the_same_holds_for_words_the_rules_were_not_written_for():
    lost = [(c.kind, c.title) for c in FRESH if c.ok and not survives(c)]
    passed = [(c.kind, c.title) for c in FRESH if not c.ok and survives(c)]
    assert len(lost) <= 1 and len(passed) <= 1, (lost, passed)


def test_the_critic_needs_proof_to_remove_a_finding():
    code = S["shop.py"]
    lines = code.split("\n")

    def at(text: str, title: str, message: str, severity: str = "high") -> RawFinding:
        n = next(i for i, x in enumerate(lines, 1) if text in x)
        return RawFinding(quote=lines[n - 1].strip(), line=n, end_line=n, severity=severity, title=title, message=message)
    raws = [at('if row["stock"]', "Race condition in reserve", "Two requests can both pass the check and oversell."),
            at('session["uid"]', "Session fixation", "The session id stays the same after login."),
            at("float(price)", "Float used for money", "Rounding errors in prices.")]

    def final(answer: CriticResult) -> set[str]:
        class Model:
            model = "stub"

            def __init__(self, role):
                self.role = role

            def generate(self, prompt, schema, **_):
                if schema is SpecialistResult:
                    return SpecialistResult(findings=raws if self.role == "bug" else [])
                return answer if schema is CriticResult else schema.model_construct()
        r = run_review("shop.py", code, client=Model, options=Options(use_tests=False, use_fixes=False, use_static=False))
        return {f.title for f in r.findings}
    everything = {f.title for f in raws}
    kept = [CriticFinding(agent="Bug hunter", id="F1", **raws[0].model_dump())]
    assert final(CriticResult(risk="high", summary="", kept=kept, removed=[
        RemovedFinding(id="F2", title=raws[1].title, reason="not proven by the code")])) == everything              # an opinion, and one it forgot
    own_line = CriticResult(risk="high", summary="", kept=kept, removed=[RemovedFinding(id="F2", title="", reason="wrong", proof=raws[1].quote)])
    assert final(own_line) == everything
    elsewhere = next(x for x in lines if x.startswith("def "))
    assert final(CriticResult(risk="high", summary="", kept=kept, removed=[RemovedFinding(id="F2", title="", reason="wrong", proof=elsewhere)])) == everything


def test_a_line_that_disproves_a_finding_removes_it():
    code = "def show(user, doc_id):\n    doc = load(doc_id)\n    if doc.owner_id != user.id:\n        raise Forbidden()\n    return doc\n"
    f = Finding(agent="Security", line=2, end_line=2, severity="high", title="Missing owner check", message="Any user can read any document.")
    assert verify.may_remove(f, [], "if doc.owner_id != user.id:", code).startswith("line 3")
    assert verify.may_remove(f, [], "the owner is checked", code) == "" == verify.may_remove(f, [], "", code)
    twin = f.model_copy(update={"line": 1, "end_line": 1})
    assert verify.may_remove(f, [twin], "", code) == "repeats another finding"
    assert verify.may_remove(f.model_copy(update={"severity": "low"}), [], "", code) == "a minor remark"


def test_two_agents_about_one_problem_are_one_finding():
    code = "import db\n\n\ndef delete_ticket(ticket_id, user):\n    ticket = db.get(ticket_id)\n    db.delete(ticket)\n    log(ticket)\n"
    a = Finding(agent="Bug hunter", line=4, end_line=4, severity="medium", title="Ticket delete has no admin check", message="Any signed-in user can delete a ticket.")
    b = Finding(agent="Security", line=6, end_line=6, severity="high", title="Missing authorization on ticket delete", message="Any signed-in user can delete any ticket.")
    c = Finding(agent="Bug hunter", line=7, end_line=7, severity="medium", title="Race between delete and log", message="Another task may change the record first.")
    out = verify.same_problem([a, b, c], code)
    assert [(f.line, f.end_line, f.severity) for f in out] == [(4, 6, "high"), (7, 7, "medium")]


@pytest.mark.parametrize("slip", [{"severity": "High"}, {"severity": "moderate"}, {"line": "14-16"}, {"end_line": None}, {"fix": None}, {"quote": None}])
def test_one_slip_in_an_answer_does_not_cost_the_answer(slip):
    row = {"quote": "x", "line": 14, "end_line": 14, "severity": "high", "title": "t", "message": "m", "fix": ""}
    r = SpecialistResult.model_validate({"checks": [{"function": "f", "promise": "p", "verdict": "Problem", "why": "w"}], "findings": [{**row, **slip}, row, {"title": 3}]})
    assert len(r.findings) == 2 and r.findings[0].line == 14 and r.checks[0].verdict == "problem"
    assert SpecialistResult.model_validate({"checks": [], "findings": [{**row, "line": "14-16", "end_line": None}]}).findings[0].end_line == 16
