"""Payout endpoints of the marketplace.

Sellers request and cancel payouts of their balance. The finance team reviews
the requests and exports a report. The requested amount is taken off the
balance right away and is given back when a payout is cancelled or rejected.
"""
import json
import logging
from decimal import ROUND_HALF_UP, Decimal
from functools import wraps

from django.contrib.auth.decorators import login_required, permission_required
from django.db import connection, transaction
from django.db.models import F
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.utils.dateparse import parse_date
from django.views.decorators.http import require_GET, require_POST

from payouts import tasks
from payouts.models import LedgerEntry, Payout, Recipient, Seller, Transfer

logger = logging.getLogger(__name__)

MIN_PAYOUT_CENTS = 1_000
MAX_PAYOUT_CENTS = 5_000_000
REPORT_LIMIT = 500


class PayoutError(Exception):
    """A request that breaks a payout rule; the text is shown to the user."""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def json_errors(view):
    """Turn PayoutError into a JSON response."""

    @wraps(view)
    def wrapper(request, *args, **kwargs):
        try:
            return view(request, *args, **kwargs)
        except PayoutError as exc:
            return JsonResponse({"error": str(exc)}, status=exc.status)

    return wrapper


def _payout_json(payout):
    return {
        "id": payout.pk,
        "amount_cents": payout.amount_cents,
        "fee_cents": payout.fee_cents,
        "net_cents": payout.net_cents,
        "status": payout.status,
        "created_at": payout.created_at.isoformat(),
    }


def _read_amount(request):
    """Read amount_cents from the JSON body; only whole cents in range are accepted."""
    try:
        amount = json.loads(request.body)["amount_cents"]
    except (ValueError, KeyError, TypeError):
        raise PayoutError("amount_cents is required")
    if isinstance(amount, bool) or not isinstance(amount, int):
        raise PayoutError("amount_cents must be an integer")
    if not MIN_PAYOUT_CENTS <= amount <= MAX_PAYOUT_CENTS:
        raise PayoutError("amount_cents is out of range")
    return amount


def _fee_cents(amount_cents, fee_percent):
    """Marketplace fee, rounded half up to a whole cent."""
    fee = Decimal(amount_cents) * fee_percent / Decimal(100)
    return int(fee.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _create_transfers(payout):
    """Divide the net amount between the seller's bank accounts."""
    recipients = list(Recipient.objects.filter(seller_id=payout.seller_id).order_by("pk"))
    if not recipients:
        raise PayoutError("Seller has no bank account", status=409)
    transfers = []
    for recipient in recipients:
        share = payout.net_cents * recipient.percent // 100
        transfers.append(Transfer(payout=payout, recipient=recipient, amount_cents=share))
    Transfer.objects.bulk_create(transfers)
    return transfers


def _give_back(payout, kind):
    """Return the reserved amount to the seller and note it in the ledger."""
    Seller.objects.filter(pk=payout.seller_id).update(
        balance_cents=F("balance_cents") + payout.amount_cents
    )
    LedgerEntry.objects.create(
        seller_id=payout.seller_id, payout=payout, kind=kind, amount_cents=payout.amount_cents
    )


@require_GET
@login_required
def balance(request):
    """Current balance and the latest payouts of the signed-in seller."""
    account = get_object_or_404(Seller, owner=request.user)
    latest = account.payouts.order_by("-created_at", "-pk")[:20]
    return JsonResponse(
        {
            "balance_cents": account.balance_cents,
            "payouts_enabled": account.payouts_enabled,
            "payouts": [_payout_json(payout) for payout in latest],
        }
    )


@require_GET
@login_required
def payout_detail(request, payout_id):
    """One payout with its bank transfers, for the seller who owns it."""
    payout = get_object_or_404(Payout, pk=payout_id, seller__owner=request.user)
    data = _payout_json(payout)
    data["transfers"] = list(
        payout.transfers.order_by("pk").values("recipient__account_ref", "amount_cents")
    )
    return JsonResponse(data)


@require_POST
@login_required
@json_errors
@transaction.atomic
def request_payout(request):
    """Reserve part of the balance and create a payout for review."""
    amount = _read_amount(request)
    seller = get_object_or_404(Seller, owner=request.user)
    if not seller.payouts_enabled:
        raise PayoutError("Payouts are disabled for this account", status=403)
    if seller.balance_cents < amount:
        raise PayoutError("Balance is too low", status=409)

    seller.balance_cents -= amount
    seller.save(update_fields=["balance_cents"])
    payout = Payout.objects.create(
        seller=seller, amount_cents=amount, fee_cents=_fee_cents(amount, seller.fee_percent)
    )
    LedgerEntry.objects.create(
        seller=seller, payout=payout, kind="payout_reserved", amount_cents=-amount
    )
    logger.info("payout %s requested by seller %s", payout.pk, seller.pk)
    return JsonResponse(_payout_json(payout), status=201)


@require_POST
@login_required
@json_errors
def cancel_payout(request, payout_id):
    """Withdraw a payout that finance has not reviewed yet."""
    payout = get_object_or_404(Payout, pk=payout_id, seller__owner=request.user)
    # The filter on the status makes sure that only one request can win.
    changed = Payout.objects.filter(pk=payout.pk, status=Payout.Status.PENDING).update(
        status=Payout.Status.CANCELLED
    )
    if not changed:
        raise PayoutError("Payout can no longer be cancelled", status=409)
    _give_back(payout, kind="payout_cancelled")
    payout.refresh_from_db()
    logger.info("payout %s cancelled by its seller", payout.pk)
    return JsonResponse(_payout_json(payout))


@require_POST
@login_required
@json_errors
@transaction.atomic
def approve_payout(request, payout_id):
    """Release a payout: create the bank transfers and hand them to the worker."""
    payout = get_object_or_404(Payout.objects.select_for_update(), pk=payout_id)
    if payout.status != Payout.Status.PENDING:
        raise PayoutError("Payout was already reviewed", status=409)
    transfers = _create_transfers(payout)
    payout.status = Payout.Status.APPROVED
    payout.reviewed_by = request.user
    payout.save(update_fields=["status", "reviewed_by"])
    transaction.on_commit(lambda: tasks.send_transfers(payout.pk))
    logger.info("payout %s approved by %s", payout.pk, request.user.pk)
    return JsonResponse({**_payout_json(payout), "transfers": len(transfers)})


@require_POST
@permission_required("payouts.review_payout", raise_exception=True)
@json_errors
@transaction.atomic
def reject_payout(request, payout_id):
    """Turn a payout down and give the money back to the seller."""
    payout = get_object_or_404(Payout.objects.select_for_update(), pk=payout_id)
    if payout.status != Payout.Status.PENDING:
        raise PayoutError("Payout was already reviewed", status=409)
    payout.status = Payout.Status.REJECTED
    payout.reviewed_by = request.user
    payout.save(update_fields=["status", "reviewed_by"])
    _give_back(payout, kind="payout_rejected")
    logger.info("payout %s rejected by %s", payout.pk, request.user.pk)
    return JsonResponse(_payout_json(payout))


@require_GET
@permission_required("payouts.review_payout", raise_exception=True)
@json_errors
def payout_report(request):
    """Totals per seller for a period (`to` is exclusive), used by the finance dashboard."""
    try:
        start = parse_date(request.GET.get("from", ""))
        end = parse_date(request.GET.get("to", ""))
    except ValueError:
        start = end = None
    if start is None or end is None:
        raise PayoutError("from and to must be dates (YYYY-MM-DD)")
    sort = request.GET.get("sort", "total_cents DESC")

    query = f"""
        SELECT s.id, s.name, COUNT(p.id) AS payouts, SUM(p.amount_cents) AS total_cents
        FROM payouts_payout p
        JOIN payouts_seller s ON s.id = p.seller_id
        WHERE p.status = %s AND p.created_at >= %s AND p.created_at < %s
        GROUP BY s.id, s.name
        ORDER BY {sort}
        LIMIT {REPORT_LIMIT}
    """
    with connection.cursor() as cursor:
        cursor.execute(query, [Payout.Status.APPROVED.value, start, end])
        columns = [column[0] for column in cursor.description]
        rows = [dict(zip(columns, row)) for row in cursor.fetchall()]
    return JsonResponse({"from": start.isoformat(), "to": end.isoformat(), "sellers": rows})
