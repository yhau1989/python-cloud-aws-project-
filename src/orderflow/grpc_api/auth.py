"""gRPC authentication.

``grpc.aio.ServicerContext`` does not allow arbitrary attribute injection, so the
principal is resolved from call metadata inside a decorator instead of an
interceptor. Every RPC declares the permission it needs at the method, which
mirrors how the REST routes declare ``Depends(requires(...))``.
"""

from __future__ import annotations

import functools
import inspect
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar

import grpc

from orderflow.domain.errors import AuthError
from orderflow.security.tokens import Principal, TokenService

AUTH_KEY = "authorization"

F = TypeVar("F", bound=Callable[..., Any])


def bearer_from(context: grpc.aio.ServicerContext) -> str:
    for item in context.invocation_metadata():
        if item.key.lower() == AUTH_KEY:
            scheme, _, token = item.value.partition(" ")
            if scheme.lower() == "bearer" and token.strip():
                return token.strip()
            raise AuthError("authorization metadata must be 'Bearer <token>'")
    raise AuthError("missing authorization metadata")


def authenticated(permission: str) -> Callable[[F], F]:
    """Inject a verified ``Principal`` as the last positional argument."""

    def decorator(fn: F) -> F:
        if inspect.isasyncgenfunction(fn):

            @functools.wraps(fn)
            async def stream_wrapper(
                self: Any, request: Any, context: grpc.aio.ServicerContext
            ) -> Any:
                principal = _principal(self, context, permission)
                async for item in fn(self, request, context, principal):
                    yield item

            return stream_wrapper  # type: ignore[return-value]

        @functools.wraps(fn)
        async def wrapper(
            self: Any, request: Any, context: grpc.aio.ServicerContext
        ) -> Awaitable[Any]:
            principal = _principal(self, context, permission)
            return await fn(self, request, context, principal)

        return wrapper  # type: ignore[return-value]

    return decorator


def _principal(self: Any, context: grpc.aio.ServicerContext, permission: str) -> Principal:
    tokens: TokenService = self.tokens
    principal = tokens.verify(bearer_from(context))
    principal.require(permission)
    return principal
