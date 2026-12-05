"""Prompt compression for large files, keeping the original line numbers.

Small files are sent whole. For files longer than COMPRESS_OVER_LINES (default 150), each agent gets:
imports and top-level statements, every function/class signature, and windows of lines around what that agent
cares about (security-relevant lines for the security agent, loops for performance, static findings for the critic).
Omitted ranges are shown as "... lines 40-88 omitted ...", so line numbers in answers still match the file.
"""
import os
import re

SIGNATURE = re.compile(r"^\s*(def |async def |class |function |func |fn |public |private |protected |static |export )")
ROLE_SIGNALS = {
    "security": re.compile(r"(?i)execute|query|sql|select|insert|update|delete|subprocess|system\(|exec|eval|pickle|"
                           r"yaml|open\(|request|http|passw|token|secret|key|auth|jwt|login|session|cookie|crypt|"
                           r"hash|md5|sha1|innerHTML|path|upload|\$_|req\."),
    "performance": re.compile(r"(?m)^\s*(for|while)\b|\.forEach\(|\.map\(|\.filter\(|\bfor\s*\(|execute\(|query\(|"
                              r"sorted\(|\.sort\(|\+=|in \w+\b|\.count\(|\.index\("),
    "bug": re.compile(r"/|%|\[|\]|len\(|\.get\(|None|null|undefined|if |else|return|raise|throw|except|catch|"
                      r"commit|rollback|-=|\+="),
}


def threshold() -> int:
    return int(os.getenv("COMPRESS_OVER_LINES", "150"))


def focus_for(code: str, role: str) -> set[int]:
    pattern = ROLE_SIGNALS.get(role)
    if not pattern:
        return set(range(1, code.count("\n") + 2))
    return {i for i, line in enumerate(code.split("\n"), start=1) if pattern.search(line)}


def excerpt(code: str, focus: set[int], context: int = 3) -> str:
    lines = code.rstrip("\n").split("\n")
    keep: set[int] = set()
    for i, line in enumerate(lines, start=1):
        s = line.strip()
        top_level = line and not line[0].isspace() and s and not s.startswith(("#", "//"))
        if SIGNATURE.match(line) or top_level:
            keep.add(i)
    for n in focus:
        keep.update(range(max(1, n - context), min(len(lines), n + context) + 1))
    out, skipped_from = [], None
    for i, line in enumerate(lines, start=1):
        if i in keep:
            if skipped_from is not None:
                out.append(f"     ... lines {skipped_from}-{i - 1} omitted ...")
                skipped_from = None
            out.append(f"{i:>4}| {line}")
        elif skipped_from is None:
            skipped_from = i
    if skipped_from is not None:
        out.append(f"     ... lines {skipped_from}-{len(lines)} omitted ...")
    return "\n".join(out)


def listing(code: str, focus: set[int] | None) -> str:
    """Numbered listing: whole file when small (or no focus), an excerpt when large."""
    from core.code_utils import numbered
    if focus is None or code.count("\n") + 1 <= threshold():
        return numbered(code)
    return excerpt(code, focus)
