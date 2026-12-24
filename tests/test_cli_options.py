"""Feature 6: output formats, severity filter, --fix, --watch, --quiet, the progress line and .codereview.yml."""
import io
import json

import pytest
from conftest import FakeLLM
from test_diff_parser import commit, git, put

import cli
import core.graph as graph
from app.config import get_settings
from core import config_file, progress, prompts
from core.models import Finding, Fix, Review

RISKY = 'import os\n\n\ndef run(cmd):\n    os.system("ls " + cmd)\n    return 1\n'


@pytest.fixture
def bad(tmp_path):
    p = tmp_path / "bad.py"
    p.write_text(RISKY)
    return p


def F(sev="high", status="confirmed", id_="CR-1", line=5):
    return Finding(agent="a", line=line, end_line=line, severity=sev, title="Shell, call: 100%", message="m1\nm2", status=status, id=id_, evidence="e")


def stub(monkeypatch, review):
    seen = []

    def run(name, code, **kw):
        seen.append((name, code, kw["options"]))
        return review(code) if callable(review) else review
    monkeypatch.setattr(cli, "run_review", run)
    return seen


# ---------------- formats ----------------

def test_formats(bad, capsys):
    assert cli.main([str(bad), "--static-only", "--format", "json"]) == 1
    assert json.loads(capsys.readouterr().out)["findings"]
    assert cli.main([str(bad), "--static-only", "--format", "sarif"]) == 1
    assert json.loads(capsys.readouterr().out)["version"] == "2.1.0"
    assert cli.main([str(bad), "--static-only", "--format", "github"]) == 1
    lines = capsys.readouterr().out.strip().split("\n")
    assert lines[0].startswith("::error file=") and ",line=5,endLine=5,title=[critical]" in lines[0] and all(x.startswith("::") for x in lines)


def test_github_annotation_is_escaped():
    a = cli.github_annotation("a,b.py", F())
    assert a == "::error file=a%2Cb.py,line=5,endLine=5,title=[high] Shell%2C call%3A 100%25::m1%0Am2%0AEvidence: e"
    assert cli.github_annotation("a.py", F("medium")).startswith("::warning ") and cli.github_annotation("a.py", F("low")).startswith("::notice ")
    assert cli.github_annotation("a.py", F("critical", "unverified")).startswith("::notice ") and "(not proven)" in cli.github_annotation("a.py", F(status="unverified"))


def test_colours_only_on_a_terminal(bad, capsys, monkeypatch):
    cli.main([str(bad), "--static-only"])
    assert "\033[" not in capsys.readouterr().out
    monkeypatch.setenv("FORCE_COLOR", "1")
    cli.main([str(bad), "--static-only"])
    out = capsys.readouterr().out
    assert "\033[91m" in out and cli.COLOURS["critical"] == "\033[91m" and cli.COLOURS["high"] == "\033[93m" and cli.COLOURS["medium"] == "\033[94m"
    monkeypatch.delenv("FORCE_COLOR")
    cli._set_colours()


# ---------------- severity, quiet ----------------

def test_severity_filter(bad, capsys):
    assert cli.main([str(bad), "--static-only", "--json", "--severity", "low,info"]) == 0
    assert {f["severity"] for f in json.loads(capsys.readouterr().out)["findings"]} <= {"low", "info"}
    assert cli.main([str(bad), "--static-only", "--severity", "critical"]) == 1
    assert "of other severities are not shown" in capsys.readouterr().out
    with pytest.raises(SystemExit) as e:
        cli.main([str(bad), "--severity", "huge"])
    assert e.value.code == 2


def test_quiet_exit_codes(bad, tmp_path, capsys, monkeypatch):
    ok = tmp_path / "ok.py"
    ok.write_text("def add(a: int, b: int) -> int:\n    return a + b\n")
    assert cli.main([str(ok), "--static-only", "--quiet"]) == 0 and cli.main([str(bad), "--static-only", "--quiet"]) == 1
    assert capsys.readouterr().out == ""
    assert cli.main([str(tmp_path / "gone.py"), "--quiet"]) == 2
    monkeypatch.setattr(cli, "run_review", lambda *a, **k: (_ for _ in ()).throw(cli.LLMError("no model")))
    assert cli.main([str(ok), "--quiet"]) == 2 and cli.main([str(ok)]) == 3
    assert "no model" in capsys.readouterr().err


def test_quiet_counts_what_the_filter_shows(tmp_path, monkeypatch):
    p = tmp_path / "a.py"
    p.write_text("x = 1\n")
    stub(monkeypatch, Review(filename="a.py", language="python", risk="medium", summary="", findings=[F("medium"), F("medium", "unverified")]))
    assert cli.main([str(p), "--quiet"]) == 0                                 # GATE_SEVERITY is high
    assert cli.main([str(p), "--quiet", "--severity", "critical,high,medium"]) == 1
    assert cli.main([str(p), "--quiet", "--severity", "medium", "--fail-on", "high"]) == 0


# ---------------- --fix ----------------

def with_fix(status="verified"):
    fx = Fix(id="FX", finding_id="CR-1", finding_title="t", line=5, end_line=5, original="", replacement="    subprocess.run(['ls', cmd])",
             diff="", status=status, requires_env=["LS_KEY"])
    return Review(filename="bad.py", language="python", risk="high", summary="", findings=[F()], fixes=[fx])


def test_fix_writes_verified_fixes_only(bad, monkeypatch, capsys):
    stub(monkeypatch, with_fix("unverified"))
    assert cli.main([str(bad), "--fix"]) == 1 and bad.read_text() == RISKY and "no verified fix to write" in capsys.readouterr().err
    stub(monkeypatch, with_fix())
    assert cli.main([str(bad)]) == 1 and bad.read_text() == RISKY             # nothing is written without the option
    assert cli.main([str(bad), "--fix"]) == 1
    err = capsys.readouterr().err
    assert "subprocess.run(['ls', cmd])" in bad.read_text() and "1 verified fix(es) written" in err and "environment variable LS_KEY" in err


def test_fix_in_a_change(tmp_path, monkeypatch):
    git(tmp_path, "init", "-q")
    put(tmp_path, "bad.py", "x = 1\n")
    commit(tmp_path)
    put(tmp_path, "bad.py", RISKY)
    from core import pr_reviewer
    monkeypatch.setattr(pr_reviewer, "run_review", lambda *a, **k: with_fix())
    assert cli.main(["--diff", "--repo", str(tmp_path), "--fix"]) == 1
    assert "subprocess.run" in (tmp_path / "bad.py").read_text()


@pytest.mark.parametrize("args, says", [(["--fix", "--diff", "--staged"], "--fix changes files"), (["--fix", "--pr", "u"], "--fix changes files"),
                                        (["--fix", "--diff", "a..b"], "--fix changes files"), (["a.py", "--fix", "--static-only"], "--fix needs the agents"),
                                        (["--watch", "--pr", "u"], "--watch works"), ([], "Nothing to review")])
def test_options_that_do_not_go_together(args, says, capsys):
    assert cli.main(args) == 2 and says in capsys.readouterr().err


# ---------------- --watch ----------------

def test_watch_runs_again_after_a_change_and_ignores_its_own_writes():
    states, runs = iter("aa" "a" "a" "bcc" "d" "d" "d" "ee" "e"), []
    #                   settle, after the run, no change, b then c settles, the run itself wrote d, no change, e
    code = cli.watch(lambda: runs.append(1) or 1, lambda: next(states), pause=0, rounds=3)
    assert len(runs) == 3 and code == 1


def test_watch_stops_at_a_typing_mistake(tmp_path, capsys):
    assert cli.main([str(tmp_path / "gone.py"), "--watch"]) == 2


def test_watch_state_follows_files_and_diffs(tmp_path):
    git(tmp_path, "init", "-q")
    put(tmp_path, "a.py", "x = 1\n")
    commit(tmp_path)
    args = cli._parser().parse_args(["--diff", "--repo", str(tmp_path)])
    before = cli._state(args)
    put(tmp_path, "a.py", "x = 2\n")
    assert cli._state(args) != before
    args = cli._parser().parse_args([str(tmp_path / "a.py"), str(tmp_path / "gone.py")])
    before = cli._state(args)
    put(tmp_path, "a.py", "x = 22\n")
    assert cli._state(args) != before and "missing" in before


# ---------------- progress ----------------

def test_progress_line(monkeypatch, tmp_path):
    monkeypatch.setattr(progress, "_file", lambda: tmp_path / "timings.json")
    assert progress.expected_seconds("standard") is None
    out = io.StringIO()
    p = progress.Progress("standard", out=out, live=True)
    p.emit({"type": "node", "node": "bug", "status": "start"})
    p.emit({"type": "node", "node": "static", "status": "done"})
    assert "bug hunter" in p.line() and "8%" in p.line() and "left" not in p.line()          # no earlier run: no estimate
    p.close()
    assert out.getvalue().endswith("\r") and p.line()
    progress.remember("standard", 100)
    progress.remember("standard", 200)
    assert progress.expected_seconds("standard") == 150
    p = progress.Progress("standard", live=False)
    assert "about 2:" in p.left()
    p.start -= 500
    assert p.left() == "longer than last time"


def test_progress_over_several_files(monkeypatch, tmp_path):
    monkeypatch.setattr(progress, "_file", lambda: tmp_path / "timings.json")
    p = progress.Progress("standard", live=False)
    p.emit({"type": "file", "path": "a.py", "status": "start", "done": 0, "total": 4})
    p.emit({"type": "node", "node": "bug", "status": "start", "file": "a.py"})
    p.start -= 60
    p.emit({"type": "file", "path": "a.py", "status": "done", "done": 1, "total": 4, "seconds": 60})
    assert p.share() == 0.25 and "1/4 files" in p.line() and p.left().startswith("about 3:") and "bug hunter" not in p.line()


# ---------------- .codereview.yml ----------------

GOOD = """
mode: deep
severity_threshold: medium
fail_on: low
ignore_patterns: ["*.test.*", "migrations/"]
llm_provider: auto
custom_rules:
  - "All database queries must use   parameterized statements"
  - No hardcoded credentials
"""


def test_config_file_is_read():
    c = config_file.parse(GOOD)
    assert (c.mode, c.severity_threshold, c.fail_on, c.llm_provider) == ("deep", "medium", "low", "auto")
    assert c.ignore_patterns == ("*.test.*", "migrations/") and c.custom_rules[0] == "All database queries must use parameterized statements"
    assert config_file.parse("") == config_file.ReviewConfig() and config_file.shown_severities("medium") == ("critical", "high", "medium")
    assert config_file.parse("fail_on: none").fail_on == "none"


@pytest.mark.parametrize("text, says", [("mode: turbo", "mode must be one of"), ("mdoe: deep", "unknown setting mdoe"), ("- a", "must hold settings"),
                                        ("a: [", "not valid YAML"), ("custom_rules: text", "must be a list"), ("custom_rules: [1]", "must be a list"),
                                        ("custom_rules: ['" + "x" * 400 + "']", "at most"), ("mode: !!python/object/apply:os.system ['x']", "not valid YAML")])
def test_mistakes_in_the_config_are_errors(text, says):
    with pytest.raises(config_file.ConfigError, match=says):
        config_file.parse(text)


def test_config_in_the_command_line(bad, tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".codereview.yml").write_text(GOOD)
    seen = stub(monkeypatch, Review(filename="bad.py", language="python", risk="low", summary="", findings=[F("low"), F("medium", "unverified")]))
    assert cli.main([str(bad), "--json"]) == 0                                # the low finding is below the threshold: not shown, not counted
    assert len(json.loads(capsys.readouterr().out)["findings"]) == 1
    assert seen[0][2].mode == "deep" and seen[0][2].rules[1] == "No hardcoded credentials"
    cli.main([str(bad), "--mode", "fast"])
    assert seen[1][2].mode == "fast"                                          # the command line wins
    (tmp_path / ".codereview.yml").write_text("mode: turbo\n")
    assert cli.main([str(bad)]) == 2 and "mode must be one of" in capsys.readouterr().err
    assert cli.main([str(bad), "--config", str(tmp_path / "none.yml")]) == 2


def test_a_repository_cannot_switch_on_a_hosted_provider(bad, tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("LLM_PROVIDER", "ollama")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-x")
    monkeypatch.setenv("ALLOW_HOSTED_CODE", "")
    get_settings.cache_clear()
    try:
        seen = []
        monkeypatch.setattr(cli, "run_review", lambda *a, **k: seen.append(get_settings().llm_provider) or
                            Review(filename="b", language="python", risk="low", summary=""))
        (tmp_path / ".codereview.yml").write_text("llm_provider: openai\n")
        cli.main([str(bad)])
        assert seen == ["ollama"] and "ignored" in capsys.readouterr().err
        cli.main([str(bad), "--config", ".codereview.yml"])                   # named by the user: his decision
        assert seen == ["ollama", "openai"]
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()


def test_change_takes_settings_from_before_the_change(tmp_path, monkeypatch, capsys):
    git(tmp_path, "init", "-q")
    put(tmp_path, ".codereview.yml", "ignore_patterns: ['skip/']\nseverity_threshold: high\n")
    put(tmp_path, "a.py", "x = 1\n")
    commit(tmp_path)
    put(tmp_path, ".codereview.yml", "ignore_patterns: ['*.py']\n")
    put(tmp_path, "a.py", RISKY)
    put(tmp_path, "skip/b.py", RISKY)
    git(tmp_path, "add", "-A")
    assert cli.main(["--diff", "--repo", str(tmp_path), "--static-only", "--json"]) == 1
    data = json.loads(capsys.readouterr().out)
    files = {f["path"]: f for f in data["files"]}
    assert files["skip/b.py"]["skipped"] == "ignored (skip/)" and {f["severity"] for f in files["a.py"]["review"]["findings"]} <= {"critical", "high"}
    assert any("other severities" in n for n in data["notes"])


def test_rules_reach_the_agents(monkeypatch, fake):
    monkeypatch.setattr(graph, "get_client", lambda r, *a: FakeLLM(r, delay=0))
    graph.run_review("a.py", 'def f(db, x):\n    return db.execute("SELECT 1 WHERE a = " + x)\n', options=graph.Options(mode="deep", rules=("Never use tabs",)))
    told = {role for role, _, p in FakeLLM.calls if "- Never use tabs" in p}
    assert told >= {"bug", "security"} and "performance" not in told and "tests" not in told
    assert "Rules of this project" not in prompts.critic_prompt("a.py", "python", "x", [], [], "", "off")


def test_pull_request_settings_come_from_the_base_and_mistakes_are_told(tmp_path):
    from types import SimpleNamespace

    from app.github_bot import repo_settings
    assert repo_settings(SimpleNamespace(config_text=GOOD, own_copy="", rule_files=(), before=lambda p: None))[0].mode == "deep"
    cfg, notes = repo_settings(SimpleNamespace(config_text="mode: turbo"))
    assert cfg == config_file.ReviewConfig() and "were not used" in notes[0]
