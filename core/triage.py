"""Triage of a change: how risky it is, how long a person needs to read it, which labels fit, and who knows this code.

The risk is a number from 0 to 100, a weighted sum of factors between 0 and 1 that are all measured, not guessed by a model:

    findings   what the review found: a verified critical finding is 1.0, high 0.7, medium 0.3; unproven claims count a quarter
    size       changed lines and files, on a logarithmic scale; lines that only changed their layout do not count
    tests      code changed without any test: 1
    critical   the change touches sign-in, payments, data storage, secrets, or migrations
    history    how much of the past year's work on these files was repairs (git log)

A factor that cannot be measured (no history in a shallow clone) is left out, and the others count for more. The parts are shown with the number, so
that everybody can see where it comes from. `.codereview.yml`:

    triage:
      auto_label: true          # the GitHub App sets and updates labels
      auto_assign: true         # and asks people for a review
      risk_threshold: 70        # from here on the label senior-review
      team_mapping: {auth: [alice, bob], payments: [charlie]}
      weights: {findings: 35, size: 20, tests: 15, critical: 15, history: 15}
"""
from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from core.diff_parser import FileChange
from core.gate import SEVERITIES, VERIFIED
from core.models import Finding
from core.policy import SECURITY

WEIGHTS = {"findings": 35, "size": 20, "tests": 15, "critical": 15, "history": 15}
WORTH = {"critical": 1.0, "high": 0.7, "medium": 0.3, "low": 0.05, "info": 0.0}
AREAS = {
    "auth": r"auth|login|logout|session|password|passwd|permission|\broles?\b|oauth|\bjwt|token|sso|acl|identity|credential",
    "payments": r"payment|billing|checkout|invoice|payout|refund|charge|stripe|paypal|wallet|ledger|price|pricing|subscription",
    "database": r"migration|alembic|schema|\bmodels?\b|\.sql$|repositor|\bdb\b|database|entity",
    "security": r"crypto|encrypt|secret|security|signature|certificate|\bcors\b|csrf|sanitiz",
    "infrastructure": r"(^|/)(\.github/workflows|deploy|terraform|k8s|helm|infra|charts)/|Dockerfile|docker-compose|\.tf$",
}
FRONTEND = re.compile(r"(^|/)(frontend|web|ui|client|components|pages|styles)/|\.(tsx|jsx|vue|svelte|css|scss|html)$", re.I)
DOCS = re.compile(r"\.(md|rst|adoc|txt)$|(^|/)docs?/", re.I)
CODE = re.compile(r"\.(py|js|jsx|ts|tsx|mjs|cjs|java|kt|go|rb|php|cs|c|h|cpp|rs|swift|scala|vue|svelte|sql|sh)$", re.I)
LINES_PER_MINUTE = 5                               # 300 lines an hour: in the range that studies of code reviews recommend (200 to 400)
RISK_LABELS = {"bug-risk:high": 60, "bug-risk:medium": 30, "bug-risk:low": 0}
LABELS = {**{k: ("d93f0b" if "high" in k else "fbca04" if "medium" in k else "0e8a16", "Risk of this change, estimated by the review") for k in RISK_LABELS},
          "security": ("b60205", "Touches security, or has a security finding"), "needs-tests": ("fbca04", "Code changed without a test"),
          "breaking-change": ("d93f0b", "Callers or clients have to change too"), "docs-needed": ("c5def5", "The interface changed and no documentation did"),
          "senior-review": ("5319e7", "Above the risk threshold of this repository")}


@dataclass(frozen=True)
class TriageConfig:
    auto_label: bool = False
    auto_assign: bool = False
    risk_threshold: int = 70
    team_mapping: tuple[tuple[str, tuple[str, ...]], ...] = ()
    weights: tuple[tuple[str, int], ...] = tuple(WEIGHTS.items())


@dataclass
class Triage:
    score: int = 0
    level: str = "low"
    factors: dict[str, tuple[float, str]] = field(default_factory=dict)        # name -> (0 to 1, why)
    unknown: dict[str, str] = field(default_factory=dict)
    labels: list[str] = field(default_factory=list)
    reviewers: list[tuple[str, str]] = field(default_factory=list)             # (person, why)
    minutes: int = 0
    areas: list[str] = field(default_factory=list)
    senior: bool = False

    def as_dict(self) -> dict:
        return {"score": self.score, "level": self.level, "factors": {k: {"value": round(v, 2), "why": w} for k, (v, w) in self.factors.items()}, "not_measured": self.unknown,
                "labels": self.labels, "reviewers": [{"who": a, "why": b} for a, b in self.reviewers], "review_minutes": self.minutes, "areas": self.areas, "senior_review": self.senior}


def from_dict(d: Mapping) -> Triage:
    """The reverse of `Triage.as_dict`."""
    return Triage(d["score"], d["level"], {k: (v["value"], v["why"]) for k, v in d["factors"].items()}, dict(d["not_measured"]), list(d["labels"]),
                  [(r["who"], r["why"]) for r in d["reviewers"]], d["review_minutes"], list(d["areas"]), d["senior_review"])


def is_test(path: str) -> bool:
    from core.indexer import is_test as known
    return known(path)


def areas_of(path: str, text: str = "") -> list[str]:
    """What part of a system a file belongs to, by its path (words such as auth, payment, migration)."""
    words = re.sub(r"([a-z])([A-Z])", r"\1 \2", path).replace("_", " ").replace("-", " ")
    out = [name for name, pattern in AREAS.items() if re.search(pattern, path, re.I) or re.search(pattern, words, re.I)]
    return out + (["frontend"] if FRONTEND.search(path) else [])


# ---------------- factors ----------------

def _findings(found: Sequence[Finding]) -> tuple[float, str]:
    worth = sum(WORTH[f.severity] * (1 if f.status in VERIFIED else 0.25) for f in found)
    top = max((WORTH[f.severity] for f in found if f.status in VERIFIED), default=0.0)
    counts = Counter(f.severity for f in found if f.status in VERIFIED)
    said = ", ".join(f"{counts[s]} {s}" for s in SEVERITIES if counts[s]) or "no verified finding"
    return min(1.0, max(top, 1 - math.exp(-worth))), said


def _lines(change: FileChange) -> tuple[int, int]:
    """(lines that count, lines that only changed their layout)."""
    logic = layout = 0
    for h in change.hunks:
        n = sum(x.kind != " " and bool(x.text.strip()) for x in h.lines)
        if h.kind == "cosmetic":
            layout += n
        else:
            logic += n
    return logic, layout


def _size(lines: int, files: int) -> tuple[float, str]:
    value = 0.75 * min(1.0, math.log1p(lines) / math.log1p(1500)) + 0.25 * min(1.0, math.log1p(files) / math.log1p(30))
    return (value if lines else 0.0), f"{lines} changed line(s) in {files} file(s)"


def _tests(changes: Sequence[FileChange]) -> tuple[float, str]:
    code = [c for c in changes if CODE.search(c.path) and not is_test(c.path) and c.status != "deleted" and any(h.kind != "cosmetic" for h in c.hunks)]
    added = sum(_lines(c)[0] for c in code)
    if not code or added < 3:
        return 0.0, "no code that needs a test"
    tests = sum(c.additions for c in changes if is_test(c.path))
    if not tests:
        return 1.0, f"{len(code)} code file(s) changed and no test"
    return max(0.0, 0.4 - tests / max(1, added)), f"{tests} line(s) of tests for {added} line(s) of code"


def repair_share(messages: Sequence[str]) -> float:
    """The share of commits that were repairs, by their messages."""
    return sum(bool(re.search(r"(?i)\b(fix(es|ed)?|bug|hotfix|regression|revert|repair|broken|crash)\b", m)) for m in messages) / len(messages) if messages else 0.0


def git_history(root: str, base: str, paths: Sequence[str]) -> list[str] | None:
    """The first lines of the commits of the last year that changed these files. None without a history (a shallow clone)."""
    from core.change_source import ChangeError, git
    try:
        if git(root, "rev-parse", "--is-shallow-repository").strip() == "true":
            return None
        out: list[str] = []
        for p in paths[:30]:
            out += [x for x in git(root, "log", "--follow", "--since=1.year", "--format=%s", "-n", "100", base, "--", p).split("\n") if x]
        return out
    except ChangeError:
        return None


# ---------------- who knows the code ----------------

def owners_by_blame(root: str, base: str, changes: Sequence[FileChange]) -> Counter[str]:
    """Who wrote the lines that this change replaces, and what is around them (git blame on the base commit). `git log --follow` fills in for
    files where only new lines were added. Name -> number of lines."""
    from core.change_source import ChangeError, git
    out: Counter[str] = Counter()
    for c in changes[:40]:
        if not c.old_path or c.binary:
            continue
        spans = [(max(1, h.old_start - 3), h.old_start + max(h.old_count, 1) + 3) for h in c.hunks if h.kind != "cosmetic"][:20]
        for a, b in spans:
            try:
                text = git(root, "blame", "-w", "--line-porcelain", "-L", f"{a},+{b - a}", base, "--", c.old_path)
            except ChangeError:
                continue                           # the range reaches past the end of a short file
            out.update(person(m.group(1), m.group(2)) for m in re.finditer(r"(?m)^author (.*)\nauthor-mail <(.*)>$", text))
        if not spans or not out:
            try:
                rows = git(root, "log", "--follow", "--format=%an%x00%ae", "-n", "20", base, "--", c.old_path).split("\n")
            except ChangeError:
                continue
            out.update(person(*r.split("\0")) for r in rows if "\0" in r)
    return out


def person(name: str, mail: str) -> str:
    """The GitHub login when the mail address shows it, else the name."""
    m = re.fullmatch(r"(?:\d+\+)?([\w-]+)@users\.noreply\.github\.com", mail.strip())
    return m.group(1) if m else name.strip()


def _reviewers(changes: Sequence[FileChange], areas: Sequence[str], teams: Mapping[str, Sequence[str]], owners: Mapping[str, int], author: str) -> list[tuple[str, str]]:
    out: dict[str, str] = {}
    skip = {author.lower(), ""}
    paths = [c.path for c in changes]
    for area, people in teams.items():
        mine = area in areas or any(area.lower() in re.split(r"[/_.-]", p.lower()) for p in paths)
        for who in people if mine else ():
            if who.lower() not in skip:
                out.setdefault(who, f"team for {area}")
    total = sum(owners.values())
    for who, n in sorted(owners.items(), key=lambda x: -x[1]):
        if who.lower() in skip or "[bot]" in who or n / total < 0.1:
            continue
        why = f"wrote {n / total:.0%} of the code around the change"
        out[who] = f"{out[who]}, {why}" if who in out else why
    # people who are both in the team and wrote the code first, then teams, then authors
    return sorted(out.items(), key=lambda x: ("," not in x[1], not x[1].startswith("team")))[:3]


# ---------------- all together ----------------

def _labels(t: Triage, changes: Sequence[FileChange], found: Sequence[Finding], logic_kinds: Mapping[str, Sequence[str]], threshold: int) -> list[str]:
    out = [next(k for k, n in RISK_LABELS.items() if t.score >= n)]
    if any(f.category in SECURITY and f.status in VERIFIED and f.severity in ("critical", "high", "medium") for f in found) or {"auth", "security"} & set(t.areas):
        out.append("security")
    if t.factors["tests"][0] >= 1:
        out.append("needs-tests")
    events = [e for es in logic_kinds.values() for e in es]
    interface = [e for e in events if re.search(r"endpoint .* is gone|returned data without|parameter .* (removed|added \(required\))|is required now|parameters in another order|renamed from", e)
                 and not re.search(r"^_|\._|^\w+\._", e)]
    broken = any(f.rule_id in ("crossfile:removed-name", "crossfile:changed-signature", "crossfile:endpoint-removed", "crossfile:endpoint-required", "crossfile:removed-route") or f.rule_id.startswith("crossrepo:") for f in found)
    if interface or broken:
        out.append("breaking-change")
    public = interface or any("new endpoint" in e for e in events)
    if public and not any(DOCS.search(c.path) for c in changes):
        out.append("docs-needed")
    if t.score >= threshold:
        out.append("senior-review")
    return out


def assess(changes: Sequence[FileChange], findings: Sequence[Finding], logic: Mapping[str, Sequence[str]] | None = None, *, config: TriageConfig | None = None, history: Sequence[str] | None = None,
           owners: Mapping[str, int] | None = None, author: str = "", known_bugs: int | None = None) -> Triage:
    """`logic`: path -> what changed in the logic (core/semantic_diff.py). `history`: first lines of earlier commits on these files, None when unknown.
    `known_bugs`: verified findings of earlier reviews in these files, used when there is no git history."""
    config = config or TriageConfig()
    counted = [_lines(c) for c in changes if not is_test(c.path) and not DOCS.search(c.path)]
    lines, layout = sum(a for a, _ in counted), sum(b for _, b in counted)
    t = Triage(areas=sorted({a for c in changes if any(h.kind != "cosmetic" for h in c.hunks) or c.status != "modified" for a in areas_of(c.path)}))
    t.factors["findings"] = _findings(findings)
    t.factors["size"] = _size(lines, len(changes))
    t.factors["tests"] = _tests(changes)
    risky = [a for a in t.areas if a in AREAS and a != "infrastructure"]
    t.factors["critical"] = (min(1.0, 0.7 + 0.15 * (len(risky) - 1)) if risky else 0.35 if "infrastructure" in t.areas else 0.0, f"touches {', '.join(risky or t.areas)}" if risky or "infrastructure" in t.areas else "no critical area")
    if history is not None and len(history) >= 3:
        share = repair_share(history)
        t.factors["history"] = (min(1.0, share * 1.6), f"{share:.0%} of {len(history)} earlier commits on these files were repairs")
    elif known_bugs is not None:
        t.factors["history"] = (min(1.0, known_bugs / 6), f"{known_bugs} finding(s) in earlier reviews of these files")
    else:
        t.unknown["history"] = "too few earlier commits" if history is not None else "no git history here"
    weights = {**WEIGHTS, **dict(config.weights)}
    used = {k: weights.get(k, 0) for k in t.factors}
    total = sum(used.values())
    value = sum(t.factors[k][0] * w for k, w in used.items()) / total if total else 0.0
    # a verified critical finding alone is a high risk, however small the change
    floor = 0.6 if any(f.status in VERIFIED and f.severity == "critical" for f in findings) else 0.0
    t.score = round(100 * max(value, floor))
    t.level = "high" if t.score >= RISK_LABELS["bug-risk:high"] else "medium" if t.score >= RISK_LABELS["bug-risk:medium"] else "low"
    tests, docs = sum(_lines(c)[0] for c in changes if is_test(c.path)), sum(_lines(c)[0] for c in changes if DOCS.search(c.path) and not is_test(c.path))
    slow = 1.5 if risky else 1.0
    t.minutes = max(1, round((lines * slow + tests / 2 + docs / 3 + layout / 10) / LINES_PER_MINUTE + 0.5 * len(changes)))
    t.senior = t.score >= config.risk_threshold
    t.labels = _labels(t, changes, findings, logic or {}, config.risk_threshold)
    t.reviewers = _reviewers(changes, t.areas, dict(config.team_mapping), owners or {}, author)
    return t


def time_text(minutes: int) -> str:
    return f"about {minutes} minute{'s' if minutes != 1 else ''}" if minutes < 90 else f"about {round(minutes / 60)} hours"


def markdown(t: Triage) -> list[str]:
    """For the summary comment of a pull request."""
    out = [f"**Risk:** {t.score} of 100 ({t.level}) · **time to review:** {time_text(t.minutes)} (estimate from the size)" + (f" · **suggested reviewers:** {', '.join(f'{w}' for w, _ in t.reviewers)}" if t.reviewers else ""), "",
           "<details><summary>Where the number comes from</summary>", "", "| Part | 0 to 1 | Why |", "| --- | ---: | --- |"]
    out += [f"| {k} | {v:.2f} | {why.replace('|', '/')} |" for k, (v, why) in t.factors.items()] + [f"| {k} | - | {why} |" for k, why in t.unknown.items()]
    out += ["", *(f"- {who}: {why}" for who, why in t.reviewers), "", "</details>", ""]
    return out


def text(t: Triage) -> str:
    """For the command line."""
    rows = [f"Risk {t.score} of 100 ({t.level}) · time to review {time_text(t.minutes)} · labels: {', '.join(t.labels)}"]
    rows += [f"  {k:<9} {v:.2f}  {why}" for k, (v, why) in t.factors.items()] + [f"  {k:<9} -     {why}" for k, why in t.unknown.items()]
    rows += [f"  reviewer: {who} ({why})" for who, why in t.reviewers]
    return "\n".join(rows)


def for_change(cs: object, findings: Sequence[Finding], logic: Mapping[str, Sequence[str]], config: TriageConfig, author: str = "", root: str = "",
               owners: Callable[[], Mapping[str, int]] | None = None, known_bugs: int | None = None) -> Triage:
    """`assess` with the history and the owners read from git in `root` (the repository with its history)."""
    changes = cs.files  # type: ignore[attr-defined]
    base = cs.base  # type: ignore[attr-defined]
    have = bool(root and base and (Path(root) / ".git").exists())
    history = git_history(root, base, [c.old_path for c in changes if c.old_path]) if have else None
    who = owners() if owners else owners_by_blame(root, base, changes) if have and history is not None else {}
    return assess(changes, findings, logic, config=config, history=history, owners=who, author=author, known_bugs=known_bugs)
