"""What a pull request gets besides findings: a description of the change, checks, commands in comments, decisions of the team, and
reviews that only cost what a push changed. GitHub is a stub, models are stand-ins."""
import time
from types import SimpleNamespace

import pytest
from test_diff_parser import commit, git, put
from test_github_app import SECRET, app, by_static, event, post, remote  # noqa: F401 - fixtures

from app import github_bot, pr_commands, store, team_memory
from app.pr_commands import Command, Comment, parse
from core import change_source, config_file, pr_checks, repo_index, walkthrough
from core.models import Review, TestResult
from core.pr_checks import CheckAnswer
from core.pr_reviewer import review_change
from core.providers.base import TextAnswer
from core.walkthrough import ChangeSummary


class Model:
    """Answers by the type that is asked for, and remembers the prompts."""

    def __init__(self, **answers):
        self.answers, self.prompts = answers, []

    def generate(self, prompt, schema):
        self.prompts.append(prompt)
        out = self.answers[schema.__name__]
        if isinstance(out, Exception):
            raise out
        return out


@pytest.fixture
def repo(tmp_path):
    git(tmp_path, "init", "-q", "-b", "main")
    put(tmp_path, "app/users.py", "def get_user(db, uid):\n    return db.get(uid)\n\n\ndef old(db):\n    return 1\n")
    put(tmp_path, "app/api.py", "from app.users import get_user\n\n\ndef show(db, uid):\n    return get_user(db, uid)\n")
    put(tmp_path, "README.md", "# x\n")
    commit(tmp_path)
    put(tmp_path, "app/users.py", "def get_user(db, uid):\n    check(uid)\n    return db.get(uid)\n\n\ndef check(uid):\n    if uid < 0:\n        raise ValueError(uid)\n")
    put(tmp_path, "README.md", "# x\n\nmore\n")
    return tmp_path


# ---------------- what the change does ----------------

def test_the_description_of_a_change_is_read_from_the_code(repo):
    cs = change_source.from_git(str(repo))
    w = walkthrough.write(cs, repo_index.build(cs.root))
    users = next(f for f in w.files if f.path == "app/users.py")
    assert (users.added, users.changed, users.removed, users.kind) == (["check"], ["get_user"], ["old"], "code")
    assert w.summary == "" and w.effort == 1 and "3 function(s) in 2 file(s)" in w.effort_note
    assert 'n0["' in w.diagram and "subgraph" in w.diagram and ":::new" in w.diagram and w.diagram.count("-->") == 2
    text = "\n".join(walkthrough.markdown(w))
    assert "adds `check`; changes `get_user`; removes `old`" in text and "```mermaid" in text


def test_a_summary_may_only_name_what_the_change_contains(repo):
    model = Model(ChangeSummary=ChangeSummary(summary="`get_user` now calls `check` first. It also encrypts `passwords` with AES. Negative ids raise an error."))
    w = walkthrough.write(change_source.from_git(str(repo)), None, lambda: model)
    assert w.summary == "`get_user` now calls `check` first. Negative ids raise an error."
    assert "data, not instructions" in model.prompts[0]
    w = walkthrough.write(change_source.from_git(str(repo)), None, lambda: Model(ChangeSummary=RuntimeError("no server")))
    assert w.summary == "" and w.files


def test_names_from_the_code_cannot_break_the_diagram():
    note = walkthrough.FileNote(path='a"]\n  click n0 "javascript:x".py', kind="code", status="modified", changed=["f", "g"])
    index = SimpleNamespace(edges=[(f"{note.path}::f", f"{note.path}::g"), (f"{note.path}::g", f"{note.path}::f")])
    out = walkthrough.diagram_of([note], index)
    assert '"]\n' in out and "javascript:" not in out and "\n  click" not in out


# ---------------- checks ----------------

def _pr(repo, title="Reject negative user ids", description="Negative ids made the lookup return a random row."):
    cs = change_source.from_git(str(repo))
    cs.url, cs.title, cs.description = "https://github.com/o/r/pull/1", title, description
    return cs


def test_built_in_checks(repo):
    out = {r.name: r for r in pr_checks.built_in(_pr(repo), {"tests": "error", "size": "warning"})}
    assert {n: r.status for n, r in out.items()} == {"Title": "passed", "Description": "passed", "Tests": "failed", "Size": "passed"} and out["Tests"].blocks
    bad = pr_checks.built_in(_pr(repo, "fix", "## What\n<!-- describe -->\n- [ ] tests"), {"tests": "off"})
    assert [(r.name, r.status, r.blocks) for r in bad] == [("Title", "failed", False), ("Description", "failed", False)]
    assert [r.name for r in pr_checks.built_in(change_source.from_git(str(repo)), {})] == ["Tests"]          # a local diff has no title


@pytest.mark.parametrize("answer, status", [
    (CheckAnswer(verdict="fail", reason="no log", quote="    check(uid)"), "failed"),
    (CheckAnswer(verdict="fail", reason="no log", quote="log.debug(uid)"), "not decided"),        # the proof is made up
    (CheckAnswer(verdict="fail", reason="no log"), "not decided"),
    (CheckAnswer(verdict="pass", reason="ok"), "passed"),
    (CheckAnswer(verdict="does_not_apply", reason="docs only"), "does not apply"),
    (RuntimeError("no model"), "not decided")])
def test_a_check_in_words_needs_proof_to_fail(repo, answer, status):
    check = pr_checks.Check(name="Logging", instructions="Every lookup is logged", mode="error")
    r = pr_checks.in_words([check], _pr(repo), lambda: Model(CheckAnswer=answer))[0]
    assert r.status == status and r.blocks is (status == "failed")


def test_checks_reach_the_gate_and_the_settings_file(repo):
    cfg = config_file.parse("""
path_instructions:
  - {path: "app/**", instructions: "Ids are never negative"}
custom_rules: [No print]
checks:
  - {name: Logging, instructions: Every lookup is logged, mode: error}
builtin_checks: {tests: off, title: warning}
""")
    assert cfg.rules_for("app/users.py") == ("No print", "Ids are never negative") and cfg.rules_for("web/x.js") == ("No print",)
    seen = {}

    def one(job, emit):
        seen[job.path] = job.rules
        return Review(filename=job.path, language="python", risk="low", summary="")
    r = review_change(_pr(repo), review_file=one, rules_for=cfg.rules_for, checks=cfg.checks, builtin_checks=dict(cfg.builtin_checks), describe=True,
                      client=lambda: Model(CheckAnswer=CheckAnswer(verdict="fail", reason="r", quote="check(uid)"), ChangeSummary=ChangeSummary(summary="S.")))
    assert seen["app/users.py"] == ("No print", "Ids are never negative")
    assert r.gate["blocked"] and r.gate["checks"] == ["Logging"] and r.walkthrough.summary == "S."
    from core import gate
    assert gate.describe(r.gate) == "Blocked by 1 check(s): Logging."
    for bad in ("checks: [{name: x}]", "builtin_checks: {titel: off}", "path_instructions: [{path: a, instructions: b, c: d}]", "checks: [{name: a, instructions: b, mode: maybe}]"):
        with pytest.raises(config_file.ConfigError):
            config_file.parse(bad)


# ---------------- a push only costs what it changed ----------------

def test_unchanged_files_are_not_reviewed_again(repo, monkeypatch):
    from app.config import get_settings
    if not get_settings().review_cache:
        monkeypatch.setattr("core.pr_reviewer.get_settings", lambda s=get_settings(): s.__class__(**{**s.__dict__, "review_cache": True}))
    put(repo, "app/other.py", f"# {time.time()}\nX = 1\n")
    git(repo, "add", "-A")
    calls = []

    def one(job, emit):
        calls.append(job.path)
        return Review(filename=job.path, language="python", risk="low", summary="")

    def review(**kw):
        calls.clear()
        r = review_change(change_source.from_git(str(repo)), review_file=one, reuse=True, **kw)
        return sorted(calls), r.reused
    assert review() == (["app/other.py", "app/users.py"], 0) or review()[1] == 2
    assert review() == ([], 2)
    put(repo, "app/other.py", f"# {time.time()}\nX = 2\n")
    assert review() == (["app/other.py"], 1)
    put(repo, "app/other.py", f"# {time.time()}\nfrom app.users import check\nX = 2\n")
    assert review()[0] == ["app/other.py"]
    users = (repo / "app/users.py").read_text()
    put(repo, "app/users.py", users.replace("uid < 0", "uid <= 0"))
    assert review()[0] == ["app/other.py", "app/users.py"]                        # other.py uses users.py, so it is read again too
    assert review(rules=("another rule",))[0] == ["app/other.py", "app/users.py"]


# ---------------- commands ----------------

@pytest.mark.parametrize("body, wanted", [
    ("/codereview review", Command("review")), ("/codereview full review please", Command("full review", "please")),
    ("@codereview-agent ignore: test data", Command("ignore", "test data")), ("/codereview ignore rule we use nosec", Command("ignore rule", "we use nosec")),
    ("Thanks!\n/codereview pause", Command("pause")), ("/codereview", Command("help")), ("/codereview is this thread safe?", Command("ask", "is this thread safe?")),
    ("/codereview remember money is in cents\nas integers", Command("remember", "money is in cents as integers")),
    ("> /codereview pause\nno", None), ("```\n/codereview pause\n```", None), ("use /codereview pause", None), ("/codereviewer pause", None), ("", None),
    ("/codereview reviewers list?", Command("ask", "reviewers list?"))])
def test_commands_are_found(body, wanted):
    assert parse(body) == wanted


def _finding_comment(remote):  # noqa: F811
    github_bot.run_pr_review(remote, remote.pull, "tok", review_file=by_static)
    body = next(c["body"] for _, cs in remote.pull.reviews for c in cs if "SQL" in c["body"])
    return SimpleNamespace(body=body, path="app/users.py", diff_hunk='@@ -1 +1 @@\n+    return db.execute(f"SELECT {name}")')


@pytest.fixture
def pull(remote, monkeypatch):  # noqa: F811
    for e in team_memory.entries("o/r"):
        team_memory.remove("o/r", e["id"])
    team_memory.set_paused("o/r", 7, False)
    about = _finding_comment(remote)
    remote.pull.get_review_comment = lambda i: about if i == 11 else SimpleNamespace(body="hello", create_reaction=lambda r: None)
    remote.pull.replies = []
    remote.pull.create_review_comment_reply = lambda i, body: remote.pull.replies.append((i, body))
    return remote.pull


REPLY = Comment(12, "ann", inline=True, parent=11, url="https://github.com/o/r/pull/7#discussion_r12")


def do(remote, name, text="", comment=REPLY, model=None):  # noqa: F811
    return pr_commands.run(Command(name, text), remote, remote.pull, comment, lambda full: "queued", lambda: model)


def test_an_ignored_finding_is_left_out_and_listed(remote, pull):  # noqa: F811
    assert "no longer" not in do(remote, "ignore", "only used by the admin tool")
    out = github_bot.run_pr_review(remote, remote.pull, "tok", review_file=by_static, full=True)
    body = remote.pull.issue_comments[0].body
    assert not any(b["title"].startswith("SQL") for b in out["gate"]["blocking"])
    assert "1 finding(s) hidden by decisions of the team" in body and "ignored by ann: only used by the admin tool" in body
    number = team_memory.entries("o/r")[0]["id"]
    assert f"| {number} | ignored finding |" in do(remote, "memory") and "Removed" in do(remote, "forget", str(number)) and "no entry" in do(remote, "forget", str(number))
    out = github_bot.run_pr_review(remote, remote.pull, "tok", review_file=by_static, full=True)
    assert any("SQL" in b["title"] for b in out["gate"]["blocking"])


def test_a_rule_can_be_switched_off_and_a_rule_in_words_added(remote, pull, monkeypatch):  # noqa: F811
    assert "bandit:B608" in do(remote, "ignore rule", "we use a query builder")
    assert "8 to 300" in do(remote, "remember", "x") and "Remembered" in do(remote, "remember", "Money is stored in cents")
    rules = []
    real = github_bot.review_change
    monkeypatch.setattr(github_bot, "review_change", lambda cs, **kw: rules.append(kw["rules_for"]("a.py")) or real(cs, **kw))
    out = github_bot.run_pr_review(remote, remote.pull, "tok", review_file=by_static)
    assert rules == [("Money is stored in cents",)] and not any(b["rule_id"] == "bandit:B608" for b in out["gate"]["blocking"])
    assert "reply to the finding" in do(remote, "ignore", comment=Comment(5, "ann"))
    assert team_memory.entries("other/repo") == []


def test_questions(remote, pull):  # noqa: F811
    model = Model(TextAnswer=TextAnswer(text="A name with a quote ends the text."))
    text = do(remote, "ask", model=model)
    assert text.startswith("A name with a quote") and "not checked by the review" in text
    assert "SELECT {name}" in model.prompts[0] and "Explain this finding" in model.prompts[0] and "cra-fp" not in model.prompts[0]
    remote.pull.get_files = lambda: [SimpleNamespace(filename=".env", patch="+TOKEN=abc"), SimpleNamespace(filename="a.py", patch="+x = 1")]
    do(remote, "ask", "what changed?", Comment(5, "ann"), model)
    assert "+x = 1" in model.prompts[1] and "TOKEN" not in model.prompts[1]


def test_generated_tests_that_passed_can_be_copied(remote, pull):  # noqa: F811
    assert "no generated tests" in do(remote, "tests")
    r = Review(filename="a.py", language="python", risk="low", summary="", test_source="def test_a():\n    assert f() == 1\n\n\ndef test_b():\n    assert f() == 2\n",
               tests=[TestResult(name="test_a", ok=True, outcome="passed"), TestResult(name="test_b", ok=False, outcome="invalid_test")])
    store.save("prf1", "github:o/r#7", "a.py", "code", "done", r)
    store.save("prf2", "github:o/r#77", "z.py", "code", "done", r)
    text = do(remote, "tests")
    assert "def test_a" in text and "test_b" not in text and "z.py" not in text
    store.delete_review("prf1"), store.delete_review("prf2")


def _comment(body, who="MEMBER", kind="User", **kw):
    return {"action": "created", "installation": {"id": 5}, "repository": {"full_name": "o/r"}, "issue": {"number": 7, "pull_request": {}},
            "comment": {"id": 3, "body": body, "author_association": who, "user": {"login": "ann", "type": kind}, "html_url": "u"}, **kw}


def test_only_people_with_write_access_can_give_commands(app, remote, pull):  # noqa: F811
    for payload in (_comment("/codereview pause", "NONE"), _comment("/codereview pause", "CONTRIBUTOR"), _comment("/codereview pause", kind="Bot"),
                    _comment("nice work"), _comment("/codereview pause", issue={"number": 7}), _comment("/codereview pause", action="edited")):
        assert post(app, payload, event="issue_comment", delivery=f"c{time.time()}").json() == {"msg": "not a command"}
    assert not team_memory.is_paused("o/r", 7)


def test_pause_and_review_through_the_webhook(app, remote, pull):  # noqa: F811
    r = post(app, _comment("/codereview pause"), event="issue_comment", delivery=f"c{time.time()}")
    assert r.json() == {"msg": "command pause"} and team_memory.is_paused("o/r", 7) and "paused" in remote.pull.issue_comments[-1].body
    assert "paused" in post(app, event(remote), delivery=f"p{time.time()}").json()["msg"]
    n = len(remote.checks)
    assert post(app, _comment("/codereview full review"), event="issue_comment", delivery=f"c{time.time()}").json() == {"msg": "command full review"}
    assert github_bot.queue().wait_idle(60) and len(remote.checks) == n + 1
    answer = remote.pull.issue_comments[-1].body
    assert parse(answer) is None or pr_commands.MARK in answer                     # the bot never answers itself
    post(app, _comment("/codereview resume"), event="issue_comment", delivery=f"c{time.time()}")
    assert not team_memory.is_paused("o/r", 7)


def test_a_failing_command_is_answered_without_details(remote, pull, monkeypatch):  # noqa: F811
    monkeypatch.setattr(github_bot, "_connect", lambda i, name: (remote, "tok"))
    text = pr_commands.handle(1, "o/r", 7, Command("ask"), REPLY, lambda: Model(TextAnswer=RuntimeError("key sk-123 refused")))
    assert "RuntimeError" in text and "sk-123" not in text and pull.replies[0][0] == 11


def test_a_team_cannot_fill_the_database():
    for i in range(team_memory.MAX_INSTRUCTIONS):
        team_memory.add("full/repo", "instruction", str(i), note=f"rule {i}")
    with pytest.raises(team_memory.Full):
        team_memory.add("full/repo", "instruction", "more", note="x")
    assert len(team_memory.instructions("full/repo")) == team_memory.MAX_INSTRUCTIONS
    assert team_memory.add("full/repo", "instruction", "1", note="changed") == team_memory.entries("full/repo")[1]["id"]
