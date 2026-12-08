"""Service layer tests. These exercise the write path end to end with in-memory
adapters, including the failure of the read-model projection."""

from __future__ import annotations

from decimal import Decimal

import pytest

from orderflow.domain.enums import Currency, OrderStatus
from orderflow.domain.errors import ConflictError, NotFoundError
from orderflow.domain.events import OrderCancelled, OrderPlaced, OrderShipped
from orderflow.services.orders import (
    CreateOrderCommand,
    LineInput,
    LogPublisher,
    OrderService,
    reconcile_projection,
)
from orderflow.storage.memory import InMemoryOrderRepository


class ExplodingProjection:
    def upsert_projection(self, order):
        raise RuntimeError("aurora is on fire")

    def list_by_customer(self, customer_id, *, status=None, limit=50):
        return []


class SpyProjection:
    def __init__(self) -> None:
        self.seen: list[str] = []

    def upsert_projection(self, order) -> None:
        self.seen.append(str(order.order_id))

    def list_by_customer(self, customer_id, *, status=None, limit=50):
        return []


def command(*lines: LineInput, customer_id: str = "cust-1") -> CreateOrderCommand:
    return CreateOrderCommand(customer_id=customer_id, currency=Currency.USD, lines=lines)


@pytest.fixture
def publisher() -> LogPublisher:
    return LogPublisher()


@pytest.fixture
def service(repo: InMemoryOrderRepository, publisher: LogPublisher) -> OrderService:
    return OrderService(repo, publisher=publisher)


class TestCreate:
    def test_creates_draft_with_total(self, service: OrderService) -> None:
        order = service.create(
            command(
                LineInput(sku="SKU-1", quantity=2, unit_price="19.99"),
                LineInput(sku="SKU-2", quantity=1, unit_price="5.00"),
            )
        )
        assert order.status is OrderStatus.DRAFT
        assert order.total.amount == Decimal("44.98")

    def test_persists_so_it_can_be_read_back(self, service: OrderService) -> None:
        created = service.create(command(LineInput(sku="SKU-1", quantity=1, unit_price="1.00")))
        fetched = service.get(created.order_id)
        assert fetched.order_id == created.order_id
        assert fetched.total.to_str() == "1.00"

    def test_empty_order_is_allowed_as_draft(self, service: OrderService) -> None:
        order = service.create(command())
        assert order.lines == []

    def test_returns_detached_copy(self, service: OrderService) -> None:
        created = service.create(command(LineInput(sku="SKU-1", quantity=1, unit_price="1.00")))
        created.customer_id = "mutated"
        assert service.get(created.order_id).customer_id == "cust-1"

    def test_projection_failure_does_not_fail_the_write(
        self, repo: InMemoryOrderRepository
    ) -> None:
        service = OrderService(repo, projection=ExplodingProjection())
        order = service.create(command(LineInput(sku="SKU-1", quantity=1, unit_price="1.00")))
        assert service.get(order.order_id).version == 1


class TestTransitions:
    def test_place_publishes_event(self, service: OrderService, publisher: LogPublisher) -> None:
        order = service.create(command(LineInput(sku="SKU-1", quantity=2, unit_price="10.00")))
        placed = service.place(order.order_id)
        assert placed.status is OrderStatus.PLACED
        events = [event for event in publisher.published if isinstance(event, OrderPlaced)]
        assert len(events) == 1
        assert events[0].total_amount == "20.00"

    def test_place_empty_order_conflicts(self, service: OrderService) -> None:
        order = service.create(command())
        with pytest.raises(ConflictError):
            service.place(order.order_id)

    def test_cancel_carries_reason(self, service: OrderService, publisher: LogPublisher) -> None:
        order = service.create(command(LineInput(sku="SKU-1", quantity=1, unit_price="1.00")))
        service.cancel(order.order_id, reason="customer changed mind")
        events = [e for e in publisher.published if isinstance(e, OrderCancelled)]
        assert events[0].reason == "customer changed mind"

    def test_ship_carries_tracking(self, service: OrderService, publisher: LogPublisher) -> None:
        order = service.create(command(LineInput(sku="SKU-1", quantity=1, unit_price="1.00")))
        service.place(order.order_id)
        service._repo  # noqa: B018 - documented transition path below
        repo_order = service.get(order.order_id)
        repo_order.transition_to(OrderStatus.RESERVED)
        service._repo.save(repo_order, expected_version=repo_order.version - 1)

        shipped = service.ship(order.order_id, carrier="DHL", tracking_code="ABC123")
        assert shipped.status is OrderStatus.SHIPPED
        events = [e for e in publisher.published if isinstance(e, OrderShipped)]
        assert events[-1].carrier == "DHL"
        assert events[-1].tracking_code == "ABC123"

    def test_cannot_skip_states(self, service: OrderService) -> None:
        order = service.create(command(LineInput(sku="SKU-1", quantity=1, unit_price="1.00")))
        with pytest.raises(ConflictError):
            service.ship(order.order_id, carrier="DHL", tracking_code="ABC123")

    def test_unknown_order(self, service: OrderService) -> None:
        from uuid import uuid4

        with pytest.raises(NotFoundError):
            service.get(uuid4())

    def test_version_increments_across_calls(self, service: OrderService) -> None:
        order = service.create(command(LineInput(sku="SKU-1", quantity=1, unit_price="1.00")))
        first = service.get(order.order_id).version
        service.place(order.order_id)
        assert service.get(order.order_id).version == first + 1


class TestProjection:
    def test_projection_receives_every_write(self, repo: InMemoryOrderRepository) -> None:
        projection = SpyProjection()
        service = OrderService(repo, projection=projection)
        order = service.create(command(LineInput(sku="SKU-1", quantity=1, unit_price="1.00")))
        service.place(order.order_id)
        assert projection.seen == [str(order.order_id), str(order.order_id)]

    def test_reconcile_reports_counts(self, repo: InMemoryOrderRepository) -> None:
        service = OrderService(repo)
        order = service.create(command(LineInput(sku="SKU-1", quantity=1, unit_price="1.00")))
        projection = SpyProjection()
        from uuid import uuid4

        synced, failed = reconcile_projection(service._repo, projection, [order.order_id, uuid4()])
        assert (synced, failed) == (1, 1)

    def test_list_customer_orders_uses_projection_when_present(self, repo) -> None:
        projection = SpyProjection()
        service = OrderService(repo, projection=projection)
        order = service.create(command(LineInput(sku="SKU-1", quantity=1, unit_price="1.00")))
        assert projection.seen == [str(order.order_id)]
        assert service.list_customer_orders("cust-1") == []
