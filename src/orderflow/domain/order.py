"""The Order aggregate.

Order is the only place where status transitions and totals are decided; storage
adapters just persist whatever the aggregate hands them.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import Self
from uuid import UUID, uuid4

from orderflow.domain.enums import TRANSITIONS, Currency, OrderStatus
from orderflow.domain.errors import ConflictError, ValidationError
from orderflow.domain.money import Money

MAX_LINES = 200
MAX_QUANTITY = 10_000


@dataclass(frozen=True, slots=True)
class OrderLine:
    sku: str
    quantity: int
    unit_price: Money

    def __post_init__(self) -> None:
        if not self.sku or len(self.sku) > 64:
            raise ValidationError("sku must be 1-64 characters", sku=self.sku)
        if not 1 <= self.quantity <= MAX_QUANTITY:
            raise ValidationError(f"quantity must be between 1 and {MAX_QUANTITY}")

    @property
    def subtotal(self) -> Money:
        return self.unit_price * self.quantity

    def to_record(self) -> dict[str, str | int]:
        return {
            "sku": self.sku,
            "quantity": self.quantity,
            "unit_price": self.unit_price.to_str(),
            "currency": self.unit_price.currency.value,
        }

    @classmethod
    def from_record(cls, record: dict[str, str | int]) -> Self:
        currency = Currency(str(record["currency"]))
        return cls(
            sku=str(record["sku"]),
            quantity=int(record["quantity"]),
            unit_price=Money(Decimal(str(record["unit_price"])), currency),
        )


@dataclass(slots=True)
class Order:
    customer_id: str
    currency: Currency
    status: OrderStatus = OrderStatus.DRAFT
    lines: list[OrderLine] = field(default_factory=list)
    order_id: UUID = field(default_factory=uuid4)
    version: int = 0
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    def __post_init__(self) -> None:
        if not self.customer_id:
            raise ValidationError("customer_id is required")

    @property
    def total(self) -> Money:
        total = Money.zero(self.currency)
        for line in self.lines:
            if line.unit_price.currency is not self.currency:
                raise ValidationError("line currency does not match order currency", sku=line.sku)
            total = total + line.subtotal
        return total

    def add_line(self, sku: str, quantity: int, unit_price: Money) -> None:
        if self.status is not OrderStatus.DRAFT:
            raise ConflictError("lines can only be added while the order is a draft")
        if len(self.lines) >= MAX_LINES:
            raise ConflictError(f"order cannot exceed {MAX_LINES} lines")
        if unit_price.currency is not self.currency:
            raise ValidationError("line currency does not match order currency", sku=sku)
        self.lines.append(OrderLine(sku=sku, quantity=quantity, unit_price=unit_price))
        self._touch()

    def transition_to(self, target: OrderStatus) -> None:
        if target not in TRANSITIONS[self.status]:
            raise ConflictError(
                "illegal status transition",
                current=self.status.value,
                target=target.value,
            )
        if target is OrderStatus.PLACED and not self.lines:
            raise ConflictError("cannot place an empty order")
        self.status = target
        self._touch()

    def _touch(self) -> None:
        self.updated_at = datetime.now(UTC)
        self.version += 1

    def to_record(self) -> dict[str, object]:
        """DynamoDB-shaped item. Numbers as strings keeps Decimal precision intact."""
        total = self.total
        return {
            "pk": f"ORDER#{self.order_id}",
            "sk": "META",
            "order_id": str(self.order_id),
            "customer_id": self.customer_id,
            "status": self.status.value,
            "currency": self.currency.value,
            "total_amount": total.to_str(),
            "lines": [line.to_record() for line in self.lines],
            "version": self.version,
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
        }

    @classmethod
    def from_record(cls, item: dict[str, object]) -> Self:
        order = cls(
            customer_id=str(item["customer_id"]),
            currency=Currency(str(item["currency"])),
            status=OrderStatus(str(item["status"])),
            order_id=UUID(str(item["order_id"])),
            version=int(str(item["version"])),
            created_at=datetime.fromisoformat(str(item["created_at"])),
            updated_at=datetime.fromisoformat(str(item["updated_at"])),
        )
        raw_lines = item.get("lines") or []
        order.lines = [OrderLine.from_record(line) for line in raw_lines]  # type: ignore[arg-type]
        return order
