"""Phase 7: quality gate, CLI CI mode, changed-lines scope, no duplicate comments, check runs, webhook dedup."""
import hashlib
import hmac
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import FakeLLM
from fastapi.testclient import TestClient
from github.GithubException import GithubException

import cli
import core.graph as graph
from app import github_bot, main
from core import gate, static
from core.diff_utils import added_lines
from core.graph import run_static_review
from core.models import Finding, Review

ROOT = Path(__file__).resolve().parent.parent
RISKY = 'import os\n\n\ndef run(cmd):\n    os.system("ls " + cmd)\n    return 1\n'


def F(sev, status, line=1, **kw):
    return Finding(agent="a", line=line, end_line=line, severity=sev, title=kw.pop("title", "t"), message="m",
                   status=status, **kw)


# ---------------- gate ----------------

def test_gate_blocks_only_on_verified_findings():
    unproven = [F("critical", "unverified"), F("high", "unverified")]
    r = gate.evaluate(unproven, "high")
    assert r["blocked"] is False and r["unverified_not_counted"] == 2
    assert gate.evaluate([F("high", "confirmed")], "high")["blocked"] is True
    assert gate.evaluate([F("high", "supported")], "high")["blocked"] is True
    assert gate.evaluate([F("medium", "confirmed")], "high")["blocked"] is False
    assert gate.evaluate([F("medium", "confirmed")], "medium")["blocked"] is True
    assert gate.evaluate([F("critical", "confirmed")], "none")["blocked"] is False
    assert gate.evaluate([F("critical", "rejected")], "low")["blocked"] is False
    scoped = gate.evaluate([F("critical", "confirmed", line=9)], "high", lines={1, 2})
    assert scoped["blocked"] is False
    assert "Blocked" in gate.describe(gate.combine([r, gate.evaluate([F("high", "confirmed")], "high")]))


def test_cli_static_gate_exit_codes(tmp_path, capsys):
    bad, ok = tmp_path / "bad.py", tmp_path / "ok.py"
    bad.write_text(RISKY)
    ok.write_text("def add(a: int, b: int) -> int:\n    return a + b\n")
    assert cli.main([str(bad), "--static-only", "--fail-on", "high"]) == 1
    assert cli.main([str(bad), "--static-only", "--fail-on", "none"]) == 0
    assert cli.main([str(ok), "--static-only", "--fail-on", "low"]) == 0
    assert cli.main([str(tmp_path / "missing.py"), "--static-only"]) == 2
    capsys.readouterr()
    assert cli.main([str(bad), str(ok), str(tmp_path / "gone.py"), "--static-only", "--json"]) == 1
    out = json.loads(capsys.readouterr().out)
    assert len(out["reviews"]) == 2 and out["gate"]["blocked"] and out["gate"]["blocking"][0]["status"] == "confirmed"


def test_cli_runs_as_a_script(tmp_path):
    f = tmp_path / "bad.py"
    f.write_text(RISKY)
    p = subprocess.run([sys.executable, str(ROOT / "cli.py"), str(f), "--static-only"], capture_output=True,
                       text=True, cwd=ROOT, timeout=120)
    assert p.returncode == 1 and "Blocked" in p.stdout


# ---------------- deterministic precision fixes found by the gate ----------------

def test_process_without_shell_is_a_hint_not_critical():
    code = 'import subprocess\n\n\ndef ls(d: str) -> None:\n    subprocess.run(["ls", d], check=True)\n'
    r = run_static_review("a.py", code)
    b603 = [f for f in r.findings if f.rule_id == "bandit:B603"]
    assert b603 and all(f.severity in ("info", "low") and f.category == "process" for f in b603)
    assert not gate.evaluate(r.findings, "medium")["blocked"]


def test_patterns_inside_string_literals_and_non_security_hashes():
    lines = ['PATTERN = r"os\\.system\\(|child_process|eval\\("', 'h = hashlib.sha1(b, usedforsecurity=False)',
             'h2 = hashlib.md5(data)', 'os.system("rm " + p)']
    titles = [(f.line, f.title) for f in static._rules_any_language(lines, "python")]
    assert (3, "Weak hash (MD5/SHA-1)") in titles and (4, "Shell command execution") in titles
    assert not [t for t in titles if t[0] in (1, 2)]


# ---------------- PR review ----------------

PATCH = "@@ -1,3 +1,6 @@\n import os\n \n \n+def run(cmd):\n+    os.system(\"ls \" + cmd)\n+    return 1\n"


def test_added_lines_and_scope():
    assert added_lines(PATCH) == {4, 5, 6}
    review = Review(filename="a.py", language="python", risk="high", summary="s",
                    findings=[F("high", "confirmed", line=5), F("low", "confirmed", line=1)])
    scoped, out = github_bot.scope_to_changed(review, PATCH)
    assert [f.line for f in scoped.findings] == [5] and out == 1


class FakeComment:
    def __init__(self, body):
        self.body = body
        self.edits = []

    def edit(self, body):
        self.body = body
        self.edits.append(body)


class FakePR:
    number = 7

    def __init__(self):
        self.head = SimpleNamespace(sha="abc1234def", repo=SimpleNamespace(clone_url="https://github.com/o/r.git"))
        self.issue_comments, self.review_comments, self.reviews = [], [], []

    def get_files(self):
        return [SimpleNamespace(filename="app/run.py", patch=PATCH, status="modified", additions=3)]

    def get_issue_comments(self):
        return list(self.issue_comments)

    def get_review_comments(self):
        return list(self.review_comments)

    def create_issue_comment(self, body):
        self.issue_comments.append(FakeComment(body))

    def create_review(self, commit, body, event, comments):
        assert event == "COMMENT"                       # never APPROVE / REQUEST_CHANGES
        self.reviews.append((body, comments))
        self.review_comments += [FakeComment(c["body"]) for c in comments]

    def merge(self, *a, **k):
        raise AssertionError("the bot must never merge")


class FakeCheck:
    def __init__(self):
        self.result = None

    def edit(self, **kw):
        self.result = kw


class FakeRepo:
    full_name = "o/r"

    def __init__(self, checks=True, statuses=True):
        self.checks_ok, self.statuses_ok = checks, statuses
        self.checks, self.statuses = [], []

    def create_check_run(self, name, head_sha, status):
        if not self.checks_ok:
            raise GithubException(403, {"message": "Resource not accessible by integration"}, None)
        c = FakeCheck()
        self.checks.append(c)
        return c

    def get_commit(self, sha):
        repo = self

        class Commit:
            def create_status(self, state, description, context):
                if not repo.statuses_ok:
                    raise GithubException(403, {"message": "no"}, None)
                repo.statuses.append((state, description, context))
        return Commit()


def fake_fetch(url, sha, token, dest):
    (Path(dest) / "app").mkdir()
    (Path(dest) / "app" / "run.py").write_text(RISKY)


def static_file_review(filename, code, repo_dir, source):
    return "done", run_static_review(filename, code)


def test_pr_review_posts_once_and_updates_the_summary():
    pr, repo = FakePR(), FakeRepo()
    first = github_bot.run_pr_review(repo, pr, "tok", fetch=fake_fetch, review_file=static_file_review)
    assert first["inline_new"] >= 1 and first["summary"] == "created" and first["check"] == "check"
    assert first["gate"]["blocked"] is True                                # verified shell injection on line 5
    assert repo.checks[0].result["conclusion"] == "failure"
    n_comments = len(pr.review_comments)
    second = github_bot.run_pr_review(repo, pr, "tok", fetch=fake_fetch, review_file=static_file_review)
    assert second["inline_new"] == 0 and second["inline_existing"] == first["inline_new"]
    assert len(pr.review_comments) == n_comments and len(pr.reviews) == 1  # no duplicate comments
    assert len(pr.issue_comments) == 1 and pr.issue_comments[0].edits      # one summary, edited in place
    assert "Quality gate" in pr.issue_comments[0].body and "abc1234" in pr.issue_comments[0].body
    posted_lines = [c["line"] for _, comments in pr.reviews for c in comments]
    assert posted_lines and all(line in (4, 5, 6) for line in posted_lines)   # changed lines only


def test_check_falls_back_to_commit_status_then_to_nothing():
    pr, repo = FakePR(), FakeRepo(checks=False)
    out = github_bot.run_pr_review(repo, pr, "tok", fetch=fake_fetch, review_file=static_file_review)
    assert out["check"] == "status" and [s[0] for s in repo.statuses] == ["pending", "failure"]
    pr2, repo2 = FakePR(), FakeRepo(checks=False, statuses=False)
    assert github_bot.run_pr_review(repo2, pr2, "tok", fetch=fake_fetch,
                                    review_file=static_file_review)["check"] is None


def test_pr_review_goes_through_the_job_queue(monkeypatch, fake):
    """End to end: the PR file is reviewed by core.graph.run_review via the shared queue (stub model)."""
    monkeypatch.setattr(graph, "get_client", lambda r, *a: FakeLLM(r, delay=0))
    pr, repo = FakePR(), FakeRepo()
    out = github_bot.run_pr_review(repo, pr, "tok", fetch=fake_fetch)
    assert out["files"] == 1 and not out["errors"]
    from app import store
    rows = store.recent(source="github:o/r#7")
    assert rows and rows[0]["status"] == "done" and rows[0]["filename"] == "app/run.py"


def test_bot_source_never_merges_and_approves_only_on_request():
    src = (ROOT / "app" / "github_bot.py").read_text()
    assert ".merge(" not in src and "REQUEST_CHANGES" not in src
    assert src.count('"APPROVE"') == 1 and src.count("settle_approval(") == 2 and "if cfg.merge_policy.auto_approve_if_clean else" in src


# ---------------- webhook dedup ----------------

def test_webhook_duplicate_delivery_and_commit(monkeypatch):
    from app.api import github as gh_api
    from app.config import get_settings
    s = get_settings()
    monkeypatch.setattr(gh_api, "get_settings", lambda: s.__class__(**{**s.__dict__, "github_app_id": "1",
                        "github_private_key": "k", "github_webhook_secret": "sec"}))
    queued = []
    monkeypatch.setattr(gh_api, "_safe_pr_review", lambda *a: queued.append(a))
    client = TestClient(main.app)

    def send(delivery, action="synchronize", sha="f00ba7"):
        body = json.dumps({"action": action, "installation": {"id": 1}, "repository": {"full_name": "o/dedup"},
                           "pull_request": {"number": 9, "draft": False, "head": {"sha": sha}}}).encode()
        sig = "sha256=" + hmac.new(b"sec", body, hashlib.sha256).hexdigest()
        return client.post("/webhook", content=body, headers={"X-Hub-Signature-256": sig, "X-GitHub-Event":
                                                              "pull_request", "X-GitHub-Delivery": delivery}).json()

    assert send("dlv-1") == {"msg": "review queued"}
    assert send("dlv-1") == {"msg": "duplicate delivery ignored"}
    assert send("dlv-2", action="ready_for_review")["msg"] == "commit f00ba7 already reviewed"
    assert send("dlv-3", sha="beef01") == {"msg": "review queued"}
    assert len(queued) == 2


# ---------------- benchmark regression gate ----------------

def test_benchmark_regression_thresholds():
    from evals.run_evals import regressions
    rows = [{"mode": "static-only", "summary": {"recall": 0.82, "precision": 0.84, "hallucinations": 0}}]
    assert regressions(rows, 0.8, 0.8, 0) == []
    bad = regressions(rows, 0.9, 0.9, 0)
    assert len(bad) == 2 and "recall" in bad[0]


def test_ci_workflow_has_the_required_jobs():
    yaml = pytest.importorskip("yaml", reason="optional: pip install pyyaml")
    wf = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text())
    jobs = set(wf["jobs"])
    assert {"lint", "security", "dependencies", "test", "docker", "benchmark", "quality-gate"} <= jobs
    gate_steps = " ".join(str(s.get("run", "")) for s in wf["jobs"]["quality-gate"]["steps"])
    assert "--static-only" in gate_steps and "--fail-on" in gate_steps
