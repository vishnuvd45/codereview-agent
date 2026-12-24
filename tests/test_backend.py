"""Phase 6: database + migrations, job queue, auth, rate limiting and the new REST endpoints."""
import os
import sqlite3
import threading
import time

import pytest
from conftest import SAMPLE, FakeLLM
from fastapi.testclient import TestClient

from app import db, jobs, store
from app.config import get_settings
from app.main import app
from app.runs import manager
from core import graph
from core.models import Finding, Fix, RemovedFinding, Review, TestResult

client = TestClient(app)


@pytest.fixture
def env(monkeypatch):
    def apply(**values):
        for k, v in values.items():
            monkeypatch.setenv(k, str(v))
        get_settings.cache_clear()
        from app.auth import limiter
        limiter.reset()
    yield apply
    get_settings.cache_clear()


def wait_done(run_id, timeout=60, c=client, headers=None):
    end = time.time() + timeout
    while time.time() < end:
        r = c.get(f"/api/reviews/{run_id}", headers=headers or {}).json()
        if r["status"] not in ("queued", "running"):
            return r
        time.sleep(0.05)
    raise AssertionError("review did not finish")


def _review(**kw) -> Review:
    base = dict(filename="a.py", language="python", risk="high", summary="s", seconds=1.5, tokens=120,
                findings=[Finding(id="F1", agent="Security", line=3, end_line=3, severity="high", title="SQL injection",
                                  message="m", category="security", status="confirmed", cwe="CWE-89"),
                          Finding(id="F2", agent="Bug hunter", line=5, end_line=6, severity="low", title="t",
                                  message="m", status="unverified")],
                removed=[RemovedFinding(agent="Performance", title="slow loop", reason="loop has 3 items")],
                tests=[TestResult(name="test_a", ok=True, outcome="passed"),
                       TestResult(name="test_b", ok=False, outcome="source_bug")],
                fixes=[Fix(id="FX1", finding_id="F1", finding_title="SQL injection", line=3, end_line=3, original="a",
                           replacement="b", diff="--- a\n+++ b\n", status="verified")],
                timings={"static": 20, "security": 900, "critic": 400},
                profile={"security": {"model_name": "qwen2.5-coder:3b", "queued": 1.5}},
                usage={"security": {"model": "qwen2.5-coder:3b", "calls": 1, "prompt_tokens": 80, "output_tokens": 40,
                                    "fallbacks": []}},
                errors=["critic: timed out"])
    base.update(kw)
    return Review(**base)


# ---------------- database and migrations ----------------

def test_fresh_database_is_migrated_to_head(tmp_path):
    url = f"sqlite:///{tmp_path}/fresh.db"
    db.engine(url)
    con = sqlite3.connect(tmp_path / "fresh.db")
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"reviews", "findings", "agent_executions", "test_results", "patches", "approvals", "feedback",
            "audit_log", "webhook_deliveries", "team_memory", "pull_state", "alembic_version"} <= tables
    assert con.execute("SELECT version_num FROM alembic_version").fetchone()[0] == "0006"


def test_legacy_sqlite_history_survives_the_upgrade(tmp_path, env):
    """A database written by the pre-Phase-6 store (raw sqlite3) keeps its rows after `alembic upgrade head`."""
    path = tmp_path / "legacy.db"
    con = sqlite3.connect(path)
    con.execute("""CREATE TABLE reviews (id TEXT PRIMARY KEY, created REAL, source TEXT, filename TEXT, risk TEXT,
        comments INTEGER, seconds REAL, status TEXT, code TEXT, review TEXT)""")
    con.execute("INSERT INTO reviews VALUES ('old1', 1.0, 'web', 'x.py', 'low', 0, 2.0, 'done', 'x=1', NULL)")
    con.commit()
    con.close()
    env(DATABASE_URL=f"sqlite:///{path}")
    assert store.get("old1")["filename"] == "x.py"
    assert store.recent()[0]["id"] == "old1"
    store.save("new1", "web", "y.py", "y=1", "done", _review())
    assert {r["id"] for r in store.recent()} == {"old1", "new1"}


def test_alembic_downgrade_and_upgrade(tmp_path):
    from alembic import command
    from alembic.config import Config
    url = f"sqlite:///{tmp_path}/roundtrip.db"
    cfg = Config(str(db.ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(db.ROOT / "migrations"))
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "head")
    command.downgrade(cfg, "0001")
    con = sqlite3.connect(tmp_path / "roundtrip.db")
    assert "findings" not in {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    command.upgrade(cfg, "head")


def test_save_writes_queryable_rows_and_metrics_match():
    store.save("m1", "web", "a.py", "code", "done", _review())
    shown = store.findings("m1")
    assert [f["finding_id"] for f in shown] == ["F1", "F2"]            # rejected ones are not "shown"
    assert store.findings("m1", status="verified")[0]["cwe"] == "CWE-89"
    assert store.findings("m1", min_severity="high")[0]["finding_id"] == "F1"
    rejected = store.findings("m1", include_rejected=True)
    assert any(f["status"] == "rejected" and f["reason"] == "loop has 3 items" for f in rejected)
    ex = {e["node"]: e for e in store.agent_executions("m1")}
    assert ex["security"]["model"] == "qwen2.5-coder:3b" and ex["security"]["prompt_tokens"] == 80
    assert ex["security"]["queued_s"] == 1.5 and ex["critic"]["status"] == "error"
    row = store.recent(q="m1")[0]
    assert row["comments"] == 2 and row["verified"] == 1 and row["tokens"] == 120
    m = store.metrics()
    assert m["findings"]["shown"] >= 2 and m["tests"]["total"] >= 2 and m["fixes"]["total"] >= 1
    assert sum(m["findings"]["by_severity"].values()) == m["findings"]["shown"]


def test_delete_and_retention(env):
    store.save("del1", "web", "a.py", "c", "done", _review())
    assert store.delete_review("del1") and store.get("del1") is None and store.findings("del1") == []
    store.save("old2", "web", "a.py", "c", "done", _review())
    with db.session() as s:
        s.get(db.ReviewRow, "old2").created = time.time() - 40 * 86400
    assert store.purge_older_than(30) >= 1 and store.get("old2") is None


def test_webhook_delivery_claimed_once():
    assert store.claim_delivery("d-1", "pull_request") is True
    assert store.claim_delivery("d-1", "pull_request") is False


# ---------------- queue ----------------

def test_inprocess_queue_runs_one_job_at_a_time():
    active, peak, done = [0], [0], []
    lock = threading.Lock()

    def handler(job):
        with lock:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
        time.sleep(0.05)
        with lock:
            active[0] -= 1
            done.append(job)

    q = jobs.InProcessQueue(handler, workers=1, max_size=10)
    for i in range(4):
        q.submit(f"j{i}")
    assert jobs.wait_until(lambda: len(done) == 4, 5)
    assert peak[0] == 1 and done == ["j0", "j1", "j2", "j3"]       # serial and in order


def test_queue_full_gives_503(env, monkeypatch, fake):
    gate = threading.Event()
    q = jobs.InProcessQueue(lambda job: gate.wait(5), workers=1, max_size=1)
    old = manager._queue
    manager.use_queue(q)
    try:
        a = client.post("/api/reviews", json={"filename": "a.py", "code": "x = 1\n"})
        b = client.post("/api/reviews", json={"filename": "b.py", "code": "x = 1\n"})
        c = client.post("/api/reviews", json={"filename": "c.py", "code": "x = 1\n"})
        assert a.status_code == 200 and b.status_code == 200
        assert b.json()["status"] == "queued" and b.json()["position"] == 1
        assert c.status_code == 503 and c.headers["Retry-After"]
    finally:
        gate.set()
        manager.use_queue(old)


def test_cancel_before_start(monkeypatch, fake):
    gate = threading.Event()
    calls = []
    q = jobs.InProcessQueue(lambda job: (gate.wait(5), manager._work_id(job), calls.append(job)), workers=1)
    old = manager._queue
    manager.use_queue(q)
    try:
        monkeypatch.setattr(graph, "get_client", lambda r, *a: FakeLLM(r, delay=0))
        rid = client.post("/api/reviews", json={"filename": "a.py", "code": SAMPLE, "mode": "fast"}).json()["id"]
        assert client.post(f"/api/reviews/{rid}/cancel").json() == {"cancelled": True}
        gate.set()
        assert jobs.wait_until(lambda: calls, 5)
        assert client.get(f"/api/reviews/{rid}/status").json()["status"] == "cancelled"
        assert store.get(rid)["status"] == "cancelled"
    finally:
        manager.use_queue(old)


def test_redis_queue_with_fakeredis():
    fakeredis = pytest.importorskip("fakeredis", reason="optional: pip install fakeredis")
    seen = []
    q = jobs.RedisQueue(seen.append, "redis://unused", in_api=False, client=fakeredis.FakeRedis(decode_responses=True))
    assert q.submit("a") == 1 and q.submit("b") == 2 and q.position("b") == 2
    q.push_event("a", {"type": "log", "msg": "hi"})
    assert q.events("a", 0) == [{"type": "log", "msg": "hi"}]
    q.request_cancel("b")
    assert q.cancel_requested("b") and not q.cancel_requested("a")
    assert q.work_once(timeout=1) and q.work_once(timeout=1) and seen == ["a", "b"]
    assert q.healthy() and q.stats()["waiting"] == 0


@pytest.mark.skipif(not os.getenv("TEST_REDIS_URL"), reason="needs a Redis server: set TEST_REDIS_URL")
def test_redis_queue_real_server():
    import redis
    r = redis.Redis.from_url(os.environ["TEST_REDIS_URL"], decode_responses=True)
    r.delete(jobs.RedisQueue.KEY)
    seen = []
    q = jobs.RedisQueue(seen.append, os.environ["TEST_REDIS_URL"], in_api=False)
    q.submit("x1")
    assert q.work_once(timeout=2) and seen == ["x1"] and q.healthy()


@pytest.mark.skipif(not os.getenv("TEST_DATABASE_URL"), reason="needs a Postgres server: set TEST_DATABASE_URL")
def test_postgres_backend(env):
    env(DATABASE_URL=os.environ["TEST_DATABASE_URL"])
    assert db.ping()[0]
    store.save("pg1", "web", "a.py", "c", "done", _review())
    assert store.get("pg1")["review"]["findings"][0]["id"] == "F1"
    assert store.findings("pg1", status="verified")[0]["finding_id"] == "F1"
    assert store.metrics()["findings"]["shown"] >= 2
    assert store.delete_review("pg1")


# ---------------- API end to end ----------------

def test_api_end_to_end_through_run_review(monkeypatch, fake):
    monkeypatch.setattr(graph, "get_client", lambda r, *a: FakeLLM(r, delay=0))
    created = client.post("/api/reviews", json={"filename": "helpers.py", "code": SAMPLE, "mode": "deep"}).json()
    rid = created["id"]
    done = wait_done(rid)
    review = done["review"]
    assert done["status"] == "done" and review["usage"]["bug"]["model"] == "fake-bug"
    st = client.get(f"/api/reviews/{rid}/status").json()
    assert st["status"] == "done" and st["queue_seconds"] is not None

    f = client.get(f"/api/reviews/{rid}/findings").json()
    assert f["count"] == f["total"] == len(review["findings"]) == 3
    verified = client.get(f"/api/reviews/{rid}/findings", params={"status": "verified"}).json()
    assert verified["count"] == sum(x["status"] in ("confirmed", "supported") for x in review["findings"])
    assert "rejected" in client.get(f"/api/reviews/{rid}/findings", params={"include_rejected": True}).json()
    assert len(store.findings(rid)) == 3                                   # rows match the JSON

    t = client.get(f"/api/reviews/{rid}/tests").json()
    assert t["count"] == len(review["tests"]) and t["sandbox_mode"] == "local"
    ag = client.get(f"/api/reviews/{rid}/agents").json()
    assert {a["node"] for a in ag["agents"]} >= {"static", "bug", "critic"}
    assert next(a for a in ag["agents"] if a["node"] == "bug")["model"] == "fake-bug"

    fx = next(x for x in client.get(f"/api/reviews/{rid}/fixes").json() if x["status"] == "verified")
    assert client.post(f"/api/reviews/{rid}/fixes/{fx['id']}/approve", json={"note": "lgtm"}).status_code == 200
    assert client.get(f"/api/reviews/{rid}/approvals").json()[0]["note"] == "lgtm"
    fid = review["findings"][0]["id"]
    fb = client.post(f"/api/reviews/{rid}/findings/{fid}/feedback", json={"verdict": "false_positive"})
    assert fb.status_code == 200 and client.get(f"/api/reviews/{rid}/feedback").json()[0]["verdict"] == "false_positive"
    assert client.post(f"/api/reviews/{rid}/findings/{fid}/feedback",
                       json={"verdict": "severity_change"}).status_code == 422

    m = client.get("/api/metrics").json()
    assert m["reviews"]["done"] >= 1 and m["queue"]["backend"] == "inprocess" and m["queue"]["workers"] == 1
    assert m["feedback"].get("false_positive", 0) >= 1
    actions = [a["action"] for a in client.get("/api/audit").json()]
    assert "review.create" in actions and "fix.approve" in actions and "finding.feedback" in actions

    again = client.post(f"/api/reviews/{rid}/rerun").json()
    assert wait_done(again["id"])["status"] == "done"
    assert client.get("/api/reviews", params={"q": "helpers", "status": "done"}).json()[0]["filename"] == "helpers.py"
    assert client.delete(f"/api/reviews/{again['id']}").json() == {"deleted": again["id"]}
    assert client.get(f"/api/reviews/{again['id']}").status_code == 404


def test_probes_and_openapi():
    assert client.get("/api/healthz").json() == {"status": "ok"}
    r = client.get("/api/ready")
    assert r.status_code == 200 and r.json()["ready"] is True and r.json()["database"].startswith("ok")
    paths = client.get("/openapi.json").json()["paths"]
    for p in ("/api/reviews/{run_id}/findings", "/api/reviews/{run_id}/tests", "/api/reviews/{run_id}/fixes",
              "/api/reviews/{run_id}/fixes/{fix_id}/approve", "/api/metrics", "/api/ready", "/api/healthz"):
        assert p in paths


# ---------------- auth and rate limiting ----------------

def test_api_key_auth(env):
    env(API_KEYS="k-123,k-456")
    assert client.get("/api/reviews").status_code == 401
    assert client.get("/api/reviews", headers={"X-API-Key": "wrong"}).status_code == 401
    assert client.get("/api/reviews", headers={"X-API-Key": "k-456"}).status_code == 200
    assert client.get("/api/reviews", headers={"Authorization": "Bearer k-123"}).status_code == 200
    assert client.get("/api/healthz").status_code == 200 and client.get("/").status_code == 200
    local = TestClient(app, client=("127.0.0.1", 5000))
    assert local.get("/api/reviews").status_code == 200                  # localhost bypass (default on)
    env(API_KEYS="k-123", AUTH_LOCALHOST_BYPASS="false")
    assert local.get("/api/reviews").status_code == 401
    store.audit("x", "probe")
    assert all("k-123" not in str(a) for a in store.audit_log())       # keys never logged


def test_rate_limits(env):
    env(RATE_LIMIT_PER_MINUTE="3")
    codes = [client.get("/api/reviews").status_code for _ in range(4)]
    assert codes == [200, 200, 200, 429]
    r = client.get("/api/reviews")
    assert r.status_code == 429 and int(r.headers["Retry-After"]) >= 1
    env(RATE_LIMIT_PER_MINUTE="0", RATE_LIMIT_REVIEWS_PER_MINUTE="1")
    assert client.post("/api/reviews", json={"filename": "a.py", "code": "x"}).status_code == 200
    assert client.post("/api/reviews", json={"filename": "a.py", "code": "x"}).status_code == 429


def test_external_worker_mode_reads_status_from_database(monkeypatch, fake):
    """Regression: with `python -m app.worker`, the API must not keep a stale in-memory 'queued' copy."""
    fakeredis = pytest.importorskip("fakeredis", reason="optional: pip install fakeredis")
    from app.runs import RunManager
    monkeypatch.setattr(graph, "get_client", lambda r, *a: FakeLLM(r, delay=0))
    shared = fakeredis.FakeRedis(decode_responses=True)
    worker = RunManager()
    worker.use_queue(jobs.RedisQueue(worker._work_id, "redis://unused", in_api=False, client=shared))
    old = manager._queue
    manager.use_queue(jobs.RedisQueue(manager._work_id, "redis://unused", in_api=False, client=shared))
    try:
        rid = client.post("/api/reviews", json={"filename": "w.py", "code": SAMPLE, "mode": "fast"}).json()["id"]
        assert manager.get(rid) is None and client.get(f"/api/reviews/{rid}/status").json()["status"] == "queued"
        assert worker._queue.work_once(timeout=1)          # the "other process" runs the job
        assert client.get(f"/api/reviews/{rid}/status").json()["status"] == "done"
        with client.stream("GET", f"/api/reviews/{rid}/events") as s:
            kinds = [line for line in s.iter_lines() if line.startswith("data: ")]
        assert any('"result"' in k for k in kinds)
    finally:
        manager.use_queue(old)
