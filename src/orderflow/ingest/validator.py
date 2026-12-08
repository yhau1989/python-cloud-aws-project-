"""Order record validation and normalisation for bulk ingestion.

Same rules as the REST schema, but returns structured per-record errors instead of
raising: at ingest scale, rejecting 3 of 100k records must not fail the file.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from orderflow.domain.enums import Currency
from orderflow.security import normalise_text

REQUIRED_FIELDS = ("order_id", "customer_id", "lines")
MAX_LINES = 200
MAX_QUANTITY = 10_000


class RecordInvalid(ValueError):
    def __init__(self, field: str, reason: str) -> None:
        super().__init__(f"{field}: {reason}")
        self.field = field
        self.reason = reason


@dataclass(frozen=True, slots=True)
class RawLine:
    sku: str
    quantity: int
    unit_price: Decimal
    currency: Currency


@dataclass(frozen=True, slots=True)
class RawOrder:
    order_id: str
    customer_id: str
    currency: Currency
    lines: tuple[RawLine, ...]

    @property
    def total(self) -> Decimal:
        return sum((line.unit_price * line.quantity for line in self.lines), Decimal("0"))


def parse_order(record: dict[str, Any]) -> RawOrder:
    for name in REQUIRED_FIELDS:
        if name not in record:
            raise RecordInvalid(name, "missing")

    order_id = normalise_text(str(record["order_id"]), max_len=36)
    if len(order_id) != 36:
        raise RecordInvalid("order_id", "expected a UUID")

    customer_id = normalise_text(str(record["customer_id"]), max_len=64)
    if not customer_id:
        raise RecordInvalid("customer_id", "empty")

    try:
        currency = Currency(str(record.get("currency", "USD")))
    except ValueError as exc:
        raise RecordInvalid("currency", "unsupported currency") from exc

    raw_lines = record["lines"]
    if not isinstance(raw_lines, list):
        raise RecordInvalid("lines", "must be a list")
    if len(raw_lines) > MAX_LINES:
        raise RecordInvalid("lines", f"more than {MAX_LINES} lines")

    lines: list[RawLine] = []
    for index, raw in enumerate(raw_lines):
        if not isinstance(raw, dict):
            raise RecordInvalid(f"lines[{index}]", "must be an object")
        sku = normalise_text(str(raw.get("sku", "")), max_len=64)
        if not sku:
            raise RecordInvalid(f"lines[{index}].sku", "empty")
        try:
            quantity = int(raw.get("quantity", 0))
        except (TypeError, ValueError) as exc:
            raise RecordInvalid(f"lines[{index}].quantity", "not an integer") from exc
        if not 1 <= quantity <= MAX_QUANTITY:
            raise RecordInvalid(f"lines[{index}].quantity", "out of range")
        try:
            unit_price = Decimal(str(raw.get("unit_price", "")))
        except InvalidOperation as exc:
            raise RecordInvalid(f"lines[{index}].unit_price", "not a decimal") from exc
        if unit_price <= 0:
            raise RecordInvalid(f"lines[{index}].unit_price", "must be positive")
        lines.append(RawLine(sku=sku, quantity=quantity, unit_price=unit_price, currency=currency))

    return RawOrder(
        order_id=order_id, customer_id=customer_id, currency=currency, lines=tuple(lines)
    )
