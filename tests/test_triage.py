"""Phase 3, feature 4: risk, labels, reviewers and review time (core/triage.py)."""
from types import SimpleNamespace

import pytest
from test_diff_parser import commit, git, put
from test_github_app import by_static, remote  # noqa: F401
from test_merge_flow import F

import cli
from app import github_bot, pr_state
from core import config_file, triage
from core.change_source import from_git
from core.diff_parser import parse_diff
from core.triage import TriageConfig, assess


def change(path, added, removed=0, kind=""):
    body = "".join(f"-old {i}\n" for i in range(removed)) + "".join(f"+line {i} = {i}\n" for i in range(added))
    c = parse_diff(f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -1,{removed} +1,{added} @@\n{body}")[0]
    for h in c.hunks:
        h.kind = kind
    return c


LOW = [change("docs/guide.md", 12), change("app/colors.py", 4, 4), change("tests/test_colors.py", 6)]
MEDIUM = [change("app/report.py", 120, 30), change("app/export.py", 60)]
HIGH = [change("app/auth/login.py", 260, 90), change("app/payments/charge.py", 180, 40), change("migrations/0007_accounts.py", 60)]


def test_low_medium_and_high_risk():
    low = assess(LOW, [], history=["add colors"] * 9 + ["fix color"])
    medium = assess(MEDIUM, [F("medium", "confirmed")], history=["add x"] * 6 + ["fix y"] * 2)
    high = assess(HIGH, [F("critical", "confirmed", category="sql"), F("high", "supported")], history=["fix login"] * 6 + ["add"] * 4)
    assert (low.level, medium.level, high.level) == ("low", "medium", "high") and low.score < 25 <= medium.score < 60 <= high.score
    assert low.labels == ["bug-risk:low"] and medium.labels == ["bug-risk:medium", "needs-tests"]
    assert high.labels == ["bug-risk:high", "security", "needs-tests", "senior-review"] and high.senior and high.areas == ["auth", "database", "payments"]
    assert low.minutes < medium.minutes < high.minutes and "minute" in triage.time_text(low.minutes) and triage.time_text(130) == "about 2 hours"


def test_a_critical_finding_alone_is_a_high_risk_and_unproven_ones_count_little():
    assert assess([change("a.py", 2)], [F("critical", "confirmed")]).score >= 60
    assert assess([change("a.py", 2)], [F("critical", "unverified")] * 2).score < assess([change("a.py", 2)], [F("high", "confirmed")]).score


def test_layout_does_not_count():
    a, b = assess([change("a.py", 300, 300, "cosmetic")], []), assess([change("a.py", 300, 300)], [])
    assert a.factors["size"][0] == 0 and a.factors["tests"][0] == 0 and a.score < b.score and a.minutes < b.minutes / 5


def test_unknown_history_is_left_out_and_said():
    t = assess(MEDIUM, [])
    assert "history" in t.unknown and "history" not in t.factors and "no git history" in triage.text(t)
    assert assess(MEDIUM, [], known_bugs=6).factors["history"][0] == 1.0 and "too few" in assess(MEDIUM, [], history=["x"]).unknown["history"]
    only = TriageConfig(weights=(("findings", 100), ("size", 0), ("tests", 0), ("critical", 0), ("history", 0)))
    assert assess(HIGH, [], config=only).score == 0 and assess(MEDIUM, [F("high", "confirmed")], config=only).score == 70


def test_labels_for_interfaces():
    t = assess([change("app/api.py", 5)], [], {"app/api.py": ["list_users: endpoint GET /users is gone"]})
    assert "breaking-change" in t.labels and "docs-needed" in t.labels
    t = assess([change("app/api.py", 5), change("docs/api.md", 2)], [], {"app/api.py": ["list_users: new endpoint GET /users"]})
    assert "breaking-change" not in t.labels and "docs-needed" not in t.labels
    assert "breaking-change" not in assess([change("app/api.py", 5)], [], {"app/api.py": ["_helper: parameter `x` removed"]}).labels
    assert "breaking-change" in assess([change("app/api.py", 5)], [F("high", "confirmed", rule_id="crossfile:removed-name")]).labels


def test_reviewers_come_from_teams_and_from_blame(tmp_path):
    def as_(name, mail, text, message):
        put(tmp_path, "app/auth/login.py", text)
        git(tmp_path, "add", "-A")
        git(tmp_path, "-c", f"user.name={name}", "-c", f"user.email={mail}", "commit", "-qm", message)
    git(tmp_path, "init", "-q")
    lines = [f"a{i} = {i}" for i in range(20)]
    as_("Alice A", "123+alice@users.noreply.github.com", "\n".join(lines) + "\n", "add login")
    as_("Bob B", "bob@corp.example", "\n".join(lines[:10] + [f"b{i} = {i}" for i in range(10)]) + "\n", "fix login crash")
    as_("Me", "me@corp.example", "\n".join(lines[:10] + [f"b{i} = {i}" for i in range(10)] + ["me = 1"]) + "\n", "fix again")
    put(tmp_path, "app/auth/login.py", "\n".join(["a0 = 'x'", *lines[1:10], *[f"b{i} = {i}" for i in range(9)], "b9 = 'y'", "me = 1"]) + "\n")
    with from_git(str(tmp_path)) as cs:
        t = triage.for_change(cs, [], {}, TriageConfig(team_mapping=(("auth", ("carol", "alice")), ("payments", ("dave",)))), "me", str(tmp_path))
    names = [w for w, _ in t.reviewers]
    assert names[0] == "alice" and "team for auth, wrote" in t.reviewers[0][1] and set(names) == {"alice", "carol", "Bob B"}         # not the author, not the payments team
    assert t.factors["history"] == (1.0, "67% of 3 earlier commits on these files were repairs")
    git(tmp_path, "commit", "-qam", "x")
    assert triage.git_history(str(tmp_path / "missing"), "HEAD", ["a"]) is None


def test_settings():
    c = config_file.parse("triage: {auto_label: true, auto_assign: true, risk_threshold: 50, team_mapping: {auth: [alice, '@bob'], payments: charlie}, weights: {size: 0}}").triage
    assert c.auto_label and c.risk_threshold == 50 and dict(c.team_mapping) == {"auth": ("alice", "bob"), "payments": ("charlie",)} and dict(c.weights)["size"] == 0 and dict(c.weights)["findings"] == 35
    for bad in ("triage: {risk_threshold: 500}", "triage: {team_mapping: [a]}", "triage: {team_mapping: {auth: []}}", "triage: {weights: {luck: 3}}", "triage: {auto_label: 1}",
                "triage: {weights: {findings: 0, size: 0, tests: 0, critical: 0, history: 0}}"):
        with pytest.raises(config_file.ConfigError):
            config_file.parse(bad)


def test_command_line(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    git(tmp_path, "init", "-q")
    put(tmp_path, "app/auth.py", "def login(name):\n    return name\n")
    commit(tmp_path)
    put(tmp_path, "app/auth.py", "import os\n\n\ndef login(name, secret):\n    os.system('check ' + name)\n    return name\n")
    assert cli.main(["--diff", "--static-only", "--triage"]) == 1
    out = capsys.readouterr().out
    assert "of 100 (high)" in out and "needs-tests" in out and "breaking-change" in out and "touches auth" in out
    assert cli.main(["app/auth.py", "--triage"]) == 2


class Hub:
    """Labels and review requests of the pull request."""

    def __init__(self, remote):  # noqa: F811
        self.labels, self.known, self.asked, pull = ["mine"], ["mine"], [], remote.pull
        named = lambda xs: [SimpleNamespace(name=x) for x in xs]  # noqa: E731
        pull.get_labels, remote.get_labels = lambda: named(self.labels), lambda: named(self.known)
        remote.create_label = lambda name, colour, text: self.known.append(name)
        pull.add_to_labels = lambda *xs: self.labels.extend(xs)
        pull.remove_from_labels = lambda x: self.labels.remove(x)
        pull.get_review_requests = lambda: ([SimpleNamespace(login=x) for x in self.asked], [])
        pull.get_reviews = lambda: []
        pull.create_review_request = lambda reviewers: self.asked.extend(reviewers)
        pull.user = SimpleNamespace(login="dev1")
        remote.has_in_collaborators = lambda who: who != "guest"
        remote.get_commits = lambda sha, path: [SimpleNamespace(author=SimpleNamespace(login=x)) for x in ("erin", "erin", "guest", "dev1")] + [SimpleNamespace(author=None)]


def test_labels_and_reviewers_on_github(remote):  # noqa: F811
    root, hub = remote.folder, Hub(remote)
    remote.full_name = "o/triage"
    github_bot.run_pr_review(remote, remote.pull, "tok", review_file=by_static)
    assert hub.labels == ["mine"] and hub.asked == [] and "**Risk:**" in remote.pull.issue_comments[0].body             # only shown: nobody asked for more
    put(root, ".codereview.yml", "triage: {auto_label: true, auto_assign: true}\n")
    commit(root)
    git(root, "checkout", "-q", "feature")
    git(root, "merge", "-q", "main")
    remote.pull.head.sha, remote.pull.base.sha = git(root, "rev-parse", "feature").strip(), git(root, "rev-parse", "main").strip()
    github_bot.run_pr_review(remote, remote.pull, "tok", review_file=by_static)
    assert {"mine", "bug-risk:high", "security", "needs-tests", "breaking-change"} <= set(hub.labels) and hub.asked == ["erin"]
    assert pr_state.review_of("o/triage", 7)["risk_score"] >= 60 and "| findings |" in remote.pull.issue_comments[0].body
    # repaired with a test: the App takes back its own labels and leaves the one a person set
    put(root, "app/users.py", (root / "app/users.py").read_text().split("\n\ndef search")[0].replace("fetch_user", "get_user") + "\n\ndef one() -> int:\n    return 1\n")
    put(root, "tests/test_one.py", "from app.users import one\n\n\ndef test_one() -> None:\n    assert one() == 1\n")
    commit(root)
    remote.pull.head.sha = git(root, "rev-parse", "feature").strip()
    github_bot.run_pr_review(remote, remote.pull, "tok", review_file=by_static)
    assert "mine" in hub.labels and "bug-risk:high" not in hub.labels and "needs-tests" not in hub.labels and "bug-risk:low" in hub.labels and hub.asked == ["erin"]
