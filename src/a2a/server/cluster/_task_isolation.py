"""Cancel-scope isolation for short-lived database tasks."""

import asyncio
import logging

from collections.abc import Callable, Coroutine
from typing import Any, TypeVar


logger = logging.getLogger(__name__)

_T = TypeVar('_T')


async def run_in_isolated_task(
    coro: Coroutine[Any, Any, _T],
    *,
    spawn: Callable[[Coroutine[Any, Any, _T]], asyncio.Task[_T]],
    on_abandoned: Callable[[_T], None] | None = None,
    abandoned_log: str = 'Abandoned DB operation failed',
    log: logging.Logger = logger,
) -> _T:
    """Runs a DB round-trip in its own task outside caller cancel scopes.

    Streaming callers such as `sse-starlette` cancel through a level-triggered
    anyio cancel scope, which re-cancels every `await` during session teardown
    and leaves broken connections in the pool. Isolating each round-trip in an
    `asyncio.Task` lets the operation finish and return its connection cleanly
    even when the caller is cancelled.
    """
    task = spawn(coro)
    waiter: asyncio.Future[_T] = asyncio.get_running_loop().create_future()

    def _on_done(completed: asyncio.Task[_T]) -> None:
        if completed.cancelled():
            if not waiter.done():
                waiter.cancel()
            return
        exc = completed.exception()
        if waiter.done():
            if exc is not None:
                log.debug(abandoned_log, exc_info=exc)
            elif on_abandoned is not None:
                on_abandoned(completed.result())
            return
        if exc is not None:
            waiter.set_exception(exc)
        else:
            waiter.set_result(completed.result())

    task.add_done_callback(_on_done)
    try:
        return await waiter
    except BaseException:
        # Cancellation can hit after `_on_done` resolved `waiter` and before
        # `await waiter` resumed, so `_on_done` did not run `on_abandoned`.
        if (
            waiter.done()
            and not waiter.cancelled()
            and waiter.exception() is None
            and on_abandoned is not None
        ):
            on_abandoned(waiter.result())
        raise
