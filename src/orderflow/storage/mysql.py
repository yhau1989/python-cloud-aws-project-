"""Aurora MySQL adapter (SQLAlchemy 2.0 Core).

This is the read model used for reporting queries that DynamoDB is bad at:
"all orders for customer X", "counts per status over the last N days".

RDS Proxy sits in front of Aurora in production, so the local pool is small and
connections are recycled well before RDS Proxy's own idle timeout.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import (
    Column,
    DateTime,
    Index,
    Integer,
    MetaData,
    Numeric,
    String,
    Table,
    create_engine,
    func,
    select,
)
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError

from orderflow.domain.enums import Currency, OrderStatus
from orderflow.domain.errors import DependencyError, NotFoundError
from orderflow.domain.order import Order
from orderflow.patterns.circuit_breaker import CircuitBreaker

metadata = MetaData()

orders_table = Table(
    "orders",
    metadata,
    Column("order_id", String(36), primary_key=True),
    Column("customer_id", String(64), nullable=False),
    Column("status", String(16), nullable=False),
    Column("currency", String(3), nullable=False),
    Column("total_amount", Numeric(18, 2), nullable=False),
    Column("lines_json", String(8192), nullable=False),
    Column("version", Integer, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    Index("ix_orders_customer_status", "customer_id", "status"),
    Index("ix_orders_status_created", "status", "created_at"),
)

order_stats_table = Table(
    "order_daily_stats",
    metadata,
    Column("stat_day", String(10), primary_key=True),
    Column("currency", String(3), primary_key=True),
    Column("orders_count", Integer, nullable=False),
    Column("revenue", Numeric(18, 2), nullable=False),
)

order_status_stats_table = Table(
    "order_daily_status",
    metadata,
    Column("stat_day", String(10), primary_key=True),
    Column("status", String(16), primary_key=True),
    Column("orders", Integer, nullable=False),
)

order_sku_stats_table = Table(
    "order_daily_skus",
    metadata,
    Column("stat_day", String(10), primary_key=True),
    Column("sku", String(64), primary_key=True),
    Column("units", Integer, nullable=False),
)


def build_engine(url: str, *, pool_size: int = 5, pool_recycle: int = 1800) -> Engine:
    return create_engine(
        url,
        pool_size=pool_size,
        max_overflow=pool_size,
        pool_recycle=pool_recycle,
        pool_pre_ping=True,
        future=True,
    )


class MysqlOrderProjection:
    def __init__(self, engine: Engine, *, breaker: CircuitBreaker | None = None) -> None:
        self._engine = engine
        self._breaker = breaker or CircuitBreaker("aurora")
        self._pending_revenue: dict[tuple[str, str], tuple[Decimal, int]] = {}
        self._pending_skus: dict[tuple[str, str], int] = {}

    @contextmanager
    def _connect(self) -> Iterator[Any]:
        try:
            with self._breaker.call(self._engine.begin) as conn:
                yield conn
        except SQLAlchemyError as exc:
            raise DependencyError("aurora query failed", reason=str(exc)) from exc

    def create_schema(self) -> None:
        metadata.create_all(self._engine)

    def upsert_projection(self, order: Order) -> None:
        import json

        values = {
            "order_id": str(order.order_id),
            "customer_id": order.customer_id,
            "status": order.status.value,
            "currency": order.currency.value,
            "total_amount": order.total.amount,
            "lines_json": json.dumps([line.to_record() for line in order.lines]),
            "version": order.version,
            "created_at": order.created_at.replace(tzinfo=None),
            "updated_at": order.updated_at.replace(tzinfo=None),
        }
        stmt = self._upsert_statement(values)
        with self._connect() as conn:
            conn.execute(stmt, values)

    def _upsert_statement(self, values: dict[str, Any]) -> Any:
        """MySQL needs ON DUPLICATE KEY UPDATE; SQLite (used in tests) needs
        ON CONFLICT. Building it per-dialect keeps one code path honest in both."""
        updated = [
            "status",
            "total_amount",
            "lines_json",
            "version",
            "updated_at",
        ]
        dialect = self._engine.dialect.name

        if dialect == "mysql":
            from sqlalchemy.dialects.mysql import insert

            stmt = insert(orders_table).values(**values)
            return stmt.on_duplicate_key_update(
                **{column: stmt.inserted[column] for column in updated}
            )

        if dialect == "sqlite":
            from sqlalchemy.dialects.sqlite import insert

            stmt = insert(orders_table).values(**values)
            return stmt.on_conflict_do_update(
                index_elements=[orders_table.c.order_id],
                set_={column: getattr(stmt.excluded, column) for column in updated},
            )

        raise DependencyError(f"unsupported dialect for upsert: {dialect}")

    def list_by_customer(
        self, customer_id: str, *, status: OrderStatus | None = None, limit: int = 50
    ) -> Sequence[Order]:
        stmt = select(orders_table).where(orders_table.c.customer_id == customer_id)
        if status is not None:
            stmt = stmt.where(orders_table.c.status == status.value)
        stmt = stmt.order_by(orders_table.c.updated_at.desc()).limit(max(1, min(limit, 200)))
        with self._connect() as conn:
            return [self._row_to_order(row) for row in conn.execute(stmt).mappings()]

    def get(self, order_id: UUID) -> Order:
        stmt = select(orders_table).where(orders_table.c.order_id == str(order_id))
        with self._connect() as conn:
            row = conn.execute(stmt).mappings().first()
        if row is None:
            raise NotFoundError("order not found in read model", order_id=str(order_id))
        return self._row_to_order(row)

    def count_by_status(self, since_days: int = 7) -> dict[str, int]:
        cutoff = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=since_days)
        stmt = (
            select(orders_table.c.status, func.count().label("total"))
            .where(orders_table.c.created_at >= cutoff)
            .group_by(orders_table.c.status)
        )
        with self._connect() as conn:
            return {row.status: int(row.total) for row in conn.execute(stmt)}

    def add_daily_stats(self, day: str, currency: str, orders_count: int, revenue: Decimal) -> None:
        values = {
            "stat_day": day,
            "currency": currency,
            "orders_count": orders_count,
            "revenue": revenue,
        }
        dialect = self._engine.dialect.name

        if dialect == "mysql":
            from sqlalchemy.dialects.mysql import insert

            stmt = insert(order_stats_table).values(**values)
            final = stmt.on_duplicate_key_update(
                orders_count=order_stats_table.c.orders_count + stmt.inserted.orders_count,
                revenue=order_stats_table.c.revenue + stmt.inserted.revenue,
            )
        elif dialect == "sqlite":
            from sqlalchemy.dialects.sqlite import insert

            stmt = insert(order_stats_table).values(**values)
            final = stmt.on_conflict_do_update(
                index_elements=[order_stats_table.c.stat_day, order_stats_table.c.currency],
                set_={
                    "orders_count": order_stats_table.c.orders_count + stmt.excluded.orders_count,
                    "revenue": order_stats_table.c.revenue + stmt.excluded.revenue,
                },
            )
        else:
            raise DependencyError(f"unsupported dialect for stats upsert: {dialect}")

        with self._connect() as conn:
            conn.execute(final)

    # --- OrderStatsRepository port (what the batch job calls) ----------------

    def add_revenue(self, currency: str, amount: Decimal, *, day: str, orders: int = 0) -> None:
        revenue, count = self._pending_revenue.get((day, currency), (Decimal("0"), 0))
        self._pending_revenue[(day, currency)] = (revenue + amount, count + orders)

    def record_sku_sales(self, day: str, sku: str, quantity: int) -> None:
        self._pending_skus[(day, sku)] = self._pending_skus.get((day, sku), 0) + quantity

    def top_skus(self, day: str, limit: int = 10) -> list[tuple[str, int]]:
        stmt = (
            select(order_sku_stats_table.c.sku, order_sku_stats_table.c.units)
            .where(order_sku_stats_table.c.stat_day == day)
            .order_by(order_sku_stats_table.c.units.desc(), order_sku_stats_table.c.sku)
            .limit(max(1, min(limit, 100)))
        )
        with self._connect() as conn:
            return [(row.sku, int(row.units)) for row in conn.execute(stmt)]

    def revenue(self, day: str, currency: str) -> Decimal:
        stmt = select(order_stats_table.c.revenue).where(
            order_stats_table.c.stat_day == day,
            order_stats_table.c.currency == currency,
        )
        with self._connect() as conn:
            value = conn.execute(stmt).scalar()
        return Decimal(str(value)) if value is not None else Decimal("0")

    def orders_count(self, day: str, currency: str) -> int:
        stmt = select(order_stats_table.c.orders_count).where(
            order_stats_table.c.stat_day == day,
            order_stats_table.c.currency == currency,
        )
        with self._connect() as conn:
            value = conn.execute(stmt).scalar()
        return int(value or 0)

    def record_status_counts(self, day: str, counts: dict[str, int]) -> None:
        for status, count in counts.items():
            self._upsert_status_count(day, status, count)

    def status_counts_for_day(self, day: str) -> dict[str, int]:
        stmt = select(order_status_stats_table.c.status, order_status_stats_table.c.orders).where(
            order_status_stats_table.c.stat_day == day
        )
        with self._connect() as conn:
            return {row.status: int(row.orders) for row in conn.execute(stmt)}

    def _upsert_status_count(self, day: str, status: str, count: int) -> None:
        values = {"stat_day": day, "status": status, "orders": count}
        dialect = self._engine.dialect.name
        keys = [order_status_stats_table.c.stat_day, order_status_stats_table.c.status]

        if dialect == "mysql":
            from sqlalchemy.dialects.mysql import insert

            stmt = insert(order_status_stats_table).values(**values)
            final = stmt.on_duplicate_key_update(
                orders=order_status_stats_table.c.orders + stmt.inserted.orders
            )
        elif dialect == "sqlite":
            from sqlalchemy.dialects.sqlite import insert

            stmt = insert(order_status_stats_table).values(**values)
            final = stmt.on_conflict_do_update(
                index_elements=keys,
                set_={"orders": order_status_stats_table.c.orders + stmt.excluded.orders},
            )
        else:
            raise DependencyError(f"unsupported dialect for status upsert: {dialect}")

        with self._connect() as conn:
            conn.execute(final)

    def flush(self) -> None:
        """Collapse buffered counters into one upsert per row.

        Buffering matters because the batch job emits one event per order; without
        it a 100k-order day would be 100k UPDATEs against Aurora.
        """
        for (day, currency), (amount, count) in self._pending_revenue.items():
            self.add_daily_stats(day, currency, orders_count=count, revenue=amount)
        self._pending_revenue.clear()

        for (day, sku), units in self._pending_skus.items():
            self._add_sku_stats(day, sku, units)
        self._pending_skus.clear()

    def _add_sku_stats(self, day: str, sku: str, units: int) -> None:
        values = {"stat_day": day, "sku": sku, "units": units}
        dialect = self._engine.dialect.name
        keys = [order_sku_stats_table.c.stat_day, order_sku_stats_table.c.sku]

        if dialect == "mysql":
            from sqlalchemy.dialects.mysql import insert

            stmt = insert(order_sku_stats_table).values(**values)
            final = stmt.on_duplicate_key_update(
                units=order_sku_stats_table.c.units + stmt.inserted.units
            )
        elif dialect == "sqlite":
            from sqlalchemy.dialects.sqlite import insert

            stmt = insert(order_sku_stats_table).values(**values)
            final = stmt.on_conflict_do_update(
                index_elements=keys,
                set_={"units": order_sku_stats_table.c.units + stmt.excluded.units},
            )
        else:
            raise DependencyError(f"unsupported dialect for sku upsert: {dialect}")

        with self._connect() as conn:
            conn.execute(final)

    @staticmethod
    def _row_to_order(row: Any) -> Order:
        import json

        from orderflow.domain.order import OrderLine

        order = Order(
            customer_id=row["customer_id"],
            currency=Currency(row["currency"]),
            status=OrderStatus(row["status"]),
            order_id=UUID(row["order_id"]),
            version=int(row["version"]),
            created_at=row["created_at"].replace(tzinfo=UTC),
            updated_at=row["updated_at"].replace(tzinfo=UTC),
        )
        order.lines = [OrderLine.from_record(rec) for rec in json.loads(row["lines_json"])]
        return order
