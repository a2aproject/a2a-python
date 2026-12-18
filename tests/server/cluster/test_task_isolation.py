"""Unit tests for `run_in_isolated_task`."""

import asyncio
import gc
import logging

from collections.abc import Coroutine
from typing import Any, TypeVar

import pytest

from a2a.server.cluster._task_isolation import run_in_isolated_task


_T = TypeVar('_T')


def _spawn_tracked(
    in_flight: set[asyncio.Task[Any]],
) -> Any:
    def _spawn(coro: Coroutine[Any, Any, _T]) -> asyncio.Task[_T]:
        task: asyncio.Task[_T] = asyncio.create_task(coro)
        in_flight.add(task)
        task.add_done_callback(in_flight.discard)
        return task

    return _spawn


@pytest.mark.asyncio
async def test_returns_result_and_runs_spawn_discard_before_return() -> None:
    """Returns the coroutine result after `spawn`'s done callback has run."""
    in_flight: set[asyncio.Task[Any]] = set()
    observed_in_flight: list[int] = []

    async def _work() -> str:
        observed_in_flight.append(len(in_flight))
        await asyncio.sleep(0)
        return 'ok'

    result = await run_in_isolated_task(
        _work(), spawn=_spawn_tracked(in_flight)
    )

    assert result == 'ok'
    assert observed_in_flight == [1]
    assert not in_flight


@pytest.mark.asyncio
async def test_propagates_exception() -> None:
    """Propagates exceptions raised by the isolated coroutine to the caller."""
    in_flight: set[asyncio.Task[Any]] = set()

    async def _boom() -> None:
        await asyncio.sleep(0)
        raise RuntimeError('db failed')

    with pytest.raises(RuntimeError, match='db failed'):
        await run_in_isolated_task(_boom(), spawn=_spawn_tracked(in_flight))

    assert not in_flight


@pytest.mark.asyncio
async def test_caller_cancelled_lets_isolated_task_finish() -> None:
    """Cancelling the caller leaves the isolated task running to completion."""
    in_flight: set[asyncio.Task[Any]] = set()
    started = asyncio.Event()
    release = asyncio.Event()
    finished = asyncio.Event()

    async def _work() -> str:
        started.set()
        await release.wait()
        finished.set()
        return 'completed'

    caller = asyncio.create_task(
        run_in_isolated_task(_work(), spawn=_spawn_tracked(in_flight))
    )
    await started.wait()
    caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller

    assert len(in_flight) == 1
    assert not finished.is_set()

    release.set()
    await asyncio.wait_for(finished.wait(), timeout=2.0)
    await asyncio.sleep(0)
    assert not in_flight


@pytest.mark.asyncio
async def test_on_abandoned_called_when_caller_cancelled_before_finish() -> (
    None
):
    """Calls `on_abandoned` with the result when the caller was cancelled."""
    in_flight: set[asyncio.Task[Any]] = set()
    started = asyncio.Event()
    release = asyncio.Event()
    abandoned: list[str] = []
    abandoned_event = asyncio.Event()

    def _record_abandoned(value: str) -> None:
        abandoned.append(value)
        abandoned_event.set()

    async def _work() -> str:
        started.set()
        await release.wait()
        return 'late-result'

    caller = asyncio.create_task(
        run_in_isolated_task(
            _work(),
            spawn=_spawn_tracked(in_flight),
            on_abandoned=_record_abandoned,
        )
    )
    await started.wait()
    caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller

    release.set()
    await asyncio.wait_for(abandoned_event.wait(), timeout=2.0)
    assert abandoned == ['late-result']
    assert not in_flight


@pytest.mark.asyncio
async def test_on_abandoned_called_when_caller_cancelled_after_resolution() -> (
    None
):
    """Calls `on_abandoned` if caller is cancelled as the waiter resolves."""
    in_flight: set[asyncio.Task[Any]] = set()
    started = asyncio.Event()
    release = asyncio.Event()
    abandoned: list[str] = []

    async def _work() -> str:
        started.set()
        await release.wait()
        return 'raced-result'

    caller = asyncio.create_task(
        run_in_isolated_task(
            _work(),
            spawn=_spawn_tracked(in_flight),
            on_abandoned=abandoned.append,
        )
    )
    await started.wait()

    # Let the isolated task finish and resolve `waiter`, then cancel `caller`
    # before `caller` has a chance to resume from `await waiter`.
    isolated_task = next(iter(in_flight))
    release.set()
    await isolated_task
    caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller

    assert abandoned == ['raced-result']
    assert not in_flight


@pytest.mark.asyncio
async def test_abandoned_failure_logged_at_debug(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Logs abandoned task failures at DEBUG without unretrieved exceptions."""
    in_flight: set[asyncio.Task[Any]] = set()
    started = asyncio.Event()
    release = asyncio.Event()
    abandoned: list[Any] = []
    custom_log = logging.getLogger('tests.server.cluster.test_task_isolation')

    loop = asyncio.get_running_loop()
    loop_errors: list[dict[str, Any]] = []
    orig_handler = loop.get_exception_handler()

    def _capture(
        _loop: asyncio.AbstractEventLoop, context: dict[str, Any]
    ) -> None:
        loop_errors.append(context)

    loop.set_exception_handler(_capture)
    try:

        async def _fail() -> str:
            started.set()
            await release.wait()
            raise ValueError('transient failure')

        with caplog.at_level(logging.DEBUG, logger=custom_log.name):
            caller = asyncio.create_task(
                run_in_isolated_task(
                    _fail(),
                    spawn=_spawn_tracked(in_flight),
                    on_abandoned=abandoned.append,
                    abandoned_log='Custom abandoned error',
                    log=custom_log,
                )
            )
            await started.wait()
            done_event = asyncio.Event()
            next(iter(in_flight)).add_done_callback(lambda _t: done_event.set())
            caller.cancel()
            with pytest.raises(asyncio.CancelledError):
                await caller

            release.set()
            await asyncio.wait_for(done_event.wait(), timeout=2.0)
            await asyncio.sleep(0)

        gc.collect()
        await asyncio.sleep(0)

        assert not abandoned
        assert not in_flight
        assert not loop_errors
        records = [
            r
            for r in caplog.records
            if r.name == custom_log.name and r.levelno == logging.DEBUG
        ]
        assert len(records) == 1
        assert records[0].getMessage() == 'Custom abandoned error'
        assert records[0].exc_info is not None
        assert isinstance(records[0].exc_info[1], ValueError)
    finally:
        loop.set_exception_handler(orig_handler)


@pytest.mark.asyncio
async def test_caller_cancelled_after_failure_consumes_waiter_exception() -> (
    None
):
    """Consumes waiter exception when caller is cancelled as the task fails."""
    in_flight: set[asyncio.Task[Any]] = set()
    started = asyncio.Event()
    release = asyncio.Event()
    abandoned: list[Any] = []

    loop = asyncio.get_running_loop()
    loop_errors: list[dict[str, Any]] = []
    orig_handler = loop.get_exception_handler()

    def _capture(
        _loop: asyncio.AbstractEventLoop, context: dict[str, Any]
    ) -> None:
        loop_errors.append(context)

    loop.set_exception_handler(_capture)
    try:

        async def _fail() -> str:
            started.set()
            await release.wait()
            raise RuntimeError('raced failure')

        caller = asyncio.create_task(
            run_in_isolated_task(
                _fail(),
                spawn=_spawn_tracked(in_flight),
                on_abandoned=abandoned.append,
            )
        )
        await started.wait()
        isolated_task = next(iter(in_flight))
        release.set()
        with pytest.raises(RuntimeError, match='raced failure'):
            await isolated_task
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller

        gc.collect()
        await asyncio.sleep(0)

        assert not abandoned
        assert not in_flight
        assert not loop_errors
    finally:
        loop.set_exception_handler(orig_handler)


@pytest.mark.asyncio
async def test_isolated_task_cancelled_cancels_caller() -> None:
    """Cancelling the isolated task itself cancels the awaiting caller."""
    in_flight: set[asyncio.Task[Any]] = set()
    started = asyncio.Event()
    abandoned: list[Any] = []

    async def _hang() -> str:
        started.set()
        await asyncio.Event().wait()
        return 'unreachable'

    caller = asyncio.create_task(
        run_in_isolated_task(
            _hang(),
            spawn=_spawn_tracked(in_flight),
            on_abandoned=abandoned.append,
        )
    )
    await started.wait()
    isolated_task = next(iter(in_flight))
    isolated_task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await caller

    assert not abandoned
    assert not in_flight
