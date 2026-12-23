"""Small helpers for working with source code."""
import re
import shutil
import sys
from pathlib import Path, PurePosixPath

LANGUAGES = {
    "py": "python", "js": "javascript", "jsx": "javascript", "mjs": "javascript", "ts": "typescript",
    "tsx": "typescript", "java": "java", "go": "go", "rb": "ruby", "php": "php", "cs": "csharp",
    "rs": "rust", "kt": "kotlin", "swift": "swift", "c": "c", "h": "c", "cpp": "cpp", "cc": "cpp",
    "cxx": "cpp", "hpp": "cpp", "scala": "scala", "dart": "dart", "lua": "lua", "pl": "perl", "r": "r",
    "sql": "sql", "sh": "bash", "tf": "terraform", "yaml": "yaml", "yml": "yaml",
}
REVIEWABLE = set(LANGUAGES)
DOCKERFILE = re.compile(r"(?i)^(?:dockerfile|containerfile)(?:\.[\w-]+)?$|\.dockerfile$")      # Dockerfile, Dockerfile.dev, app.dockerfile


def language_of(filename: str) -> str:
    p = PurePosixPath(filename.replace("\\", "/"))
    known = LANGUAGES.get(p.suffix.lstrip(".").lower())
    return known or ("dockerfile" if DOCKERFILE.search(p.name) else "code")


def is_reviewable(filename: str) -> bool:
    name = filename.lower()
    if any(part in name for part in ("node_modules/", "vendor/", "dist/", ".min.", "migrations/")):
        return False
    return PurePosixPath(name).suffix.lstrip(".") in REVIEWABLE or language_of(name) == "dockerfile"


def numbered(code: str) -> str:
    """Prefix each line with its number so models can cite exact lines."""
    return "\n".join(f"{i:>4}| {line}" for i, line in enumerate(code.split("\n"), start=1))


def line_count(code: str) -> int:
    return len(code.rstrip("\n").split("\n")) if code.strip() else 0


def tool_path(name: str) -> str | None:
    """Executable for a command-line tool. The running Python's own scripts folder comes first, so tools installed in a
    virtual environment are found even when it is not activated (scripts\\setup.ps1 and run.ps1 call
    .venv\\Scripts\\python.exe directly, so .venv\\Scripts is not on PATH); then PATH."""
    exe = Path(sys.executable)
    for folder in (exe.parent, exe.parent / "Scripts", exe.parent / "bin"):
        found = shutil.which(name, path=str(folder))
        if found:
            return found
    return shutil.which(name)
