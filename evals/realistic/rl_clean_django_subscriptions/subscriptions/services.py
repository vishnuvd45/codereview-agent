"""Subscriptions: plan changes, renewals and dunning. Views and commands call these functions; nothing else changes a plan."""
from __future__ import annotations

import calendar
import logging
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

from django.conf import settings
from django.db import connection, transaction
from django.db.models import Count, F, OuterRef, Q, Subquery, Sum
from django.utils import timezone
from django.utils.html import format_html

from subscriptions.models import Charge, Plan, Subscription
from subscriptions.provider import CardDeclined, ProviderDown, provider

logger = logging.getLogger(__name__)

CENT = Decimal("0.01")
GRACE_DAYS = 14
RETRY_AFTER_DAYS = (1, 3, 7)
RENEWAL_BATCH = 200


class SubscriptionError(Exception):
    """Has a message for the customer."""


@dataclass(frozen=True)
class PlanChange:
    subscription: Subscription
    credit: Decimal
    charge: Decimal


def add_months(day: date, months: int, anchor: int) -> date:
    """The same day `months` later; the last day of the month when that day does not exist.

    `anchor` is the day of the month the subscription started on, so 31 January is followed by 28 February and 31 March.
    """
    index = day.year * 12 + (day.month - 1) + months
    year, month = divmod(index, 12)
    month += 1
    return date(year, month, min(anchor, calendar.monthrange(year, month)[1]))


def _money(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def unused_share(subscription: Subscription, today: date) -> Decimal:
    """The part of the paid period that is still ahead, between 0 and 1."""
    total = (subscription.period_end - subscription.period_start).days
    if total <= 0:
        return Decimal("0")
    left = (subscription.period_end - today).days
    return Decimal(min(max(left, 0), total)) / Decimal(total)


def start(user, plan: Plan, payment_method: str) -> Subscription:
    """Begin a subscription. The first period is charged at once."""
    if not plan.active:
        raise SubscriptionError("This plan is no longer offered.")
    today = timezone.localdate()
    with transaction.atomic():
        user_row = type(user).objects.select_for_update().get(pk=user.pk)
        if Subscription.objects.filter(user=user_row, status__in=Subscription.RUNNING).exists():
            raise SubscriptionError("You already have a subscription.")
        subscription = Subscription.objects.create(
            user=user_row,
            plan=plan,
            payment_method=payment_method,
            status=Subscription.Status.INCOMPLETE,
            anchor_day=today.day,
            period_start=today,
            period_end=add_months(today, plan.months, today.day),
        )
        charge = Charge.objects.create(subscription=subscription, amount=plan.price, period_start=today, kind=Charge.Kind.FIRST)
    status = collect(charge)
    if status == Charge.Status.DECLINED:
        raise SubscriptionError("The card was declined. You have not been charged.")
    if status == Charge.Status.PENDING:
        raise SubscriptionError("The payment is still being checked. Your subscription starts as soon as it has gone through.")
    subscription.refresh_from_db()
    return subscription


def change_plan(subscription_id: int, user, new_plan: Plan) -> PlanChange:
    """Switch the plan now. The unused part of the old plan is taken off the price of the new one."""
    today = timezone.localdate()
    with transaction.atomic():
        subscription = (
            Subscription.objects.select_for_update(of=("self",))
            .select_related("plan")
            .filter(pk=subscription_id, user=user, status=Subscription.Status.ACTIVE)
            .first()
        )
        if subscription is None:
            raise SubscriptionError("There is no active subscription.")
        if not new_plan.active or new_plan.pk == subscription.plan_id:
            raise SubscriptionError("Please choose another plan.")
        if subscription.charges.exclude(status=Charge.Status.PAID).exists():
            raise SubscriptionError("Please pay the open amount first.")
        share = unused_share(subscription, today)
        credit = _money(subscription.plan.price * share)
        amount = max(new_plan.price - credit - subscription.credit, Decimal("0"))
        left_over = max(credit + subscription.credit - new_plan.price, Decimal("0"))
        subscription.plan = new_plan
        subscription.credit = left_over
        subscription.anchor_day = today.day
        subscription.period_start = today
        subscription.period_end = add_months(today, new_plan.months, today.day)
        subscription.save(update_fields=["plan", "credit", "anchor_day", "period_start", "period_end"])
        if amount > 0:
            charge = Charge.objects.create(
                subscription=subscription, amount=amount, period_start=today, kind=Charge.Kind.PLAN_CHANGE
            )
            transaction.on_commit(lambda: collect(charge))
    return PlanChange(subscription=subscription, credit=credit, charge=amount)


def cancel(subscription_id: int, user) -> date:
    """Stop at the end of the paid period. Returns the last day."""
    changed = Subscription.objects.filter(
        pk=subscription_id, user=user, status__in=Subscription.RUNNING, cancel_at_period_end=False
    ).update(cancel_at_period_end=True)
    if not changed:
        raise SubscriptionError("There is no subscription that could be cancelled.")
    return Subscription.objects.values_list("period_end", flat=True).get(pk=subscription_id)


def collect(charge: Charge) -> str:
    """Take the money for one charge and return its new status. Safe to repeat: the provider never charges a key twice."""
    if charge.status == Charge.Status.PAID:
        return Charge.Status.PAID
    first = Subscription.objects.filter(pk=charge.subscription_id, status=Subscription.Status.INCOMPLETE)
    try:
        reference = provider.charge(
            amount=charge.amount,
            currency=settings.BILLING_CURRENCY,
            payment_method=charge.subscription.payment_method,
            idempotency_key=f"charge-{charge.pk}-{charge.attempts}",
        )
    except CardDeclined as exc:
        Charge.objects.filter(pk=charge.pk).update(
            status=Charge.Status.DECLINED, attempts=F("attempts") + 1, last_error=str(exc)[:200], tried_at=timezone.now()
        )
        first.update(status=Subscription.Status.FAILED)
        return Charge.Status.DECLINED
    except ProviderDown:
        logger.warning("charge %s: the payment provider does not answer, the next run tries again", charge.pk)
        return Charge.Status.PENDING
    Charge.objects.filter(pk=charge.pk).update(status=Charge.Status.PAID, reference=reference, tried_at=timezone.now())
    first.update(status=Subscription.Status.ACTIVE)
    return Charge.Status.PAID


def _due(today: date) -> Iterator[int]:
    """Ids of subscriptions whose period is over, in batches, so a long run does not keep one query open."""
    last = 0
    while True:
        ids = list(
            Subscription.objects.filter(status=Subscription.Status.ACTIVE, period_end__lte=today, pk__gt=last)
            .order_by("pk")
            .values_list("pk", flat=True)[:RENEWAL_BATCH]
        )
        if not ids:
            return
        yield from ids
        last = ids[-1]


def renew_due(today: date | None = None) -> dict[str, int]:
    """Nightly job: start the next period of every subscription that has run out."""
    today = today or timezone.localdate()
    result = {"renewed": 0, "ended": 0, "declined": 0}
    for pk in _due(today):
        charge = None
        with transaction.atomic():
            subscription = (
                Subscription.objects.select_for_update(skip_locked=True, of=("self",))
                .select_related("plan")
                .filter(pk=pk, status=Subscription.Status.ACTIVE, period_end__lte=today)
                .first()
            )
            if subscription is None:
                continue
            if subscription.cancel_at_period_end:
                subscription.status = Subscription.Status.CANCELLED
                subscription.save(update_fields=["status"])
                result["ended"] += 1
                continue
            amount = max(subscription.plan.price - subscription.credit, Decimal("0"))
            subscription.credit = max(subscription.credit - subscription.plan.price, Decimal("0"))
            subscription.period_start = subscription.period_end
            subscription.period_end = add_months(subscription.period_start, subscription.plan.months, subscription.anchor_day)
            subscription.save(update_fields=["credit", "period_start", "period_end"])
            if amount > 0:
                charge = Charge.objects.create(
                    subscription=subscription, amount=amount, period_start=subscription.period_start, kind=Charge.Kind.RENEWAL
                )
        if charge is not None and collect(charge) == Charge.Status.DECLINED:
            result["declined"] += 1
        else:
            result["renewed"] += 1
    return result


def retry_unpaid(today: date | None = None) -> int:
    """Finish charges the provider did not answer, and try declined cards again after 1, 3 and 7 days.

    Returns how many charges were paid.
    """
    today = today or timezone.localdate()
    pending = Charge.objects.filter(status=Charge.Status.PENDING, created_at__lt=timezone.now() - timedelta(minutes=15))
    paid = sum(collect(charge) == Charge.Status.PAID for charge in pending.select_related("subscription"))
    for number, days in enumerate(RETRY_AFTER_DAYS, start=1):
        charges = Charge.objects.filter(
            status=Charge.Status.DECLINED,
            attempts=number,
            tried_at__date__lte=today - timedelta(days=days),
            subscription__status=Subscription.Status.ACTIVE,
        ).select_related("subscription")
        paid += sum(collect(charge) == Charge.Status.PAID for charge in charges)
    return paid


def suspend_unpaid(today: date | None = None) -> int:
    """Suspend subscriptions that have not been paid for two weeks after the period began."""
    today = today or timezone.localdate()
    unpaid = Charge.objects.filter(
        status=Charge.Status.DECLINED, period_start__lte=today - timedelta(days=GRACE_DAYS)
    ).values("subscription_id")
    return Subscription.objects.filter(status=Subscription.Status.ACTIVE, pk__in=unpaid).update(
        status=Subscription.Status.SUSPENDED
    )


def plan_overview():
    """Plans with the number of running subscriptions and the money of the last 30 days, for the admin page."""
    since = timezone.now() - timedelta(days=30)
    revenue = (
        Charge.objects.filter(subscription__plan=OuterRef("pk"), status=Charge.Status.PAID, tried_at__gte=since)
        .order_by()
        .values("subscription__plan")
        .annotate(total=Sum("amount"))
        .values("total")
    )
    running = Count("subscriptions", filter=Q(subscriptions__status__in=Subscription.RUNNING))
    return Plan.objects.annotate(running=running, revenue=Subquery(revenue)).order_by("-running", "name")


def churn(year: int) -> list[tuple[int, int]]:
    """(month, cancelled subscriptions) of one year. Uses an index on the expression, which the ORM query did not."""
    with connection.cursor() as cursor:
        cursor.execute(
            f"""
            SELECT EXTRACT(MONTH FROM period_end)::int AS month, COUNT(*)
            FROM {connection.ops.quote_name(Subscription._meta.db_table)}
            WHERE status = %s AND period_end >= %s AND period_end < %s
            GROUP BY month ORDER BY month
            """,
            [Subscription.Status.CANCELLED.value, date(year, 1, 1), date(year + 1, 1, 1)],
        )
        return cursor.fetchall()


def badge(subscription: Subscription) -> str:
    """Status label for the admin list."""
    return format_html(
        '<span class="badge badge-{}">{} ({})</span>',
        subscription.status,
        subscription.plan.name,
        subscription.get_status_display(),
    )
