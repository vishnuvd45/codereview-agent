"""Database access for invoices. Every tenant of the platform has its own customers, invoices and payments."""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from enum import StrEnum

from sqlalchemy import (
    Date,
    DateTime,
    ForeignKey,
    Index,
    Numeric,
    String,
    UniqueConstraint,
    extract,
    func,
    select,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, relationship, selectinload

CENT = Decimal("0.01")


class Base(DeclarativeBase):
    pass


class InvoiceStatus(StrEnum):
    DRAFT = "draft"
    OPEN = "open"
    PAID = "paid"
    VOID = "void"


class Customer(Base):
    __tablename__ = "customers"
    __table_args__ = (UniqueConstraint("tenant_id", "email"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[int] = mapped_column(index=True)
    name: Mapped[str] = mapped_column(String(200))
    email: Mapped[str] = mapped_column(String(254))
    invoices: Mapped[list[Invoice]] = relationship(back_populates="customer")


class Invoice(Base):
    __tablename__ = "invoices"
    __table_args__ = (
        UniqueConstraint("tenant_id", "number"),
        Index("ix_invoices_tenant_status", "tenant_id", "status"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[int] = mapped_column()
    customer_id: Mapped[int] = mapped_column(ForeignKey("customers.id"))
    number: Mapped[str] = mapped_column(String(30))
    status: Mapped[str] = mapped_column(String(10), default=InvoiceStatus.DRAFT)
    issued_on: Mapped[date | None] = mapped_column(Date)
    due_on: Mapped[date | None] = mapped_column(Date)
    total: Mapped[Decimal] = mapped_column(Numeric(12, 2), default=Decimal("0"))
    customer: Mapped[Customer] = relationship(back_populates="invoices")
    lines: Mapped[list[InvoiceLine]] = relationship(back_populates="invoice", cascade="all, delete-orphan")
    payments: Mapped[list[Payment]] = relationship(back_populates="invoice")


class InvoiceLine(Base):
    __tablename__ = "invoice_lines"

    id: Mapped[int] = mapped_column(primary_key=True)
    invoice_id: Mapped[int] = mapped_column(ForeignKey("invoices.id"), index=True)
    description: Mapped[str] = mapped_column(String(300))
    quantity: Mapped[Decimal] = mapped_column(Numeric(10, 3))
    unit_price: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    tax_percent: Mapped[Decimal] = mapped_column(Numeric(5, 2), default=Decimal("0"))
    invoice: Mapped[Invoice] = relationship(back_populates="lines")


class Payment(Base):
    __tablename__ = "payments"
    __table_args__ = (UniqueConstraint("provider_reference"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    invoice_id: Mapped[int] = mapped_column(ForeignKey("invoices.id"), index=True)
    provider_reference: Mapped[str] = mapped_column(String(80))
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    invoice: Mapped[Invoice] = relationship(back_populates="payments")


@dataclass(frozen=True)
class NewLine:
    description: str
    quantity: Decimal
    unit_price: Decimal
    tax_percent: Decimal = Decimal("0")


@dataclass(frozen=True)
class CustomerBalance:
    customer_id: int
    name: str
    outstanding: Decimal


class InvoiceNotFound(LookupError):
    pass


class InvalidState(RuntimeError):
    pass


class InvoiceRepository:
    """All methods work inside the transaction of the caller, who commits or rolls back."""

    def __init__(self, session: Session, tenant_id: int):
        self.session = session
        self.tenant_id = tenant_id

    # ---------------- reading ----------------

    def get(self, invoice_id: int) -> Invoice:
        invoice = self.session.scalar(
            select(Invoice)
            .where(Invoice.id == invoice_id, Invoice.tenant_id == self.tenant_id)
            .options(selectinload(Invoice.lines), selectinload(Invoice.payments))
        )
        if invoice is None:
            raise InvoiceNotFound(invoice_id)
        return invoice

    def get_by_number(self, number: str) -> Invoice:
        invoice = self.session.scalar(select(Invoice).where(Invoice.number == number))
        if invoice is None:
            raise InvoiceNotFound(number)
        return invoice

    def search(
        self,
        *,
        status: InvoiceStatus | None = None,
        customer: str | None = None,
        sort: str = "issued_on",
        descending: bool = True,
        limit: int = 50,
        offset: int = 0,
    ) -> Sequence[Invoice]:
        """Invoices for the overview page. `sort` is the column the user clicked on."""
        query = select(Invoice).join(Customer).where(Invoice.tenant_id == self.tenant_id)
        if status is not None:
            query = query.where(Invoice.status == status)
        if customer:
            query = query.where(Customer.name.icontains(customer, autoescape=True))
        direction = "DESC" if descending else "ASC"
        query = query.order_by(text(f"invoices.{sort} {direction}"), Invoice.id)
        return self.session.scalars(query.limit(min(limit, 200)).offset(offset)).all()

    def overdue(self, today: date) -> Sequence[Invoice]:
        return self.session.scalars(
            select(Invoice)
            .where(Invoice.tenant_id == self.tenant_id, Invoice.status == InvoiceStatus.OPEN, Invoice.due_on < today)
            .options(selectinload(Invoice.customer))
            .order_by(Invoice.due_on)
        ).all()

    def balances(self) -> list[CustomerBalance]:
        """What every customer still owes, highest amount first."""
        customers = self.session.scalars(select(Customer).where(Customer.tenant_id == self.tenant_id)).all()
        result = []
        for customer in customers:
            outstanding = Decimal("0")
            for invoice in customer.invoices:
                if invoice.status == InvoiceStatus.OPEN:
                    outstanding += invoice.total - sum((p.amount for p in invoice.payments), Decimal("0"))
            if outstanding:
                result.append(CustomerBalance(customer.id, customer.name, outstanding))
        return sorted(result, key=lambda b: b.outstanding, reverse=True)

    def revenue_by_month(self, year: int) -> dict[int, Decimal]:
        month = extract("month", Invoice.issued_on)
        rows = self.session.execute(
            select(month, func.sum(Invoice.total))
            .where(
                Invoice.tenant_id == self.tenant_id,
                Invoice.status.in_([InvoiceStatus.OPEN, InvoiceStatus.PAID]),
                Invoice.issued_on >= date(year, 1, 1),
                Invoice.issued_on < date(year + 1, 1, 1),
            )
            .group_by(month)
        ).all()
        found = {int(m): Decimal(total) for m, total in rows}
        return {m: found.get(m, Decimal("0")) for m in range(1, 13)}

    # ---------------- writing ----------------

    def create_draft(self, customer_id: int, number: str, lines: Sequence[NewLine]) -> Invoice:
        customer = self.session.scalar(
            select(Customer).where(Customer.id == customer_id, Customer.tenant_id == self.tenant_id)
        )
        if customer is None:
            raise LookupError(f"customer {customer_id}")
        invoice = Invoice(tenant_id=self.tenant_id, customer=customer, number=number, status=InvoiceStatus.DRAFT)
        invoice.lines = [
            InvoiceLine(description=n.description, quantity=n.quantity, unit_price=n.unit_price, tax_percent=n.tax_percent)
            for n in lines
        ]
        invoice.total = self._total(invoice.lines)
        self.session.add(invoice)
        self.session.flush()
        return invoice

    def issue(self, invoice_id: int, issued_on: date, due_on: date) -> Invoice:
        invoice = self._locked(invoice_id)
        if invoice.status != InvoiceStatus.DRAFT:
            raise InvalidState(f"invoice {invoice.number} is {invoice.status}")
        if due_on < issued_on:
            raise ValueError("the due date is before the invoice date")
        invoice.issued_on, invoice.due_on = issued_on, due_on
        invoice.status = InvoiceStatus.OPEN
        self.session.flush()
        return invoice

    def void(self, invoice_id: int) -> Invoice:
        invoice = self._locked(invoice_id)
        if invoice.status not in (InvoiceStatus.DRAFT, InvoiceStatus.OPEN) or invoice.payments:
            raise InvalidState(f"invoice {invoice.number} cannot be voided")
        invoice.status = InvoiceStatus.VOID
        self.session.flush()
        return invoice

    def record_payment(self, invoice_id: int, reference: str, amount: Decimal) -> Payment:
        """Book a payment and close the invoice once it is paid in full. Overpaying is allowed; the credit is handled by accounting."""
        if amount <= 0:
            raise ValueError("the amount must be positive")
        invoice = self._locked(invoice_id)
        if invoice.status != InvoiceStatus.OPEN:
            raise InvalidState(f"invoice {invoice.number} is {invoice.status}")
        paid = sum((p.amount for p in invoice.payments), Decimal("0"))
        payment = Payment(provider_reference=reference, amount=amount, received_at=datetime.now(timezone.utc))
        invoice.payments.append(payment)
        if paid >= invoice.total:
            invoice.status = InvoiceStatus.PAID
        self.session.flush()
        return payment

    # ---------------- helpers ----------------

    def _locked(self, invoice_id: int) -> Invoice:
        invoice = self.session.scalar(
            select(Invoice)
            .where(Invoice.id == invoice_id, Invoice.tenant_id == self.tenant_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if invoice is None:
            raise InvoiceNotFound(invoice_id)
        return invoice

    @staticmethod
    def _total(lines: Sequence[InvoiceLine]) -> Decimal:
        total = Decimal("0")
        for line in lines:
            net = line.quantity * line.unit_price
            total += (net * (1 + line.tax_percent / 100)).quantize(CENT, rounding=ROUND_HALF_UP)
        return total
