"""Database access of the auth module. Each function runs in its own transaction."""
from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class User:
    id: int
    email: str
    active: bool
    session_version: int


@dataclass(frozen=True)
class LoginLink:
    id: int
    user_id: int
    created_at: datetime
    expires_at: datetime
    used_at: datetime | None


def get_user(user_id: int) -> User | None:
    raise NotImplementedError


def find_user_by_email(email: str) -> User | None:
    raise NotImplementedError


def find_user_by_subject(provider: str, subject: str) -> User | None:
    raise NotImplementedError


def link_subject(user_id: int, provider: str, subject: str) -> None:
    raise NotImplementedError


def bump_session_version(user_id: int) -> None:
    """End all sessions of the user."""
    raise NotImplementedError


def count_recent_links(user_id: int, since: datetime) -> int:
    raise NotImplementedError


def add_login_link(user_id: int, token_hash: str, expires_at: datetime) -> None:
    raise NotImplementedError


def find_login_link(token_hash: str) -> LoginLink | None:
    """Return the link with this hash, also when it is used or old."""
    raise NotImplementedError


def mark_link_used(link_id: int) -> bool:
    """UPDATE ... SET used_at = now() WHERE id = ? AND used_at IS NULL; True if a row changed."""
    raise NotImplementedError
