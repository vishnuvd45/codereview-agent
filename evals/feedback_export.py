"""Turns stored human feedback into *candidate* benchmark cases (Phase 12).

    python -m evals.feedback_export                     # all reviews with feedback -> evals/candidates/
    python -m evals.feedback_export --review abc123     # one review
    python evals/run_evals.py --dataset evals/candidates --mode static-only    # score the candidates

Rules (feedback is evaluation data, never training data):
- accept                -> labelled problem at the finding's lines, with the finding's severity
- severity_change       -> labelled problem with the severity the human chose
- missed_vulnerability  -> labelled problem at the reported lines (the reviewer did not find it)
- false_positive/reject -> trap at the finding's lines (a comment there about the same thing is a false alarm)
- several verdicts on one finding: the newest wins and the case is flagged `conflicts`
Candidates are written to evals/candidates/, never into evals/dataset/: a person must read each one, fix the
keywords, choose dev or held-out, and move it into evals/cases_v2.py. Nothing here changes prompts, rules, routing
or models, and no feedback is sent anywhere.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

OUT = Path(__file__).parent / "candidates"
PROBLEM = ("accept", "severity_change", "missed_vulnerability")
TRAP = ("false_positive", "reject")
STOP = {"with", "from", "that", "this", "when", "into", "used", "uses", "missing", "possible", "call", "code",
        "value", "should", "could", "line", "lines", "function"}


def keywords(title: str, limit: int = 3) -> list[str]:
    """A few distinctive lowercase words of a title, as a starting point for the human labeller."""
    words = [w for w in re.findall(r"[a-z][a-z0-9_]{3,}", (title or "").lower()) if w not in STOP]
    out: list[str] = []
    for w in words:
        if w not in out:
            out.append(w)
    return out[:limit]


def _match(lines: list[str], line: int) -> tuple[str, bool]:
    text = lines[line - 1].strip() if 0 < line <= len(lines) else ""
    return text, bool(text) and sum(text in x for x in lines) == 1


def case_from_review(review_id: str, filename: str, code: str, review: dict, feedback: list[dict]) -> dict | None:
    """One candidate case for one review, or None when no feedback is usable."""
    lines = code.replace("\r\n", "\n").split("\n")
    findings = {f.get("id"): f for f in (review or {}).get("findings", []) if f.get("id")}
    latest: dict[str, dict] = {}
    conflicts: list[str] = []
    missed: list[dict] = []
    for fb in sorted(feedback, key=lambda x: (x.get("created") or 0, x.get("id") or 0)):
        if fb["verdict"] == "missed_vulnerability":
            missed.append(fb)
            continue
        key = fb.get("finding_id") or ""
        if key in latest and latest[key]["verdict"] != fb["verdict"]:
            conflicts.append(key)
        latest[key] = fb
    bugs, traps, skipped = [], [], []
    for fid, fb in latest.items():
        f = fb.get("finding") or findings.get(fid)
        if not f:
            skipped.append(f"{fid}: finding no longer in the review")
            continue
        line, end = int(f.get("line") or 0), int(f.get("end_line") or f.get("line") or 0)
        match, unique = _match(lines, line)
        item = {"match": match, "line": line, "end_line": max(line, end), "keywords": keywords(f.get("title", "")),
                "source": {"feedback_id": fb.get("id"), "finding_id": fid, "verdict": fb["verdict"],
                           "title": f.get("title", ""), "note": fb.get("note", "")}, "match_unique": unique}
        if fb["verdict"] in PROBLEM:
            item["category"] = f.get("category") or "bug"
            item["severity"] = fb.get("severity") if fb["verdict"] == "severity_change" else f.get("severity", "")
            bugs.append(item)
        elif fb["verdict"] in TRAP:
            item["why"] = fb.get("note") or "marked as a false positive by a reviewer"
            traps.append(item)
    for fb in missed:
        line = int(fb.get("line") or 0)
        match, unique = _match(lines, line)
        bugs.append({"match": match, "line": line, "end_line": max(line, int(fb.get("end_line") or line)),
                     "keywords": keywords(fb.get("title", "")), "category": fb.get("category") or "security",
                     "severity": fb.get("severity") or "", "match_unique": unique,
                     "source": {"feedback_id": fb.get("id"), "verdict": "missed_vulnerability",
                                "title": fb.get("title", ""), "note": fb.get("note", "")}})
    if not bugs and not traps:
        return None
    safe = re.sub(r"[^a-zA-Z0-9_]", "_", review_id)[:40]
    return {"id": f"fb_{safe}", "filename": filename.replace("\\", "/").rsplit("/", 1)[-1], "code": code,
            "bugs": bugs, "traps": traps, "split": "candidate", "suite": "feedback", "tags": ["feedback"],
            "needs_human_review": True, "conflicts": sorted(set(conflicts)), "skipped": skipped,
            "review_id": review_id}


def export(review_id: str | None = None) -> list[dict]:
    from app import store
    rows = store.feedback(review_id, limit=5000)
    by_review: dict[str, list[dict]] = {}
    for r in rows:
        by_review.setdefault(r["review_id"], []).append(r)
    out = []
    for rid, fbs in sorted(by_review.items()):
        saved = store.get(rid)
        if not saved or not saved.get("code"):
            continue
        case = case_from_review(rid, saved.get("filename") or "file.txt", saved["code"], saved.get("review") or {},
                                fbs)
        if case:
            out.append(case)
    return out


def write(cases: list[dict], out_dir: Path = OUT) -> list[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    paths = []
    for c in cases:
        p = out_dir / f"{c['id']}.json"
        p.write_text(json.dumps(c, indent=2) + "\n")
        paths.append(p)
    return paths


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--review", help="only this review id")
    ap.add_argument("--out", default=str(OUT))
    args = ap.parse_args(argv)
    cases = export(args.review)
    paths = write(cases, Path(args.out))
    print(f"{len(cases)} candidate case(s), {sum(len(c['bugs']) for c in cases)} problem(s), "
          f"{sum(len(c['traps']) for c in cases)} trap(s) -> {args.out}")
    for p in paths:
        print("  " + str(p))
    if cases:
        print("Review every file (keywords, severity, dev or held-out) before moving it into evals/cases_v2.py.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
