"""Phase 3, feature 6: the reporting dashboard (dashboard/)."""
import base64
import csv
import io
import json
import re
import time

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete

from app import db
from app.db import FindingHistoryRow, PullReviewRow, RatingRow
from dashboard import data
from dashboard.app import app as alone
from dashboard.data import Filter

NOW = 1_800_000_000.0                              # a Friday in January 2027
DAY = 86400


@pytest.fixture(autouse=True)
def rows(monkeypatch):
    for k in ("DASHBOARD_PASSWORD", "DASHBOARD_USER", "DASHBOARD_OPEN"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(data.time, "time", lambda: NOW)

    def f(n, repo, number, who, sev, cat, rule, outcome, age, title="A problem"):
        return FindingHistoryRow(repo=repo, number=number, fingerprint=f"{n:012x}", path="a.py", line=1, severity=sev, category=cat, rule=rule, title=title, verified=bool(rule), author=who, outcome=outcome,
                                 first_seen=NOW - age * DAY, merged=NOW - (age - 1) * DAY if outcome != "open" else None)

    def p(repo, number, who, blocked, state, age, risk, title="Add <b>refunds</b>"):
        return PullReviewRow(key=f"{repo}#{number}", repo=repo, number=number, title=title, url=f"https://github.com/{repo}/pull/{number}", author=who, blocked=blocked, state=state, risk_score=risk, updated=NOW - age * DAY,
                             record="{}", policy="{}")
    with db.session() as s:
        for table in (FindingHistoryRow, PullReviewRow, RatingRow):
            s.execute(delete(table))
        s.add_all([p("o/a", 1, "ann", True, "open", 2, 80), p("o/a", 2, "bob", False, "merged", 12, 20), p("o/b", 3, "ann", False, "merged", 60, 10), p("o/b", 4, "zoe", False, "merged", 300, 5, "=HYPERLINK(1)")])
        s.add_all([f(1, "o/a", 1, "ann", "critical", "sql", "bandit:B608", "open", 2), f(2, "o/a", 2, "bob", "high", "sql", "bandit:B608", "fixed", 12), f(3, "o/a", 2, "bob", "low", "unused", "ruff:F401", "dismissed", 12),
                   f(4, "o/a", 2, "bob", "low", "unused", "ruff:F401", "as_is", 12), f(5, "o/b", 3, "ann", "medium", "access", "", "fixed", 60), f(6, "o/b", 3, "ann", "medium", "access", "", "unclear", 60),
                   f(7, "o/b", 4, "zoe", "high", "sql", "bandit:B608", "as_is", 300)])
        s.add_all([RatingRow(repo="o/a", fingerprint="1", pattern="ruff:F401", category="unused", good=False, actor="x", created=NOW - DAY), RatingRow(repo="o/a", fingerprint="2", pattern="bandit:B608", category="sql", good=True, actor="x", created=NOW - DAY),
                   RatingRow(repo="o/b", fingerprint="3", pattern="access:missing owner check", category="access", good=False, actor="x", created=NOW - 50 * DAY)])
    yield
    with db.session() as s:
        for table in (FindingHistoryRow, PullReviewRow, RatingRow):
            s.execute(delete(table))


def test_overview_adds_up():
    d = data.overview(Filter())
    assert (d["pull_requests"], d["blocked"], d["findings"], d["verified"]) == (3, 1, 6, 4)
    assert d["fix_rate"] == pytest.approx(2 / 3) and d["decided"] == 3 and d["false_positive_rate"] == pytest.approx(2 / 3) and d["ratings"] == 3       # dismissed, open and undecided ones do not count
    assert sum(d["outcomes"].values()) == d["findings"] == sum(d["by_severity"].values()) and d["by_category"][0][1] == 2
    assert data.overview(Filter(days="all"))["findings"] == 7 and data.overview(Filter(days="7"))["findings"] == 1


@pytest.mark.parametrize(("f", "n"), [(Filter(repo="o/a"), 4), (Filter(severity="medium"), 2), (Filter(category="sql"), 2), (Filter(developer="bob"), 3), (Filter(developer="bob", severity="low"), 2),
                                      (Filter(repo="o/a", developer="zoe"), 0), (Filter(days="all", category="sql"), 3)])
def test_filters(f, n):
    assert len(data.findings(f)) == n and data.overview(f)["findings"] == n and sum(p["findings"] for p in data.trends(f)["periods"]) == n and sum(r["fired"] for r in data.rules(f)) == n
    assert sum(r["findings"] for r in data.team(f)) == n


def test_dates_and_nonsense_in_the_address():
    assert Filter.of({"days": "5000", "severity": "urgent", "start": "yesterday"}) == Filter()
    day = time.strftime("%Y-%m-%d", time.gmtime(NOW - 12 * DAY))
    f = Filter.of({"start": day, "end": day})
    assert len(data.findings(f)) == 3 and f.query() == {"days": "90", "start": day, "end": day}


def test_trends_have_every_period_and_change_to_months():
    d = data.trends(Filter())
    starts = [p["start"] for p in d["periods"]]
    assert d["period"] == "week" and starts == sorted(starts) and len(starts) >= 9 and all(time.strptime(s, "%Y-%m-%d").tm_wday == 0 for s in starts)
    assert [p["fix_rate"] for p in d["periods"] if p["decided"]] == [1.0, 0.5]
    assert data.trends(Filter(days="all"))["period"] == "month" and data.trends(Filter(repo="nobody"))["periods"] is not None


def test_pull_requests_rules_and_team():
    pulls = data.prs(Filter())
    assert [(p["number"], p["blocked"], p["findings"], p["critical_high"], p["risk"]) for p in pulls] == [(1, True, 1, 1, 80), (2, False, 3, 1, 20), (3, False, 2, 0, 10)]
    rules = {r["rule"]: r for r in data.rules(Filter())}
    assert rules["ruff:F401"]["dismissed_share"] == 0.5 and rules["ruff:F401"]["not_helpful"] == 1 and rules["model: access"]["fired"] == 2 and rules["model: access"]["not_helpful"] == 1
    team = data.team(Filter())
    assert [t["developer"] for t in team] == ["ann", "bob"] and team[1]["per_pull_request"] == 3.0 and team[1]["often"] == "" and team[0]["often"] == "access (2)"


def test_pages_filters_and_exports():
    c = TestClient(alone)
    for view in data.VIEWS:
        r = c.get(f"/dashboard/{view}?repo=o/a")
        assert r.status_code == 200 and "script-src 'self'" in r.headers["content-security-policy"] and "https://" not in re.sub(r'href="https://github.com[^"]*"', "", r.text) and not re.search(r"<script(?![^>]*(?:src=|application/json))", r.text)
        assert f'/dashboard/export/{view}.csv?days=90&amp;repo=o%2Fa' in r.text and '<option selected>o/a</option>' in r.text
        part = c.get(f"/dashboard/{view}?repo=o/a", headers={"HX-Request": "true"}).text
        assert "<html" not in part and part.strip()[:40] in r.text
        for m in re.finditer(r'<script type="application/json"[^>]*>(.*?)</script>', r.text, re.S):
            json.loads(m.group(1))
        as_json = json.loads(c.get(f"/dashboard/export/{view}.json?repo=o/a").content)
        assert as_json["view"] == view and as_json["filter"] == {"days": "90", "repo": "o/a"}
        table = list(csv.DictReader(io.StringIO(c.get(f"/dashboard/export/{view}.csv?repo=o/a").content.decode("utf-8-sig"))))
        assert len(table) == len(data.table(view, data.VIEWS[view](Filter(repo="o/a"))))
    assert "<b>refunds" not in c.get("/dashboard/prs").text and "&lt;b&gt;refunds" in c.get("/dashboard/prs").text
    assert "'=HYPERLINK(1)" in c.get("/dashboard/export/prs.csv?days=all").text            # not a formula in a spreadsheet
    assert c.get("/dashboard/nothing").status_code == 404 and c.get("/dashboard/export/prs.xml").status_code == 404 and c.get("/dashboard", follow_redirects=False).status_code == 307
    assert "No review in this time" in c.get("/dashboard/overview?repo=none").text


def test_who_may_look(monkeypatch):
    far = TestClient(alone, client=("203.0.113.9", 5000))
    assert far.get("/dashboard/overview").status_code == 403 and far.get("/dashboard/export/prs.csv").status_code == 403 and far.get("/healthz").status_code == 200
    monkeypatch.setenv("DASHBOARD_PASSWORD", "s3cret")
    near = TestClient(alone)
    assert near.get("/dashboard/overview").status_code == 401 and near.get("/dashboard/overview").headers["www-authenticate"].startswith("Basic")

    def with_(name, password):
        return {"Authorization": "Basic " + base64.b64encode(f"{name}:{password}".encode()).decode()}
    assert far.get("/dashboard/overview", headers=with_("admin", "s3cret")).status_code == 200
    for bad in (with_("admin", "wrong"), with_("root", "s3cret"), {"Authorization": "Basic %%%"}, {"Authorization": "Bearer s3cret"}):
        assert far.get("/dashboard/overview", headers=bad).status_code == 401


def test_the_main_server_has_it_too():
    from app import main
    c = TestClient(main.app)
    assert c.get("/dashboard/overview").status_code == 200 and c.get("/dashboard/static/dashboard.js").status_code == 200 and c.get("/").status_code == 200
