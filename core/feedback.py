"""Learning from ratings: 👍 and 👎 on findings, per repository.

A rating counts for a pattern (the rule, or for a model's finding its category and the words of its title), not only for the one finding:

    👎 at least 3 times, and in 3 of 4 cases      the severity goes one step down, and the critic is told
    👎 at least 5 times, and in 4 of 5 cases      not reported any more (it is listed as hidden)
    👍 at least 3 times, and in 3 of 4 cases      the confidence goes one step up

Ratings never touch security findings, and never lower or hide a proven critical or high finding: otherwise a few clicks would switch off
the reason to have a review. `helpfulness` of a category is (👍+1)/(👍+👎+2), so that a single click decides little.

The ratings of a working copy are in `.codereview/feedback.json`, those of the GitHub App in its database. They stay there: no note
of a person is put into a prompt, and with a hosted model provider the critic is told nothing about ratings at all.
"""
from __future__ import annotations

import json
import os
import re
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from core.dismissals import fingerprint
from core.models import Finding, RemovedFinding, Review

FILENAME = ".codereview/feedback.json"
LOWER, HIDE, RAISE = (3, 0.75), (5, 0.8), (3, 0.75)      # (ratings of that kind, share of all ratings)
LEVELS = ("critical", "high", "medium", "low", "info")
CONFIDENCE = ("low", "medium", "high")
VERIFIED = ("confirmed", "supported")
SECURITY = {"sql", "command", "path", "secret", "hash", "sensitive", "xss", "eval", "deserialize", "access", "ssrf", "csrf", "auth", "crypto", "redirect", "security", "cve", "supplychain"}
MONTH = 30 * 86400


def is_security(f: Finding) -> bool:
    """Whether a finding is about security. Ratings do not change these."""
    return f.agent == "Security" or f.agent.startswith("Security:") or f.category in SECURITY or bool(f.owasp)


def pattern(f: Finding) -> str:
    """What a rating is remembered for."""
    if f.rule_id and f.rule_id != "sandbox-test":
        return f.rule_id[:200]
    title = re.sub(r"[`'\"][^`'\"]*[`'\"]|\b\w*[_.()]\w*\b|\d+", " ", f.title.lower())
    return f"{f.category}:{' '.join(re.findall(r'[a-z]{3,}', title))}"[:200]


def entry(path: str, f: Finding, code_line: str, good: bool, actor: str = "") -> dict:
    return {"fingerprint": fingerprint(path, f, code_line), "pattern": pattern(f), "category": f.category, "severity": f.severity, "title": f.title[:200],
            "path": path, "good": good, "actor": actor[:80], "created": time.time()}


# ---------------- the file of a working copy ----------------

def read(root: str) -> list[dict]:
    try:
        rows = json.loads((Path(root) / FILENAME).read_text(encoding="utf-8"))["ratings"]
    except (OSError, ValueError, KeyError, TypeError):
        return []
    return [r for r in rows if isinstance(r, dict) and isinstance(r.get("pattern"), str) and isinstance(r.get("good"), bool)] if isinstance(rows, list) else []


def add(root: str, path: str, f: Finding, code_line: str, good: bool, actor: str = "") -> dict:
    """Stores a rating. The same person rating the same finding again replaces it."""
    from core.indexer import private_folder
    new = entry(path, f, code_line, good, actor)
    rows = [r for r in read(root) if (r.get("fingerprint"), r.get("actor", "")) != (new["fingerprint"], new["actor"])] + [new]
    file = private_folder(root) / "feedback.json"
    tmp = file.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps({"version": 1, "ratings": rows[-5000:]}, indent=1) + "\n", encoding="utf-8")
    tmp.replace(file)
    return new


# ---------------- what is learned ----------------

@dataclass
class Learned:
    """The ratings of one repository, counted."""
    patterns: dict[str, tuple[int, int]] = field(default_factory=dict)        # pattern -> (good, bad)
    categories: dict[str, tuple[int, int]] = field(default_factory=dict)
    titles: dict[str, str] = field(default_factory=dict)

    def _bad(self, p: str, rule: tuple[int, float]) -> bool:
        good, bad = self.patterns.get(p, (0, 0))
        return bad >= rule[0] and bad / (good + bad) >= rule[1]

    def helpfulness(self, category: str) -> float:
        """0 to 1; 0.5 without ratings."""
        good, bad = self.categories.get(category, (0, 0))
        return (good + 1) / (good + bad + 2)

    def notes(self, limit: int = 8) -> tuple[str, ...]:
        """For the critic: which kinds of findings this team did not find useful. Counts and titles, never a person's text."""
        worst = sorted((p for p in self.patterns if self._bad(p, LOWER)), key=lambda p: -self.patterns[p][1])
        return tuple(f"\"{self.titles[p]}\" was marked as a false positive {self.patterns[p][1]} time(s) and as helpful {self.patterns[p][0]} time(s)" for p in worst[:limit])

    def apply(self, review: Review) -> int:
        """Changes one review as described above. Returns how many findings are hidden; they stay in `removed`."""
        kept, changed = [], False
        for f in review.findings:
            p = pattern(f)
            good, bad = self.patterns.get(p, (0, 0))
            safe = is_security(f) or f.status in VERIFIED and f.severity in ("critical", "high")
            if not safe and self._bad(p, HIDE):
                review.removed.append(RemovedFinding(agent=f.agent, title=f.title, reason=f"Team: rated as not helpful {bad} of {good + bad} times"))
                continue
            if not safe and self._bad(p, LOWER):
                f.severity, changed = LEVELS[min(LEVELS.index(f.severity) + 1, 4)], True
            elif good >= RAISE[0] and good / (good + bad) >= RAISE[1]:
                f.confidence = CONFIDENCE[min(CONFIDENCE.index(f.confidence) + 1, 2)]
            kept.append(f)
        hidden = len(review.findings) - len(kept)
        if hidden:
            ids = {f.id for f in kept}
            review.fixes = [x for x in review.fixes if x.finding_id in ids]
        review.findings = kept
        if hidden or changed:
            from core import policy, verify
            review.risk, review.summary = policy.overall_risk(kept), verify.summarize(kept, 0, review.tests)
        return hidden


def learn(rows: Iterable[dict]) -> Learned | None:
    """Counts the ratings. None without any."""
    out = Learned()
    for r in rows:
        for table, k in ((out.patterns, r["pattern"]), (out.categories, r.get("category") or "other")):
            good, bad = table.get(k, (0, 0))
            table[k] = (good + r["good"], bad + (not r["good"]))
        out.titles.setdefault(r["pattern"], " ".join(re.sub(r"[^\w\s.,:'()/-]", " ", str(r.get("title") or r["pattern"])).split())[:80])
    return out if out.patterns else None


def critic_notes(learned: Learned | None) -> tuple[str, ...]:
    """The notes for the critic's prompt, none when the model is a hosted one: ratings stay on this machine."""
    from app.config import get_settings
    from core.llm import is_hosted
    if learned is None or is_hosted(get_settings().llm_provider):
        return ()
    return learned.notes()


# ---------------- reports ----------------

def false_positive_rate(rows: Sequence[dict]) -> float | None:
    """The share of 👎 among the ratings, None without ratings."""
    return sum(not r["good"] for r in rows) / len(rows) if rows else None


def by_category(rows: Sequence[dict]) -> dict[str, dict]:
    """category -> ratings, false positive rate and helpfulness."""
    learned = learn(rows) or Learned()
    return {c: {"good": g, "bad": b, "false_positive_rate": round(b / (g + b), 3), "helpfulness": round(learned.helpfulness(c), 3)}
            for c, (g, b) in sorted(learned.categories.items(), key=lambda x: -sum(x[1]))}


def monthly(rows: Sequence[dict], now: float | None = None) -> str:
    """How the false positive rate moved: the last 30 days against the 30 days before."""
    now = now or time.time()
    this = [r for r in rows if now - r["created"] <= MONTH]
    last = [r for r in rows if MONTH < now - r["created"] <= 2 * MONTH]
    a, b = false_positive_rate(last), false_positive_rate(this)
    if b is None:
        return "No finding was rated in the last 30 days."
    few = " (few ratings: a rough number)" if len(this) < 20 or a is not None and len(last) < 20 else ""
    if a is None:
        return f"False positive rate of the last 30 days: {b:.0%} of {len(this)} rated findings{few}."
    word = "dropped" if b < a else "rose" if b > a else "stayed the same"
    return f"Your false positive rate {word}{f' from {a:.0%} to {b:.0%}' if a != b else f' at {b:.0%}'} over the last month ({len(last)} and {len(this)} rated findings){few}."
