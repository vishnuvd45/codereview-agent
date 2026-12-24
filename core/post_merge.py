"""What became of the findings after a merge.

    fixed        the code of the finding is gone, or the tool that reported it does not report it any more
    as_is        merged unchanged
    unclear      the line is still there but the function around it changed, and no tool can decide whether that solved it
    dismissed    the team decided to live with it

A finding of a tool is decided by running the tool again on the merged file. A finding of a model can only be compared: the code it was
about, and the function around it. `unclear` is not counted in the fix rate, because calling it fixed would be a guess.

History of a working copy: `.codereview/history/<month>.json`. The GitHub App keeps it in its database (app/pr_state.py).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path

from core.code_utils import language_of
from core.dismissals import fingerprint
from core.models import Finding

OUTCOMES = ("fixed", "as_is", "unclear", "dismissed")          # and "resolved": its ticket was closed later
ICON = {"resolved": "✅", "fixed": "✅", "as_is": "⚠️", "unclear": "❔", "dismissed": "🔕"}
WORD = {"resolved": "solved with a ticket", "fixed": "fixed", "as_is": "merged as-is", "unclear": "changed, not decided", "dismissed": "dismissed"}
SEVERITIES = ("critical", "high", "medium", "low", "info")
WEEK = 7 * 86400


def _around(code: str, line: int) -> str:
    """Hash of the function a line is in (without spaces), or of the lines near it."""
    from core.verify import _functions
    spans = [(a, b) for a, b in _functions(code).values() if a <= line <= b]
    a, b = min(spans, key=lambda s: s[1] - s[0]) if spans else (line - 5, line + 5)
    return hashlib.sha256(re.sub(r"\s", "", "\n".join(code.split("\n")[max(0, a - 1):b])).encode()).hexdigest()[:32]


def entry(path: str, f: Finding, code: str) -> dict:
    """What has to be kept about a finding to decide later what became of it."""
    lines = code.split("\n")
    line = lines[f.line - 1] if 0 < f.line <= len(lines) else ""
    return {"fingerprint": fingerprint(path, f, line), "finding_id": f.id, "path": path, "line": f.line, "severity": f.severity, "category": f.category,
            "rule": f.rule_id, "title": f.title, "message": f.message, "code": line.strip()[:500], "around": _around(code, f.line),
            "verified": f.status in ("confirmed", "supported")}


def _tool_findings(path: str, code: str) -> tuple[list[Finding], set[str]]:
    """What the deterministic tools say about the merged file, and which of them ran."""
    from core import quality, slop, static
    language = language_of(path)
    found, _used, status = static.analyze_with_status(path, language, code)
    more, qstatus = quality.analyze(code, language)
    ran = {t for t, v in {**status, **qstatus}.items() if v == "ran"}
    return found + more + slop.structural(path, code, language), ran


def outcome(e: dict, final: str | None, tools: Callable[[], tuple[list[Finding], set[str]]] | None = None) -> str:
    """What became of one finding. `final`: the merged file, None when it does not exist any more."""
    if final is None:
        return "fixed"
    lines = [x.strip() for x in final.split("\n")]
    here = [i for i, x in enumerate(lines, 1) if x == e["code"]] if e["code"] else []
    rule = e.get("rule") or ""
    prefix = rule.partition(":")[0]
    if tools and prefix and prefix not in ("crossfile", "sandbox-test", "pattern"):
        found, ran = tools()
        same = [f for f in found if f.rule_id == rule]
        if any(0 < f.line <= len(lines) and lines[f.line - 1] == e["code"] for f in same):
            return "as_is"
        if prefix in ran or prefix in ("rules", "slop", "quality"):
            # the rule still fires next to the old place, on code that was changed: perhaps the same problem in new words
            return "unclear" if any(abs(f.line - e["line"]) <= 15 for f in same) else "fixed"
    if not here:
        return "fixed"
    return "as_is" if any(_around(final, i) == e["around"] for i in here) else "unclear"


def compare(entries: Iterable[dict], read: Callable[[str], str | None], dismissed: Callable[[dict], bool] = lambda e: False) -> list[dict]:
    """Every finding with its `outcome`. `read`: a file of the merged code."""
    cache: dict[str, tuple[list[Finding], set[str]]] = {}
    texts: dict[str, str | None] = {}
    out = []
    for e in entries:
        path = e["path"]
        if path not in texts:
            texts[path] = read(path)
        final = texts[path]

        def tools(path: str = path, final: str | None = final) -> tuple[list[Finding], set[str]]:
            if path not in cache:
                cache[path] = _tool_findings(path, final or "")
            return cache[path]
        out.append({**e, "outcome": "dismissed" if dismissed(e) else outcome(e, final, tools)})
    return out


# ---------------- texts and numbers ----------------

def fix_rate(rows: Sequence[dict]) -> float | None:
    """Fixed findings of all that could be decided and were not dismissed."""
    done = [r for r in rows if r["outcome"] in ("fixed", "as_is", "resolved")]
    return sum(r["outcome"] != "as_is" for r in done) / len(done) if done else None


def line_of(rows: Sequence[dict]) -> str:
    """"23 findings, 18 fixed, 3 merged as-is, 2 dismissed"."""
    n = Counter(r["outcome"] for r in rows)
    parts = [f"{n[o]} {WORD[o]}" for o in (*OUTCOMES, "resolved") if n[o]]
    return f"{len(rows)} finding{'s' if len(rows) != 1 else ''}" + (": " + ", ".join(parts) if parts else "")


def markdown(rows: Sequence[dict]) -> str:
    """The comment after a merge."""
    if not rows:
        return "**After the merge:** the review of this pull request had no findings."
    out = [f"**After the merge:** {line_of(rows)}.", ""]
    for o in ("as_is", "unclear", "dismissed", "fixed"):
        some = sorted((r for r in rows if r["outcome"] == o), key=lambda r: SEVERITIES.index(r["severity"]) if r["severity"] in SEVERITIES else 9)
        if not some:
            continue
        table = [f"- {ICON[o]} `{r['path']}:{r['line']}` {r['severity']}: {r['title']}" + (f" ([ticket]({r['ticket']}))" if r.get('ticket') else "") for r in some[:30]]
        if len(some) > 30:
            table.append(f"- and {len(some) - 30} more")
        name = WORD[o][0].upper() + WORD[o][1:]
        out += [f"**{name}**", "", *table, ""] if o == "as_is" else [f"<details><summary>{name} ({len(some)})</summary>", "", *table, "", "</details>", ""]
    if any(r["outcome"] == "unclear" for r in rows):
        out.append("<sub>\"Not decided\": the reported line is still there, but the function around it changed. No tool can tell whether that solved it.</sub>")
    return "\n".join(out)


def weekly(rows: Sequence[dict], now: float | None = None) -> str:
    """The last seven days in one sentence, "" without a merge."""
    now = now or time.time()
    last = [r for r in rows if r.get("merged") and 0 <= now - r["merged"] <= WEEK]
    return f"Last week: {line_of(last).replace(': ', ', ', 1)}." if last else ""


def _group(rows: Sequence[dict], key: str) -> dict[str, dict]:
    groups: dict[str, list[dict]] = {}
    for r in rows:
        groups.setdefault(r.get(key) or "unknown", []).append(r)
    return {k: {"findings": len(v), **{o: sum(r["outcome"] == o for r in v) for o in OUTCOMES}, "fix_rate": None if (x := fix_rate(v)) is None else round(x, 3)}
            for k, v in sorted(groups.items(), key=lambda g: -len(g[1]))}


def stats(rows: Sequence[dict], now: float | None = None) -> dict:
    """Fix rates of merged findings: all together, per severity, category and developer, and per week."""
    done = [r for r in rows if r.get("merged")]
    weeks = [{**r, "week": time.strftime("%G-W%V", time.gmtime(r["merged"]))} for r in done]
    rate = fix_rate(done)
    return {"findings": len(done), **{o: sum(r["outcome"] == o for r in done) for o in OUTCOMES}, "fix_rate": None if rate is None else round(rate, 3),
            "by_severity": _group(done, "severity"), "by_category": _group(done, "category"), "by_developer": _group(done, "author"),
            "by_week": dict(sorted(_group(weeks, "week").items())), "last_week": weekly(done, now)}


# ---------------- the history of a working copy ----------------

def _folder(root: str) -> Path:
    from core.indexer import private_folder
    p = private_folder(root) / "history"
    p.mkdir(exist_ok=True)
    return p


def history(root: str) -> list[dict]:
    """Every stored finding of a working copy, oldest first."""
    out: list[dict] = []
    for p in sorted((Path(root) / ".codereview" / "history").glob("*.json")):
        try:
            rows = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        out += [r for r in rows if isinstance(r, dict) and r.get("outcome")] if isinstance(rows, list) else []
    return out


def store(root: str, review_id: str, rows: Sequence[dict], author: str = "", now: float | None = None) -> None:
    """Adds the findings of one review; the same review again replaces its earlier rows."""
    now = now or time.time()
    folder = _folder(root)
    for p in folder.glob("*.json"):
        old = json.loads(p.read_text(encoding="utf-8"))
        if any(r.get("review") == review_id for r in old):
            p.write_text(json.dumps([r for r in old if r.get("review") != review_id], indent=1), encoding="utf-8")
    path = folder / time.strftime("%Y-%m.json", time.gmtime(now))
    have = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps([*have, *({**r, "review": review_id, "author": r.get("author") or author, "merged": now} for r in rows)], indent=1), encoding="utf-8")
    tmp.replace(path)
