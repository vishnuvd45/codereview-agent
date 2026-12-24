"""API key authentication and rate limiting (both optional; nothing to configure for local use).

Authentication: set API_KEYS=key1,key2 to require `X-API-Key: <key>` (or `Authorization: Bearer <key>`) on
/api/* requests. Requests from 127.0.0.1 / ::1 are allowed without a key unless AUTH_LOCALHOST_BYPASS=false.
Health, liveness and readiness probes, the web page, static files and the OpenAPI docs stay open. The GitHub
webhook is authenticated by its HMAC signature instead.

Rate limiting: a sliding one-minute window per client (API key, else IP address), kept in this process.
With ACCOUNTS=true (app/accounts.py) a signed-in person or a person's token is needed instead, also on this machine, and the role decides what a
request may do.

RATE_LIMIT_PER_MINUTE for all API requests, RATE_LIMIT_REVIEWS_PER_MINUTE for starting reviews. 0 turns a limit off.
"""
from __future__ import annotations

import hashlib
import hmac
import threading
import time
from collections import defaultdict, deque
from collections.abc import Awaitable, Callable

from fastapi import Request
from fastapi.responses import JSONResponse, Response

from app.config import get_settings

OPEN_PATHS = ("/api/health", "/api/healthz", "/api/ready")
LOCAL_HOSTS = {"127.0.0.1", "::1", "localhost"}
REVIEW_STARTS = ("/api/reviews", "/api/reviews/")


def _presented_key(request: Request) -> str:
    key = request.headers.get("x-api-key", "")
    if not key:
        auth = request.headers.get("authorization", "")
        if auth.lower().startswith("bearer "):
            key = auth[7:].strip()
    return key


def _valid(key: str, keys: tuple[str, ...]) -> bool:
    return any(hmac.compare_digest(key.encode(), k.encode()) for k in keys)


def key_id(key: str) -> str:
    """Never log a key: keys are identified by a short hash."""
    return "key:" + hashlib.sha256(key.encode()).hexdigest()[:8]


def actor(request: Request) -> str:
    return getattr(request.state, "actor", "") or (request.client.host if request.client else "unknown")


class RateLimiter:
    def __init__(self):
        self._hits: dict[tuple[str, str], deque] = defaultdict(deque)
        self._lock = threading.Lock()

    def check(self, ident: str, bucket: str, limit: int, window: float = 60.0) -> float:
        """0 when allowed, else seconds until the next request would be allowed."""
        if limit <= 0:
            return 0.0
        now = time.monotonic()
        with self._lock:
            q = self._hits[(ident, bucket)]
            while q and now - q[0] >= window:
                q.popleft()
            if len(q) >= limit:
                return round(window - (now - q[0]), 1) or 0.1
            q.append(now)
            if len(self._hits) > 10_000:   # forget idle clients
                for k in [k for k, v in self._hits.items() if not v][:5000]:
                    self._hits.pop(k, None)
            return 0.0

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


limiter = RateLimiter()


def same_origin(request: Request) -> bool:
    """Whether a request that changes something comes from a page of this server. A browser says so by itself; a request that does not is refused."""
    origin = request.headers.get("origin", "")
    if origin and origin != "null":
        return origin.partition("://")[2].lower() == request.headers.get("host", "").lower()
    return request.headers.get("sec-fetch-site", "") == "same-origin"


def _check_person(request: Request, path: str) -> Response | None:
    """With accounts: who asks, and may they? None when they may."""
    from app import accounts
    from core.auth import rbac
    key = _presented_key(request)
    user = accounts.of_token(key) if key else accounts.of_session(request.cookies.get(accounts.COOKIE, ""))
    if user is None:
        return JSONResponse({"detail": "Sign in, or send a token of yours as X-API-Key"}, status_code=401, headers={"WWW-Authenticate": "Bearer"})
    if not key and request.method not in ("GET", "HEAD", "OPTIONS") and not same_origin(request):
        return JSONResponse({"detail": "This request did not come from a page of this server"}, status_code=403)
    request.state.actor = user.email
    if not user.may(permission := rbac.permission_for(request.method, path)):
        return JSONResponse({"detail": f"Your role ({user.role}) does not allow this ({permission})"}, status_code=403)
    return None


async def auth_and_rate_limit(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
    path = request.url.path
    if not (path.startswith("/api/") or path == "/webhook"):
        return await call_next(request)
    s = get_settings()
    host = request.client.host if request.client else ""
    request.state.actor = "local" if host in LOCAL_HOSTS else host
    from app import accounts
    if accounts.enabled() and path.startswith("/api/") and path not in OPEN_PATHS:
        if refused := _check_person(request, path):
            return refused
        needs_key = False
    else:
        needs_key = path.startswith("/api/") and path not in OPEN_PATHS and bool(s.api_keys)
    if needs_key and not (s.auth_localhost_bypass and host in LOCAL_HOSTS):
        key = _presented_key(request)
        if not key or not _valid(key, s.api_keys):
            return JSONResponse({"detail": "Missing or invalid API key (send X-API-Key)"}, status_code=401,
                                headers={"WWW-Authenticate": "Bearer"})
        request.state.actor = key_id(key)
    ident = request.state.actor
    wait = limiter.check(ident, "all", s.rate_limit_per_minute)
    if not wait and request.method == "POST" and (path in REVIEW_STARTS or path.endswith("/rerun")):
        wait = limiter.check(ident, "reviews", s.rate_limit_reviews_per_minute)
    if wait:
        return JSONResponse({"detail": f"Rate limit exceeded; retry in {wait:.0f}s"}, status_code=429,
                            headers={"Retry-After": str(max(1, int(wait + 0.999)))})
    return await call_next(request)
