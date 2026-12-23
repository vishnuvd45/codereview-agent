"""Types and calls of the payment provider (API version 2026-03)."""
from decimal import Decimal

import httpx
from pydantic import BaseModel

from app.config import settings

ZERO_DECIMAL = {"JPY", "KRW", "CLP"}


class ProviderObject(BaseModel):
    """`amount` is an integer in the smallest unit of the currency: 1999 means 19.99 EUR, or 1999 JPY."""

    id: str
    amount: int
    currency: str
    account_reference: str
    charge_id: str | None = None
    failure_code: str | None = None


class ProviderEvent(BaseModel):
    """Events are delivered at least once and can arrive more than once, also in a different order."""

    id: str
    type: str
    created: int
    data: ProviderObject


def from_minor(amount: int, currency: str) -> Decimal:
    """1999, "EUR" -> Decimal("19.99")"""
    return Decimal(amount) if currency in ZERO_DECIMAL else Decimal(amount) / 100


def fetch_charge(charge_id: str) -> ProviderObject:
    answer = httpx.get(
        f"{settings.provider_url}/charges/{charge_id}",
        headers={"Authorization": f"Bearer {settings.provider_key}"},
        timeout=10,
    )
    answer.raise_for_status()
    return ProviderObject.model_validate(answer.json())
