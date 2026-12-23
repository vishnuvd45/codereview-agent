"""What a team told the bot in pull request comments, kept per repository.

    ignore         one finding (its fingerprint: file, rule, title and code) is not reported again
    ignore rule    a rule is not reported in this repository any more
    remember       a rule in words, told to the agents like custom_rules of .codereview.yml

Only people who can write to the repository can add something (app/pr_commands.py checks that). Nothing disappears silently: a hidden
finding is listed with the name of the person who decided it.
"""
from __future__ import annotations

import time
from collections.abc import Callable

from sqlalchemy import delete, select

from app import db, store
from app.db import PullStateRow, TeamMemoryRow
from core.models import Finding

KINDS = ("finding", "rule", "instruction")
MAX_ENTRIES, MAX_INSTRUCTIONS = 500, 20


class Full(ValueError):
    """The repository has as many entries as are allowed."""


def _dict(r: TeamMemoryRow) -> dict:
    return {"id": r.id, "repo": r.repo, "kind": r.kind, "key": r.key, "title": r.title, "note": r.note, "actor": r.actor, "source": r.source, "created": r.created}


def add(repo: str, kind: str, key: str, *, title: str = "", note: str = "", actor: str = "", source: str = "") -> int:
    """Stores a decision and returns its number. The same decision again replaces the note."""
    if kind not in KINDS:
        raise ValueError(f"unknown kind {kind}")
    with store._write(), db.session() as s:
        rows = s.scalars(select(TeamMemoryRow).where(TeamMemoryRow.repo == repo)).all()
        same = next((r for r in rows if r.kind == kind and r.key == key), None)
        if same is None:
            if len(rows) >= MAX_ENTRIES or (kind == "instruction" and sum(r.kind == kind for r in rows) >= MAX_INSTRUCTIONS):
                raise Full(f"at most {MAX_INSTRUCTIONS if kind == 'instruction' else MAX_ENTRIES} entries per repository; `/codereview forget <number>` removes one")
            same = TeamMemoryRow(repo=repo[:200], kind=kind, key=key[:200])
            s.add(same)
        same.title, same.note, same.actor, same.source, same.created = title[:300], note[:500], actor[:80], source[:300], time.time()
        s.flush()
        return same.id


def entries(repo: str) -> list[dict]:
    with db.session() as s:
        return [_dict(r) for r in s.scalars(select(TeamMemoryRow).where(TeamMemoryRow.repo == repo).order_by(TeamMemoryRow.id)).all()]


def remove(repo: str, number: int) -> dict | None:
    """Deletes one entry of this repository and returns it, None when there is none with this number."""
    with store._write(), db.session() as s:
        row = s.get(TeamMemoryRow, number)
        if row is None or row.repo != repo:
            return None
        out = _dict(row)
        s.execute(delete(TeamMemoryRow).where(TeamMemoryRow.id == number))
        return out


def instructions(repo: str) -> tuple[str, ...]:
    return tuple(e["note"] for e in entries(repo) if e["kind"] == "instruction")


def muter(repo: str, fingerprint: Callable[[str, Finding, str], str]) -> Callable[[str, Finding, str], str]:
    """A function (path, finding, code line) -> why the team does not want to see it, "" when it is to be shown."""
    known = entries(repo)
    findings = {e["key"]: e for e in known if e["kind"] == "finding"}
    rules = {e["key"]: e for e in known if e["kind"] == "rule"}

    def why(path: str, f: Finding, line: str) -> str:
        e = findings.get(fingerprint(path, f, line)) or (rules.get(f.rule_id) if f.rule_id else None)
        if e is None:
            return ""
        return f"{'rule ' + e['key'] if e['kind'] == 'rule' else 'finding'} ignored by {e['actor'] or 'the team'}" + (f": {e['note']}" if e["note"] else "") + f" (no. {e['id']})"
    return why


def set_paused(repo: str, number: int, paused: bool, actor: str = "") -> None:
    with store._write(), db.session() as s:
        s.merge(PullStateRow(key=f"{repo}#{number}"[:220], paused=paused, actor=actor[:80], updated=time.time()))


def is_paused(repo: str, number: int) -> bool:
    with db.session() as s:
        row = s.get(PullStateRow, f"{repo}#{number}"[:220])
        return bool(row and row.paused)
