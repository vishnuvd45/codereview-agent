"""Dependency audit for CI: pip-audit, with exceptions that end by themselves.

    pip install pip-audit && python scripts/audit_deps.py [requirements.txt]

A known vulnerability fails the check. The only way past it is an entry in ACCEPTED, and an entry counts only while the
advisory lists NO fixed version: as soon as a fix is published the check fails again and says what to upgrade.
"""
import json
import subprocess
import sys

# advisory id -> (package, why the vulnerable code cannot be reached here)
ACCEPTED = {
    "CVE-2026-137940": ("pillow", "crash in PIL.ImageMath (INT32_MIN / -1 on a crafted TIFF). Pillow is installed only because "
                        "reportlab needs it for PDF reports; neither reportlab nor this project uses ImageMath, and "
                        "reports contain no images (tests/test_standards.py checks this)."),
}


def judge(report: dict) -> tuple[list[str], list[str]]:
    """(problems that fail the check, accepted ones) from pip-audit's JSON report."""
    bad, accepted = [], []
    for dep in report.get("dependencies", []):
        for v in dep.get("vulns", []):
            ids = {v["id"], *v.get("aliases", [])}
            fixes = v.get("fix_versions") or []
            known = next((a for a in ACCEPTED if a in ids and ACCEPTED[a][0] == dep["name"].lower()), None)
            line = f"{dep['name']} {dep['version']} {v['id']}"
            if known and not fixes:
                accepted.append(f"{line}: no fixed version yet. {ACCEPTED[known][1]}")
            elif fixes:
                bad.append(f"{line}: fixed in {', '.join(fixes)}. Upgrade it (requirements.txt and requirements.lock)"
                           + (f" and remove {known} from ACCEPTED in scripts/audit_deps.py." if known else "."))
            else:
                bad.append(f"{line}: no fixed version yet. Check whether the vulnerable code is used here.")
    return bad, accepted


def main() -> int:
    req = sys.argv[1] if len(sys.argv) > 1 else "requirements.txt"
    p = subprocess.run([sys.executable, "-m", "pip_audit", "-r", req, "-f", "json"], capture_output=True, text=True)
    try:
        report = json.loads(p.stdout)
    except json.JSONDecodeError:                       # the audit did not run: that is a failure, not a pass
        print(p.stdout + p.stderr, file=sys.stderr)
        return 2
    skipped = [f"{d['name']}: {d['skip_reason']}" for d in report.get("dependencies", []) if d.get("skip_reason")]
    bad, accepted = judge(report)
    for label, items in (("NOT AUDITED", skipped), ("ACCEPTED", accepted), ("VULNERABLE", bad)):
        for i in items:
            print(f"{label}  {i}")
    print(f"{len(report.get('dependencies', []))} packages audited, {len(bad)} problem(s), {len(accepted)} accepted")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
