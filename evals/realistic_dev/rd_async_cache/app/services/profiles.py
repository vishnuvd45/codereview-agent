"""User profiles for the API, read through an in-process cache.

One ProfileService lives as long as the process and is shared by all requests.
Other processes may change a profile as well, so readers accept data that is up
to PROFILE_TTL seconds old. Search results may be SEARCH_TTL seconds old.
"""
import asyncio
import contextlib
import logging
import time
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timezone

import asyncpg

from app.services.ttl_cache import TTLCache

logger = logging.getLogger(__name__)

PROFILE_TTL = 60.0
PROFILE_CACHE_SIZE = 20_000
SEARCH_TTL = 15.0
SEARCH_LIMIT = 50
FLUSH_INTERVAL = 30.0
COMMAND_TIMEOUT = 10.0

PROFILE_COLUMNS = "tenant_id, user_id, display_name, email, title"


@dataclass(frozen=True, slots=True)
class Profile:
    tenant_id: int
    user_id: int
    display_name: str
    email: str
    title: str


class ProfileNotFound(LookupError):
    """The tenant has no user with this id."""


def _profile_from_row(row) -> Profile:
    return Profile(
        tenant_id=row["tenant_id"],
        user_id=row["user_id"],
        display_name=row["display_name"],
        email=row["email"],
        title=row["title"],
    )


def _profile_key(user_id: int) -> str:
    return f"profile:{user_id}"


def _like_pattern(text: str) -> str:
    """Pattern for a substring match in which % and _ stand for themselves."""
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


class ProfileService:
    """Loads, searches and changes profiles.

    Call start() once when the application starts and close() when it stops.
    """

    def __init__(self, dsn: str, pool_size: int = 10):
        self._dsn = dsn
        self._pool_size = pool_size
        self._pool: asyncpg.Pool | None = None
        self._profiles = TTLCache(PROFILE_CACHE_SIZE, PROFILE_TTL)
        self._searches: dict[tuple[int, str], tuple[float, tuple[Profile, ...]]] = {}
        self._last_seen: dict[tuple[int, int], datetime] = {}
        self._flush_task: asyncio.Task | None = None

    async def start(self) -> None:
        """Start the background work. The database is contacted at the first query."""
        if self._flush_task is None:
            self._flush_task = asyncio.create_task(self._flush_loop(), name="profile-last-seen")

    async def close(self) -> None:
        """Stop the background work, write what is left and close the connections."""
        if self._flush_task is not None:
            self._flush_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._flush_task
            self._flush_task = None
        try:
            await self.flush_last_seen()
        except (asyncpg.PostgresError, OSError, asyncio.TimeoutError):
            logger.exception("last-seen times of the final interval were not written")
        if self._pool is not None:
            await self._pool.close()
            self._pool = None

    async def _get_pool(self) -> asyncpg.Pool:
        """Open the connection pool at the first use."""
        if self._pool is None:
            self._pool = await asyncpg.create_pool(
                self._dsn,
                min_size=2,
                max_size=self._pool_size,
                command_timeout=COMMAND_TIMEOUT,
            )
        return self._pool

    async def get_profile(self, tenant_id: int, user_id: int) -> Profile:
        """Return one profile, from the cache when it is fresh enough."""
        key = _profile_key(user_id)
        cached = self._profiles.get(key)
        if cached is not None:
            return cached
        pool = await self._get_pool()
        row = await pool.fetchrow(
            f"SELECT {PROFILE_COLUMNS} FROM profiles WHERE tenant_id = $1 AND user_id = $2",
            tenant_id,
            user_id,
        )
        if row is None:
            raise ProfileNotFound(user_id)
        profile = _profile_from_row(row)
        self._profiles.put(key, profile)
        return profile

    async def get_profiles(self, tenant_id: int, user_ids: Iterable[int]) -> dict[int, Profile]:
        """Return the profiles that exist, by user id. Used for lists of comments."""
        found: dict[int, Profile] = {}
        missing: list[int] = []
        for user_id in set(user_ids):
            cached = self._profiles.get(_profile_key(user_id))
            if cached is not None:
                found[user_id] = cached
            else:
                missing.append(user_id)
        if missing:
            pool = await self._get_pool()
            rows = await pool.fetch(
                f"SELECT {PROFILE_COLUMNS} FROM profiles"
                " WHERE tenant_id = $1 AND user_id = ANY($2::bigint[])",
                tenant_id,
                missing,
            )
            for row in rows:
                profile = _profile_from_row(row)
                self._profiles.put(_profile_key(profile.user_id), profile)
                found[profile.user_id] = profile
        return found

    async def search(self, tenant_id: int, text: str) -> tuple[Profile, ...]:
        """Find users of a tenant by a part of their name or email.

        The people picker calls this for every key stroke, so the same searches
        come in again and again within a few seconds.
        """
        text = text.strip().lower()
        if len(text) < 2:
            return ()
        key = (tenant_id, text)
        cached = self._searches.get(key)
        if cached is not None and cached[0] > time.monotonic():
            return cached[1]
        pool = await self._get_pool()
        rows = await pool.fetch(
            f"SELECT {PROFILE_COLUMNS} FROM profiles"
            " WHERE tenant_id = $1 AND (display_name ILIKE $2 OR email ILIKE $2)"
            " ORDER BY display_name, user_id LIMIT $3",
            tenant_id,
            _like_pattern(text),
            SEARCH_LIMIT,
        )
        result = tuple(_profile_from_row(row) for row in rows)
        self._searches[key] = (time.monotonic() + SEARCH_TTL, result)
        return result

    async def update_profile(
        self, tenant_id: int, user_id: int, *, display_name: str, title: str
    ) -> Profile:
        """Change name and title. The caller has checked that the user may do this."""
        display_name = display_name.strip()
        if not display_name:
            raise ValueError("display_name must not be empty")
        pool = await self._get_pool()
        row = await pool.fetchrow(
            "UPDATE profiles SET display_name = $3, title = $4"
            f" WHERE tenant_id = $1 AND user_id = $2 RETURNING {PROFILE_COLUMNS}",
            tenant_id,
            user_id,
            display_name,
            title.strip(),
        )
        if row is None:
            raise ProfileNotFound(user_id)
        profile = _profile_from_row(row)
        self._profiles.put(_profile_key(user_id), profile)
        return profile

    async def delete_profile(self, tenant_id: int, user_id: int) -> None:
        """Remove a profile; deleting one that is already gone is fine."""
        pool = await self._get_pool()
        await pool.execute(
            "DELETE FROM profiles WHERE tenant_id = $1 AND user_id = $2", tenant_id, user_id
        )
        self._profiles.drop(_profile_key(user_id))
        self._last_seen.pop((tenant_id, user_id), None)

    def touch(self, tenant_id: int, user_id: int) -> None:
        """Remember that the user is active; written to the database in batches."""
        self._last_seen[(tenant_id, user_id)] = datetime.now(timezone.utc)

    async def flush_last_seen(self) -> int:
        """Write the collected last-seen times and return how many there were."""
        if not self._last_seen:
            return 0
        batch, self._last_seen = self._last_seen, {}
        try:
            pool = await self._get_pool()
            await pool.executemany(
                "UPDATE profiles SET last_seen_at = GREATEST(last_seen_at, $3)"
                " WHERE tenant_id = $1 AND user_id = $2",
                [(tenant_id, user_id, seen) for (tenant_id, user_id), seen in batch.items()],
            )
        except BaseException:  # also when the task is cancelled
            # Keep the times for the next attempt; newer ones win over the batch.
            self._last_seen = {**batch, **self._last_seen}
            raise
        return len(batch)

    async def _flush_loop(self) -> None:
        """Write the last-seen times every FLUSH_INTERVAL seconds."""
        while True:
            try:
                await asyncio.sleep(FLUSH_INTERVAL)
                count = await self.flush_last_seen()
                logger.debug("wrote %s last-seen times", count)
            except (Exception, asyncio.CancelledError):
                logger.exception("writing last-seen times failed, next attempt follows")
