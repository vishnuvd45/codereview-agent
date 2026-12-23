"""Review reports: JSON, Markdown, HTML, SARIF 2.1.0 and PDF.

`build()` turns a Review into one report dict; every renderer reads only that dict, so every format shows the same
findings and the same counts. Counts are computed from the lists they describe (never stored separately), and
`check_counts()` verifies that. Values that were not measured are shown as "n/a".
"""
from __future__ import annotations

import html
import io
import json
import time

from core.models import Review

VERSION = "2.0.0"
TOOL_URI = "https://github.com/vishnuvd45/codereview-agent"
SEVERITIES = ("critical", "high", "medium", "low", "info")
VERIFIED = ("confirmed", "supported")
SECURITY = {"sql", "command", "eval", "xss", "path", "deserialize", "secret", "hash", "sensitive"}
PERFORMANCE = {"quadratic", "strbuild", "resource"}
QUALITY = {"complexity", "deadcode", "unused", "typehint", "process"}
AREAS = ("Security", "Bugs and correctness", "Performance", "Code quality")
FORMATS = {"json": "application/json", "md": "text/markdown; charset=utf-8", "html": "text/html; charset=utf-8",
           "sarif": "application/sarif+json", "pdf": "application/pdf"}


def area(f: dict) -> str:
    cat, agent, rule = f.get("category", ""), f.get("agent", ""), f.get("rule_id", "")
    if cat in SECURITY or (rule.startswith("bandit:") and cat != "process"):
        return "Security"
    if cat in PERFORMANCE or agent == "Performance":
        return "Performance"
    if cat in QUALITY or rule.startswith(("quality:", "ruff:", "mypy:")):
        return "Code quality"
    return "Bugs and correctness"


def na(v: object, unit: str = "") -> str:
    return "n/a" if v is None or v == "" else f"{v}{unit}"


def money(cost: float | None) -> str:
    """"$0.0123 (estimate ...)", "$0" for local models and cached answers, "unknown" when a hosted model has no known price."""
    if cost is None:
        return "unknown (no price for this model, set MODEL_PRICES)"
    return "$0" if not cost else f"${cost:.4f} (estimate from list prices)"


def limitations(r: Review, change: str = "") -> list[str]:
    if r.mode == "cross-file":
        return ["This file was not reviewed as a whole: it is listed because the change breaks it."]
    out = []
    for tool, st in sorted(r.tool_status.items()):
        if st != "ran":
            out.append(f"{tool} did not run: {st}")
    if r.mode == "static":
        out.append("Static-only review: deterministic tools only; no AI agents, tests or fixes.")
    elif r.sandbox_mode == "off":
        out.append("No tests were executed (sandbox off or language not supported); no finding is test-proven.")
    elif r.sandbox_mode == "local":
        out.append("Tests ran locally without container isolation (SANDBOX_MODE=local).")
    if r.cached:
        out.append("Cached result: the same file and settings were reviewed before; no model was called.")
    unverified = sum(f.status == "unverified" for f in r.findings)
    if unverified:
        out.append(f"{unverified} finding(s) are unverified AI claims (no tool or test evidence); they never block "
                   "the quality gate.")
    for e in r.errors:
        out.append(("Model fallback: " + e[len("fallback "):]) if e.startswith("fallback ") else f"Agent error: {e}")
    if (r.resources or {}).get("vram_peak_mb") is None:
        out.append("Peak VRAM not measured (no NVIDIA GPU or nvidia-smi where the review ran).")
    if change:
        out.append(f"Reviewed as part of a change ({change}): findings on lines it did not touch are not listed.")
    else:
        out.append("Only the submitted file was reviewed; cross-file issues are found only through the repository "
                   "context given to the agents.")
    return out


def _agents(r: Review) -> list[dict]:
    """One row per graph node (the same derivation the API and the database use; no database needed here)."""
    errors: dict[str, str] = {}
    for e in r.errors:
        node, _, msg = e.partition(": ")
        errors.setdefault(node, msg)
    roles = {"sandbox": "judge"}
    rows = []
    for node, ms in r.timings.items():
        prof = r.profile.get(node) or {}
        role = roles.get(node, node)
        use = r.usage.get(role) or {}
        rows.append({"agent": node, "status": "error" if node in errors else "done",
                     "seconds": round((ms or 0) / 1000, 2),
                     "model": str(prof.get("model_name") or use.get("model") or r.models.get(role, "")),
                     "tier": str(prof.get("tier") or ""), "route": r.routing.get(role, ""), "calls": int(use.get("calls") or 0),
                     "prompt_tokens": int(use.get("prompt_tokens") or 0),
                     "output_tokens": int(use.get("output_tokens") or 0),
                     "queue_wait_s": prof.get("queued") if isinstance(prof.get("queued"), (int, float)) else None,
                     "fallbacks": list(use.get("fallbacks") or []), "error": errors.get(node, "")})
    return rows


def build(r: Review, review_id: str = "", source: str = "", created: float | None = None,
          change: str = "") -> dict:
    findings = [f.model_dump() for f in r.findings]
    for f in findings:
        f["area"] = area(f)
        f["verified"] = f["status"] in VERIFIED
    verified = [f for f in findings if f["verified"]]
    unverified = [f for f in findings if not f["verified"]]
    by_area = {a: [f for f in verified if f["area"] == a] for a in AREAS}
    tests = [t.model_dump() for t in r.tests]
    fixes = [{k: v for k, v in fx.model_dump().items() if k != "checks"} | {
        "checks": [c.model_dump() for c in fx.checks]} for fx in r.fixes]
    res = r.resources or {}
    usage = {role: dict(u) for role, u in r.usage.items()}
    return {
        "report_version": 1,
        "tool": {"name": "CodeReview Agent", "version": VERSION, "uri": TOOL_URI},
        "generated": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "review": {"id": review_id, "file": r.filename, "language": r.language, "mode": r.mode, "source": source,
                   "created": created, "risk": r.risk, "summary": r.summary, "seconds": r.seconds,
                   "queue_seconds": r.queue_seconds, "cached": r.cached},
        "counts": {
            "findings": len(findings), "verified": len(verified), "unverified": len(unverified),
            "rejected": len(r.removed),
            "by_severity": {s: sum(f["severity"] == s for f in findings) for s in SEVERITIES},
            "verified_by_area": {a: len(v) for a, v in by_area.items()},
            "tests": len(tests), "tests_passed": sum(t["ok"] for t in tests),
            "fixes": len(fixes), "fixes_verified": sum(f["status"] == "verified" for f in fixes),
            "pipeline": dict(r.counts),
        },
        "verified_by_area": by_area,
        "unverified": unverified,
        "rejected": [x.model_dump() for x in r.removed],
        "tests": tests,
        "sandbox": {"mode": r.sandbox_mode, "stats": r.sandbox_stats, "log": r.sandbox_log},
        "fixes": fixes,
        "agents": _agents(r),
        "models": {"per_role": dict(r.models), "routing": dict(r.routing), "usage": usage,
                   "tokens_total": r.tokens, "cost_usd": r.cost_usd, "model_switches": r.model_switches,
                   "fallbacks": [e[len("fallback "):] for e in r.errors if e.startswith("fallback ")]},
        "resources": {"cpu_avg_pct": res.get("cpu_avg_pct"), "cpu_peak_pct": res.get("cpu_peak_pct"),
                      "ram_peak_gb": res.get("ram_peak_gb"), "ram_total_gb": res.get("ram_total_gb"),
                      "vram_peak_mb": res.get("vram_peak_mb"), "vram_total_mb": res.get("vram_total_mb"),
                      "gpu_name": res.get("gpu_name")},
        "tool_status": dict(r.tool_status),
        "limitations": limitations(r, change),
    }


def check_counts(rep: dict) -> None:
    """Raises AssertionError when a displayed count would differ from the findings actually listed."""
    listed = sum(len(v) for v in rep["verified_by_area"].values()) + len(rep["unverified"])
    c = rep["counts"]
    assert listed == c["findings"] == c["verified"] + c["unverified"], "finding counts do not match"
    assert sum(c["by_severity"].values()) == c["findings"], "severity counts do not match"
    assert len(rep["rejected"]) == c["rejected"] and len(rep["tests"]) == c["tests"], "list counts do not match"


# ---------------- renderers ----------------

def to_json(reports: list[dict]) -> str:
    return json.dumps(reports[0] if len(reports) == 1 else {"reports": reports}, indent=2, default=str)


def _md(s) -> str:
    """Table- and HTML-safe Markdown text (findings can quote untrusted code)."""
    text = str(s if s is not None else "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return text.replace("|", "\\|").replace("\n", " ")


def _finding_line(f: dict) -> str:
    where = f"L{f['line']}" if f["line"] == f["end_line"] else f"L{f['line']}-{f['end_line']}"
    tags = " · ".join(x for x in (f["status"], f"confidence {f['confidence']}", f.get("cwe"), f.get("owasp"),
                                  f.get("rule_id")) if x)
    return (f"| {f['severity']} | **{_md(f['title'])}**: {_md(f['message'])} | {where} | {_md(tags)} | "
            f"{_md(f['agent'])} |")


def to_markdown(reports: list[dict]) -> str:
    out = []
    for rep in reports:
        rv, c = rep["review"], rep["counts"]
        out += [f"# Code review report: `{rv['file']}`", "",
                f"Generated {rep['generated']} by {rep['tool']['name']} {rep['tool']['version']}"
                + (f" · review `{rv['id']}`" if rv["id"] else ""), "",
                "## Summary", "",
                f"- **Merge risk:** {rv['risk']}  ", f"- **Mode:** {rv['mode']} · **language:** {rv['language']} · "
                f"**time:** {rv['seconds']}s · **queue wait:** {na(rv['queue_seconds'], 's')}"
                + (" · cached" if rv["cached"] else ""),
                f"- **Findings:** {c['findings']} ({c['verified']} verified, {c['unverified']} unverified) · "
                f"**rejected:** {c['rejected']} · **tests passed:** {c['tests_passed']}/{c['tests']} · "
                f"**fixes verified:** {c['fixes_verified']}/{c['fixes']}",
                "- **By severity:** " + ", ".join(f"{s} {n}" for s, n in c["by_severity"].items()), "",
                f"> {_md(rv['summary'])}", ""]
        head = ["| Severity | Finding | Lines | Evidence | Agent |", "| --- | --- | --- | --- | --- |"]
        out += ["## Verified findings", ""]
        for a, fs in rep["verified_by_area"].items():
            out += [f"### {a} ({len(fs)})", ""]
            out += (head + [_finding_line(f) for f in fs] if fs else ["None."]) + [""]
        out += [f"## Unverified findings ({c['unverified']})", "",
                "AI claims without tool or test evidence. Shown for review; they never block the quality gate.", ""]
        out += (head + [_finding_line(f) for f in rep["unverified"]] if rep["unverified"] else ["None."]) + [""]
        out += [f"## Rejected findings ({c['rejected']})", ""]
        out += ([f"- ~~{_md(x['title'])}~~ ({_md(x['agent'])}): {_md(x['reason'])}" for x in rep["rejected"]]
                or ["None."]) + [""]
        st = rep["sandbox"]["stats"] or {}
        out += [f"## Tests ({c['tests_passed']}/{c['tests']} passed)", "",
                f"Sandbox: {rep['sandbox']['mode']} · exit code {na(st.get('exit_code'))} · "
                f"duration {na(st.get('duration_s'), 's')} · repairs {na(st.get('repairs'))}", ""]
        if rep["tests"]:
            out += ["| Test | Result | Outcome | Reason |", "| --- | --- | --- | --- |"]
            out += [f"| `{_md(t['name'])}` | {'pass' if t['ok'] else 'fail'} | {_md(t['outcome'])} | "
                    f"{_md(t['reason'] or t['error'])} |" for t in rep["tests"]]
        else:
            out.append("No tests ran.")
        out += ["", f"## Fixes and regression results ({c['fixes_verified']}/{c['fixes']} verified)", ""]
        for fx in rep["fixes"]:
            last = fx["checks"][-1] if fx["checks"] else {}
            out += [f"### {fx['id']} · {_md(fx['finding_title'])} · {fx['status']} · approval {fx['approval']}", "",
                    f"Lines {fx['line']}-{fx['end_line']} · regression risk {fx['regression_risk']} · "
                    f"{fx['iterations']} attempt(s){' · ' + fx['model'] if fx['model'] else ''}", "",
                    f"Tests before {last.get('tests_before') or 'n/a'} → after {last.get('tests_after') or 'n/a'} · "
                    f"fixed: {', '.join(last.get('fixed_tests') or []) or 'none'} · broken: "
                    f"{', '.join(last.get('broken_tests') or []) or 'none'} · new findings: "
                    f"{', '.join(last.get('new_findings') or []) or 'none'}", "", "```diff", fx["diff"].rstrip(), "```", ""]
        if not rep["fixes"]:
            out += ["No fixes.", ""]
        out += ["## Agent metrics", "", "| Agent | Status | Model | Time | Queue wait | Calls | Tokens in/out | "
                "Fallbacks / errors |", "| --- | --- | --- | --- | --- | --- | --- | --- |"]
        out += [f"| {a['agent']} | {a['status']} | {_md(a['model']) or '–'}{' (' + a['tier'] + ')' if a['tier'] else ''} | {a['seconds']}s | "
                f"{na(a['queue_wait_s'], 's')} | {a['calls']} | {a['prompt_tokens']}/{a['output_tokens']} | "
                f"{_md('; '.join(a['fallbacks'] + ([a['error']] if a['error'] else []))) or '–'} |"
                for a in rep["agents"]]
        m, res = rep["models"], rep["resources"]
        out += ["", "## Models, tokens and resources", "",
                f"- Tokens: {m['tokens_total']} · cost: {money(m['cost_usd'])} · model switches: {m['model_switches']} · fallbacks: "
                f"{'; '.join(m['fallbacks']) or 'none'}",
                "- Models per role: " + (", ".join(f"{k}={v}" for k, v in m["per_role"].items()) or "none"),
                f"- CPU avg/peak: {na(res['cpu_avg_pct'], '%')}/{na(res['cpu_peak_pct'], '%')} · peak RAM: "
                f"{na(res['ram_peak_gb'], ' GB')} · peak VRAM: {na(res['vram_peak_mb'], ' MB')} · GPU: "
                f"{na(res['gpu_name'])}", "", "## Limitations", ""]
        out += [f"- {_md(x)}" for x in rep["limitations"]] + ["", "---", ""]
    return "\n".join(out).rstrip("-\n ") + "\n"


CSS = """body{font:15px/1.5 system-ui,sans-serif;color:#0a2540;max-width:1100px;margin:24px auto;padding:0 16px}
h1{font-size:24px}h2{font-size:19px;margin-top:28px;border-bottom:1px solid #d6e2ef;padding-bottom:4px}h3{font-size:16px}
table{border-collapse:collapse;width:100%;margin:8px 0;font-size:13.5px}th,td{border:1px solid #d6e2ef;padding:5px 8px;
text-align:left;vertical-align:top}th{background:#eef4fa}code,pre{font-family:ui-monospace,monospace;font-size:12.5px}
pre{background:#f4f8fc;padding:10px;overflow-x:auto;border-radius:6px}.sev{font-weight:700}.critical,.high{color:#b0123f}
.medium{color:#8a5a00}.muted{color:#5a7391}.kpi{display:inline-block;margin:0 18px 8px 0}.kpi b{font-size:20px;display:block}
@media print{body{margin:0}h2{break-after:avoid}table{break-inside:auto}}"""


def _e(s) -> str:
    return html.escape(str(s if s is not None else ""))


def _ftable(fs: list[dict]) -> str:
    if not fs:
        return "<p class='muted'>None.</p>"
    rows = "".join(
        f"<tr><td class='sev {_e(f['severity'])}'>{_e(f['severity'])}</td><td><b>{_e(f['title'])}</b><br>"
        f"{_e(f['message'])}{('<br><span class=muted>Evidence: ' + _e(f['evidence']) + '</span>') if f['evidence'] else ''}"
        f"</td><td>{f['line']}–{f['end_line']}</td><td>{_e(f['status'])}<br>{_e(f['confidence'])}</td>"
        f"<td>{_e(f.get('cwe') or '–')}<br>{_e(f.get('owasp') or '')}</td><td>{_e(f.get('rule_id') or 'AI')}<br>"
        f"{_e(f['agent'])}</td></tr>" for f in fs)
    return ("<table><tr><th>Severity</th><th>Finding</th><th>Lines</th><th>Status</th><th>CWE / OWASP</th>"
            f"<th>Rule / agent</th></tr>{rows}</table>")


def to_html(reports: list[dict]) -> str:
    body = []
    for rep in reports:
        rv, c, st = rep["review"], rep["counts"], rep["sandbox"]["stats"] or {}
        kpis = [(rv["risk"], "merge risk"), (c["findings"], "findings"), (c["verified"], "verified"),
                (c["rejected"], "rejected"), (f"{c['tests_passed']}/{c['tests']}", "tests passed"),
                (f"{c['fixes_verified']}/{c['fixes']}", "fixes verified"), (f"{rv['seconds']}s", "time")]
        body.append(f"<h1>Code review report: <code>{_e(rv['file'])}</code></h1><p class=muted>Generated "
                    f"{_e(rep['generated'])} by {_e(rep['tool']['name'])} {_e(rep['tool']['version'])} · "
                    f"{_e(rv['mode'])} mode · {_e(rv['language'])}{(' · review ' + _e(rv['id'])) if rv['id'] else ''}"
                    f"{' · cached' if rv['cached'] else ''}</p>"
                    + "".join(f"<span class=kpi><b>{_e(v)}</b>{_e(k)}</span>" for v, k in kpis)
                    + f"<h2>Summary</h2><p>{_e(rv['summary'])}</p><p class=muted>By severity: "
                    + ", ".join(f"{s} {n}" for s, n in c["by_severity"].items()) + "</p><h2>Verified findings</h2>")
        for a, fs in rep["verified_by_area"].items():
            body.append(f"<h3>{_e(a)} ({len(fs)})</h3>{_ftable(fs)}")
        body.append(f"<h2>Unverified findings ({c['unverified']})</h2><p class=muted>AI claims without tool or test "
                    f"evidence; they never block the quality gate.</p>{_ftable(rep['unverified'])}")
        body.append(f"<h2>Rejected findings ({c['rejected']})</h2>" + ("<ul>" + "".join(
            f"<li><s>{_e(x['title'])}</s> <span class=muted>({_e(x['agent'])})</span>: {_e(x['reason'])}</li>"
            for x in rep["rejected"]) + "</ul>" if rep["rejected"] else "<p class=muted>None.</p>"))
        body.append(f"<h2>Tests ({c['tests_passed']}/{c['tests']} passed)</h2><p class=muted>Sandbox "
                    f"{_e(rep['sandbox']['mode'])} · exit code {_e(na(st.get('exit_code')))} · duration "
                    f"{_e(na(st.get('duration_s'), 's'))}</p>" + ("<table><tr><th>Test</th><th>Result</th>"
                    "<th>Outcome</th><th>Reason / error</th></tr>" + "".join(
                        f"<tr><td><code>{_e(t['name'])}</code></td><td>{'pass' if t['ok'] else 'fail'}</td>"
                        f"<td>{_e(t['outcome'])}</td><td>{_e(t['reason'] or t['error'])}</td></tr>"
                        for t in rep["tests"]) + "</table>" if rep["tests"] else "<p class=muted>No tests ran.</p>")
                    + (f"<details><summary>Sandbox output</summary><pre>{_e(rep['sandbox']['log'])}</pre></details>"
                       if rep["sandbox"]["log"] else ""))
        body.append(f"<h2>Fixes and regression results ({c['fixes_verified']}/{c['fixes']} verified)</h2>")
        for fx in rep["fixes"]:
            last = fx["checks"][-1] if fx["checks"] else {}
            body.append(f"<h3>{_e(fx['id'])} · {_e(fx['finding_title'])} · {_e(fx['status'])} · approval "
                        f"{_e(fx['approval'])}</h3><p>{_e(fx['explanation'])} <span class=muted>regression risk "
                        f"{_e(fx['regression_risk'])} · {fx['iterations']} attempt(s) · tests before "
                        f"{_e(last.get('tests_before') or 'n/a')} → after {_e(last.get('tests_after') or 'n/a')} · "
                        f"fixed {_e(', '.join(last.get('fixed_tests') or []) or 'none')} · broken "
                        f"{_e(', '.join(last.get('broken_tests') or []) or 'none')}</span></p>"
                        f"<pre>{_e(fx['diff'])}</pre>")
        if not rep["fixes"]:
            body.append("<p class=muted>No fixes.</p>")
        body.append("<h2>Agent metrics</h2><table><tr><th>Agent</th><th>Status</th><th>Model</th><th>Time</th>"
                    "<th>Queue wait</th><th>Calls</th><th>Tokens in/out</th><th>Fallbacks / errors</th></tr>" + "".join(
                        f"<tr><td>{_e(a['agent'])}</td><td>{_e(a['status'])}</td><td>{_e(a['model'] or '–')}{' (' + _e(a['tier']) + ')' if a['tier'] else ''}</td>"
                        f"<td>{a['seconds']}s</td><td>{_e(na(a['queue_wait_s'], 's'))}</td><td>{a['calls']}</td>"
                        f"<td>{a['prompt_tokens']}/{a['output_tokens']}</td><td>"
                        f"{_e('; '.join(a['fallbacks'] + ([a['error']] if a['error'] else [])) or '–')}</td></tr>"
                        for a in rep["agents"]) + "</table>")
        m, res = rep["models"], rep["resources"]
        body.append(f"<h2>Models, tokens and resources</h2><ul><li>Tokens {m['tokens_total']} · cost {_e(money(m['cost_usd']))} · model switches "
                    f"{m['model_switches']} · fallbacks {_e('; '.join(m['fallbacks']) or 'none')}</li><li>Models per "
                    f"role: {_e(', '.join(f'{k}={v}' for k, v in m['per_role'].items()) or 'none')}</li><li>CPU "
                    f"avg/peak {_e(na(res['cpu_avg_pct'], '%'))}/{_e(na(res['cpu_peak_pct'], '%'))} · peak RAM "
                    f"{_e(na(res['ram_peak_gb'], ' GB'))} · peak VRAM {_e(na(res['vram_peak_mb'], ' MB'))} · GPU "
                    f"{_e(na(res['gpu_name']))}</li></ul><h2>Limitations</h2><ul>"
                    + "".join(f"<li>{_e(x)}</li>" for x in rep["limitations"]) + "</ul>")
    title = _e(reports[0]["review"]["file"]) if len(reports) == 1 else f"{len(reports)} files"
    return (f"<!doctype html><html lang=en><head><meta charset=utf-8><meta name=viewport "
            f"content='width=device-width,initial-scale=1'><title>Code review report: {title}</title>"
            f"<style>{CSS}</style></head><body>{'<hr>'.join(body)}</body></html>\n")


# ---------------- SARIF 2.1.0 ----------------

LEVEL = {"critical": "error", "high": "error", "medium": "warning", "low": "note", "info": "note"}
SECURITY_SEVERITY = {"critical": "9.5", "high": "8.0", "medium": "5.5", "low": "3.0", "info": "1.0"}


def to_sarif(reports: list[dict]) -> str:
    """One run; verified findings use the level of their severity, unverified AI claims are always `note`."""
    rules: dict[str, dict] = {}
    results = []
    for rep in reports:
        uri = rep["review"]["file"]
        for f in [x for fs in rep["verified_by_area"].values() for x in fs] + rep["unverified"]:
            rid = f.get("rule_id") or f"ai/{f['category']}"
            if rid not in rules:
                tags = [t for t in (f["area"].lower(), f.get("cwe"), (f.get("owasp") or "").split(" ")[0]) if t]
                props = {"tags": tags}
                if f["area"] == "Security":
                    props["security-severity"] = SECURITY_SEVERITY[f["severity"]]
                rules[rid] = {"id": rid, "name": rid.replace(":", "/"), "shortDescription": {"text": f["title"][:200]},
                              "properties": props}
            res = {
                "ruleId": rid, "ruleIndex": list(rules).index(rid),
                "level": LEVEL[f["severity"]] if f["verified"] else "note",
                "message": {"text": f"{f['title']}: {f['message']}"[:2000]},
                "locations": [{"physicalLocation": {"artifactLocation": {"uri": uri},
                                                    "region": {"startLine": max(1, f["line"]),
                                                               "endLine": max(1, f["end_line"], f["line"])}}}],
                "partialFingerprints": {"codereviewFindingId": f["id"] or f"{uri}:{f['line']}:{rid}"},
                "properties": {"severity": f["severity"], "confidence": f["confidence"], "status": f["status"],
                               "verified": f["verified"], "agent": f["agent"], "area": f["area"],
                               "cwe": f.get("cwe", ""), "owasp": f.get("owasp", ""), "evidence": f.get("evidence", "")},
            }
            if f.get("quote"):
                res["locations"][0]["physicalLocation"]["region"]["snippet"] = {"text": f["quote"]}
            results.append(res)
    run = {
        "tool": {"driver": {"name": "CodeReview Agent", "version": VERSION, "semanticVersion": VERSION,
                            "informationUri": TOOL_URI, "rules": list(rules.values())}},
        "results": results,
        "invocations": [{"executionSuccessful": not any(a["status"] == "error" for rep in reports
                                                        for a in rep["agents"])}],
        "properties": {"reviews": [{"id": r["review"]["id"], "file": r["review"]["file"], "risk": r["review"]["risk"],
                                    "mode": r["review"]["mode"], "counts": r["counts"]} for r in reports]},
    }
    return json.dumps({"$schema": "https://json.schemastore.org/sarif-2.1.0.json", "version": "2.1.0",
                       "runs": [run]}, indent=2)


# ---------------- PDF (reportlab) ----------------

def to_pdf(reports: list[dict]) -> bytes:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import PageBreak, Paragraph, Preformatted, SimpleDocTemplate, Spacer, Table, TableStyle
    ss = getSampleStyleSheet()
    small = ParagraphStyle("small", parent=ss["BodyText"], fontSize=8.5, leading=10.5)
    code = ParagraphStyle("code", parent=ss["Code"], fontSize=7.5, leading=9)
    def p(s, st=small):
        return Paragraph(html.escape(str(s if s is not None else "")), st)
    grid = TableStyle([("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#c9d6e3")),
                       ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#eef4fa")),
                       ("VALIGN", (0, 0), (-1, -1), "TOP"), ("FONTSIZE", (0, 0), (-1, -1), 8.5)])
    width = A4[0] - 30 * mm

    def table(head, rows, ratios):
        data = [[p(h) for h in head]] + [[c if not isinstance(c, str) else p(c) for c in r] for r in rows]
        t = Table(data, colWidths=[width * x for x in ratios], repeatRows=1)
        t.setStyle(grid)
        return t

    def ftable(fs):
        if not fs:
            return p("None.")
        return table(["Severity", "Finding", "Lines", "Status", "CWE / OWASP", "Rule / agent"],
                     [[f["severity"], f"{f['title']}: {f['message']}", f"{f['line']}-{f['end_line']}",
                       f"{f['status']} / {f['confidence']}", f"{f.get('cwe') or '-'} {f.get('owasp') or ''}",
                       f"{f.get('rule_id') or 'AI'} / {f['agent']}"] for f in fs],
                     (0.09, 0.39, 0.08, 0.13, 0.16, 0.15))

    story = []
    for i, rep in enumerate(reports):
        rv, c, st = rep["review"], rep["counts"], rep["sandbox"]["stats"] or {}
        if i:
            story.append(PageBreak())
        story += [Paragraph(f"Code review report: {html.escape(rv['file'])}", ss["Title"]),
                  p(f"Generated {rep['generated']} by {rep['tool']['name']} {rep['tool']['version']} · {rv['mode']} "
                    f"mode · {rv['language']}" + (f" · review {rv['id']}" if rv["id"] else "")),
                  Spacer(1, 6), Paragraph("Summary", ss["Heading2"]),
                  table(["Merge risk", "Findings", "Verified", "Unverified", "Rejected", "Tests passed",
                         "Fixes verified", "Time"],
                        [[rv["risk"], str(c["findings"]), str(c["verified"]), str(c["unverified"]),
                          str(c["rejected"]), f"{c['tests_passed']}/{c['tests']}",
                          f"{c['fixes_verified']}/{c['fixes']}", f"{rv['seconds']}s"]], [1 / 8] * 8),
                  Spacer(1, 4), p(rv["summary"]),
                  p("By severity: " + ", ".join(f"{s} {n}" for s, n in c["by_severity"].items())),
                  Paragraph("Verified findings", ss["Heading2"])]
        for a, fs in rep["verified_by_area"].items():
            story += [Paragraph(f"{a} ({len(fs)})", ss["Heading3"]), ftable(fs)]
        story += [Paragraph(f"Unverified findings ({c['unverified']})", ss["Heading2"]),
                  p("AI claims without tool or test evidence; they never block the quality gate."),
                  ftable(rep["unverified"]),
                  Paragraph(f"Rejected findings ({c['rejected']})", ss["Heading2"])]
        story += [p(f"{x['title']} ({x['agent']}): {x['reason']}") for x in rep["rejected"]] or [p("None.")]
        story += [Paragraph(f"Tests ({c['tests_passed']}/{c['tests']} passed)", ss["Heading2"]),
                  p(f"Sandbox {rep['sandbox']['mode']} · exit code {na(st.get('exit_code'))} · duration "
                    f"{na(st.get('duration_s'), 's')}")]
        story.append(table(["Test", "Result", "Outcome", "Reason / error"],
                           [[t["name"], "pass" if t["ok"] else "fail", t["outcome"], (t["reason"] or t["error"])[:400]]
                            for t in rep["tests"]], (0.3, 0.1, 0.15, 0.45)) if rep["tests"] else p("No tests ran."))
        story.append(Paragraph(f"Fixes and regression results ({c['fixes_verified']}/{c['fixes']} verified)",
                               ss["Heading2"]))
        for fx in rep["fixes"]:
            last = fx["checks"][-1] if fx["checks"] else {}
            story += [Paragraph(html.escape(f"{fx['id']} · {fx['finding_title']} · {fx['status']} · approval "
                                            f"{fx['approval']}"), ss["Heading3"]),
                      p(f"{fx['explanation']} Regression risk {fx['regression_risk']} · {fx['iterations']} attempt(s) · "
                        f"tests before {last.get('tests_before') or 'n/a'} → after {last.get('tests_after') or 'n/a'} · "
                        f"broken: {', '.join(last.get('broken_tests') or []) or 'none'}"),
                      Preformatted(fx["diff"][:3000], code, maxLineLength=110)]
        if not rep["fixes"]:
            story.append(p("No fixes."))
        story += [Paragraph("Agent metrics", ss["Heading2"]),
                  table(["Agent", "Status", "Model", "Time", "Queue", "Calls", "Tokens in/out", "Fallbacks / errors"],
                        [[a["agent"], a["status"], a["model"] or "-", f"{a['seconds']}s", na(a["queue_wait_s"], "s"),
                          str(a["calls"]), f"{a['prompt_tokens']}/{a['output_tokens']}",
                          "; ".join(a["fallbacks"] + ([a["error"]] if a["error"] else [])) or "-"]
                         for a in rep["agents"]], (0.12, 0.08, 0.17, 0.08, 0.08, 0.07, 0.12, 0.28))]
        m, res = rep["models"], rep["resources"]
        story += [Paragraph("Models, tokens and resources", ss["Heading2"]),
                  p(f"Tokens {m['tokens_total']} · cost {money(m['cost_usd'])} · model switches {m['model_switches']} · fallbacks "
                    f"{'; '.join(m['fallbacks']) or 'none'}"),
                  p("Models per role: " + (", ".join(f"{k}={v}" for k, v in m["per_role"].items()) or "none")),
                  p(f"CPU avg/peak {na(res['cpu_avg_pct'], '%')}/{na(res['cpu_peak_pct'], '%')} · peak RAM "
                    f"{na(res['ram_peak_gb'], ' GB')} · peak VRAM {na(res['vram_peak_mb'], ' MB')} · GPU "
                    f"{na(res['gpu_name'])}"),
                  Paragraph("Limitations", ss["Heading2"])] + [p("• " + x) for x in rep["limitations"]]
    buf = io.BytesIO()
    title = reports[0]["review"]["file"] if len(reports) == 1 else f"{len(reports)} files"
    SimpleDocTemplate(buf, pagesize=A4, leftMargin=15 * mm, rightMargin=15 * mm, topMargin=15 * mm,
                      bottomMargin=15 * mm, title=f"Code review report: {title}", author="CodeReview Agent").build(story)
    return buf.getvalue()


def render(fmt: str, reports: list[dict]) -> bytes:
    if fmt not in FORMATS:
        raise ValueError(f"format must be one of {', '.join(FORMATS)}")
    for rep in reports:
        check_counts(rep)
    if fmt == "pdf":
        return to_pdf(reports)
    text = {"json": to_json, "md": to_markdown, "html": to_html, "sarif": to_sarif}[fmt](reports)
    return text.encode("utf-8")
