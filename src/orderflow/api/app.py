"""Application factory.

``create_app`` is a factory so tests get a fresh app (and a fresh in-memory
container) per case, with no global mutable state.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from orderflow import __version__
from orderflow.api.errors import install_error_handlers
from orderflow.api.middleware import (
    RateLimitMiddleware,
    RequestContextMiddleware,
    SecurityHeadersMiddleware,
)
from orderflow.api.routes import auth, ops, orders
from orderflow.config import Settings, get_settings
from orderflow.container import build_container

API_DESCRIPTION = """
Order intake and processing.

* **REST** for synchronous CRUD; **gRPC** for service-to-service bulk reads.
* Writes land in **DynamoDB** (single-table, optimistic locking).
* Reporting reads are served from an **Aurora MySQL** projection.
* **ElastiCache/Redis** provides cache-aside for hot orders and distributed rate limiting.

Authentication is `Bearer <JWT>`; each route lists the permission it requires.
"""


class _RequestIdFilter(logging.Filter):
    """Guarantees %(request_id)s resolves even for records logged outside a request."""

    def filter(self, record: logging.LogRecord) -> bool:
        if not hasattr(record, "request_id"):
            record.request_id = "-"  # type: ignore[attr-defined]
        return True


LOG_FORMAT = (
    '{"ts":"%(asctime)s","level":"%(levelname)s","logger":"%(name)s",'
    '"request_id":"%(request_id)s","msg":"%(message)s"}'
)


def _configure_logging(settings: Settings) -> None:
    level = logging.DEBUG if settings.debug else logging.INFO
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter(LOG_FORMAT))
    handler.addFilter(_RequestIdFilter())

    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(level)
    logging.getLogger("botocore").setLevel(logging.WARNING)
    logging.getLogger("urllib3").setLevel(logging.WARNING)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    _configure_logging(settings)
    container = build_container(settings)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        logging.getLogger("orderflow").info(
            "starting orderflow", extra={"env": settings.env, "version": __version__}
        )
        try:
            yield
        finally:
            container.close()

    app = FastAPI(
        title="OrderFlow API",
        version=__version__,
        description=API_DESCRIPTION,
        docs_url="/docs" if settings.docs_enabled else None,
        redoc_url=None,
        openapi_url="/openapi.json" if settings.docs_enabled else None,
        lifespan=lifespan,
    )

    app.state.container = container
    app.state.limiter = container.limiter
    app.state.settings = settings

    install_error_handlers(app)

    app.add_middleware(RateLimitMiddleware, enabled=settings.rate_limit_rps > 0)
    app.add_middleware(SecurityHeadersMiddleware)
    app.add_middleware(RequestContextMiddleware)
    if settings.docs_enabled:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=["http://localhost:3000"],
            allow_methods=["GET", "POST"],
            allow_headers=["authorization", "content-type", "x-request-id"],
            max_age=600,
        )

    app.include_router(ops.router)
    app.include_router(auth.router)
    app.include_router(orders.router)

    return app
