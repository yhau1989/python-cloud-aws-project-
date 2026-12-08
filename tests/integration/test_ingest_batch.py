"""Bulk ingest and batch aggregation tests."""

from __future__ import annotations

import json
from decimal import Decimal

import pytest

from orderflow.batch.aggregate import DayAggregate, combine, day_of, map_items, run
from orderflow.ingest.reader import ParseReport, batched, iter_records
from orderflow.ingest.validator import RecordInvalid, parse_order


def line(payload: str) -> bytes:
    return (payload + "\n").encode()


class TestReader:
    def test_yields_parsed_objects(self) -> None:
        payload = b'{"order_id": 1}\n{"order_id": 2}\n'
        import io

        records = list(iter_records(io.BytesIO(payload)))
        assert records == [{"order_id": 1}, {"order_id": 2}]

    def test_reports_bad_lines_without_raising(self) -> None:
        import io

        report = ParseReport()
        payload = b'{"ok": true}\nnot json\n[1,2]\n\n'
        records = list(iter_records(io.BytesIO(payload), report=report))
        assert len(records) == 1
        assert report.parsed == 1
        assert report.rejected == 2
        assert report.errors[0]["line"] == 2

    def test_rejects_oversized_records(self) -> None:
        import io

        report = ParseReport()
        payload = json.dumps({"blob": "x" * 500}).encode() + b"\n"
        records = list(iter_records(io.BytesIO(payload), report=report, max_record_bytes=100))
        assert records == []
        assert report.rejected == 1

    def test_stops_at_max_records(self) -> None:
        import io

        payload = b'{"a":1}\n{"a":2}\n{"a":3}\n'
        records = list(iter_records(io.BytesIO(payload), max_records=2))
        assert len(records) == 2

    def test_batched_chunks_and_keeps_remainder(self) -> None:
        assert list(batched(iter(range(5)), 2)) == [[0, 1], [2, 3], [4]]

    def test_batched_rejects_zero(self) -> None:
        with pytest.raises(ValueError):
            list(batched(iter(range(3)), 0))


class TestValidator:
    def good_record(self, **overrides: object) -> dict[str, object]:
        record: dict[str, object] = {
            "order_id": "11111111-1111-1111-1111-111111111111",
            "customer_id": "cust-1",
            "currency": "USD",
            "lines": [
                {"sku": "SKU-1", "quantity": 2, "unit_price": "10.00"},
                {"sku": "SKU-2", "quantity": 1, "unit_price": "5.25"},
            ],
        }
        record.update(overrides)
        return record

    def test_parses_valid_record(self) -> None:
        order = parse_order(self.good_record())
        assert order.total == Decimal("25.25")
        assert len(order.lines) == 2

    def test_normalises_fields(self) -> None:
        order = parse_order(self.good_record(customer_id="  spaced   out  "))
        assert order.customer_id == "spaced out"

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("order_id", "short"),
            ("currency", "GBP"),
            ("lines", "not-a-list"),
            ("lines", [{"sku": "", "quantity": 1, "unit_price": "1.00"}]),
            ("lines", [{"sku": "SKU-1", "quantity": 0, "unit_price": "1.00"}]),
            ("lines", [{"sku": "SKU-1", "quantity": 1, "unit_price": "0"}]),
            ("lines", [{"sku": "SKU-1", "quantity": 1, "unit_price": "abc"}]),
            ("lines", [{"sku": "SKU-1", "quantity": 10_001, "unit_price": "1.00"}]),
        ],
    )
    def test_rejects_invalid(self, field: str, value: object) -> None:
        with pytest.raises(RecordInvalid):
            parse_order(self.good_record(**{field: value}))

    def test_missing_required_field(self) -> None:
        record = self.good_record()
        del record["customer_id"]
        with pytest.raises(RecordInvalid) as exc_info:
            parse_order(record)
        assert exc_info.value.field == "customer_id"

    def test_rejects_too_many_lines(self) -> None:
        many = [{"sku": f"SKU-{i}", "quantity": 1, "unit_price": "1.00"} for i in range(201)]
        with pytest.raises(RecordInvalid):
            parse_order(self.good_record(lines=many))


class TestAggregate:
    def item(self, day: str = "2026-12-07", **overrides: object) -> dict[str, object]:
        base: dict[str, object] = {
            "status": "placed",
            "currency": "USD",
            "total_amount": "25.00",
            "created_at": f"{day}T10:00:00",
            "lines": [{"sku": "SKU-1", "quantity": 2}],
        }
        base.update(overrides)
        return base

    def test_day_extraction(self) -> None:
        assert day_of(self.item("2026-01-02")) == "2026-01-02"
        assert day_of({}) == "unknown"

    def test_maps_by_day(self) -> None:
        aggregates = map_items(
            [self.item("2026-12-07"), self.item("2026-12-08"), self.item("2026-12-07")]
        )
        assert aggregates["2026-12-07"].orders == 2
        assert aggregates["2026-12-08"].orders == 1

    def test_sums_revenue_per_currency(self) -> None:
        aggregates = map_items(
            [
                self.item(currency="USD", total_amount="10.00"),
                self.item(currency="EUR", total_amount="5.00"),
            ]
        )
        aggregate = aggregates["2026-12-07"]
        assert aggregate.revenue["USD"] == Decimal("10.00")
        assert aggregate.revenue["EUR"] == Decimal("5.00")

    def test_top_skus_sorted_and_limited(self) -> None:
        items = [
            self.item(lines=[{"sku": "SKU-1", "quantity": 5}]),
            self.item(lines=[{"sku": "SKU-2", "quantity": 1}]),
            self.item(lines=[{"sku": "SKU-1", "quantity": 5}]),
        ]
        aggregate = map_items(items)["2026-12-07"]
        assert aggregate.to_dict()["top_skus"][0] == ("SKU-1", 10)

    def test_combine_is_associative(self) -> None:
        items = [self.item(), self.item(), self.item(), self.item(total_amount="5.00")]

        # ((a + b) + c) must equal (a + (b + c)).
        left = combine(combine(map_items(items[:2]), map_items(items[2:3])), map_items(items[3:]))
        right = combine(map_items(items[:2]), combine(map_items(items[2:3]), map_items(items[3:])))

        assert left["2026-12-07"].orders == right["2026-12-07"].orders == 4
        # 25 + 25 + 25 + 5
        assert left["2026-12-07"].revenue["USD"] == Decimal("80.00")
        assert right["2026-12-07"].revenue["USD"] == Decimal("80.00")
        assert left["2026-12-07"].status_counts["placed"] == 4

    def test_to_dict_shape(self) -> None:
        payload = DayAggregate(day="2026-12-07").to_dict()
        assert payload == {
            "day": "2026-12-07",
            "orders": 0,
            "revenue": {},
            "status_counts": {},
            "top_skus": [],
        }


class FakeTable:
    """Paginates like DynamoDB: each page carries a cursor and never repeats items
    a client has already been given."""

    def __init__(self, items: list[dict[str, object]], page_size: int = 2) -> None:
        self._items = items
        self._page_size = page_size
        self.calls = 0

    def scan(self, **kwargs: object) -> dict[str, object]:
        self.calls += 1
        values = kwargs["ExpressionAttributeValues"]
        start = values[":start"]  # type: ignore[index]
        end = values[":end"]  # type: ignore[index]
        matching = [item for item in self._items if start <= str(item["created_at"]) <= end]

        cursor = kwargs.get("ExclusiveStartKey") or {}
        offset = int(cursor.get("offset", 0))  # type: ignore[union-attr]
        page = matching[offset : offset + self._page_size]
        next_offset = offset + self._page_size
        if next_offset < len(matching):
            return {"Items": page, "LastEvaluatedKey": {"offset": next_offset}}
        return {"Items": page}


class FakeS3:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    def put_object(self, Bucket: str, Key: str, Body: bytes, **kwargs: object) -> None:
        self.objects[f"{Bucket}/{Key}"] = Body


class FakeStats:
    def __init__(self) -> None:
        self.revenue: list[tuple[str, Decimal, str, int]] = []
        self.skus: list[tuple[str, str, int]] = []
        self.statuses: list[tuple[str, dict[str, int]]] = []
        self.flushed = False

    def add_revenue(self, currency: str, amount: Decimal, *, day: str, orders: int = 0) -> None:
        self.revenue.append((currency, amount, day, orders))

    def record_sku_sales(self, day: str, sku: str, quantity: int) -> None:
        self.skus.append((day, sku, quantity))

    def record_status_counts(self, day: str, counts: dict[str, int]) -> None:
        self.statuses.append((day, counts))

    def flush(self) -> None:
        self.flushed = True


class TestBatchRun:
    def test_writes_summary_and_updates_stats(self) -> None:
        table = FakeTable(
            [
                {
                    "created_at": "2026-12-07T01:00:00",
                    "status": "placed",
                    "currency": "USD",
                    "total_amount": "10.00",
                    "lines": [{"sku": "SKU-1", "quantity": 1}],
                },
                {
                    "created_at": "2026-12-07T02:00:00",
                    "status": "placed",
                    "currency": "USD",
                    "total_amount": "20.00",
                    "lines": [{"sku": "SKU-1", "quantity": 2}],
                },
            ]
        )
        s3 = FakeS3()
        stats = FakeStats()

        result = run(table=table, stats=stats, s3=s3, bucket="b", prefix="agg/", day="2026-12-07")

        assert result["orders"] == 2
        assert result["output"] == "s3://b/agg/days/2026-12-07/summary.json"
        payload = json.loads(s3.objects["b/agg/days/2026-12-07/summary.json"])
        assert payload["revenue"] == {"USD": "30.00"}
        assert ("USD", Decimal("30.00"), "2026-12-07", 2) in stats.revenue
        assert ("2026-12-07", "SKU-1", 3) in stats.skus
        assert stats.statuses == [("2026-12-07", {"placed": 2})]
        assert stats.flushed is True

    def test_empty_day_still_writes_a_summary(self) -> None:
        s3 = FakeS3()
        result = run(
            table=FakeTable([]),
            stats=FakeStats(),
            s3=s3,
            bucket="b",
            prefix="agg/",
            day="2026-12-07",
        )
        assert result["orders"] == 0
        assert "b/agg/days/2026-12-07/summary.json" in s3.objects

    def test_paginates_scan(self) -> None:
        table = FakeTable(
            [
                {
                    "created_at": f"2026-12-07T0{i}:00:00",
                    "status": "placed",
                    "currency": "USD",
                    "total_amount": "1.00",
                    "lines": [],
                }
                for i in range(1, 5)
            ]
        )
        result = run(
            table=table,
            stats=FakeStats(),
            s3=FakeS3(),
            bucket="b",
            prefix="",
            day="2026-12-07",
        )
        assert result["orders"] == 4
        assert table.calls >= 2
