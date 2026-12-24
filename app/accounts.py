"""People, sessions, tokens, settings of the organisation and stored keys. Rules for who may do what: core/auth/rbac.py.

ACCOUNTS=true switches the accounts on: then the web page, the dashboard and the REST API want a signed-in person or a person's token, also from this
machine. The settings of the organisation and the stored keys work without accounts too, but only the admin pages change them."""
from __future__ import annotations

import json
import logging
import os
import re
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlalchemy import delete, func, select, update

from app import db, store
from app.config import get_settings
from core.auth import rbac
from core.auth.secrets_box import Box, check_password, hash_password, new_token, token_hash
from core.auth.sso import Identity, SsoError, role_from

log = logging.getLogger(__name__)
COOKIE = "cra_session"
TOKEN_PREFIX = "cra_"                                  # nosec B105 - not a password
EMAIL = re.compile(r"[^@\s<>\"',;]{1,64}@[^@\s<>\"',;]{1,180}")
KEY_NAME = re.compile(r"[A-Z][A-Z0-9_]{2,50}")


class AccountError(ValueError):
    """The message is for the person."""


@dataclass(frozen=True)
class User:
    id: int
    email: str
    name: str
    role: str
    active: bool = True
    provider: str = ""
    last_login: float | None = None
    has_password: bool = False

    def may(self, permission: str) -> bool:
        return self.active and rbac.may(self.role, permission)


def enabled() -> bool:
    return os.getenv("ACCOUNTS", "").strip().lower() in ("1", "true", "yes")


def _user(r: db.UserRow) -> User:
    return User(r.id, r.email, r.name or r.email, r.role, r.active, r.provider or "", r.last_login, bool(r.password))


def _folder() -> str:
    """Where the key file is: next to the SQLite database."""
    return str(Path(os.getenv("DB_PATH", "").strip() or "data/reviews.db").parent)


def box(purpose: str) -> Box:
    return Box(_folder(), purpose)


# ---------------- people ----------------

def users() -> list[User]:
    with db.session() as s:
        return [_user(r) for r in s.scalars(select(db.UserRow).order_by(db.UserRow.email))]


def _admins(s: Any, without: int = 0) -> int:
    return s.scalar(select(func.count()).select_from(db.UserRow).where(db.UserRow.role == "admin", db.UserRow.active, db.UserRow.id != without)) or 0


def add_user(email: str, role: str, password: str = "", name: str = "", by: str = "") -> User:
    """A person who may sign in: with a password, or without one through single sign-on."""
    email = email.strip().lower()
    if not EMAIL.fullmatch(email):
        raise AccountError("this is not an e-mail address")
    if role not in rbac.ROLES:
        raise AccountError(f"a role is one of {', '.join(rbac.ROLES)}")
    try:
        hashed = hash_password(password) if password else None
    except ValueError as e:
        raise AccountError(str(e)) from e
    with store._write(), db.session() as s:
        if s.scalar(select(db.UserRow).where(db.UserRow.email == email)):
            raise AccountError(f"{email} has an account already")
        row = db.UserRow(email=email, role=role, password=hashed, name=name[:120], active=True, created=time.time())
        s.add(row)
        s.flush()
        made = _user(row)
    store.audit(by or "command line", "user.add", email, {"role": role})
    return made


def change_user(user_id: int, by: str, role: str | None = None, active: bool | None = None, password: str | None = None) -> User:
    """Changes a person. The last admin stays one. A new password or a blocked account ends the person's sessions."""
    with store._write(), db.session() as s:
        row = s.get(db.UserRow, user_id)
        if row is None:
            raise AccountError("there is no such person")
        if role is not None and role not in rbac.ROLES:
            raise AccountError(f"a role is one of {', '.join(rbac.ROLES)}")
        if row.role == "admin" and row.active and (active is False or role not in (None, "admin")) and not _admins(s, row.id):
            raise AccountError("this is the last admin: make somebody else an admin first")
        changes: dict[str, Any] = {}
        if role is not None and role != row.role:
            changes["role"] = [row.role, role]
            row.role = role
        if active is not None and active != row.active:
            changes["active"] = active
            row.active = active
        if password is not None:
            try:
                row.password = hash_password(password)
            except ValueError as e:
                raise AccountError(str(e)) from e
            changes["password"] = "new"                # nosec B105
        if active is False or password is not None:
            s.execute(delete(db.SessionRow).where(db.SessionRow.user_id == user_id))
        s.flush()
        out = _user(row)
    if changes:
        store.audit(by, "user.change", out.email, changes)
    return out


# ---------------- signing in ----------------

def login(email: str, password: str, where: str = "") -> User | None:
    """The person, None for a wrong name or password. Which of the two was wrong is not told."""
    with db.session() as s:
        row = s.scalar(select(db.UserRow).where(db.UserRow.email == email.strip().lower()[:254]))
        ok = check_password(password, row.password if row and row.active else None)
        found = _user(row) if ok and row else None
    store.audit(email.strip().lower()[:80], "login" if found else "login.failed", "password", {"from": where})
    return found


def _role_for(i: Identity) -> str:
    admins = {x.strip().lower() for x in os.getenv("ADMIN_EMAILS", "").split(",") if x.strip()}
    return "admin" if i.email in admins else role_from(i.groups)


def _may_join(i: Identity) -> bool:
    """Who gets an account at the first sign-in without an invitation."""
    domains = {x.strip().lower().lstrip("@") for x in os.getenv("SSO_ALLOWED_DOMAINS", "").split(",") if x.strip()}
    return bool(_role_for(i)) or i.email.rpartition("@")[2] in domains or any(g.startswith("org:") for g in i.groups if i.provider == "github")


def admit(i: Identity, where: str = "") -> User:
    """The account of somebody an identity provider vouches for. Raises SsoError when there is none and none may be made."""
    role = _role_for(i)
    with store._write(), db.session() as s:
        row = s.scalar(select(db.UserRow).where(db.UserRow.provider == i.provider, db.UserRow.subject == i.subject[:300]))
        if row is None:
            row = s.scalar(select(db.UserRow).where(db.UserRow.email == i.email))
            if row is not None and row.subject and row.provider == i.provider:
                raise SsoError("this e-mail address belongs to another account of the identity provider: ask an admin")
        if row is None:
            if EMAIL.fullmatch(i.email) and _may_join(i):
                default = os.getenv("SSO_DEFAULT_ROLE", "viewer").strip().lower()
                row = db.UserRow(email=i.email, name=i.name[:120], role=role or (default if default in ("viewer", "developer", "manager") else "viewer"), active=True, created=time.time())
                s.add(row)
        if row is not None and row.active:
            row.provider, row.subject, row.name, row.last_login = i.provider, i.subject[:300], i.name[:120] or row.name, time.time()
            if role and role != row.role and not (row.role == "admin" and not _admins(s, row.id or 0)):
                row.role = role                        # the groups of the identity provider decide
            s.flush()
            found: User | None = _user(row)
        else:
            found = None
    if found is None:
        store.audit(i.email, "login.failed", i.provider, {"from": where, "why": "no account"})
        raise SsoError("you have no account here: ask an admin to add you")
    store.audit(found.email, "login", i.provider, {"from": where, "role": found.role})
    return found


def hours() -> float:
    try:
        return max(0.1, float(os.getenv("SESSION_HOURS", "12")))
    except ValueError:
        return 12.0


def open_session(user: User) -> str:
    """The value of the cookie."""
    token, hashed = new_token()
    now = time.time()
    with store._write(), db.session() as s:
        s.execute(delete(db.SessionRow).where(db.SessionRow.expires < now))
        s.add(db.SessionRow(hash=hashed, user_id=user.id, created=now, expires=now + hours() * 3600))
        s.execute(update(db.UserRow).where(db.UserRow.id == user.id).values(last_login=now))
    return token


def of_session(token: str) -> User | None:
    if not token:
        return None
    with db.session() as s:
        row = s.get(db.SessionRow, token_hash(token))
        if row is None or (row.expires or 0) < time.time():
            return None
        user = s.get(db.UserRow, row.user_id)
        return _user(user) if user and user.active else None


def close_session(token: str) -> None:
    with store._write(), db.session() as s:
        s.execute(delete(db.SessionRow).where(db.SessionRow.hash == token_hash(token)))


# ---------------- tokens for programs ----------------

def add_token(user: User, name: str) -> str:
    """A token for the REST API, with the rights of its person. It is shown once."""
    token, hashed = new_token(TOKEN_PREFIX)
    with store._write(), db.session() as s:
        s.add(db.ApiTokenRow(hash=hashed, user_id=user.id, name=(name.strip() or "token")[:80], created=time.time()))
    store.audit(user.email, "token.add", name[:80])
    return token


def tokens(user: User) -> list[dict]:
    with db.session() as s:
        return [{"id": r.id, "name": r.name, "created": r.created, "last_used": r.last_used} for r in s.scalars(select(db.ApiTokenRow).where(db.ApiTokenRow.user_id == user.id).order_by(db.ApiTokenRow.id))]


def drop_token(user: User, token_id: int) -> None:
    with store._write(), db.session() as s:
        s.execute(delete(db.ApiTokenRow).where(db.ApiTokenRow.id == token_id, db.ApiTokenRow.user_id == user.id))
    store.audit(user.email, "token.remove", str(token_id))


def of_token(token: str) -> User | None:
    if not token.startswith(TOKEN_PREFIX):
        return None
    now = time.time()
    with db.session() as s:
        row = s.scalar(select(db.ApiTokenRow).where(db.ApiTokenRow.hash == token_hash(token)))
        user = s.get(db.UserRow, row.user_id) if row else None
        found, old = (_user(user) if user and user.active else None), row is not None and now - (row.last_used or 0) > 60
        row_id = row.id if row else 0
    if found and old:
        with store._write(), db.session() as s:
            s.execute(update(db.ApiTokenRow).where(db.ApiTokenRow.id == row_id).values(last_used=now))
    return found


# ---------------- settings of the organisation ----------------

@dataclass(frozen=True)
class Org:
    """What holds for every repository of this server, unless its own settings say something (`blocked` holds always)."""
    mode: str = ""
    threshold: str = ""
    blocked: tuple[str, ...] = ()                      # patterns of files that are never reviewed, so never sent to a model
    paused: tuple[str, ...] = ()                       # repositories the GitHub App does not review


def org() -> Org:
    try:
        with db.session() as s:
            have = {r.key: json.loads(r.value or "null") for r in s.scalars(select(db.OrgSettingRow))}
    except Exception:                                  # a review does not fail because of them
        log.exception("the settings of the organisation could not be read")
        return Org()
    return Org(have.get("mode") or "", have.get("threshold") or "", tuple(have.get("blocked") or ()), tuple(have.get("paused") or ()))


def set_org(by: str, *, mode: str | None = None, threshold: str | None = None, blocked: Sequence[str] | None = None, paused: Sequence[str] | None = None) -> Org:
    from core.gate import THRESHOLDS
    if mode not in (None, "", "fast", "standard", "deep"):
        raise AccountError("the mode is fast, standard or deep")
    if threshold not in (None, "", *THRESHOLDS):
        raise AccountError(f"the threshold is one of {', '.join(THRESHOLDS)}")
    if blocked is not None and (len(blocked) > 200 or any(not p.strip() or len(p) > 200 or p.strip().startswith("!") for p in blocked)):
        raise AccountError("at most 200 patterns of 200 characters, one per line, none of them with ! in front")
    given = {"mode": mode, "threshold": threshold, "blocked": None if blocked is None else [p.strip() for p in blocked], "paused": None if paused is None else sorted(set(paused))}
    with store._write(), db.session() as s:
        for key, value in given.items():
            if value is None:
                continue
            row = s.get(db.OrgSettingRow, key) or db.OrgSettingRow(key=key)
            row.value, row.updated, row.updated_by = json.dumps(value), time.time(), by[:254]
            s.add(row)
    store.audit(by, "settings.change", ", ".join(k for k, v in given.items() if v is not None), {k: v for k, v in given.items() if v is not None})
    return org()


# ---------------- stored keys ----------------

def key_names() -> list[str]:
    """The keys that may be stored: of model providers and ticket systems. Not those that open this server."""
    from core.providers import PRESETS
    return sorted({"OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "JIRA_API_TOKEN", "JIRA_EMAIL", "LINEAR_API_KEY", *(p.key_env for p in PRESETS.values() if p.key_env)})


_from_store: set[str] = set()                          # variables this process has from the database, not from its environment


def keys() -> list[dict]:
    with db.session() as s:
        have = {r.name: r for r in s.scalars(select(db.StoredKeyRow))}
    return [{"name": n, "stored": n in have, "hint": have[n].hint if n in have else "", "updated": have[n].updated if n in have else None, "by": have[n].updated_by if n in have else "",
             "environment": bool(os.getenv(n)) and n not in _from_store} for n in key_names()]


def set_key(name: str, value: str, by: str) -> None:
    """Stores a key encrypted; an empty value removes it. It never comes back out of the admin pages."""
    if name not in key_names():
        raise AccountError("this key is not one of the list")
    value = value.strip()
    if len(value) > 4000 or any(c.isspace() for c in value):
        raise AccountError("a key has no spaces and at most 4000 characters")
    with store._write(), db.session() as s:
        row = s.get(db.StoredKeyRow, name)
        if not value:
            if row:
                s.delete(row)
        else:
            row = row or db.StoredKeyRow(name=name)
            row.locked, row.hint, row.updated, row.updated_by = box("keys").lock(value), value[-4:] if len(value) >= 16 else "", time.time(), by[:254]
            s.add(row)
    store.audit(by, "key.set" if value else "key.remove", name)
    apply_keys()


def apply_keys() -> list[str]:
    """Puts the stored keys into this process. A variable of the environment wins over a stored key."""
    with db.session() as s:
        have = {r.name: r.locked for r in s.scalars(select(db.StoredKeyRow))}
    done, unlock = [], box("keys") if have else None
    for name in list(_from_store - set(have)):
        os.environ.pop(name, None)
        _from_store.discard(name)
    for name, locked in have.items():
        if name not in key_names() or (os.getenv(name) and name not in _from_store):
            continue
        value = unlock.open(locked) if unlock else None
        if value is None:
            log.error("the stored key %s cannot be opened: SECRET_KEY changed; store it again", name)
            continue
        os.environ[name] = value
        _from_store.add(name)
        done.append(name)
    get_settings.cache_clear()
    return done
