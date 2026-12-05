"""Measures how good the reviewer is, on files with known (planted) bugs.

    python evals/run_evals.py                       # full multi-agent pipeline
    python evals/run_evals.py --mode single         # baseline: one prompt, one call
    python evals/run_evals.py --compare             # full vs no-critic vs single, side by side
    python evals/run_evals.py --cases orders,users  # a subset

Metrics
- recall:    planted bugs that got a comment within 2 lines            (found / planted)
- precision: comments that point at a planted bug                      (correct / all comments)
- hallucinations: comments on "trap" code that is correct but often wrongly flagged
- clean FP:  comments on files that have no bugs (false alarms)
- latency:   seconds per file
Results are written to evals/results/ as JSON and a Markdown table for your README.
"""
import argparse
import datetime as dt
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.graph import Options, run_review, run_single_agent  # noqa: E402
from core.llm import model_for  # noqa: E402

HERE = Path(__file__).parent
MODES = {
    "full": lambda c: run_review(c["filename"], c["code"]),
    "no-critic": lambda c: run_review(c["filename"], c["code"], options=Options(use_critic=False)),
    "no-tests": lambda c: run_review(c["filename"], c["code"], options=Options(use_tests=False)),
    "single": lambda c: run_single_agent(c["filename"], c["code"]),
    "static-only": lambda c: _static_only(c),
}


def _static_only(case):
    from core.models import Review
    from core.static import analyze
    found, _ = analyze(case["filename"], __import__("core.code_utils", fromlist=["x"]).language_of(case["filename"]),
                       case["code"])
    return Review(filename=case["filename"], language="", risk="low", summary="static only", findings=found)
WINDOW = 2


def _text(f: dict) -> str:
    return f"{f.get('title', '')} {f.get('message', '')}".lower()


def _hits(f: dict, item: dict) -> bool:
    lo, hi = f["line"] - WINDOW, f["end_line"] + WINDOW
    start, end = item["line"], item.get("end_line", item["line"])
    if hi < start or lo > end:
        return False
    kws = item.get("keywords")
    return not kws or any(k in _text(f) for k in kws)


def score_case(case: dict, findings: list[dict]) -> dict:
    bugs, traps = case["bugs"], case.get("traps", [])
    found, correct, hallucinations = set(), 0, 0
    for f in findings:
        if any(_hits(f, t) for t in traps):
            hallucinations += 1
            continue
        hit = [i for i, b in enumerate(bugs) if _hits(f, b)]
        if hit:
            correct += 1
            found.update(hit)
    return {"id": case["id"], "planted": len(bugs), "found": len(found), "comments": len(findings),
            "correct": correct, "false_alarms": len(findings) - correct, "hallucinations": hallucinations,
            "missed": [(b["keywords"][0] + " @ " if b.get("keywords") else "") + b["match"]
                       for i, b in enumerate(bugs) if i not in found]}


def summarize(rows: list[dict]) -> dict:
    planted = sum(r["planted"] for r in rows)
    found = sum(r["found"] for r in rows)
    comments = sum(r["comments"] for r in rows)
    correct = sum(r["correct"] for r in rows)
    clean = [r for r in rows if r["planted"] == 0]
    secs = [r["seconds"] for r in rows if "seconds" in r]
    recall = found / planted if planted else 0.0
    precision = correct / comments if comments else 0.0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    return {"files": len(rows), "planted": planted, "found": found, "comments": comments,
            "recall": round(recall, 3), "precision": round(precision, 3), "f1": round(f1, 3),
            "hallucinations": sum(r.get("hallucinations", 0) for r in rows),
            "clean_false_alarms": sum(r["comments"] for r in clean),
            "avg_seconds": round(sum(secs) / len(secs), 1) if secs else 0.0}


def load_cases(only: str | None) -> list[dict]:
    files = sorted((HERE / "dataset").glob("*.json"))
    if not files:
        sys.exit("No dataset. Run: python evals/make_dataset.py")
    cases = [json.loads(p.read_text()) for p in files]
    if only:
        keep = set(only.split(","))
        cases = [c for c in cases if c["id"] in keep]
    return cases


def run_mode(mode: str, cases: list[dict]) -> dict:
    rows = []
    for c in cases:
        try:
            review = MODES[mode](c)
            row = score_case(c, [f.model_dump() for f in review.findings])
            row["seconds"] = review.seconds
        except Exception as e:  # noqa: BLE001
            row = score_case(c, [])
            row["error"] = str(e)[:200]
        rows.append(row)
        status = (f"{row['found']}/{row['planted']} found, {row['false_alarms']} false alarms, "
                  f"{row['hallucinations']} hallucinations")
        print(f"  [{mode}] {c['id']:<18} {status}{'  ERROR ' + row['error'] if 'error' in row else ''}")
    return {"mode": mode, "summary": summarize(rows), "cases": rows}


def table(results: list[dict]) -> str:
    out = ["| Mode | Recall | Precision | F1 | Hallucinations (traps hit) | False alarms on clean files | Avg s/file |",
           "| --- | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for r in results:
        s = r["summary"]
        out.append(f"| {r['mode']} | {s['recall']:.0%} | {s['precision']:.0%} | {s['f1']:.2f} | "
                   f"{s['hallucinations']} | {s['clean_false_alarms']} | {s['avg_seconds']} |")
    return "\n".join(out)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=list(MODES), default="full")
    ap.add_argument("--compare", action="store_true", help="run full, no-critic, single and static-only")
    ap.add_argument("--cases", help="comma-separated case ids")
    args = ap.parse_args()
    cases = load_cases(args.cases)
    modes = ["full", "no-critic", "single", "static-only"] if args.compare else [args.mode]
    print(f"{len(cases)} files, {sum(len(c['bugs']) for c in cases)} planted bugs, model {model_for('specialist')}")
    results = [run_mode(m, cases) for m in modes]
    md = table(results)
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M")
    out = HERE / "results"
    out.mkdir(exist_ok=True)
    meta = {"date": stamp, "models": {r: model_for(r) for r in ("planner", "specialist", "tests", "critic")}}
    (out / f"{stamp}.json").write_text(json.dumps({"meta": meta, "results": results}, indent=2))
    (out / f"{stamp}.md").write_text(f"Models: {meta['models']}\n\n{md}\n")
    print("\n" + md + f"\n\nSaved to evals/results/{stamp}.json and .md")


if __name__ == "__main__":
    main()
