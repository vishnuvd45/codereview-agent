"""Tickets for the pull requests the GitHub App reviewed: after a merge, on request, and the regular look whether they are closed."""
from __future__ import annotations

import logging
import os
import threading
from collections.abc import Callable, Sequence
from dataclasses import asdict

from app import pr_state, store
from core import config_file
from integrations.base import Integrations, Made, create, solved, trackers

log = logging.getLogger(__name__)


def as_data(i: Integrations) -> dict:
    """The settings as they are kept with a review. They hold names of variables, no tokens."""
    return {k: v for k, v in asdict(i).items() if v}


def from_data(data: dict | None) -> Integrations:
    return config_file.integrations_of(data or {})


def of_repo(repo: str) -> Integrations:
    """The settings the newest review of a repository found on its base branch."""
    return from_data(next((r["policy"].get("integrations") for r in pr_state.reviews(repo) if r["policy"].get("integrations")), None))


def after_merge(repo: str, number: int, policy: dict, link: str) -> list[Made]:
    """Tickets for what was merged unsolved, when the repository's settings ask for that. Never raises."""
    out = []
    try:
        for tracker, auto in trackers(from_data(policy.get("integrations"))):
            if auto.on_merge_unresolved:
                rows = pr_state.history(repo, number)
                out.append(create(tracker, [r for r in rows if r["outcome"] in ("as_is", "unclear")], auto.severity, _keeper(repo), link, f"{repo}#{number}"))
                log.info("%s#%d: %d ticket(s) in %s", repo, number, len(out[-1].created), tracker.name)
    except Exception:
        log.exception("%s#%d: no tickets", repo, number)
    return out


def _keeper(repo: str) -> Callable[[dict, str], None]:
    def keep(row: dict, url: str) -> None:
        pr_state.set_ticket(row["id"], url)
        store.audit("tickets", "ticket.create", repo, {"url": url, "finding": row["fingerprint"]})
    return keep


def for_repo(repo: str, severity: Sequence[str]) -> list[Made]:
    """Tickets for every merged finding of a repository that is not solved, in the first system its settings name."""
    links = {r["number"]: r["url"] for r in pr_state.reviews(repo)}
    rows = [{**r, "link": links.get(r["number"], "")} for r in pr_state.history(repo, merged_only=True)]
    return [create(t, rows, severity, _keeper(repo), source=repo) for t, _ in trackers(of_repo(repo))[:1]]


def sync(repo: str = "") -> tuple[int, list[str]]:
    """Marks findings as solved when their ticket is closed: (how many, what could not be asked)."""
    rows = [r for r in pr_state.history(repo) if r["ticket"]]
    count, problems = 0, []
    for name in sorted({r["repo"] for r in rows}):
        done, bad = solved([t for t, _ in trackers(of_repo(name))], [r for r in rows if r["repo"] == name])
        problems += bad
        for r in done:
            pr_state.decide(name, r["number"], r["fingerprint"], "resolved", "ticket")
            count += 1
    return count, problems


def start_timer(stop: threading.Event) -> threading.Thread | None:
    """Looks every TICKET_SYNC_MINUTES (default 60, 0: never). It asks nobody as long as no finding has a ticket."""
    try:
        minutes = float(os.getenv("TICKET_SYNC_MINUTES", "60"))
    except ValueError:
        minutes = 60
    if minutes <= 0:
        return None

    def loop() -> None:
        while not stop.wait(minutes * 60):
            try:
                n, problems = sync()
                if n or problems:
                    log.info("tickets: %d solved; %s", n, "; ".join(problems[:3]) or "no problems")
            except Exception:
                log.exception("the look at the tickets failed")
    t = threading.Thread(target=loop, name="tickets", daemon=True)
    t.start()
    return t
