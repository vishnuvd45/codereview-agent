"""Puts the verified fixes of a review on the branch of a pull request (`cli.py --pr URL --auto-fix --push`).

Only a person or a setting on the base branch starts it, and it never merges. What it does with every fix:
1. A security fix, a fix that needs a new environment variable and a risky one wait for a person. They are listed, not written.
2. The fix goes into a copy. The file must still parse and the analysis tools must find nothing new in it.
3. The project's own tests run on the copy (core/suite.py: in a container). They have to pass before the first fix and after the last one. When
   they fail with all fixes together, the fixes are added one by one, and those that break a test are left out.
Then one commit is pushed to the branch, without force: when somebody pushed in the meantime, nothing happens."""
from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path

from core.apply_fixes import ApplyError, choose, patched
from core.change_source import ChangeError, ChangeSet, _api, _auth_env, api_of, git, github_token, parse_pr_url
from core.code_utils import language_of
from core.feedback import is_security
from core.fixes import facts, new_findings, syntax_error, unified_diff
from core.gate import SEVERITIES
from core.models import Finding, Fix
from core.pr_reviewer import ChangeReview
from core.suite import Suite, SuiteConfig, SuiteError, open_suite, plan_for

log = logging.getLogger(__name__)
MESSAGE = "fix: apply AI-suggested fixes from code review"
TESTS_MESSAGE = "test: add AI-written tests from code review"
AUTHOR = ("CodeReview Agent", "codereview-agent@users.noreply.github.com")
MAX_FIXES = 10
Say = Callable[[str], None]


@dataclass(frozen=True)
class AutoFixConfig:
    """`auto_fix` in .codereview.yml. `enabled` is for the GitHub App; on the command line the flag decides."""
    enabled: bool = False
    max_fixes: int = MAX_FIXES
    without_tests: bool = False                        # push also when the project has no tests


@dataclass
class Item:
    """One finding with a fix, and what became of it."""
    path: str
    line: int
    title: str
    severity: str
    outcome: str                                       # applied | person | skipped
    reason: str = ""


@dataclass
class AutoFix:
    items: list[Item] = field(default_factory=list)
    files: dict[str, str] = field(default_factory=dict)      # path -> new text
    diff: str = ""
    tests: str = ""                                    # what the project's tests said at the end
    may_push: bool = False
    why_not: str = ""                                  # why nothing may be pushed
    commit: str = ""                                   # the pushed commit
    message: str = MESSAGE

    def of(self, outcome: str) -> list[Item]:
        return [i for i in self.items if i.outcome == outcome]

    def as_dict(self) -> dict:
        return asdict(self)


@dataclass
class _Candidate:
    path: str
    finding: Finding
    fix: Fix
    item: Item


def _for_a_person(f: Finding, x: Fix) -> str:
    if is_security(f):
        return "a security fix needs a person"
    if x.requires_env:
        return f"needs the environment variable {', '.join(x.requires_env)}"
    if x.regression_risk == "high":
        return "the fix may change more than the bug (regression risk high)"
    return ""


def candidates(change: ChangeReview, limit: int) -> tuple[list[_Candidate], list[Item]]:
    """The fixes that may be written, the worst findings first, and a line for every finding with a verified fix."""
    found, items = [], []
    changed = {f.path for f in change.files}
    for r in change.reviews:
        fixes = {x.finding_id: x for x in r.fixes if x.status == "verified"}
        found += [(r.filename, f, fixes[f.id]) for f in r.findings if f.id in fixes]
    found.sort(key=lambda t: (SEVERITIES.index(t[1].severity), t[0], t[1].line))
    out: list[_Candidate] = []
    for path, f, x in found:
        reason = "the file is not part of the pull request" if path not in changed else _for_a_person(f, x)
        item = Item(path, f.line, f.title, f.severity, "person" if reason else "skipped", reason)
        if not reason and len(out) >= limit:
            item.reason = f"more than {limit} fixes: run it again after these are merged"
        elif not reason:
            out.append(_Candidate(path, f, x, item))
        items.append(item)
    return out, items


class _Copy:
    """The files with the fixes that were taken so far. Line numbers stay those of the review."""

    def __init__(self, read: Callable[[str], str | None]) -> None:
        self.read = read
        self.taken: dict[str, list[Fix]] = {}
        self.original: dict[str, str] = {}

    def before(self, path: str) -> str:
        if path not in self.original:
            self.original[path] = (self.read(path) or "").replace("\r\n", "\n")
        return self.original[path]

    def text(self, path: str, more: list[Fix] | None = None) -> str:
        return patched(self.before(path), [*self.taken.get(path, []), *(more or [])])

    def add(self, c: _Candidate) -> str:
        """Takes the fix, or says why not."""
        old = self.taken.get(c.path, [])
        fits, why = choose([c.fix], old)
        if not fits:
            return why[c.finding.id]
        now, after, language = self.text(c.path), self.text(c.path, fits), language_of(c.path)
        if (problem := syntax_error(after, language)) and not syntax_error(now, language):
            return f"the file does not parse with it ({problem})"
        if new := new_findings(facts(c.path, language, now), facts(c.path, language, after)):
            return f"the analysis tools find something new: {new[0].title} (line {new[0].line})"
        self.taken[c.path] = [*old, *fits]
        return ""

    def drop(self, c: _Candidate) -> None:
        self.taken[c.path] = [x for x in self.taken.get(c.path, []) if x is not c.fix]


def _keep_what_passes(copy: _Copy, chosen: list[_Candidate], suite: Suite, say: Say) -> str:
    """Runs the tests; takes out what breaks them. Returns what the last run said."""
    for path in {c.path for c in chosen}:
        suite.put(path, copy.text(path))
    say(f"running the project's tests with {len(chosen)} fix(es)")
    if (r := suite.run()).ok:
        return r.summary
    failed = r.summary
    for c in chosen:
        copy.drop(c)
        suite.put(c.path, copy.text(c.path))
    kept = ""
    for c in chosen:
        if why := copy.add(c):
            c.item.outcome, c.item.reason = "skipped", why
            continue
        suite.put(c.path, copy.text(c.path))
        say(f"running the project's tests with the fix for {c.path}:{c.finding.line}")
        r = suite.run()
        if r.ok:
            kept = r.summary
        else:
            copy.drop(c)
            suite.put(c.path, copy.text(c.path))
            c.item.outcome, c.item.reason = "skipped", f"the project's tests fail with it: {r.summary}"
    return kept or failed


def make(change: ChangeReview, cs: ChangeSet, config: AutoFixConfig | None = None, tests: SuiteConfig | None = None, say: Say = lambda _t: None, allow_local: bool = True) -> AutoFix:
    """Chooses, applies to a copy and checks. Nothing is written into the project or sent anywhere."""
    config = config or AutoFixConfig()
    chosen, items = candidates(change, config.max_fixes)
    out, copy = AutoFix(items=items), _Copy(cs.read)
    if not chosen:
        out.why_not = "there is no fix that may be written without a person" if items else "the review has no verified fix"
        return out
    taken = []
    for c in chosen:
        if why := copy.add(c):
            c.item.reason = why
        else:
            c.item.outcome = "applied"
            taken.append(c)
    if not cs.root:
        out.why_not = "the project's files are not here, so its tests cannot run"
    elif taken:
        plan = plan_for(cs.root, tests)
        if plan is None:
            out.tests = "the project has no tests that this tool can start (setting tests: command)"
            out.why_not = "" if config.without_tests else out.tests + "; auto_fix: without_tests: true allows a push without them"
        else:
            try:
                with open_suite(cs.root, plan, allow_local) as suite:
                    say(f"running the project's tests before the fixes: {plan.command}")
                    first = suite.run()
                    if first.ok:
                        out.tests = _keep_what_passes(copy, taken, suite, say)
                    else:
                        out.tests = first.summary
                        out.why_not = f"the project's tests do not pass even without the fixes: {first.summary}"
            except SuiteError as e:
                out.tests = out.why_not = f"the project's tests could not run: {e}"
    for path in sorted({c.path for c in taken if c.item.outcome == "applied"}):
        before, after = copy.before(path), copy.text(path)
        if before != after:
            out.files[path] = after
            out.diff += unified_diff(path, before, after).rstrip("\n") + "\n"
    if not out.files and not out.why_not:
        out.why_not = "no fix passed the checks"
    out.may_push = bool(out.files) and not out.why_not
    return out


# ---------------- commit and push ----------------

@dataclass(frozen=True)
class Target:
    """Where the commit goes."""
    clone_url: str
    branch: str
    token: str


def target_of(url: str, head: str, token: str | None = None) -> Target:
    """The branch of a GitHub pull request. Raises ChangeError when it is not the one that was reviewed any more."""
    host, name, number = parse_pr_url(url)
    token = github_token() if token is None else token
    if not token:
        raise ChangeError("--push needs GITHUB_TOKEN with write access to the repository")
    pr = _api(f"{api_of(host)}/repos/{name}/pulls/{number}", token)
    if pr.get("state") != "open":
        raise ChangeError("the pull request is not open")
    if pr["head"]["sha"] != head:
        raise ChangeError("somebody pushed to the pull request during the review: review it again")
    if not pr["head"].get("repo"):
        raise ChangeError("the branch of the pull request does not exist any more")
    return Target(pr["head"]["repo"]["clone_url"], pr["head"]["ref"], token)


def message_of(fix: AutoFix) -> str:
    done = "\n".join(f"- {i.path}:{i.line} {' '.join(i.title.split())[:100]}" for i in fix.of("applied"))
    return f"{fix.message}\n\n{done}\n\nTests: {fix.tests}\n"


def push(fix: AutoFix, folder: str, head: str, target: Target) -> str:
    """Commits the files on top of `head` in `folder` (a clone made for this) and pushes. Returns the commit."""
    if not fix.may_push:
        raise ChangeError(f"nothing was pushed: {fix.why_not}")
    if git(folder, "rev-parse", "HEAD").strip() != head or git(folder, "status", "--porcelain", "--untracked-files=no").strip():
        raise ChangeError("the copy of the pull request was changed: nothing was pushed")
    for path, text in fix.files.items():
        p = Path(folder) / path
        if p.is_symlink() or not p.resolve().is_relative_to(Path(folder).resolve()):
            raise ApplyError(f"{path} is a link")
        # The line ends of the commit count, not those on disk: git for Windows changes them when it checks a file out.
        raw = git(folder, "show", f"{head}:{path}") if p.exists() else ""
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes((text.replace("\n", "\r\n") if "\r\n" in raw else text).encode())
    # git() runs no hooks. The person's own settings for line ends and signing do not count either.
    quiet = ["-c", "core.autocrlf=false", "-c", "commit.gpgsign=false", "-c", f"user.name={AUTHOR[0]}", "-c", f"user.email={AUTHOR[1]}"]
    git(folder, *quiet, "add", "--", *fix.files)
    git(folder, *quiet, "commit", "-q", "-m", message_of(fix))
    commit = git(folder, "rev-parse", "HEAD").strip()
    host = target.clone_url.split("://", 1)[-1].split("/", 1)[0]
    try:
        git(folder, *quiet, "push", "-q", target.clone_url, f"{commit}:refs/heads/{target.branch}", env=_auth_env(host, target.token), timeout=300)
    except ChangeError as e:
        raise ChangeError(f"the push was refused, nothing changed on the branch: {str(e)[:200]}") from e
    fix.commit = commit
    return commit


def own_commit(message: str) -> bool:
    """Whether a commit was made here: a review of it does not start another round of fixes."""
    return message.startswith((MESSAGE, TESTS_MESSAGE))


def text(fix: AutoFix, pushed_to: str = "") -> str:
    """For the terminal."""
    out = []
    for outcome, title in (("applied", "Fixed" if fix.commit else "Would be fixed" if fix.may_push else "Fixes that fit"), ("person", "Waiting for a person"), ("skipped", "Left out")):
        if found := fix.of(outcome):
            out += [f"{title}:", *(f"  {i.path}:{i.line}  {i.title}" + (f" ({i.reason})" if i.reason else "") for i in found)]
    if fix.tests:
        out.append(f"Project's tests: {fix.tests}")
    if fix.commit:
        out.append(f"Pushed {fix.commit[:10]} to {pushed_to}")
    elif fix.why_not:
        out.append(f"Nothing to push: {fix.why_not}")
    return "\n".join(out)


def comment(fix: AutoFix) -> str:
    """For the pull request."""
    out = [f"### Fixes\n\nPushed {len(fix.of('applied'))} fix(es) as {fix.commit}. The project's tests pass: `{fix.tests.replace('`', '')}`" if fix.commit else f"### Fixes\n\nNothing was pushed: {fix.why_not}."]
    for outcome, title in (("applied", "Fixed" if fix.commit else "Would fit"), ("person", "Waiting for a person"), ("skipped", "Left out")):
        if found := fix.of(outcome):
            out += [f"\n**{title}**\n", *(f"- `{i.path}:{i.line}` {_plain(i.title)}" + (f" ({_plain(i.reason)})" if i.reason else "") for i in found)]
    return "\n".join(out)


def _plain(t: str) -> str:
    return " ".join(t.split()).replace("<", "&lt;").replace("@", "@\u200b").replace("](", "]\\(")[:300]
