"""Appointment endpoints: free slots, booking, moving, cancelling, receipts.

A booking is written as `pending` first, then paid, then `confirmed`. Pending rows
hold the slot. If the process dies in between, jobs/reconcile_payments.py asks the
processor what happened and confirms or releases the row within fifteen minutes.
"""
import logging
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import AwareDatetime, BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import payments
from app.deps import get_current_customer, get_db
from app.models import Appointment, Customer, Practitioner, Service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/appointments", tags=["appointments"])

SLOT_STEP = timedelta(minutes=15)
MAX_ADVANCE = timedelta(days=180)
RESCHEDULE_NOTICE = timedelta(hours=24)

# Customers get everything back with a day of notice, half of it after that.
FULL_REFUND_NOTICE_HOURS = 24
LATE_REFUND_PERCENT = 50

ACTIVE_STATUSES = ("pending", "confirmed")


class BookingRequest(BaseModel):
    service_id: int
    starts_at: AwareDatetime


class RescheduleRequest(BaseModel):
    starts_at: AwareDatetime


class AppointmentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    service_id: int
    practitioner_id: int
    starts_at: datetime
    ends_at: datetime
    status: str
    price_cents: int
    refunded_cents: int


class SlotOut(BaseModel):
    starts_at: datetime
    ends_at: datetime


class ReceiptOut(BaseModel):
    appointment_id: int
    customer_name: str
    customer_email: str
    service_title: str
    starts_at: datetime
    paid_cents: int
    refunded_cents: int
    payment_reference: str


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _get_active_service(db: Session, service_id: int) -> Service:
    service = db.get(Service, service_id)
    if service is None or not service.active:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Service not found")
    return service


def _load_owned(
    db: Session, appointment_id: int, customer: Customer, for_update: bool = False
) -> Appointment:
    """Load an appointment of the signed-in customer, or answer 404."""
    query = select(Appointment).where(
        Appointment.id == appointment_id,
        Appointment.customer_id == customer.id,
    )
    if for_update:
        query = query.with_for_update()
    appointment = db.scalars(query).one_or_none()
    if appointment is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Appointment not found")
    return appointment


def _lock_calendar(db: Session, practitioner_id: int) -> None:
    """Serialize writes to one calendar until the transaction ends."""
    db.execute(
        select(Practitioner.id).where(Practitioner.id == practitioner_id).with_for_update()
    )


def _has_conflict(
    db: Session,
    practitioner_id: int,
    start: datetime,
    end: datetime,
    ignore_id: int | None = None,
) -> bool:
    """Tell whether the practitioner is already taken between start and end."""
    query = select(Appointment.id).where(
        Appointment.practitioner_id == practitioner_id,
        Appointment.status.in_(ACTIVE_STATUSES),
        Appointment.starts_at >= start,
        Appointment.starts_at < end,
    )
    if ignore_id is not None:
        query = query.where(Appointment.id != ignore_id)
    return db.scalars(query.limit(1)).first() is not None


def _check_bookable(practitioner: Practitioner, start: datetime, end: datetime) -> None:
    """Reject times in the past, too far ahead, or outside opening hours."""
    now = _utcnow()
    if start <= now:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Start time is in the past")
    if start - now > MAX_ADVANCE:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Start time is too far ahead")

    # Opening hours are wall-clock times at the practice.
    zone = ZoneInfo(practitioner.timezone)
    local_start = start.astimezone(zone)
    local_end = end.astimezone(zone)
    same_day = local_start.date() == local_end.date()
    if (
        not same_day
        or local_start.time() < practitioner.opens_at
        or local_end.time() > practitioner.closes_at
    ):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Outside opening hours")


@router.get("/slots", response_model=list[SlotOut])
def list_free_slots(
    service_id: int,
    day: date,
    db: Session = Depends(get_db),
) -> list[SlotOut]:
    """Return the free start times for a service on one calendar day. Public."""
    service = _get_active_service(db, service_id)
    practitioner = service.practitioner
    zone = ZoneInfo(practitioner.timezone)
    opening = datetime.combine(day, practitioner.opens_at, zone).astimezone(timezone.utc)
    closing = datetime.combine(day, practitioner.closes_at, zone).astimezone(timezone.utc)

    busy = db.execute(
        select(Appointment.starts_at, Appointment.ends_at).where(
            Appointment.practitioner_id == practitioner.id,
            Appointment.status.in_(ACTIVE_STATUSES),
            Appointment.starts_at < closing,
            Appointment.ends_at > opening,
        )
    ).all()

    duration = timedelta(minutes=service.duration_minutes)
    now = _utcnow()
    slots = []
    start = opening
    while start + duration <= closing:
        end = start + duration
        taken = any(b.starts_at < end and b.ends_at > start for b in busy)
        if start > now and not taken:
            slots.append(SlotOut(starts_at=start, ends_at=end))
        start += SLOT_STEP
    return slots


@router.post("", response_model=AppointmentOut, status_code=status.HTTP_201_CREATED)
def book_appointment(
    payload: BookingRequest,
    db: Session = Depends(get_db),
    customer: Customer = Depends(get_current_customer),
) -> Appointment:
    """Reserve the slot, charge the stored card and confirm the booking."""
    service = _get_active_service(db, payload.service_id)
    start = payload.starts_at.astimezone(timezone.utc)
    end = start + timedelta(minutes=service.duration_minutes)
    _check_bookable(service.practitioner, start, end)

    _lock_calendar(db, service.practitioner_id)
    if _has_conflict(db, service.practitioner_id, start, end):
        raise HTTPException(status.HTTP_409_CONFLICT, "This time is no longer available")

    appointment = Appointment(
        customer_id=customer.id,
        practitioner_id=service.practitioner_id,
        service_id=service.id,
        starts_at=start,
        ends_at=end,
        status="pending",
        price_cents=service.price_cents,
        refunded_cents=0,
    )
    db.add(appointment)
    # Commit before talking to the processor so the calendar lock is not held meanwhile.
    db.commit()

    try:
        payment_id = payments.charge(
            token=customer.payment_token,
            amount_cents=appointment.price_cents,
            idempotency_key=f"booking-{customer.id}-{service.id}",
        )
    except payments.PaymentDeclined as exc:
        appointment.status = "cancelled"
        db.commit()
        raise HTTPException(status.HTTP_402_PAYMENT_REQUIRED, "Card was declined") from exc
    except payments.PaymentGatewayError as exc:
        # The outcome is unknown, so the row stays pending for the reconcile job.
        logger.exception("Charge for appointment %s has no result", appointment.id)
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "Payment is being checked") from exc

    appointment.payment_id = payment_id
    appointment.status = "confirmed"
    db.commit()
    return appointment


@router.get("", response_model=list[AppointmentOut])
def list_my_appointments(
    page: int = Query(1, ge=1),
    per_page: int = Query(20, ge=1, le=100),
    db: Session = Depends(get_db),
    customer: Customer = Depends(get_current_customer),
) -> list[Appointment]:
    """List the customer's appointments, newest first."""
    query = (
        select(Appointment)
        .where(Appointment.customer_id == customer.id)
        .order_by(Appointment.starts_at.desc(), Appointment.id.desc())
        .offset((page - 1) * per_page)
        .limit(per_page)
    )
    return list(db.scalars(query))


@router.post("/{appointment_id}/reschedule", response_model=AppointmentOut)
def reschedule_appointment(
    appointment_id: int,
    payload: RescheduleRequest,
    db: Session = Depends(get_db),
    customer: Customer = Depends(get_current_customer),
) -> Appointment:
    """Move a confirmed appointment. The price stays as it was paid."""
    appointment = _load_owned(db, appointment_id, customer, for_update=True)
    if appointment.status != "confirmed":
        raise HTTPException(status.HTTP_409_CONFLICT, "Only confirmed appointments can move")
    if appointment.starts_at - _utcnow() < RESCHEDULE_NOTICE:
        raise HTTPException(status.HTTP_409_CONFLICT, "Too late to move this appointment")

    start = payload.starts_at.astimezone(timezone.utc)
    end = start + (appointment.ends_at - appointment.starts_at)
    _check_bookable(appointment.service.practitioner, start, end)

    _lock_calendar(db, appointment.practitioner_id)
    if _has_conflict(db, appointment.practitioner_id, start, end, ignore_id=appointment.id):
        raise HTTPException(status.HTTP_409_CONFLICT, "This time is no longer available")

    appointment.starts_at = start
    appointment.ends_at = end
    db.commit()
    return appointment


def _refund_amount(appointment: Appointment, now: datetime) -> int:
    """Apply the cancellation policy to the price that was paid."""
    notice_hours = (appointment.starts_at - now).seconds / 3600
    if notice_hours >= FULL_REFUND_NOTICE_HOURS:
        return appointment.price_cents
    return appointment.price_cents * LATE_REFUND_PERCENT // 100


@router.post("/{appointment_id}/cancel", response_model=AppointmentOut)
def cancel_appointment(
    appointment_id: int,
    db: Session = Depends(get_db),
    customer: Customer = Depends(get_current_customer),
) -> Appointment:
    """Cancel a confirmed appointment and send the refund."""
    appointment = _load_owned(db, appointment_id, customer, for_update=True)
    now = _utcnow()
    if appointment.status != "confirmed" or appointment.starts_at <= now:
        raise HTTPException(status.HTTP_409_CONFLICT, "This appointment cannot be cancelled")

    amount = _refund_amount(appointment, now)
    if amount > 0:
        # The key makes a retry after a failed commit return the same refund.
        try:
            payments.refund(
                payment_id=appointment.payment_id,
                amount_cents=amount,
                idempotency_key=f"refund-{appointment.id}",
            )
        except (payments.PaymentDeclined, payments.PaymentGatewayError) as exc:
            logger.exception("Refund for appointment %s failed", appointment.id)
            raise HTTPException(status.HTTP_502_BAD_GATEWAY, "Refund failed, try again") from exc

    appointment.status = "cancelled"
    appointment.refunded_cents = amount
    db.commit()
    return appointment


@router.get("/{appointment_id}/receipt", response_model=ReceiptOut)
def get_receipt(
    appointment_id: int,
    db: Session = Depends(get_db),
    customer: Customer = Depends(get_current_customer),
) -> ReceiptOut:
    """Return the data for the printable receipt of a paid appointment."""
    appointment = db.get(Appointment, appointment_id)
    if appointment is None or appointment.payment_id is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Receipt not found")
    return ReceiptOut(
        appointment_id=appointment.id,
        customer_name=appointment.customer.full_name,
        customer_email=appointment.customer.email,
        service_title=appointment.service.title,
        starts_at=appointment.starts_at,
        paid_cents=appointment.price_cents,
        refunded_cents=appointment.refunded_cents,
        payment_reference=appointment.payment_id,
    )
