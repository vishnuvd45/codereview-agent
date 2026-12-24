"""Helpers the graph nodes use to clean and check what the models return."""
import re

from core.models import CriticFinding, Finding, RawFinding
from core.policy import SEV_ORDER
from core.policy import overall_risk as _policy_risk

NUM_PREFIX = re.compile(r"^\s*\d+\|\s?")
CODE_CHARS = set("()=[]{}'\"_.,+-*/<>%#@")


def _is_prose(line: str) -> bool:
    """'Use parameterized queries. Replace line 10 with:' is advice, not code."""
    t = line.strip().rstrip(":")
    words = t.split()
    return len(words) >= 4 and t[:1].isupper() and not (CODE_CHARS & set(t.replace(". ", " ").rstrip(".")))


def _clean_fix(fix: str, original: list[str]) -> str:
    if not fix or not fix.strip():
        return ""
    lines = fix.rstrip().split("\n")
    if all(NUM_PREFIX.match(l) or not l.strip() for l in lines):  # model copied the line numbers
        lines = [NUM_PREFIX.sub("", l) for l in lines]
    lines = [l for l in lines if not _is_prose(l)]
    while lines and not lines[0].strip():
        lines.pop(0)
    fixed = "\n".join(lines).rstrip()
    if not fixed.strip():
        return ""
    if fixed.strip() == "\n".join(original).strip():
        return ""  # "fix" that changes nothing
    return fixed


QUOTE_PREFIX = re.compile(r"(?m)^\s*(?:L(?:ine )?)?\d+\s*[|:]\s?")


def _flat(text: str) -> str:
    """Code without what a model changes when it copies: white space and the kind of quotation marks."""
    return re.sub(r"\s+", "", text).replace("'", '"').replace("`", '"')


def _loose_match(q: str, reported: int, src: list[str]) -> int | None:
    """The first line of a quote that covers several lines, is shortened with "...", or has other spacing or quotation marks."""
    whole, owner = [], []
    for i, line in enumerate(src, 1):
        t = _flat(line)
        whole.append(t)
        owner += [i] * len(t)
    text = "".join(whole)
    pieces = [p for p in (_flat(p) for p in re.split(r"\.\.\.|\u2026", q.strip("`"))) if len(p) >= 8]
    if not pieces or any(p not in text for p in pieces):
        return None
    return min((owner[m.start()] for m in re.finditer(re.escape(pieces[0]), text)), key=lambda i: abs(i - reported))


def anchor_line(quote: str, reported: int, src: list[str]) -> int | None:
    """Find the line the model quoted, closest to the line it reported. None if the quote is not in the file."""
    q = QUOTE_PREFIX.sub("", quote or "").strip()
    if len(q) < 3:                                 # no quote: the reported line, or the first one with code after it
        return next((i for i in range(reported, min(reported + 3, len(src)) + 1) if src[i - 1].strip()), reported)
    exact = [i + 1 for i, l in enumerate(src) if l.strip() == q]
    partial = [i + 1 for i, l in enumerate(src) if len(q) >= 8 and q in l]
    hits = exact or partial
    if not hits:
        return _loose_match(q, reported, src)
    return min(hits, key=lambda i: abs(i - reported))


def clean_findings(raw: list[RawFinding | CriticFinding], code: str, agent: str | None = None) -> list[Finding]:
    """Anchor line numbers to the quoted code, clamp to the file, drop empty or duplicate findings."""
    src = code.rstrip("\n").split("\n")
    n = len(src)
    out: list[Finding] = []
    seen = set()
    for f in raw:
        if not f.title.strip():
            continue
        start = max(1, min(n, int(f.line or 1)))
        end = max(start, min(n, int(f.end_line or start)))
        quote = getattr(f, "quote", "") or ""
        anchored = anchor_line(quote, start, src)
        missing_quote = anchored is None
        if anchored and anchored != start:
            end, start = min(n, end + anchored - start), anchored
        if end - start > 40:  # a "finding" spanning a whole file is not a line comment
            end = start
        key = (start, f.title.strip().lower())
        if key in seen:
            continue
        seen.add(key)
        out.append(Finding(
            agent=agent or getattr(f, "agent", "") or "Reviewer",
            line=start, end_line=end, severity=f.severity,
            title=f.title.strip()[:100], message=f.message.strip(),
            evidence=getattr(f, "evidence", "") or "",
            fix=_clean_fix(f.fix, src[start - 1:end]),
            quote="__MISSING__" + quote if missing_quote else quote.strip(),
        ))
    out.sort(key=lambda x: (SEV_ORDER[x.severity], x.line))
    return out


def overall_risk(findings: list[Finding]) -> str:
    return _policy_risk(findings)
