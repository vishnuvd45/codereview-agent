"""Passwords, session tokens and keys at rest.

SECRET_KEY is the key everything is encrypted with. Without it the server makes one in a file next to its database, readable only by its user. Who has
the database but not this key cannot read a stored key."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

MIN_PASSWORD = 12
_N, _R, _P = 2 ** 15, 8, 1


def _master(folder: str) -> bytes:
    if given := os.getenv("SECRET_KEY", "").strip():
        if len(given) < 32:
            raise RuntimeError("SECRET_KEY is too short: use `python -c \"import secrets; print(secrets.token_urlsafe(48))\"`")
        return given.encode()
    path = Path(folder) / "secret.key"
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return path.read_bytes().strip()
    with os.fdopen(fd, "wb") as f:
        f.write(secrets.token_urlsafe(48).encode())
    return path.read_bytes().strip()


class Box:
    """Encrypts texts for one purpose. A text for one purpose does not open as one for another."""

    def __init__(self, folder: str, purpose: str) -> None:
        key = hmac.new(_master(folder), f"codereview:{purpose}".encode(), hashlib.sha256).digest()
        self._fernet = Fernet(base64.urlsafe_b64encode(key))

    def lock(self, text: str) -> str:
        return self._fernet.encrypt(text.encode()).decode()

    def open(self, locked: str, max_age: int | None = None) -> str | None:
        """The text, None when it was changed, locked with another key, or is too old."""
        try:
            return self._fernet.decrypt(locked.encode(), ttl=max_age).decode()
        except (InvalidToken, ValueError):
            return None

    def lock_data(self, data: dict) -> str:
        return self.lock(json.dumps(data))

    def open_data(self, locked: str, max_age: int) -> dict | None:
        text = self.open(locked, max_age)
        return json.loads(text) if text else None


def hash_password(password: str) -> str:
    if len(password) < MIN_PASSWORD:
        raise ValueError(f"a password needs at least {MIN_PASSWORD} characters")
    salt = secrets.token_bytes(16)
    made = hashlib.scrypt(password.encode(), salt=salt, n=_N, r=_R, p=_P, maxmem=64 * 1024 * 1024)
    return f"scrypt${base64.b64encode(salt).decode()}${base64.b64encode(made).decode()}"


_NOBODY = "scrypt$" + base64.b64encode(b"0" * 16).decode() + "$" + base64.b64encode(b"0" * 64).decode()


def check_password(password: str, stored: str | None) -> bool:
    """Takes as long for somebody who does not exist, so that the time does not tell who has an account."""
    try:
        _, salt, want = (stored or _NOBODY).split("$")
        made = hashlib.scrypt(password[:1000].encode(), salt=base64.b64decode(salt), n=_N, r=_R, p=_P, maxmem=64 * 1024 * 1024)
    except ValueError:
        return False
    return hmac.compare_digest(made, base64.b64decode(want)) and stored is not None


def new_token(prefix: str = "") -> tuple[str, str]:
    """(token, its hash). Only the hash is stored."""
    token = prefix + secrets.token_urlsafe(32)
    return token, token_hash(token)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()

