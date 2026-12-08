"""Domain events.

Events are plain data so they can be serialised into EventBridge/CloudWatch or
pushed onto an SQS DLQ without importing any AWS SDK here.

``event_type`` is an explicit wire identifier, not the class name: consumers key
their routing rules on it, so it must survive a class rename.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any, ClassVar
from uuid import UUID, uuid4

from orderflow.domain.enums import OrderStatus

EVENT_VERSION = 1


@dataclass(frozen=True, slots=True)
class DomainEvent:
    order_id: UUID
    event_id: UUID = field(default_factory=uuid4)
    occurred_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    version: int = EVENT_VERSION

    event_type: ClassVar[str] = "order.unknown"

    def to_payload(self) -> dict[str, Any]:
        data = asdict(self)
        data["event_type"] = self.event_type
        data["order_id"] = str(self.order_id)
        data["event_id"] = str(self.event_id)
        data["occurred_at"] = self.occurred_at.isoformat()
        return data


@dataclass(frozen=True, slots=True)
class OrderPlaced(DomainEvent):
    event_type: ClassVar[str] = "order.placed"

    total_amount: str = "0"
    currency: str = "USD"


@dataclass(frozen=True, slots=True)
class OrderCancelled(DomainEvent):
    event_type: ClassVar[str] = "order.cancelled"

    reason: str | None = None


@dataclass(frozen=True, slots=True)
class OrderShipped(DomainEvent):
    event_type: ClassVar[str] = "order.shipped"

    carrier: str = ""
    tracking_code: str = ""


@dataclass(frozen=True, slots=True)
class OrderStatusChanged(DomainEvent):
    event_type: ClassVar[str] = "order.status_changed"

    previous: OrderStatus = OrderStatus.DRAFT
    current: OrderStatus = OrderStatus.DRAFT
