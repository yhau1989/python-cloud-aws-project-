"""HTTP middleware.

Order matters and is fixed by ``create_app``:
  RequestContext (id + timing) -> SecurityHeaders -> RateLimit -> routes

Rate limiting runs before routing so unauthenticated traffic cannot reach the
handlers. Auth is deliberately not middleware: keeping it in dependencies makes
the permission requirement visible on each route.
"""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Awaitable, Callable

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from orderflow.security import fingerprint

logger = logging.getLogger("orderflow.access")

REQUEST_ID_HEADER = "x-request-id"
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Permissions-Policy": "geolocation=(), microphone=(), camera=()",
    "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'",
    "Cache-Control": "no-store",
}
SENSITIVE_PATHS = frozenset({"/docs", "/redoc", "/openapi.json"})


def _client_key(request: Request) -> str:
    auth = request.headers.get("authorization", "")
    if auth:
        return f"tok:{fingerprint(auth)}"
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        host = forwarded.split(",")[0].strip()
    elif request.client is not None:
        host = request.client.host
    else:
        host = "unknown"
    return f"ip:{host}"


class RequestContextMiddleware(BaseHTTPMiddleware):
    async def dispatch(
        self, request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        request_id = request.headers.get(REQUEST_ID_HEADER) or uuid.uuid4().hex
        request.state.request_id = request_id
        started = time.perf_counter()
        try:
            response = await call_next(request)
        except Exception:
            elapsed_ms = (time.perf_counter() - started) * 1000
            logger.exception(
                "unhandled error",
                extra={
                    "request_id": request_id,
                    "method": request.method,
                    "path": request.url.path,
                    "duration_ms": round(elapsed_ms, 2),
                },
            )
            raise
        elapsed_ms = (time.perf_counter() - started) * 1000
        response.headers[REQUEST_ID_HEADER] = request_id
        response.headers["Server-Timing"] = f"app;dur={elapsed_ms:.1f}"
        logger.info(
            "request",
            extra={
                "request_id": request_id,
                "method": request.method,
                "path": request.url.path,
                "status": response.status_code,
                "duration_ms": round(elapsed_ms, 2),
            },
        )
        return response


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(
        self, request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        response = await call_next(request)
        for header, value in SECURITY_HEADERS.items():
            response.headers.setdefault(header, value)
        if request.url.path not in SENSITIVE_PATHS and request.url.path.startswith("/v1/auth"):
            response.headers["Cache-Control"] = "no-store"
        return response


class RateLimitMiddleware(BaseHTTPMiddleware):
    def __init__(self, app: object, *, enabled: bool = True) -> None:
        super().__init__(app)  # type: ignore[arg-type]
        self._enabled = enabled

    async def dispatch(
        self, request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        if not self._enabled or request.url.path in {"/health", "/health/live"}:
            return await call_next(request)

        limiter = getattr(request.app.state, "limiter", None)
        if limiter is None:
            return await call_next(request)

        decision = limiter.allow(_client_key(request))
        if not decision.allowed:
            logger.warning(
                "rate limited",
                extra={"request_id": getattr(request.state, "request_id", None)},
            )
            return JSONResponse(
                status_code=429,
                content={
                    "code": "rate_limited",
                    "message": "rate limit exceeded",
                    "details": {"retry_after_ms": decision.retry_after_ms},
                    "request_id": getattr(request.state, "request_id", None),
                },
                headers={
                    "Retry-After": str(max(1, decision.retry_after_ms // 1000)),
                    **SECURITY_HEADERS,
                },
            )

        response = await call_next(request)
        response.headers["X-RateLimit-Remaining"] = str(decision.remaining)
        return response
