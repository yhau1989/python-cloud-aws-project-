"""gRPC interceptors.

Registered in ``server.py`` as ErrorMapping -> Logging. Both wrap every RPC, so
a new method cannot accidentally return a 200-equivalent for a domain failure or
skip access logging.

Only unary and unary-stream RPCs exist in ``orders.proto``; the client- and
bidirectional-streaming cases are intentionally unimplemented rather than
half-done - see ``docs/adr/0003-grpc-scope.md``.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Any

import grpc
from grpc import aio

from orderflow.domain.errors import OrderFlowError

logger = logging.getLogger("orderflow.grpc")


def status_code_for(exc: OrderFlowError) -> grpc.StatusCode:
    return getattr(grpc.StatusCode, exc.grpc_code, grpc.StatusCode.INTERNAL)


def abort_message(exc: OrderFlowError) -> str:
    return f"{exc.code}: {exc.message}"


class ErrorMappingInterceptor(aio.ServerInterceptor):
    """Maps domain exceptions to gRPC status codes.

    Without this, every failure would surface as UNKNOWN and clients could not
    tell 'retry me' from 'give up'.
    """

    async def intercept_service(
        self,
        continuation: Callable[[grpc.HandlerCallDetails], Any],
        handler_call_details: grpc.HandlerCallDetails,
    ) -> Any:
        handler = await continuation(handler_call_details)
        if handler is None:
            return handler

        if handler.unary_unary is not None:
            inner = handler.unary_unary

            async def _unary(request: Any, context: grpc.aio.ServicerContext) -> Any:
                try:
                    return await inner(request, context)
                except OrderFlowError as exc:
                    logger.warning(
                        "grpc domain error",
                        extra={"method": handler_call_details.method, "code": exc.code},
                    )
                    await context.abort(status_code_for(exc), abort_message(exc))

            return grpc.unary_unary_rpc_method_handler(
                _unary,
                request_deserializer=handler.request_deserializer,
                response_serializer=handler.response_serializer,
            )

        if handler.unary_stream is not None:
            inner_stream = handler.unary_stream

            async def _stream(request: Any, context: grpc.aio.ServicerContext) -> Any:
                try:
                    async for item in inner_stream(request, context):
                        yield item
                except OrderFlowError as exc:
                    logger.warning(
                        "grpc domain error (stream)",
                        extra={"method": handler_call_details.method, "code": exc.code},
                    )
                    await context.abort(status_code_for(exc), abort_message(exc))

            return grpc.unary_stream_rpc_method_handler(
                _stream,
                request_deserializer=handler.request_deserializer,
                response_serializer=handler.response_serializer,
            )

        return handler


class LoggingInterceptor(aio.ServerInterceptor):
    async def intercept_service(
        self,
        continuation: Callable[[grpc.HandlerCallDetails], Any],
        handler_call_details: grpc.HandlerCallDetails,
    ) -> Any:
        handler = await continuation(handler_call_details)
        if handler is None or handler.unary_unary is None:
            return handler
        inner = handler.unary_unary
        method = handler_call_details.method

        async def _unary(request: Any, context: grpc.aio.ServicerContext) -> Any:
            started = time.perf_counter()
            try:
                return await inner(request, context)
            finally:
                logger.info(
                    "grpc call",
                    extra={
                        "method": method,
                        "duration_ms": round((time.perf_counter() - started) * 1000, 2),
                    },
                )

        return grpc.unary_unary_rpc_method_handler(
            _unary,
            request_deserializer=handler.request_deserializer,
            response_serializer=handler.response_serializer,
        )
