"""What every ticket system has in common: the settings, a ticket's text, and how a finding gets one.

A token never comes from a settings file, only the name of its environment variable, and only a name that belongs to a ticket system. A server's
address counts only when it is Atlassian's or Linear's, or when the environment names it too (JIRA_URL). Without that, the settings of a
repository could send this machine's secrets to a server of their choice."""
from __future__ import annotations

import logging
import os
import re
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol
from urllib.parse import urlsplit

import httpx

log = logging.getLogger(__name__)
SEVERITIES = ("critical", "high", "medium", "low", "info")
TOKEN_NAME = re.compile(r"(?:JIRA|LINEAR)_[A-Z0-9_]{1,60}")
MAX_AT_ONCE = 25
OPEN = ("as_is", "unclear", "open")                   # outcomes of a finding that still needs work


class TicketError(RuntimeError):
    """The ticket system did not do it; the message is for a person."""


@dataclass(frozen=True)
class AutoCreate:
    on_merge_unresolved: bool = False
    severity: tuple[str, ...] = ("critical", "high")


@dataclass(frozen=True)
class JiraConfig:
    url: str
    project: str
    api_token_env: str = "JIRA_API_TOKEN"              # nosec B105 - the name of a variable
    issue_type: str = "Bug"
    labels: tuple[str, ...] = ("code-review", "ai-detected")
    auto_create: AutoCreate = AutoCreate()


@dataclass(frozen=True)
class LinearConfig:
    team: str
    api_key_env: str = "LINEAR_API_KEY"
    labels: tuple[str, ...] = ()
    auto_create: AutoCreate = AutoCreate()


@dataclass(frozen=True)
class Integrations:
    jira: JiraConfig | None = None
    linear: LinearConfig | None = None


@dataclass
class Draft:
    """What goes into a ticket."""
    title: str
    severity: str
    where: str                                         # path:line
    message: str
    code: str = ""
    suggestion: str = ""
    link: str = ""                                     # the pull request
    source: str = ""                                   # which review


class Tracker(Protocol):
    """A ticket system."""
    name: str

    def create(self, draft: Draft) -> str:
        """Makes a ticket and returns its address."""

    def owns(self, url: str) -> bool:
        """Whether a ticket's address belongs to this system."""

    def closed(self, url: str) -> bool:
        """Whether a ticket is done."""


@dataclass
class Made:
    created: list[tuple[dict, str]] = field(default_factory=list)      # (finding, address)
    failed: list[tuple[dict, str]] = field(default_factory=list)       # (finding, why)
    left: int = 0                                      # more findings than one run handles

    def text(self) -> str:
        out = [f"{e['path']}:{e['line']} {e['title']} -> {url}" for e, url in self.created]
        out += [f"{e['path']}:{e['line']} {e['title']}: no ticket: {why}" for e, why in self.failed]
        return "\n".join([*out, *([f"{self.left} more; run it again for them"] if self.left else [])]) or "No finding needs a ticket."


def token(name: str) -> str:
    """The value of a token's variable. Other variables are refused, so that a settings file cannot ask for any secret of this machine."""
    if not TOKEN_NAME.fullmatch(name):
        raise TicketError(f"{name} is not the name of a ticket system's token (JIRA_... or LINEAR_...)")
    value = os.getenv(name, "").strip()
    if not value:
        raise TicketError(f"set {name}")
    return value


def trusted(url: str, own: str) -> str:
    """The origin of a server that may get a token. `own`: the variable that names a server of your own."""
    u = urlsplit(url)
    host = (u.hostname or "").lower()
    named = os.getenv(own, "").rstrip("/")
    if named and url.rstrip("/") == named:
        return named
    if u.scheme == "https" and not u.username and u.port in (None, 443) and (host.endswith(".atlassian.net") or host == "api.linear.app"):
        return f"https://{host}"
    raise TicketError(f"{host or url} does not get a token: set {own}={url.rstrip('/')} if this is your server")


def call(method: str, url: str, **kw: Any) -> Any:
    """One request; answers and errors as data or TicketError. Redirects are not followed, because they would carry the token along."""
    try:
        r = httpx.request(method, url, timeout=30, follow_redirects=False, **kw)
    except httpx.HTTPError as e:
        raise TicketError(f"cannot reach {urlsplit(url).hostname}: {type(e).__name__}") from e
    if r.status_code in (401, 403):
        raise TicketError(f"{urlsplit(url).hostname} refused the token (HTTP {r.status_code})")
    if r.status_code == 429:
        raise TicketError(f"{urlsplit(url).hostname} asks to slow down (HTTP 429); try again later")
    try:
        data = r.json()
    except ValueError:
        data = None
    if r.status_code >= 300 or data is None:
        detail = ""
        if isinstance(data, dict):
            detail = "; ".join([*map(str, data.get("errorMessages") or []), *(f"{k}: {v}" for k, v in (data.get("errors") or {}).items())] if isinstance(data.get("errors"), dict) or data.get("errorMessages") else [])
        raise TicketError(f"{urlsplit(url).hostname} answered HTTP {r.status_code}" + (f": {detail[:300]}" if detail else ""))
    return data


def draft_of(e: dict, link: str = "", source: str = "", suggestion: str = "") -> Draft:
    """The ticket of a stored finding (core/post_merge.entry)."""
    title = " ".join(str(e.get("title") or "Finding").split())
    return Draft(f"[{e['severity']}] {title} ({e['path']})"[:250], e["severity"], f"{e['path']}:{e['line']}", str(e.get("message") or ""), str(e.get("code") or ""), suggestion, link, source)


def trackers(config: Integrations) -> list[tuple[Tracker, AutoCreate]]:
    from integrations.jira import Jira
    from integrations.linear import Linear
    out: list[tuple[Tracker, AutoCreate]] = []
    if config.jira:
        out.append((Jira(config.jira), config.jira.auto_create))
    if config.linear:
        out.append((Linear(config.linear), config.linear.auto_create))
    return out


def create(tracker: Tracker, rows: Iterable[dict], severity: Sequence[str], keep: Callable[[dict, str], None], link: str = "", source: str = "", limit: int = MAX_AT_ONCE) -> Made:
    """A ticket for every finding that needs work and has none. `keep` stores the address at once, so that a failure later does not make a second ticket."""
    out = Made()
    todo = [r for r in rows if r["severity"] in severity and r.get("outcome", "open") in OPEN and not r.get("ticket")]
    todo.sort(key=lambda r: SEVERITIES.index(r["severity"]))
    out.left = max(0, len(todo) - limit)
    for r in todo[:limit]:
        try:
            url = tracker.create(draft_of(r, r.get("link") or link, source, r.get("suggestion") or ""))
        except TicketError as e:
            out.failed.append((r, str(e)))
            if "refused the token" in str(e) or "slow down" in str(e) or "cannot reach" in str(e) or str(e).startswith("set "):
                out.left = len(todo) - len(out.created) - len(out.failed)
                break                                  # the next one would fail in the same way
            continue
        r["ticket"] = url
        keep(r, url)
        out.created.append((r, url))
    return out


def solved(found: Sequence[Tracker], rows: Iterable[dict]) -> tuple[list[dict], list[str]]:
    """Findings whose ticket is closed, and what could not be asked."""
    done, problems, asked = [], [], dict[str, bool]()
    for r in rows:
        url = r.get("ticket") or ""
        t = next((t for t in found if url and t.owns(url)), None)
        if t is None or r.get("outcome") not in OPEN:
            continue
        try:
            if url not in asked:
                asked[url] = t.closed(url)
        except TicketError as e:
            problems.append(f"{url}: {e}")
            if "refused the token" in str(e) or "slow down" in str(e) or "cannot reach" in str(e):
                break
            continue
        if asked[url]:
            done.append(r)
    return done, problems
