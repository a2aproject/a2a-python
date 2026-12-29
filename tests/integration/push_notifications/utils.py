import contextlib
import multiprocessing
import socket
import time

from collections.abc import Callable, Iterator

import uvicorn

from a2a.utils._httpx_compat import httpx_lib
from starlette.types import ASGIApp


def find_free_port():
    """Finds and returns an available ephemeral localhost port."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


def run_server(
    app_factory: Callable[..., ASGIApp], args: tuple[str, ...], port: int
) -> None:
    """Builds the application and runs it in a uvicorn server."""
    uvicorn.run(
        app_factory(*args), host='127.0.0.1', port=port, log_level='warning'
    )


def wait_for_server_ready(
    url: str, timeout: float = 30, headers: dict | None = None
) -> None:
    """Polls the provided URL endpoint until the server is up."""
    start_time = time.time()
    while True:
        with contextlib.suppress(httpx_lib.ConnectError):
            with httpx_lib.Client(headers=headers) as client:
                response = client.get(url)
                if response.status_code == 200:
                    return
        if time.time() - start_time > timeout:
            raise TimeoutError(
                f'Server at {url} failed to start after {timeout}s'
            )
        time.sleep(0.1)


@contextlib.contextmanager
def serve_app(
    app_factory: Callable[..., ASGIApp],
    *args: str,
    port: int,
    ready_path: str,
    ready_headers: dict[str, str] | None = None,
    ready_timeout: float = 30,
    stop_timeout: float = 5,
) -> Iterator[str]:
    """Serves ``app_factory(*args)`` from a separate process and yields its URL.

    The process is spawned, not forked: pytest has other threads by now (gRPC,
    database drivers), and a forked child can deadlock on a lock one of them
    held. The factory must be importable by the child, as apps can't be pickled.

    The process is always gone on exit. A uvicorn server that is stuck ignores
    SIGTERM, and multiprocessing would then wait for it forever when pytest
    exits, so it is killed after ``stop_timeout``.
    """
    process = multiprocessing.get_context('spawn').Process(
        target=run_server, args=(app_factory, args, port), daemon=True
    )
    process.start()
    url = f'http://127.0.0.1:{port}'
    try:
        wait_for_server_ready(
            f'{url}{ready_path}', timeout=ready_timeout, headers=ready_headers
        )
        yield url
    finally:
        process.terminate()
        process.join(stop_timeout)
        if process.is_alive():
            process.kill()
            process.join()
