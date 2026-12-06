"""Measures how good the reviewer is, on files with known (planted) bugs.

    python evals/run_evals.py                       # full multi-agent pipeline
    python evals/run_evals.py --mode single         # baseline: one prompt, one call
    python evals/run_evals.py --compare             # full vs no-critic vs single, side by side
    python evals/run_evals.py --cases orders,users  # a subset
    python evals/run_evals.py --models qwen2.5-coder:1.5b,qwen2.5-coder:3b,qwen2.5-coder:7b,routed
                                                    # same files, one model for every agent (or "routed" =
                                                    # the hardware-aware routing); adds speed and memory columns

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
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.graph import Options, run_review, run_single_agent  # noqa: E402
from core.llm import model_for  # noqa: E402

HERE = Path(__file__).parent
REVIEW_MODE = os.getenv("REVIEW_MODE", "standard")
MODES = {
    "full": lambda c: run_review(c["filename"], c["code"], options=Options(mode=REVIEW_MODE)),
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
            "avg_seconds": round(sum(secs) / len(secs), 1) if secs else 0.0,
            "errors": sum(1 for r in rows if "error" in r),
            "tokens_per_s": _rate(rows),
            "peak_vram_mb": _peak(rows, "vram_peak_mb"), "peak_ram_gb": _peak(rows, "ram_peak_gb")}


def _peak(rows, k):
    vals = [r.get("resources", {}).get(k) for r in rows]
    vals = [v for v in vals if v is not None]
    return max(vals) if vals else None  # null = not measured (no nvidia-smi / psutil), never a guess


def _rate(rows):
    toks = sum(r.get("output_tokens", 0) for r in rows)
    secs = sum(r.get("model_seconds", 0) for r in rows)
    return round(toks / secs, 1) if toks and secs else None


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
            row["resources"] = getattr(review, "resources", {}) or {}
            u = getattr(review, "usage", None)
            row["output_tokens"] = getattr(u, "output_tokens", 0) if u else 0
            row["model_seconds"] = getattr(u, "seconds", 0) if u else 0
        except Exception as e:  # noqa: BLE001
            row = score_case(c, [])
            row["error"] = str(e)[:200]
        rows.append(row)
        status = (f"{row['found']}/{row['planted']} found, {row['false_alarms']} false alarms, "
                  f"{row['hallucinations']} hallucinations")
        print(f"  [{mode}] {c['id']:<18} {status}{'  ERROR ' + row['error'] if 'error' in row else ''}")
    return {"mode": mode, "summary": summarize(rows), "cases": rows}


def _fmt(v, unit=""):
    return "n/a" if v is None else f"{v}{unit}"


def table(results: list[dict]) -> str:
    out = ["| Run | Recall | Precision | F1 | Hallucinations | False alarms (clean) | Avg s/file | Tokens/s |"
           " Peak VRAM | Peak RAM | Errors |",
           "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for r in results:
        s = r["summary"]
        out.append(f"| {r.get('label', r['mode'])} | {s['recall']:.0%} | {s['precision']:.0%} | {s['f1']:.2f} | "
                   f"{s['hallucinations']} | {s['clean_false_alarms']} | {s['avg_seconds']} | "
                   f"{_fmt(s.get('tokens_per_s'))} | {_fmt(s.get('peak_vram_mb'), ' MB')} | "
                   f"{_fmt(s.get('peak_ram_gb'), ' GB')} | {s.get('errors', 0)} |")
    return "\n".join(out)


def run_models(models: list[str], mode: str, cases: list[dict]) -> list[dict]:
    """Same cases, same pipeline; only the model changes. Caches are off so every number is a fresh run."""
    from app.config import get_settings
    os.environ["LLM_CACHE"] = "false"
    os.environ["REVIEW_CACHE"] = "false"
    results = []
    for m in models:
        if m == "routed":
            os.environ.pop("MODEL_FORCE", None)
        else:
            os.environ["MODEL_FORCE"] = m
        get_settings.cache_clear()
        print(f"\n== {m} ({mode}, review mode {REVIEW_MODE}) ==")
        r = run_mode(mode, cases)
        r["label"] = f"{m} · {mode}"
        r["model"] = m
        results.append(r)
    os.environ.pop("MODEL_FORCE", None)
    return results


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=list(MODES), default="full")
    ap.add_argument("--compare", action="store_true", help="run full, no-critic, single and static-only")
    ap.add_argument("--cases", help="comma-separated case ids")
    ap.add_argument("--models", help="comma-separated Ollama models to compare (or 'routed'), e.g. "
                                     "qwen2.5-coder:1.5b,qwen2.5-coder:3b,qwen2.5-coder:7b,routed")
    ap.add_argument("--min-recall", type=float, help="exit 1 if any run's recall is below this (0-1)")
    ap.add_argument("--min-precision", type=float, help="exit 1 if any run's precision is below this (0-1)")
    ap.add_argument("--max-hallucinations", type=int, help="exit 1 if any run has more hallucinated findings")
    args = ap.parse_args()
    cases = load_cases(args.cases)
    print(f"{len(cases)} files, {sum(len(c['bugs']) for c in cases)} planted bugs")
    if args.models:
        results = run_models([m.strip() for m in args.models.split(",") if m.strip()], args.mode, cases)
    else:
        modes = ["full", "no-critic", "single", "static-only"] if args.compare else [args.mode]
        results = [run_mode(m, cases) for m in modes]
    md = table(results)
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M")
    out = HERE / "results"
    out.mkdir(exist_ok=True)
    import platform

    from core import resources
    snap = resources.snapshot(include_ollama=False)
    meta = {"date": stamp, "review_mode": REVIEW_MODE, "machine": platform.platform(),
            "gpu": (snap["gpu"] or {}).get("name"), "ram_total_gb": snap["ram_total_gb"],
            "models": {r: model_for(r, REVIEW_MODE) for r in ("planner", "bug", "security", "tests", "critic")},
            "note": "Measured on this machine. n/a = not measured."}
    (out / f"{stamp}.json").write_text(json.dumps({"meta": meta, "results": results}, indent=2))
    (out / f"{stamp}.md").write_text(f"Date: {stamp} · Machine: {meta['machine']} · GPU: {meta['gpu']} · "
                                     f"RAM: {meta['ram_total_gb']} GB · Review mode: {REVIEW_MODE}\n\n{md}\n")
    print("\n" + md + f"\n\nSaved to evals/results/{stamp}.json and .md")
    failures = regressions(results, args.min_recall, args.min_precision, args.max_hallucinations)
    for f in failures:
        print("REGRESSION: " + f)
    return 1 if failures else 0


def regressions(results: list[dict], min_recall=None, min_precision=None, max_hallucinations=None) -> list[str]:
    """Benchmark regression gate (CI): compares measured numbers with fixed thresholds."""
    out = []
    for r in results:
        s, name = r["summary"], r.get("mode") or r.get("model")
        if min_recall is not None and (s.get("recall") or 0) < min_recall:
            out.append(f"{name}: recall {s.get('recall')} < {min_recall}")
        if min_precision is not None and (s.get("precision") or 0) < min_precision:
            out.append(f"{name}: precision {s.get('precision')} < {min_precision}")
        if max_hallucinations is not None and (s.get("hallucinations") or 0) > max_hallucinations:
            out.append(f"{name}: {s.get('hallucinations')} hallucinations > {max_hallucinations}")
    return out


if __name__ == "__main__":
    sys.exit(main())
