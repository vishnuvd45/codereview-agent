"""Checkers for files that are not a programming language proper: shell scripts, Dockerfiles, GitHub workflows, YAML, and cppcheck for C.

All are optional and free. When one is installed it runs (`pip install -r requirements-linters.txt` installs all but cppcheck, on Linux,
macOS and Windows); when it is not, the review says so. They read the file and execute nothing from it. Style remarks are left out: only
what can go wrong is reported.
"""
import json
import re
import subprocess
from pathlib import Path

from core.code_utils import tool_path

Item = tuple[int, int, str, str, str, str]         # line, end line, severity, title, message, rule
BINARIES = {"shellcheck": "shellcheck", "hadolint": "hadolint", "actionlint": "actionlint", "yamllint": "yamllint", "cppcheck": "cppcheck"}
HINTS = {t: "pip install -r requirements-linters.txt" for t in BINARIES} | {"cppcheck": "install cppcheck from your system's package manager"}
WORKFLOW = re.compile(r"(?:^|/)\.github/workflows/[^/]+\.ya?ml$")
# hadolint rules about size and tidiness; the rest is about builds that break, change by themselves or run as root
HADOLINT_SKIP = {"DL3008", "DL3009", "DL3013", "DL3015", "DL3016", "DL3018", "DL3019", "DL3028", "DL3033", "DL3042", "DL3045", "DL3048", "DL3059", "DL4000"}
SHELL_HIGH = {"SC2115", "SC2114"}                  # rm -rf "$dir/" with an empty variable


def tools_for(language: str, filename: str) -> list[str]:
    """The checkers for a file, by language and by its place in the repository."""
    if language == "bash":
        return ["shellcheck"]
    if language == "dockerfile":
        return ["hadolint"]
    if language == "yaml":
        return ["yamllint", *(["actionlint"] if WORKFLOW.search(filename.replace("\\", "/")) else [])]
    if language in ("c", "cpp"):
        return ["cppcheck"]
    return []


def _run(cmd: list[str], folder: Path) -> str:
    exe = tool_path(cmd[0]) or cmd[0]
    p = subprocess.run([exe, *cmd[1:]], cwd=folder, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
    if not p.stdout.strip() and p.returncode not in (0, 1) and p.stderr.strip():
        raise RuntimeError(p.stderr.strip()[:160])
    return p.stdout


def _title(message: str) -> str:
    first = re.split(r"(?<=[a-z)\"'`])\.(?:\s|$)|\bsee https?:", message.strip())[0].strip(" .")
    return (first[:1].upper() + first[1:])[:110]


def run(tool: str, path: Path) -> list[Item]:
    """What one checker says about one file. Raises when the checker itself fails."""
    name, out = path.name, []
    if tool == "shellcheck":
        for c in json.loads(_run(["shellcheck", "--format=json1", "--severity=info", name], path.parent) or "{}").get("comments", []):
            rule = f"SC{c['code']}"
            sev = "high" if rule in SHELL_HIGH or (c["level"] == "error" and rule.startswith("SC1")) else {"error": "medium", "warning": "medium"}.get(c["level"], "low")
            out.append((c["line"], c["endLine"], sev, _title(c["message"]), c["message"], rule))
    elif tool == "hadolint":
        for c in json.loads(_run(["hadolint", "--no-fail", "--format", "json", name], path.parent) or "[]"):
            if c["code"] in HADOLINT_SKIP or c["level"] == "style":
                continue
            sev = {"error": "medium", "warning": "low"}.get(c["level"], "info")
            out.append((c["line"], c["line"], sev, _title(c["message"]), c["message"], c["code"]))
    elif tool == "actionlint":
        for c in json.loads(_run(["actionlint", "-no-color", "-shellcheck=", "-pyflakes=", "-format", "{{json .}}", name], path.parent) or "[]"):
            unsafe = "untrusted" in c["message"]
            out.append((c["line"], c["line"], "high" if unsafe else "medium",
                        "Script injection: untrusted text is put into a shell script" if unsafe else _title(c["message"]),
                        c["message"], "untrusted-input" if unsafe else c["kind"]))
    elif tool == "yamllint":
        rules = "{rules: {key-duplicates: enable}}"
        for m in re.finditer(r"(?m)^[^\n]*?:(\d+):\d+: \[error\] (.+?) \(([\w-]+)\)$", _run(["yamllint", "-f", "parsable", "-d", rules, name], path.parent)):
            line, text, rule = int(m.group(1)), m.group(2), m.group(3)
            title = "The YAML file cannot be read" if rule == "syntax" else "The same key is written twice: only the last one counts"
            out.append((line, line, "high" if rule == "syntax" else "medium", title, text[:1].upper() + text[1:], rule))
    elif tool == "cppcheck":
        p = subprocess.run([tool_path("cppcheck") or "cppcheck", "--quiet", "--enable=warning,portability", "--suppress=missingInclude",
                            "--template={line}\t{severity}\t{id}\t{message}", name], cwd=path.parent, capture_output=True, text=True, errors="replace", timeout=120)
        for row in p.stderr.split("\n"):
            parts = row.split("\t")
            if len(parts) == 4 and parts[0].isdigit() and int(parts[0]) and parts[1] in ("error", "warning", "portability"):
                out.append((int(parts[0]), int(parts[0]), "high" if parts[1] == "error" else "medium", _title(parts[3]), parts[3], parts[2]))
    return out
