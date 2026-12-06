"""Phase 8: dashboard markup, static assets and the endpoints the tabs use (browser check: docs/PHASE_LOG.md)."""
import re
from pathlib import Path

from fastapi.testclient import TestClient

from app import store
from app.main import app
from core.models import Finding, Review

client = TestClient(app)
WEB = Path(__file__).resolve().parent.parent / "web"


def test_tabs_are_accessible_and_wired():
    html = client.get("/").text
    tabs = re.findall(r'<button role="tab" id="t-(\w+)" aria-controls="tab-(\w+)"', html)
    assert [t[0] for t in tabs] == ["overview", "review", "security", "tests", "fixes", "agents", "history"]
    for name, panel in tabs:
        assert name == panel and f'id="tab-{panel}" role="tabpanel" aria-labelledby="t-{name}"' in html
    assert html.count('aria-selected="true"') == 1
    for asset in ("app.js", "dashboard.js", "styles.css", "samples.js"):
        assert client.get(f"/static/{asset}").status_code == 200
    # every form control in the page has a label
    for cid in re.findall(r'<(?:input|select|textarea)[^>]*\bid="([^"]+)"', html):
        assert f'for="{cid}"' in html or 'aria-label' in re.search(rf'<[^>]*id="{cid}"[^>]*>', html).group(0), cid


def test_dashboard_scripts_only_use_existing_ids():
    html = (WEB / "index.html").read_text()
    ids = set(re.findall(r'id="([^"]+)"', html))
    for js in ("app.js", "dashboard.js"):          # ids created by the scripts themselves
        ids |= set(re.findall(r'id="([\w-]+)"', (WEB / js).read_text()))
    for js in ("app.js", "dashboard.js"):
        used = set(re.findall(r'\$\("#([\w-]+)"\)', (WEB / js).read_text()))
        assert used <= ids, (js, used - ids)


def test_resource_poller_is_started():
    assert "pollResources();" in (WEB / "app.js").read_text().split("async function pollResources")[1]


def test_security_center_endpoint_returns_only_verified_security():
    findings = [Finding(id="S1", agent="Static: bandit", line=2, end_line=2, severity="critical", title="SQL injection",
                        message="m", status="confirmed", rule_id="bandit:B608", cwe="CWE-89"),
                Finding(id="S2", agent="Security", line=3, end_line=3, severity="high", title="Possible SQL injection",
                        message="m", status="unverified"),
                Finding(id="S3", agent="Static: bandit", line=4, end_line=4, severity="low", title="subprocess call",
                        message="m", status="confirmed", rule_id="bandit:B603"),
                Finding(id="D1", agent="rules", line=5, end_line=5, severity="medium", title="Division by zero",
                        message="m", status="supported", cwe="CWE-369")]
    from core import policy
    review = Review(filename="sec.py", language="python", risk="critical", summary="s",
                    findings=policy.apply(findings, "sec.py", "a\n" * 6))
    store.save("secrev", "web", "sec.py", "a\n" * 6, "done", review)
    rows = [r for r in client.get("/api/findings", params={"category": "security", "status": "verified"}).json()
            if r["review_id"] == "secrev"]
    assert [r["title"] for r in rows] == ["SQL injection"]          # unverified, process hint and non-security excluded
    assert rows[0]["cwe"] == "CWE-89" and rows[0]["filename"] == "sec.py"
    assert client.get("/api/metrics").json()["findings"]["verified_security"] >= 1
