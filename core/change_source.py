"""Where a change comes from: the local git repository, a diff as text, a GitHub pull request or a GitLab merge request.

Every source gives the same `ChangeSet`: the changed files (core/diff_parser.py), a folder with the code AFTER the change
(for the agents' repository context, the test sandbox and the cross-file checks) and the content of each file before and
after it.

Safety, because the repository may be somebody else's:
- git runs with fixed argument lists, no shell, no pager, no external diff or text-conversion programs, no hooks and no
  fsmonitor, and a revision may not start with "-";
- fetched commits are checked out with core.symlinks=false, and `read` refuses symbolic links and paths that leave the
  folder, so a pull request cannot make the review read a file of this machine;
- a token is handed to git through its environment, never in a command line or a URL;
- `.codereviewignore` comes from the state BEFORE the change, so a pull request cannot hide files from its own review.
Nothing is ever written to the reviewed repository.
"""
from __future__ import annotations

import base64
import os
import re
import shutil
import subprocess  # nosec B404
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

from core import ignore
from core.diff_parser import FileChange, parse_diff

PR_URL = re.compile(r"^(?:https?://)?(?P<host>[\w.-]+)/(?P<owner>[\w.-]+)/(?P<repo>[\w.-]+)/pull/(?P<number>\d+)(?:[/?#].*)?$")
MR_URL = re.compile(r"^(?:https?://)?(?P<host>[\w.-]+(?::\d+)?)/(?P<project>[\w.-]+(?:/[\w.-]+)+?)/-/merge_requests/(?P<number>\d+)(?:[/?#].*)?$")
SAFE_GIT = ["-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", "-c", "core.pager=cat", "-c", "color.ui=false"]
DIFF_ARGS = ["diff", "--no-color", "--no-ext-diff", "--no-textconv", "--find-renames", "--unified=3",
             "--src-prefix=a/", "--dst-prefix=b/"]
MAX_FILE_CHARS = 400_000
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"        # git knows this id in every repository


class ChangeError(RuntimeError):
    """The change could not be read; the message says what to do."""


@dataclass
class ChangeSet:
    label: str                                     # shown to the user: "working tree against HEAD~1", "owner/repo#12"
    files: list[FileChange]
    root: str | None = None                        # folder with the code after the change (None: only the diff text)
    base: str = ""
    head: str = ""
    url: str = ""
    title: str = ""
    description: str = ""                          # the text the author wrote for the pull request
    ignore_text: str = ""                          # .codereviewignore as it was before the change
    own_copy: str = ""                             # the working copy on this machine whose .codereview/ folder counts, "" for commits and remote changes
    rule_files: tuple[str, ...] = ()               # .codereview/rules/*.yml in the base commit
    config_text: str = ""                          # .codereview.yml as it was before the change
    notes: list[str] = field(default_factory=list)
    before: Callable[[str], str | None] = lambda path: None   # content of a path before the change
    temp: str | None = None                        # temporary folder that close() deletes

    def read(self, path: str) -> str | None:
        """The file after the change, or None (deleted, binary, a link, outside the folder, too large)."""
        return safe_read(self.root, path) if self.root else None

    def close(self) -> None:
        if self.temp:
            _remove(self.temp)
            self.temp = None

    def __enter__(self) -> ChangeSet:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


def _remove(folder: str) -> None:
    """Deletes a temporary folder. git marks its object files read-only, which Windows refuses to delete."""
    for path in Path(folder).rglob("*"):
        try:
            if not path.is_symlink():
                path.chmod(0o700 if path.is_dir() else 0o600)
        except OSError:
            pass
    shutil.rmtree(folder, ignore_errors=True)


def safe_read(root: str, path: str) -> str | None:
    """Text of `path` inside `root`. None for links, for anything outside the folder and for non-text files."""
    base = Path(root).resolve()
    p = base / path
    try:
        if p.is_symlink() or not p.resolve().is_relative_to(base) or not p.is_file():
            return None
        data = p.read_bytes()
    except (OSError, ValueError):
        return None
    if b"\0" in data[:8000]:
        return None
    text = data.decode("utf-8", "replace")
    return text.replace("\r\n", "\n") if len(text) <= MAX_FILE_CHARS else None


# ---------------- git ----------------

def git(repo: str, *args: str, env: dict[str, str] | None = None, timeout: int = 180, fine: tuple[int, ...] = (0,)) -> str:
    """Output of one git command. Raises ChangeError with git's own message. `fine`: exit codes that are no failure."""
    try:
        p = subprocess.run(["git", *SAFE_GIT, *args], cwd=repo, capture_output=True, timeout=timeout,  # nosec B603 B607
                           env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0", **(env or {})})
    except FileNotFoundError as e:
        raise ChangeError("git is not installed or not on PATH" if shutil.which("git") is None else f"folder not found: {repo}") from e
    except subprocess.TimeoutExpired as e:
        raise ChangeError(f"git {args[0]} took longer than {timeout}s") from e
    if p.returncode not in fine:
        raise ChangeError(f"git {args[0]}: " + (p.stderr.decode("utf-8", "replace").strip()[:300] or f"exit code {p.returncode}"))
    return p.stdout.decode("utf-8", "replace")


def _commit(repo: str, ref: str) -> str:
    if not ref or ref.startswith("-") or re.search(r"[\s\x00-\x1f]", ref):
        raise ChangeError(f"not a valid revision: {ref!r}")
    try:
        return git(repo, "rev-parse", "--verify", "--quiet", ref + "^{commit}").strip()
    except ChangeError as e:
        raise ChangeError(f"unknown revision '{ref}' (a branch, tag or commit such as HEAD~1 or main)") from e


def _show(repo: str, spec: str) -> str | None:
    try:
        text = git(repo, "show", "--no-textconv", spec)
    except ChangeError:
        return None
    return None if "\0" in text[:8000] else text.replace("\r\n", "\n")


def _export(repo: str, tree: str | None) -> str:
    """The files of a commit (or of the index when `tree` is None) in a temporary folder. The repository's own index and
    working tree are not touched."""
    tmp = tempfile.mkdtemp(prefix="cra-tree-")
    out = Path(tmp) / "tree"
    out.mkdir()
    try:
        env = {}
        if tree:
            env = {"GIT_INDEX_FILE": str(Path(tmp) / "index")}
            git(repo, "read-tree", tree, env=env)
        git(repo, "-c", "core.symlinks=false", "checkout-index", "--all", "--force", f"--prefix={out.as_posix()}/", env=env)
    except ChangeError:
        _remove(tmp)
        raise
    return tmp


def from_git(repo: str = ".", ref: str = "HEAD", staged: bool = False) -> ChangeSet:
    """`ref`: compare the files on disk with this commit (HEAD: everything not committed yet). `A..B` and `A...B` compare
    two commits, like git diff. `staged`: what `git commit` would record now, compared with `ref`."""
    try:
        top = git(repo, "rev-parse", "--show-toplevel").strip()
    except ChangeError as e:
        raise ChangeError(f"{Path(repo).resolve()} is not inside a git repository ({e})") from e
    temp: str | None = None
    root = top
    if ".." in ref:
        if staged:
            raise ChangeError("--staged compares the index with one commit, not with a range")
        dots = "..." if "..." in ref else ".."
        a, _, b = ref.partition(dots)
        base, head = _commit(top, a or "HEAD"), _commit(top, b or "HEAD")
        if dots == "...":
            base = git(top, "merge-base", base, head).strip()
        diff = git(top, *DIFF_ARGS, base, head, "--")
        temp = _export(top, head)
        label = f"{ref} ({base[:7]} to {head[:7]})"
    else:
        try:
            base = _commit(top, ref)
        except ChangeError:
            if ref != "HEAD":
                raise
            base = EMPTY_TREE                                  # no commit yet: everything is new
        head = "index" if staged else "working tree"
        diff = git(top, *DIFF_ARGS, *(["--cached"] if staged else []), base, "--")
        if staged:
            temp = _export(top, None)
        label = f"{'staged changes' if staged else 'working tree'} against {ref}"
    if temp:
        root = str(Path(temp) / "tree")
    notes = []
    if head == "working tree":
        new = [p for p in git(top, "ls-files", "--others", "--exclude-standard").split("\n") if p]
        if new:
            shown = ", ".join(new[:5]) + (" ..." if len(new) > 5 else "")
            notes.append(f"{len(new)} new file(s) are not known to git and not part of the diff: {shown}. Run git add to include them.")
    return ChangeSet(label=label, files=parse_diff(diff), root=root, base=base, head=head, notes=notes, temp=temp,
                     ignore_text=_show(top, f"{base}:{ignore.FILENAME}") or _new_file(top, ignore.FILENAME),
                     config_text=_show(top, f"{base}:.codereview.yml") or _new_file(top, ".codereview.yml"),
                     own_copy="" if ".." in ref else top, rule_files=_rule_files(top, base),
                     before=lambda path: _show(top, f"{base}:{path}"))


def _rule_files(repo: str, base: str) -> tuple[str, ...]:
    try:
        found = git(repo, "ls-tree", "-r", "--name-only", base, "--", ".codereview/rules")
    except ChangeError:
        return ()
    return tuple(p for p in found.split("\n") if p.endswith((".yml", ".yaml")))


def _new_file(top: str, name: str) -> str:
    """A settings file that is not committed yet: it is the user's own, so it counts for a local review."""
    return safe_read(top, name) or ""


# ---------------- diff text ----------------

def _matches(change: FileChange, text: str) -> bool:
    """Does this file content fit the "after" side of the diff?"""
    lines = text.split("\n")
    return all(x.new <= len(lines) and lines[x.new - 1].rstrip("\r") == x.text.rstrip("\r")
               for h in change.hunks for x in h.lines if x.new)


def undo(change: FileChange, text: str) -> str:
    """The file before the change: the "after" content with every hunk taken back."""
    lines = text.split("\n")
    for h in reversed(change.hunks):
        kept = [x.text for x in h.lines if x.kind != "+"]
        n_new = sum(x.kind != "-" for x in h.lines)
        start = h.new_start - 1 if n_new else h.new_start     # "+7,0": nothing is left, the text went after line 7
        lines[start:start + n_new] = kept
    return "\n".join(lines)


def from_diff_text(text: str, root: str | None = None, label: str = "diff") -> ChangeSet:
    """A diff pasted or sent as text. With `root`, files that fit the diff are read from there, so the agents see whole
    files; without a fitting file only the part shown in the diff can be reviewed."""
    files = parse_diff(text)
    if not files:
        raise ChangeError("no file changes found: this is not a unified diff (the output of git diff)")
    return from_files(files, root, label, own_copy=str(Path(root).resolve()) if root else "")


def from_files(files: list[FileChange], root: str | None, label: str, **kw: str) -> ChangeSet:
    """A change without git: the "before" side is worked out by taking the hunks back."""
    cs = ChangeSet(label=label, files=files, root=str(Path(root).resolve()) if root else None, **kw)
    by_old = {c.old_path: c for c in files if c.old_path}

    def read(path: str) -> str | None:
        """Only content that fits the diff: a file of another version would put every comment on the wrong line."""
        change = next((c for c in files if c.path == path), None)
        found = safe_read(cs.root, path) if cs.root else None
        if found is not None and (change is None or _matches(change, found)):
            return found
        if change and change.status == "added" and not change.binary:
            return "\n".join(x.text for h in change.hunks for x in h.lines) + "\n"
        return None

    def before(path: str) -> str | None:
        change = by_old.get(path)
        if change is None:
            return None if any(c.path == path for c in files) else read(path)     # None: the change adds this file
        if change.status == "deleted":
            return "\n".join(x.text for h in change.hunks for x in h.lines) + "\n"
        now = read(change.path)
        return undo(change, now) if now is not None else None
    cs.read = read                                 # type: ignore[method-assign]
    cs.before = before
    cs.ignore_text, cs.config_text = before(ignore.FILENAME) or "", before(".codereview.yml") or ""
    return cs


# ---------------- GitHub ----------------

def parse_pr_url(url: str) -> tuple[str, str, int]:
    """(host, "owner/repo", number) of a pull request address."""
    m = PR_URL.match(url.strip())
    if not m:
        raise ChangeError(f"not a pull request address: {url!r} (expected https://github.com/owner/repo/pull/123 or "
                          "https://gitlab.com/group/project/-/merge_requests/123)")
    return m["host"].lower(), f"{m['owner']}/{m['repo']}", int(m["number"])


def api_of(host: str) -> str:
    """The address of GitHub's API for a host (GitHub Enterprise has its own)."""
    return os.getenv("GITHUB_API_URL", "").rstrip("/") or ("https://api.github.com" if host in ("github.com", "www.github.com") else f"https://{host}/api/v3")


def github_token() -> str:
    return (os.getenv("GITHUB_TOKEN") or os.getenv("GH_TOKEN") or "").strip()


def _api(url: str, token: str) -> dict:
    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        r = httpx.get(url, headers=headers, timeout=30, follow_redirects=True)
    except httpx.HTTPError as e:
        raise ChangeError(f"cannot reach GitHub: {str(e)[:200]}") from e
    if r.status_code == 404:
        raise ChangeError("pull request not found" + ("" if token else ", or the repository is private: set GITHUB_TOKEN to a token that can read it"))
    if r.status_code in (401, 403, 429):
        raise ChangeError(f"GitHub refused the request (HTTP {r.status_code})" + (
            ": check that GITHUB_TOKEN is valid and can read this repository" if token else
            ": the limit for requests without a token may be used up; set GITHUB_TOKEN"))
    if r.status_code >= 400:
        raise ChangeError(f"GitHub answered HTTP {r.status_code}")
    return r.json()


def _auth_env(host: str, token: str, user: str = "x-access-token") -> dict[str, str]:
    """Credentials for one git call through the environment, invisible in process lists and error messages."""
    if not token:
        return {}
    basic = base64.b64encode(f"{user}:{token}".encode()).decode()
    return {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": f"http.https://{host}/.extraheader",
            "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: basic {basic}"}


def fetch_commits(clone_url: str, shas: list[str], token: str, dest: str, user: str = "x-access-token") -> None:
    """Shallow fetch (no history) of single commits into a new repository; the first one is checked out."""
    host = re.sub(r"^https?://|/.*$", "", clone_url)
    env = _auth_env(host, token, user)
    git(dest, "init", "-q")
    git(dest, "config", "core.symlinks", "false")
    git(dest, "fetch", "-q", "--no-tags", "--depth", "1", clone_url, *shas, env=env, timeout=600)
    git(dest, "checkout", "-q", "--detach", shas[0], timeout=600)


def fetch_more(repo_dir: str, clone_url: str, sha: str, token: str) -> None:
    """One more commit, without history, into a repository made by fetch_commits. Files on disk do not change."""
    host = re.sub(r"^https?://|/.*$", "", clone_url)
    git(repo_dir, "fetch", "-q", "--no-tags", "--depth", "1", clone_url, sha, env=_auth_env(host, token), timeout=600)


def from_commits(repo_dir: str, base: str, head: str, label: str, temp: str | None = None, **kw: str) -> ChangeSet:
    """A change between two commits that are both in `repo_dir`, with `head` checked out there."""
    diff = git(repo_dir, *DIFF_ARGS, base, head, "--")
    return ChangeSet(label=label, files=parse_diff(diff), root=repo_dir, base=base, head=head, temp=temp,
                     ignore_text=_show(repo_dir, f"{base}:{ignore.FILENAME}") or "",
                     config_text=_show(repo_dir, f"{base}:.codereview.yml") or "", rule_files=_rule_files(repo_dir, base),
                     before=lambda path: _show(repo_dir, f"{base}:{path}"), **kw)


def from_pull_request(url: str, token: str | None = None) -> ChangeSet:
    """A GitHub pull request: what it changes compared with the point where its branch started (as GitHub shows it).

    Both commits are fetched with git and compared here, because GitHub's API cuts large diffs off. Public repositories
    need no token; for private ones set GITHUB_TOKEN. Nothing is posted to GitHub. A GitLab address is passed on."""
    if MR_URL.match(url.strip()):
        return from_merge_request(url, token)
    host, name, number = parse_pr_url(url)
    token = github_token() if token is None else token
    api = api_of(host)
    pr = _api(f"{api}/repos/{name}/pulls/{number}", token)
    base, head = pr["base"]["sha"], pr["head"]["sha"]
    compared = _api(f"{api}/repos/{name}/compare/{base}...{head}?per_page=1", token)
    start = (compared.get("merge_base_commit") or {}).get("sha") or base
    tmp = tempfile.mkdtemp(prefix="cra-pr-")
    try:
        fetch_commits(pr["base"]["repo"]["clone_url"], [head, start], token, tmp)
        return from_commits(tmp, start, head, f"{name}#{number}", temp=tmp, url=pr.get("html_url") or url, title=pr.get("title") or "",
                            description=pr.get("body") or "")
    except BaseException:
        _remove(tmp)
        raise


# ---------------- GitLab ----------------

def gitlab_token() -> str:
    return (os.getenv("GITLAB_TOKEN") or "").strip()


def gitlab_api(url: str) -> tuple[str, str, int]:
    """(address of the project in GitLab's API, "group/project", number) of a merge request address. gitlab.com or your own server."""
    m = MR_URL.match(url.strip())
    if not m:
        raise ChangeError(f"not a merge request address: {url!r} (expected https://gitlab.com/group/project/-/merge_requests/123)")
    base = os.getenv("GITLAB_API_URL", "").rstrip("/") or f"https://{m['host'].lower()}/api/v4"
    return f"{base}/projects/{quote(m['project'], safe='')}", m["project"], int(m["number"])


def gitlab_call(method: str, url: str, token: str, **kw: object) -> Any:
    try:
        r = httpx.request(method, url, headers={"PRIVATE-TOKEN": token} if token else {}, timeout=30, **kw)  # type: ignore[arg-type]
    except httpx.HTTPError as e:
        raise ChangeError(f"cannot reach GitLab: {str(e)[:200]}") from e
    if r.status_code == 404:
        raise ChangeError("merge request not found" + ("" if token else ", or the project is private: set GITLAB_TOKEN to a token that can read it"))
    if r.status_code in (401, 403, 429):
        raise ChangeError(f"GitLab refused the request (HTTP {r.status_code}): check GITLAB_TOKEN and its scopes")
    if r.status_code >= 400:
        raise ChangeError(f"GitLab answered HTTP {r.status_code}")
    return r.json()


def from_merge_request(url: str, token: str | None = None) -> ChangeSet:
    """A GitLab merge request, compared with the commit its branch started from. Public projects need no token; for private ones set
    GITLAB_TOKEN (scopes read_api and read_repository). Nothing is posted to GitLab."""
    api, name, number = gitlab_api(url)
    token = gitlab_token() if token is None else token
    mr = gitlab_call("GET", f"{api}/merge_requests/{number}", token)
    refs = mr.get("diff_refs") or {}
    head, start = refs.get("head_sha") or mr.get("sha"), refs.get("base_sha")
    if not head or not start:
        raise ChangeError("GitLab has not worked out the changes of this merge request yet; try again in a moment")
    clone_url = gitlab_call("GET", api, token)["http_url_to_repo"]
    tmp = tempfile.mkdtemp(prefix="cra-mr-")
    try:
        fetch_commits(clone_url, [head, start], token, tmp, user="oauth2")
        return from_commits(tmp, start, head, f"{name}!{number}", temp=tmp, url=mr.get("web_url") or url, title=mr.get("title") or "",
                            description=mr.get("description") or "")
    except BaseException:
        _remove(tmp)
        raise
