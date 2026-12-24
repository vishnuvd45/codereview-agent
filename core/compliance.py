"""Which controls of SOC 2, PCI DSS 4.0, HIPAA and the GDPR a security finding touches.

A pointer for the person who prepares an audit: "this finding belongs to these controls". It is not an audit and does not say that a control is met or
failed. The mapping goes by CWE; each group names controls about the same subject."""
from __future__ import annotations

from core.models import Finding

STANDARDS = ("SOC 2", "PCI DSS 4.0.1", "HIPAA", "GDPR")
GROUPS: dict[str, tuple[set[int], tuple[str, ...], str]] = {
    # subject: (CWE numbers, controls, words)
    "injection": ({20, 22, 77, 78, 79, 89, 94, 95, 611, 643, 917, 918, 502, 1321, 1336, 1333, 352, 601},
                  ("SOC 2 CC6.6", "SOC 2 CC8.1", "PCI DSS 4.0.1 6.2.4", "HIPAA 164.312(c)(1)", "GDPR Art. 32(1)(b)"), "attacks on the application's input"),
    "credentials": ({259, 321, 522, 538, 798}, ("SOC 2 CC6.1", "PCI DSS 4.0.1 8.6.2", "HIPAA 164.312(d)", "GDPR Art. 32(1)(b)"), "credentials in code"),
    "cryptography": ({208, 256, 261, 295, 311, 319, 326, 327, 328, 330, 338, 916}, ("SOC 2 CC6.1", "SOC 2 CC6.7", "PCI DSS 4.0.1 4.2.1", "PCI DSS 4.0.1 8.3.2", "HIPAA 164.312(a)(2)(iv)", "HIPAA 164.312(e)(1)",
                                                                                      "GDPR Art. 32(1)(a)"), "encryption and hashing"),
    "access": ({284, 285, 287, 306, 384, 613, 639, 862, 863, 915, 732}, ("SOC 2 CC6.1", "SOC 2 CC6.3", "PCI DSS 4.0.1 7.2.1", "HIPAA 164.312(a)(1)", "GDPR Art. 25", "GDPR Art. 32(1)(b)"), "who may do what"),
    "disclosure": ({200, 201, 209, 215, 359, 524, 532}, ("SOC 2 CC6.1", "SOC 2 C1.1", "PCI DSS 4.0.1 3.4.1", "HIPAA 164.502(b)", "GDPR Art. 5(1)(f)"), "data that reaches the wrong people"),
    "components": ({829, 1104, 1357, 1395}, ("SOC 2 CC7.1", "PCI DSS 4.0.1 6.3.3", "HIPAA 164.308(a)(1)(ii)(A)", "GDPR Art. 32(1)(d)"), "software of others"),
    "configuration": ({16, 489, 605, 668, 942, 1188}, ("SOC 2 CC6.6", "SOC 2 CC7.1", "PCI DSS 4.0.1 2.2.1", "HIPAA 164.308(a)(1)(ii)(B)", "GDPR Art. 32(1)(b)"), "settings"),
    "integrity": ({362, 367, 353, 494}, ("SOC 2 PI1.3", "PCI DSS 4.0.1 6.2.4", "HIPAA 164.312(c)(1)", "GDPR Art. 5(1)(d)"), "correct data"),
}
DEADLINE = {"critical": "must be fixed before the merge", "high": "fix within the sprint", "medium": "track", "low": "advisory", "info": "advisory"}


def controls_of(cwe: str) -> list[str]:
    """The controls for a CWE id such as "CWE-89", none for an unknown one."""
    number = int(cwe[4:]) if cwe.startswith("CWE-") and cwe[4:].isdigit() else 0
    return next((list(controls) for numbers, controls, _ in GROUPS.values() if number in numbers), [])


def attach(findings: list[Finding]) -> None:
    """Writes the controls into the findings that have a CWE."""
    for f in findings:
        f.controls = controls_of(f.cwe)


def by_standard(findings: list[Finding]) -> dict[str, dict[str, int]]:
    """standard -> control -> number of findings that touch it."""
    out: dict[str, dict[str, int]] = {s: {} for s in STANDARDS}
    for f in findings:
        for c in f.controls:
            standard = next(s for s in STANDARDS if c.startswith(s))
            name = c[len(standard):].strip()
            out[standard][name] = out[standard].get(name, 0) + 1
    return {s: dict(sorted(v.items(), key=lambda x: (-x[1], x[0]))) for s, v in out.items()}
