"""Quality gate: decides whether a review blocks a merge.

Only VERIFIED findings count (status confirmed = proven by a tool rule or a failing test, supported = the code
shows the pattern the claim needs). Unverified AI claims never block, whatever their severity. The threshold is
GATE_SEVERITY (default high) or the CLI flag --fail-on; "none" never blocks.
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from core.models import Finding

SEVERITIES = ("critical", "high", "medium", "low", "info")
VERIFIED = ("confirmed", "supported")
THRESHOLDS = (*SEVERITIES, "none")


@dataclass(frozen=True)
class MergePolicy:
    """`merge_policy` of .codereview.yml: what blocks a merge.

    block_on: verified findings with these severities block (instead of a threshold). require_all_dismissed: every finding blocks until
    it is fixed or dismissed, also unproven and minor ones. auto_approve_if_clean: the GitHub App approves a pull request without any
    finding (off unless the repository asks for it: an approval can be the last thing a merge waits for)."""
    block_on: tuple[str, ...] | None = None
    require_all_dismissed: bool = False
    auto_approve_if_clean: bool = False


def at_least(severity: str, threshold: str) -> bool:
    if threshold == "none" or threshold not in SEVERITIES:
        return False
    return SEVERITIES.index(severity) <= SEVERITIES.index(threshold)


def evaluate(findings: Iterable[Finding], threshold: str = "high", lines: set[int] | None = None,
             path: str = "", policy: MergePolicy | None = None) -> dict:
    """`lines`: only findings that touch these lines count (changed lines of a pull request). `policy`: the repository's own rule,
    instead of the threshold."""
    every = bool(policy and policy.require_all_dismissed)
    chosen = policy.block_on if policy else None

    def counts(severity: str) -> bool:
        return severity in chosen if chosen is not None else at_least(severity, threshold)
    blocking, verified, ignored = [], 0, 0
    for f in findings:
        if lines is not None and not (set(range(f.line, f.end_line + 1)) & lines):
            continue
        if f.status not in VERIFIED and not every:
            if counts(f.severity):
                ignored += 1          # would block if it were proven: shown, never blocking
            continue
        verified += f.status in VERIFIED
        if every or counts(f.severity):
            blocking.append({"id": f.id, "path": path, "line": f.line, "severity": f.severity, "title": f.title,
                             "status": f.status, "rule_id": f.rule_id})
    out = {"threshold": threshold, "blocked": bool(blocking), "blocking": blocking, "verified": verified,
            "unverified_not_counted": ignored}
    if every:
        out["rule"] = "all"
    elif chosen is not None:
        out["rule"] = ", ".join(chosen) or "none"
    return out


def combine(results: list[dict]) -> dict:
    out = {"threshold": results[0]["threshold"] if results else "none", "blocked": False, "blocking": [],
           "verified": 0, "unverified_not_counted": 0}
    if results and "rule" in results[0]:
        out["rule"] = results[0]["rule"]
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


def _level(result: dict) -> str:
    """The findings that block, in words."""
    if result.get("rule") == "all":
        return "finding(s) that are neither fixed nor dismissed"
    return f"verified finding(s) of severity {result['rule']}" if result.get("rule") else f"verified finding(s) at {result['threshold']} or above"


def describe(result: dict) -> str:
    level = _level(result)
    if result.get("checks"):
        own = f"Blocked by {len(result['checks'])} check(s): {', '.join(result['checks'])}."
        return own + (f" Also {len(result['blocking'])} {level}." if result["blocking"] else "")
    if result.get("rule", result["threshold"]) == "none":
        return "Quality gate off (threshold none)."
    if result["blocked"]:
        return f"Blocked: {len(result['blocking'])} {level}."
    extra = (f" {result['unverified_not_counted']} unverified AI claim(s) at that level were not counted."
             if result["unverified_not_counted"] else "")
    return f"Passed: no {level.replace('(s)', '')}.{extra}"
