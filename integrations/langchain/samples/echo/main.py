"""CLI entry point for the echo sample.

Run from `integrations/langchain`:

```bash
# Server and interactive client together (default):
uv run --group sample-echo python -m samples.echo.main

# Or in two terminals:
uv run --group sample-echo python -m samples.echo.main serve
uv run --group sample-echo python -m samples.echo.main chat --url http://127.0.0.1:8000
```
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib

from samples.echo.client import chat
from samples.echo.server import build_server, serve


DEFAULT_HOST = '127.0.0.1'
DEFAULT_PORT = 8000


async def serve_and_chat(host: str, port: int) -> None:
    """Starts the server in-process, runs the chat loop, then shuts down."""
    base_url = f'http://{host}:{port}'
    server = build_server(host, port, log_level='warning')
    server_task = asyncio.create_task(server.serve())
    try:
        while not server.started:
            if server_task.done():
                await server_task
                return
            await asyncio.sleep(0.05)
        await chat(base_url)
    finally:
        server.should_exit = True
        await server_task


def main() -> None:
    """Parses CLI arguments and runs the requested mode."""
    server_args = argparse.ArgumentParser(add_help=False)
    server_args.add_argument('--host', default=DEFAULT_HOST)
    server_args.add_argument('--port', type=int, default=DEFAULT_PORT)

    parser = argparse.ArgumentParser(description='A2A LangChain echo sample')
    parser.set_defaults(mode='demo', host=DEFAULT_HOST, port=DEFAULT_PORT)
    subparsers = parser.add_subparsers(dest='mode')
    subparsers.add_parser(
        'demo', parents=[server_args], help='Run server and client (default)'
    )
    subparsers.add_parser(
        'serve', parents=[server_args], help='Run server only'
    )
    chat_parser = subparsers.add_parser(
        'chat', help='Connect client to a running server'
    )
    chat_parser.add_argument(
        '--url', default=f'http://{DEFAULT_HOST}:{DEFAULT_PORT}'
    )

    args = parser.parse_args()
    if args.mode == 'serve':
        asyncio.run(serve(args.host, args.port))
    elif args.mode == 'chat':
        asyncio.run(chat(args.url))
    else:
        asyncio.run(serve_and_chat(args.host, args.port))


if __name__ == '__main__':
    with contextlib.suppress(KeyboardInterrupt):
        main()
