"""The security review: `python cli.py --security` for a repository, with file names, with --diff and with --pr.

On top of the usual review: secrets (core/secrets_scanner.py), vulnerable packages and signs of bad ones (core/cve_checker.py), the controls of audit
standards each finding belongs to (core/compliance.py). Of the agents only the security reviewer runs, with critic, verifier and fixes; of the tools'
findings only those about security are shown. For a whole repository no model is used: rules, secrets and packages of every file."""
from __future__ import annotations

import os
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from core import compliance, cve_checker, policy, repo_index, secrets_scanner, verify
from core.code_utils import is_reviewable, language_of
from core.cross_file import Located
from core.diff_parser import FileChange
from core.feedback import is_security
from core.models import Finding, Review

MAX_FILES, MAX_BYTES = 5000, 400_000
TEXT = (".py", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".java", ".kt", ".go", ".rb", ".php", ".cs", ".c", ".h", ".cpp", ".rs", ".sh", ".ps1", ".yml", ".yaml", ".json", ".toml", ".ini", ".cfg",
        ".conf", ".properties", ".xml", ".tf", ".sql", ".html", ".md", ".txt", ".env", ".gradle", ".groovy", ".vue", ".svelte")
Status = dict[str, str]


def only_security(review: Review) -> Review:
    """The same review with its security findings only, each with its controls."""
    kept = [f for f in review.findings if (is_security(f) or f.category in policy.SECURITY) and f.category != "process"]     # "a process is started" is a hint, not a weakness
    compliance.attach(kept)
    ids = {f.id for f in kept}
    return review.model_copy(update={"findings": kept, "fixes": [x for x in review.fixes if x.finding_id in ids], "risk": policy.overall_risk(kept),
                                     "summary": verify.summarize(kept, 0, review.tests)})


def _packages(new: Sequence[cve_checker.Package], cve: bool, status: Status) -> list[tuple[str, Finding]]:
    """What is known about these packages. Without the user's yes no name leaves the machine."""
    out = cve_checker.typosquats(new)
    exact = [p for p in new if p.version]
    how = cve_checker.wanted(cve)
    if not new:
        status["known vulnerabilities"] = "no package to check"
    elif not how:
        status["known vulnerabilities"] = ("not checked: it sends package names and versions (no code) to osv.dev. Turn it on with --cve, `security: {cve: true}` in .codereview.yml or OSV_LOOKUP=on, "
                                           "or work offline with OSV_DB=<folder with OSV records>")
    else:
        try:
            known = cve_checker.offline(exact, os.environ["OSV_DB"].strip()) if how == "offline" else cve_checker.online(exact)
            out += cve_checker.vulnerable(exact, known)
            loose = len(new) - len(exact)
            status["known vulnerabilities"] = f"{len(exact)} package(s) checked {'offline' if how == 'offline' else 'with osv.dev'}" + (f", {loose} without an exact version not checked" if loose else "")
        except cve_checker.LookupFailed as e:
            status["known vulnerabilities"] = f"NOT CHECKED: {e}"
    return out


def scan_change(changes: Sequence[FileChange], read: Callable[[str], str | None], before: Callable[[str], str | None], cve: bool = False) -> tuple[list[Located], Status]:
    """Secrets on added lines, new packages and new entries of manifests, files for secrets that were added."""
    out: list[Located] = []
    status: Status = {}
    new: list[cve_checker.Package] = []
    n = 0
    for c in changes:
        if c.status == "deleted" or c.binary:
            continue
        if c.status in ("added", "renamed", "copied") and (f := secrets_scanner.committed_secret_file(c.path)):
            out.append(Located(c.path, f))
        if repo_index.is_denied(c.path):
            continue
        text = read(c.path)
        if text is None:                           # only the diff is known: the added lines are enough for secrets
            rows = {x.new: x.text for h in c.hunks for x in h.lines if x.new}
            text = "\n".join(rows.get(i, "") for i in range(1, max(rows, default=0) + 1))
        n += 1
        out += [Located(c.path, f) for f in secrets_scanner.scan(c.path, text, c.added)]
        out += [Located(c.path, f) for f in cve_checker.suspicious(c.path, text) if f.line in c.added]
        if cve_checker.MANIFEST.search(c.path):
            had = {p.key for p in cve_checker.packages_of(c.old_path or c.path, before(c.old_path) or "")} if c.old_path else set()
            new += [p for p in cve_checker.packages_of(c.path, text) if p.key not in had]
    status["secrets"] = f"{n} changed file(s), added lines only"
    out += [Located(p, f) for p, f in _packages(new, cve, status)]
    for x in out:
        compliance.attach([x.finding])
    return out, status


def scan_text(path: str, code: str) -> list[Finding]:
    """Secrets and suspicious entries of one file."""
    found = secrets_scanner.scan(path, code) + cve_checker.suspicious(path, code)
    compliance.attach(found)
    return found


def files_of(root: str) -> list[str]:
    """The files of a repository that a security scan reads: what git knows when it is a git repository, else every text file."""
    base = Path(root)
    try:
        from core.change_source import ChangeError, git
        known = [p for p in git(root, "ls-files", "-z").split("\0") if p]
    except ChangeError:
        known = []
        for folder, dirs, names in os.walk(base):
            dirs[:] = sorted(d for d in dirs if d not in repo_index.SKIP_DIRS)
            known += [(Path(folder) / n).relative_to(base).as_posix() for n in sorted(names)]
    return known


def scan_repo(root: str, cve: bool = False, ignore: Callable[[str], str] = lambda p: "", progress: Callable[[int, int], None] = lambda a, b: None) -> tuple[list[Review], Status]:
    """Every file of a repository: rules about security, secrets, and the packages. No model."""
    from core.change_source import safe_read
    from core.graph import run_static_review
    status: Status = {}
    paths = [p for p in files_of(root) if not ignore(p) and not any(x in repo_index.SKIP_DIRS for x in Path(p).parts[:-1])]
    if len(paths) > MAX_FILES:
        status["files"] = f"the first {MAX_FILES} of {len(paths)} files were read"
        paths = paths[:MAX_FILES]
    reviews: dict[str, Review] = {}
    manifests: dict[str, str] = {}

    def put(path: str, found: list[Finding]) -> None:
        if not found:
            return
        for f in found:
            f.id = f.id or policy.finding_id(path, f)
        r = reviews.setdefault(path, Review(filename=path, language=language_of(path) or "text", risk="low", summary="", mode="security", agents_run=["security scan"]))
        r.findings = sorted([*r.findings, *found], key=lambda f: (policy.SEV_ORDER[f.severity], f.line))
        r.risk, r.summary, r.raw_count = policy.overall_risk(r.findings), verify.summarize(r.findings, 0, []), len(r.findings)
    n, code = 0, []
    for path in paths:
        if f := secrets_scanner.committed_secret_file(path):
            put(path, [f])
        full = Path(root) / path
        try:
            if repo_index.is_denied(path) or full.is_symlink() or full.stat().st_size > MAX_BYTES and not cve_checker.MANIFEST.search(path):
                continue
        except OSError:
            continue
        if not (path.endswith(TEXT) or cve_checker.MANIFEST.search(path) or full.name in ("Dockerfile", "Makefile", "Pipfile")):
            continue
        text = safe_read(root, path)
        if not text:
            continue
        n += 1
        if cve_checker.MANIFEST.search(path):
            manifests[path] = text
        found = scan_text(path, text)
        put(path, found)
        if is_reviewable(path):
            code.append((path, text))

    def rules(item: tuple[str, str]) -> list[Finding]:
        return only_security(run_static_review(*item)).findings
    with ThreadPoolExecutor(max_workers=max(2, min(8, os.cpu_count() or 2)), thread_name_prefix="security") as pool:      # the tools are processes of their own
        for i, ((path, _), mine) in enumerate(zip(code, pool.map(rules, code), strict=True)):
            progress(i, len(code))
            lines = {f.line for f in reviews[path].findings if f.category == "secret"} if path in reviews else set()
            put(path, [f for f in mine if not (f.category == "secret" and f.line in lines)])       # the same credential, found by two rules
    status["secrets"] = f"{n} file(s) read"
    status["security rules"] = f"{len(code)} source file(s)"
    for path, f in _packages(cve_checker.best_sources(manifests), cve, status):
        put(path, [f])
    for r in reviews.values():
        compliance.attach(r.findings)
    return sorted(reviews.values(), key=lambda r: (policy.SEV_ORDER[r.risk], r.filename)), status
