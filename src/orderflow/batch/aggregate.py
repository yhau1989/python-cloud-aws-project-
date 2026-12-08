"""Offline aggregation over the ingest history (Big Data workflow).

Runs as a container image on ECS Fargate, triggered daily by EventBridge. Chosen
over a single huge Lambda because the job streams tens of GB and needs >15 min.

Shape of the job:
  scan (paginated, parallel-ready) -> map (per-day aggregates) -> combine
  -> write a per-day JSON summary to S3 + upsert the Aurora aggregate rows

The scan is deliberately partitioned by ``created_at`` day so a re-run for a
single day is a bounded, cheap operation.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
from collections import defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

logger = logging.getLogger("orderflow.batch")


@dataclass(slots=True)
class DayAggregate:
    day: str
    orders: int = 0
    revenue: dict[str, Decimal] = field(default_factory=lambda: defaultdict(Decimal))
    orders_by_currency: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    sku_units: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    status_counts: dict[str, int] = field(default_factory=lambda: defaultdict(int))

    def add(self, item: dict[str, Any]) -> None:
        self.orders += 1
        status = str(item.get("status", "unknown"))
        self.status_counts[status] += 1
        currency = str(item.get("currency", "USD"))
        self.revenue[currency] += Decimal(str(item.get("total_amount", "0")))
        self.orders_by_currency[currency] += 1
        for line in item.get("lines", []):
            self.sku_units[str(line.get("sku", "?"))] += int(line.get("quantity", 0))

    def to_dict(self) -> dict[str, Any]:
        return {
            "day": self.day,
            "orders": self.orders,
            "revenue": {currency: str(value) for currency, value in self.revenue.items()},
            "status_counts": dict(self.status_counts),
            "top_skus": sorted(self.sku_units.items(), key=lambda kv: (-kv[1], kv[0]))[:20],
        }

    def merge(self, other: DayAggregate) -> None:
        self.orders += other.orders
        for currency, amount in other.revenue.items():
            self.revenue[currency] += amount
        for currency, count in other.orders_by_currency.items():
            self.orders_by_currency[currency] += count
        for sku, units in other.sku_units.items():
            self.sku_units[sku] += units
        for status, count in other.status_counts.items():
            self.status_counts[status] += count


def day_of(item: dict[str, Any]) -> str:
    created = str(item.get("created_at", ""))
    return created[:10] or "unknown"


def map_items(items: Iterable[dict[str, Any]]) -> dict[str, DayAggregate]:
    aggregates: dict[str, DayAggregate] = {}
    for item in items:
        day = day_of(item)
        aggregate = aggregates.get(day)
        if aggregate is None:
            aggregate = DayAggregate(day=day)
            aggregates[day] = aggregate
        aggregate.add(item)
    return aggregates


def combine(
    left: dict[str, DayAggregate], right: dict[str, DayAggregate]
) -> dict[str, DayAggregate]:
    """Associative merge, which is what lets the map phase be sharded."""
    for day, other in right.items():
        current = left.get(day)
        if current is None:
            left[day] = other
            continue
        current.merge(other)
    return left


def scan_orders(table: Any, *, start: str, end: str) -> Iterator[dict[str, Any]]:
    """Yield orders whose ``created_at`` falls in ``[start, end]``.

    A Scan is the right trade-off here: the write side is keyed by order id, so
    there is no day partition to Query. Scanned volume is bounded by running the
    job daily over one day at a time rather than over the whole table.
    """
    kwargs: dict[str, Any] = {
        "FilterExpression": "created_at BETWEEN :start AND :end",
        "ExpressionAttributeValues": {":start": start, ":end": end},
    }
    scanned = 0
    while True:
        response = table.scan(**kwargs)
        for item in response.get("Items", []):
            scanned += 1
            yield item
        last_key = response.get("LastEvaluatedKey")
        if not last_key:
            break
        kwargs["ExclusiveStartKey"] = last_key
    logger.info("scan complete", extra={"scanned": scanned})


def run(
    *,
    table: Any,
    stats: Any,
    s3: Any,
    bucket: str,
    prefix: str,
    day: str | None = None,
) -> dict[str, Any]:
    target_day = day or (datetime.now(UTC).date() - timedelta(days=1)).isoformat()
    start = f"{target_day}T00:00:00"
    end = f"{target_day}T23:59:59.999999"

    aggregates = map_items(scan_orders(table, start=start, end=end))
    aggregate = aggregates.get(target_day) or DayAggregate(day=target_day)

    payload = aggregate.to_dict()
    key = f"{prefix}days/{target_day}/summary.json"
    s3.put_object(
        Bucket=bucket,
        Key=key,
        Body=json.dumps(payload).encode(),
        ContentType="application/json",
        ServerSideEncryption="AES256",
    )

    for currency, amount in aggregate.revenue.items():
        stats.add_revenue(
            currency, amount, day=target_day, orders=aggregate.orders_by_currency[currency]
        )
    if not aggregate.revenue:
        # An empty day still needs a row so the dashboard shows a zero instead of
        # carrying the previous day's number forward.
        stats.add_revenue("USD", Decimal("0"), day=target_day, orders=0)
    for sku, units in aggregate.sku_units.items():
        stats.record_sku_sales(target_day, sku, units)
    stats.record_status_counts(target_day, dict(aggregate.status_counts))
    stats.flush()

    result = {
        "day": target_day,
        "orders": aggregate.orders,
        "output": f"s3://{bucket}/{key}",
    }
    logger.info("aggregate written %s", json.dumps(result))
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="orderflow daily aggregation")
    parser.add_argument("--day", help="ISO date to aggregate (default: yesterday)")
    parser.add_argument("--bucket", default=os.environ.get("ORDERFLOW_INGEST_BUCKET", ""))
    parser.add_argument(
        "--prefix", default=os.environ.get("ORDERFLOW_AGGREGATE_PREFIX", "aggregates/")
    )
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    import boto3

    settings = _settings()
    dynamodb = boto3.resource("dynamodb", region_name=settings["region"])
    table = dynamodb.Table(settings["table"])
    s3 = boto3.client("s3")

    from orderflow.storage.mysql import MysqlOrderProjection, build_engine

    stats = MysqlOrderProjection(build_engine(settings["db_url"]))
    result = run(
        table=table,
        stats=stats,
        s3=s3,
        bucket=args.bucket or settings["bucket"],
        prefix=args.prefix,
        day=args.day,
    )
    print(json.dumps(result))
    return 0


def _settings() -> dict[str, str]:
    return {
        "region": os.environ.get("AWS_REGION", "us-east-1"),
        "table": os.environ.get("ORDERFLOW_DYNAMO_TABLE", "orderflow-orders"),
        "bucket": os.environ.get("ORDERFLOW_INGEST_BUCKET", "orderflow-ingest"),
        "db_url": os.environ.get(
            "ORDERFLOW_DB_URL", "mysql+pymysql://orderflow:orderflow@127.0.0.1:3306/orderflow"
        ),
    }


if __name__ == "__main__":
    raise SystemExit(main())
