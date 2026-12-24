"""Parsers for JavaScript, TypeScript, Go and Java. The grammars are small packages that are installed with the project and never downloaded while
it runs. Without them (or with REPO_INDEX_TREE_SITTER=false) callers fall back to patterns."""
from __future__ import annotations

import os
import warnings
from functools import lru_cache
from typing import Any

GRAMMARS = {"javascript": ("tree_sitter_javascript", "language"), "typescript": ("tree_sitter_typescript", "language_typescript"),
            "tsx": ("tree_sitter_typescript", "language_tsx"), "go": ("tree_sitter_go", "language"), "java": ("tree_sitter_java", "language")}


@lru_cache
def _language(grammar: str) -> Any:
    try:
        import importlib

        from tree_sitter import Language
        module, name = GRAMMARS[grammar]
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            return Language(getattr(importlib.import_module(module), name)())
    except Exception:                              # not installed, or built for another version
        return None


def parser(language: str, path: str = "") -> Any:
    """A new parser (they are not shared between threads), None when there is none for this language."""
    if os.getenv("REPO_INDEX_TREE_SITTER", "true").lower() not in ("1", "true", "yes"):
        return None
    grammar = "tsx" if path.endswith((".tsx", ".jsx")) and language == "typescript" else language
    if grammar not in GRAMMARS or (found := _language(grammar)) is None:
        return None
    from tree_sitter import Parser
    return Parser(found)


def available() -> dict[str, bool]:
    return {name: _language(name) is not None for name in GRAMMARS}
