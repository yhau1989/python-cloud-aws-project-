"""DynamoDB single-table adapter.

Access patterns (single table, ``pk``/``sk``):
  1. get order by id          -> pk=ORDER#<id>, sk=META
  2. list orders by customer  -> GSI-1: gsi1pk=CUSTOMER#<id>, gsi1sk=updated_at
  3. optimistic concurrency   -> ConditionExpression on ``version``

Numbers are stored as strings to avoid float rounding on Decimal values.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

from orderflow.domain.enums import OrderStatus
from orderflow.domain.errors import ConflictError, DependencyError, NotFoundError
from orderflow.domain.order import Order
from orderflow.patterns.circuit_breaker import CircuitBreaker
from orderflow.patterns.resilience import RetryExhausted, RetryPolicy, call_with_retry


class DynamoOrderRepository:
    def __init__(
        self,
        table: Any,
        *,
        breaker: CircuitBreaker | None = None,
        policy: RetryPolicy | None = None,
    ) -> None:
        self._table = table
        self._breaker = breaker or CircuitBreaker("dynamodb")
        self._policy = policy or RetryPolicy(attempts=3, base_delay=0.02, max_delay=0.5)

    def _call(self, fn: Any) -> Any:
        try:
            return self._breaker.call(lambda: call_with_retry(fn, self._policy))
        except RetryExhausted as exc:
            raise DependencyError(
                "dynamodb unavailable after retries", reason=str(exc.last)
            ) from exc.last
        except (ClientError, ConnectionError, TimeoutError) as exc:
            raise DependencyError("dynamodb call failed", reason=str(exc)) from exc

    def save(self, order: Order, *, expected_version: int | None = None) -> None:
        item = order.to_record()
        item["gsi1pk"] = f"CUSTOMER#{order.customer_id}"
        item["gsi1sk"] = str(item["updated_at"])

        kwargs: dict[str, Any] = {"Item": item}
        if expected_version is None:
            kwargs["ConditionExpression"] = "attribute_not_exists(pk)"
        else:
            kwargs["ConditionExpression"] = "#v = :expected"
            kwargs["ExpressionAttributeNames"] = {"#v": "version"}
            kwargs["ExpressionAttributeValues"] = {":expected": expected_version}

        try:
            self._call(lambda: self._table.put_item(**kwargs))
        except DependencyError as exc:
            if "ConditionalCheckFailed" in str(exc.details.get("reason", "")):
                raise ConflictError(
                    "order was modified concurrently",
                    order_id=str(order.order_id),
                    expected_version=expected_version,
                ) from exc
            raise

    def get(self, order_id: UUID) -> Order:
        response = self._call(
            lambda: self._table.get_item(Key={"pk": f"ORDER#{order_id}", "sk": "META"})
        )
        item = response.get("Item")
        if not item:
            raise NotFoundError("order not found", order_id=str(order_id))
        return Order.from_record(item)

    def exists(self, order_id: UUID) -> bool:
        response = self._call(
            lambda: self._table.get_item(
                Key={"pk": f"ORDER#{order_id}", "sk": "META"},
                ProjectionExpression="pk",
            )
        )
        return "Item" in response

    def list_by_customer(
        self, customer_id: str, *, status: OrderStatus | None = None, limit: int = 50
    ) -> Sequence[Order]:
        limit = max(1, min(limit, 200))
        kwargs: dict[str, Any] = {
            "IndexName": "gsi1",
            "KeyConditionExpression": Key("gsi1pk").eq(f"CUSTOMER#{customer_id}"),
            "ScanIndexForward": False,
            "Limit": limit,
        }
        if status is not None:
            kwargs["FilterExpression"] = "#s = :status"
            kwargs["ExpressionAttributeNames"] = {"#s": "status"}
            kwargs["ExpressionAttributeValues"] = {":status": status.value}

        response = self._call(lambda: self._table.query(**kwargs))
        return [Order.from_record(item) for item in response.get("Items", [])]

    def update_status(self, order: Order, *, previous: OrderStatus) -> None:
        """Guard the write with the previous status so two operators cannot race."""
        try:
            self._call(
                lambda: self._table.update_item(
                    Key={"pk": f"ORDER#{order.order_id}", "sk": "META"},
                    UpdateExpression="SET #s = :new, updated_at = :ts, #v = #v + :one",
                    ConditionExpression="#s = :old",
                    ExpressionAttributeNames={"#s": "status", "#v": "version"},
                    ExpressionAttributeValues={
                        ":new": order.status.value,
                        ":old": previous.value,
                        ":ts": datetime.now(UTC).isoformat(),
                        ":one": 1,
                    },
                )
            )
        except DependencyError as exc:
            if "ConditionalCheckFailed" in str(exc.details.get("reason", "")):
                raise ConflictError(
                    "status changed underneath us", order_id=str(order.order_id)
                ) from exc
            raise
