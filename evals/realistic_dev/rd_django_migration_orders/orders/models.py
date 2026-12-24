"""Order models as they look after migration 0007."""
from django.db import models


class Order(models.Model):
    class Status(models.TextChoices):
        OPEN = "open", "Open"
        PAID = "paid", "Paid"
        SHIPPED = "shipped", "Shipped"
        CLOSED = "closed", "Closed"

    class Channel(models.TextChoices):
        WEB = "web", "Web shop"
        PHONE = "phone", "Phone"
        MARKETPLACE = "marketplace", "Marketplace"

    reference = models.CharField(max_length=32, unique=True)
    customer_email = models.EmailField()
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.OPEN)
    legacy_status = models.CharField(max_length=16, blank=True, default="")
    channel = models.CharField(max_length=16, choices=Channel.choices)

    # Decimal columns of the old schema. Dropped in 0008 once the billing
    # service reads the integer columns.
    total = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    shipping_fee = models.DecimalField(max_digits=8, decimal_places=2, null=True, blank=True)
    weight_kg = models.DecimalField(max_digits=8, decimal_places=3, default=0)

    total_cents = models.BigIntegerField(default=0)
    shipping_fee_cents = models.BigIntegerField(default=0)
    refunded_cents = models.BigIntegerField(default=0)
    weight_grams = models.PositiveIntegerField(default=0)

    # Free text typed by the customer, last line is the country.
    shipping_address = models.TextField(blank=True, default="")
    shipping_country = models.CharField(max_length=2, blank=True, default="")
    phone = models.CharField(max_length=32, blank=True, default="")
    phone_e164 = models.CharField(max_length=16, blank=True, default="")

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["shipping_country", "status"], name="order_country_status_idx"),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(refunded_cents__lte=models.F("total_cents")),
                name="order_refund_within_total",
            ),
        ]


class OrderLine(models.Model):
    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name="lines")
    sku = models.CharField(max_length=40)
    quantity = models.PositiveIntegerField()
    unit_price = models.DecimalField(max_digits=10, decimal_places=2)
    unit_price_cents = models.BigIntegerField(default=0)
