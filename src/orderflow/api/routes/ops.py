"""Operational endpoints: health, readiness and stats."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Response

from orderflow import __version__
from orderflow.api.deps import ContainerDep, requires
from orderflow.api.schemas import HealthResponse, StatsResponse
from orderflow.security.tokens import Principal

router = APIRouter(tags=["ops"])

Reader = Annotated[Principal, Depends(requires("orders:read"))]


@router.get("/health", response_model=HealthResponse, summary="Liveness + dependency state")
def health(container: ContainerDep) -> HealthResponse:
    checks = {"cache": "degraded" if getattr(container.cache, "degraded", False) else "ok"}
    status = "degraded" if "degraded" in checks.values() else "ok"
    return HealthResponse(status=status, version=__version__, checks=checks)


@router.get("/health/live", include_in_schema=False)
def live() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/health/ready", response_model=HealthResponse, summary="Readiness probe")
def ready(container: ContainerDep, response: Response) -> HealthResponse:
    checks = {"cache": "degraded" if getattr(container.cache, "degraded", False) else "ok"}
    if not hasattr(container.repo, "get"):
        checks["orders_store"] = "unavailable"
        response.status_code = 503
    else:
        checks["orders_store"] = "ok"
    degraded = any(value != "ok" for value in checks.values())
    return HealthResponse(
        status="degraded" if degraded else "ok", version=__version__, checks=checks
    )


@router.get("/v1/stats/orders", response_model=StatsResponse, summary="Orders grouped by status")
def order_stats(
    container: ContainerDep,
    principal: Reader,
    since_days: Annotated[int, Query(ge=1, le=365)] = 7,
) -> StatsResponse:
    projection = container.projection
    if projection is not None:
        by_status = projection.count_by_status(since_days)
    else:
        by_status = container.repo.count_by_status(since_days)
    return StatsResponse(
        since_days=since_days,
        by_status=by_status,
        total_orders=sum(by_status.values()),
    )
