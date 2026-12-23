import json
from pathlib import Path

import pytest

from evals import run_evals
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


# ---------------- a model that never answers is not a result (cloud run 2026-12-23) ----------------

def test_a_comparison_does_not_start_without_its_models(monkeypatch, capsys):
    from core import resources
    monkeypatch.setenv("LLM_PROVIDER", "ollama")
    monkeypatch.setattr(run_evals, "run_models", lambda *a: pytest.fail("nothing may run"))
    monkeypatch.setattr(resources, "ollama_model_sizes", lambda: {"llama3.3:70b": 40.0, "mine:latest": 1.0})
    assert run_evals.missing_models(["llama3.3:70b", "mine"]) == []
    assert run_evals.main(["--models", "llama3.3:70b,qwen2.5-coder:32b", "--suite", "v1"]) == 2
    assert "ollama pull qwen2.5-coder:32b" in (err := capsys.readouterr().err) and "pull llama" not in err
    monkeypatch.setattr(resources, "ollama_model_sizes", lambda: {})
    assert run_evals.main(["--models", "llama3.3:70b", "--suite", "v1"]) == 2 and "ollama serve" in capsys.readouterr().err


def test_a_run_without_model_answers_is_marked_invalid(monkeypatch):
    from types import SimpleNamespace
    review = SimpleNamespace(findings=[], summary="", seconds=0.3, usage={}, tokens=0, errors=["bug: Model 'x' not found"], tests=[], fixes=[], sandbox_stats={})
    monkeypatch.setitem(run_evals.CONFIGS, "full", (True, False, lambda c, repo: review))
    out = run_evals.run_mode("full", run_evals.load_cases(suite="v1")[:2])
    assert out["summary"]["errors"] == 2 and "INVALID" in run_evals.table([out])
    review.tokens = 500                                    # some agents answered: a result, and the failures are printed
    out = run_evals.run_mode("full", run_evals.load_cases(suite="v1")[:2])
    assert out["summary"]["errors"] == 0 and "INVALID" not in run_evals.table([out])


# ---------------- realistic suite ----------------

def _realistic():
    return run_evals.load_cases(suite="realistic")


def test_the_suites_keep_their_meaning():
    ids = {s: {c["id"] for c in run_evals.load_cases(suite=s)} for s in ("all", "v1", "v2", "realistic", "full")}
    assert (len(ids["v1"]), len(ids["all"])) == (12, 64)                     # numbers of older runs stay comparable
    assert ids["all"] == ids["v1"] | ids["v2"] and ids["full"] == ids["all"] | ids["realistic"] and not ids["all"] & ids["realistic"]
    assert 15 <= len(ids["realistic"]) <= 20
    assert len(run_evals.load_cases(split="heldout")) == 20                  # the small held-out files, as before
    assert len(run_evals.load_cases(split="heldout", suite="full")) == 20 + len(ids["realistic"])
    assert [c["id"] for c in run_evals.load_cases(only="rl_go_order_service")] == ["rl_go_order_service"]


def test_realistic_cases_are_large_held_out_and_labelled():
    cases = _realistic()
    clean = [c for c in cases if not c["bugs"]]
    assert len(clean) >= 3 and all(c["traps"] for c in clean)
    assert sum("multi-file" in c["tags"] for c in cases) >= 3
    for c in cases:
        lines = c["code"].split("\n")
        assert c["split"] == "heldout" and len(lines) > 200, c["id"]
        assert not c["bugs"] or 2 <= len(c["bugs"]) <= 5, c["id"]
        assert ("multi-file" not in c["tags"]) or c["context_files"], c["id"]
        assert c["code"].isascii(), c["id"]
        for b in c["bugs"]:
            assert b["expected"].endswith(".") and b["line"] <= b["end_line"] <= len(lines), (c["id"], b)
    tags = {t for c in cases for t in c["tags"]}
    assert {"django", "fastapi", "react", "express", "migration", "orm", "middleware", "xss", "deserialization", "leak", "concurrency"} <= tags


def test_nothing_in_a_realistic_file_points_at_its_problems():
    import re
    hint = re.compile(r"(?i)\b(?:bug|vulnerab\w*|insecure|unsafe|exploit\w*|fixme|todo:|hack|idor|xss|ssrf|injection)\b")
    for c in _realistic():
        for name, text in {c["filename"]: c["code"], **c["context_files"]}.items():
            assert not (m := hint.search(text)), (c["id"], name, m and m.group())


def test_a_finding_at_the_label_counts_and_one_elsewhere_does_not():
    case = next(c for c in _realistic() if c["id"] == "rl_drf_project_members")
    b = case["bugs"][0]
    good = {"line": b["line"], "end_line": b["line"], "title": "Missing permission check", "message": "any user can read the project"}
    assert score_case(case, [good])["found"] == 1
    assert score_case(case, [{**good, "title": "Missing type hint", "message": "add one"}])["false_alarms"] == 1
    assert score_case(case, [{**good, "line": 1, "end_line": 1}])["false_alarms"] == 1


def test_the_result_says_where_a_bug_was_lost(monkeypatch):
    from core.models import Finding, RemovedFinding, Review
    case = next(c for c in _realistic() if c["id"] == "rl_drf_project_members")
    good = [Finding(agent="Security", line=b["line"], end_line=b["line"], severity="high", title="Missing permission check", message="any user can do this")
            for b in case["bugs"][:3]]
    review = Review(filename="a.py", language="python", risk="high", summary="", findings=good[:1], ai_findings=good,
                    removed=[RemovedFinding(agent="Security", title="Missing permission check", reason="critic: style")])
    assert "ai_findings" not in review.model_dump() and "ai_findings" not in review.model_dump_json()
    monkeypatch.setitem(run_evals.CONFIGS, "full", (True, False, lambda c, repo: review))
    out = run_evals.run_mode("full", [case])
    st = out["cases"][0]["stages"]
    assert (st["ai_found"], len(st["lost"]), out["summary"]["found"]) == (3, 2, 1) and st["removed"][0]["reason"] == "critic: style"
    assert "| full | 4 | 3 | 2 | 1 | 3 |" in run_evals.stage_table([out])
    assert run_evals.stage_table([{"mode": "static-only", "needs_model": False, "cases": [], "summary": {}}]) == ""
