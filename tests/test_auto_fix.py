"""Phase 4, feature 2: verified fixes on the branch of a pull request (core/auto_fix.py, core/suite.py)."""
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_diff_parser import commit, git, put

import cli
from app.config import get_settings
from core import auto_fix, sandbox, suite
from core.change_source import ChangeError, from_pull_request
from core.models import Finding, Fix, FixEdit, Review
from core.pr_reviewer import ChangeReview, FileResult

OLD = "def mean(xs):\n    return sum(xs) / len(xs)\n"
NEW = '''def mean(xs):
    return sum(xs) / len(xs)


def last(xs):
    return xs[len(xs)]


def first(xs):
    return xs[1]


def load(db, name):
    return db.execute("SELECT * FROM t WHERE n = '" + name + "'")
'''
TESTS = "from stats import first, last, mean\n\n\ndef test_mean():\n    assert mean([1, 3]) == 2\n\n\ndef test_names():\n    assert first and last\n"
URL = "https://github.com/acme/shop/pull/7"


def finding(fid, line, title, **kw):
    return Finding(id=fid, title=title, message=title, line=line, end_line=line, severity=kw.pop("severity", "high"), agent=kw.pop("agent", "Bug"), status="confirmed", **kw)


def fix(fid, line, text, **kw):
    return Fix(id=f"fix-{fid}", finding_id=fid, finding_title=fid, line=line, end_line=line, original="", replacement=text, diff="", status=kw.pop("status", "verified"), regression_risk=kw.pop("regression_risk", "low"), **kw)


def review(*pairs, path="stats.py"):
    r = Review(filename=path, language="python", summary="", risk="low", findings=[f for f, _ in pairs], fixes=[x for _, x in pairs if x])
    return ChangeReview(id="1", label="acme/shop#7", files=[FileResult(path=path, status="modified", review=r)])


LAST = (finding("last", 6, "Index past the end"), fix("last", 6, "    return xs[-1]"))
FIRST = (finding("first", 10, "Skips the first element", severity="medium"), fix("first", 10, "    return xs[0]"))
SQL = (finding("sql", 14, "SQL injection", agent="Security", category="sql"), fix("sql", 14, '    return db.execute("SELECT * FROM t WHERE n = ?", (name,))'))


@pytest.fixture
def pull(tmp_path, monkeypatch):
    """A pull request in a real git repository: GitHub's API is replaced, git is not."""
    work, bare = tmp_path / "work", tmp_path / "shop.git"
    work.mkdir()
    git(work, "init", "-q", "-b", "main")
    put(work, "stats.py", OLD)
    put(work, "tests/test_stats.py", "from stats import mean\n\n\ndef test_mean():\n    assert mean([1, 3]) == 2\n")
    commit(work, "first")
    base = git(work, "rev-parse", "HEAD").strip()
    git(work, "checkout", "-q", "-b", "feature")
    put(work, "stats.py", NEW)
    put(work, "tests/test_stats.py", TESTS)
    commit(work, "more")
    git(tmp_path, "clone", "-q", "--bare", str(work), str(bare))
    git(bare, "config", "uploadpack.allowAnySHA1InWant", "true")
    p = SimpleNamespace(work=work, bare=bare, base=base, state="open", tip=lambda b="feature": git(bare, "rev-parse", b).strip())
    p.head = p.tip()

    def api(url, _token):
        if "/compare/" in url:
            return {"merge_base_commit": {"sha": base}}
        where = {"clone_url": str(bare)}
        return {"state": p.state, "html_url": URL, "title": "t", "body": "", "base": {"sha": git(bare, "rev-parse", "main").strip(), "ref": "main", "repo": where}, "head": {"sha": p.head, "ref": "feature", "repo": where}}
    for module in ("core.change_source", "core.auto_fix", "core.conflict_resolver"):
        monkeypatch.setattr(f"{module}._api", api, raising=False)
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    return p


def test_fixes_are_checked_with_the_tests_and_pushed(pull):
    with from_pull_request(URL) as cs:
        made = auto_fix.make(review(LAST, FIRST, SQL), cs)
        assert made.may_push, made.why_not
        assert [i.title for i in made.of("applied")] == ["Index past the end", "Skips the first element"]
        assert [(i.title, i.reason) for i in made.of("person")] == [("SQL injection", "a security fix needs a person")]
        assert "2 passed" in made.tests
        assert pull.tip() == pull.head                         # nothing is pushed by looking
        auto_fix.push(made, cs.root, cs.head, auto_fix.target_of(URL, cs.head))
    assert git(pull.bare, "rev-parse", "feature^").strip() == pull.head
    text = git(pull.bare, "show", "feature:stats.py")
    assert "return xs[-1]" in text and "return xs[0]" in text and "+ name +" in text
    message = git(pull.bare, "log", "-1", "--format=%B|%an", "feature")
    assert message.startswith("fix: apply AI-suggested fixes from code review\n") and "stats.py:6 Index past the end" in message and message.strip().endswith("|CodeReview Agent")
    assert auto_fix.own_commit(message) and git(pull.bare, "diff", "--name-only", "feature^", "feature").split() == ["stats.py"]


def test_a_fix_that_breaks_a_test_is_left_out_and_the_others_stay(pull):
    bad = (finding("mean", 2, "Divides by zero", severity="critical"), fix("mean", 2, "    return 0"))
    with from_pull_request(URL) as cs:
        made = auto_fix.make(review(bad, LAST, FIRST), cs)
    assert [i.title for i in made.of("applied")] == ["Index past the end", "Skips the first element"] and made.may_push
    assert [i.title for i in made.of("skipped")] == ["Divides by zero"] and "tests fail with it: 1 failed" in made.of("skipped")[0].reason
    assert "return 0" not in made.files["stats.py"] and "2 passed" in made.tests


def test_nothing_is_pushed_without_passing_tests(pull, monkeypatch):
    with from_pull_request(URL) as cs:
        put(Path(cs.root), "tests/test_red.py", "def test_red():\n    assert False\n")
        made = auto_fix.make(review(LAST), cs)
        assert not made.may_push and "do not pass even without the fixes" in made.why_not
        with pytest.raises(ChangeError, match="nothing was pushed"):
            auto_fix.push(made, cs.root, cs.head, auto_fix.Target(str(pull.bare), "feature", "t"))
    with from_pull_request(URL) as cs:
        made = auto_fix.make(review(LAST), cs, allow_local=False)
        assert sandbox.docker_available() or (not made.may_push and "Docker is not running" in made.why_not)
    with from_pull_request(URL) as cs:
        (Path(cs.root) / "tests/test_stats.py").unlink()
        assert "no tests" in auto_fix.make(review(LAST), cs).why_not
        assert auto_fix.make(review(LAST), cs, auto_fix.AutoFixConfig(without_tests=True)).may_push
    assert pull.tip() == pull.head


def test_which_fixes_are_taken():
    env = (finding("env", 3, "Secret in code"), fix("env", 3, "x", requires_env=["KEY"]))
    risky = (finding("risky", 4, "Rewrites"), fix("risky", 4, "x", regression_risk="high"))
    unsure = (finding("unsure", 5, "Maybe"), fix("unsure", 5, "x", status="unverified"))
    many = [(finding(f"m{i}", 20 + i, f"m{i}", severity="low"), fix(f"m{i}", 20 + i, "x")) for i in range(12)]
    chosen, items = auto_fix.candidates(review(env, risky, unsure, LAST, *many), 10)
    assert len(chosen) == 10 and chosen[0].finding.id == "last"
    why = {i.title: (i.outcome, i.reason) for i in items}
    assert why["Secret in code"][0] == why["Rewrites"][0] == "person" and "Maybe" not in why and "more than 10" in why["m11"][1]
    other = review(LAST, path="other.py")
    other.files[0].path = "changed.py"
    assert auto_fix.candidates(other, 10)[1][0].reason == "the file is not part of the pull request"


def test_a_fix_with_a_new_finding_or_a_syntax_error_is_left_out(pull):
    worse = (finding("a", 6, "A"), fix("a", 6, "    return eval(str(xs[-1]))"))
    broken = (finding("b", 10, "B"), fix("b", 10, "    return xs[0"))
    with from_pull_request(URL) as cs:
        made = auto_fix.make(review(worse, broken), cs)
    reasons = {i.title: i.reason for i in made.items}
    assert "find something new" in reasons["A"] and "does not parse" in reasons["B"] and not made.may_push and not made.files


def test_a_branch_that_moved_is_left_alone(pull):
    with from_pull_request(URL) as cs:
        made = auto_fix.make(review(LAST), cs)
        put(pull.work, "new.txt", "x")
        commit(pull.work, "somebody else")
        git(pull.work, "push", "-q", str(pull.bare), "feature")
        moved = pull.tip()
        with pytest.raises(ChangeError, match="push was refused"):      # GitHub's API still tells the old commit
            auto_fix.push(made, cs.root, cs.head, auto_fix.target_of(URL, cs.head))
        pull.head = moved
        with pytest.raises(ChangeError, match="review it again"):
            auto_fix.target_of(URL, cs.head)
    pull.state = "closed"
    with pytest.raises(ChangeError, match="not open"):
        auto_fix.target_of(URL, moved)
    assert pull.tip() == moved


def test_windows_line_ends_stay_and_a_fix_can_have_two_edits(pull):
    (pull.work / "stats.py").write_bytes(b"def f(xs):\r\n    return xs[1]\r\n")
    git(pull.work, "-c", "core.autocrlf=false", "add", "stats.py")
    commit(pull.work, "crlf")
    git(pull.work, "push", "-q", str(pull.bare), "feature")
    pull.head = pull.tip()
    x = fix("first", 2, "", edits=[FixEdit(line=1, end_line=0, replacement="import math"), FixEdit(line=2, end_line=2, replacement="    return math.floor(xs[0])")])
    with from_pull_request(URL) as cs:
        made = auto_fix.make(review((finding("first", 2, "First"), x)), cs, tests=suite.SuiteConfig(command="python -c 1"))
        assert made.may_push, made.why_not
        auto_fix.push(made, cs.root, cs.head, auto_fix.target_of(URL, cs.head))
    assert git(pull.bare, "show", "feature:stats.py") == "import math\r\ndef f(xs):\r\n    return math.floor(xs[0])\r\n"


def test_line_ends_are_those_of_the_commit_not_of_the_disk(pull, tmp_path, monkeypatch):
    """git for Windows checks files out with CRLF; the pushed commit must not change every line of the file."""
    (tmp_path / "gitconfig").write_text("[core]\n\tautocrlf = true\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    with from_pull_request(URL) as cs:
        assert b"\r\n" in (Path(cs.root) / "stats.py").read_bytes()
        made = auto_fix.make(review(LAST), cs)
        auto_fix.push(made, cs.root, cs.head, auto_fix.target_of(URL, cs.head))
    assert git(pull.bare, "diff", "--numstat", "feature^", "feature").split()[:2] == ["1", "1"]


def test_the_command_line(pull, monkeypatch, capsys):
    monkeypatch.setattr(cli, "review_change", lambda cs, **kw: review(LAST, SQL).model_copy(update={"gate": {"blocked": False, "threshold": "high", "reasons": [], "blocking": [], "counted": 0}}))
    monkeypatch.setattr(cli, "_print_change", lambda *a: None)
    monkeypatch.setattr(cli, "_print_verdict", lambda *a: None)
    assert cli.main(["--pr", URL, "--auto-fix"]) == 0
    out = capsys.readouterr().out
    assert "+    return xs[-1]" in out and "Waiting for a person" in out and "--push puts these fixes" in out and pull.tip() == pull.head
    assert cli.main(["--pr", URL, "--auto-fix", "--push", "--dry-run"]) == 0 and pull.tip() == pull.head
    assert cli.main(["--pr", URL, "--auto-fix", "--push"]) == 0
    assert f"Pushed {pull.tip()[:10]} to feature" in capsys.readouterr().out and pull.tip() != pull.head


@pytest.mark.parametrize("args", [["--auto-fix"], ["--auto-fix", "x.py"], ["--pr", URL, "--push"], ["--pr", URL, "--auto-fix", "--static-only"], ["--pr", URL, "--auto-fix", "--max-fixes", "0"],
                                  ["--pr", "https://gitlab.com/a/b/-/merge_requests/1", "--auto-fix"], ["--diff", "--conflicts"]])
def test_options_that_do_not_go_together(args, capsys):
    assert cli.main(args) == 2 and capsys.readouterr().err


# ---------------- the project's tests ----------------

def test_how_the_tests_of_a_project_are_found(tmp_path):
    assert suite.plan_for(str(tmp_path)) is None
    put(tmp_path, "package.json", '{"scripts": {"test": "echo \\"Error: no test specified\\" && exit 1"}}')
    assert suite.plan_for(str(tmp_path)) is None
    put(tmp_path, "package.json", '{"scripts": {"test": "jest"}}')
    assert suite.plan_for(str(tmp_path)).command == "npm test --silent"
    put(tmp_path, "test_a.py", "")
    assert "pytest" in suite.plan_for(str(tmp_path)).command and suite.plan_for(str(tmp_path)).image == get_settings().sandbox_image
    own = suite.plan_for(str(tmp_path), suite.SuiteConfig(command="go test ./...", setup="go mod download", timeout=60))
    assert own == suite.Plan("go test ./...", "golang:1.23", "go mod download", 60)


def test_a_local_run_has_no_secrets_and_changes_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv("MY_API_TOKEN", "secret")
    put(tmp_path, ".env", "PASSWORD=1")
    put(tmp_path, "test_a.py", "import os\n\n\ndef test_a():\n    assert 'MY_API_TOKEN' not in os.environ and not os.path.exists('.env')\n    open('left.txt', 'w').close()\n")
    with suite.open_suite(str(tmp_path), suite.plan_for(str(tmp_path))) as s:
        assert s.run().ok
        s.put("test_a.py", "def test_a():\n    assert 0\n")
        assert (s.run().ok, s.run().summary.split(" in ")[0]) == (False, "1 failed")
        s.put("test_a.py", None)
        assert s.run().empty
        with pytest.raises(suite.SuiteError):
            s.put("../x.py", "")
        folder = s.folder
    assert not folder.exists() and not (tmp_path / "left.txt").exists()


def test_no_docker_means_no_tests(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox, "docker_available", lambda: False)
    plan = suite.Plan("python -c 1", "x")
    for mode, word in (("off", "switched off"), ("docker", "Docker is not running")):
        monkeypatch.setattr(suite, "get_settings", lambda mode=mode: SimpleNamespace(sandbox_mode=mode))
        with pytest.raises(suite.SuiteError, match=word):
            suite.open_suite(str(tmp_path), plan)
    monkeypatch.setattr(suite, "get_settings", lambda: SimpleNamespace(sandbox_mode="local"))
    with pytest.raises(suite.SuiteError, match="Docker is not running"):
        suite.open_suite(str(tmp_path), plan, allow_local=False)


@pytest.mark.skipif(not sandbox.docker_available(), reason="needs Docker")
def test_in_docker_without_network_and_without_this_machine(tmp_path):
    put(tmp_path, "test_a.py", "import os, socket\nimport pytest\n\n\ndef test_a():\n    with pytest.raises(OSError):\n        socket.create_connection(('1.1.1.1', 80), 2)\n    assert not os.path.exists('/home/claude') and not os.path.exists('.env')\n")
    put(tmp_path, ".env", "PASSWORD=1")
    plan = suite.plan_for(str(tmp_path))
    try:
        s = suite.DockerSuite(str(tmp_path), suite.Plan(plan.command, plan.image, "python -c \"open('made', 'w').close()\" && (python -m pytest --version || pip install -q pytest)", 60))
    except suite.SuiteError as e:
        pytest.skip(str(e))
    with s:
        assert s.run().ok, s.run().log
        assert s.read("made") == "" and s.read("nothing") is None
        s.put("deep/er/test_b.py", "def test_b():\n    assert 0\n")
        r = s.run()
        assert not r.ok and "1 failed, 1 passed" in r.summary
        s.put("test_a.py", "import time\ntime.sleep(60)\n")
        s.plan = suite.Plan(plan.command, plan.image, timeout=2)
        assert "stopped after 2 seconds" in s.run().log


# ---------------- the GitHub App ----------------

def test_the_app_pushes_only_when_server_and_repository_allow_it(pull, monkeypatch):
    from app import github_bot
    from core.config_file import ReviewConfig, parse
    monkeypatch.setattr(github_bot.store, "audit", lambda *a, **k: None)
    on, off = parse("auto_fix: true"), ReviewConfig()
    where = SimpleNamespace(full_name="acme/shop", clone_url=str(pull.bare))
    pr = SimpleNamespace(number=7, head=SimpleNamespace(sha=pull.head, ref="feature", repo=where))
    repo = SimpleNamespace(full_name="acme/shop", get_pull=lambda _n: SimpleNamespace(head=SimpleNamespace(sha=pull.tip())))

    def go(allowed, cfg, pr=pr):
        monkeypatch.setattr(github_bot, "get_settings", lambda: SimpleNamespace(allow_auto_fix=allowed, pr_tests_without_docker=True))
        with from_pull_request(URL) as cs:
            return github_bot.push_fixes(repo, pr, "t", review(LAST, SQL), cs, cfg)
    assert go(False, on) is None and go(True, off) is None
    fork = SimpleNamespace(number=7, head=SimpleNamespace(sha=pull.head, ref="feature", repo=SimpleNamespace(full_name="other/shop", clone_url="x")))
    assert go(True, on, fork) is None and pull.tip() == pull.head
    made = go(True, on)
    assert made.commit == pull.tip() and "Waiting for a person" in auto_fix.comment(made) and made.commit in auto_fix.comment(made)
    pull.head = pull.tip()
    pr.head.sha = pull.head
    assert go(True, on) is None and pull.tip() == pull.head              # its own commit does not start the next round


def test_settings():
    from core.config_file import ConfigError, parse
    c = parse('tests: {command: "pytest -q", image: "my/image:1", timeout: 30}\nauto_fix: {enabled: true, max_fixes: 3}')
    assert c.tests == suite.SuiteConfig("pytest -q", "", "my/image:1", 30) and c.auto_fix == auto_fix.AutoFixConfig(True, 3)
    for bad in ("tests: {image: --privileged}", "tests: {command: ''}", "auto_fix: {max_fixes: 0}", "auto_fix: yes please", "tests: pytest"):
        with pytest.raises(ConfigError):
            parse(bad)


@pytest.mark.skipif(not sandbox.docker_available(), reason="needs Docker")
def test_the_whole_way_in_docker(pull, monkeypatch):
    from dataclasses import replace
    s = replace(get_settings(), sandbox_mode="docker")
    monkeypatch.setattr(suite, "get_settings", lambda: s)
    bad = (finding("mean", 2, "Divides by zero", severity="critical"), fix("mean", 2, "    return 0"))
    with from_pull_request(URL) as cs:
        made = auto_fix.make(review(bad, LAST, FIRST), cs, tests=suite.SuiteConfig(setup="python -m pytest --version || pip install -q pytest"))
    if "could not run" in made.why_not:
        pytest.skip(made.why_not)
    assert made.may_push and len(made.of("applied")) == 2 and "1 failed" in made.of("skipped")[0].reason
