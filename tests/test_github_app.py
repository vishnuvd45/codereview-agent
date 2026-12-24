"""Feature 3: webhook -> queue -> real git fetch -> review_change -> check run and comments. GitHub itself is a stub."""
import hashlib
import hmac
import json
import threading
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from test_diff_parser import commit, git, put
from test_github_ci import FakePR, FakeRepo
from test_pr_reviewer import API, USERS

from app import github_bot, main
from app.config import get_settings
from app.pr_queue import PullJob, PullQueue
from core.graph import run_static_review
from core.models import Fix, Review


def settings(monkeypatch, *modules, **kw):
    s = get_settings()
    new = s.__class__(**{**s.__dict__, **kw})
    for m in modules:
        monkeypatch.setattr(m, "get_settings", lambda: new)
    return new


class Check:
    def __init__(self, status):
        self.states, self.result = [status], None

    def edit(self, **kw):
        self.states.append(kw["status"])
        if kw["status"] == "completed":
            self.result = kw


class Repo(FakeRepo):
    """A GitHub repository whose git address is a folder on this machine."""

    def __init__(self, folder, pull):
        super().__init__()
        self.folder, self.pull = folder, pull

    def create_check_run(self, name, head_sha, status):
        c = Check(status)
        c.sha = head_sha
        self.checks.append(c)
        return c

    def compare(self, base, head):
        return SimpleNamespace(merge_base_commit=SimpleNamespace(sha=git(self.folder, "merge-base", base, head).strip()))

    def get_pull(self, number):
        return self.pull


@pytest.fixture
def remote(tmp_path):
    """main and a feature branch that renames a function which an untouched file still uses."""
    git(tmp_path, "init", "-q", "-b", "main")
    git(tmp_path, "config", "uploadpack.allowAnySHA1InWant", "true")
    put(tmp_path, "app/__init__.py", "")
    put(tmp_path, "app/users.py", USERS)
    put(tmp_path, "app/api.py", API)
    put(tmp_path, "requirements.txt", "fastapi\n")
    commit(tmp_path)
    git(tmp_path, "checkout", "-qb", "feature")
    put(tmp_path, "app/users.py", USERS.replace("get_user", "fetch_user")
        + '\n\ndef search(db, name):\n    return db.execute(f"SELECT * FROM users WHERE name = \'{name}\'").fetchall()\n')
    commit(tmp_path)
    git(tmp_path, "checkout", "-q", "main")
    put(tmp_path, "later.py", "x = 1\n")
    commit(tmp_path)
    pr = FakePR()
    place = SimpleNamespace(clone_url=tmp_path.as_uri())
    pr.head = SimpleNamespace(sha=git(tmp_path, "rev-parse", "feature").strip(), repo=None)         # the fork was deleted
    pr.base = SimpleNamespace(sha=git(tmp_path, "rev-parse", "main").strip(), repo=place)
    pr.title, pr.state = "Rename", "open"
    return Repo(tmp_path, pr)


def by_static(filename, code, repo_dir, source):
    return "done", run_static_review(filename, code)


def test_pull_request_end_to_end(remote):
    out = github_bot.run_pr_review(remote, remote.pull, "tok", review_file=by_static)
    assert out["files"] == 1 and out["affected"] == ["app/api.py"] and out["gate"]["blocked"] and not out["errors"]
    body = remote.pull.issue_comments[0].body
    assert "Broken by this pull request in files it does not change" in body and "`app/api.py:3`" in body
    assert "| Verified |" in body and "⛔ critical" in body and "**Files:** 1 reviewed" in body and "later.py" not in body
    assert remote.checks[0].states == ["in_progress", "completed"] and remote.checks[0].result["conclusion"] == "failure"
    lines = {c["line"] for _, cs in remote.pull.reviews for c in cs}
    assert 29 in lines and all(c["path"] == "app/users.py" for _, cs in remote.pull.reviews for c in cs)


def test_verified_fix_becomes_a_suggestion_block(remote):
    def one(filename, code, repo_dir, source):
        r = run_static_review(filename, code)
        f = next(x for x in r.findings if x.category == "sql")
        f.fix = '    return db.execute("SELECT * FROM users WHERE name = ?", (name,)).fetchall()'
        r.fixes = [Fix(id="FX", finding_id=f.id, finding_title=f.title, line=f.line, end_line=f.end_line, original="", replacement=f.fix,
                       diff="", status="verified")]
        return "done", r
    github_bot.run_pr_review(remote, remote.pull, "tok", review_file=one)
    bodies = [c["body"] for _, cs in remote.pull.reviews for c in cs]
    assert any("```suggestion\n    return db.execute(" in b for b in bodies)
    assert "**Fixes:** 1 of 1 verified" in remote.pull.issue_comments[0].body


def test_large_diffs_come_from_git_and_api_list_is_the_fallback(remote, tmp_path_factory):
    remote.pull.get_files = lambda: pytest.fail("GitHub leaves the text of large diffs out, so its list is not the first choice")
    folder = tmp_path_factory.mktemp("pr")
    cs = github_bot.load_change(remote, remote.pull, "tok", str(folder))
    assert [c.path for c in cs.files] == ["app/users.py"] and cs.before("app/users.py") == USERS
    remote.compare = lambda *a: (_ for _ in ()).throw(github_bot.GithubException(404, {}, None))
    remote.pull.get_files = lambda: [SimpleNamespace(filename="n.py", status="renamed", previous_filename="o.py", patch=None),
                                     SimpleNamespace(filename="z.py", status="removed", patch="@@ -1 +0,0 @@\n-x = 1")]
    cs = github_bot.load_change(remote, remote.pull, "tok", str(tmp_path_factory.mktemp("pr2")))
    assert [(c.path, c.old_path, c.status) for c in cs.files] == [("n.py", "o.py", "renamed"), ("z.py", "z.py", "deleted")]


def test_a_failed_review_closes_the_check(remote):
    def broken(*a):
        raise RuntimeError("secret details")
    with pytest.raises(RuntimeError):
        github_bot.run_pr_review(remote, remote.pull, "tok", fetch=broken, check=("check", remote.create_check_run("n", "s", "queued")))
    c = remote.checks[0]
    assert c.states == ["queued", "in_progress", "completed"] and c.result["conclusion"] == "neutral" and "secret" not in str(c.result)


def test_code_of_a_pull_request_does_not_run_without_docker(remote, monkeypatch):
    """SANDBOX_MODE=local is for your own files: next to the App's private key it needs a second yes."""
    assert github_bot.tests_allowed() is False                              # the test settings use the local sandbox
    seen = []
    from app import runs
    monkeypatch.setattr(runs, "run_review", lambda name, code, options=None, change=None, **k: seen.append((options, change)) or
                        Review(filename=name, language="python", risk="low", summary=""))
    out = github_bot.run_pr_review(remote, remote.pull, "tok")
    assert out["files"] == 1 and seen[0][0].use_tests is False and "fetch_user" in seen[0][1].block
    assert "Generated tests were not run" in remote.pull.issue_comments[0].body
    settings(monkeypatch, github_bot, pr_tests_without_docker=True)
    assert github_bot.tests_allowed() is True


# ---------------- webhook ----------------

SECRET = "s3cret"


def post(client, payload, secret=SECRET, event="pull_request", delivery="d1", raw=None):
    body = raw if raw is not None else json.dumps(payload).encode()
    sig = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return client.post("/webhook", content=body, headers={"X-Hub-Signature-256": sig, "X-GitHub-Event": event, "X-GitHub-Delivery": delivery})


@pytest.fixture
def app(monkeypatch, remote):
    from app.api import github as api
    from app.api import system
    settings(monkeypatch, api, system, github_bot, github_app_id="1", github_private_key="k", github_webhook_secret=SECRET)
    monkeypatch.setattr(github_bot, "_connect", lambda i, name: (remote, "tok"))
    monkeypatch.setattr(github_bot, "_QUEUE", None)
    return TestClient(main.app)


def event(remote, action="opened", **kw):
    return {"action": action, "installation": {"id": 5}, "repository": {"full_name": "o/r"},
            "pull_request": {"number": 7, "draft": False, "head": {"sha": remote.pull.head.sha}}, **kw}


def test_webhook_to_comment(app, remote):
    r = post(app, event(remote), delivery=f"w-{time.time()}")
    assert r.json() == {"msg": "review queued"}
    assert github_bot.queue().wait_idle(60)
    assert remote.checks[0].states == ["queued", "in_progress", "completed"]
    assert len(remote.pull.issue_comments) == 1 and "CodeReview Agent" in remote.pull.issue_comments[0].body
    health = app.get("/health")
    assert health.status_code == 200 and health.json()["pull_requests"]["max_running"] == 5 and "k" not in health.json()


def test_webhook_refuses_bad_requests(app, remote):
    assert post(app, event(remote), secret="wrong").status_code == 401
    assert post(app, None, raw=b"{not json", delivery="x1").status_code == 400
    assert post(app, event(remote, installation=None), delivery="x2").status_code == 400
    assert post(app, event(remote, action="labeled"), delivery="x3").json() == {"msg": "ignored event pull_request"}
    assert post(app, {}, event="ping").json() == {"msg": "pong"}


def test_closed_or_outdated_pull_request_is_not_reviewed(remote, monkeypatch):
    monkeypatch.setattr(github_bot, "_connect", lambda i, name: (remote, "tok"))
    job = PullJob(5, "o/r", 7, "0" * 40, ("check", remote.create_check_run("n", "s", "queued")))
    github_bot._review_job(job)
    assert remote.checks[0].result["conclusion"] == "cancelled" and not remote.pull.issue_comments


def test_webhook_only_hides_everything_else(monkeypatch):
    settings(monkeypatch, main, webhook_only=True)
    c = TestClient(main.app)
    assert c.get("/health").status_code == 200 and c.get("/healthz").status_code == 200
    assert {c.get(p).status_code for p in ("/", "/api/health", "/api/reviews", "/docs", "/metrics", "/openapi.json")} == {404}


# ---------------- queue ----------------

def test_queue_limits_order_replacement_and_stop():
    release, started, dropped, lock = threading.Event(), [], [], threading.Lock()

    def review(job):
        with lock:
            started.append((job.key, job.sha))
        while not release.is_set() and not job.cancelled.is_set():
            time.sleep(0.01)
    q = PullQueue(review, lambda j, why: dropped.append((j.key, j.sha, why)), workers=2, max_waiting=2)

    def push(repo, sha="1"):
        return q.submit(PullJob(1, repo, 1, sha))

    def until(check):
        end = time.time() + 10
        while not check() and time.time() < end:
            time.sleep(0.01)
        assert check()
    assert [push("a"), push("b")] == ["queued", "queued"]
    until(lambda: len(started) == 2)
    assert [push("c"), push("d"), push("e")] == ["queued", "queued", "full"]
    assert q.stats() == {"running": 2, "waiting": 2, "max_running": 2, "max_waiting": 2}
    assert push("c", "2") == "replaced"                                     # newer commit of a waiting pull request
    until(lambda: len(dropped) == 2)
    assert [(k, s) for k, s, _ in dropped] == [("e#1", "1"), ("c#1", "1")]
    q._waiting.pop()                                                        # make room (d)
    assert push("a", "2") == "queued"                                       # the running review of a is out of date: stopped
    until(lambda: len(started) >= 3)
    release.set()
    assert q.wait_idle(10)
    assert started[2] == ("c#1", "2") and ("a#1", "2") in started and len(started) == 4


def test_a_crash_does_not_stop_the_queue():
    done = []

    def review(job):
        if job.repo == "bad":
            raise RuntimeError("x")
        done.append(job.repo)
    q = PullQueue(review, lambda *a: None, workers=1)
    q.submit(PullJob(1, "bad", 1))
    q.submit(PullJob(1, "good", 1))
    assert q.wait_idle(10) and done == ["good"]
