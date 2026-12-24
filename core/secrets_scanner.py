"""Finds credentials in source and configuration files.

Two ways: formats that providers document (an AWS key, a GitHub token ...), and `password = "..."` style assignments whose value looks random enough.
A finding never contains the secret: only its kind, its first characters and its length. Placeholders, references to the environment and
documented example keys are left out. Files that usually hold secrets (.env, private keys) are not opened; that such a file is in the
repository at all is the finding."""
from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Iterable

from core.models import Finding
from core.repo_index import is_denied

AGENT = "Security: secrets"
KNOWN: tuple[tuple[str, str, str], ...] = (       # name, pattern with the secret as group 1, severity
    ("AWS access key", r"\b((?:AKIA|ASIA)[0-9A-Z]{16})\b", "critical"),
    ("AWS secret key", r"(?i)aws.{0,20}?(?:secret|sk).{0,20}?['\"=:\s]([A-Za-z0-9/+]{40})(?![A-Za-z0-9/+=])", "critical"),
    ("GitHub token", r"\b((?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{60,})\b", "critical"),
    ("GitLab token", r"\b(glpat-[A-Za-z0-9_-]{20,})", "critical"),
    ("Slack token", r"\b(xox[abprs]-[A-Za-z0-9-]{10,})", "critical"),
    ("Slack webhook", r"(https://hooks\.slack\.com/services/T[A-Z0-9]+/B[A-Z0-9]+/[A-Za-z0-9]{20,})", "high"),
    ("Stripe live key", r"\b((?:sk|rk)_live_[A-Za-z0-9]{20,})", "critical"),
    ("Stripe test key", r"\b((?:sk|rk)_test_[A-Za-z0-9]{20,})", "low"),
    ("Google API key", r"\b(AIza[0-9A-Za-z_-]{35})\b", "high"),
    ("Google OAuth secret", r"\b(GOCSPX-[A-Za-z0-9_-]{28})", "critical"),
    ("Anthropic API key", r"\b(sk-ant-[A-Za-z0-9_-]{30,})", "critical"),
    ("OpenAI API key", r"\b(sk-(?:proj-|svcacct-)?[A-Za-z0-9_-]{32,})", "critical"),
    ("Hugging Face token", r"\b(hf_[A-Za-z]{34})\b", "high"),
    ("npm token", r"\b(npm_[A-Za-z0-9]{36})\b", "critical"),
    ("PyPI token", r"\b(pypi-[A-Za-z0-9_-]{50,})", "critical"),
    ("SendGrid key", r"\b(SG\.[A-Za-z0-9_-]{22}\.[A-Za-z0-9_-]{43})", "critical"),
    ("Twilio key", r"\b(SK[0-9a-f]{32})\b", "high"),
    ("Azure storage key", r"AccountKey=([A-Za-z0-9+/]{86}==)", "critical"),
    ("Private key", r"(-----BEGIN (?:[A-Z ]+ )?PRIVATE KEY-----)", "critical"),
    ("JSON Web Token", r"\b(eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{20,})", "medium"),
    ("Password in a connection string", r"\b[a-z][a-z0-9+.-]{2,20}://[^\s:/@'\"]+:([^\s@/'\"]{4,})@(?!(?:[\w.-]*example\b|localhost|127\.0|host\b|www\.))[\w.-]+", "high"),
)
PATTERNS = [(name, re.compile(p), sev) for name, p, sev in KNOWN]
NAMED = re.compile(r"""(?ix)(?P<name>[\w.-]*(?:passw(?:or)?d|passphrase|secret|token|api[_-]?key|apikey|access[_-]?key|private[_-]?key|credential|auth[_-]?key|client[_-]?secret)[\w.-]*)
                   ["']?\s*(?:=>|:=|=|:)\s*(?P<q>["'`])(?P<value>[^"'`\n]{8,200})(?P=q)""")
YAML_NAMED = re.compile(r"""(?ix)^\s*-?\s*(?P<name>[\w.-]*(?:passw(?:or)?d|secret|token|api[_-]?key|access[_-]?key|private[_-]?key)[\w.-]*)\s*[:=]\s*(?P<value>[^\s"'#$<{][^\s#]{7,200})\s*(?:\#.*)?$""")
PLAIN_FILES = re.compile(r"\.(ya?ml|properties|ini|cfg|conf|toml|env\.\w+|tf)$|(^|/)Dockerfile", re.I)
PLACEHOLDER = re.compile(r"(?i)example|placeholder|change.?me|your[_-]|<[^>]*>|\$\{|\{\{|%[(s]|x{4,}|\*{3,}|\.\.\.|dummy|sample|fake|redacted|insert|replace|todo|not.?set|undefined|none$|null$|^test|_here$|-here$|os\.environ|getenv|process\.env|secrets?\.")
WORDY = re.compile(r"^[a-z]+(?:[ _./:-][a-z]+)*$|^[A-Z][A-Z_]+$|^[\w./-]+\.(?:py|js|ts|json|ya?ml|txt|pem|html)$|^https?://|^\.{0,2}/[\w/{}.-]*$")
SKIP = re.compile(r"(^|/)(package-lock\.json|yarn\.lock|pnpm-lock\.yaml|poetry\.lock|uv\.lock|Cargo\.lock|go\.sum|composer\.lock|requirements\.lock)$|\.(min\.js|map|svg|ipynb|lock)$")
MAX_LINE, MAX_PER_FILE = 4000, 25
MIN_ENTROPY = 3.0


def entropy(text: str) -> float:
    """Shannon entropy in bits per character: about 2 to 3 for words, 4 and more for random keys."""
    n = len(text)
    return -sum(c / n * math.log2(c / n) for c in Counter(text).values()) if n else 0.0


def masked(value: str) -> str:
    """What may be shown of a secret."""
    if value.startswith("-----"):
        return "a private key block"
    return f"{value[:4]}... ({len(value)} characters)"


def _finding(kind: str, severity: str, line: int, value: str, how: str, status: str = "confirmed") -> Finding:
    return Finding(agent=AGENT, line=line, end_line=line, severity=severity, title=f"{kind} in the source",
                   message=f"{masked(value)} is written into this file. Everybody who can read the repository has it, and it stays in the git history after it is deleted. "
                           "Revoke it at the provider first, then read a new one from the environment or a secret store.",
                   evidence=how, status=status, confidence="high" if status == "confirmed" else "medium", rule_id="secrets:" + re.sub(r"\W+", "-", kind.lower()), category="secret",
                   cwe="CWE-798", owasp="A07:2021 Identification and Authentication Failures")


def _random_enough(value: str) -> bool:
    kinds = sum(bool(re.search(p, value)) for p in (r"[a-z]", r"[A-Z]", r"\d", r"[^\w]"))
    return entropy(value) >= MIN_ENTROPY and kinds >= 2 and not WORDY.match(value) and " " not in value.strip()


def scan(path: str, text: str, lines: Iterable[int] | None = None) -> list[Finding]:
    """Secrets in one file. `lines`: only these (the added lines of a change)."""
    if SKIP.search(path):
        return []
    wanted = set(lines) if lines is not None else None
    test = bool(re.search(r"(^|/)(tests?|__tests__|spec|fixtures?|testdata)/|(^|/)test_|[._](test|spec)\.", path))
    out: list[Finding] = []
    rows = text.split("\n")
    for n, row in enumerate(rows, 1):
        if wanted is not None and n not in wanted or not row.strip():
            continue
        row = row[:MAX_LINE]
        taken: list[tuple[int, int]] = []
        for name, pattern, severity in PATTERNS:
            for m in pattern.finditer(row):
                value = m.group(1)
                if any(a < m.end(1) and m.start(1) < b for a, b in taken) or PLACEHOLDER.search(value) or name.startswith("Password") and (test or re.fullmatch(r"(?i)pass(word)?|postgres|root|admin|user|secret|guest|localhost", value)):
                    continue
                if name == "Private key" and not re.search(r"[A-Za-z0-9+/=]{40}", "\n".join(rows[n - 1:n + 3])[m.end(1):]):
                    continue                       # only the words, as in code that looks for keys
                if name != "Private key" and entropy(value) < 2.5:             # AKIAAAAAAAAAAAAAAAAA
                    continue
                taken.append(m.span(1))
                out.append(_finding(name, severity, n, value, f"the format of a {name}"))
        found = [NAMED.finditer(row)] + ([YAML_NAMED.finditer(row)] if PLAIN_FILES.search(path) else [])
        for m in (x for it in found for x in it):
            value, name = m.group("value"), m.group("name")
            if any(a < m.end("value") and m.start("value") < b for a, b in taken) or PLACEHOLDER.search(value) or test or not _random_enough(value):
                continue
            if re.search(r"(?i)(hash|digest|url|uri|path|file|field|header|param|name|id|label|regex|pattern|type|expiry|algorithm)$", name) or re.match(r"(?i)^\W*(def|class|function)\b", row):
                continue
            taken.append(m.span("value"))
            out.append(_finding("Hardcoded credential", "high", n, value, f"`{name}` is set to a text with {entropy(value):.1f} bits per character", "supported"))
        if len(out) >= MAX_PER_FILE:
            break
    return out


def committed_secret_file(path: str) -> Finding | None:
    """A file that is there to hold secrets should not be in a repository. Its content is not read."""
    if not is_denied(path) or re.search(r"(?i)\.(pub|crt|cer|example|sample|template|dist)$|example|\.(py|js|ts|go|java|rb|md)$", path):
        return None
    return Finding(agent=AGENT, line=1, end_line=1, severity="high", title="A file for secrets is part of the repository",
                   message=f"`{path}` usually holds keys or passwords. If it does, revoke them, remove the file from git and add it to .gitignore.",
                   evidence="its name; the content was not read", status="supported", confidence="medium", rule_id="secrets:file", category="secret", cwe="CWE-538",
                   owasp="A05:2021 Security Misconfiguration")
