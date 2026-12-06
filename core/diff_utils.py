"""Helpers for unified diffs.

GitHub only accepts inline comments on lines that appear in the PR diff.
We number the added/context lines so the LLM can point at real line numbers,
and we drop any comment that targets a line outside the diff.
"""
import re

HUNK_HEADER = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def commentable_lines(patch: str) -> set[int]:
    """New-file line numbers that GitHub allows comments on (added + context lines)."""
    lines: set[int] = set()
    new_line = 0
    for raw in patch.splitlines():
        header = HUNK_HEADER.match(raw)
        if header:
            new_line = int(header.group(1))
            continue
        if raw.startswith("-") or raw.startswith("\\"):
            continue  # removed line or "\ No newline at end of file"
        lines.add(new_line)
        new_line += 1
    return lines


def added_lines(patch: str) -> set[int]:
    """New-file line numbers added or changed by the patch (the lines a PR review is scoped to)."""
    lines: set[int] = set()
    new_line = 0
    for raw in patch.splitlines():
        header = HUNK_HEADER.match(raw)
        if header:
            new_line = int(header.group(1))
            continue
        if raw.startswith("-") or raw.startswith("\\"):
            continue
        if raw.startswith("+"):
            lines.add(new_line)
        new_line += 1
    return lines


def number_patch(patch: str) -> str:
    """Prefix each new-side line with its line number so the model can cite it.

    Example output:
        @@ -1,3 +1,4 @@
           1 | import os
           2 |+import sys
             |-import re
    """
    out: list[str] = []
    new_line = 0
    for raw in patch.splitlines():
        header = HUNK_HEADER.match(raw)
        if header:
            new_line = int(header.group(1))
            out.append(raw)
            continue
        if raw.startswith("\\"):
            continue
        if raw.startswith("-"):
            out.append(f"     |{raw}")
            continue
        out.append(f"{new_line:>4} |{raw}")
        new_line += 1
    return "\n".join(out)
