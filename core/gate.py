"""Quality gate: decides whether a review blocks a merge.

Only VERIFIED findings count (status confirmed = proven by a tool rule or a failing test, supported = the code
shows the pattern the claim needs). Unverified AI claims never block, whatever their severity. The threshold is
GATE_SEVERITY (default high) or the CLI flag --fail-on; "none" never blocks.
"""
from __future__ import annotations

from collections.abc import Iterable

from core.models import Finding

SEVERITIES = ("critical", "high", "medium", "low", "info")
VERIFIED = ("confirmed", "supported")
THRESHOLDS = (*SEVERITIES, "none")


def at_least(severity: str, threshold: str) -> bool:
    if threshold == "none" or threshold not in SEVERITIES:
        return False
    return SEVERITIES.index(severity) <= SEVERITIES.index(threshold)


def evaluate(findings: Iterable[Finding], threshold: str = "high", lines: set[int] | None = None,
             path: str = "") -> dict:
    """`lines`: only findings that touch these lines count (changed lines of a pull request)."""
    blocking, verified, ignored = [], 0, 0
    for f in findings:
        if lines is not None and not (set(range(f.line, f.end_line + 1)) & lines):
            continue
        if f.status not in VERIFIED:
            if at_least(f.severity, threshold):
                ignored += 1          # would block if it were proven: shown, never blocking
            continue
        verified += 1
        if at_least(f.severity, threshold):
            blocking.append({"id": f.id, "path": path, "line": f.line, "severity": f.severity, "title": f.title,
                             "status": f.status, "rule_id": f.rule_id})
    return {"threshold": threshold, "blocked": bool(blocking), "blocking": blocking, "verified": verified,
            "unverified_not_counted": ignored}


def combine(results: list[dict]) -> dict:
    out = {"threshold": results[0]["threshold"] if results else "none", "blocked": False, "blocking": [],
           "verified": 0, "unverified_not_counted": 0}
    for r in results:
        out["blocked"] |= r["blocked"]
        out["blocking"] += r["blocking"]
        out["verified"] += r["verified"]
        out["unverified_not_counted"] += r["unverified_not_counted"]
    return out


def add_checks(result: dict, failed: list[str]) -> None:
    """Pull request checks with mode `error` that failed (core/pr_checks.py) block as well."""
    if failed:
        result["blocked"], result["checks"] = True, failed


def describe(result: dict) -> str:
    if result.get("checks"):
        own = f"Blocked by {len(result['checks'])} check(s): {', '.join(result['checks'])}."
        return own + (f" Also {len(result['blocking'])} verified finding(s) at {result['threshold']} or above." if result["blocking"] else "")
    if result["threshold"] == "none":
        return "Quality gate off (threshold none)."
    if result["blocked"]:
        return (f"Blocked: {len(result['blocking'])} verified finding(s) at {result['threshold']} or above.")
    extra = (f" {result['unverified_not_counted']} unverified AI claim(s) at that level were not counted."
             if result["unverified_not_counted"] else "")
    return f"Passed: no verified finding at {result['threshold']} or above.{extra}"
