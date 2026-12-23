"""Sign-up, login, sessions and profile of a user account."""
from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
from datetime import UTC, datetime, timedelta
from typing import Annotated

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, Response, status
from fastapi.security import APIKeyCookie
from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator
from sqlalchemy import delete, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import settings
from app.db import get_session
from app.mail import send_password_reset, send_welcome
from app.models import LoginSession, PasswordReset, User
from app.ratelimit import limit_by_ip

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/account", tags=["account"])

COOKIE = "session"
SESSION_TIME = timedelta(days=14)
RESET_TIME = timedelta(minutes=30)
MIN_PASSWORD = 12

hasher = PasswordHasher()
# verified when an address is unknown, so both cases take the same time
DUMMY_HASH = hasher.hash(secrets.token_urlsafe(16))

Database = Annotated[Session, Depends(get_session)]
cookie = APIKeyCookie(name=COOKIE, auto_error=False)


class SignUp(BaseModel):
    email: EmailStr
    password: str = Field(min_length=MIN_PASSWORD, max_length=200)
    name: str = Field(min_length=1, max_length=100)

    @field_validator("name")
    @classmethod
    def strip_name(cls, value: str) -> str:
        value = " ".join(value.split())
        if not value:
            raise ValueError("the name must not be empty")
        return value


class Login(BaseModel):
    email: EmailStr
    password: str = Field(max_length=200)


class ProfilePatch(BaseModel):
    """Only these fields can be changed by the user; everything else in the body is refused."""

    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=100)
    newsletter: bool | None = None


class NewPassword(BaseModel):
    current: str = Field(max_length=200)
    new: str = Field(min_length=MIN_PASSWORD, max_length=200)


class ResetRequest(BaseModel):
    email: EmailStr


class ResetConfirm(BaseModel):
    token: str = Field(min_length=20, max_length=200)
    password: str = Field(min_length=MIN_PASSWORD, max_length=200)


class Profile(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    email: str
    name: str
    newsletter: bool
    created_at: datetime


def _digest(token: str) -> str:
    """Tokens are long random values, so a fast keyed hash is enough. The database never sees the token itself."""
    return hmac.new(settings.secret_key.encode(), token.encode(), hashlib.sha256).hexdigest()


def _password_ok(stored: str, password: str) -> bool:
    try:
        return hasher.verify(stored, password)
    except (VerificationError, InvalidHashError):
        return False


def _start_session(session: Session, response: Response, user: User) -> None:
    token = secrets.token_urlsafe(32)
    session.add(LoginSession(user_id=user.id, digest=_digest(token), expires_at=datetime.now(UTC) + SESSION_TIME))
    response.set_cookie(
        COOKIE,
        token,
        max_age=int(SESSION_TIME.total_seconds()),
        httponly=True,
        secure=True,
        samesite="lax",
    )


def current_user(session: Database, token: Annotated[str | None, Depends(cookie)]) -> User:
    if token:
        user = session.scalar(
            select(User)
            .join(LoginSession, LoginSession.user_id == User.id)
            .where(
                LoginSession.digest == _digest(token),
                LoginSession.expires_at > datetime.now(UTC),
                User.active.is_(True),
            )
        )
        if user is not None:
            return user
    raise HTTPException(status.HTTP_401_UNAUTHORIZED, "please log in")


CurrentUser = Annotated[User, Depends(current_user)]


def same_origin(request: Request) -> None:
    """Browsers send Origin with every POST, PATCH and DELETE; another site cannot forge it."""
    origin = request.headers.get("origin")
    if origin is not None and origin not in settings.allowed_origins:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "wrong origin")


# ---------------- sign-up and login ----------------


@router.post(
    "",
    response_model=Profile,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(limit_by_ip(5, per_minutes=60)), Depends(same_origin)],
)
def sign_up(body: SignUp, response: Response, session: Database, background: BackgroundTasks) -> User:
    user = User(email=body.email.lower(), name=body.name, password_hash=hasher.hash(body.password), active=True)
    session.add(user)
    try:
        session.flush()
    except IntegrityError as exc:
        session.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "there already is an account with this address") from exc
    _start_session(session, response, user)
    session.commit()
    background.add_task(send_welcome, user.email, user.name)
    return user


@router.post(
    "/login",
    response_model=Profile,
    dependencies=[Depends(limit_by_ip(10, per_minutes=15)), Depends(same_origin)],
)
def login(body: Login, response: Response, session: Database) -> User:
    user = session.scalar(select(User).where(User.email == body.email.lower(), User.active.is_(True)))
    correct = _password_ok(user.password_hash if user else DUMMY_HASH, body.password)
    if user is None or not correct:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "e-mail address or password is wrong")
    if hasher.check_needs_rehash(user.password_hash):
        user.password_hash = hasher.hash(body.password)
    _start_session(session, response, user)
    session.commit()
    return user


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT, dependencies=[Depends(same_origin)])
def logout(response: Response, session: Database, token: Annotated[str | None, Depends(cookie)]) -> None:
    if token:
        session.execute(delete(LoginSession).where(LoginSession.digest == _digest(token)))
        session.commit()
    response.delete_cookie(COOKIE, httponly=True, secure=True, samesite="lax")


# ---------------- profile ----------------


@router.get("", response_model=Profile)
def read_profile(user: CurrentUser) -> User:
    return user


@router.patch("", response_model=Profile, dependencies=[Depends(same_origin)])
def change_profile(body: ProfilePatch, user: CurrentUser, session: Database) -> User:
    for name, value in body.model_dump(exclude_none=True).items():
        setattr(user, name, value)
    session.commit()
    return user


@router.put("/password", status_code=status.HTTP_204_NO_CONTENT, dependencies=[Depends(same_origin)])
def change_password(
    body: NewPassword,
    user: CurrentUser,
    session: Database,
    token: Annotated[str | None, Depends(cookie)],
) -> None:
    """All other sessions of the user end."""
    if not _password_ok(user.password_hash, body.current):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "the current password is wrong")
    user.password_hash = hasher.hash(body.new)
    session.execute(
        delete(LoginSession).where(LoginSession.user_id == user.id, LoginSession.digest != _digest(token or ""))
    )
    session.commit()


# ---------------- forgotten password ----------------


@router.post(
    "/reset",
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(limit_by_ip(5, per_minutes=60)), Depends(same_origin)],
)
def request_reset(body: ResetRequest, session: Database, background: BackgroundTasks) -> dict[str, str]:
    """The answer does not tell whether the address is known."""
    user = session.scalar(select(User).where(User.email == body.email.lower(), User.active.is_(True)))
    if user is not None:
        token = secrets.token_urlsafe(32)
        session.add(PasswordReset(user_id=user.id, digest=_digest(token), expires_at=datetime.now(UTC) + RESET_TIME))
        session.commit()
        background.add_task(send_password_reset, user.email, token)
    return {"message": "If the address is known, a mail is on its way."}


@router.post("/reset/confirm", status_code=status.HTTP_204_NO_CONTENT, dependencies=[Depends(limit_by_ip(10, per_minutes=60))])
def confirm_reset(body: ResetConfirm, session: Database) -> None:
    """A token works once: only the request that marks it as used may set the password."""
    now = datetime.now(UTC)
    user_id = session.scalar(
        update(PasswordReset)
        .where(PasswordReset.digest == _digest(body.token), PasswordReset.used_at.is_(None), PasswordReset.expires_at > now)
        .values(used_at=now)
        .returning(PasswordReset.user_id)
    )
    if user_id is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "this link is no longer valid")
    session.execute(update(User).where(User.id == user_id).values(password_hash=hasher.hash(body.password)))
    session.execute(delete(LoginSession).where(LoginSession.user_id == user_id))
    session.commit()


def delete_expired(session: Session, batch: int = 5000) -> int:
    """Called every hour by the scheduler. Works in batches, so no lock is held for long."""
    removed = 0
    for table in ("login_sessions", "password_resets"):
        while True:
            result = session.execute(
                text(f"DELETE FROM {table} WHERE id IN (SELECT id FROM {table} WHERE expires_at < :now LIMIT :batch)"),
                {"now": datetime.now(UTC), "batch": batch},
            )
            session.commit()
            removed += result.rowcount
            if result.rowcount < batch:
                break
    logger.info("%d expired rows removed", removed)
    return removed
