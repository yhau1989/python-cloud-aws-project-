"""S3-triggered ingest Lambda.

Flow
  1. S3 ObjectCreated -> this handler
  2. stream the object, validate each record
  3. write accepted orders in DynamoDB batches (25 per BatchWriteItem)
  4. emit a summary to CloudWatch and re-queue rejects to the DLQ prefix

Idempotency: the S3 event carries ``eTag``; a marker item in DynamoDB keyed by
``INGEST#<key>#<etag>`` short-circuits duplicate deliveries, which S3 at-least-once
delivery makes a real case, not a theoretical one.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import UTC, datetime
from typing import Any
from urllib.parse import unquote_plus

logger = logging.getLogger()
logger.setLevel(logging.INFO)

BATCH_SIZE = 25
MAX_OBJECT_BYTES = 512 * 1024 * 1024


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    import boto3

    from orderflow.ingest.reader import ParseReport, batched, iter_records
    from orderflow.ingest.validator import RecordInvalid, parse_order

    settings = _settings()
    s3 = boto3.client("s3")
    dynamodb = boto3.resource("dynamodb", region_name=settings["region"])
    table = dynamodb.Table(settings["table"])

    results: list[dict[str, Any]] = []
    for record in event.get("Records", []):
        bucket = record["s3"]["bucket"]["name"]
        key = unquote_plus(record["s3"]["object"]["key"])
        etag = str(record["s3"]["object"].get("eTag", "")).strip('"')

        if _already_ingested(table, key, etag):
            logger.info("skipping duplicate delivery", extra={"key": key, "etag": etag})
            results.append({"key": key, "skipped": True})
            continue

        head = s3.head_object(Bucket=bucket, Key=key)
        size = int(head["ContentLength"])
        if size > MAX_OBJECT_BYTES:
            _send_to_dlq(s3, settings, bucket, key, "object exceeds size limit")
            results.append({"key": key, "error": "too_large"})
            continue

        body = s3.get_object(Bucket=bucket, Key=key)["Body"]
        report = ParseReport()
        rejects: list[dict[str, Any]] = []

        def _accepted(
            stream: Any = body,
            parse_report: ParseReport = report,
            reject_list: list[dict[str, Any]] = rejects,
            source_bucket: str = bucket,
            source_key: str = key,
        ) -> Any:
            for raw in iter_records(stream, report=parse_report):
                try:
                    order = parse_order(raw)
                except RecordInvalid as exc:
                    reject_list.append({"record": raw.get("order_id"), "error": str(exc)})
                    continue
                yield _order_item(order, source_bucket, source_key)

        written = 0
        for chunk in batched(_accepted(), BATCH_SIZE):
            written += _batch_write(table, chunk)
        rejected = report.rejected + len(rejects)

        if rejects:
            _send_to_dlq(s3, settings, bucket, f"{key}.rejects", json.dumps(rejects[:1000]))
        _mark_ingested(table, key, etag, written, rejected)

        summary = {
            "key": key,
            "parsed": report.parsed,
            "written": written,
            "rejected": rejected,
            "errors": report.errors[:10],
        }
        logger.info("ingest summary %s", json.dumps(summary))
        results.append(summary)

    return {"processed": len(results), "results": results}


def _order_item(order: Any, bucket: str, key: str) -> dict[str, Any]:
    """Map a validated ingest record onto the DynamoDB item shape.

    Ingested orders are born ``placed``: they come from an upstream system that has
    already accepted them, so there is no draft phase to replay.
    """
    now = datetime.now(UTC).isoformat()
    return {
        "pk": f"ORDER#{order.order_id}",
        "sk": "META",
        "order_id": order.order_id,
        "customer_id": order.customer_id,
        "status": "placed",
        "currency": order.currency.value,
        "total_amount": str(order.total),
        "lines": [
            {
                "sku": line.sku,
                "quantity": line.quantity,
                "unit_price": str(line.unit_price),
                "currency": line.currency.value,
            }
            for line in order.lines
        ],
        "version": 1,
        "created_at": now,
        "updated_at": now,
        "gsi1pk": f"CUSTOMER#{order.customer_id}",
        "gsi1sk": now,
        "source": f"s3://{bucket}/{key}",
    }


def _settings() -> dict[str, str]:
    return {
        "table": os.environ.get("ORDERFLOW_DYNAMO_TABLE", "orderflow-orders"),
        "region": os.environ.get("AWS_REGION", "us-east-1"),
        "dlq_bucket": os.environ.get("ORDERFLOW_DLQ_BUCKET", ""),
        "raw_prefix": os.environ.get("ORDERFLOW_RAW_PREFIX", "raw/"),
    }


def _batch_write(table: Any, items: list[dict[str, Any]]) -> int:
    with table.batch_writer(overwrite_by_pkeys=["pk", "sk"]) as batch:
        for item in items:
            batch.put_item(Item=item)
    return len(items)


def _already_ingested(table: Any, key: str, etag: str) -> bool:
    response = table.get_item(
        Key={"pk": f"INGEST#{key}#{etag}", "sk": "MARKER"}, ConsistentRead=True
    )
    return "Item" in response


def _mark_ingested(table: Any, key: str, etag: str, written: int, rejected: int) -> None:
    table.put_item(
        Item={
            "pk": f"INGEST#{key}#{etag}",
            "sk": "MARKER",
            "written": written,
            "rejected": rejected,
            "completed_at": datetime.now(UTC).isoformat(),
            "ttl": int(datetime.now(UTC).timestamp()) + 90 * 24 * 3600,
        }
    )


def _send_to_dlq(s3: Any, settings: dict[str, str], bucket: str, key: str, payload: str) -> None:
    target = settings["dlq_bucket"] or bucket
    s3.put_object(
        Bucket=target,
        Key=f"rejects/{datetime.now(UTC):%Y/%m/%d}/{key.split('/')[-1]}.rejects.json",
        Body=payload.encode(),
        ContentType="application/json",
        ServerSideEncryption="AES256",
    )
