"""Phase 12: feedback on findings (accept / reject / false positive / severity change / missed problem), stored
with the review, shown in the UI and exportable as candidate eval cases. Feedback never changes the pipeline."""
import json
import time

from conftest import SAMPLE, FakeLLM
from fastapi.testclient import TestClient

import core.graph as graph
from app import main, store
from evals import feedback_export, run_evals

client = TestClient(main.app)


def wait_done(run_id, timeout=15):
    end = time.time() + timeout
    while time.time() < end:
        r = client.get(f"/api/reviews/{run_id}").json()
        if r["status"] not in ("queued", "running"):
            return r
        time.sleep(0.1)
    raise AssertionError("review did not finish")


def _review(monkeypatch):
    monkeypatch.setattr(graph, "get_client", lambda r, *a: FakeLLM(r, delay=0))
    rid = client.post("/api/reviews", json={"filename": "helpers.py", "code": SAMPLE}).json()["id"]
    return rid, wait_done(rid)["review"]["findings"]


def test_all_feedback_kinds_are_stored_with_the_review(monkeypatch, fake):
    rid, findings = _review(monkeypatch)
    a, b = findings[0], findings[1]
    url = f"/api/reviews/{rid}/findings"
    assert client.post(f"{url}/{a['id']}/feedback", json={"verdict": "accept"}).status_code == 200
    r = client.post(f"{url}/{b['id']}/feedback", json={"verdict": "false_positive", "note": "intended"})
    assert r.status_code == 200 and "never changes" in r.json()["note_on_use"]
    assert client.post(f"{url}/{a['id']}/feedback", json={"verdict": "severity_change"}).status_code == 422
    assert client.post(f"{url}/{a['id']}/feedback",
                       json={"verdict": "severity_change", "severity": "high"}).status_code == 200
    assert client.post(f"{url}/nope/feedback", json={"verdict": "accept"}).status_code == 404
    m = client.post(f"/api/reviews/{rid}/feedback/missed",
                    json={"line": 6, "end_line": 7, "title": "top() sorts ascending", "severity": "medium",
                          "category": "bug"})
    assert m.status_code == 200 and m.json()["verdict"] == "missed_vulnerability"
    assert client.post(f"/api/reviews/{rid}/feedback/missed",
                       json={"line": 99, "title": "out of file"}).status_code == 422
    assert client.post(f"/api/reviews/{rid}/feedback/missed",
                       json={"line": 3, "end_line": 2, "title": "backwards"}).status_code == 422
    rows = client.get(f"/api/reviews/{rid}/feedback").json()
    assert [x["verdict"] for x in rows] == ["missed_vulnerability", "severity_change", "false_positive", "accept"]
    assert rows[1]["finding"]["title"] == a["title"]          # snapshot of the finding is kept
    assert rows[0]["line"] == 6 and rows[0]["title"] == "top() sorts ascending"
    assert any(x["review_id"] == rid for x in client.get("/api/feedback").json())
    assert client.get("/api/metrics").json()["feedback"].get("missed_vulnerability", 0) >= 1
    actions = {e["action"] for e in client.get("/api/audit").json()}
    assert {"finding.feedback", "finding.missed"} <= actions


def test_feedback_does_not_change_the_next_review(monkeypatch, fake):
    rid, findings = _review(monkeypatch)
    for f in findings:
        client.post(f"/api/reviews/{rid}/findings/{f['id']}/feedback", json={"verdict": "false_positive"})
    rid2, findings2 = _review(monkeypatch)
    assert [(f["title"], f["severity"]) for f in findings2] == [(f["title"], f["severity"]) for f in findings]


def test_export_builds_candidate_cases(monkeypatch, fake, tmp_path):
    rid, findings = _review(monkeypatch)
    a, b = findings[0], findings[1]
    url = f"/api/reviews/{rid}/findings"
    client.post(f"{url}/{a['id']}/feedback", json={"verdict": "reject"})
    client.post(f"{url}/{a['id']}/feedback", json={"verdict": "severity_change", "severity": "critical"})  # newest
    client.post(f"{url}/{b['id']}/feedback", json={"verdict": "false_positive"})
    client.post(f"/api/reviews/{rid}/feedback/missed", json={"line": 6, "title": "top sorts ascending"})
    res = client.get(f"/api/feedback/export?review_id={rid}").json()
    assert len(res["cases"]) == 1 and "never used to change" in res["note"]
    case = res["cases"][0]
    assert case["split"] == "candidate" and case["needs_human_review"] and case["conflicts"] == [a["id"]]
    assert {x["severity"] for x in case["bugs"]} == {"critical", "medium"}
    assert len(case["traps"]) == 1 and case["traps"][0]["line"] == b["line"]
    lines = SAMPLE.split("\n")
    for item in case["bugs"] + case["traps"]:
        assert item["match"] == lines[item["line"] - 1].strip()
    # the candidate is a valid eval case: write it and score it with the benchmark runner
    feedback_export.write(res["cases"], tmp_path / "cand")
    assert run_evals.main(["--dataset", str(tmp_path / "cand"), "--mode", "static-only",
                           "--out", str(tmp_path / "res")]) == 0
    # CLI export reads the same store
    assert feedback_export.main(["--review", rid, "--out", str(tmp_path / "cli")]) == 0
    saved = json.loads(next((tmp_path / "cli").glob("*.json")).read_text())
    assert saved["id"] == case["id"]


def test_case_from_review_without_feedback_is_none():
    assert feedback_export.case_from_review("x", "a.py", "x = 1\n", {"findings": []}, []) is None
    assert feedback_export.keywords("Possible SQL injection with string query") == ["injection", "string", "query"]


def test_feedback_ui_is_served():
    html = client.get("/").text
    assert 'id="fbForm"' in html and "/static/feedback.js" in html
    js = client.get("/static/feedback.js").text
    assert "/feedback/missed" in js and "/api/feedback/export" in js
    app_js = client.get("/static/app.js").text
    assert "feedbackBar" in app_js and 'data-fb="false_positive"' in app_js


def test_store_feedback_roundtrip():
    rows = store.feedback(limit=1)
    assert isinstance(rows, list)
