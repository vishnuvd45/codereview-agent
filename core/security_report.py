"""The report of a security review: HTML (one file, no external parts), PDF, JSON for a SIEM, Markdown and SARIF. All of them read the dict of `build`."""
from __future__ import annotations

import html
import io
import json
import time
from collections import Counter
from collections.abc import Sequence

from core import compliance
from core.models import Review
from core.report import TOOL_URI, VERSION

SEVERITIES = ("critical", "high", "medium", "low", "info")
VERIFIED = ("confirmed", "supported")
FORMATS = ("html", "pdf", "json", "md", "sarif")
DISCLAIMER = ("The controls name the part of a standard a finding belongs to. They help to prepare an audit; this report is not one, and an empty list does not mean that a "
              "standard is met. An automatic review finds a part of the problems of a system.")


def build(title: str, reviews: Sequence[Review], status: dict[str, str], generated: float | None = None) -> dict:
    """The report as data. Counts are made from the list they describe."""
    rows = []
    for r in reviews:
        for f in r.findings:
            rows.append({"id": f.id, "file": r.filename, "line": f.line, "severity": f.severity, "action": compliance.DEADLINE[f.severity], "title": f.title, "description": f.message, "evidence": f.evidence,
                         "status": f.status, "verified": f.status in VERIFIED, "cwe": f.cwe, "owasp": f.owasp, "controls": f.controls, "rule": f.rule_id or "ai", "found_by": f.agent,
                         "suggestion": f.fix or f.idea})
    rows.sort(key=lambda x: (not x["verified"], SEVERITIES.index(x["severity"]), x["file"], x["line"]))
    proven = [x for x in rows if x["verified"]]
    return {"schema": "codereview-agent/security-report/1", "title": title, "generated": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(generated)),
            "tool": {"name": "CodeReview Agent", "version": VERSION, "uri": TOOL_URI},
            "counts": {"findings": len(rows), "verified": len(proven), "unverified": len(rows) - len(proven), "files": len({x["file"] for x in rows}),
                       "by_severity": {s: sum(x["severity"] == s for x in proven) for s in SEVERITIES}, "by_owasp": dict(Counter(x["owasp"] for x in proven if x["owasp"]).most_common())},
            "controls": compliance.by_standard([f for r in reviews for f in r.findings if f.status in VERIFIED]), "checks": status, "findings": rows, "note": DISCLAIMER}


def to_json(rep: dict) -> str:
    return json.dumps(rep, indent=2) + "\n"


def _md(text: str) -> str:
    return " ".join(str(text).split()).replace("|", "\\|").replace("<", "&lt;")


def to_markdown(rep: dict) -> str:
    c = rep["counts"]
    out = [f"# Security report: {_md(rep['title'])}", "", f"{rep['generated']} · {rep['tool']['name']} {rep['tool']['version']}", "",
           "| Severity | Verified findings | What to do |", "| --- | ---: | --- |", *(f"| {s} | {n} | {compliance.DEADLINE[s]} |" for s, n in c["by_severity"].items()), "", "## Findings", ""]
    for x in rep["findings"]:
        tags = " · ".join(t for t in (x["cwe"], x["owasp"], x["rule"]) if t)
        out += [f"### {x['severity'].upper()}: {_md(x['title'])}{'' if x['verified'] else ' (not proven)'}", "", f"`{x['file']}:{x['line']}` · {tags}", "", _md(x["description"]), ""]
        if x["evidence"]:
            out += [f"Evidence: {_md(x['evidence'])}", ""]
        if x["controls"]:
            out += [f"Controls: {', '.join(x['controls'])}", ""]
    if not rep["findings"]:
        out += ["No security finding.", ""]
    out += ["## Controls", ""]
    for standard, controls in rep["controls"].items():
        out.append(f"- **{standard}**: " + (", ".join(f"{k} ({n})" for k, n in controls.items()) or "no finding touches it"))
    out += ["", "## What was checked", "", *(f"- {k}: {_md(v)}" for k, v in rep["checks"].items()), "", rep["note"], ""]
    return "\n".join(out)


CSS = """:root{color-scheme:light dark;--bg:#fff;--fg:#16202b;--muted:#5a6b7b;--line:#d8e0e8;--card:#f5f8fb}@media(prefers-color-scheme:dark){:root{--bg:#10161d;--fg:#e6edf3;--muted:#9aa9b8;--line:#2b3743;--card:#18212b}}
*{box-sizing:border-box}body{font:15px/1.55 system-ui,sans-serif;background:var(--bg);color:var(--fg);max-width:1000px;margin:0 auto;padding:32px 20px}h1{font-size:26px;margin:0 0 4px}h2{font-size:19px;margin:36px 0 12px}
.muted{color:var(--muted)}.row{display:flex;gap:12px;flex-wrap:wrap}.kpi{flex:1 1 130px;background:var(--card);border:1px solid var(--line);border-radius:8px;padding:12px 14px}.kpi b{display:block;font-size:26px}
.f{border:1px solid var(--line);border-left:5px solid var(--c);border-radius:6px;padding:12px 16px;margin:12px 0;break-inside:avoid}.f h3{margin:0 0 4px;font-size:16px}.f p{margin:6px 0}code{font:13px ui-monospace,monospace;overflow-wrap:anywhere}
pre{background:var(--card);padding:8px 10px;border-radius:6px;overflow:auto}.critical{--c:#b3123b}.high{--c:#d9480f}.medium{--c:#c98a00}.low{--c:#3b7dd8}.info{--c:#7a8794}.sev{color:var(--c);font-weight:600}
table{border-collapse:collapse;width:100%}td,th{border-bottom:1px solid var(--line);text-align:left;padding:7px 8px;vertical-align:top}.tag{display:inline-block;border:1px solid var(--line);border-radius:4px;padding:0 6px;margin:2px 4px 2px 0;font-size:12.5px}"""


def to_html(rep: dict) -> str:
    e, c = lambda s: html.escape(str(s)), rep["counts"]
    out = [f"<h1>Security report: {e(rep['title'])}</h1><p class=muted>{e(rep['generated'])} · {e(rep['tool']['name'])} {e(rep['tool']['version'])}</p><div class=row>"]
    out += [f"<div class='kpi {s}'><b class=sev>{n}</b>{s}<br><span class=muted>{e(compliance.DEADLINE[s])}</span></div>" for s, n in c["by_severity"].items()]
    out.append(f"</div><p class=muted>{c['verified']} verified and {c['unverified']} unproven finding(s) in {c['files']} file(s). Counts above are verified findings.</p><h2>Findings</h2>")
    for x in rep["findings"]:
        tags = "".join(f"<span class=tag>{e(t)}</span>" for t in (x["cwe"], x["owasp"], x["rule"], *x["controls"]) if t)
        out.append(f"<div class='f {x['severity']}'><h3><span class=sev>{x['severity']}</span> {e(x['title'])}{'' if x['verified'] else ' <span class=muted>(not proven)</span>'}</h3><code>{e(x['file'])}:{x['line']}</code>"
                   f"<p>{e(x['description'])}</p>" + (f"<p class=muted>Evidence: {e(x['evidence'])}</p>" if x["evidence"] else "") + (f"<pre>{e(x['suggestion'])}</pre>" if x["suggestion"] else "") + f"<div>{tags}</div></div>")
    if not rep["findings"]:
        out.append("<p>No security finding.</p>")
    if c["by_owasp"]:
        out.append("<h2>OWASP Top 10</h2><table><tr><th>Category</th><th>Findings</th></tr>" + "".join(f"<tr><td>{e(k)}</td><td>{n}</td></tr>" for k, n in c["by_owasp"].items()) + "</table>")
    out.append("<h2>Controls</h2><table><tr><th>Standard</th><th>Controls with findings</th></tr>" + "".join(
        f"<tr><td>{e(s)}</td><td>{', '.join(f'{e(k)} ({n})' for k, n in v.items()) or '<span class=muted>no finding touches it</span>'}</td></tr>" for s, v in rep["controls"].items()) + "</table>")
    out.append("<h2>What was checked</h2><table>" + "".join(f"<tr><td>{e(k)}</td><td>{e(v)}</td></tr>" for k, v in rep["checks"].items()) + f"</table><p class=muted>{e(rep['note'])}</p>")
    return (f"<!doctype html><html lang=en><head><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'><title>Security report: {e(rep['title'])}</title><style>{CSS}</style></head>"
            f"<body>{''.join(out)}</body></html>\n")


def to_pdf(rep: dict) -> bytes:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import KeepTogether, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
    ss = getSampleStyleSheet()
    small = ParagraphStyle("small", parent=ss["BodyText"], fontSize=9.5, leading=12.5)
    muted = ParagraphStyle("muted", parent=small, textColor=colors.HexColor("#5a6b7b"), fontSize=8.5, leading=11)
    tint = {"critical": "#b3123b", "high": "#d9480f", "medium": "#a87200", "low": "#2c66b8", "info": "#5a6b7b"}

    def p(text: object, style: ParagraphStyle = small) -> Paragraph:
        return Paragraph(html.escape(str(text)), style)

    def table(rows: list[list], widths: list[float]) -> Table:
        t = Table(rows, colWidths=[w * mm for w in widths], repeatRows=1)
        t.setStyle(TableStyle([("LINEBELOW", (0, 0), (-1, -1), 0.4, colors.HexColor("#d8e0e8")), ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#eef4fa")), ("VALIGN", (0, 0), (-1, -1), "TOP")]))
        return t
    c = rep["counts"]
    story = [Paragraph(f"Security report: {html.escape(rep['title'])}", ss["Title"]), p(f"{rep['generated']} · {rep['tool']['name']} {rep['tool']['version']}", muted), Spacer(1, 8),
             table([[p("Severity"), p("Verified findings"), p("What to do")], *([p(s), p(n), p(compliance.DEADLINE[s])] for s, n in c["by_severity"].items())], [40, 45, 95]), Paragraph("Findings", ss["Heading2"])]
    for x in rep["findings"]:
        head = f"<font color='{tint[x['severity']]}'><b>{x['severity'].upper()}</b></font> <b>{html.escape(x['title'])}</b>{'' if x['verified'] else ' (not proven)'}"
        tags = " · ".join(t for t in (x["cwe"], x["owasp"], x["rule"]) if t)
        story.append(KeepTogether([Paragraph(head, small), p(f"{x['file']}:{x['line']} · {tags}", muted), p(x["description"][:1500]), *([p(f"Controls: {', '.join(x['controls'])}", muted)] if x["controls"] else []), Spacer(1, 7)]))
    if not rep["findings"]:
        story.append(p("No security finding."))
    story += [Paragraph("Controls", ss["Heading2"]), table([[p("Standard"), p("Controls with findings")], *([p(s), p(", ".join(f"{k} ({n})" for k, n in v.items()) or "no finding touches it")] for s, v in rep["controls"].items())], [40, 140]),
              Paragraph("What was checked", ss["Heading2"]), table([[p("Check"), p("Result")], *([p(k), p(v)] for k, v in rep["checks"].items())], [45, 135]), Spacer(1, 8), p(rep["note"], muted)]
    buf = io.BytesIO()
    SimpleDocTemplate(buf, pagesize=A4, leftMargin=15 * mm, rightMargin=15 * mm, topMargin=15 * mm, bottomMargin=15 * mm, title=f"Security report: {rep['title']}", author="CodeReview Agent").build(story)
    return buf.getvalue()


def render(fmt: str, title: str, reviews: Sequence[Review], status: dict[str, str]) -> bytes:
    """The report in one of FORMATS."""
    if fmt not in FORMATS:
        raise ValueError(f"format must be one of {', '.join(FORMATS)}")
    if fmt == "sarif":
        from core import report
        return report.render("sarif", [report.build(r, source="security") for r in reviews])
    rep = build(title, reviews, status)
    return to_pdf(rep) if fmt == "pdf" else {"html": to_html, "json": to_json, "md": to_markdown}[fmt](rep).encode("utf-8")
