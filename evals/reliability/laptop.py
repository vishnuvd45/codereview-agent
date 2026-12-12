"""Laptop measurements of the reliability program: everything that needs the real Qwen models, Ollama and Docker.

    python -m evals.reliability.laptop                       # all three parts (about 1.5-3 hours on a 4 GB GPU)
    python -m evals.reliability.laptop --part latency --runs 30
    python -m evals.reliability.laptop --part tests  [--families 20]
    python -m evals.reliability.laptop --part repair [--split holdout]
    python -m evals.reliability.laptop --quick               # 5 latency runs, 10 families, holdout repairs only

Usually started by scripts\\reliability.ps1, which checks Ollama, the models and Docker first. Writes
evals/results/reliability-laptop-<UTC time>.json (raw rows + summary + hardware line) and prints a summary.

Parts
  latency  Standard review of the reference small file (orders.py, 28 lines) N times, caches OFF. Run 1 starts cold
           (every Ollama model unloaded first); the other runs are warm. Per run: wall time, where the time went
           (model load, generating, waiting for a turn, static tools, sandbox, fix), models used, fallbacks, OOM,
           peak RAM/VRAM, and which of the 4 known orders.py defects were reported (accuracy guard).
           Median and p95 (nearest rank) over all runs and over warm runs; the target is median <= 45 s.
  tests    Generated test validity: the routed test writer writes tests for one file of every test-validity
           family (60 documented functions, 9 languages); every generated test is run against the hidden correct
           implementation. valid = passes there. Validity = valid / all written (tests that do not even load count
           as invalid). Also: how the pipeline's own validator classified them (trusted-set validity).
  repair   The `repair` benchmark with the fix model switched on (the cloud sessions score it without a model).

Nothing is estimated: a part that cannot run says why in the JSON (`skipped`).
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import os
import platform
import statistics
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RESULTS = ROOT / "evals" / "results"
# the 4 defects of orders.py (evals/dataset/orders.json): line -> what a correct finding is about
ORDERS_DEFECTS = {"secret": (3, 3), "division": (7, 7), "sql": (11, 12), "sort": (16, 21)}
ORDERS_WORDS = {"secret": ("secret", "key", "credential", "hardcoded"), "division": ("zero", "divis", "empty"),
                "sql": ("sql", "inject", "query"), "sort": ("sort", "order", "descend", "revers", "most")}


def _env_for_measurement() -> None:
    """Caches off (every run must really run), one model call at a time (the laptop setting)."""
    os.environ["LLM_CACHE"] = "false"
    os.environ["REVIEW_CACHE"] = "false"
    os.environ.setdefault("LLM_MAX_CONCURRENCY", "1")
    from app.config import get_settings
    get_settings.cache_clear()


def percentile(values: list[float], p: float) -> float | None:
    """Nearest-rank percentile (no interpolation): the value at rank ceil(p/100 * n)."""
    if not values:
        return None
    v = sorted(values)
    return v[max(1, math.ceil(p / 100 * len(v))) - 1]


def summary_of(seconds: list[float]) -> dict:
    if not seconds:
        return {"n": 0}
    return {"n": len(seconds), "median_s": round(statistics.median(seconds), 1), "p95_s": percentile(seconds, 95),
            "min_s": round(min(seconds), 1), "max_s": round(max(seconds), 1)}


# ---------------- hardware and preflight ----------------

def hardware() -> dict:
    from app.config import get_settings
    from core import resources, routing
    from core.cache import _ollama_digests, tool_versions
    s = get_settings()
    snap = resources.snapshot(include_ollama=False)
    gpu = snap.get("gpu") or {}
    try:
        import httpx
        ollama_version = httpx.get(f"{s.ollama_base_url}/api/version", timeout=3).json().get("version")
    except Exception:   # noqa: BLE001 - reported as unknown, never guessed
        ollama_version = None
    cpu = platform.processor() or platform.machine()
    tiers = routing.tier_models()
    digests = _ollama_digests(s.ollama_base_url)
    return {"os": platform.platform(), "python": sys.version.split()[0], "cpu": cpu, "cpu_count": os.cpu_count(),
            "ram_total_gb": snap.get("ram_total_gb"), "ram_free_gb_at_start": snap.get("ram_free_gb"),
            "gpu": gpu.get("name"), "vram_total_mb": gpu.get("vram_total_mb"), "vram_free_mb_at_start": gpu.get("vram_free_mb"),
            "ollama": ollama_version, "models": {t: {"name": m, "digest": digests.get(m, "")} for t, m in tiers.items()},
            "sandbox_mode": s.sandbox_mode, "tools": tool_versions(),
            "ram_needed_gb_for_7b": resources.ram_needed_gb(tiers["large"], gpu.get("vram_free_mb"))[0]}


def preflight() -> list[str]:
    from core import sandbox
    from core.llm import check_ollama
    problems = []
    o = check_ollama()
    if not o["reachable"]:
        problems.append(f"Ollama is not reachable ({o.get('error', '')}). Start Ollama and try again.")
    elif o["missing_models"]:
        problems.append("models not pulled: " + ", ".join(o["missing_models"]) + " (ollama pull <name>)")
    if sandbox.sandbox_mode() == "docker" and not sandbox.docker_available():
        problems.append("Docker is not running (the test sandbox needs it). Start Docker Desktop and try again.")
    return problems


def unload_all() -> list[str]:
    """Unloads every model Ollama holds, so the next review starts cold."""
    import httpx

    from app.config import get_settings
    from core import resources
    base = get_settings().ollama_base_url
    names = [m["model"] for m in resources.ollama_loaded() or []]
    for name in names:
        try:
            httpx.post(f"{base}/api/generate", json={"model": name, "keep_alive": 0}, timeout=60)
        except httpx.HTTPError:
            pass
    time.sleep(2)
    return names


# ---------------- part 1: latency ----------------

def orders_code() -> str:
    return json.loads((ROOT / "evals" / "dataset" / "orders.json").read_text(encoding="utf-8"))["code"]


def defects_found(review) -> dict[str, bool]:
    out = {}
    for name, (lo, hi) in ORDERS_DEFECTS.items():
        out[name] = any(lo - 1 <= f.line <= hi + 1 and any(w in (f.title + " " + f.message).lower() for w in ORDERS_WORDS[name])
                        for f in review.findings)
    return out


def latency(runs: int, mode: str = "standard", variant: str = "routed") -> dict:
    from core.graph import Options, run_review
    code = orders_code()
    rows = []
    for i in range(runs):
        unloaded = unload_all() if i == 0 else []
        t = time.perf_counter()
        try:
            review = run_review("orders.py", code, options=Options(mode=mode))
        except Exception as e:   # noqa: BLE001 - a failed run is a result, recorded with its error
            rows.append({"run": i + 1, "start": "cold" if i == 0 else "warm", "seconds": round(time.perf_counter() - t, 1),
                         "failed": str(e)[:300]})
            print(f"  run {i + 1}/{runs}: FAILED {str(e)[:120]}", flush=True)
            continue
        oom = [e for e in review.errors if "out of memory" in e.lower()]
        found = defects_found(review)
        rows.append({
            "run": i + 1, "start": review.phases.get("start") if i else "cold", "unloaded_before": unloaded,
            "seconds": review.seconds, "phases": review.phases, "timings_ms": review.timings,
            "models": review.models, "routing": review.routing, "agents": review.agents_run,
            "fallbacks": [e for e in review.errors if e.startswith("fallback")], "oom": oom,
            "errors": [e for e in review.errors if not e.startswith("fallback")], "tokens": review.tokens,
            "ram_peak_gb": review.resources.get("ram_peak_gb"), "vram_peak_mb": review.resources.get("vram_peak_mb"),
            "findings": len(review.findings), "defects_found": found,
            "tests": {t.name: t.outcome for t in review.tests},
            "fixes": {x.id: x.status for x in review.fixes}})
        print(f"  run {i + 1}/{runs}: {review.seconds:.1f} s ({rows[-1]['start']}) · load {review.phases.get('model_load_s')} s · "
              f"generating {review.phases.get('generating_s')} s · waiting {review.phases.get('turn_wait_s')} s · "
              f"defects {sum(found.values())}/4 · fallbacks {len(rows[-1]['fallbacks'])}", flush=True)
    ok = [r for r in rows if "failed" not in r]
    warm = [r["seconds"] for r in ok if r["start"] != "cold"]
    cold = [r["seconds"] for r in ok if r["start"] == "cold"]
    return {"file": "orders.py (28 lines)", "mode": mode, "variant": variant, "runs": rows,
            "summary": {"all": summary_of([r["seconds"] for r in ok]), "warm": summary_of(warm), "cold": summary_of(cold),
                        "failed_runs": len(rows) - len(ok), "runs_with_oom": sum(bool(r["oom"]) for r in ok),
                        "runs_with_fallback": sum(bool(r["fallbacks"]) for r in ok),
                        "defects_found": {k: f"{sum(r['defects_found'][k] for r in ok)}/{len(ok)}" for k in ORDERS_DEFECTS},
                        "target_median_s": 45}}


# ---------------- part 2: generated test validity ----------------

def _module(filename: str) -> str:
    return filename.replace("\\", "/").rsplit("/", 1)[-1].rsplit(".", 1)[0]


def family_files(limit: int | None) -> list:
    """One file per test-validity family: the defective implementation when there is one (as in a real review)."""
    from evals.reliability.schema import load
    fams: dict[str, object] = {}
    for split in ("dev", "holdout"):
        for c in load("test_validity", split):
            cur = fams.get(c.family)
            if cur is None or (c.implementation == "defective" and cur.implementation != "defective"):
                fams[c.family] = c
    out = sorted(fams.values(), key=lambda c: (c.language != "python", c.family))
    if limit:   # keep the language mix: take from every language in turn
        by: dict[str, list] = {}
        for c in out:
            by.setdefault(c.language, []).append(c)
        mixed = []
        while len(mixed) < limit and any(by.values()):
            for lang in list(by):
                if by[lang] and len(mixed) < limit:
                    mixed.append(by[lang].pop(0))
        out = mixed
    return out


def test_validity(limit: int | None) -> dict:
    from core import fixes, prompts, routing, sandbox, testvalidity
    from core.llm import get_client
    from core.models import TestSuite
    rows = []
    for n, case in enumerate(family_files(limit), 1):
        lang, module = case.language, _module(case.filename)
        if sandbox.mode_for(lang) == "off":
            rows.append({"family": case.family, "language": lang, "skipped": sandbox.why_off(lang)})
            continue
        client = get_client("tests", "standard", routing.risk_of(case.code))
        t = time.perf_counter()
        try:
            suite = client.generate(prompts.test_writer_prompt(case.filename, lang, case.code, None), TestSuite)
        except Exception as e:   # noqa: BLE001 - a failed call is a result
            rows.append({"family": case.family, "language": lang, "model": client.model, "failed": str(e)[:300]})
            continue
        gen_s = round(time.perf_counter() - t, 1)
        written = sandbox.count_tests(suite.tests, lang)
        try:   # ground truth: every generated test against the hidden correct implementation
            ref = sandbox.run_tests_report(case.reference, suite.tests, None, module, language=lang)
            valid = {r.name for r in ref.results if r.ok and r.name not in sandbox.PHASES}
        except RuntimeError as e:
            valid, ref = set(), None
            rows.append({"family": case.family, "language": lang, "model": client.model, "sandbox_error": str(e)[:200]})
        try:   # what the pipeline itself made of them (validator + run + classification, no judge)
            run = testvalidity.run_validated(case.code, suite.tests, lang, None, module, fixes.sort_direction_repair(case.code, lang))
            outcomes = {r.name: r.outcome for r in run.results if r.name not in sandbox.PHASES}
        except RuntimeError:
            outcomes = {}
        trusted = [k for k, v in outcomes.items() if v in ("passed", "source_bug")]
        rows.append({"family": case.family, "language": lang, "implementation": case.implementation,
                     "model": client.model, "fallbacks": list(getattr(client, "fallbacks", [])), "generate_s": gen_s,
                     "written": written, "valid": len(valid), "valid_names": sorted(valid),
                     "outcomes": outcomes, "trusted": len(trusted), "trusted_valid": sum(t in valid for t in trusted),
                     "source_bug_claims": sum(v == "source_bug" for v in outcomes.values()),
                     "source_bug_valid": sum(v == "source_bug" and k in valid for k, v in outcomes.items()),
                     "ref_loaded": bool(ref and any(r.name not in sandbox.PHASES for r in ref.results))})
        r = rows[-1]
        print(f"  {n}: {case.family} [{lang}] {r['valid']}/{written} valid · trusted {r['trusted_valid']}/{r['trusted']} · "
              f"{gen_s} s · {client.model}", flush=True)
    done = [r for r in rows if "written" in r]
    written = sum(r["written"] for r in done)
    valid = sum(min(r["valid"], r["written"]) for r in done)
    trusted = sum(r["trusted"] for r in done)
    return {"rows": rows, "summary": {
        "families": len(done), "skipped": sum("skipped" in r for r in rows), "failed_calls": sum("failed" in r for r in rows),
        "generated_test_validity": f"{valid}/{written}" + (f" ({100 * valid / written:.1f}%)" if written else ""),
        "trusted_set_validity": f"{sum(r['trusted_valid'] for r in done)}/{trusted}",
        "source_bug_claims_valid": f"{sum(r['source_bug_valid'] for r in done)}/{sum(r['source_bug_claims'] for r in done)}",
        "target": "generated test validity >= 98%"}}


# ---------------- part 3: repairs with the fix model ----------------

def repair(split: str) -> dict:
    from evals.reliability import score_repair
    from evals.reliability.schema import load
    cases = load("repair", split)
    rows = []
    for n, case in enumerate(cases, 1):
        t = time.perf_counter()
        try:
            row = score_repair.run_case(case, use_model=True)
        except Exception as e:   # noqa: BLE001
            row = {"case": case.id, "split": case.split, "eligible": case.expected["action"] == "fix", "status": "error",
                   "abstained": False, "source": "", "hidden_pass": False, "verified_correct": False, "diff": "",
                   "should_abstain": case.expected["action"] != "fix", "pattern": case.category, "reason": str(e)[:200]}
        row["seconds"] = round(time.perf_counter() - t, 1)
        rows.append(row)
        print(f"  {n}/{len(cases)} {case.id}: {row['status']} · hidden {'pass' if row['hidden_pass'] else 'fail'} · {row['seconds']} s",
              flush=True)
    metrics = score_repair.metrics_of(rows)
    groups = {"all": rows} | {s: [r for r in rows if r["split"] == s] for s in ("dev", "holdout")}
    return {"split": split, "rows": [{k: v for k, v in r.items() if k != "diff"} for r in rows],
            "metrics": {g: {k: str(v) for k, v in score_repair.metrics_of(rs).items()} for g, rs in groups.items()},
            "summary": {k: str(v) for k, v in metrics.items()}}


# ---------------- main ----------------

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--part", choices=["all", "latency", "tests", "repair"], default="all")
    ap.add_argument("--runs", type=int, default=30)
    ap.add_argument("--families", type=int, default=0, help="limit the test-validity part (0 = all 60)")
    ap.add_argument("--split", choices=["all", "dev", "holdout"], default="all", help="repair cases")
    ap.add_argument("--compare-3b", type=int, default=0, metavar="N",
                    help="also N latency runs with every agent on 3B (MODEL_FORCE), to compare speed and defects found")
    ap.add_argument("--quick", action="store_true", help="5 latency runs, 10 families, holdout repairs")
    ap.add_argument("--out")
    args = ap.parse_args(argv)
    if args.quick:
        args.runs, args.families, args.split = min(args.runs, 5), args.families or 10, "holdout"
    os.chdir(ROOT)
    sys.path.insert(0, str(ROOT))
    _env_for_measurement()
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d-%H%M")
    out = Path(args.out) if args.out else RESULTS / f"reliability-laptop-{stamp}.json"
    from evals.reliability.score import commit
    result: dict = {"benchmark": "laptop", "commit": commit(), "date": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
                    "args": vars(args), "hardware": hardware(), "parts": {}}
    problems = preflight()
    if problems:
        result["skipped"] = problems
        print("Cannot measure:\n  " + "\n  ".join(problems))
        out.write_text(json.dumps(result, indent=1) + "\n", encoding="utf-8")
        return 2
    with tempfile.TemporaryDirectory(prefix="cra-laptop-") as cache_dir:
        os.environ["CACHE_DIR"] = cache_dir   # nothing from earlier runs can be replayed
        from app.config import get_settings
        get_settings.cache_clear()
        if args.part in ("all", "latency"):
            print(f"[1/3] latency: {args.runs} standard reviews of orders.py (run 1 cold)", flush=True)
            result["parts"]["latency"] = latency(args.runs)
            _save(out, result)
            if args.compare_3b:
                from core import routing
                os.environ["MODEL_FORCE"] = routing.tier_models()["medium"]
                print(f"      compare: {args.compare_3b} runs with every agent on {os.environ['MODEL_FORCE']}", flush=True)
                result["parts"]["latency_3b_only"] = latency(args.compare_3b, variant="3b-only")
                del os.environ["MODEL_FORCE"]
                _save(out, result)
        if args.part in ("all", "tests"):
            print("[2/3] generated test validity (test writer of standard mode)", flush=True)
            result["parts"]["test_validity"] = test_validity(args.families or None)
            _save(out, result)
        if args.part in ("all", "repair"):
            print(f"[3/3] repair benchmark with the fix model ({args.split})", flush=True)
            result["parts"]["repair"] = repair(args.split)
            _save(out, result)
    print("\n" + report(result))
    print(f"\nWritten: {out.relative_to(ROOT) if out.is_relative_to(ROOT) else out}")
    return 0


def _save(out: Path, result: dict) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, indent=1, default=str) + "\n", encoding="utf-8")


def report(result: dict) -> str:
    h = result["hardware"]
    lines = [f"Hardware: {h.get('gpu') or 'no GPU'} ({h.get('vram_total_mb')} MB VRAM) · {h.get('ram_total_gb')} GB RAM "
             f"({h.get('ram_free_gb_at_start')} free at start) · {h.get('cpu')} · {h.get('os')} · Ollama {h.get('ollama')}"]
    for key, part in result["parts"].items():
        s = part.get("summary", {})
        if key.startswith("latency"):
            lines.append(f"{key}: all {s['all']} · warm {s['warm']} · cold {s['cold']} · OOM runs {s['runs_with_oom']} · "
                         f"fallback runs {s['runs_with_fallback']} · failed {s['failed_runs']} · defects found {s['defects_found']}")
        else:
            lines.append(f"{key}: " + " · ".join(f"{k} {v}" for k, v in s.items()))
    return "\n".join(lines)


if __name__ == "__main__":
    raise SystemExit(main())
