"""Read-model tests.

SQLite stands in for Aurora: the upsert statement is dialect-specific, so the
sqlite branch is exercised for real and the mysql branch is checked for shape.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, text

from orderflow.domain.enums import Currency, OrderStatus
from orderflow.domain.errors import DependencyError, NotFoundError
from orderflow.domain.money import Money
from orderflow.domain.order import Order, OrderLine
from orderflow.storage.mysql import MysqlOrderProjection


@pytest.fixture
def projection(tmp_path) -> MysqlOrderProjection:
    engine = create_engine(f"sqlite:///{tmp_path / 'read.db'}", future=True)
    proj = MysqlOrderProjection(engine)
    proj.create_schema()
    return proj


def make_order(
    *, customer_id: str = "cust-1", status: OrderStatus = OrderStatus.DRAFT, **kwargs
) -> Order:
    return Order(
        customer_id=customer_id,
        currency=Currency.USD,
        status=status,
        lines=[
            OrderLine(sku="SKU-1", quantity=2, unit_price=Money(Decimal("10.00"), Currency.USD))
        ],
        **kwargs,
    )


class TestProjection:
    def test_upsert_then_get(self, projection) -> None:
        order = make_order()
        projection.upsert_projection(order)

        loaded = projection.get(order.order_id)
        assert loaded.customer_id == "cust-1"
        assert loaded.total == Money(Decimal("20.00"), Currency.USD)
        assert loaded.lines[0].sku == "SKU-1"
        assert loaded.created_at.tzinfo is UTC

    def test_upsert_is_idempotent_on_order_id(self, projection) -> None:
        order = make_order()
        projection.upsert_projection(order)
        order.transition_to(OrderStatus.PLACED)
        projection.upsert_projection(order)

        loaded = projection.get(order.order_id)
        assert loaded.status is OrderStatus.PLACED
        assert loaded.version == order.version

    def test_get_missing_raises(self, projection) -> None:
        with pytest.raises(NotFoundError):
            projection.get(uuid.uuid4())

    def test_list_by_customer_filters_status(self, projection) -> None:
        for _ in range(3):
            projection.upsert_projection(make_order())
        placed = make_order()
        placed.transition_to(OrderStatus.PLACED)
        projection.upsert_projection(placed)

        assert len(projection.list_by_customer("cust-1")) == 4
        assert len(projection.list_by_customer("cust-1", status=OrderStatus.PLACED)) == 1
        assert projection.list_by_customer("nobody") == []

    def test_list_is_ordered_by_recency(self, projection) -> None:
        old = make_order()
        old.updated_at = datetime.now(UTC) - timedelta(hours=2)
        new = make_order()
        projection.upsert_projection(old)
        projection.upsert_projection(new)

        rows = projection.list_by_customer("cust-1")
        assert rows[0].order_id == new.order_id

    def test_list_limit_is_clamped(self, projection) -> None:
        for _ in range(4):
            projection.upsert_projection(make_order())
        assert len(projection.list_by_customer("cust-1", limit=0)) == 1
        assert len(projection.list_by_customer("cust-1", limit=10_000)) == 4

    def test_count_by_status(self, projection) -> None:
        projection.upsert_projection(make_order())
        placed = make_order()
        placed.transition_to(OrderStatus.PLACED)
        projection.upsert_projection(placed)

        assert projection.count_by_status() == {"draft": 1, "placed": 1}

    def test_count_by_status_ignores_old_rows(self, projection) -> None:
        old = make_order()
        old.created_at = datetime.now(UTC) - timedelta(days=30)
        projection.upsert_projection(old)

        assert projection.count_by_status(since_days=7) == {}


class TestDailyStats:
    def test_accumulates_revenue(self, projection) -> None:
        projection.add_revenue("USD", Decimal("10.00"), day="2026-12-07", orders=1)
        projection.add_revenue("USD", Decimal("5.50"), day="2026-12-07", orders=1)
        projection.flush()

        with projection._engine.connect() as conn:
            row = conn.execute(text("SELECT orders_count, revenue FROM order_daily_stats")).one()
        assert row.orders_count == 2
        assert Decimal(str(row.revenue)) == Decimal("15.50")

    def test_separate_currencies_are_separate_rows(self, projection) -> None:
        projection.add_revenue("USD", Decimal("10.00"), day="2026-12-07")
        projection.add_revenue("EUR", Decimal("7.00"), day="2026-12-07")
        projection.flush()

        with projection._engine.connect() as conn:
            rows = conn.execute(
                text("SELECT currency FROM order_daily_stats ORDER BY currency")
            ).all()
        assert [r.currency for r in rows] == ["EUR", "USD"]

    def test_flush_accumulates_across_runs(self, projection) -> None:
        projection.add_revenue("USD", Decimal("10.00"), day="2026-12-07", orders=1)
        projection.flush()
        projection.add_revenue("USD", Decimal("10.00"), day="2026-12-07", orders=1)
        projection.flush()

        with projection._engine.connect() as conn:
            row = conn.execute(text("SELECT orders_count, revenue FROM order_daily_stats")).one()
        assert row.orders_count == 2
        assert Decimal(str(row.revenue)) == Decimal("20.00")

    def test_sku_counts_and_top_skus(self, projection) -> None:
        projection.record_sku_sales("2026-12-07", "SKU-1", 5)
        projection.record_sku_sales("2026-12-07", "SKU-2", 9)
        projection.record_sku_sales("2026-12-07", "SKU-1", 3)
        projection.flush()

        assert projection.top_skus("2026-12-07") == [("SKU-2", 9), ("SKU-1", 8)]

    def test_top_skus_scoped_to_day(self, projection) -> None:
        projection.record_sku_sales("2026-12-07", "SKU-1", 5)
        projection.record_sku_sales("2026-12-08", "SKU-2", 9)
        projection.flush()

        assert projection.top_skus("2026-12-07") == [("SKU-1", 5)]

    def test_status_counts_per_day(self, projection) -> None:
        projection.record_status_counts("2026-12-07", {"placed": 12, "shipped": 3})
        projection.record_status_counts("2026-12-07", {"placed": 1})
        projection.record_status_counts("2026-12-08", {"draft": 4})

        assert projection.status_counts_for_day("2026-12-07") == {
            "placed": 13,
            "shipped": 3,
        }
        assert projection.status_counts_for_day("2026-12-08") == {"draft": 4}
        assert projection.status_counts_for_day("2026-12-09") == {}

    def test_flush_clears_buffers(self, projection) -> None:
        projection.add_revenue("USD", Decimal("10.00"), day="2026-12-07", orders=1)
        projection.flush()
        projection.flush()

        with projection._engine.connect() as conn:
            row = conn.execute(text("SELECT revenue FROM order_daily_stats")).one()
        assert Decimal(str(row.revenue)) == Decimal("10.00")


class TestDialects:
    class FakeEngine:
        def __init__(self, name: str) -> None:
            self.dialect = type("D", (), {"name": name})()

    def values(self) -> dict[str, object]:
        now = datetime.now(UTC)
        return {
            "order_id": "x",
            "customer_id": "c",
            "status": "draft",
            "currency": "USD",
            "total_amount": Decimal("1.00"),
            "lines_json": "[]",
            "version": 0,
            "created_at": now,
            "updated_at": now,
        }

    def test_mysql_upsert_uses_on_duplicate_key(self) -> None:
        pytest.importorskip("pymysql")
        projection = MysqlOrderProjection(self.FakeEngine("mysql"))  # type: ignore[arg-type]
        statement = str(projection._upsert_statement(self.values()))
        assert "ON DUPLICATE KEY UPDATE" in statement

    def test_sqlite_upsert_uses_on_conflict(self) -> None:
        projection = MysqlOrderProjection(self.FakeEngine("sqlite"))  # type: ignore[arg-type]
        statement = str(projection._upsert_statement(self.values()))
        assert "ON CONFLICT" in statement

    def test_unknown_dialect_is_rejected(self) -> None:
        projection = MysqlOrderProjection(self.FakeEngine("postgresql"))  # type: ignore[arg-type]
        with pytest.raises(DependencyError, match="unsupported dialect"):
            projection._upsert_statement(self.values())
