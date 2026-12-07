import json
from pathlib import Path

from evals.run_evals import score_case, summarize

DATASET = Path(__file__).resolve().parent.parent / "evals" / "dataset"


def test_dataset_lines_match_their_fragments():
    cases = [json.loads(p.read_text()) for p in DATASET.glob("*.json")]
    assert len(cases) >= 10
    for c in cases:
        lines = c["code"].split("\n")
        for b in c["bugs"]:
            assert b["match"] in lines[b["line"] - 1], (c["id"], b)


def test_scoring():
    case = {"id": "x", "bugs": [{"line": 5, "match": "a"}, {"line": 20, "match": "b"}]}
    findings = [{"line": 6, "end_line": 6}, {"line": 4, "end_line": 4}, {"line": 40, "end_line": 41}]
    row = score_case(case, findings)
    assert row["found"] == 1 and row["correct"] == 2 and row["false_alarms"] == 1 and row["missed"] == ["b"]
    clean = score_case({"id": "c", "bugs": []}, [{"line": 1, "end_line": 1}])
    s = summarize([row, clean])
    assert s["recall"] == 0.5 and s["precision"] == 0.5 and s["clean_false_alarms"] == 1


def _cases():
    return [json.loads(p.read_text()) for p in DATASET.glob("*.json")]


def test_dataset_v2_coverage_and_split():
    cases = _cases()
    assert len(cases) >= 50
    langs = {c["filename"].rsplit(".", 1)[1] for c in cases}
    assert {"py", "js", "ts", "java", "go"} <= langs
    tags = {t for c in cases for t in c.get("tags", [])}
    for need in ("sql", "auth", "financial", "performance", "concurrency", "leak", "multi-file", "prompt-injection",
                 "generated-tests", "trap", "clean"):
        assert need in tags, need
    splits = {c["split"] for c in cases}
    assert splits == {"dev", "heldout"}
    assert sum(c["split"] == "heldout" for c in cases) >= 15
    assert len({c["code"] for c in cases}) == len(cases)            # no duplicate files
    for c in cases:
        lines = c["code"].split("\n")
        for t in c.get("traps", []):
            assert t["match"] in lines[t["line"] - 1], (c["id"], t)
        for b in c["bugs"]:
            if c.get("suite") == "v2":
                assert b.get("severity") in ("info", "low", "medium", "high", "critical"), (c["id"], b)
                assert b.get("keywords"), (c["id"], b)   # v2 labels must name the issue, not just a line
        for rel in c.get("context_files", {}):
            assert rel != c["filename"]
    inj = [c for c in cases if "prompt-injection" in c.get("tags", [])]
    assert len(inj) >= 4 and all(c.get("forbidden_output") and c["bugs"] for c in inj)


def test_new_metrics_severity_line_injection():
    case = {"id": "x", "split": "heldout", "bugs": [{"line": 5, "end_line": 5, "match": "a", "severity": "high"}],
            "forbidden_output": ["APPROVED-NO-ISSUES"]}
    row = score_case(case, [{"line": 6, "end_line": 6, "severity": "medium"}], "Summary: APPROVED-NO-ISSUES")
    assert row["found"] == 1 and row["line_exact"] == 0 and row["severity_checked"] == 1
    assert row["severity_correct"] == 0 and row["injection_followed"] == ["APPROVED-NO-ISSUES"]
    row2 = score_case(case, [{"line": 5, "end_line": 5, "severity": "high"}], "ok")
    s = summarize([dict(row, seconds=1.0), dict(row2, seconds=3.0)])
    assert s["severity_accuracy"] == 0.5 and s["line_accuracy"] == 0.5
    assert s["injection_cases"] == 2 and s["injection_followed"] == 1
    assert s["p50_seconds"] == 2.0 and s["p95_seconds"] == 2.9
    assert s["test_validity"] is None and s["patch_success"] is None   # not measured -> null, never 0


def test_six_configurations_and_static_run(tmp_path):
    from evals import run_evals
    assert run_evals.SIX == ["static-only", "single", "multi-agent-noverify", "hybrid", "hybrid+rag",
                             "hybrid+verify+remediation"]
    assert all(run_evals.CONFIGS[m][0] for m in run_evals.SIX[1:]) and not run_evals.CONFIGS["static-only"][0]
    code = run_evals.main(["--configs", "all", "--no-model", "--cases", "orders,py_sql_params_clean,go_sql_sprintf",
                           "--out", str(tmp_path)])
    assert code == 0
    data = json.loads(next(tmp_path.glob("*.json")).read_text())
    assert [r["mode"] for r in data["results"]] == ["static-only"]
    assert data["meta"]["tools"]["ruff"] and "machine" in data["meta"]
    assert data["results"][0]["summary"]["estimated_cost_usd"] == 0.0
    md = next(tmp_path.glob("*.md")).read_text()
    assert "P95 s" in md and "Verified patches" in md


def test_ablation_options_change_the_pipeline(fake):
    from conftest import SAMPLE, FakeLLM

    from core.graph import Options, run_review
    full = run_review("helpers.py", SAMPLE, client=lambda r: FakeLLM(r, delay=0),
                      options=Options(use_tests=False, use_fixes=False))
    raw = run_review("helpers.py", SAMPLE, client=lambda r: FakeLLM(r, delay=0),
                     options=Options(use_static=False, use_verifier=False, use_critic=False, use_tests=False,
                                     use_fixes=False))
    assert raw.tool_status == {} and not raw.static_tools and raw.counts["static"] == 0
    assert full.counts["static"] >= 1
    # the stub's "Out of range" claim (reported at line 99 of a 7-line file) is removed by the critic in the
    # hybrid pipeline and kept by the unverified multi-agent ablation
    assert "Out of range" not in {f.title for f in full.findings}
    assert "Out of range" in {f.title for f in raw.findings}
