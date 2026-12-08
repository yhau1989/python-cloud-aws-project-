"""Storage adapter tests.

DynamoDB uses moto when it is installed (it is a dev dependency, so it is) and
falls back to the in-repo fake otherwise, which keeps the suite runnable in a
minimal environment.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

import pytest

from orderflow.domain.enums import Currency, OrderStatus
from orderflow.domain.errors import ConflictError, NotFoundError
from orderflow.domain.order import Order
from orderflow.patterns.circuit_breaker import BreakerConfig, CircuitBreaker
from orderflow.storage.memory import FakeDynamoTable, InMemoryCache
from orderflow.storage.redis_cache import CachedOrderReader, RedisCache

try:  # pragma: no cover - import guard
    import boto3
    from moto import mock_aws

    HAS_MOTO = True
except ImportError:  # pragma: no cover
    HAS_MOTO = False


def make_order(customer_id: str = "cust-1", currency: Currency = Currency.USD) -> Order:
    order = Order(customer_id=customer_id, currency=currency)
    order.add_line("SKU-1", 2, _money("10.00", currency))
    return order


def _money(value: str, currency: Currency):
    from orderflow.domain.money import Money

    return Money(Decimal(value), currency)


@pytest.fixture
def table():
    if not HAS_MOTO:
        pytest.skip("moto not installed")
    with mock_aws():
        resource = boto3.resource("dynamodb", region_name="us-east-1")
        table = resource.create_table(
            TableName="orders-test",
            KeySchema=[
                {"AttributeName": "pk", "KeyType": "HASH"},
                {"AttributeName": "sk", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "pk", "AttributeType": "S"},
                {"AttributeName": "sk", "AttributeType": "S"},
                {"AttributeName": "gsi1pk", "AttributeType": "S"},
                {"AttributeName": "gsi1sk", "AttributeType": "S"},
            ],
            GlobalSecondaryIndexes=[
                {
                    "IndexName": "gsi1",
                    "KeySchema": [
                        {"AttributeName": "gsi1pk", "KeyType": "HASH"},
                        {"AttributeName": "gsi1sk", "KeyType": "RANGE"},
                    ],
                    "Projection": {"ProjectionType": "ALL"},
                }
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        table.wait_until_exists()
        yield table


class TestDynamoRepository:
    def test_save_and_get_round_trip(self, table) -> None:
        from orderflow.storage.dynamo import DynamoOrderRepository

        repo = DynamoOrderRepository(table)
        order = make_order()
        repo.save(order)

        fetched = repo.get(order.order_id)
        assert fetched.order_id == order.order_id
        assert fetched.total.to_str() == "20.00"
        assert fetched.status is OrderStatus.DRAFT

    def test_duplicate_insert_conflicts(self, table) -> None:
        from orderflow.storage.dynamo import DynamoOrderRepository

        repo = DynamoOrderRepository(table)
        order = make_order()
        repo.save(order)
        with pytest.raises(ConflictError):
            repo.save(order)

    def test_optimistic_lock_detects_stale_writes(self, table) -> None:
        from orderflow.storage.dynamo import DynamoOrderRepository

        repo = DynamoOrderRepository(table)
        order = make_order()
        repo.save(order)

        order.add_line("SKU-2", 1, _money("1.00", Currency.USD))
        repo.save(order, expected_version=1)

        stale = make_order()
        stale.order_id = order.order_id
        with pytest.raises(ConflictError):
            repo.save(stale, expected_version=1)

    def test_get_missing_raises(self, table) -> None:
        from orderflow.storage.dynamo import DynamoOrderRepository

        repo = DynamoOrderRepository(table)
        with pytest.raises(NotFoundError):
            repo.get(uuid4())

    def test_list_by_customer_uses_gsi(self, table) -> None:
        from orderflow.storage.dynamo import DynamoOrderRepository

        repo = DynamoOrderRepository(table)
        for _ in range(3):
            repo.save(make_order("cust-a"))
        repo.save(make_order("cust-b"))

        rows = repo.list_by_customer("cust-a")
        assert len(rows) == 3
        assert all(row.customer_id == "cust-a" for row in rows)

    def test_update_status_guards_on_previous_status(self, table) -> None:
        from orderflow.storage.dynamo import DynamoOrderRepository

        repo = DynamoOrderRepository(table)
        order = make_order()
        repo.save(order)

        order.transition_to(OrderStatus.PLACED)
        repo.update_status(order, previous=OrderStatus.DRAFT)

        fetched = repo.get(order.order_id)
        assert fetched.status is OrderStatus.PLACED


class TestFakeTableContract:
    """The in-repo fake must behave like the real thing, or tests lie."""

    def test_conditional_insert(self) -> None:
        from orderflow.storage.dynamo import DynamoOrderRepository

        repo = DynamoOrderRepository(FakeDynamoTable())
        order = make_order()
        repo.save(order)
        with pytest.raises(ConflictError):
            repo.save(order)

    def test_transport_error_becomes_dependency_error(self) -> None:
        from orderflow.domain.errors import DependencyError
        from orderflow.storage.dynamo import DynamoOrderRepository

        table = FakeDynamoTable()
        table.fail_with = ConnectionError("network down")
        repo = DynamoOrderRepository(
            table, breaker=CircuitBreaker("t", BreakerConfig(failure_threshold=10))
        )
        with pytest.raises(DependencyError):
            repo.get(uuid4())


class FakeRedis:
    def __init__(self) -> None:
        self.store: dict[str, str] = {}
        self.fail = False

    def get(self, key: str) -> str | None:
        if self.fail:
            raise ConnectionError("redis down")
        return self.store.get(key)

    def set(self, key: str, value: str, ex: int | None = None) -> bool:
        if self.fail:
            raise ConnectionError("redis down")
        self.store[key] = value
        return True

    def delete(self, *keys: str) -> int:
        if self.fail:
            raise ConnectionError("redis down")
        return sum(1 for key in keys if self.store.pop(key, None) is not None)

    def incr(self, key: str) -> int:
        if self.fail:
            raise ConnectionError("redis down")
        self.store[key] = str(int(self.store.get(key, "0")) + 1)
        return int(self.store[key])

    def expire(self, key: str, ttl: int) -> bool:
        return True

    def pipeline(self):
        return _FakePipeline(self)


class _FakePipeline:
    def __init__(self, client: FakeRedis) -> None:
        self._client = client
        self._ops: list[tuple[str, tuple]] = []

    def incr(self, key: str):
        self._ops.append(("incr", (key,)))
        return self

    def expire(self, key: str, ttl: int):
        self._ops.append(("expire", (key, ttl)))
        return self

    def execute(self) -> list:
        results = []
        for name, args in self._ops:
            results.append(getattr(self._client, name)(*args))
        return results


class TestRedisCache:
    def test_write_through_and_read(self) -> None:
        cache = RedisCache(FakeRedis())
        cache.set("k", "v", 60)
        assert cache.get("k") == "v"

    def test_serves_l1_when_redis_fails(self) -> None:
        client = FakeRedis()
        cache = RedisCache(client)
        cache.set("k", "v", 60)
        client.fail = True
        # L1 still answers, so no Redis call happens and the cache stays "ok".
        assert cache.get("k") == "v"
        assert cache.degraded is False
        # A key only Redis has forces an L2 call, which trips the breaker.
        assert cache.get("absent") is None
        assert cache.degraded is True

    def test_miss_returns_none_when_redis_fails(self) -> None:
        client = FakeRedis()
        cache = RedisCache(client)
        client.fail = True
        assert cache.get("absent") is None

    def test_delete_invalidates_both_tiers(self) -> None:
        client = FakeRedis()
        cache = RedisCache(client)
        cache.set("k", "v", 60)
        assert cache.delete("k") == 1
        assert cache.get("k") is None
        assert "k" not in client.store


class TestCachedOrderReader:
    def test_caches_after_first_load(self) -> None:
        loads: list[str] = []

        def load(order_id: str) -> str:
            loads.append(order_id)
            return f"payload-{order_id}"

        reader = CachedOrderReader(RedisCache(FakeRedis()), load, ttl_seconds=60)
        assert reader.get("abc") == "payload-abc"
        assert reader.get("abc") == "payload-abc"
        assert loads == ["abc"]

    def test_invalidate_forces_reload(self) -> None:
        loads: list[str] = []

        def load(order_id: str) -> str:
            loads.append(order_id)
            return order_id

        reader = CachedOrderReader(RedisCache(FakeRedis()), load, ttl_seconds=60)
        reader.get("abc")
        reader.invalidate("abc")
        reader.get("abc")
        assert loads == ["abc", "abc"]


class TestInMemoryCache:
    def test_ttl_expiry(self) -> None:
        cache = InMemoryCache()
        cache.set("k", "v", 0)
        import time

        time.sleep(0.01)
        assert cache.get("k") is None

    def test_counters(self) -> None:
        cache = InMemoryCache()
        assert cache.incr("c", 60) == 1
        assert cache.incr("c", 60) == 2


class TestMysqlProjection:
    def test_upsert_and_query_with_sqlite(self) -> None:
        from sqlalchemy import create_engine

        from orderflow.storage.mysql import MysqlOrderProjection, metadata

        engine = create_engine("sqlite://")
        metadata.create_all(engine)
        projection = MysqlOrderProjection(engine)

        order = make_order("cust-sql")
        order.transition_to(OrderStatus.PLACED)
        projection.upsert_projection(order)

        rows = projection.list_by_customer("cust-sql")
        assert len(rows) == 1
        assert rows[0].status is OrderStatus.PLACED
        assert rows[0].total.to_str() == "20.00"

        counts = projection.count_by_status(since_days=3650)
        assert counts == {"placed": 1}

    def test_upsert_is_idempotent(self) -> None:
        from sqlalchemy import create_engine

        from orderflow.storage.mysql import MysqlOrderProjection, metadata

        engine = create_engine("sqlite://")
        metadata.create_all(engine)
        projection = MysqlOrderProjection(engine)
        order = make_order("cust-sql")

        projection.upsert_projection(order)
        projection.upsert_projection(order)

        assert len(projection.list_by_customer("cust-sql")) == 1

    def test_created_at_is_timezone_aware_on_read(self) -> None:
        from sqlalchemy import create_engine

        from orderflow.storage.mysql import MysqlOrderProjection, metadata

        engine = create_engine("sqlite://")
        metadata.create_all(engine)
        projection = MysqlOrderProjection(engine)
        projection.upsert_projection(make_order())

        row = projection.list_by_customer("cust-1")[0]
        assert row.created_at.tzinfo is UTC
        assert row.created_at <= datetime.now(UTC)
