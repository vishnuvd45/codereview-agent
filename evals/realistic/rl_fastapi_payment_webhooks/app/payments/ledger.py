"""Account balances. Amounts are decimals in the main unit of the currency: Decimal("19.99") is 19 euros and 99 cents.

An account has one currency, and the provider only takes payments in that currency.
"""
from decimal import Decimal

from sqlalchemy.orm import Session

from app.models import Account, LedgerEntry


class UnknownAccount(LookupError):
    pass


def _account(session: Session, reference: str) -> Account:
    account = session.query(Account).filter_by(reference=reference).with_for_update().one_or_none()
    if account is None:
        raise UnknownAccount(reference)
    return account


def credit(session: Session, reference: str, amount: Decimal, *, source: str) -> LedgerEntry:
    """Adds money to an account. Every call books a new entry."""
    if amount <= 0:
        raise ValueError("amount must be positive")
    account = _account(session, reference)
    account.balance += amount
    entry = LedgerEntry(account=account, amount=amount, source=source)
    session.add(entry)
    return entry


def debit(session: Session, reference: str, amount: Decimal, *, source: str) -> LedgerEntry:
    """Takes money from an account. The balance may become negative, for example after a chargeback."""
    if amount <= 0:
        raise ValueError("amount must be positive")
    account = _account(session, reference)
    account.balance -= amount
    entry = LedgerEntry(account=account, amount=-amount, source=source)
    session.add(entry)
    return entry
