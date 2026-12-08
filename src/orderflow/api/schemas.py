"""HTTP schemas.

Response models are explicit so that internal fields (version, storage keys) can
never leak by accident when the domain object grows.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from orderflow.domain.enums import Currency, OrderStatus
from orderflow.domain.order import Order
from orderflow.security import normalise_text

SKU_PATTERN = r"^[A-Z0-9][A-Z0-9\-]{1,63}$"


class LineRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sku: Annotated[str, Field(pattern=SKU_PATTERN)]
    quantity: Annotated[int, Field(ge=1, le=10_000)]
    unit_price: Annotated[Decimal, Field(gt=0, max_digits=12, decimal_places=2)]

    @field_validator("unit_price", mode="before")
    @classmethod
    def _no_float(cls, value: object) -> object:
        if isinstance(value, float):
            raise ValueError("unit_price must be a string or int, not float")
        return value


class CreateOrderRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    customer_id: Annotated[str, Field(min_length=1, max_length=64)]
    currency: Currency = Currency.USD
    lines: Annotated[list[LineRequest], Field(min_length=0, max_length=200)] = []

    @field_validator("customer_id")
    @classmethod
    def _clean_customer(cls, value: str) -> str:
        cleaned = normalise_text(value, max_len=64)
        if not cleaned:
            raise ValueError("customer_id is required")
        return cleaned


class CancelOrderRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: Annotated[str | None, Field(max_length=280)] = None


class ShipOrderRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    carrier: Annotated[str, Field(min_length=1, max_length=64)]
    tracking_code: Annotated[str, Field(pattern=r"^[A-Za-z0-9\-]{4,64}$")]


class LineResponse(BaseModel):
    sku: str
    quantity: int
    unit_price: str
    currency: Currency


class OrderResponse(BaseModel):
    order_id: UUID
    customer_id: str
    status: OrderStatus
    currency: Currency
    total_amount: str
    lines: list[LineResponse]
    version: int
    created_at: datetime
    updated_at: datetime

    @classmethod
    def from_domain(cls, order: Order) -> OrderResponse:
        return cls(
            order_id=order.order_id,
            customer_id=order.customer_id,
            status=order.status,
            currency=order.currency,
            total_amount=order.total.to_str(),
            lines=[
                LineResponse(
                    sku=line.sku,
                    quantity=line.quantity,
                    unit_price=line.unit_price.to_str(),
                    currency=line.unit_price.currency,
                )
                for line in order.lines
            ],
            version=order.version,
            created_at=order.created_at,
            updated_at=order.updated_at,
        )


class PageMeta(BaseModel):
    count: int
    limit: int
    next_cursor: str | None = None


class OrderListResponse(BaseModel):
    data: list[OrderResponse]
    meta: PageMeta


class StatsResponse(BaseModel):
    since_days: int
    by_status: dict[str, int]
    total_orders: int


class HealthResponse(BaseModel):
    status: Literal["ok", "degraded"]
    version: str
    checks: dict[str, str]


class ErrorResponse(BaseModel):
    code: str
    message: str
    details: dict[str, object] | None = None
    request_id: str | None = None
    errors: list[dict[str, object]] | None = None
