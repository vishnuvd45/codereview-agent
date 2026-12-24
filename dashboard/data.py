"""The numbers behind the dashboard. Every view is a function from a filter to plain data, so that the page, the CSV and the JSON show the same."""
from __future__ import annotations

import csv
import io
import json
import re
import time
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import func, select

from app import db, pr_state
from app.db import FindingHistoryRow, PullReviewRow, RatingRow, ReviewRow
from core import feedback, post_merge

SEVERITIES = ("critical", "high", "medium", "low", "info")
RANGES = {"7": "Last 7 days", "30": "Last 30 days", "90": "Last 90 days", "365": "Last year", "all": "All time"}
FEW = 5                                            # below this many decided findings a rate says little


@dataclass(frozen=True)
class Filter:
    """What the person chose. Empty means everything."""
    days: str = "90"
    start: str = ""                                # YYYY-MM-DD, instead of `days`
    end: str = ""
    repo: str = ""
    severity: str = ""
    category: str = ""
    developer: str = ""

    @classmethod
    def of(cls, given: dict[str, str]) -> Filter:
        """From a query string. Values that make no sense are ignored."""
        def day(v: str) -> str:
            try:
                return date.fromisoformat(v).isoformat() if v else ""
            except ValueError:
                return ""
        return cls(given.get("days", "90") if given.get("days", "90") in RANGES else "90", day(given.get("start", "")), day(given.get("end", "")), given.get("repo", "")[:200],
                   given.get("severity", "") if given.get("severity", "") in SEVERITIES else "", given.get("category", "")[:40], given.get("developer", "")[:80])

    def query(self) -> dict[str, str]:
        return {k: v for k, v in asdict(self).items() if v}

    def span(self, now: float | None = None) -> tuple[float, float]:
        """(first second, last second)."""
        now = now or time.time()
        if self.start or self.end:
            a = datetime.fromisoformat(self.start).replace(tzinfo=UTC).timestamp() if self.start else 0.0
            b = (datetime.fromisoformat(self.end).replace(tzinfo=UTC) + timedelta(days=1)).timestamp() if self.end else now
            return a, b
        return (0.0 if self.days == "all" else now - int(self.days) * 86400), now


def findings(f: Filter, now: float | None = None) -> list[dict]:
    """Findings of pull requests that were first seen in the time."""
    a, b = f.span(now)
    stmt = select(FindingHistoryRow).where(FindingHistoryRow.first_seen >= a, FindingHistoryRow.first_seen <= b).order_by(FindingHistoryRow.id)
    for column, value in ((FindingHistoryRow.repo, f.repo), (FindingHistoryRow.severity, f.severity), (FindingHistoryRow.category, f.category), (FindingHistoryRow.author, f.developer)):
        if value:
            stmt = stmt.where(column == value)
    with db.session() as s:
        return [pr_state._row(r) for r in s.scalars(stmt)]


def _ratings(f: Filter, now: float | None = None) -> list[dict]:
    a, b = f.span(now)
    stmt = select(RatingRow).where(RatingRow.created >= a, RatingRow.created <= b)
    for column, value in ((RatingRow.repo, f.repo), (RatingRow.severity, f.severity), (RatingRow.category, f.category)):
        if value:
            stmt = stmt.where(column == value)
    with db.session() as s:
        return [{"pattern": r.pattern, "category": r.category, "good": r.good, "created": r.created, "title": r.title, "repo": r.repo} for r in s.scalars(stmt)]


def _pulls(f: Filter, now: float | None = None) -> list[dict]:
    a, b = f.span(now)
    stmt = select(PullReviewRow.repo, PullReviewRow.number, PullReviewRow.title, PullReviewRow.url, PullReviewRow.author, PullReviewRow.blocked, PullReviewRow.risk_score, PullReviewRow.state,
                  PullReviewRow.updated).where(PullReviewRow.updated >= a, PullReviewRow.updated <= b).order_by(PullReviewRow.updated.desc()).limit(2000)
    if f.repo:
        stmt = stmt.where(PullReviewRow.repo == f.repo)
    if f.developer:
        stmt = stmt.where(PullReviewRow.author == f.developer)
    with db.session() as s:
        return [dict(r._mapping) for r in s.execute(stmt)]


def options() -> dict[str, list[str]]:
    """What the filters can be set to."""
    with db.session() as s:
        def every(column: object) -> list[str]:
            return sorted(x for x in s.scalars(select(column).distinct()) if x)  # type: ignore[call-overload]
        return {"repo": sorted({*every(FindingHistoryRow.repo), *every(PullReviewRow.repo)}), "severity": list(SEVERITIES), "category": every(FindingHistoryRow.category),
                "developer": sorted({*every(FindingHistoryRow.author), *every(PullReviewRow.author)})}


def _rate(rows: Sequence[dict]) -> tuple[float | None, int]:
    """(fix rate, decided findings)."""
    done = sum(r["outcome"] in ("fixed", "as_is", "resolved") for r in rows)
    return post_merge.fix_rate(rows), done


def percent(value: float | None) -> str:
    return "–" if value is None else f"{value:.0%}"


# ---------------- the views ----------------

def overview(f: Filter, now: float | None = None) -> dict:
    now = now or time.time()
    rows, votes, pulls = findings(f, now), _ratings(f, now), _pulls(f, now)
    a, b = f.span(now)
    with db.session() as s:
        single = 0 if f.repo or f.developer else s.scalar(select(func.count()).select_from(ReviewRow).where(ReviewRow.created >= a, ReviewRow.created <= b, ReviewRow.source.not_like("github:%"))) or 0
    rate, decided = _rate(rows)
    before = _rate(findings(Filter(repo=f.repo, severity=f.severity, category=f.category, developer=f.developer, start=datetime.fromtimestamp(max(0, a - (b - a)), UTC).date().isoformat(),
                                   end=(datetime.fromtimestamp(a, UTC).date() - timedelta(days=1)).isoformat()), now))[0] if a else None
    return {"pull_requests": len(pulls), "single_reviews": single, "blocked": sum(p["blocked"] and p["state"] == "open" for p in pulls), "findings": len(rows),
            "verified": sum(r["verified"] for r in rows), "fix_rate": rate, "decided": decided, "fix_rate_before": before, "false_positive_rate": feedback.false_positive_rate(votes), "ratings": len(votes),
            "outcomes": {o: sum(r["outcome"] == o for r in rows) for o in (*post_merge.OUTCOMES, "resolved", "open")}, "by_severity": {s: sum(r["severity"] == s for r in rows) for s in SEVERITIES},
            "by_category": Counter(r["category"] or "other" for r in rows).most_common(10)}


def _periods(rows: Sequence[dict], f: Filter, now: float) -> tuple[list[date], int]:
    """The first days of the periods (weeks, or months for more than half a year), and their length in days."""
    a, b = f.span(now)
    first = max(a, min((r["first_seen"] for r in rows), default=b))
    start, end = datetime.fromtimestamp(first, UTC).date(), datetime.fromtimestamp(min(b, now), UTC).date()
    if (end - start).days > 183:
        out, d = [], start.replace(day=1)
        while d <= end:
            out.append(d)
            d = (d + timedelta(days=32)).replace(day=1)
        return out, 30
    d, out = start - timedelta(days=start.weekday()), []
    while d <= end:
        out.append(d)
        d += timedelta(days=7)
    return out, 7


def trends(f: Filter, now: float | None = None) -> dict:
    """Per week (or month): findings by severity and by category, and the fix rate of what was merged."""
    now = now or time.time()
    rows = findings(f, now)
    starts, length = _periods(rows, f, now)

    def index(moment: float) -> int:
        d = datetime.fromtimestamp(moment, UTC).date()
        return max((i for i, s in enumerate(starts) if s <= d), default=0)
    top = [c for c, _ in Counter(r["category"] or "other" for r in rows).most_common(5)]
    out = [{"start": s.isoformat(), "findings": 0, **dict.fromkeys(SEVERITIES, 0), "categories": dict.fromkeys([*top, "all others"], 0), "fix_rate": None, "decided": 0} for s in starts]
    groups: list[list[dict]] = [[] for _ in starts]
    for r in rows:
        if not out:
            break
        p = out[index(r["first_seen"])]
        p["findings"] += 1
        p[r["severity"]] = p.get(r["severity"], 0) + 1
        c = r["category"] or "other"
        p["categories"][c if c in top else "all others"] += 1
        if r["merged"]:
            groups[index(r["merged"])].append(r)
    for p, g in zip(out, groups, strict=True):
        p["fix_rate"], p["decided"] = _rate(g)
    return {"period": "week" if length == 7 else "month", "periods": out, "categories": top}


def prs(f: Filter, now: float | None = None) -> list[dict]:
    rows = findings(Filter(days="all", repo=f.repo, severity=f.severity, category=f.category, developer=f.developer), now)
    by: dict[tuple[str, int], list[dict]] = {}
    for r in rows:
        by.setdefault((r["repo"], r["number"]), []).append(r)
    out = []
    for p in _pulls(f, now):
        mine = by.get((p["repo"], p["number"]), [])
        if (f.severity or f.category) and not mine:
            continue
        rate, _ = _rate(mine)
        out.append({"repo": p["repo"], "number": p["number"], "title": p["title"], "url": p["url"] if re.match(r"https?://", p["url"] or "") else "", "developer": p["author"], "state": p["state"], "blocked": bool(p["blocked"] and p["state"] == "open"),
                    "risk": p["risk_score"], "findings": len(mine), "critical_high": sum(r["severity"] in ("critical", "high") for r in mine), "fix_rate": rate, "updated": datetime.fromtimestamp(p["updated"], UTC).strftime("%Y-%m-%d %H:%M")})
    return out


def rules(f: Filter, now: float | None = None) -> list[dict]:
    """Which rules fire most, and which of them people dismiss or do not find helpful. A model's findings are counted by their kind."""
    rows, votes = findings(f, now), _ratings(f, now)
    names: dict[str, list[dict]] = {}
    for r in rows:
        names.setdefault(r["rule"] or f"model: {r['category'] or 'other'}", []).append(r)
    bad = Counter(v["pattern"] for v in votes if not v["good"])
    bad.update(f"model: {v['category']}" for v in votes if not v["good"] and ":" in v["pattern"] and v["pattern"].split(":")[0] == v["category"])
    out = []
    for name, rs in names.items():
        rate, done = _rate(rs)
        gone = sum(r["outcome"] == "dismissed" for r in rs)
        out.append({"rule": name, "example": Counter(r["title"] for r in rs).most_common(1)[0][0], "fired": len(rs), "dismissed": gone, "dismissed_share": round(gone / len(rs), 3), "not_helpful": bad[name], "fix_rate": rate, "decided": done})
    return sorted(out, key=lambda r: (-r["fired"], r["rule"]))


def team(f: Filter, now: float | None = None) -> list[dict]:
    """Per developer, to see where a short training would help. Only the kinds of findings and what became of them; no ranking."""
    rows = findings(f, now)
    pulls = Counter(p["author"] for p in _pulls(f, now))
    by: dict[str, list[dict]] = {}
    for r in rows:
        by.setdefault(r["author"] or "unknown", []).append(r)
    out = []
    for who in sorted({*by, *(p for p in pulls if p)}, key=str.lower):
        mine = by.get(who, [])
        rate, done = _rate(mine)
        kinds = Counter(r["category"] or "other" for r in mine if r["outcome"] != "dismissed").most_common(3)
        out.append({"developer": who, "pull_requests": pulls[who], "findings": len(mine), "per_pull_request": round(len(mine) / pulls[who], 1) if pulls[who] else None, "fix_rate": rate, "decided": done,
                    "often": ", ".join(f"{k} ({n})" for k, n in kinds if n >= 2)})
    return out


VIEWS: dict[str, Callable[[Filter], object]] = {"overview": overview, "trends": trends, "prs": prs, "rules": rules, "team": team}
TITLES = {"overview": "Overview", "trends": "Trends", "prs": "Pull requests", "rules": "Rules", "team": "Team"}


def table(view: str, data: object) -> list[dict]:
    """A view as rows, for the CSV and the tables under the charts."""
    if view == "trends":
        return [{"start": p["start"], "findings": p["findings"], **{s: p[s] for s in SEVERITIES}, **{f"category {k}": v for k, v in p["categories"].items()}, "fix_rate": p["fix_rate"], "decided": p["decided"]}
                for p in data["periods"]]  # type: ignore[index]
    if view == "overview":
        flat: list[dict] = []
        for k, v in data.items():  # type: ignore[attr-defined]
            if isinstance(v, dict):
                flat += [{"number": f"{k}: {a}", "value": b} for a, b in v.items()]
            elif isinstance(v, list):
                flat += [{"number": f"{k}: {a}", "value": b} for a, b in v]
            else:
                flat.append({"number": k, "value": v})
        return flat
    return list(data)  # type: ignore[call-overload]


def _cell(value: object) -> object:
    """A text that a spreadsheet would run as a formula gets a quote in front."""
    return "'" + value if isinstance(value, str) and re.match(r"[=+\-@\t\r]", value) else "" if value is None else value


def export(view: str, f: Filter, kind: str) -> tuple[bytes, str]:
    """(content, media type) of a view as csv or json."""
    data = VIEWS[view](f)
    if kind == "json":
        return json.dumps({"view": view, "filter": f.query(), "data": data}, indent=2, default=str).encode(), "application/json"
    rows = table(view, data)
    out = io.StringIO()
    if rows:
        w = csv.DictWriter(out, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows({k: _cell(v) for k, v in r.items()} for r in rows)
    return out.getvalue().encode("utf-8-sig"), "text/csv; charset=utf-8"
