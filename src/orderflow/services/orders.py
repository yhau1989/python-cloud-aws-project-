"""Order application service.

Transaction boundary is "one aggregate per call". The DynamoDB write happens
first, then cache invalidation, then the read-model projection. That ordering
means a failed projection is recoverable (the batch job reconciles it) while a
failed DynamoDB write is not silently half-applied.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Protocol
from uuid import UUID

from orderflow.domain.enums import Currency, OrderStatus
from orderflow.domain.errors import NotFoundError
from orderflow.domain.events import (
    DomainEvent,
    OrderCancelled,
    OrderPlaced,
    OrderShipped,
    OrderStatusChanged,
)
from orderflow.domain.money import Money
from orderflow.domain.order import Order
from orderflow.storage.redis_cache import CachedOrderReader

logger = logging.getLogger(__name__)


class OrderRepo(Protocol):
    def save(self, order: Order, *, expected_version: int | None = None) -> None: ...
    def get(self, order_id: UUID) -> Order: ...


class QueryRepo(Protocol):
    def upsert_projection(self, order: Order) -> None: ...
    def list_by_customer(
        self, customer_id: str, *, status: OrderStatus | None = None, limit: int = 50
    ) -> Sequence[Order]: ...


class EventPublisher(Protocol):
    def publish(self, event: DomainEvent) -> None: ...


class NoopPublisher:
    def publish(self, event: DomainEvent) -> None:
        logger.debug("event dropped (no publisher wired): %s", event.event_type)


class LogPublisher:
    """Local stand-in for EventBridge/SQS."""

    def __init__(self) -> None:
        self.published: list[DomainEvent] = []

    def publish(self, event: DomainEvent) -> None:
        self.published.append(event)
        logger.info("event published: %s", event.event_type)


@dataclass(frozen=True, slots=True)
class LineInput:
    sku: str
    quantity: int
    unit_price: str


@dataclass(frozen=True, slots=True)
class CreateOrderCommand:
    customer_id: str
    currency: Currency
    lines: tuple[LineInput, ...] = ()


class OrderService:
    def __init__(
        self,
        repo: OrderRepo,
        *,
        projection: QueryRepo | None = None,
        publisher: EventPublisher | None = None,
        reader: CachedOrderReader | None = None,
    ) -> None:
        self._repo = repo
        self._projection = projection
        self._publisher = publisher or NoopPublisher()
        self._reader = reader

    @property
    def publisher(self) -> EventPublisher:
        return self._publisher

    def create(self, command: CreateOrderCommand) -> Order:
        order = Order(customer_id=command.customer_id, currency=command.currency)
        for line in command.lines:
            order.add_line(
                sku=line.sku,
                quantity=line.quantity,
                unit_price=Money.parse(line.unit_price, command.currency),
            )
        self._repo.save(order)
        self._project(order)
        return order

    def get(self, order_id: UUID) -> Order:
        if self._reader is None:
            return self._repo.get(order_id)
        cached = self._reader.get(str(order_id))
        if cached is not None:
            return Order.from_record(json.loads(cached))
        return self._repo.get(order_id)

    def list_customer_orders(
        self, customer_id: str, *, status: OrderStatus | None = None, limit: int = 50
    ) -> list[Order]:
        source = self._projection if self._projection is not None else self._repo
        return list(source.list_by_customer(customer_id, status=status, limit=limit))

    def place(self, order_id: UUID) -> Order:
        return self._transition(order_id, OrderStatus.PLACED)

    def cancel(self, order_id: UUID, reason: str | None = None) -> Order:
        return self._transition(order_id, OrderStatus.CANCELLED, reason=reason)

    def ship(self, order_id: UUID, carrier: str, tracking_code: str) -> Order:
        return self._transition(
            order_id, OrderStatus.SHIPPED, carrier=carrier, tracking_code=tracking_code
        )

    def _transition(self, order_id: UUID, target: OrderStatus, **event_fields: object) -> Order:
        order = self._repo.get(order_id)
        previous = order.status
        order.transition_to(target)

        if hasattr(self._repo, "update_status"):
            self._repo.update_status(order, previous=previous)  # type: ignore[attr-defined]
        else:
            self._repo.save(order, expected_version=order.version - 1)

        self._invalidate(order_id)
        self._project(order)
        self._publisher.publish(_event_for(order, previous=previous, **event_fields))
        return order

    def _project(self, order: Order) -> None:
        if self._projection is None:
            return
        try:
            self._projection.upsert_projection(order)
        except Exception:
            logger.exception(
                "read model projection failed, will be reconciled by batch job",
                extra={"order_id": str(order.order_id)},
            )

    def _invalidate(self, order_id: UUID) -> None:
        if self._reader is not None:
            self._reader.invalidate(str(order_id))


def _event_for(order: Order, *, previous: OrderStatus, **extra: object) -> DomainEvent:
    if order.status is OrderStatus.PLACED:
        total: Money = order.total
        return OrderPlaced(
            order_id=order.order_id,
            total_amount=str(total.amount),
            currency=order.currency.value,
        )
    if order.status is OrderStatus.CANCELLED:
        reason = extra.get("reason")
        return OrderCancelled(
            order_id=order.order_id, reason=str(reason) if reason is not None else None
        )
    if order.status is OrderStatus.SHIPPED:
        return OrderShipped(
            order_id=order.order_id,
            carrier=str(extra.get("carrier", "")),
            tracking_code=str(extra.get("tracking_code", "")),
        )
    return OrderStatusChanged(order_id=order.order_id, previous=previous, current=order.status)


def reconcile_projection(
    repo: OrderRepo,
    projection: QueryRepo,
    order_ids: list[UUID],
) -> tuple[int, int]:
    """Replay-safe reconciliation used by the recovery batch job."""
    synced = failed = 0
    for order_id in order_ids:
        try:
            projection.upsert_projection(repo.get(order_id))
            synced += 1
        except NotFoundError:
            failed += 1
        except Exception:
            logger.exception("reconcile failed", extra={"order_id": str(order_id)})
            failed += 1
    return synced, failed


def decimal_sum(values: list[Decimal]) -> Decimal:
    total = Decimal("0")
    for value in values:
        total += value
    return total
