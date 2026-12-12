"""The laptop measurement runner (evals/reliability/laptop.py) end to end with a stand-in model, so the owner's one run
on the laptop cannot fail on a bug of the script itself. Says nothing about real model quality or speed."""
import json

import pytest

from core.llm import Usage, _CallStats
from core.models import CriticResult, SpecialistResult, TestSuite
from evals.reliability import laptop


class Stand:
    def __init__(self, role="x"):
        self.role, self.model, self.usage, self.stats, self.fallbacks = role, "stand-in", Usage(), _CallStats(), []

    def generate(self, prompt, schema):
        if schema is TestSuite:
            if "def apply_discount" in prompt or "def average" in prompt:
                return TestSuite(tests="def test_one():\n    assert 1 == 1\n\n\ndef test_two():\n    assert 1 == 2\n")
            return TestSuite(tests="")
        if schema is CriticResult:
            return CriticResult(risk="low", summary="s", kept=[], removed=[])
        if schema is SpecialistResult:
            return SpecialistResult()
        return schema()


@pytest.fixture
def stand_in(monkeypatch, tmp_path):
    monkeypatch.setattr("core.graph.get_client", lambda role, mode="standard", risk="normal": Stand(role))
    monkeypatch.setattr("core.llm.get_client", lambda role, mode="standard", risk="normal": Stand(role))
    monkeypatch.setattr("core.llm.check_allowed", lambda p: None)
    monkeypatch.setattr(laptop, "unload_all", lambda: [])
    monkeypatch.setattr(laptop, "preflight", lambda: [])
    from core import routing
    monkeypatch.setattr("core.resources.ollama_loaded", lambda: [{"model": routing.tier_models()["medium"]}])   # warm
    return tmp_path


def test_percentile_is_nearest_rank():
    assert laptop.percentile(list(range(1, 31)), 95) == 29
    assert laptop.percentile([7.0], 95) == 7.0
    assert laptop.percentile([], 95) is None
    assert laptop.summary_of([10, 20, 30])["median_s"] == 20


def test_orders_defects_are_matched_by_line_and_words():
    from core.models import Finding, Review
    r = Review(filename="orders.py", language="python", risk="high", summary="s", findings=[
        Finding(agent="a", line=11, end_line=11, severity="critical", title="SQL injection", message="m"),
        Finding(agent="a", line=7, end_line=7, severity="medium", title="Style", message="naming")])
    assert laptop.defects_found(r) == {"secret": False, "division": False, "sql": True, "sort": False}


def test_latency_part_runs_and_summarises(stand_in):
    part = laptop.latency(2)
    s = part["summary"]
    assert s["all"]["n"] == 2 and s["cold"]["n"] == 1 and s["warm"]["n"] == 1 and s["failed_runs"] == 0
    row = part["runs"][0]
    assert row["start"] == "cold" and "turn_wait_s" in row["phases"] and set(row["defects_found"]) == set(laptop.ORDERS_DEFECTS)
    assert row["defects_found"]["sql"] and row["defects_found"]["secret"]      # tool facts, no model needed


def test_test_validity_part_counts_against_the_hidden_reference(stand_in):
    part = laptop.test_validity(2)
    s = part["summary"]
    rows = [r for r in part["rows"] if "written" in r]
    assert rows and all(r["written"] >= r["valid"] for r in rows)
    py = [r for r in rows if r["language"] == "python"]
    assert py and py[0]["written"] == 2 and py[0]["valid"] == 1             # `assert 1 == 2` fails on the reference
    assert "/" in s["generated_test_validity"]


def test_repair_part_calls_the_fix_model_path(stand_in, monkeypatch):
    from evals.reliability import score_repair
    from evals.reliability.schema import load
    asked = []
    monkeypatch.setattr(score_repair, "_fix_client", lambda case: (lambda: asked.append(case.id) or Stand("fix")))
    monkeypatch.setattr("evals.reliability.schema.load", lambda suite, split: load(suite, "holdout")[:3])
    part = laptop.repair("holdout")
    assert len(part["rows"]) == 3 and "verified_fix_success" in part["summary"]


def test_main_writes_a_result_file(stand_in, monkeypatch, tmp_path):
    out = tmp_path / "r.json"
    assert laptop.main(["--part", "latency", "--runs", "1", "--out", str(out)]) == 0
    data = json.loads(out.read_text())
    assert data["benchmark"] == "laptop" and data["parts"]["latency"]["summary"]["all"]["n"] == 1
    assert "ram_total_gb" in data["hardware"]


def test_main_refuses_to_measure_without_ollama(monkeypatch, tmp_path):
    monkeypatch.setattr(laptop, "preflight", lambda: ["Ollama is not reachable"])
    out = tmp_path / "r.json"
    assert laptop.main(["--part", "latency", "--out", str(out)]) == 2
    assert json.loads(out.read_text())["skipped"] == ["Ollama is not reachable"]


def test_powershell_wrapper_passes_only_options_the_runner_knows():
    import re
    from pathlib import Path
    ps1 = (Path(__file__).resolve().parent.parent / "scripts" / "reliability.ps1").read_text()
    assert '"-m", "evals.reliability.laptop"' in ps1
    passed = set(re.findall(r'"(--[a-z0-9-]+)"', ps1))
    known = {"--part", "--runs", "--families", "--split", "--compare-3b", "--quick", "--out"}
    assert passed and passed <= known
    assert 'LLM_CACHE = "false"' in ps1 and 'REVIEW_CACHE = "false"' in ps1      # caches off while measuring
    assert "reliability-laptop-*.json" in ps1
