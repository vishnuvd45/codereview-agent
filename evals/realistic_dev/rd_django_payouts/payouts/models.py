"""Seller balances, payouts and the ledger. All amounts are integer cents."""
from django.conf import settings
from django.db import models


class Seller(models.Model):
    owner = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    name = models.CharField(max_length=120)
    balance_cents = models.BigIntegerField(default=0)
    fee_percent = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    payouts_enabled = models.BooleanField(default=True)


class Recipient(models.Model):
    """A bank account that receives part of a seller's payouts.

    SellerForm guarantees that the percentages of a seller add up to exactly 100.
    """

    seller = models.ForeignKey(Seller, on_delete=models.CASCADE, related_name="recipients")
    account_ref = models.CharField(max_length=64)
    percent = models.PositiveSmallIntegerField()


class Payout(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending"
        APPROVED = "approved"
        REJECTED = "rejected"
        CANCELLED = "cancelled"

    seller = models.ForeignKey(Seller, on_delete=models.PROTECT, related_name="payouts")
    amount_cents = models.BigIntegerField()
    fee_cents = models.BigIntegerField()
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.PENDING)
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        permissions = [("review_payout", "Can approve and reject payouts")]

    @property
    def net_cents(self) -> int:
        return self.amount_cents - self.fee_cents


class Transfer(models.Model):
    """One bank transfer; the sum over a payout is what leaves our account."""

    payout = models.ForeignKey(Payout, on_delete=models.PROTECT, related_name="transfers")
    recipient = models.ForeignKey(Recipient, on_delete=models.PROTECT)
    amount_cents = models.BigIntegerField()


class LedgerEntry(models.Model):
    seller = models.ForeignKey(Seller, on_delete=models.PROTECT)
    payout = models.ForeignKey(Payout, on_delete=models.PROTECT)
    kind = models.CharField(max_length=20)
    amount_cents = models.BigIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)
