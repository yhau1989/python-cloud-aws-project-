"""gRPC tests over a real in-process channel.

A real channel is used (not a mocked stub) because the interesting behaviour is
in the interceptors: status code mapping and auth.
"""

from __future__ import annotations

import grpc
import pytest

from orderflow.domain.enums import Currency, Role
from orderflow.grpc_api import orders_pb2, orders_pb2_grpc
from orderflow.grpc_api.interceptors import ErrorMappingInterceptor, LoggingInterceptor
from orderflow.grpc_api.servicer import OrderServicer
from orderflow.services.orders import CreateOrderCommand, LineInput


@pytest.fixture
async def grpc_channel(settings):
    from orderflow.container import build_container

    container = build_container(settings)
    order = container.orders.create(
        CreateOrderCommand(
            customer_id="cust-grpc",
            currency=Currency.USD,
            lines=(LineInput(sku="SKU-1", quantity=2, unit_price="10.00"),),
        )
    )

    server = grpc.aio.server(interceptors=(ErrorMappingInterceptor(), LoggingInterceptor()))
    orders_pb2_grpc.add_OrderServiceServicer_to_server(
        OrderServicer(container.orders, container.tokens, stats=container.stats), server
    )
    port = server.add_insecure_port("127.0.0.1:0")
    await server.start()

    async with grpc.aio.insecure_channel(f"127.0.0.1:{port}") as channel:
        yield channel, container, order

    await server.stop(grace=0)


def metadata(container, role: Role = Role.VIEWER):
    token = container.tokens.issue("grpc-tester", role)
    return (("authorization", f"Bearer {token}"),)


class TestGetOrder:
    async def test_returns_order(self, grpc_channel) -> None:
        channel, container, order = grpc_channel
        stub = orders_pb2_grpc.OrderServiceStub(channel)
        response = await stub.GetOrder(
            orders_pb2.GetOrderRequest(order_id=str(order.order_id)),
            metadata=metadata(container),
        )
        assert response.order_id == str(order.order_id)
        assert response.total_amount == "20.00"
        assert response.status == orders_pb2.ORDER_STATUS_DRAFT
        assert len(response.lines) == 1

    async def test_missing_token_is_unauthenticated(self, grpc_channel) -> None:
        channel, _container, order = grpc_channel
        stub = orders_pb2_grpc.OrderServiceStub(channel)
        with pytest.raises(grpc.aio.AioRpcError) as exc_info:
            await stub.GetOrder(orders_pb2.GetOrderRequest(order_id=str(order.order_id)))
        assert exc_info.value.code() is grpc.StatusCode.UNAUTHENTICATED

    async def test_bad_uuid_is_invalid_argument(self, grpc_channel) -> None:
        channel, container, _ = grpc_channel
        stub = orders_pb2_grpc.OrderServiceStub(channel)
        with pytest.raises(grpc.aio.AioRpcError) as exc_info:
            await stub.GetOrder(
                orders_pb2.GetOrderRequest(order_id="not-a-uuid"),
                metadata=metadata(container),
            )
        assert exc_info.value.code() is grpc.StatusCode.INVALID_ARGUMENT

    async def test_unknown_order_is_not_found(self, grpc_channel) -> None:
        channel, container, _ = grpc_channel
        stub = orders_pb2_grpc.OrderServiceStub(channel)
        with pytest.raises(grpc.aio.AioRpcError) as exc_info:
            await stub.GetOrder(
                orders_pb2.GetOrderRequest(order_id="11111111-1111-1111-1111-111111111111"),
                metadata=metadata(container),
            )
        assert exc_info.value.code() is grpc.StatusCode.NOT_FOUND


class TestBatchGet:
    async def test_splits_found_and_missing(self, grpc_channel) -> None:
        channel, container, order = grpc_channel
        stub = orders_pb2_grpc.OrderServiceStub(channel)
        missing = "22222222-2222-2222-2222-222222222222"
        response = await stub.BatchGetOrders(
            orders_pb2.BatchGetOrdersRequest(order_ids=[str(order.order_id), missing]),
            metadata=metadata(container),
        )
        assert len(response.orders) == 1
        assert list(response.missing_ids) == [missing]

    async def test_rejects_batch_above_page_size(self, grpc_channel) -> None:
        channel, container, order = grpc_channel
        stub = orders_pb2_grpc.OrderServiceStub(channel)
        with pytest.raises(grpc.aio.AioRpcError) as exc_info:
            await stub.BatchGetOrders(
                orders_pb2.BatchGetOrdersRequest(order_ids=[str(order.order_id)] * 3, page_size=2),
                metadata=metadata(container),
            )
        assert exc_info.value.code() is grpc.StatusCode.INVALID_ARGUMENT

    async def test_rejects_page_size_above_ceiling(self, grpc_channel) -> None:
        channel, container, order = grpc_channel
        stub = orders_pb2_grpc.OrderServiceStub(channel)
        with pytest.raises(grpc.aio.AioRpcError) as exc_info:
            await stub.BatchGetOrders(
                orders_pb2.BatchGetOrdersRequest(order_ids=[str(order.order_id)], page_size=10_000),
                metadata=metadata(container),
            )
        assert exc_info.value.code() is grpc.StatusCode.INVALID_ARGUMENT


class TestDailyStats:
    async def test_returns_revenue_map(self, grpc_channel) -> None:
        channel, container, _ = grpc_channel
        stub = orders_pb2_grpc.OrderServiceStub(channel)
        response = await stub.GetDailyStats(
            orders_pb2.GetDailyStatsRequest(day="2026-12-08"),
            metadata=metadata(container),
        )
        assert response.day == "2026-12-08"
        assert "USD" in response.revenue_by_currency

    async def test_rejects_bad_date(self, grpc_channel) -> None:
        channel, container, _ = grpc_channel
        stub = orders_pb2_grpc.OrderServiceStub(channel)
        with pytest.raises(grpc.aio.AioRpcError) as exc_info:
            await stub.GetDailyStats(
                orders_pb2.GetDailyStatsRequest(day="08/12/2026"),
                metadata=metadata(container),
            )
        assert exc_info.value.code() is grpc.StatusCode.INVALID_ARGUMENT


class TestProtoMapping:
    def test_status_mapping_is_bijective(self) -> None:
        from orderflow.grpc_api.servicer import _PROTO_TO_STATUS, _STATUS_TO_PROTO

        assert len(_STATUS_TO_PROTO) == len(_PROTO_TO_STATUS)
        for status, proto in _STATUS_TO_PROTO.items():
            assert _PROTO_TO_STATUS[proto] is status

    def test_money_stays_a_string(self, grpc_channel) -> None:
        from orderflow.grpc_api.servicer import to_proto

        _, _, order = grpc_channel
        proto = to_proto(order)
        assert isinstance(proto.total_amount, str)
        assert proto.total_amount == "20.00"
