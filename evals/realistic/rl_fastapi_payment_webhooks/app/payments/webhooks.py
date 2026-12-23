"""Receives the events of the payment provider and books them on customer accounts."""
from __future__ import annotations

import hashlib
import hmac
import logging
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Query, Request, status
from pydantic import BaseModel, ValidationError
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.config import settings
from app.db import get_session
from app.models import Account, Dispute, Payment, WebhookEvent
from app.notifications import notify_finance, send_receipt
from app.payments import ledger
from app.payments.provider import ProviderEvent, from_minor
from app.security import require_finance_team

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/payments", tags=["payments"])

SIGNATURE_TOLERANCE = 300  # seconds
MAX_BODY = 256 * 1024
Database = Annotated[Session, Depends(get_session)]


class EventOut(BaseModel):
    id: str
    type: str
    received_at: datetime
    error: str | None


class Totals(BaseModel):
    currency: str
    payments: int
    amount: Decimal


# ---------------- signature ----------------


def parse_signature(header: str) -> tuple[int, str]:
    """`t=1767225600,v1=5257a869...` -> (1767225600, "5257a869...")"""
    parts = dict(item.split("=", 1) for item in header.split(",") if "=" in item)
    try:
        return int(parts["t"]), parts["v1"]
    except (KeyError, ValueError) as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "malformed signature") from exc


def verify_signature(body: bytes, header: str, secret: str, now: float | None = None) -> None:
    timestamp, received = parse_signature(header)
    if abs((time.time() if now is None else now) - timestamp) > SIGNATURE_TOLERANCE:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "signature too old")
    signed = f"{timestamp}.".encode() + body
    expected = hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()
    if expected != received:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "wrong signature")


# ---------------- one function per event type ----------------


def on_payment_succeeded(session: Session, event: ProviderEvent, background: BackgroundTasks) -> None:
    data = event.data
    payment = Payment(
        provider_id=data.id,
        account_reference=data.account_reference,
        amount=from_minor(data.amount, data.currency),
        currency=data.currency,
        status="succeeded",
        created_at=datetime.fromtimestamp(event.created, UTC),
    )
    session.add(payment)
    ledger.credit(session, data.account_reference, Decimal(data.amount), source=f"payment:{data.id}")
    background.add_task(send_receipt, data.account_reference, data.id)


def on_payment_failed(session: Session, event: ProviderEvent, background: BackgroundTasks) -> None:
    data = event.data
    logger.info("payment %s failed: %s", data.id, data.failure_code)
    session.add(
        Payment(
            provider_id=data.id,
            account_reference=data.account_reference,
            amount=from_minor(data.amount, data.currency),
            currency=data.currency,
            status="failed",
            created_at=datetime.fromtimestamp(event.created, UTC),
        )
    )


def on_refund_created(session: Session, event: ProviderEvent, background: BackgroundTasks) -> None:
    data = event.data
    amount = from_minor(data.amount, data.currency)
    ledger.debit(session, data.account_reference, amount, source=f"refund:{data.id}")


def on_dispute_opened(session: Session, event: ProviderEvent, background: BackgroundTasks) -> None:
    """The bank has taken the money back. It is booked again if we win the dispute."""
    data = event.data
    amount = from_minor(data.amount, data.currency)
    session.add(
        Dispute(
            provider_id=data.id,
            charge_id=data.charge_id,
            account_reference=data.account_reference,
            amount=amount,
            currency=data.currency,
            respond_by=datetime.fromtimestamp(event.created, UTC) + timedelta(days=7),
        )
    )
    ledger.debit(session, data.account_reference, amount, source=f"dispute:{data.id}")
    background.add_task(notify_finance, f"New dispute {data.id}: {amount} {data.currency}")


def on_dispute_won(session: Session, event: ProviderEvent, background: BackgroundTasks) -> None:
    data = event.data
    amount = from_minor(data.amount, data.currency)
    ledger.credit(session, data.account_reference, amount, source=f"dispute-won:{data.id}")


HANDLERS: dict[str, Callable[[Session, ProviderEvent, BackgroundTasks], None]] = {
    "payment.succeeded": on_payment_succeeded,
    "payment.failed": on_payment_failed,
    "refund.created": on_refund_created,
    "dispute.opened": on_dispute_opened,
    "dispute.won": on_dispute_won,
}


# ---------------- endpoints ----------------


def process(session: Session, event: ProviderEvent, background: BackgroundTasks) -> bool:
    """Book one event. Returns False for types this service does not need."""
    handler = HANDLERS.get(event.type)
    if handler is None:
        return False
    session.add(WebhookEvent(provider_event_id=event.id, type=event.type, payload=event.model_dump(mode="json")))
    handler(session, event, background)
    session.commit()
    return True


@router.post("/webhook")
async def receive(
    request: Request,
    background: BackgroundTasks,
    session: Database,
    provider_signature: Annotated[str, Header()],
) -> dict[str, bool]:
    """The provider repeats a delivery for three days until it gets a 2xx answer."""
    body = await request.body()
    if len(body) > MAX_BODY:
        raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "event too large")
    verify_signature(body, provider_signature, settings.webhook_secret)
    try:
        event = ProviderEvent.model_validate_json(body)
    except ValidationError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "unknown event format") from exc

    try:
        handled = await run_in_threadpool(process, session, event, background)
    except Exception:
        await run_in_threadpool(session.rollback)
        background.tasks.clear()
        logger.exception("event %s (%s) could not be booked", event.id, event.type)
        return {"handled": False}
    return {"handled": handled}


@router.get("/events", response_model=list[EventOut], dependencies=[Depends(require_finance_team)])
def recent_events(session: Database, limit: Annotated[int, Query(ge=1, le=200)] = 50) -> list[EventOut]:
    rows = session.scalars(select(WebhookEvent).order_by(WebhookEvent.received_at.desc()).limit(limit)).all()
    return [EventOut(id=r.provider_event_id, type=r.type, received_at=r.received_at, error=r.error) for r in rows]


@router.get("/totals", response_model=list[Totals], dependencies=[Depends(require_finance_team)])
def totals(session: Database, days: Annotated[int, Query(ge=1, le=366)] = 30) -> list[Totals]:
    since = datetime.now(UTC) - timedelta(days=days)
    rows = session.execute(
        select(Payment.currency, func.count(Payment.id), func.sum(Payment.amount))
        .where(Payment.status == "succeeded", Payment.created_at >= since)
        .group_by(Payment.currency)
        .order_by(Payment.currency)
    ).all()
    return [Totals(currency=currency, payments=count, amount=amount) for currency, count, amount in rows]


@router.get("/accounts/{reference}/balance", dependencies=[Depends(require_finance_team)])
def balance(reference: str, session: Database) -> dict[str, str]:
    account = session.scalar(select(Account).where(Account.reference == reference))
    if account is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "unknown account")
    return {"reference": account.reference, "balance": str(account.balance), "currency": account.currency}
