"""Customer and back-office views for orders."""
import csv
import logging
from datetime import timedelta
from decimal import Decimal

from django.contrib import messages
from django.contrib.admin.views.decorators import staff_member_required
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import connection, transaction
from django.db.models import Count, F, Q, Sum
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from shop.orders.forms import AddressForm, CheckoutForm
from shop.orders.models import Coupon, Order, OrderEvent, OrderLine, Product
from shop.payments import gateway
from shop.payments.exceptions import PaymentDeclined, PaymentUnavailable

logger = logging.getLogger(__name__)

PAGE_SIZE = 25
CANCEL_WINDOW = timedelta(minutes=30)
EXPORT_LIMIT = 10_000


def _open_cart(user):
    """The order a customer is still filling, created on first use."""
    order, _ = Order.objects.get_or_create(
        customer=user,
        status=Order.Status.CART,
        defaults={"currency": user.profile.currency},
    )
    return order


def _log_event(order, actor, kind, note=""):
    OrderEvent.objects.create(order=order, actor=actor, kind=kind, note=note[:500])


@login_required
@require_GET
def order_list(request):
    """The customer's own orders, newest first."""
    orders = (
        Order.objects.filter(customer=request.user)
        .exclude(status=Order.Status.CART)
        .annotate(line_count=Count("lines"))
        .order_by("-placed_at", "-id")
    )
    status = request.GET.get("status")
    if status in Order.Status.values:
        orders = orders.filter(status=status)
    page = Paginator(orders, PAGE_SIZE).get_page(request.GET.get("page"))
    return render(request, "orders/list.html", {"page": page, "status": status})


@login_required
@require_GET
def order_detail(request, order_id):
    order = get_object_or_404(
        Order.objects.select_related("shipping_address", "coupon").prefetch_related("lines__product"),
        pk=order_id,
    )
    can_cancel = (
        order.status == Order.Status.PAID
        and order.placed_at is not None
        and timezone.now() - order.placed_at < CANCEL_WINDOW
    )
    context = {
        "order": order,
        "lines": order.lines.all(),
        "events": order.events.order_by("-created_at")[:20],
        "can_cancel": can_cancel,
    }
    return render(request, "orders/detail.html", context)


@login_required
@require_POST
def add_to_cart(request, product_id):
    product = get_object_or_404(Product, pk=product_id, is_active=True)
    try:
        quantity = int(request.POST.get("quantity", "1"))
    except ValueError:
        return JsonResponse({"error": "quantity must be a number"}, status=400)
    if not 1 <= quantity <= 99:
        return JsonResponse({"error": "quantity must be between 1 and 99"}, status=400)

    with transaction.atomic():
        order = _open_cart(request.user)
        line, created = OrderLine.objects.select_for_update().get_or_create(
            order=order,
            product=product,
            defaults={"quantity": quantity, "unit_price": product.price},
        )
        if not created:
            line.quantity = min(line.quantity + quantity, 99)
            line.unit_price = product.price
            line.save(update_fields=["quantity", "unit_price"])
        order.recalculate()
    return JsonResponse({"items": order.lines.count(), "total": str(order.total)})


@login_required
@require_POST
def remove_line(request, line_id):
    line = get_object_or_404(
        OrderLine,
        pk=line_id,
        order__customer=request.user,
        order__status=Order.Status.CART,
    )
    order = line.order
    with transaction.atomic():
        line.delete()
        order.recalculate()
    return redirect("orders:cart")


@login_required
@require_POST
def apply_coupon(request):
    """Attach a coupon to the open cart. Coupons have a limited number of uses."""
    code = request.POST.get("code", "").strip().upper()
    if not code:
        messages.error(request, "Enter a coupon code.")
        return redirect("orders:cart")

    order = _open_cart(request.user)
    if order.coupon_id is not None:
        messages.error(request, "This cart already has a coupon.")
        return redirect("orders:cart")

    coupon = Coupon.objects.filter(code=code, expires_at__gt=timezone.now()).first()
    if coupon is None:
        messages.error(request, "This code is not valid.")
        return redirect("orders:cart")
    if coupon.times_used >= coupon.max_uses:
        messages.error(request, "This code has been used up.")
        return redirect("orders:cart")

    coupon.times_used = coupon.times_used + 1
    coupon.save(update_fields=["times_used"])
    order.coupon = coupon
    order.save(update_fields=["coupon"])
    order.recalculate()
    messages.success(request, f"{coupon.percent_off}% discount applied.")
    return redirect("orders:cart")


@login_required
@require_http_methods(["GET", "POST"])
def checkout(request):
    order = _open_cart(request.user)
    if not order.lines.exists():
        messages.info(request, "Your cart is empty.")
        return redirect("orders:cart")

    form = CheckoutForm(request.POST or None, user=request.user)
    address_form = AddressForm(request.POST or None)
    if request.method == "GET" or not (form.is_valid() and address_form.is_valid()):
        return render(request, "orders/checkout.html", {"order": order, "form": form, "address_form": address_form})

    try:
        with transaction.atomic():
            order = Order.objects.select_for_update().get(pk=order.pk, status=Order.Status.CART)
            order.reserve_stock()
            address = address_form.save(commit=False)
            address.user = request.user
            address.save()
            order.shipping_address = address
            order.status = Order.Status.PENDING
            order.placed_at = timezone.now()
            order.save(update_fields=["shipping_address", "status", "placed_at"])
    except Order.DoesNotExist:
        messages.info(request, "This order was already placed.")
        return redirect("orders:list")
    except ValidationError as exc:
        messages.error(request, exc.messages[0])
        return redirect("orders:cart")

    try:
        charge = gateway.charge(
            amount=order.total,
            currency=order.currency,
            token=form.cleaned_data["payment_token"],
            idempotency_key=f"order-{order.pk}",
        )
    except (PaymentDeclined, PaymentUnavailable) as exc:
        with transaction.atomic():
            order.release_stock()
            order.status = Order.Status.CART
            order.placed_at = None
            order.save(update_fields=["status", "placed_at"])
        logger.info("payment for order %s failed: %s", order.pk, type(exc).__name__)
        messages.error(request, "The payment did not go through. You have not been charged.")
        return redirect("orders:checkout")

    order.charge_id = charge.id
    order.status = Order.Status.PAID
    order.save(update_fields=["charge_id", "status"])
    _log_event(order, request.user, "paid", f"charge {charge.id}")
    return redirect("orders:detail", order_id=order.pk)


@login_required
@require_POST
def cancel_order(request, order_id):
    with transaction.atomic():
        order = get_object_or_404(
            Order.objects.select_for_update(),
            pk=order_id,
            customer=request.user,
            status=Order.Status.PAID,
        )
        if timezone.now() - order.placed_at >= CANCEL_WINDOW:
            messages.error(request, "This order can no longer be cancelled.")
            return redirect("orders:list")
        order.status = Order.Status.CANCELLED
        order.save(update_fields=["status"])
        order.release_stock()
        _log_event(order, request.user, "cancelled")
        transaction.on_commit(lambda: gateway.refund_later(order.charge_id, idempotency_key=f"cancel-{order.pk}"))
    messages.success(request, "Your order was cancelled. The refund is on its way.")
    return redirect("orders:list")


@staff_member_required
@require_GET
def staff_search(request):
    """Search box of the back office: reference, e-mail address or name."""
    term = request.GET.get("q", "").strip()
    orders = Order.objects.select_related("customer").exclude(status=Order.Status.CART)
    if term:
        if "@" in term:
            orders = orders.filter(customer__email__iexact=term)
        else:
            orders = orders.extra(
                where=[f"orders_order.reference ILIKE '%%{term}%%' OR orders_order.contact_name ILIKE '%%{term}%%'"]
            )
    page = Paginator(orders.order_by("-placed_at"), PAGE_SIZE).get_page(request.GET.get("page"))
    return render(request, "orders/staff_search.html", {"page": page, "term": term})


@staff_member_required
@require_POST
def update_status(request, order_id):
    new_status = request.POST.get("status")
    with transaction.atomic():
        order = get_object_or_404(Order.objects.select_for_update(), pk=order_id)
        if new_status not in order.allowed_transitions():
            return JsonResponse({"error": "transition not allowed"}, status=409)
        old_status = order.status
        order.status = new_status
        order.save(update_fields=["status"])
        _log_event(order, request.user, "status", f"{old_status} -> {new_status}")
    return JsonResponse({"status": order.status})


@login_required
@require_POST
def refund_order(request, order_id):
    """Refund a paid order in full and put its items back on the shelf."""
    with transaction.atomic():
        order = get_object_or_404(
            Order.objects.select_for_update(),
            pk=order_id,
            status__in=[Order.Status.PAID, Order.Status.SHIPPED],
        )
        order.status = Order.Status.REFUNDED
        order.save(update_fields=["status"])
        order.release_stock()
        _log_event(order, request.user, "refunded", request.POST.get("reason", ""))
        transaction.on_commit(lambda: gateway.refund_later(order.charge_id, idempotency_key=f"refund-{order.pk}"))
    return JsonResponse({"status": order.status})


@staff_member_required
@require_GET
def sales_report(request):
    """Revenue per category for the last N days (raw SQL, because the ORM version was four times slower)."""
    try:
        days = min(max(int(request.GET.get("days", "30")), 1), 365)
    except ValueError:
        days = 30
    since = timezone.now() - timedelta(days=days)
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT p.category, SUM(l.quantity * l.unit_price) AS revenue, COUNT(DISTINCT o.id) AS orders
            FROM orders_order o
            JOIN orders_orderline l ON l.order_id = o.id
            JOIN orders_product p ON p.id = l.product_id
            WHERE o.placed_at >= %s AND o.status = ANY(%s)
            GROUP BY p.category
            ORDER BY revenue DESC
            """,
            [since, [Order.Status.PAID.value, Order.Status.SHIPPED.value]],
        )
        rows = [{"category": c, "revenue": str(r or Decimal("0")), "orders": n} for c, r, n in cursor.fetchall()]
    return JsonResponse({"days": days, "rows": rows})


@staff_member_required
@require_GET
def export_orders(request):
    """The newest orders as a CSV file for the accounting department."""
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = 'attachment; filename="orders.csv"'
    writer = csv.writer(response)
    writer.writerow(["order", "placed_at", "status", "currency", "total"])
    orders = Order.objects.exclude(status=Order.Status.CART).order_by("-placed_at")
    for order in orders.only("id", "placed_at", "status", "currency", "total")[:EXPORT_LIMIT]:
        writer.writerow([order.pk, order.placed_at.isoformat(), order.status, order.currency, order.total])
    return response


@staff_member_required
@require_GET
def dashboard(request):
    today = timezone.localdate()
    totals = Order.objects.filter(placed_at__date=today).aggregate(
        orders=Count("id"),
        revenue=Sum("total", filter=Q(status__in=[Order.Status.PAID, Order.Status.SHIPPED])),
    )
    low_stock = Product.objects.filter(is_active=True, stock__lt=F("reorder_level")).order_by("stock")[:10]
    return render(request, "orders/dashboard.html", {"totals": totals, "low_stock": low_stock})
