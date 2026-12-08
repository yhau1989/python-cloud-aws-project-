"""Error handling.

Everything that reaches the client is a ``{code, message, details, request_id}``
envelope. Internal exception text is never returned; it is logged with the
request id so support can correlate.
"""

from __future__ import annotations

import logging

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from orderflow.domain.errors import OrderFlowError, RateLimited

logger = logging.getLogger("orderflow.errors")


def _request_id(request: Request) -> str | None:
    return getattr(request.state, "request_id", None)


def install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(OrderFlowError)
    async def _domain_error(request: Request, exc: OrderFlowError) -> JSONResponse:
        headers: dict[str, str] = {}
        if isinstance(exc, RateLimited):
            headers["Retry-After"] = str(max(1, exc.retry_after_ms // 1000))
        if exc.http_status >= 500:
            logger.error(
                "domain error",
                extra={"request_id": _request_id(request), "code": exc.code},
            )
        payload = exc.to_dict()
        payload["request_id"] = _request_id(request)
        return JSONResponse(status_code=exc.http_status, content=payload, headers=headers)

    @app.exception_handler(RequestValidationError)
    async def _validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        fields = [
            {
                "field": ".".join(str(part) for part in error["loc"] if part != "body"),
                "message": error["msg"],
                "type": error["type"],
            }
            for error in exc.errors()
        ]
        return JSONResponse(
            status_code=422,
            content={
                "code": "validation_error",
                "message": "request body or parameters failed validation",
                "request_id": _request_id(request),
                "errors": fields,
            },
        )

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "code": f"http_{exc.status_code}",
                "message": str(exc.detail),
                "request_id": _request_id(request),
            },
            headers=getattr(exc, "headers", None),
        )

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception) -> JSONResponse:
        logger.exception("unhandled exception", extra={"request_id": _request_id(request)})
        return JSONResponse(
            status_code=500,
            content={
                "code": "internal_error",
                "message": "an unexpected error occurred",
                "request_id": _request_id(request),
            },
        )
