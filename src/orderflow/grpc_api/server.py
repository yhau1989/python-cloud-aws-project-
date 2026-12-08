"""gRPC server entrypoint."""

from __future__ import annotations

import argparse
import asyncio
import logging
from concurrent import futures

import grpc

from orderflow.config import get_settings
from orderflow.container import build_container
from orderflow.grpc_api import orders_pb2_grpc
from orderflow.grpc_api.interceptors import ErrorMappingInterceptor, LoggingInterceptor
from orderflow.grpc_api.servicer import OrderServicer

logger = logging.getLogger("orderflow.grpc.server")

MAX_MESSAGE_BYTES = 4 * 1024 * 1024


def build_server(port: int = 50051, *, max_workers: int = 10) -> tuple[grpc.aio.Server, object]:
    settings = get_settings()
    container = build_container(settings)

    server = grpc.aio.server(
        futures.ThreadPoolExecutor(max_workers=max_workers),
        interceptors=(ErrorMappingInterceptor(), LoggingInterceptor()),
        maximum_concurrent_rpcs=max_workers * 4,
        options=(
            ("grpc.max_receive_message_length", MAX_MESSAGE_BYTES),
            ("grpc.max_send_message_length", MAX_MESSAGE_BYTES),
            ("grpc.keepalive_time_ms", 30_000),
            ("grpc.keepalive_timeout_ms", 10_000),
            ("grpc.http2.min_time_between_pings_ms", 10_000),
        ),
    )
    orders_pb2_grpc.add_OrderServiceServicer_to_server(
        OrderServicer(container.orders, container.tokens, stats=container.stats), server
    )
    server.add_insecure_port(f"[::]:{port}")
    return server, container


async def serve(port: int = 50051) -> None:
    server, container = build_server(port)
    await server.start()
    logger.info("grpc server listening on port %d", port)
    try:
        await server.wait_for_termination()
    finally:
        await server.stop(grace=5)
        container.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="orderflow gRPC server")
    parser.add_argument("--port", type=int, default=50051)
    args = parser.parse_args()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    asyncio.run(serve(args.port))


if __name__ == "__main__":
    main()
