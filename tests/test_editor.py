"""Phase 4, feature 1: the endpoints of the editor extension (app/editor.py, app/api/editor.py)."""
import time

import pytest
from fastapi.testclient import TestClient
from test_diff_parser import commit, git, put

from app.main import app
from core import review_store

CODE = '''import sqlite3


def find_user(db, name):
    return db.execute(f"SELECT * FROM users WHERE name = '{name}'").fetchone()
'''
SAFE = "def add(a, b):\n    return a + b\n"


@pytest.fixture
def client():
    return TestClient(app, client=("127.0.0.1", 5000))


@pytest.fixture
def repo(tmp_path):
    git(tmp_path, "init", "-q", "-b", "main")
    put(tmp_path, "users.py", SAFE)
    commit(tmp_path, "first")
    return tmp_path


def finish(client, r):
    assert r.status_code == 202, r.text
    for _ in range(200):
        job = client.get(f"/api/editor/jobs/{r.json()['id']}").json()
        if job["status"] in ("done", "error", "cancelled"):
            return job
        time.sleep(0.05)
    raise AssertionError(job)


def test_the_text_of_the_editor_is_reviewed_not_the_saved_file(client, repo):
    job = finish(client, client.post("/api/editor/file", json={"root": str(repo), "path": "users.py", "code": CODE, "mode": "static"}))
    assert job["status"] == "done", job
    f = next(x for x in job["result"]["findings"] if "sql" in (x["title"] + x["message"]).lower())
    assert f["path"] == "users.py" and f["line"] == 5 and f["severity"] in ("critical", "high") and f["number"] >= 1
    assert (repo / "users.py").read_text() == SAFE              # nothing is written
    assert review_store.load(job["result"]["review_id"])["root"] == str(repo.resolve())


def test_staged_working_and_branch_are_different_reviews(client, repo):
    put(repo, "users.py", CODE)
    git(repo, "add", "users.py")
    put(repo, "other.py", "import os\n\n\ndef run(c):\n    os.system(c)\n")
    git(repo, "add", "-N", "other.py")                          # known to git, not staged

    def paths(kind, **kw):
        job = finish(client, client.post("/api/editor/changes", json={"root": str(repo), "kind": kind, "mode": "static", **kw}))
        assert job["status"] == "done", job
        return {f["path"] for f in job["result"]["findings"]}

    assert paths("staged") == {"users.py"}
    assert paths("working") == {"users.py", "other.py"}
    git(repo, "checkout", "-q", "-b", "feature")
    commit(repo, "both")
    assert paths("branch") == {"users.py", "other.py"} and paths("working") == set()


def test_mistakes_get_a_message(client, repo, tmp_path):
    job = finish(client, client.post("/api/editor/changes", json={"root": str(repo), "kind": "branch", "base": "nope", "mode": "static"}))
    assert job["status"] == "error" and "nope" in job["error"]
    for body, word in (({"root": str(repo), "path": "../x.py", "code": "a"}, "inside the folder"), ({"root": "relative", "path": "x.py", "code": "a"}, "not a folder"),
                       ({"root": str(repo), "path": "x.py", "code": " "}, "empty"), ({"root": str(repo), "path": "/etc/x.py", "code": "a"}, "inside the folder")):
        r = client.post("/api/editor/file", json=body)
        assert r.status_code == 400 and word in r.json()["detail"]
    put(repo, ".codereview.yml", "severity_threshold: nonsense\n")
    job = finish(client, client.post("/api/editor/file", json={"root": str(repo), "path": "users.py", "code": CODE, "mode": "static"}))
    assert job["status"] == "error" and "severity_threshold" in job["error"]


def test_a_web_page_and_another_machine_are_refused(client, repo):
    body = {"root": str(repo), "path": "users.py", "code": CODE, "mode": "static"}
    assert client.post("/api/editor/file", json=body, headers={"Origin": "https://evil.example"}).status_code == 403
    assert client.post("/api/editor/file", json=body, headers={"Host": "evil.example:8000"}).status_code == 403     # DNS rebinding
    assert TestClient(app, client=("10.0.0.9", 1)).get("/api/editor/status").status_code in (401, 403)
    assert client.get("/api/editor/status").json()["api"] == 1


def test_chat_and_dismissal_of_the_shown_number(client, repo):
    done = finish(client, client.post("/api/editor/file", json={"root": str(repo), "path": "users.py", "code": CODE, "mode": "static"}))["result"]
    n = done["findings"][0]["number"]
    r = client.post("/api/editor/chat", json={"review_id": done["review_id"], "message": f"ignore finding #{n} because the name is a constant"})
    assert r.status_code == 200 and r.json()["kind"].startswith("dismiss"), r.text
    again = finish(client, client.post("/api/editor/file", json={"root": str(repo), "path": "users.py", "code": CODE, "mode": "static"}))["result"]
    assert done["findings"][0]["title"] not in [f["title"] for f in again["findings"]]
    assert client.post("/api/editor/chat", json={"review_id": "0" * 12, "message": "hi"}).status_code == 404


def test_a_newer_review_of_the_same_file_replaces_the_waiting_one(monkeypatch):
    import threading

    from app import editor
    jobs, gate = editor.Jobs(), threading.Event()
    first = jobs.start("file", "a", lambda j: gate.wait(5) and {})
    second = jobs.start("file", "b", lambda j: {"n": 2})
    third = jobs.start("file", "b", lambda j: {"n": 3})
    assert jobs.cancel(first.id) and not jobs.cancel("missing")
    gate.set()
    jobs._pool.shutdown(wait=True)
    assert (first.status, second.status, third.status, third.result) == ("cancelled", "cancelled", "done", {"n": 3})
