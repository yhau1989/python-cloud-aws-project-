"""Ports (hexagonal boundaries).

The domain/service layer depends on these protocols only. Concrete adapters live
in ``orderflow.storage`` and are wired in ``orderflow.container``.
"""

from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal
from typing import Protocol, runtime_checkable
from uuid import UUID

from orderflow.domain.enums import OrderStatus
from orderflow.domain.order import Order


class OrderRepository(Protocol):
    def save(self, order: Order, *, expected_version: int | None = None) -> None: ...

    def get(self, order_id: UUID) -> Order: ...

    def exists(self, order_id: UUID) -> bool: ...


class OrderQueryRepository(Protocol):
    """Aurora/MySQL read model. Eventually consistent with the DynamoDB write side."""

    def upsert_projection(self, order: Order) -> None: ...

    def list_by_customer(
        self, customer_id: str, *, status: OrderStatus | None, limit: int
    ) -> Sequence[Order]: ...

    def count_by_status(self, since_days: int) -> dict[str, int]: ...


class Cache(Protocol):
    def get(self, key: str) -> str | None: ...

    def set(self, key: str, value: str, ttl_seconds: int) -> None: ...

    def delete(self, *keys: str) -> int: ...

    def incr(self, key: str, ttl_seconds: int) -> int: ...


class OrderStatsRepository(Protocol):
    """Aggregates written by the offline batch job, read by the API.

    Writes are buffered and applied by ``flush``; one row per (day, currency) and
    one per (day, sku) is the shape the reporting queries need.
    """

    def add_revenue(self, currency: str, amount: Decimal, *, day: str, orders: int = 0) -> None: ...

    def record_sku_sales(self, day: str, sku: str, quantity: int) -> None: ...

    def record_status_counts(self, day: str, counts: dict[str, int]) -> None: ...

    def status_counts_for_day(self, day: str) -> dict[str, int]: ...

    def top_skus(self, day: str, limit: int = 10) -> list[tuple[str, int]]: ...

    def flush(self) -> None: ...


@runtime_checkable
class Clock(Protocol):
    def now_utc(self) -> object: ...
