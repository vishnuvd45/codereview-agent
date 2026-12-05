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
