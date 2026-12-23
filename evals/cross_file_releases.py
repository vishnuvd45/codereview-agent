"""False alarms of the cross-file checks, measured on real code: consecutive releases of well-known packages.

A released package works, so a report that the new version calls something it removed is most likely wrong. This says nothing about
how many real problems the checks find (tests/test_pr_reviewer.py has those cases); it says how often they cry wolf.

    python -m evals.cross_file_releases            # downloads wheels from PyPI into a temporary folder; nothing is executed
"""
from __future__ import annotations

import subprocess  # nosec B404
import sys
import tempfile
import zipfile
from pathlib import Path

from core import change_source, cross_file, pr_reviewer, repo_index

PAIRS = [("requests", "2.28.2", "2.32.3"), ("celery", "5.2.7", "5.4.0"), ("scrapy", "2.8.0", "2.11.0"), ("flask", "2.2.5", "3.0.0"),
         ("starlette", "0.27.0", "0.37.2"), ("fastapi", "0.95.2", "0.110.0"), ("httpx", "0.23.3", "0.27.0"), ("rich", "12.6.0", "13.7.1"),
         ("werkzeug", "2.2.3", "3.0.1"), ("black", "22.12.0", "24.2.0"), ("uvicorn", "0.20.0", "0.29.0"), ("django", "4.1.13", "5.0.6"),
         ("pydantic", "1.10.15", "2.7.1"), ("langchain-core", "0.1.52", "0.2.43"), ("poetry", "1.6.1", "1.8.3"), ("pytest", "7.4.4", "8.2.2"),
         ("mkdocs", "1.4.3", "1.6.0"), ("jinja2", "2.11.3", "3.1.4")]


def _run(*args: str, cwd: Path | None = None) -> bool:
    return subprocess.run(args, cwd=cwd, capture_output=True).returncode == 0  # nosec B603


def _repository(folder: Path, name: str, versions: tuple[str, str]) -> bool:
    """A git repository with one commit per version."""
    repo = folder / "repo"
    repo.mkdir(parents=True)
    _run("git", "init", "-q", cwd=repo)
    for v in versions:
        wheels = folder / v
        if not _run(sys.executable, "-m", "pip", "download", "-q", "--no-deps", "--only-binary", ":all:", f"{name}=={v}", "-d", str(wheels)):
            return False
        _run("git", "rm", "-rqf", ".", cwd=repo)
        with zipfile.ZipFile(next(wheels.glob("*.whl"))) as z:
            z.extractall(repo)                                 # zipfile keeps members inside the folder
        _run("git", "add", "-A", cwd=repo)
        _run("git", "-c", "user.name=x", "-c", "user.email=x@example.com", "-c", "commit.gpgsign=false", "commit", "-qm", v, cwd=repo)
    return True


def main() -> int:
    repo_index.MAX_FILES = 3000
    files = found = pairs = 0
    for name, old, new in PAIRS:
        with tempfile.TemporaryDirectory(prefix="cra-rel-", ignore_cleanup_errors=True) as tmp:
            if not _repository(Path(tmp), name, (old, new)):
                print(f"{name} {old} -> {new}: not available for this Python")
                continue
            with change_source.from_git(str(Path(tmp) / "repo"), "HEAD~1..HEAD") as cs:
                hits = cross_file.check(cs.files, cs.read, cs.before, repo_index.build(cs.root or ""), pr_reviewer.dependency_files(cs.root or ""))
                print(f"{name} {old} -> {new}: {len(cs.files)} files changed, {len(hits)} reported")
                for x in hits:
                    print(f"    {x.path}:{x.finding.line} {x.finding.rule_id} {x.finding.title}")
                files, found, pairs = files + len(cs.files), found + len(hits), pairs + 1
    print(f"{pairs} releases, {files} changed files, {found} reported")
    return 0


if __name__ == "__main__":
    sys.exit(main())
