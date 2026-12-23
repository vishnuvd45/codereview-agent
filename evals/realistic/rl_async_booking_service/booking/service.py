"""Seat booking for events: holds, confirmations, waiting list and the clean-up of expired holds."""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Protocol

logger = logging.getLogger(__name__)

HOLD_TIME = timedelta(minutes=10)
SWEEP_INTERVAL = 30.0
MAX_SEATS_PER_HOLD = 8
MAIL_ATTEMPTS = 3
MAIL_BACKOFF = 0.5


class Store(Protocol):
    """Small async key-value store (Redis in production, a dictionary in tests)."""

    async def get(self, key: str) -> str | None: ...

    async def set(self, key: str, value: str) -> None: ...

    async def delete(self, key: str) -> None: ...

    async def keys(self, prefix: str) -> list[str]: ...


class PaymentClient(Protocol):
    async def capture(self, *, amount_cents: int, token: str, idempotency_key: str) -> str: ...


class Mailer(Protocol):
    async def send(self, to: str, template: str, data: dict[str, object]) -> None: ...


class BookingError(Exception):
    """Something the customer can be told."""


class SoldOut(BookingError):
    pass


class HoldExpired(BookingError):
    pass


@dataclass
class Event:
    id: str
    name: str
    capacity: int
    price_cents: int
    booked: int = 0
    held: int = 0

    @property
    def free(self) -> int:
        return self.capacity - self.booked - self.held


@dataclass
class Hold:
    id: str
    event_id: str
    email: str
    seats: int
    expires_at: str

    def expired(self, now: datetime) -> bool:
        return datetime.fromisoformat(self.expires_at) <= now


@dataclass
class Booking:
    id: str
    event_id: str
    email: str
    seats: int
    charge_id: str
    created_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())


class KeyedLocks:
    """One asyncio.Lock per key, dropped again when nobody uses it."""

    def __init__(self) -> None:
        self._locks: dict[str, tuple[asyncio.Lock, int]] = {}

    @contextlib.asynccontextmanager
    async def hold(self, key: str):
        lock, users = self._locks.get(key, (asyncio.Lock(), 0))
        self._locks[key] = (lock, users + 1)
        try:
            async with lock:
                yield
        finally:
            lock, users = self._locks[key]
            if users == 1:
                del self._locks[key]
            else:
                self._locks[key] = (lock, users - 1)


class BookingService:
    """Runs as a single process per region, so in-process locks are enough."""

    def __init__(
        self,
        store: Store,
        payments: PaymentClient,
        mailer: Mailer,
        now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ):
        self.store = store
        self.payments = payments
        self.mailer = mailer
        self.now = now
        self.locks = KeyedLocks()
        self._sweeper: asyncio.Task[None] | None = None

    # ---------------- life cycle ----------------

    async def start(self) -> None:
        if self._sweeper is None:
            self._sweeper = asyncio.create_task(self._sweep_forever(), name="hold-sweeper")

    async def stop(self) -> None:
        if self._sweeper is not None:
            self._sweeper.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._sweeper
            self._sweeper = None

    # ---------------- events ----------------

    async def create_event(self, name: str, capacity: int, price_cents: int) -> Event:
        if capacity < 1 or price_cents < 0:
            raise ValueError("capacity must be positive and the price not negative")
        event = Event(id=uuid.uuid4().hex, name=name, capacity=capacity, price_cents=price_cents)
        await self._save_event(event)
        return event

    async def get_event(self, event_id: str) -> Event:
        raw = await self.store.get(f"event:{event_id}")
        if raw is None:
            raise BookingError("unknown event")
        return Event(**json.loads(raw))

    async def change_capacity(self, event_id: str, capacity: int) -> Event:
        async with self.locks.hold(event_id):
            event = await self.get_event(event_id)
            if capacity < event.booked + event.held:
                raise BookingError("more seats are taken than the new capacity allows")
            event.capacity = capacity
            await self._save_event(event)
        await self._notify_waiting_list(event)
        return event

    # ---------------- holds and bookings ----------------

    async def hold_seats(self, event_id: str, email: str, seats: int) -> Hold:
        """Reserve seats for ten minutes while the customer types in the card number."""
        if not 1 <= seats <= MAX_SEATS_PER_HOLD:
            raise BookingError(f"between 1 and {MAX_SEATS_PER_HOLD} seats can be booked at once")
        event = await self.get_event(event_id)
        if event.free < seats:
            raise SoldOut(f"only {event.free} seats are left")
        hold = Hold(
            id=uuid.uuid4().hex,
            event_id=event_id,
            email=email,
            seats=seats,
            expires_at=(self.now() + HOLD_TIME).isoformat(),
        )
        event.held += seats
        await self._save_event(event)
        await self.store.set(f"hold:{hold.id}", json.dumps(asdict(hold)))
        return hold

    async def release_hold(self, hold_id: str) -> None:
        hold = await self._get_hold(hold_id)
        if hold is None:
            return
        async with self.locks.hold(hold.event_id):
            await self._release(hold_id)

    async def confirm(self, hold_id: str, card_token: str) -> Booking:
        """Charge the card and turn a hold into a booking.

        The lock is held during the payment, so the sweeper cannot take the seats away in the meantime. The app retries this
        call when it gets no answer.
        """
        hold = await self._get_hold(hold_id)
        if hold is None:
            raise HoldExpired("the reservation has expired")
        async with self.locks.hold(hold.event_id):
            hold = await self._get_hold(hold_id)
            if hold is None or hold.expired(self.now()):
                raise HoldExpired("the reservation has expired")
            event = await self.get_event(hold.event_id)
            charge_id = await self.payments.capture(
                amount_cents=event.price_cents * hold.seats,
                token=card_token,
                idempotency_key=uuid.uuid4().hex,
            )
            booking = Booking(
                id=hold.id, event_id=event.id, email=hold.email, seats=hold.seats, charge_id=charge_id
            )
            event.held -= hold.seats
            event.booked += hold.seats
            await self.store.set(f"booking:{booking.id}", json.dumps(asdict(booking)))
            await self._save_event(event)
            await self.store.delete(f"hold:{hold.id}")
        asyncio.create_task(self._send_confirmation(booking, event))
        return booking

    # ---------------- waiting list ----------------

    async def join_waiting_list(self, event_id: str, email: str) -> int:
        """Returns the position on the list, starting with 1."""
        async with self.locks.hold(event_id):
            await self.get_event(event_id)
            waiting = await self._waiting(event_id)
            if email not in waiting:
                waiting.append(email)
                await self.store.set(f"waiting:{event_id}", json.dumps(waiting))
            return waiting.index(email) + 1

    async def _notify_waiting_list(self, event: Event) -> None:
        async with self.locks.hold(event.id):
            current = await self.get_event(event.id)
            waiting = await self._waiting(event.id)
            lucky, rest = waiting[: max(current.free, 0)], waiting[max(current.free, 0) :]
            if not lucky:
                return
            await self.store.set(f"waiting:{event.id}", json.dumps(rest))
        for email in lucky:
            await self._mail(email, "seats-available", {"event": event.name})

    # ---------------- expired holds ----------------

    async def _sweep_forever(self) -> None:
        while True:
            try:
                await self.sweep()
            except Exception:
                logger.exception("the clean-up of expired holds failed; next attempt in %.0f s", SWEEP_INTERVAL)
            await asyncio.sleep(SWEEP_INTERVAL)

    async def sweep(self) -> int:
        """Give the seats of expired holds back. Returns how many holds were removed."""
        removed = 0
        freed: set[str] = set()
        for key in await self.store.keys("hold:"):
            hold = await self._get_hold(key.removeprefix("hold:"))
            if hold is None or not hold.expired(self.now()):
                continue
            async with self.locks.hold(hold.event_id):
                if await self._release(hold.id):
                    removed += 1
                    freed.add(hold.event_id)
        for event_id in freed:
            await self._notify_waiting_list(await self.get_event(event_id))
        return removed

    # ---------------- helpers ----------------

    async def _release(self, hold_id: str) -> bool:
        """Needs the lock of the event."""
        hold = await self._get_hold(hold_id)
        if hold is None:
            return False
        event = await self.get_event(hold.event_id)
        event.held -= hold.seats
        await self._save_event(event)
        await self.store.delete(f"hold:{hold.id}")
        return True

    async def _get_hold(self, hold_id: str) -> Hold | None:
        raw = await self.store.get(f"hold:{hold_id}")
        return Hold(**json.loads(raw)) if raw else None

    async def _save_event(self, event: Event) -> None:
        await self.store.set(f"event:{event.id}", json.dumps(asdict(event)))

    async def _waiting(self, event_id: str) -> list[str]:
        raw = await self.store.get(f"waiting:{event_id}")
        return json.loads(raw) if raw else []

    async def _send_confirmation(self, booking: Booking, event: Event) -> None:
        await self._mail(booking.email, "booking-confirmed", {"event": event.name, "seats": booking.seats, "id": booking.id})

    async def _mail(self, to: str, template: str, data: dict[str, object]) -> None:
        """A mail that cannot be delivered must not undo a booking, so failures are only logged."""
        send: Callable[[], Awaitable[None]] = lambda: self.mailer.send(to, template, data)
        for attempt in range(1, MAIL_ATTEMPTS + 1):
            try:
                await send()
                return
            except Exception:
                logger.warning("mail '%s' failed (attempt %d of %d)", template, attempt, MAIL_ATTEMPTS, exc_info=True)
                if attempt < MAIL_ATTEMPTS:
                    await asyncio.sleep(MAIL_BACKOFF * 2**attempt)
