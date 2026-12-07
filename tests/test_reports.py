"""Phase 9: JSON, Markdown, HTML, SARIF 2.1.0 and PDF reports; displayed counts equal the actual findings."""
import json
import os
import re

import pytest
from conftest import SAMPLE, FakeLLM
from fastapi.testclient import TestClient

import cli
from app import store
from app.main import app
from core import report
from core.graph import Options, run_review, run_static_review
from core.models import Finding, RemovedFinding, Review

client = TestClient(app)

# Structural subset of SARIF 2.1.0 (always checked). The full OASIS schema is checked when SARIF_SCHEMA points to
# sarif-schema-2.1.0.json (CI downloads it).
SARIF_SUBSET = {
    "type": "object", "required": ["version", "runs"],
    "properties": {
        "version": {"const": "2.1.0"},
        "runs": {"type": "array", "minItems": 1, "items": {
            "type": "object", "required": ["tool", "results"],
            "properties": {
                "tool": {"type": "object", "required": ["driver"], "properties": {"driver": {
                    "type": "object", "required": ["name", "rules"]}}},
                "results": {"type": "array", "items": {
                    "type": "object", "required": ["ruleId", "message", "locations", "level"],
                    "properties": {
                        "level": {"enum": ["none", "note", "warning", "error"]},
                        "message": {"type": "object", "required": ["text"]},
                        "locations": {"type": "array", "items": {"type": "object", "required": ["physicalLocation"],
                            "properties": {"physicalLocation": {"type": "object", "required": ["artifactLocation", "region"],
                                "properties": {"region": {"type": "object", "required": ["startLine"],
                                    "properties": {"startLine": {"type": "integer", "minimum": 1}}}}}}}}}}}}}}},
}


@pytest.fixture
def deep_review(fake, tmp_path, monkeypatch):
    from core import resources
    monkeypatch.setattr(resources, "gpu", lambda: None)   # behave like a machine without a GPU (VRAM -> n/a)
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "helpers.py").write_text(SAMPLE)
    return run_review("helpers.py", SAMPLE, repo_dir=str(repo), client=lambda r: FakeLLM(r, delay=0),
                      options=Options(mode="deep"))


def validate_sarif(doc: dict) -> None:
    jsonschema = pytest.importorskip("jsonschema")
    jsonschema.validate(doc, SARIF_SUBSET)
    path = os.getenv("SARIF_SCHEMA")
    if path and os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            jsonschema.validate(doc, json.load(f))


def test_report_from_a_full_review_has_every_section(deep_review):
    rep = report.build(deep_review, "rid1", "web")
    report.check_counts(rep)
    c = rep["counts"]
    assert c["findings"] == len(deep_review.findings) and c["rejected"] == len(deep_review.removed)
    assert c["tests"] == len(deep_review.tests) and c["fixes"] == len(deep_review.fixes) >= 1
    assert {a["agent"] for a in rep["agents"]} >= {"static", "bug", "critic", "fix"}
    assert rep["models"]["per_role"]["bug"] == "fake-bug"
    assert rep["resources"]["vram_peak_mb"] is None                       # not measured here -> n/a, never 0
    assert any("VRAM not measured" in x for x in rep["limitations"])
    assert set(rep["verified_by_area"]) == set(report.AREAS)


def test_every_format_shows_the_actual_counts(deep_review, tmp_path):
    rep = report.build(deep_review, "rid2")
    c = rep["counts"]
    # JSON
    j = json.loads(report.render("json", [rep]))
    assert j["counts"]["findings"] == c["findings"]
    assert sum(len(v) for v in j["verified_by_area"].values()) + len(j["unverified"]) == c["findings"]
    # Markdown: one table row per finding
    md = report.render("md", [rep]).decode()
    rows = [line for line in md.splitlines() if re.match(r"\| (critical|high|medium|low|info) \|", line)]
    assert len(rows) == c["findings"]
    assert f"**Findings:** {c['findings']} ({c['verified']} verified, {c['unverified']} unverified)" in md
    for x in deep_review.removed:
        assert x.reason.replace("|", "\\|") in md                            # rejected findings with reasons
    # HTML: one severity cell per finding, escaped
    page = report.render("html", [rep]).decode()
    assert page.count("<td class='sev ") == c["findings"] and page.startswith("<!doctype html>")
    # SARIF
    sarif = json.loads(report.render("sarif", [rep]))
    validate_sarif(sarif)
    results = sarif["runs"][0]["results"]
    assert len(results) == c["findings"]
    for r in results:
        assert r["level"] == "note" or r["properties"]["verified"]      # unverified AI claims are only notes
    # PDF
    pdf = report.render("pdf", [rep])
    assert pdf.startswith(b"%PDF") and len(pdf) > 1000
    pypdf = pytest.importorskip("pypdf", reason="optional: pip install pypdf (text check only)")
    path = tmp_path / "r.pdf"
    path.write_bytes(pdf)
    text = " ".join(p.extract_text() for p in pypdf.PdfReader(str(path)).pages)
    assert "helpers.py" in text and "Limitations" in text and f"Rejected findings ({c['rejected']})" in text


def test_html_and_markdown_escape_untrusted_text():
    evil = Finding(id="X1", agent="Bug hunter", line=1, end_line=1, severity="high", title="<script>alert(1)</script>",
                   message="a | b", status="unverified", category="other")
    r = Review(filename="x.py", language="python", risk="low", summary="<img src=x onerror=alert(1)>",
               findings=[evil], removed=[RemovedFinding(agent="Critic", title="t", reason="r")])
    rep = report.build(r)
    page = report.render("html", [rep]).decode()
    assert "<script>alert" not in page and "&lt;script&gt;" in page and "<img src=x" not in page
    assert "a \\| b" in report.render("md", [rep]).decode()


def test_count_mismatch_is_detected():
    rep = report.build(run_static_review("a.py", "import os\nos.system('ls ' + x)\n"))
    rep["counts"]["findings"] += 1
    with pytest.raises(AssertionError):
        report.check_counts(rep)


def test_areas_and_multi_file_sarif():
    assert report.area({"category": "sql"}) == "Security"
    assert report.area({"category": "process", "rule_id": "bandit:B603"}) == "Code quality"
    assert report.area({"category": "quadratic"}) == "Performance"
    assert report.area({"category": "divzero"}) == "Bugs and correctness"
    a = report.build(run_static_review("a.py", "import os\nos.system('ls ' + x)\n"))
    b = report.build(run_static_review("b.js", "eval(userInput);\n"))
    doc = json.loads(report.render("sarif", [a, b]))
    validate_sarif(doc)
    uris = {r["locations"][0]["physicalLocation"]["artifactLocation"]["uri"] for r in doc["runs"][0]["results"]}
    assert uris == {"a.py", "b.js"} and len(doc["runs"]) == 1


def test_report_endpoint(deep_review):
    store.save("rep1", "web", "helpers.py", SAMPLE, "done", deep_review)
    for fmt, ctype in (("json", "application/json"), ("md", "text/markdown"), ("html", "text/html"),
                       ("sarif", "application/sarif+json"), ("pdf", "application/pdf")):
        r = client.get("/api/reviews/rep1/report", params={"format": fmt})
        assert r.status_code == 200 and r.headers["content-type"].startswith(ctype)
        assert f'filename="review-rep1-helpers.py.{fmt}"' in r.headers["content-disposition"]
    assert len(json.loads(client.get("/api/reviews/rep1/report?format=sarif").text)["runs"][0]["results"]) == \
        len(deep_review.findings)
    assert client.get("/api/reviews/rep1/report", params={"format": "docx"}).status_code == 422
    assert client.get("/api/reviews/nope/report").status_code == 404


def test_cli_writes_reports(tmp_path, capsys):
    src = tmp_path / "bad.py"
    src.write_text("import os\n\n\ndef run(cmd):\n    os.system('ls ' + cmd)\n")
    out = tmp_path / "out.sarif"
    assert cli.main([str(src), "--static-only", "--fail-on", "none", "--report", "sarif", "--output", str(out)]) == 0
    doc = json.loads(out.read_text())
    validate_sarif(doc)
    assert doc["runs"][0]["results"][0]["level"] == "error"            # verified critical shell injection
    pdf = tmp_path / "r.pdf"
    assert cli.main([str(src), "--static-only", "--fail-on", "none", "--report", "pdf", "--output", str(pdf)]) == 0
    assert pdf.read_bytes().startswith(b"%PDF")
