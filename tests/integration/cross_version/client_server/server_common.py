import argparse
import collections.abc
import socket

from pathlib import Path
from typing import AsyncGenerator

import grpc
import uvicorn

from fastapi import FastAPI
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request


async def run_server(
    create_app: collections.abc.Callable[[int, int, grpc.aio.Server], FastAPI],
) -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument('--http-port', type=int, default=0)
    parser.add_argument('--grpc-port', type=int, default=0)
    parser.add_argument('--port-file', type=Path)
    args = parser.parse_args()

    with socket.socket() as http_socket:
        http_socket.bind(('127.0.0.1', args.http_port))
        http_port = http_socket.getsockname()[1]
        grpc_server = grpc.aio.server(options=(('grpc.so_reuseport', 0),))
        try:
            grpc_port = grpc_server.add_insecure_port(
                f'127.0.0.1:{args.grpc_port}'
            )
            app = create_app(http_port, grpc_port, grpc_server)
            await grpc_server.start()
            print(f'SERVER: http_port={http_port}, grpc_port={grpc_port}')
            if args.port_file is not None:
                port_file = args.port_file
                temp_file = port_file.with_name(port_file.name + '.tmp')
                temp_file.write_text(str(http_port), encoding='utf-8')
                temp_file.replace(port_file)

            server = uvicorn.Server(uvicorn.Config(app, port=http_port))
            await server.serve(sockets=[http_socket])
        finally:
            await grpc_server.stop(None)


class PrintingAsyncGenerator(collections.abc.AsyncGenerator):
    """
    Wraps an async generator to print items as they are yielded,
    fully supporting bi-directional flow (asend, athrow, aclose).
    """

    def __init__(self, url: str, ag: AsyncGenerator):
        self.url = url
        self._ag = ag

    async def asend(self, value):
        # Forward the sent value to the underlying async generator
        result = await self._ag.asend(value)
        print(f'PrintingAsyncGenerator::Generated: {self.url} {result}')
        return result

    async def athrow(self, typ, val=None, tb=None):
        # Forward exceptions to the underlying async generator
        result = await self._ag.athrow(typ, val, tb)
        print(
            f'PrintingAsyncGenerator::Generated (via athrow): {self.url} {result}'
        )
        return result

    async def aclose(self):
        # Gracefully shut down the underlying generator
        await self._ag.aclose()


class CustomLoggingMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        print('-' * 80)
        print(f'REQUEST: {request.method} {request.url}')
        print(f'REQUEST BODY: {await request.body()}')

        response = await call_next(request)
        # Disabled by default. Can hang the test if enabled.
        # response.body_iterator = PrintingAsyncGenerator(request.url, response.body_iterator)

        print('-' * 80)
        return response
