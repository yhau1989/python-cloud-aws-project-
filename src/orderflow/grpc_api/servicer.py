"""OrderService gRPC implementation.

Deliberately thin: it converts protobuf <-> domain and delegates. Business rules
live in ``orderflow.services.orders`` so REST and gRPC cannot drift.

Each RPC declares its permission via ``@authenticated(...)``.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from decimal import Decimal
from typing import Protocol
from uuid import UUID

import grpc

from orderflow.domain.enums import Currency, OrderStatus
from orderflow.domain.errors import DependencyError, NotFoundError, ValidationError
from orderflow.domain.events import OrderStatusChanged
from orderflow.domain.order import Order
from orderflow.grpc_api.auth import authenticated
from orderflow.grpc_api.orders_pb2 import (
    ORDER_STATUS_CANCELLED,
    ORDER_STATUS_DRAFT,
    ORDER_STATUS_PLACED,
    ORDER_STATUS_RESERVED,
    ORDER_STATUS_SHIPPED,
    BatchGetOrdersRequest,
    BatchGetOrdersResponse,
    DailyStats,
    GetDailyStatsRequest,
    GetOrderRequest,
    OrderEvent,
    OrderLine,
    WatchOrdersRequest,
)
from orderflow.grpc_api.orders_pb2 import Order as OrderProto
from orderflow.grpc_api.orders_pb2_grpc import OrderServiceServicer
from orderflow.security.tokens import Principal, TokenService
from orderflow.services.orders import OrderService

MAX_BATCH = 200
DEFAULT_WATCH_POLL_SECONDS = 5.0

_STATUS_TO_PROTO = {
    OrderStatus.DRAFT: ORDER_STATUS_DRAFT,
    OrderStatus.PLACED: ORDER_STATUS_PLACED,
    OrderStatus.RESERVED: ORDER_STATUS_RESERVED,
    OrderStatus.SHIPPED: ORDER_STATUS_SHIPPED,
    OrderStatus.CANCELLED: ORDER_STATUS_CANCELLED,
}
_PROTO_TO_STATUS = {value: key for key, value in _STATUS_TO_PROTO.items()}


class StatsRepository(Protocol):
    def revenue(self, day: str, currency: str) -> object: ...

    def status_counts_for_day(self, day: str) -> dict[str, int]: ...


def _money_str(value: object) -> str:
    """Aurora returns Decimal; formatting it here keeps a stray ``Decimal('1E+2')``
    from reaching a client that expects ``100.00``."""
    if isinstance(value, Decimal):
        return format(value, "f")
    return str(value)


def to_proto(order: Order) -> OrderProto:
    return OrderProto(
        order_id=str(order.order_id),
        customer_id=order.customer_id,
        status=_STATUS_TO_PROTO[order.status],
        currency=order.currency.value,
        total_amount=order.total.to_str(),
        lines=[
            OrderLine(
                sku=line.sku,
                quantity=line.quantity,
                unit_price=line.unit_price.to_str(),
                currency=line.unit_price.currency.value,
            )
            for line in order.lines
        ],
        version=order.version,
        created_at=order.created_at.isoformat(),
        updated_at=order.updated_at.isoformat(),
    )


class OrderServicer(OrderServiceServicer):
    def __init__(
        self,
        service: OrderService,
        tokens: TokenService,
        *,
        stats: StatsRepository | None = None,
        watch_poll_seconds: float = DEFAULT_WATCH_POLL_SECONDS,
    ) -> None:
        self.service = service
        self.tokens = tokens
        self.stats = stats
        self.watch_poll_seconds = watch_poll_seconds

    @authenticated("orders:read")
    async def GetOrder(
        self,
        request: GetOrderRequest,
        context: grpc.aio.ServicerContext,
        principal: Principal,
    ) -> OrderProto:
        return to_proto(self.service.get(parse_uuid(request.order_id, "order_id")))

    @authenticated("orders:read")
    async def BatchGetOrders(
        self,
        request: BatchGetOrdersRequest,
        context: grpc.aio.ServicerContext,
        principal: Principal,
    ) -> BatchGetOrdersResponse:
        page_size = request.page_size or MAX_BATCH
        if page_size > MAX_BATCH:
            raise ValidationError("page_size above the server ceiling", max_page_size=MAX_BATCH)
        if len(request.order_ids) > page_size:
            raise ValidationError(
                "batch exceeds page_size",
                requested=len(request.order_ids),
                page_size=page_size,
            )

        found: list[OrderProto] = []
        missing: list[str] = []
        for raw_id in request.order_ids:
            try:
                found.append(to_proto(self.service.get(parse_uuid(raw_id, "order_ids"))))
            except NotFoundError:
                missing.append(raw_id)
        return BatchGetOrdersResponse(orders=found, missing_ids=missing)

    @authenticated("orders:read")
    async def GetDailyStats(
        self,
        request: GetDailyStatsRequest,
        context: grpc.aio.ServicerContext,
        principal: Principal,
    ) -> DailyStats:
        if self.stats is None:
            raise DependencyError("stats store is not configured")
        day = request.day or datetime.now(UTC).date().isoformat()
        try:
            datetime.strptime(day, "%Y-%m-%d")
        except ValueError as exc:
            raise ValidationError("day must be ISO-8601 (YYYY-MM-DD)") from exc

        revenue = self.stats.revenue(day, Currency.USD.value)
        return DailyStats(
            day=day,
            orders_by_status=self.stats.status_counts_for_day(day),
            revenue_by_currency={Currency.USD.value: _money_str(revenue)},
        )

    @authenticated("orders:read")
    async def WatchOrders(
        self,
        request: WatchOrdersRequest,
        context: grpc.aio.ServicerContext,
        principal: Principal,
    ) -> AsyncIterator[OrderEvent]:
        """Server-streaming stub.

        In AWS this tails a Kinesis shard; locally it polls the read model so the
        streaming contract is exercised by the test suite.
        """
        if not request.customer_id:
            raise ValidationError("customer_id is required")

        seen: set[str] = set()
        wanted = _PROTO_TO_STATUS.get(request.since_status)
        while context.is_active():
            for order in self.service.list_customer_orders(request.customer_id, limit=100):
                if wanted is not None and order.status is not wanted:
                    continue
                key = f"{order.order_id}:{order.status.value}"
                if key in seen:
                    continue
                seen.add(key)
                event = OrderStatusChanged(order_id=order.order_id, current=order.status)
                yield OrderEvent(
                    event_id=str(event.event_id),
                    order_id=str(order.order_id),
                    event_type=event.event_type,
                    occurred_at=event.occurred_at.isoformat(),
                    payload_json=json.dumps(event.to_payload()).encode(),
                )
            await asyncio.sleep(self.watch_poll_seconds)


def parse_uuid(raw: str, field: str) -> UUID:
    try:
        return UUID(raw)
    except (ValueError, AttributeError, TypeError) as exc:
        raise ValidationError(f"{field} must be a UUID", field=field) from exc
