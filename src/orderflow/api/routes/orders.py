"""Order endpoints.

Every handler declares the permission it needs via ``Depends(requires(...))`` so
the authorisation requirement is reviewable at the route, not hidden in a
middleware allow/deny table.
"""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response, status

from orderflow.api.deps import ContainerDep, requires
from orderflow.api.schemas import (
    CancelOrderRequest,
    CreateOrderRequest,
    OrderListResponse,
    OrderResponse,
    PageMeta,
    ShipOrderRequest,
)
from orderflow.domain.errors import NotFoundError
from orderflow.security.tokens import Principal
from orderflow.services.orders import CreateOrderCommand, LineInput

router = APIRouter(prefix="/v1/orders", tags=["orders"])

Reader = Annotated[Principal, Depends(requires("orders:read"))]
Writer = Annotated[Principal, Depends(requires("orders:write"))]
Transitioner = Annotated[Principal, Depends(requires("orders:transition"))]


@router.post(
    "",
    response_model=OrderResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create an order",
)
def create_order(
    payload: CreateOrderRequest,
    response: Response,
    container: ContainerDep,
    principal: Writer,
) -> OrderResponse:
    command = CreateOrderCommand(
        customer_id=payload.customer_id,
        currency=payload.currency,
        lines=tuple(
            LineInput(sku=line.sku, quantity=line.quantity, unit_price=str(line.unit_price))
            for line in payload.lines
        ),
    )
    order = container.orders.create(command)
    response.headers["Location"] = f"/v1/orders/{order.order_id}"
    return OrderResponse.from_domain(order)


@router.get(
    "/{order_id}",
    response_model=OrderResponse,
    summary="Fetch an order by id",
)
def get_order(order_id: UUID, container: ContainerDep, principal: Reader) -> OrderResponse:
    return OrderResponse.from_domain(container.orders.get(order_id))


@router.get(
    "",
    response_model=OrderListResponse,
    summary="List a customer's orders",
)
def list_orders(
    container: ContainerDep,
    principal: Reader,
    customer_id: Annotated[str, Query(min_length=1, max_length=64)],
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> OrderListResponse:
    projection = container.projection
    if projection is not None:
        orders = projection.list_by_customer(customer_id, limit=limit)
    else:
        orders = container.repo.list_by_customer(customer_id, limit=limit)
    return OrderListResponse(
        data=[OrderResponse.from_domain(order) for order in orders],
        meta=PageMeta(count=len(orders), limit=limit),
    )


@router.post(
    "/{order_id}/place",
    response_model=OrderResponse,
    summary="Place a draft order",
)
def place_order(order_id: UUID, container: ContainerDep, principal: Transitioner) -> OrderResponse:
    return OrderResponse.from_domain(container.orders.place(order_id))


@router.post(
    "/{order_id}/cancel",
    response_model=OrderResponse,
    summary="Cancel an order",
)
def cancel_order(
    order_id: UUID,
    container: ContainerDep,
    principal: Transitioner,
    payload: CancelOrderRequest | None = None,
) -> OrderResponse:
    reason = payload.reason if payload else None
    return OrderResponse.from_domain(container.orders.cancel(order_id, reason=reason))


@router.post(
    "/{order_id}/ship",
    response_model=OrderResponse,
    summary="Mark an order as shipped",
)
def ship_order(
    order_id: UUID,
    payload: ShipOrderRequest,
    container: ContainerDep,
    principal: Transitioner,
) -> OrderResponse:
    order = container.orders.ship(order_id, payload.carrier, payload.tracking_code)
    return OrderResponse.from_domain(order)


@router.delete(
    "/{order_id}",
    status_code=status.HTTP_404_NOT_FOUND,
    summary="Hard delete is not supported; cancel instead",
    include_in_schema=False,
)
def delete_order(order_id: UUID, principal: Reader) -> None:
    raise NotFoundError(
        "orders are never hard deleted; use POST /v1/orders/{id}/cancel",
        order_id=str(order_id),
    )
