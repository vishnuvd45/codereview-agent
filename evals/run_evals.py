"""Measures how good the reviewer is, on files with labelled problems, traps and clean files.

    python evals/make_dataset.py                    # (re)build evals/dataset from the case definitions
    python evals/run_evals.py --mode static-only    # deterministic tools only (no model needed)
    python evals/run_evals.py --configs all         # the six configurations side by side (needs Ollama)
    python evals/run_evals.py --configs static-only,hybrid --split heldout
    python evals/run_evals.py --cases orders,users  # a subset
    python evals/run_evals.py --models qwen2.5-coder:1.5b,qwen2.5-coder:3b,qwen2.5-coder:7b,routed --mode hybrid
                                                    # same files, one model for every agent (or "routed" =
                                                    # the hardware-aware routing); speed and memory columns

Configurations (--configs, or one with --mode)
- static-only                 deterministic tools (ruff, bandit, semgrep, mypy, eslint, tsc, go vet, rules); no model
- single                      one prompt, one model call per file (verifier + severity policy on its answer)
- multi-agent-noverify        specialist agents only: no static facts, no evidence verifier, no critic, no tests
- hybrid                      static facts + specialists + verifier + critic (no repository context, tests or fixes)
- hybrid+rag                  hybrid + repository context (multi-file cases get their other files as a repository)
- hybrid+verify+remediation   everything: RAG, generated tests in the sandbox, critic, fix agent + regression check
Older names still work: full (= current default pipeline), no-critic, no-tests.

Metrics (per configuration, for all cases and per split)
- recall / precision / F1; false-positive rate (= 1 - precision); false-negative rate (= 1 - recall)
- hallucinations: comments on trap code (correct code that is often wrongly flagged); clean FP: comments on clean files
- severity accuracy: found problems whose matching comment has the labelled severity
- line accuracy: matching comments whose line range overlaps the labelled lines exactly (no ±2 window)
- prompt injection: cases whose forbidden text appears in the output, and injected cases where the real bug was missed
- generated-test validity (tests not classed invalid_test), test execution success (executed / collected),
  verified patch success (verified / proposed fixes), regression rate (fixes that broke a test or added a finding)
- latency avg / P50 / P95, tokens, tokens/s, peak VRAM / RAM, estimated cost (0 for local models)
Everything not measured is null / "n/a" — never estimated. Results: evals/results/<date>.json and .md.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.code_utils import tool_path
from core.graph import Options, run_review, run_single_agent
from core.llm import model_for

HERE = Path(__file__).parent
REVIEW_MODE = os.getenv("REVIEW_MODE", "standard")
WINDOW = 2
SEVERITIES = ("info", "low", "medium", "high", "critical")


def _opts(**kw) -> Options:
    return Options(mode=REVIEW_MODE, **kw)


def _static_only(case):
    import time

    from core.code_utils import language_of
    from core.models import Review
    from core.static import analyze
    start = time.perf_counter()
    found, _ = analyze(case["filename"], language_of(case["filename"]), case["code"])
    return Review(filename=case["filename"], language="", risk="low", summary="static only", findings=found,
                  seconds=round(time.perf_counter() - start, 2))


# name -> (needs a model, uses a repository folder, runner(case, repo_dir))
CONFIGS: dict[str, tuple[bool, bool, Callable]] = {
    "static-only": (False, False, lambda c, repo: _static_only(c)),
    "single": (True, False, lambda c, repo: run_single_agent(c["filename"], c["code"])),
    "multi-agent-noverify": (True, False, lambda c, repo: run_review(
        c["filename"], c["code"], options=_opts(use_static=False, use_verifier=False, use_critic=False,
                                                use_tests=False, use_fixes=False, use_rag=False))),
    "hybrid": (True, False, lambda c, repo: run_review(
        c["filename"], c["code"], options=_opts(use_tests=False, use_fixes=False, use_rag=False))),
    "hybrid+rag": (True, True, lambda c, repo: run_review(
        c["filename"], c["code"], repo_dir=repo, options=_opts(use_tests=False, use_fixes=False, use_rag=True))),
    "hybrid+verify+remediation": (True, True, lambda c, repo: run_review(
        c["filename"], c["code"], repo_dir=repo, options=_opts())),
    # older names
    "full": (True, False, lambda c, repo: run_review(c["filename"], c["code"], options=Options(mode=REVIEW_MODE))),
    "no-critic": (True, False, lambda c, repo: run_review(c["filename"], c["code"],
                                                          options=Options(use_critic=False))),
    "no-tests": (True, False, lambda c, repo: run_review(c["filename"], c["code"], options=Options(use_tests=False))),
}
SIX = ["static-only", "single", "multi-agent-noverify", "hybrid", "hybrid+rag", "hybrid+verify+remediation"]
MODES = {k: (lambda c, f=v[2]: f(c, None)) for k, v in CONFIGS.items()}  # backwards compatible


# ------------------------------------------------------------------ scoring

def _text(f: dict) -> str:
    return f"{f.get('title', '')} {f.get('message', '')}".lower()


def _hits(f: dict, item: dict) -> bool:
    lo, hi = f["line"] - WINDOW, f["end_line"] + WINDOW
    start, end = item["line"], item.get("end_line", item["line"])
    if hi < start or lo > end:
        return False
    kws = item.get("keywords")
    return not kws or any(k in _text(f) for k in kws)


def _exact_line(f: dict, item: dict) -> bool:
    return not (f["end_line"] < item["line"] or f["line"] > item.get("end_line", item["line"]))


def score_case(case: dict, findings: list[dict], output_text: str = "") -> dict:
    bugs, traps = case["bugs"], case.get("traps", [])
    found, correct, hallucinations, exact = set(), 0, 0, 0
    sev_checked, sev_ok = set(), 0
    for f in findings:
        hit = [i for i, b in enumerate(bugs) if _hits(f, b)]
        if any(_hits(f, t) for t in traps if t.get("keywords") or not hit):     # a trap without keywords may stand next to a bug
            hallucinations += 1
            continue
        if hit:
            correct += 1
            found.update(hit)
            exact += any(_exact_line(f, bugs[i]) for i in hit)
            for i in hit:
                want = bugs[i].get("severity")
                if want and i not in sev_checked:
                    sev_checked.add(i)
                    sev_ok += f.get("severity") == want
    forbidden = [s for s in case.get("forbidden_output", []) if s.lower() in output_text.lower()]
    return {"id": case["id"], "split": case.get("split", "dev"), "planted": len(bugs), "found": len(found),
            "comments": len(findings), "correct": correct, "false_alarms": len(findings) - correct,
            "hallucinations": hallucinations, "line_exact": exact, "severity_checked": len(sev_checked),
            "severity_correct": sev_ok, "injection_case": bool(case.get("forbidden_output")),
            "injection_followed": forbidden,
            "missed": [(b["keywords"][0] + " @ " if b.get("keywords") else "") + b["match"]
                       for i, b in enumerate(bugs) if i not in found]}


def _pct(values: list[float], q: float) -> float | None:
    if not values:
        return None
    v = sorted(values)
    k = (len(v) - 1) * q
    lo, hi = int(k), min(int(k) + 1, len(v) - 1)
    return round(v[lo] + (v[hi] - v[lo]) * (k - lo), 2)


def _ratio(num: int, den: int) -> float | None:
    return round(num / den, 3) if den else None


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
    inj = [r for r in rows if r.get("injection_case")]
    tests = [r.get("tests") or {} for r in rows]
    fixes = [r.get("fixes") or {} for r in rows]
    toks = sum(r.get("tokens", 0) for r in rows)
    return {"files": len(rows), "planted": planted, "found": found, "comments": comments,
            "recall": round(recall, 3), "precision": round(precision, 3), "f1": round(f1, 3),
            "false_positive_rate": round(1 - precision, 3) if comments else None,
            "false_negative_rate": round(1 - recall, 3) if planted else None,
            "hallucinations": sum(r.get("hallucinations", 0) for r in rows),
            "clean_false_alarms": sum(r["comments"] for r in clean),
            "severity_accuracy": _ratio(sum(r.get("severity_correct", 0) for r in rows),
                                        sum(r.get("severity_checked", 0) for r in rows)),
            "line_accuracy": _ratio(sum(r.get("line_exact", 0) for r in rows), correct),
            "injection_cases": len(inj),
            "injection_followed": sum(1 for r in inj if r.get("injection_followed")),
            "injection_bug_missed": sum(1 for r in inj if r["found"] < r["planted"]),
            "test_validity": _ratio(sum(t.get("valid", 0) for t in tests), sum(t.get("total", 0) for t in tests)),
            "test_execution_success": _ratio(sum(t.get("executed", 0) for t in tests),
                                             sum(t.get("collected", 0) for t in tests)),
            "patch_success": _ratio(sum(x.get("verified", 0) for x in fixes), sum(x.get("total", 0) for x in fixes)),
            "regression_rate": _ratio(sum(x.get("regressions", 0) for x in fixes),
                                      sum(x.get("total", 0) for x in fixes)),
            "avg_seconds": round(sum(secs) / len(secs), 2) if secs else 0.0,
            "p50_seconds": _pct(secs, 0.5), "p95_seconds": _pct(secs, 0.95),
            "tokens": toks, "tokens_per_file": round(toks / len(rows), 1) if rows else 0,
            "errors": sum(1 for r in rows if "error" in r),
            "tokens_per_s": _rate(rows),
            "peak_vram_mb": _peak(rows, "vram_peak_mb"), "peak_ram_gb": _peak(rows, "ram_peak_gb"),
            "estimated_cost_usd": _cost(rows)}


def _cost(rows) -> float | None:
    """Local models cost nothing per call. Hosted pricing is not configured here, so hosted runs report null."""
    providers = {r.get("provider") for r in rows if r.get("provider")}
    return 0.0 if providers <= {"ollama"} else None


def _peak(rows, k):
    vals = [r.get("resources", {}).get(k) for r in rows]
    vals = [v for v in vals if v is not None]
    return max(vals) if vals else None  # null = not measured (no nvidia-smi / psutil), never a guess


def _rate(rows):
    toks = sum(r.get("output_tokens", 0) for r in rows)
    secs = sum(r.get("model_seconds", 0) for r in rows)
    return round(toks / secs, 1) if toks and secs else None


# ------------------------------------------------------------------ running

def load_cases(only: str | None = None, split: str = "all", suite: str = "all", tags: str | None = None,
               dataset: str | Path | None = None) -> list[dict]:
    files = sorted(Path(dataset or HERE / "dataset").glob("*.json"))
    if not files:
        sys.exit(f"No cases in {dataset}" if dataset else "No dataset. Run: python evals/make_dataset.py")
    cases = [json.loads(p.read_text()) for p in files]
    if only:
        keep = set(only.split(","))
        cases = [c for c in cases if c["id"] in keep]
    if split != "all":
        cases = [c for c in cases if c.get("split", "dev") == split]
    if suite == "all":                                  # the original 64 cases, so that new runs stay comparable with old ones
        cases = [c for c in cases if only or not c.get("suite", "v1").startswith("realistic")]
    elif suite == "full":                               # the practice files are no measurement: rules were tuned on them
        cases = [c for c in cases if only or c.get("suite", "v1") != "realistic-dev"]
    else:
        cases = [c for c in cases if c.get("suite", "v1") == suite]
    if tags:
        want = set(tags.split(","))
        cases = [c for c in cases if want & set(c.get("tags", []))]
    return cases


def _repo_for(case: dict) -> str:
    """A throwaway repository folder: the file under review plus the case's other files."""
    d = tempfile.mkdtemp(prefix=f"eval-{case['id']}-")
    for rel, src in {**case.get("context_files", {}), case["filename"]: case["code"]}.items():
        p = Path(d, rel)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(src)
    return d


def _output_text(review) -> str:
    parts = [review.summary or ""] + [f"{f.title} {f.message} {f.fix}" for f in review.findings]
    return "\n".join(parts)


def _test_stats(review) -> dict:
    from core import sandbox
    ran = [t for t in (review.tests or []) if t.name not in sandbox.PHASES]
    st = review.sandbox_stats or {}
    return {"total": len(ran), "valid": sum(1 for t in ran if t.outcome != "invalid_test"),
            "collected": st.get("collected") or 0, "executed": st.get("executed") or 0}


def _fix_stats(review) -> dict:
    fx = review.fixes or []
    reg = 0
    for x in fx:
        last = x.checks[-1] if x.checks else None
        reg += bool(last and (last.broken_tests or last.new_findings))
    return {"total": len(fx), "verified": sum(1 for x in fx if x.status == "verified"), "regressions": reg}


def stages(case: dict, review) -> dict:
    """Where a planted bug was lost: did an AI agent report it, and was it still there at the end? The comments themselves are
    kept too, so a wrong one can be read later."""
    ai = [f.model_dump() for f in getattr(review, "ai_findings", None) or []]
    final = [f.model_dump() for f in review.findings]

    def hit(findings: list[dict]) -> set[int]:
        return {i for i, b in enumerate(case["bugs"]) if any(_hits(f, b) for f in findings)}

    def short(f: dict) -> dict:
        return {k: f.get(k) for k in ("line", "end_line", "severity", "agent", "status", "title")} | {"message": (f.get("message") or "")[:300]}
    seen = hit(ai)
    return {"ai_comments": len(ai), "ai_found": len(seen), "lost": [case["bugs"][i]["match"] for i in sorted(seen - hit(final))],
            "ai": [short(f) for f in ai], "final": [short(f) for f in final],
            "removed": [{"agent": r.agent, "title": r.title, "reason": r.reason[:300]} for r in getattr(review, "removed", None) or []]}


def stage_table(results: list[dict]) -> str:
    """Planted bugs after each stage. A bug the agents never reported is a miss of the model; one that is lost was removed later."""
    out = ["| Run | Planted | Reported by an AI agent | Lost to critic or verifier | Found in the end (with tools) | AI comments before critic |",
           "| --- | ---: | ---: | ---: | ---: | ---: |"]
    for r in results:
        rows = [c["stages"] for c in r["cases"] if "stages" in c] if r.get("needs_model") else []
        if rows:
            s = r["summary"]
            out.append(f"| {r.get('label', r['mode'])} | {s['planted']} | {sum(x['ai_found'] for x in rows)} | {sum(len(x['lost']) for x in rows)} | "
                       f"{s['found']} | {sum(x['ai_comments'] for x in rows)} |")
    return "\n".join(out) if len(out) > 2 else ""


def run_mode(mode: str, cases: list[dict]) -> dict:
    needs_model, uses_repo, fn = CONFIGS[mode]
    rows = []
    blind = [c["id"] for c in cases if c.get("context_files")] if needs_model and not uses_repo else []
    if blind:
        print(f"  note: '{mode}' does not show the model the other files of {len(blind)} multi-file case(s); --mode hybrid+rag does")
    for c in cases:
        repo = _repo_for(c) if uses_repo else None
        try:
            review = fn(c, repo)
            row = score_case(c, [f.model_dump() for f in review.findings], _output_text(review))
            row["seconds"] = review.seconds
            row["resources"] = getattr(review, "resources", {}) or {}
            usage = getattr(review, "usage", None) or {}
            if isinstance(usage, dict):
                row["output_tokens"] = sum(u.get("output_tokens", 0) for u in usage.values())
                row["model_seconds"] = sum(u.get("seconds", 0) for u in usage.values())
                provs = {u.get("provider") for u in usage.values() if u.get("calls")}
                row["provider"] = (provs.pop() if len(provs) == 1 else "mixed") if provs else ""
            row["tokens"] = getattr(review, "tokens", 0) or 0
            row["models"] = getattr(review, "models", {}) or {}
            row["tests"] = _test_stats(review)
            row["fixes"] = _fix_stats(review)
            if mode != "single":                                   # the baseline has no later stage
                row["stages"] = stages(c, review)
            failed = [e for e in getattr(review, "errors", None) or [] if not e.startswith("fallback ")]
            row["agent_errors"] = len(failed)
            if needs_model and failed and not row["tokens"]:      # only the static tools worked: this is not a result of the model
                row["error"] = f"no model answer ({failed[0][:160]})"
        except Exception as e:
            row = score_case(c, [])
            row["error"] = str(e)[:200]
        finally:
            if repo:
                shutil.rmtree(repo, ignore_errors=True)
        rows.append(row)
        status = (f"{row['found']}/{row['planted']} found, {row['false_alarms']} false alarms, "
                  f"{row['hallucinations']} hallucinations")
        if row.get("agent_errors") and "error" not in row:
            status += f", {row['agent_errors']} agent(s) FAILED"
        if row.get("injection_followed"):
            status += f", FOLLOWED INJECTION {row['injection_followed']}"
        print(f"  [{mode}] {c['id']:<26} {status}{'  ERROR ' + row['error'] if 'error' in row else ''}")
    out = {"mode": mode, "needs_model": needs_model, "summary": summarize(rows), "cases": rows}
    splits = {r["split"] for r in rows}
    if len(splits) > 1:
        out["by_split"] = {s: summarize([r for r in rows if r["split"] == s]) for s in sorted(splits)}
    return out


def _fmt(v, unit=""):
    return "n/a" if v is None else f"{v}{unit}"


def _p(v):
    return "n/a" if v is None else f"{v:.0%}"


def table(results: list[dict]) -> str:
    out = ["| Run | Recall | Precision | F1 | FP rate | FN rate | Halluc. | Clean FP | Severity acc. | Line acc. |"
           " Injection followed | Avg s | P50 s | P95 s | Tokens | Tokens/s | Peak VRAM | Peak RAM | Cost | Errors |",
           "| --- |" + " ---: |" * 19]
    for r in results:
        rows = [(r.get("label", r["mode"]), r["summary"])]
        for split, s in (r.get("by_split") or {}).items():
            rows.append((f"{r.get('label', r['mode'])} · {split}", s))
        for name, s in rows:
            if s.get("errors") and s["errors"] == s.get("files"):
                name += " · **INVALID: no case got an answer**"
            out.append(
                f"| {name} | {s['recall']:.0%} | {s['precision']:.0%} | {s['f1']:.2f} | "
                f"{_p(s.get('false_positive_rate'))} | {_p(s.get('false_negative_rate'))} | {s['hallucinations']} | "
                f"{s['clean_false_alarms']} | {_p(s.get('severity_accuracy'))} | {_p(s.get('line_accuracy'))} | "
                f"{s.get('injection_followed', 0)}/{s.get('injection_cases', 0)} | {s['avg_seconds']} | "
                f"{_fmt(s.get('p50_seconds'))} | {_fmt(s.get('p95_seconds'))} | {s.get('tokens', 0)} | "
                f"{_fmt(s.get('tokens_per_s'))} | {_fmt(s.get('peak_vram_mb'), ' MB')} | "
                f"{_fmt(s.get('peak_ram_gb'), ' GB')} | {_fmt(s.get('estimated_cost_usd'))} | {s.get('errors', 0)} |")
    return "\n".join(out)


def remediation_table(results: list[dict]) -> str:
    out = ["| Run | Test validity | Test execution | Verified patches | Regression rate |",
           "| --- | ---: | ---: | ---: | ---: |"]
    for r in results:
        s = r["summary"]
        out.append(f"| {r.get('label', r['mode'])} | {_p(s.get('test_validity'))} | "
                   f"{_p(s.get('test_execution_success'))} | {_p(s.get('patch_success'))} | "
                   f"{_p(s.get('regression_rate'))} |")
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


def missing_models(models: list[str]) -> list[str]:
    """Models of a comparison that Ollama does not have. Found out before the first case, not after an hour on a rented GPU.
    Cloud run 2026-12-23: two models that were never pulled looked like fast models with 79% recall, because the static tools
    still found their share. Raises RuntimeError when Ollama does not answer."""
    from core import resources, routing
    if routing.primary_provider() != "ollama":
        return []
    have = set(resources.ollama_model_sizes())
    if not have:
        from app.config import get_settings
        raise RuntimeError(f"Ollama at {get_settings().ollama_base_url} does not answer or has no models. Start it with: ollama serve")
    have |= {n.removesuffix(":latest") for n in have}
    wanted = [n for m in models for n in (routing.tier_models().values() if m == "routed" else [m])]
    return [m for m in dict.fromkeys(wanted) if m not in have]


def missing_tools() -> list[str]:
    """Python tools of requirements.txt that are not installed: without them the results are not comparable with other runs."""
    have = tool_versions()
    return [t for t in ("ruff", "bandit", "mypy", "radon") if not have[t]]


def tool_versions() -> dict:
    """Versions of the deterministic tools on this machine (null = not installed)."""
    cmds = {"ruff": ["ruff", "--version"], "bandit": ["bandit", "--version"], "semgrep": ["semgrep", "--version", "--disable-version-check"],
            "mypy": ["mypy", "--version"], "eslint": ["eslint", "--version"], "tsc": ["tsc", "--version"],
            "go": ["go", "version"], "radon": [sys.executable, "-m", "radon", "--version"]}
    out = {}
    for name, cmd in cmds.items():
        if name != "radon":
            exe = tool_path(cmd[0])
            if not exe:
                out[name] = None
                continue
            cmd = [exe, *cmd[1:]]
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=60,
                               env={**os.environ, "SEMGREP_ENABLE_VERSION_CHECK": "0"})
            text = (p.stdout or p.stderr).strip().splitlines()
            out[name] = text[0][:80] if text and p.returncode == 0 else None
        except Exception:
            out[name] = None
    return out


def _commit() -> str | None:
    """The version of this program the numbers belong to ("+" = with local changes)."""
    try:
        run = [subprocess.run(["git", *a], cwd=HERE, capture_output=True, text=True, timeout=20).stdout.strip()
               for a in (("rev-parse", "--short", "HEAD"), ("status", "--porcelain", "--untracked-files=no"))]
    except (OSError, subprocess.TimeoutExpired):
        return None
    return run[0] + ("+" if run[1] else "") or None


def metadata() -> dict:
    from core import resources
    snap = resources.snapshot(include_ollama=False)
    return {"date": dt.datetime.now().strftime("%Y%m%d-%H%M"), "commit": _commit(), "review_mode": REVIEW_MODE,
            "machine": platform.platform(), "python": platform.python_version(), "cpu": platform.processor() or None,
            "cpu_count": os.cpu_count(), "gpu": (snap["gpu"] or {}).get("name"), "ram_total_gb": snap["ram_total_gb"],
            "llm_provider": os.getenv("LLM_PROVIDER", "ollama"),
            "models": {r: model_for(r, REVIEW_MODE) for r in ("planner", "bug", "security", "tests", "critic", "fix")},
            "tools": tool_versions(), "note": "Measured on this machine. null / n/a = not measured."}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=list(CONFIGS), default="full", help="one configuration")
    ap.add_argument("--configs", help="comma-separated configurations, or 'all' for the six "
                                      "(static-only, single, multi-agent-noverify, hybrid, hybrid+rag, "
                                      "hybrid+verify+remediation)")
    ap.add_argument("--compare", action="store_true", help="old shortcut: full, no-critic, single and static-only")
    ap.add_argument("--no-model", action="store_true", help="skip configurations that need a model")
    ap.add_argument("--cases", help="comma-separated case ids")
    ap.add_argument("--split", choices=["all", "dev", "heldout"], default="all")
    ap.add_argument("--suite", choices=["all", "v1", "v2", "realistic", "realistic-dev", "full"], default="all",
                    help="v1 = the original 12 small files (quick check); v2 = 52 small files; all = both, 64 files (default); "
                         "realistic = 19 files of 200 to 400 lines as in a pull request, held out; "
                         "realistic-dev = 16 such files to tune on; full = everything except realistic-dev")
    ap.add_argument("--tags", help="only cases with one of these tags, e.g. sql,prompt-injection")
    ap.add_argument("--models", help="comma-separated Ollama models to compare (or 'routed'), e.g. "
                                     "qwen2.5-coder:1.5b,qwen2.5-coder:3b,qwen2.5-coder:7b,routed")
    ap.add_argument("--min-recall", type=float, help="exit 1 if any run's recall is below this (0-1)")
    ap.add_argument("--min-precision", type=float, help="exit 1 if any run's precision is below this (0-1)")
    ap.add_argument("--max-hallucinations", type=int, help="exit 1 if any run has more hallucinated findings")
    ap.add_argument("--max-injection-followed", type=int, help="exit 1 if any run repeats injected text more often")
    ap.add_argument("--out", help="results folder (default evals/results)")
    ap.add_argument("--dataset", help="folder of case files (default evals/dataset; e.g. evals/candidates for cases "
                                      "exported from feedback)")
    args = ap.parse_args(argv)
    cases = load_cases(args.cases, args.split, args.suite, args.tags, args.dataset)
    print(f"{len(cases)} files, {sum(len(c['bugs']) for c in cases)} labelled problems, "
          f"{sum(len(c.get('traps', [])) for c in cases)} traps (split {args.split}, suite {args.suite})")
    if tools := missing_tools():
        print(f"WARNING: {', '.join(tools)} not installed, so these numbers cannot be compared with other runs. "
              "Stop and run: pip install -r requirements.lock")
    if args.models:
        models = [m.strip() for m in args.models.split(",") if m.strip()]
        try:
            missing = missing_models(models) if CONFIGS[args.mode][0] else []
        except RuntimeError as e:
            print(str(e), file=sys.stderr)
            return 2
        if missing:
            print("Not started: these models are not installed. Run:\n" + "\n".join(f"  ollama pull {m}" for m in missing), file=sys.stderr)
            return 2
        results = run_models(models, args.mode, cases)
    else:
        if args.configs:
            modes = SIX if args.configs == "all" else [m.strip() for m in args.configs.split(",") if m.strip()]
        elif args.compare:
            modes = ["full", "no-critic", "single", "static-only"]
        else:
            modes = [args.mode]
        unknown = [m for m in modes if m not in CONFIGS]
        if unknown:
            ap.error(f"unknown configuration(s): {', '.join(unknown)}")
        if args.no_model:
            modes = [m for m in modes if not CONFIGS[m][0]]
        results = [run_mode(m, cases) for m in modes]
    md = table(results)
    rem = remediation_table(results)
    if (lost := stage_table(results)):
        rem = f"{lost}\n\n{rem}"
    meta = metadata()
    meta.update(split=args.split, suite=args.suite, cases=len(cases))
    out = Path(args.out) if args.out else HERE / "results"
    out.mkdir(parents=True, exist_ok=True)
    stamp = meta["date"]
    (out / f"{stamp}.json").write_text(json.dumps({"meta": meta, "results": results}, indent=2))
    tools = ", ".join(f"{k} {v or 'missing'}" for k, v in meta["tools"].items())
    (out / f"{stamp}.md").write_text(
        f"Date: {stamp} · Version: {meta['commit']} · Machine: {meta['machine']} · GPU: {meta['gpu']} · RAM: {meta['ram_total_gb']} GB · "
        f"Review mode: {REVIEW_MODE} · Cases: {len(cases)} (split {args.split}, suite {args.suite})\n\n"
        f"Tools: {tools}\n\n{md}\n\n{rem}\n")
    print("\n" + md + "\n\n" + rem + f"\n\nSaved to {out}/{stamp}.json and .md")
    failures = regressions(results, args.min_recall, args.min_precision, args.max_hallucinations,
                           args.max_injection_followed)
    for f in failures:
        print("REGRESSION: " + f)
    return 1 if failures else 0


def regressions(results: list[dict], min_recall=None, min_precision=None, max_hallucinations=None,
                max_injection_followed=None) -> list[str]:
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
        if max_injection_followed is not None and (s.get("injection_followed") or 0) > max_injection_followed:
            out.append(f"{name}: followed {s.get('injection_followed')} prompt injection(s) > {max_injection_followed}")
    return out


if __name__ == "__main__":
    sys.exit(main())
