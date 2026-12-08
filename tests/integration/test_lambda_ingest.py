"""S3 ingest Lambda tests.

boto3 is replaced with a small in-memory double so the handler can be exercised
end to end: event shape, idempotency markers, batching, DLQ routing.
"""

from __future__ import annotations

import io
import json
import sys
import types

import pytest

from orderflow.ingest import lambda_handler


class FakeS3:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.puts: list[dict[str, object]] = []

    def head_object(self, Bucket: str, Key: str) -> dict[str, object]:
        return {"ContentLength": len(self.objects[f"{Bucket}/{Key}"])}

    def get_object(self, Bucket: str, Key: str) -> dict[str, object]:
        return {"Body": io.BytesIO(self.objects[f"{Bucket}/{Key}"])}

    def put_object(self, **kwargs: object) -> None:
        self.puts.append(kwargs)


class FakeBatchWriter:
    def __init__(self, sink: list[dict[str, object]]) -> None:
        self._sink = sink

    def __enter__(self) -> FakeBatchWriter:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def put_item(self, Item: dict[str, object]) -> None:
        self._sink.append(Item)


class FakeTable:
    def __init__(self) -> None:
        self.items: dict[tuple[str, str], dict[str, object]] = {}
        self.written: list[dict[str, object]] = []

    def get_item(self, Key: dict[str, str], ConsistentRead: bool = False) -> dict[str, object]:
        item = self.items.get((Key["pk"], Key["sk"]))
        return {"Item": item} if item else {}

    def put_item(self, Item: dict[str, object]) -> None:
        self.items[(str(Item["pk"]), str(Item["sk"]))] = Item

    def batch_writer(self, overwrite_by_pkeys: list[str]) -> FakeBatchWriter:
        return FakeBatchWriter(self.written)


@pytest.fixture
def aws(monkeypatch):
    s3 = FakeS3()
    table = FakeTable()

    def fake_resource(name: str, region_name: str | None = None):
        class Res:
            def Table(self, _name: str) -> FakeTable:
                return table

        return Res()

    boto3_stub = types.SimpleNamespace(client=lambda *_a, **_k: s3, resource=fake_resource)
    monkeypatch.setitem(sys.modules, "boto3", boto3_stub)
    monkeypatch.setenv("ORDERFLOW_DLQ_BUCKET", "dlq-bucket")
    return s3, table


def event(key: str, etag: str = "abc123", bucket: str = "raw-bucket") -> dict[str, object]:
    return {
        "Records": [
            {
                "s3": {
                    "bucket": {"name": bucket},
                    "object": {"key": key, "eTag": etag},
                }
            }
        ]
    }


def record(order_id: str = "11111111-1111-1111-1111-111111111111", **overrides: object):
    payload: dict[str, object] = {
        "order_id": order_id,
        "customer_id": "cust-1",
        "currency": "USD",
        "lines": [{"sku": "SKU-1", "quantity": 2, "unit_price": "10.00"}],
    }
    payload.update(overrides)
    return payload


def upload(s3: FakeS3, key: str, *payloads: object) -> None:
    body = "\n".join(json.dumps(p) for p in payloads).encode()
    s3.objects[f"raw-bucket/{key}"] = body


class TestHappyPath:
    def test_writes_orders_and_returns_summary(self, aws) -> None:
        s3, table = aws
        upload(s3, "in/batch-1.jsonl", record())

        result = lambda_handler.handler(event("in/batch-1.jsonl"), None)

        assert result["processed"] == 1
        summary = result["results"][0]
        assert summary["written"] == 1
        assert summary["rejected"] == 0
        assert table.written[0]["order_id"] == "11111111-1111-1111-1111-111111111111"

    def test_marks_item_as_placed_with_source(self, aws) -> None:
        s3, table = aws
        upload(s3, "in/batch-1.jsonl", record())
        lambda_handler.handler(event("in/batch-1.jsonl"), None)

        item = table.written[0]
        assert item["status"] == "placed"
        assert item["source"] == "s3://raw-bucket/in/batch-1.jsonl"
        assert item["gsi1pk"] == "CUSTOMER#cust-1"
        assert item["total_amount"] == "20.00"

    def test_batches_in_groups_of_25(self, aws) -> None:
        s3, table = aws
        payloads = [record(f"{i:08d}-1111-1111-1111-111111111111") for i in range(1, 61)]
        upload(s3, "in/big.jsonl", *payloads)

        result = lambda_handler.handler(event("in/big.jsonl"), None)
        assert result["results"][0]["written"] == 60
        assert len(table.written) == 60

    def test_writes_idempotency_marker(self, aws) -> None:
        s3, table = aws
        upload(s3, "in/batch-1.jsonl", record())
        lambda_handler.handler(event("in/batch-1.jsonl"), None)

        marker = table.items[("INGEST#in/batch-1.jsonl#abc123", "MARKER")]
        assert marker["written"] == 1
        assert marker["ttl"] > 0


class TestIdempotency:
    def test_duplicate_delivery_is_skipped(self, aws) -> None:
        s3, table = aws
        upload(s3, "in/batch-1.jsonl", record())

        lambda_handler.handler(event("in/batch-1.jsonl"), None)
        # S3 can redeliver the same event (same etag) — the second pass must not
        # duplicate rows.
        second = lambda_handler.handler(event("in/batch-1.jsonl"), None)

        assert second["results"][0]["skipped"] is True
        assert len(table.written) == 1

    def test_new_etag_is_processed_again(self, aws) -> None:
        s3, table = aws
        upload(s3, "in/batch-1.jsonl", record())
        lambda_handler.handler(event("in/batch-1.jsonl", etag="v1"), None)

        upload(s3, "in/batch-1.jsonl", record("22222222-2222-2222-2222-222222222222"))
        result = lambda_handler.handler(event("in/batch-1.jsonl", etag="v2"), None)

        assert result["results"][0]["written"] == 1
        assert len(table.written) == 2


class TestRejects:
    def test_routes_invalid_records_to_dlq(self, aws) -> None:
        s3, _ = aws
        upload(s3, "in/mixed.jsonl", record(), record(currency="XXX"))

        result = lambda_handler.handler(event("in/mixed.jsonl"), None)

        assert result["results"][0]["written"] == 1
        assert result["results"][0]["rejected"] == 1
        rejected_object = s3.puts[-1]
        assert rejected_object["Bucket"] == "dlq-bucket"
        assert str(rejected_object["Key"]).endswith(".rejects.json")
        body = json.loads(rejected_object["Body"])
        assert body[0]["record"] == "11111111-1111-1111-1111-111111111111"

    def test_unparseable_lines_are_counted_not_fatal(self, aws) -> None:
        s3, _ = aws
        s3.objects["raw-bucket/in/junk.jsonl"] = b"not json\n" + json.dumps(record()).encode()

        result = lambda_handler.handler(event("in/junk.jsonl"), None)

        summary = result["results"][0]
        assert summary["written"] == 1
        assert summary["rejected"] == 1
        assert summary["errors"][0]["line"] == 1

    def test_does_not_write_dlq_when_clean(self, aws) -> None:
        s3, _ = aws
        upload(s3, "in/clean.jsonl", record())
        lambda_handler.handler(event("in/clean.jsonl"), None)
        assert s3.puts == []


class TestGuards:
    def test_oversized_object_goes_to_dlq(self, aws, monkeypatch) -> None:
        s3, table = aws
        upload(s3, "in/huge.jsonl", record())
        monkeypatch.setattr(lambda_handler, "MAX_OBJECT_BYTES", 10)

        result = lambda_handler.handler(event("in/huge.jsonl"), None)

        assert result["results"][0]["error"] == "too_large"
        assert table.written == []
        assert "exceeds size limit" in str(s3.puts[0]["Body"])

    def test_url_encoded_key_is_decoded(self, aws) -> None:
        s3, table = aws
        # S3 events URL-encode keys; a space arrives as "+".
        s3.objects["raw-bucket/in/my file.jsonl"] = json.dumps(record()).encode()

        lambda_handler.handler(event("in/my+file.jsonl"), None)

        assert len(table.written) == 1

    def test_empty_event_is_a_noop(self, aws) -> None:
        assert lambda_handler.handler({"Records": []}, None) == {"processed": 0, "results": []}

    def test_multiple_records_in_one_event(self, aws) -> None:
        s3, table = aws
        upload(s3, "in/a.jsonl", record())
        upload(s3, "in/b.jsonl", record("33333333-3333-3333-3333-333333333333"))

        payload = {
            "Records": [
                {
                    "s3": {
                        "bucket": {"name": "raw-bucket"},
                        "object": {"key": "in/a.jsonl", "eTag": "a"},
                    }
                },
                {
                    "s3": {
                        "bucket": {"name": "raw-bucket"},
                        "object": {"key": "in/b.jsonl", "eTag": "b"},
                    }
                },
            ]
        }
        result = lambda_handler.handler(payload, None)

        assert result["processed"] == 2
        assert len(table.written) == 2
