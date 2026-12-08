"""Composition root.

The container builds the object graph once per process. Tests build their own
container with in-memory adapters, which is why every dependency is injected
rather than imported at module scope.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

from orderflow.config import Settings
from orderflow.patterns.circuit_breaker import BreakerConfig, CircuitBreaker
from orderflow.patterns.rate_limit import TokenBucketLimiter
from orderflow.security.tokens import TokenService
from orderflow.services.orders import LogPublisher, OrderService
from orderflow.storage.memory import InMemoryCache, InMemoryOrderRepository, InMemoryStatsRepository
from orderflow.storage.redis_cache import CachedOrderReader, RedisCache, RedisRateLimiter

logger = logging.getLogger(__name__)


@dataclass
class Container:
    settings: Settings
    tokens: TokenService
    orders: OrderService
    repo: Any
    cache: Any
    limiter: Any
    projection: Any = None
    stats: Any = None
    publisher: Any = None

    def close(self) -> None:
        return None


def build_local(settings: Settings) -> Container:
    """No external dependencies: good for `make run` without Docker."""
    repo = InMemoryOrderRepository()
    cache = InMemoryCache()
    publisher = LogPublisher()
    service = OrderService(repo, publisher=publisher)
    return Container(
        settings=settings,
        tokens=TokenService(
            settings.jwt_secret,
            issuer=settings.jwt_issuer,
            audience=settings.jwt_audience,
            ttl_seconds=settings.jwt_ttl_seconds,
        ),
        orders=service,
        repo=repo,
        cache=cache,
        limiter=TokenBucketLimiter(settings.rate_limit_rps, settings.rate_limit_burst),
        stats=InMemoryStatsRepository(),
        publisher=publisher,
    )


def build_container(settings: Settings) -> Container:
    if settings.env in {"local", "test"}:
        return build_local(settings)

    import boto3
    import redis

    from orderflow.storage.dynamo import DynamoOrderRepository
    from orderflow.storage.mysql import MysqlOrderProjection, build_engine

    dynamo_kwargs: dict[str, Any] = {"region_name": settings.aws_region}
    if settings.dynamo_endpoint_url:
        dynamo_kwargs["endpoint_url"] = settings.dynamo_endpoint_url
    resource = boto3.resource("dynamodb", **dynamo_kwargs)
    table = resource.Table(settings.dynamo_table)

    repo = DynamoOrderRepository(
        table, breaker=CircuitBreaker("dynamodb", BreakerConfig(failure_threshold=5))
    )
    redis_client = redis.Redis.from_url(
        settings.redis_url, socket_timeout=0.2, decode_responses=True
    )
    cache = RedisCache(redis_client)
    limiter = RedisRateLimiter(redis_client, settings.rate_limit_rps, settings.rate_limit_burst)

    engine = build_engine(
        settings.db_url,
        pool_size=settings.db_pool_size,
        pool_recycle=settings.db_pool_recycle_seconds,
    )
    projection = MysqlOrderProjection(engine)
    publisher = LogPublisher()

    def _load(order_id: str) -> str:
        from uuid import UUID

        return json.dumps(repo.get(UUID(order_id)).to_record())

    reader = CachedOrderReader(cache, _load, ttl_seconds=settings.cache_ttl_seconds)
    service = OrderService(repo, projection=projection, publisher=publisher, reader=reader)

    container = Container(
        settings=settings,
        tokens=TokenService(
            settings.jwt_secret,
            issuer=settings.jwt_issuer,
            audience=settings.jwt_audience,
            ttl_seconds=settings.jwt_ttl_seconds,
        ),
        orders=service,
        repo=repo,
        cache=cache,
        limiter=limiter,
        projection=projection,
        stats=projection,
        publisher=publisher,
    )

    def _close() -> None:
        engine.dispose()
        redis_client.close()

    container.close = _close  # type: ignore[method-assign]
    return container


def iter_container(settings: Settings) -> Iterator[Container]:
    container = build_container(settings)
    try:
        yield container
    finally:
        container.close()
