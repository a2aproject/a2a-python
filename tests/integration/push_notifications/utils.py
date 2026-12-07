import contextlib
import multiprocessing
import socket
import sys
import time

import uvicorn

from a2a.utils._httpx_compat import httpx_lib


def find_free_port():
    """Finds and returns an available ephemeral localhost port."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


def run_server(app_factory, host, port) -> None:
    """Builds the application and runs it in a uvicorn server."""
    uvicorn.run(app_factory(), host=host, port=port, log_level='warning')


def wait_for_server_ready(
    url: str, timeout: int = 10, headers: dict | None = None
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


def create_app_process(app_factory, host, port) -> 'Any':  # type: ignore[name-defined]
    """Creates a separate process that builds and serves an application.

    The child receives a factory rather than an app: FastAPI apps have closures
    that can't be pickled, which 'spawn' (the only start method on Windows)
    requires. The factory must be picklable.
    """
    if sys.platform != 'win32':
        ctx = multiprocessing.get_context('fork')
    else:
        ctx = multiprocessing.get_context('spawn')

    return ctx.Process(
        target=run_server,
        args=(app_factory, host, port),
        daemon=True,
    )
