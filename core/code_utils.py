"""Small helpers for working with source code."""
from pathlib import PurePosixPath

LANGUAGES = {
    "py": "python", "js": "javascript", "jsx": "javascript", "mjs": "javascript", "ts": "typescript",
    "tsx": "typescript", "java": "java", "go": "go", "rb": "ruby", "php": "php", "cs": "csharp",
    "rs": "rust", "kt": "kotlin", "swift": "swift", "c": "c", "h": "c", "cpp": "cpp", "cc": "cpp",
    "cxx": "cpp", "hpp": "cpp", "scala": "scala", "dart": "dart", "lua": "lua", "pl": "perl", "r": "r",
    "sql": "sql", "sh": "bash", "tf": "terraform", "yaml": "yaml", "yml": "yaml",
}
REVIEWABLE = set(LANGUAGES)


def language_of(filename: str) -> str:
    return LANGUAGES.get(PurePosixPath(filename).suffix.lstrip(".").lower(), "code")


def is_reviewable(filename: str) -> bool:
    name = filename.lower()
    if any(part in name for part in ("node_modules/", "vendor/", "dist/", ".min.", "migrations/")):
        return False
    return PurePosixPath(name).suffix.lstrip(".") in REVIEWABLE


def numbered(code: str) -> str:
    """Prefix each line with its number so models can cite exact lines."""
    return "\n".join(f"{i:>4}| {line}" for i, line in enumerate(code.split("\n"), start=1))


def line_count(code: str) -> int:
    return len(code.rstrip("\n").split("\n")) if code.strip() else 0
