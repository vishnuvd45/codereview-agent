"""Move orders to integer amounts and the four-state status model.

What changes
------------
* Money is stored in cents and weight in grams. The decimal columns stay until
  0008 because the billing service still reads them.
* ``status`` is reduced to open / paid / shipped / closed. The previous value is
  kept in ``legacy_status``.
* Refunds get their own amount. Up to now an order was either refunded in full
  (status ``refunded``) or not at all.
* ``shipping_country`` and ``phone_e164`` are derived from free text.
* ``channel`` tells where an order was placed.

Deployment
----------
Runs in the maintenance window with the shop and the workers stopped, so nothing
writes to these tables meanwhile. Production holds about 30 million orders and
110 million order lines; the window is two hours. The release is rolled back with
``migrate orders 0006`` if the smoke tests fail, before the shop is opened again.
"""
import re

from django.db import migrations, models
from django.db.models import F, Max, Min
from django.db.models.functions import Cast, Round

# Rows per UPDATE statement and per bulk_update call.
RANGE_SIZE = 50_000
BATCH_SIZE = 2_000

# Every value of the old status field.
STATUS_MAP = {
    "new": "open",
    "on_hold": "open",
    "paid": "paid",
    "packed": "paid",
    "shipped": "shipped",
    "delivered": "closed",
    "cancelled": "closed",
    "refunded": "closed",
}

COUNTRY_CODES = {
    "austria": "AT",
    "belgium": "BE",
    "france": "FR",
    "germany": "DE",
    "deutschland": "DE",
    "italy": "IT",
    "netherlands": "NL",
    "the netherlands": "NL",
    "poland": "PL",
    "spain": "ES",
    "switzerland": "CH",
}

DIAL_CODES = {
    "AT": "43",
    "BE": "32",
    "CH": "41",
    "DE": "49",
    "ES": "34",
    "FR": "33",
    "IT": "39",
    "NL": "31",
    "PL": "48",
}

# These countries dial the subscriber number without a leading trunk zero, or
# keep the zero in the international format.
KEEP_LEADING_ZERO = {"ES", "IT", "PL"}


def id_ranges(queryset, size=RANGE_SIZE):
    """Yield (first, last) primary key bounds that cover the queryset."""
    bounds = queryset.aggregate(low=Min("pk"), high=Max("pk"))
    if bounds["low"] is None:
        return
    start = bounds["low"]
    while start <= bounds["high"]:
        yield start, start + size - 1
        start += size


def to_cents(column):
    """SQL expression for a decimal amount in integer cents."""
    return Cast(Round(F(column) * 100), models.BigIntegerField())


def parse_country(address):
    """Country code from the last line of an address, '' when unknown."""
    lines = [line.strip() for line in address.splitlines() if line.strip()]
    if not lines:
        return ""
    last = lines[-1]
    if last.upper() in DIAL_CODES:
        return last.upper()
    return COUNTRY_CODES.get(last.lower(), "")


def parse_phone(raw, country):
    """E.164 form of a phone number, '' when it cannot be determined."""
    # "+49 (0)30 ..." is a common way to write German and Swiss numbers.
    digits = re.sub(r"\D", "", raw.replace("(0)", ""))
    if raw.strip().startswith("+"):
        number = digits
    elif digits.startswith("00"):
        number = digits[2:]
    elif country in DIAL_CODES and digits:
        if country not in KEEP_LEADING_ZERO:
            digits = digits.removeprefix("0")
        number = DIAL_CODES[country] + digits
    else:
        return ""
    if not 8 <= len(number) <= 15:
        return ""
    return "+" + number


def fill_order_amounts(apps, schema_editor):
    Order = apps.get_model("orders", "Order")
    for first, last in id_ranges(Order.objects):
        Order.objects.filter(pk__range=(first, last)).update(
            total_cents=to_cents("total"),
            weight_grams=Cast(Round(F("weight_kg") * 100), models.PositiveIntegerField()),
        )
        # The fee is NULL for orders that were picked up in a store; those keep
        # the column default.
        Order.objects.filter(pk__range=(first, last), shipping_fee__isnull=False).update(
            shipping_fee_cents=to_cents("shipping_fee"),
        )


def fill_line_amounts(apps, schema_editor):
    OrderLine = apps.get_model("orders", "OrderLine")
    for first, last in id_ranges(OrderLine.objects):
        OrderLine.objects.filter(pk__range=(first, last)).update(
            unit_price_cents=to_cents("unit_price"),
        )


def simplify_status(apps, schema_editor):
    """Keep the old value in legacy_status, then map it to the new states."""
    Order = apps.get_model("orders", "Order")
    for first, last in id_ranges(Order.objects):
        chunk = Order.objects.filter(pk__range=(first, last))
        chunk.update(legacy_status=F("status"))
        for old, new in STATUS_MAP.items():
            if old != new:
                chunk.filter(legacy_status=old).update(status=new)


def restore_status(apps, schema_editor):
    Order = apps.get_model("orders", "Order")
    for first, last in id_ranges(Order.objects):
        Order.objects.filter(pk__range=(first, last)).exclude(legacy_status="").update(
            status=F("legacy_status"),
        )


def fill_refunds(apps, schema_editor):
    """A refunded order was always refunded in full."""
    Order = apps.get_model("orders", "Order")
    for first, last in id_ranges(Order.objects):
        Order.objects.filter(pk__range=(first, last), status="refunded").update(
            refunded_cents=F("total_cents"),
        )


def fill_countries(apps, schema_editor):
    """Derive the country from the address; needs Python, SQL cannot parse it."""
    Order = apps.get_model("orders", "Order")
    for order in Order.objects.exclude(shipping_address=""):
        order.shipping_country = parse_country(order.shipping_address)
        order.save()


def fill_phones(apps, schema_editor):
    """Normalise phone numbers with the country found in the previous step."""
    Order = apps.get_model("orders", "Order")
    pending = []
    orders = Order.objects.exclude(phone="").only("pk", "phone", "shipping_country")
    for order in orders.iterator(chunk_size=BATCH_SIZE):
        order.phone_e164 = parse_phone(order.phone, order.shipping_country)
        if not order.phone_e164:
            continue
        pending.append(order)
        if len(pending) >= BATCH_SIZE:
            Order.objects.bulk_update(pending, ["phone_e164"])
            pending.clear()
    if pending:
        Order.objects.bulk_update(pending, ["phone_e164"])


class Migration(migrations.Migration):

    dependencies = [
        ("orders", "0006_order_phone"),
    ]

    operations = [
        # New columns
        migrations.AddField(
            model_name="order",
            name="total_cents",
            field=models.BigIntegerField(default=0),
        ),
        migrations.AddField(
            model_name="order",
            name="shipping_fee_cents",
            field=models.BigIntegerField(default=0),
        ),
        migrations.AddField(
            model_name="order",
            name="refunded_cents",
            field=models.BigIntegerField(default=0),
        ),
        migrations.AddField(
            model_name="order",
            name="weight_grams",
            field=models.PositiveIntegerField(default=0),
        ),
        migrations.AddField(
            model_name="order",
            name="legacy_status",
            field=models.CharField(blank=True, default="", max_length=16),
        ),
        migrations.AddField(
            model_name="order",
            name="channel",
            field=models.CharField(
                choices=[("web", "Web shop"), ("phone", "Phone"), ("marketplace", "Marketplace")],
                max_length=16,
            ),
        ),
        migrations.AddField(
            model_name="order",
            name="shipping_country",
            field=models.CharField(blank=True, default="", max_length=2),
        ),
        migrations.AddField(
            model_name="order",
            name="phone_e164",
            field=models.CharField(blank=True, default="", max_length=16),
        ),
        migrations.AddField(
            model_name="orderline",
            name="unit_price_cents",
            field=models.BigIntegerField(default=0),
        ),
        # Data. The new columns disappear on rollback, so most steps have
        # nothing to undo.
        migrations.RunPython(fill_order_amounts, migrations.RunPython.noop),
        migrations.RunPython(fill_line_amounts, migrations.RunPython.noop),
        migrations.RunPython(simplify_status, restore_status),
        migrations.RunPython(fill_refunds, migrations.RunPython.noop),
        migrations.RunPython(fill_countries),
        migrations.RunPython(fill_phones, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="order",
            name="status",
            field=models.CharField(
                choices=[
                    ("open", "Open"),
                    ("paid", "Paid"),
                    ("shipped", "Shipped"),
                    ("closed", "Closed"),
                ],
                default="open",
                max_length=16,
            ),
        ),
        # Index and constraint come last so that the updates above do not have
        # to maintain them.
        migrations.AddIndex(
            model_name="order",
            index=models.Index(
                fields=["shipping_country", "status"], name="order_country_status_idx"
            ),
        ),
        migrations.AddConstraint(
            model_name="order",
            constraint=models.CheckConstraint(
                condition=models.Q(refunded_cents__lte=models.F("total_cents")),
                name="order_refund_within_total",
            ),
        ),
    ]
