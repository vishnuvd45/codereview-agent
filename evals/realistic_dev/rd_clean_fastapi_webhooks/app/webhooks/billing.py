"""Receiver for the webhooks of the billing provider.

The provider signs every request, delivers an event at least once and not
always in order, and repeats a delivery for three days until it gets a 2xx
answer. Hence:

* the signature is checked over the raw body before anything is parsed;
* the event id is inserted in the same transaction as the changes, so an event
  has either all of its effects or none, and a repeated delivery has no effect;
* updates never move a record back to an older state;
* mails are written to the outbox and sent by a worker after the commit.
"""
import hashlib
import hmac
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.deps import Settings, get_session, get_settings
from app.models import Account, Invoice, OutboxMessage, WebhookEvent

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/webhooks", tags=["webhooks"])

SIGNATURE_HEADER = "Billing-Signature"
SIGNATURE_TOLERANCE_SECONDS = 300
MAX_BODY_BYTES = 256 * 1024

Ref = Annotated[str, Field(min_length=1, max_length=80)]


class Event(BaseModel):
    """Envelope that all events share."""

    id: Ref
    type: Ref
    created: int = Field(ge=0, le=4_102_444_800)
    data: dict[str, Any]


class InvoiceData(BaseModel):
    invoice: Ref


class RefundData(BaseModel):
    invoice: Ref
    # Total refunded so far, not the amount of the latest refund.
    amount_refunded: int = Field(ge=0, le=10**12)


class SubscriptionData(BaseModel):
    subscription: Ref
    version: int = Field(ge=1, le=2_147_483_647)
    plan: str = Field(min_length=1, max_length=40)
    status: str = Field(min_length=1, max_length=20)


class UnknownRecord(Exception):
    """The event refers to a record that is not in our database (yet)."""


async def _read_body(request: Request) -> bytes:
    """Read the raw body and stop as soon as it is larger than allowed."""
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BODY_BYTES:
            raise HTTPException(status_code=413, detail="Body too large")
    return bytes(body)


def _parse_signature_header(header: str) -> tuple[int, list[str]]:
    """Split `t=1700000000,v1=abc,v1=def` into the time and the signatures."""
    timestamp = None
    signatures = []
    for part in header.split(","):
        name, _, value = part.strip().partition("=")
        if name == "t":
            if len(value) > 12:
                raise ValueError("timestamp too long")
            timestamp = int(value)
        elif name == "v1":
            signatures.append(value)
    if timestamp is None or not signatures:
        raise ValueError("incomplete signature header")
    return timestamp, signatures


def _signature_is_valid(header: str, body: bytes, settings: Settings) -> bool:
    """Check age and HMAC of a delivery against all active secrets."""
    try:
        timestamp, signatures = _parse_signature_header(header)
    except ValueError:
        return False
    if abs(time.time() - timestamp) > SIGNATURE_TOLERANCE_SECONDS:
        return False

    signed = str(timestamp).encode("ascii") + b"." + body
    valid = False
    for secret in settings.billing_webhook_secrets:
        key = secret.get_secret_value().encode("utf-8")
        expected = hmac.new(key, signed, hashlib.sha256).hexdigest().encode("ascii")
        for signature in signatures:
            # Compared as bytes: compare_digest refuses str with non-ASCII characters.
            if hmac.compare_digest(expected, signature.encode("utf-8")):
                valid = True
    return valid


async def _get_invoice(session: AsyncSession, provider_ref: str) -> Invoice:
    """Load an invoice and lock its row until the end of the transaction."""
    invoice = await session.scalar(
        select(Invoice).where(Invoice.provider_ref == provider_ref).with_for_update()
    )
    if invoice is None:
        raise UnknownRecord(f"invoice {provider_ref}")
    return invoice


async def _invoice_paid(session: AsyncSession, event: Event) -> None:
    data = InvoiceData.model_validate(event.data)
    invoice = await _get_invoice(session, data.invoice)
    if invoice.status == "paid":
        return
    invoice.status = "paid"
    invoice.paid_at = datetime.fromtimestamp(event.created, tz=timezone.utc)
    session.add(OutboxMessage(kind="invoice_receipt", payload={"invoice_id": invoice.id}))


async def _invoice_payment_failed(session: AsyncSession, event: Event) -> None:
    """Mark an open invoice as past due. A later payment wins if it came in first."""
    data = InvoiceData.model_validate(event.data)
    invoice = await _get_invoice(session, data.invoice)
    if invoice.status != "open":
        return
    invoice.status = "past_due"
    session.add(OutboxMessage(kind="payment_failed", payload={"invoice_id": invoice.id}))


async def _invoice_refunded(session: AsyncSession, event: Event) -> None:
    """Store the refunded total; an older, smaller total is ignored."""
    data = RefundData.model_validate(event.data)
    invoice = await _get_invoice(session, data.invoice)
    if data.amount_refunded > invoice.amount_cents:
        logger.error("refund of invoice %s is larger than its amount", invoice.id)
    invoice.refunded_cents = max(invoice.refunded_cents, data.amount_refunded)


async def _subscription_changed(session: AsyncSession, event: Event) -> None:
    """Apply plan and status unless a newer version was applied before."""
    data = SubscriptionData.model_validate(event.data)
    result = await session.execute(
        update(Account)
        .where(
            Account.subscription_ref == data.subscription,
            Account.subscription_version < data.version,
        )
        .values(
            plan=data.plan,
            subscription_status=data.status,
            subscription_version=data.version,
        )
    )
    if result.rowcount:
        return
    known = await session.scalar(
        select(Account.id).where(Account.subscription_ref == data.subscription)
    )
    if known is None:
        raise UnknownRecord(f"subscription {data.subscription}")
    logger.info("event %s is older than the stored subscription", event.id)


Handler = Callable[[AsyncSession, Event], Awaitable[None]]

HANDLERS: dict[str, Handler] = {
    "invoice.paid": _invoice_paid,
    "invoice.payment_failed": _invoice_payment_failed,
    "invoice.refunded": _invoice_refunded,
    "subscription.updated": _subscription_changed,
    "subscription.deleted": _subscription_changed,
}


async def _process_once(session: AsyncSession, event: Event, handler: Handler) -> bool:
    """Run the handler unless the event was processed before.

    A second delivery that arrives at the same time waits at the insert until
    the first transaction ends. It finds the row after a commit, and does the
    work itself after a rollback.
    """
    async with session.begin():
        inserted = await session.scalar(
            insert(WebhookEvent)
            .values(id=event.id, type=event.type)
            .on_conflict_do_nothing(index_elements=[WebhookEvent.id])
            .returning(WebhookEvent.id)
        )
        if inserted is None:
            return False
        await handler(session, event)
    return True


@router.post("/billing")
async def receive_billing_event(
    request: Request,
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> dict[str, str]:
    """Entry point for the provider. Any answer other than 2xx leads to a new delivery."""
    body = await _read_body(request)
    if not _signature_is_valid(request.headers.get(SIGNATURE_HEADER, ""), body, settings):
        logger.warning("billing webhook with an invalid signature")
        raise HTTPException(status_code=401, detail="Invalid signature")

    try:
        event = Event.model_validate_json(body)
    except ValidationError as exc:
        logger.error("billing webhook with an unexpected body: %s", exc.errors(include_input=False))
        raise HTTPException(status_code=400, detail="Unexpected body") from None

    handler = HANDLERS.get(event.type)
    if handler is None:
        # The provider adds event types over time; there is nothing to repeat.
        return {"status": "ignored"}

    try:
        processed = await _process_once(session, event, handler)
    except ValidationError as exc:
        logger.error("event %s has unexpected data: %s", event.id, exc.errors(include_input=False))
        raise HTTPException(status_code=400, detail="Unexpected data") from None
    except UnknownRecord as exc:
        logger.warning("event %s refers to unknown %s", event.id, exc)
        raise HTTPException(status_code=503, detail="Record not available yet") from exc
    return {"status": "processed" if processed else "duplicate"}
