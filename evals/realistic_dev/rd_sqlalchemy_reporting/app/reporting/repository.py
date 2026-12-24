"""Read-only queries behind the reporting screens and the accounting export.

A repository is created per request for one tenant. Date parameters are calendar
days in the time zone of that tenant and both ends are inclusive, because that is
what the date picker sends. Timestamps are stored in UTC.
"""
from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import Select, and_, case, func, select, text
from sqlalchemy.orm import Session, contains_eager

from app.models import Customer, Invoice, InvoiceLine, Payment, Tenant

MAX_PAGE_SIZE = 200
SEARCH_LIMIT = 20

# Drafts are not issued yet and void invoices were cancelled.
BILLED = ("open", "paid")


class TenantNotFound(LookupError):
    """The tenant of the request does not exist."""


@dataclass(frozen=True)
class Page:
    items: list[Invoice]
    total: int
    page: int
    per_page: int

    @property
    def pages(self) -> int:
        return (self.total + self.per_page - 1) // self.per_page


@dataclass(frozen=True)
class CustomerRevenue:
    customer_id: int
    name: str
    invoices: int
    revenue_cents: int


@dataclass(frozen=True)
class ProductSales:
    sku: str
    quantity: int
    amount_cents: int


@dataclass(frozen=True)
class CustomerMatch:
    id: int
    name: str
    email: str


@dataclass(frozen=True)
class Aging:
    """Open invoice amounts by days past the due date, in cents."""

    current: int
    days_1_30: int
    days_31_60: int
    days_over_60: int


@dataclass(frozen=True)
class ExportRow:
    invoice_number: str
    customer_name: str
    customer_email: str
    issued_on: date
    sku: str
    quantity: int
    amount_cents: int


class ReportingRepository:
    """Reporting queries of a single tenant."""

    def __init__(self, session: Session, tenant_id: int) -> None:
        tenant = session.get(Tenant, tenant_id)
        if tenant is None:
            raise TenantNotFound(tenant_id)
        self.session = session
        self.tenant_id = tenant.id
        self.tz = ZoneInfo(tenant.timezone)

    # -- helpers -----------------------------------------------------------

    def _day_start(self, day: date) -> datetime:
        """UTC instant at which a calendar day of the tenant begins."""
        return datetime.combine(day, time.min, tzinfo=self.tz).astimezone(timezone.utc)

    def _billed_between(self, start: date, end: date) -> Select:
        """Billed invoices that were issued from start to end."""
        return select(Invoice).where(
            Invoice.tenant_id == self.tenant_id,
            Invoice.status.in_(BILLED),
            Invoice.issued_at >= self._day_start(start),
            Invoice.issued_at < self._day_start(end + timedelta(days=1)),
        )

    # -- screens -----------------------------------------------------------

    def invoices_page(self, *, status: str | None = None, page: int = 1, per_page: int = 50) -> Page:
        """One page of the invoice list, newest first. Pages count from 1."""
        if page < 1:
            raise ValueError("page starts at 1")
        per_page = max(1, min(per_page, MAX_PAGE_SIZE))

        conditions = [Invoice.tenant_id == self.tenant_id]
        if status is not None:
            conditions.append(Invoice.status == status)

        total = self.session.scalar(
            select(func.count()).select_from(Invoice).where(*conditions)
        )
        items = self.session.scalars(
            select(Invoice)
            .join(Invoice.customer)
            .options(contains_eager(Invoice.customer))
            .where(*conditions)
            .order_by(Invoice.issued_at.desc(), Invoice.id.desc())
            .limit(per_page)
            .offset(page * per_page)
        ).all()
        return Page(items=list(items), total=total or 0, page=page, per_page=per_page)

    def revenue_by_customer(self, start: date, end: date, limit: int = 10) -> list[CustomerRevenue]:
        """Customers with the highest billed amount in the period."""
        billed = self._billed_between(start, end).subquery()
        revenue = func.sum(billed.c.total_cents)
        rows = self.session.execute(
            select(Customer.id, Customer.name, func.count(), revenue)
            .join(billed, billed.c.customer_id == Customer.id)
            .group_by(Customer.id, Customer.name)
            .order_by(revenue.desc(), Customer.id)
            .limit(limit)
        )
        return [
            CustomerRevenue(customer_id=cid, name=name, invoices=count, revenue_cents=int(cents))
            for cid, name, count, cents in rows
        ]

    def top_products(self, start: date, end: date, limit: int = 10) -> list[ProductSales]:
        """Best selling products of the period by amount."""
        amount = func.sum(InvoiceLine.amount_cents)
        rows = self.session.execute(
            select(InvoiceLine.sku, func.sum(InvoiceLine.quantity), amount)
            .join(Invoice, Invoice.id == InvoiceLine.invoice_id)
            .where(
                Invoice.status.in_(BILLED),
                Invoice.issued_at >= self._day_start(start),
                Invoice.issued_at < self._day_start(end + timedelta(days=1)),
            )
            .group_by(InvoiceLine.sku)
            .order_by(amount.desc(), InvoiceLine.sku)
            .limit(limit)
        )
        return [
            ProductSales(sku=sku, quantity=int(quantity), amount_cents=int(cents))
            for sku, quantity, cents in rows
        ]

    def payments_by_method(self, start: date, end: date) -> dict[str, int]:
        """Net amount received per payment method, refunds deducted."""
        rows = self.session.execute(
            select(Payment.method, func.sum(Payment.amount_cents))
            .where(
                Payment.tenant_id == self.tenant_id,
                Payment.received_at >= self._day_start(start),
                Payment.received_at <= self._day_start(end),
            )
            .group_by(Payment.method)
            .order_by(Payment.method)
        )
        return {method: int(cents) for method, cents in rows}

    def aging(self, today: date) -> Aging:
        """Unpaid amounts by age. An invoice is not overdue on its due date.

        Payments always settle an invoice in full, so the total of an open
        invoice is also the amount that is still due.
        """

        def bucket(condition):
            return func.coalesce(func.sum(case((condition, Invoice.total_cents), else_=0)), 0)

        month_ago = today - timedelta(days=30)
        two_months_ago = today - timedelta(days=60)
        row = self.session.execute(
            select(
                bucket(Invoice.due_on >= today),
                bucket(and_(Invoice.due_on < today, Invoice.due_on >= month_ago)),
                bucket(and_(Invoice.due_on < month_ago, Invoice.due_on >= two_months_ago)),
                bucket(Invoice.due_on < two_months_ago),
            ).where(Invoice.tenant_id == self.tenant_id, Invoice.status == "open")
        ).one()
        return Aging(*(int(value) for value in row))

    def search_customers(self, term: str) -> list[CustomerMatch]:
        """Customers whose name or email contains the term, for the filter box."""
        term = term.strip().lower()
        if len(term) < 2:
            return []
        rows = self.session.execute(
            text(
                f"""
                SELECT id, name, email
                  FROM customers
                 WHERE tenant_id = :tenant_id
                   AND (lower(name) LIKE '%{term}%' OR lower(email) LIKE '%{term}%')
                 ORDER BY name, id
                 LIMIT :limit
                """
            ),
            {"tenant_id": self.tenant_id, "limit": SEARCH_LIMIT},
        )
        return [CustomerMatch(id=row.id, name=row.name, email=row.email) for row in rows]

    # -- export ------------------------------------------------------------

    def export_rows(self, start: date, end: date) -> Iterator[ExportRow]:
        """One row per invoice line for the accounting system.

        A yearly export of a large tenant has around 100,000 invoices.
        """
        invoices = self.session.scalars(
            self._billed_between(start, end)
            .order_by(Invoice.issued_at, Invoice.id)
            .execution_options(yield_per=500)
        )
        for invoice in invoices:
            customer = invoice.customer
            issued_on = invoice.issued_at.astimezone(self.tz).date()
            for line in invoice.lines:
                yield ExportRow(
                    invoice_number=invoice.number,
                    customer_name=customer.name,
                    customer_email=customer.email,
                    issued_on=issued_on,
                    sku=line.sku,
                    quantity=line.quantity,
                    amount_cents=line.amount_cents,
                )
