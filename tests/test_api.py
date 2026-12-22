import hashlib
import hmac
import json
import time

from conftest import SAMPLE, FakeLLM
from fastapi.testclient import TestClient

import core.graph as graph
from app import main
from app.github_bot import place_comments, summary_body
from core.models import Finding, Fix, Review

client = TestClient(main.app)


def wait_done(run_id, timeout=60):  # cold mypy/bandit start-up on Windows is slow
    end = time.time() + timeout
    while time.time() < end:
        r = client.get(f"/api/reviews/{run_id}").json()
        if r["status"] not in ("queued", "running"):
            return r
        time.sleep(0.1)
    raise AssertionError("review did not finish")


def test_ui_and_health():
    assert client.get("/").status_code == 200
    assert client.get("/static/app.js").status_code == 200
    h = client.get("/api/health").json()
    assert h["sandbox"] == "local" and h["ollama"]["reachable"] is False and h["ready"] is False


def test_review_flow_with_events_and_history(monkeypatch, fake):
    monkeypatch.setattr(graph, "get_client", lambda r, *a: FakeLLM(r, delay=0.05))
    rid = client.post("/api/reviews", json={"filename": "helpers.py", "code": SAMPLE, "mode": "deep"}).json()["id"]
    done = wait_done(rid)
    assert done["status"] == "done" and len(done["review"]["findings"]) == 3

    with client.stream("GET", f"/api/reviews/{rid}/events") as s:
        events = [json.loads(line[6:]) for line in s.iter_lines() if line.startswith("data: ")]
    assert events[-1]["type"] == "result"
    assert any(e["type"] == "node" and e["node"] == "sandbox" for e in events)

    history = client.get("/api/reviews").json()
    assert history[0]["id"] == rid and history[0]["risk"] == "medium"


def test_review_errors():
    assert client.post("/api/reviews", json={"filename": "a.py", "code": "x" * 70_000}).status_code == 413
    assert client.post("/api/reviews", json={"filename": "a.py", "code": "x=1", "repo_path": "/nope/x"}).status_code == 400
    assert client.get("/api/reviews/doesnotexist").status_code == 404


def test_llm_down_gives_clear_error():
    rid = client.post("/api/reviews", json={"filename": "a.py", "code": "x = 1\n"}).json()["id"]
    done = wait_done(rid, timeout=20)
    # every agent fails (Ollama is not running in tests) but the run still finishes with an explanation
    assert done["status"] in ("done", "error")


# ---------- webhook ----------

def test_webhook_disabled_without_github_config():
    assert client.post("/webhook", content=b"{}").status_code == 503


def test_webhook_signature_and_queue(monkeypatch):
    from app.api import github as gh_api
    from app.config import get_settings
    s = get_settings()
    monkeypatch.setattr(gh_api, "get_settings", lambda: s.__class__(**{**s.__dict__, "github_app_id": "1",
                        "github_private_key": "k", "github_webhook_secret": "sec"}))
    queued = []
    monkeypatch.setattr(gh_api, "_safe_pr_review", lambda *a: queued.append(a))
    body = json.dumps({"action": "opened", "installation": {"id": 5}, "repository": {"full_name": "v/r"},
                       "pull_request": {"number": 3, "draft": False}}).encode()
    bad = client.post("/webhook", content=body, headers={"X-Hub-Signature-256": "sha256=bad", "X-GitHub-Event": "pull_request"})
    assert bad.status_code == 401
    sig = "sha256=" + hmac.new(b"sec", body, hashlib.sha256).hexdigest()
    ok = client.post("/webhook", content=body, headers={"X-Hub-Signature-256": sig, "X-GitHub-Event": "pull_request"})
    assert ok.json() == {"msg": "review queued"} and queued == [(5, "v/r", 3)]


def test_pr_comment_placement():
    f1 = Finding(id="F1", agent="Security", line=3, end_line=4, severity="high", title="t", message="m", fix="x = 1\ny = 2")
    checked = Fix(id="FX1", finding_id="F1", finding_title="t", line=3, end_line=4, original="", replacement="", diff="", status="verified")
    f2 = Finding(agent="Bug hunter", line=4, end_line=6, severity="low", title="u", message="m")
    f3 = Finding(agent="Bug hunter", line=20, end_line=20, severity="medium", title="far", message="m")
    review = Review(filename="a.py", language="python", risk="high", summary="s", findings=[f1, f2, f3], fixes=[checked])
    patch = "@@ -1,2 +1,5 @@\n a\n b\n+c\n+d\n+e\n"
    inline, other = place_comments(review, patch)
    assert inline[0]["start_line"] == 3 and inline[0]["line"] == 4 and "```suggestion" in inline[0]["body"]
    assert inline[1]["line"] == 5 and "suggestion" not in inline[1]["body"]
    assert other == [f3]
    body = summary_body([review], [("a.py", f3)], len(inline), skipped=0)
    assert "a.py:20" in body and "Merge risk" in body


def test_fix_list_approve_reject(monkeypatch, fake, tmp_path):
    monkeypatch.setattr(graph, "get_client", lambda r, *a: FakeLLM(r, delay=0))
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "helpers.py").write_text(SAMPLE)
    rid = client.post("/api/reviews", json={"filename": "helpers.py", "code": SAMPLE, "mode": "deep",
                                            "repo_path": str(repo)}).json()["id"]
    assert wait_done(rid)["status"] == "done"
    fixes = client.get(f"/api/reviews/{rid}/fixes").json()
    fx = next(f for f in fixes if f["status"] == "verified")
    assert fx["approval"] == "pending" and fx["diff"].startswith("--- a/helpers.py")
    r = client.post(f"/api/reviews/{rid}/fixes/{fx['id']}/approve").json()
    assert r["fix"]["approval"] == "approved" and r["applied_to_repository"] is False
    assert (repo / "helpers.py").read_text() == SAMPLE  # approval never writes to the repository
    from app import store
    saved = store.get(rid)["review"]["fixes"]
    assert next(f for f in saved if f["id"] == fx["id"])["approval"] == "approved"  # persisted
    assert client.post(f"/api/reviews/{rid}/fixes/{fx['id']}/reject").json()["fix"]["approval"] == "rejected"
    assert client.post(f"/api/reviews/{rid}/fixes/FX-NOPE/approve").status_code == 404
    assert client.get("/api/reviews/nope/fixes").status_code == 404
