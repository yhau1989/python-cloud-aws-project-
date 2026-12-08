"""In-memory adapters.

Used by the test suite, by ``--env local`` when you do not want Docker running,
and as a reference implementation when someone asks "what does the port actually
need to do?".
"""

from __future__ import annotations

import itertools
import threading
from collections import Counter, defaultdict
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

from orderflow.domain.enums import OrderStatus
from orderflow.domain.errors import ConflictError, NotFoundError
from orderflow.domain.order import Order


class InMemoryOrderRepository:
    """Stores detached snapshots, mirroring how a real DB serialises rows.

    Without the copy, callers would mutate the "persisted" aggregate in place and
    optimistic locking could never detect a conflict.
    """

    def __init__(self) -> None:
        self._orders: dict[UUID, dict[str, object]] = {}
        self._lock = threading.RLock()

    def save(self, order: Order, *, expected_version: int | None = None) -> None:
        with self._lock:
            current = self._orders.get(order.order_id)
            if expected_version is None:
                if current is not None:
                    raise ConflictError("order already exists", order_id=str(order.order_id))
            elif current is None or current["version"] != expected_version:
                raise ConflictError("order was modified concurrently", order_id=str(order.order_id))
            self._orders[order.order_id] = order.to_record()

    def get(self, order_id: UUID) -> Order:
        with self._lock:
            record = self._orders.get(order_id)
            if record is None:
                raise NotFoundError("order not found", order_id=str(order_id))
            return Order.from_record(dict(record))

    def exists(self, order_id: UUID) -> bool:
        with self._lock:
            return order_id in self._orders

    def count_by_status(self, since_days: int = 7) -> dict[str, int]:
        cutoff = (datetime.now(UTC) - timedelta(days=since_days)).isoformat()
        counts: Counter[str] = Counter()
        with self._lock:
            for record in self._orders.values():
                if str(record["created_at"]) >= cutoff:
                    counts[str(record["status"])] += 1
        return dict(counts)

    def list_by_customer(
        self, customer_id: str, *, status: OrderStatus | None = None, limit: int = 50
    ) -> Sequence[Order]:
        with self._lock:
            records = [dict(row) for row in self._orders.values()]
        rows = [Order.from_record(row) for row in records if row["customer_id"] == customer_id]
        if status is not None:
            rows = [o for o in rows if o.status is status]
        rows.sort(key=lambda o: o.updated_at, reverse=True)
        return rows[: max(1, min(limit, 200))]


class InMemoryCache:
    def __init__(self) -> None:
        self._data: dict[str, tuple[str, float]] = {}
        self._counters: dict[str, int] = defaultdict(int)
        self._lock = threading.Lock()

    def get(self, key: str) -> str | None:
        with self._lock:
            entry = self._data.get(key)
            if entry is None:
                return None
            value, expires_at = entry
            if expires_at and expires_at < datetime.now(UTC).timestamp():
                del self._data[key]
                return None
            return value

    def set(self, key: str, value: str, ttl_seconds: int) -> None:
        with self._lock:
            self._data[key] = (value, datetime.now(UTC).timestamp() + ttl_seconds)

    def delete(self, *keys: str) -> int:
        with self._lock:
            found = sum(1 for key in keys if self._data.pop(key, None) is not None)
            return found

    def incr(self, key: str, ttl_seconds: int) -> int:
        with self._lock:
            self._counters[key] += 1
            self._data.setdefault(key, (str(self._counters[key]), 0.0))
            return self._counters[key]


class InMemoryStatsRepository:
    def __init__(self) -> None:
        self._revenue: dict[tuple[str, str], Decimal] = defaultdict(lambda: Decimal("0"))
        self._orders: dict[tuple[str, str], int] = defaultdict(int)
        self._sku_counts: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
        self._status_counts: dict[tuple[str, str], int] = defaultdict(int)
        self._lock = threading.Lock()

    def add_revenue(self, currency: str, amount: Decimal, *, day: str, orders: int = 0) -> None:
        with self._lock:
            self._revenue[(day, currency)] += amount
            self._orders[(day, currency)] += orders

    def record_sku_sales(self, day: str, sku: str, quantity: int) -> None:
        with self._lock:
            self._sku_counts[day][sku] += quantity

    def top_skus(self, day: str, limit: int = 10) -> list[tuple[str, int]]:
        with self._lock:
            items = sorted(self._sku_counts[day].items(), key=lambda kv: (-kv[1], kv[0]))
        return items[:limit]

    def revenue(self, day: str, currency: str) -> Decimal:
        with self._lock:
            return self._revenue[(day, currency)]

    def order_count(self, day: str, currency: str) -> int:
        with self._lock:
            return self._orders[(day, currency)]

    def record_status_counts(self, day: str, counts: dict[str, int]) -> None:
        with self._lock:
            for status, count in counts.items():
                self._status_counts[(day, status)] += count

    def status_counts_for_day(self, day: str) -> dict[str, int]:
        with self._lock:
            return {
                status: count
                for (stat_day, status), count in self._status_counts.items()
                if stat_day == day
            }

    def flush(self) -> None:
        return None

    def reset(self) -> None:
        with self._lock:
            self._revenue.clear()
            self._orders.clear()
            self._sku_counts.clear()
            self._status_counts.clear()


class FakeDynamoTable:
    """Very small subset of boto3 Table used by unit tests without moto."""

    def __init__(self) -> None:
        self.items: dict[tuple[str, str], dict[str, object]] = {}
        self.put_calls = 0
        self.fail_with: Exception | None = None

    def put_item(self, Item: dict[str, object], **kwargs: object) -> dict[str, object]:
        if self.fail_with is not None:
            raise self.fail_with
        key = (str(Item["pk"]), str(Item["sk"]))
        condition = kwargs.get("ConditionExpression")
        existing = self.items.get(key)
        if condition == "attribute_not_exists(pk)" and existing is not None:
            raise _conditional_failure()
        if condition == "#v = :expected":
            expected = kwargs["ExpressionAttributeValues"][":expected"]  # type: ignore[index]
            if existing is None or existing["version"] != expected:
                raise _conditional_failure()
        self.items[key] = dict(Item)
        self.put_calls += 1
        return {}

    def get_item(self, Key: dict[str, str], **kwargs: object) -> dict[str, object]:
        if self.fail_with is not None:
            raise self.fail_with
        key = (Key["pk"], Key["sk"])
        item = self.items.get(key)
        if item is None:
            return {}
        if kwargs.get("ProjectionExpression") == "pk":
            return {"Item": {"pk": item["pk"]}}
        return {"Item": dict(item)}

    def query(self, **kwargs: object) -> dict[str, object]:
        if self.fail_with is not None:
            raise self.fail_with
        conditions = kwargs["KeyConditionExpression"]
        target = conditions.get_expression()["values"][1]  # customer key
        rows = [item for item in self.items.values() if item.get("gsi1pk") == target]
        if "FilterExpression" in kwargs:
            status = kwargs["ExpressionAttributeValues"][":status"]
            rows = [row for row in rows if row["status"] == status]
        rows.sort(key=lambda row: str(row.get("gsi1sk", "")), reverse=True)
        return {"Items": rows[: int(kwargs.get("Limit", 100))]}

    def update_item(self, **kwargs: object) -> dict[str, object]:
        if self.fail_with is not None:
            raise self.fail_with
        key = (str(kwargs["Key"]["pk"]), str(kwargs["Key"]["sk"]))  # type: ignore[index]
        item = self.items.get(key)
        old = kwargs["ExpressionAttributeValues"][":old"]  # type: ignore[index]
        if item is None or item["status"] != old:
            raise _conditional_failure()
        item["status"] = kwargs["ExpressionAttributeValues"][":new"]  # type: ignore[index]
        item["version"] = int(item["version"]) + 1  # type: ignore[arg-type]
        return {}


def _conditional_failure() -> Exception:
    from botocore.exceptions import ClientError

    return ClientError(
        {"Error": {"Code": "ConditionalCheckFailedException", "Message": "conflict"}},
        "PutItem",
    )


def id_sequence(prefix: str = "test") -> str:
    counter = itertools.count(1)
    return f"{prefix}-{next(counter)}"
