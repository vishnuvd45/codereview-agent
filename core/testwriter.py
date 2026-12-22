"""Test generation in parts, so one answer never has to hold the tests of a whole file.

Laptop, deep mode: the 7B test writer fell back to 3B, 3B kept writing until the 4,096-token cap, and the review went on
with no test at all. Three rules prevent that:

1. A Python file with more than CHUNK functions is split: one request per CHUNK functions, merged afterwards. A part
   that fails does not cost the others.
2. A part that fails is asked again with the standard-mode test writer and a smaller request (half the functions, fewer
   tests), never with the same request. Only when that fails too is the part given up, and the trace says so.
3. A smaller model than planned gets fewer tests to write (TIER_SHARE).

Files in other languages are asked for in one request (their test files cannot simply be joined); rules 2 and 3 apply.
"""
from __future__ import annotations

import ast
import re
from collections.abc import Callable, Sequence

CHUNK = 3                 # functions per request
MAX_CHUNKS = 4            # requests per review; larger files get more functions per request instead
MAX_TESTS = 6             # per request
MAX_FAILED_RETRIES = 2    # smaller requests that also fail before the rest of the file is left untested
# Output tokens per request. Python: a hard limit, because a smaller request follows (a small model that repeats itself
# filled 4,096 tokens three times on the laptop). None = the client's own rule: once more with twice the budget.
BUDGET = {"full": 2500, "reduced": 1400}


def budget(level: str, language: str) -> int | None:
    return BUDGET[level] if language == "python" or level == "reduced" else None


TIER_SHARE = {"large": 1.0, "medium": 2 / 3, "small": 1 / 3}
TIER_ORDER = ("large", "medium", "small")


def functions(code: str, language: str) -> list[str]:
    """Public functions and methods worth testing, in file order ([] when the language is not split)."""
    if language != "python":
        return []
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError):
        return []
    out = []
    for n in tree.body:
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and not n.name.startswith("_"):
            out.append(n.name)
        elif isinstance(n, ast.ClassDef) and not n.name.startswith("_"):
            out += [f"{n.name}.{m.name}" for m in n.body
                    if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef)) and not m.name.startswith("_")] or [n.name]
    return out


def chunks(names: Sequence[str]) -> list[list[str]]:
    """Groups of CHUNK functions; [[]] means one request for the whole file."""
    if len(names) <= CHUNK:
        return [[]]
    size = max(CHUNK, -(-len(names) // MAX_CHUNKS))
    return [list(names[i:i + size]) for i in range(0, len(names), size)]


def how_many(n_functions: int, planned: str, actual: str) -> str:
    """The number of tests to ask for, as prompt text: two per function, at most MAX_TESTS, and proportionally fewer
    when a smaller model than planned answers. `n_functions` 0 = the whole file."""
    top = MAX_TESTS if not n_functions else min(MAX_TESTS, 2 * n_functions)
    if TIER_ORDER.index(actual) > TIER_ORDER.index(planned):
        top = max(1, round(top * TIER_SHARE[actual] / TIER_SHARE[planned]))
    if top <= 2:
        return str(top)
    return f"{max(2, top - 2)} to {top}"


def merge(parts: Sequence[str]) -> str:
    """Joins Python test files. A test name used twice would silently replace the first one, so it gets a number."""
    seen: set[str] = set()
    out = []
    for part in parts:
        own = set(names := list(dict.fromkeys(re.findall(r"(?m)^(?:async )?def (test_\w+)", part))))
        for name in names:
            new, k = name, 2
            while new in seen or (new != name and new in own):
                new, k = f"{name}_{k}", k + 1
            if new != name:
                part = re.sub(rf"\b{re.escape(name)}\b", new, part)
            seen.add(new)
        if part.strip():
            out.append(part.strip("\n"))
    return "\n\n\n".join(out) + ("\n" if out else "")


def write(ask: Callable[[Sequence[str], str], str], retry: Callable[[Sequence[str], str], str], code: str, language: str,
          log: Callable[[str, str], None]) -> str:
    """`ask(functions, level)` returns test source; `retry` does the same with the standard-mode writer. `level` is
    "full" or "reduced". Raises the last error only when no part produced a test."""
    names = functions(code, language)
    parts: list[str] = []
    last: Exception | None = None
    failed = 0
    groups = chunks(names)
    if len(groups) > 1:
        log(f"{len(names)} functions: {len(groups)} requests of up to {len(groups[0])} functions", "info")
    for group in groups:
        try:
            parts.append(ask(group, "full"))
            continue
        except Exception as e:
            last = e
            if failed >= MAX_FAILED_RETRIES:
                log(f"tests for {', '.join(group) or 'the file'} failed ({str(e)[:140]}); smaller requests failed before, "
                    "so this part stays untested", "warn")
                continue
            log(f"tests for {', '.join(group) or 'the file'} failed ({str(e)[:140]}); asking the standard-mode test "
                "writer for fewer tests", "warn")
        todo = group or names
        half = max(1, -(-len(todo) // 2))
        for small in ([todo[i:i + half] for i in range(0, len(todo), half)] or [[]]):
            try:
                parts.append(retry(small, "reduced"))
            except Exception as e:
                last, failed = e, failed + 1
                log(f"no tests for {', '.join(small) or 'the file'}: {str(e)[:140]}", "warn")
                if "Cannot reach" in str(e) or "not found" in str(e):
                    raise                              # the server or the model is missing: asking again cannot help
                if failed >= MAX_FAILED_RETRIES:
                    break
    if last is not None and not any(p.strip() for p in parts):
        raise last
    return merge(parts) if language == "python" and len(parts) > 1 else "".join(parts[:1])
