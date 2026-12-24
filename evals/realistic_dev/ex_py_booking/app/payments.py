"""Thin client for the card processor."""
import os

import httpx

BASE_URL = os.environ.get("PAYMENTS_URL", "https://payments.internal")
API_KEY = os.environ.get("PAYMENTS_API_KEY", "")


class PaymentDeclined(Exception):
    """The issuer refused the charge. No money has moved."""


class PaymentGatewayError(Exception):
    """The processor could not be reached or answered with a server error."""


def _post(path: str, body: dict, idempotency_key: str) -> dict:
    headers = {"Authorization": f"Bearer {API_KEY}", "Idempotency-Key": idempotency_key}
    try:
        response = httpx.post(f"{BASE_URL}{path}", json=body, headers=headers, timeout=10.0)
    except httpx.HTTPError as exc:
        raise PaymentGatewayError(str(exc)) from exc
    if response.status_code == 402:
        raise PaymentDeclined(response.json().get("reason", "declined"))
    if response.status_code >= 400:
        raise PaymentGatewayError(f"processor answered {response.status_code}")
    return response.json()


def charge(token: str, amount_cents: int, idempotency_key: str) -> str:
    """Charge a stored card and return the payment id.

    The processor remembers idempotency keys for 90 days. A repeated key moves no
    money: it returns the payment that was created by the first call.
    """
    body = {"source": token, "amount": amount_cents, "currency": "eur"}
    return _post("/v1/charges", body, idempotency_key)["id"]


def refund(payment_id: str, amount_cents: int, idempotency_key: str) -> str:
    """Refund part or all of a payment and return the refund id."""
    body = {"payment": payment_id, "amount": amount_cents}
    return _post("/v1/refunds", body, idempotency_key)["id"]
