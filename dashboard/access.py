"""Who may see the dashboard. With DASHBOARD_PASSWORD a browser asks for a name and a password; without one only this machine may look.
DASHBOARD_OPEN=true turns the check off, for a container whose port is published on 127.0.0.1 only. With ACCOUNTS=true none of these count: people sign in."""
from __future__ import annotations

import base64
import hmac
import os
from urllib.parse import urlencode

from fastapi import HTTPException, Request

from app import accounts

LOCAL = {"127.0.0.1", "::1", "localhost", "testclient"}


def _basic(request: Request) -> tuple[str, str]:
    kind, _, value = request.headers.get("authorization", "").partition(" ")
    if kind.lower() != "basic":
        return "", ""
    try:
        name, _, password = base64.b64decode(value, validate=True).decode("utf-8").partition(":")
    except (ValueError, UnicodeDecodeError):
        return "", ""
    return name, password


def person(request: Request, permission: str = "dashboard.view") -> accounts.User:
    """The signed-in person. Without one the browser goes to the sign-in page; without the right the answer is no."""
    user = accounts.of_session(request.cookies.get(accounts.COOKIE, ""))
    if user is None:
        there = f"/login?{urlencode({'next': request.url.path})}"
        if request.headers.get("HX-Request") == "true":
            raise HTTPException(401, "Sign in again", headers={"HX-Redirect": there})
        raise HTTPException(303, headers={"Location": there})
    if not user.may(permission):
        raise HTTPException(403, f"Your role ({user.role}) does not allow this")
    return user


def viewer(request: Request) -> str:
    """The name of the person, or an answer that asks for one."""
    if accounts.enabled():
        return person(request).email
    password = os.getenv("DASHBOARD_PASSWORD", "")
    if password:
        name, given = _basic(request)
        right = hmac.compare_digest(given.encode(), password.encode()) & hmac.compare_digest(name.encode(), os.getenv("DASHBOARD_USER", "admin").encode())
        if not right:
            raise HTTPException(401, "Name or password is wrong", headers={"WWW-Authenticate": 'Basic realm="CodeReview dashboard", charset="UTF-8"'})
        return name
    if os.getenv("DASHBOARD_OPEN", "").strip().lower() in ("true", "1", "yes") or (request.client.host if request.client else "") in LOCAL:
        return "local"
    raise HTTPException(403, "Set DASHBOARD_PASSWORD to open the dashboard to other machines")
