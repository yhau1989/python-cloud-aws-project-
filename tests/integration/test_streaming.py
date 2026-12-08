"""Streaming, cached read-through and stats RPC tests."""

from __future__ import annotations

import asyncio
import json
from collections import namedtuple
from decimal import Decimal

import pytest

from orderflow.domain.enums import Currency, OrderStatus
from orderflow.grpc_api.orders_pb2 import ORDER_STATUS_PLACED, WatchOrdersRequest
from orderflow.grpc_api.servicer import OrderServicer
from orderflow.security.tokens import Role, TokenService
from orderflow.services.orders import CreateOrderCommand, LineInput, OrderService
from orderflow.storage.memory import InMemoryOrderRepository, InMemoryStatsRepository
from orderflow.storage.redis_cache import CachedOrderReader


class FakeRedis:
    def __init__(self) -> None:
        self.data: dict[str, str] = {}
        self.ttls: dict[str, int] = {}
        self.calls: list[str] = []

    def get(self, key: str) -> str | None:
        self.calls.append("get")
        return self.data.get(key)

    def set(self, key: str, value: str, ex: int | None = None) -> None:
        self.calls.append("set")
        self.data[key] = value
        if ex is not None:
            self.ttls[key] = ex

    def delete(self, *keys: str) -> int:
        return sum(1 for key in keys if self.data.pop(key, None) is not None)


class FakeContext:
    """Only the bits of ``grpc.aio.ServicerContext`` the servicer touches."""

    def __init__(self, active: int = 2, token: str = "") -> None:
        self._remaining = active
        self._token = token

    def is_active(self) -> bool:
        self._remaining -= 1
        return self._remaining > 0

    def invocation_metadata(self):
        if not self._token:
            return ()
        return (Metadata("authorization", f"Bearer {self._token}"),)


def build_service(**kwargs) -> tuple[OrderService, InMemoryOrderRepository]:
    repo = InMemoryOrderRepository()
    return OrderService(repo, **kwargs), repo


def make_order(service: OrderService, customer_id: str = "cust-1"):
    return service.create(
        CreateOrderCommand(
            customer_id=customer_id,
            currency=Currency.USD,
            lines=(LineInput(sku="SKU-1", quantity=2, unit_price="10.00"),),
        )
    )


class TestCachedRead:
    def test_get_populates_the_cache(self) -> None:
        redis = FakeRedis()
        repo = InMemoryOrderRepository()
        service = OrderService(
            repo, reader=CachedOrderReader(_cache(redis), lambda key: _load(repo, key))
        )
        order = make_order(service)

        redis.data.clear()
        redis.calls.clear()
        loaded = service.get(order.order_id)

        assert loaded.order_id == order.order_id
        assert "set" in redis.calls

    def test_second_get_is_served_from_cache(self) -> None:
        redis = FakeRedis()
        repo = InMemoryOrderRepository()
        loads: list[str] = []

        def load(key: str) -> str:
            loads.append(key)
            return _load(repo, key)

        service = OrderService(repo, reader=CachedOrderReader(_cache(redis), load))
        order = make_order(service)
        service.get(order.order_id)
        service.get(order.order_id)

        assert len(loads) == 1

    def test_transition_invalidates_the_cache(self) -> None:
        redis = FakeRedis()
        repo = InMemoryOrderRepository()
        service = OrderService(
            repo, reader=CachedOrderReader(_cache(redis), lambda key: _load(repo, key))
        )
        order = make_order(service)
        service.get(order.order_id)

        service.place(order.order_id)

        assert redis.data == {}
        assert service.get(order.order_id).status is OrderStatus.PLACED


def _cache(redis: FakeRedis):
    from orderflow.storage.redis_cache import RedisCache

    return RedisCache(redis)


def _load(repo: InMemoryOrderRepository, order_id: str) -> str:
    return json.dumps(repo.get(__import__("uuid").UUID(order_id)).to_record())


class FakeStats:
    def __init__(self) -> None:
        self.values: dict[tuple[str, str], Decimal] = {}
        self.statuses: dict[str, int] = {}

    def revenue(self, day: str, currency: str) -> Decimal:
        return self.values.get((day, currency), Decimal("0"))

    def status_counts_for_day(self, day: str) -> dict[str, int]:
        return self.statuses


SECRET = "test-secret-key-0123456789abcdef"


def context(tokens: TokenService, *, active: int = 2) -> FakeContext:
    return FakeContext(active=active, token=tokens.issue("tester", Role.VIEWER))


class TestDailyStats:
    def make_servicer(self, stats) -> tuple[OrderServicer, TokenService]:
        service, _ = build_service()
        tokens = TokenService(SECRET)
        return OrderServicer(service, tokens, stats=stats), tokens

    async def test_reports_revenue_and_statuses(self) -> None:
        from orderflow.grpc_api.orders_pb2 import GetDailyStatsRequest

        stats = FakeStats()
        stats.values[("2026-12-07", "USD")] = Decimal("1234.50")
        stats.statuses = {"placed": 12, "shipped": 3}
        servicer, tokens = self.make_servicer(stats)

        response = await servicer.GetDailyStats(
            GetDailyStatsRequest(day="2026-12-07"),
            context(tokens),  # type: ignore[arg-type]
        )

        assert response.revenue_by_currency["USD"] == "1234.50"
        assert dict(response.orders_by_status) == {"placed": 12, "shipped": 3}

    async def test_defaults_to_today(self) -> None:
        from datetime import UTC, datetime

        from orderflow.grpc_api.orders_pb2 import GetDailyStatsRequest

        servicer, tokens = self.make_servicer(FakeStats())
        response = await servicer.GetDailyStats(
            GetDailyStatsRequest(),
            context(tokens),  # type: ignore[arg-type]
        )
        assert response.day == datetime.now(UTC).date().isoformat()

    async def test_missing_stats_store_raises(self) -> None:
        from orderflow.domain.errors import DependencyError
        from orderflow.grpc_api.orders_pb2 import GetDailyStatsRequest

        service, _ = build_service()
        tokens = TokenService(SECRET)
        servicer = OrderServicer(service, tokens)
        with pytest.raises(DependencyError):
            await servicer.GetDailyStats(
                GetDailyStatsRequest(day="2026-12-07"),
                context(tokens),  # type: ignore[arg-type]
            )

    async def test_requires_a_token(self) -> None:
        from orderflow.domain.errors import AuthError
        from orderflow.grpc_api.orders_pb2 import GetDailyStatsRequest

        servicer, _ = self.make_servicer(FakeStats())
        with pytest.raises(AuthError):
            await servicer.GetDailyStats(
                GetDailyStatsRequest(day="2026-12-07"),
                FakeContext(),  # type: ignore[arg-type]
            )


class TestWatchOrders:
    def make_servicer(self) -> tuple[OrderServicer, OrderService, TokenService]:
        service, _ = build_service()
        tokens = TokenService(SECRET)
        return (
            OrderServicer(service, tokens, watch_poll_seconds=0.0),
            service,
            tokens,
        )

    async def test_streams_existing_orders(self) -> None:
        servicer, service, tokens = self.make_servicer()
        order = make_order(service)

        events = [
            event
            async for event in servicer.WatchOrders(
                WatchOrdersRequest(customer_id="cust-1"),
                context(tokens),  # type: ignore[arg-type]
            )
        ]

        assert len(events) == 1
        assert events[0].order_id == str(order.order_id)
        assert events[0].event_type == "order.status_changed"
        payload = json.loads(events[0].payload_json)
        assert payload["order_id"] == str(order.order_id)

    async def test_does_not_repeat_events(self) -> None:
        servicer, service, tokens = self.make_servicer()
        make_order(service)

        events = [
            event
            async for event in servicer.WatchOrders(
                WatchOrdersRequest(customer_id="cust-1"),
                context(tokens, active=4),  # type: ignore[arg-type]
            )
        ]

        assert len(events) == 1

    async def test_filters_by_status(self) -> None:
        servicer, service, tokens = self.make_servicer()
        order = make_order(service)
        service.place(order.order_id)
        make_order(service, customer_id="cust-1")

        events = [
            event
            async for event in servicer.WatchOrders(
                WatchOrdersRequest(customer_id="cust-1", since_status=ORDER_STATUS_PLACED),
                context(tokens),  # type: ignore[arg-type]
            )
        ]

        assert [event.order_id for event in events] == [str(order.order_id)]

    async def test_requires_customer_id(self) -> None:
        from orderflow.domain.errors import ValidationError

        servicer, _, tokens = self.make_servicer()
        with pytest.raises(ValidationError):
            async for _ in servicer.WatchOrders(
                WatchOrdersRequest(),
                context(tokens),  # type: ignore[arg-type]
            ):
                pass

    async def test_stops_when_context_inactive(self) -> None:
        servicer, service, tokens = self.make_servicer()
        make_order(service)

        # active=2 means: one poll loop, then is_active() flips to False.
        stream = servicer.WatchOrders(
            WatchOrdersRequest(customer_id="cust-1"),
            context(tokens, active=2),  # type: ignore[arg-type]
        )
        assert await anext(stream) is not None
        with pytest.raises(StopAsyncIteration):
            await asyncio.wait_for(anext(stream), timeout=1.0)


class TestMemoryStats:
    def test_revenue_and_skus_round_trip(self) -> None:
        stats = InMemoryStatsRepository()
        stats.add_revenue("USD", Decimal("10.00"), day="2026-12-07", orders=1)
        stats.add_revenue("USD", Decimal("5.00"), day="2026-12-07", orders=1)
        stats.record_sku_sales("2026-12-07", "SKU-1", 4)
        stats.record_sku_sales("2026-12-07", "SKU-2", 9)
        stats.flush()

        assert stats.revenue("2026-12-07", "USD") == Decimal("15.00")
        assert stats.order_count("2026-12-07", "USD") == 2
        assert stats.top_skus("2026-12-07", limit=1) == [("SKU-2", 9)]

    def test_reset_clears_everything(self) -> None:
        stats = InMemoryStatsRepository()
        stats.add_revenue("USD", Decimal("10.00"), day="2026-12-07", orders=1)
        stats.record_sku_sales("2026-12-07", "SKU-1", 4)
        stats.reset()

        assert stats.revenue("2026-12-07", "USD") == Decimal("0")
        assert stats.order_count("2026-12-07", "USD") == 0
        assert stats.top_skus("2026-12-07") == []


class Metadata(namedtuple("Metadata", "key value")):
    """grpc returns named tuples from invocation_metadata, not plain tuples."""

    __slots__ = ()
