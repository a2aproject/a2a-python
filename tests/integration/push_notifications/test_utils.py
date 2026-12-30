import contextlib
import multiprocessing
import threading

from collections.abc import AsyncIterator

import pytest

from starlette.applications import Starlette

from .utils import find_free_port, serve_app


def create_stuck_app() -> Starlette:
    """Creates an app whose startup blocks forever, so SIGTERM has no effect."""

    @contextlib.asynccontextmanager
    async def lifespan(_: Starlette) -> AsyncIterator[None]:
        threading.Event().wait()
        yield

    return Starlette(lifespan=lifespan)


def test_serve_app_kills_a_server_that_never_starts() -> None:
    with (
        pytest.raises(TimeoutError, match='failed to start'),
        serve_app(
            create_stuck_app,
            port=find_free_port(),
            ready_path='/',
            ready_timeout=5,
            stop_timeout=1,
        ),
    ):
        pytest.fail('the server should not become ready')

    assert multiprocessing.active_children() == []
