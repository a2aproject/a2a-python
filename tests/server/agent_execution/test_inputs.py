import asyncio
import sys

import pytest

from a2a.server.agent_execution._live_inbox import QueuedInput
from a2a.server.agent_execution.context import RequestContext
from a2a.server.agent_execution.inputs import (
    ClientInput,
    TaskInputs,
)
from a2a.server.cluster.version import TaskVersion
from a2a.server.context import ServerCallContext
from a2a.types.a2a_pb2 import Message


def _input(message_id: str) -> QueuedInput:
    context = ServerCallContext()
    return QueuedInput(
        ClientInput(Message(message_id=message_id), context),
        RequestContext(context),
    )


def _ids(items: list[ClientInput]) -> list[str]:
    return [item.message.message_id for item in items]


@pytest.mark.asyncio
async def test_pending_takes_what_arrived_without_waiting() -> None:
    inputs = TaskInputs()
    first, second = _input('a'), _input('b')
    assert inputs.pending() == []
    inputs._put(first)  # noqa: SLF001
    inputs._put(second)  # noqa: SLF001

    assert _ids(inputs.pending()) == ['a', 'b']
    assert inputs.pending() == []
    assert first.outcome.result() is None
    assert second.outcome.result() is None


@pytest.mark.asyncio
async def test_async_for_waits_and_ends_when_closed() -> None:
    inputs = TaskInputs()
    seen: list[str] = []

    async def read() -> None:
        async for item in inputs:
            seen.append(item.message.message_id)

    reader = asyncio.create_task(read())
    inputs._put(_input('a'))  # noqa: SLF001
    await asyncio.sleep(0)
    inputs._put(_input('b'))  # noqa: SLF001
    await asyncio.sleep(0)
    inputs.close()
    await asyncio.wait_for(reader, 1)

    assert seen == ['a', 'b']


@pytest.mark.asyncio
async def test_cancelling_a_waiting_reader_loses_nothing() -> None:
    inputs = TaskInputs()
    reader = asyncio.create_task(anext(aiter(inputs)))
    await asyncio.sleep(0)
    reader.cancel()
    with pytest.raises(asyncio.CancelledError):
        await reader

    inputs._put(_input('a'))  # noqa: SLF001

    assert (await anext(aiter(inputs))).message.message_id == 'a'


@pytest.mark.asyncio
async def test_closed_inbox_takes_nothing() -> None:
    inputs = TaskInputs()
    inputs.close()
    inputs.close()

    assert inputs.is_closed
    assert not inputs._put(_input('a'))  # noqa: SLF001
    assert TaskInputs(closed=True).is_closed


@pytest.mark.asyncio
async def test_close_and_drain_returns_unread_input_untaken() -> None:
    inputs = TaskInputs()
    item = _input('a')
    inputs._put(item)  # noqa: SLF001

    assert inputs._close_and_drain() == [item]  # noqa: SLF001
    assert inputs.is_closed
    assert not item.outcome.done()


@pytest.mark.asyncio
async def test_drop_reports_why_and_take_after_drop_changes_nothing() -> None:
    item = _input('a')
    item.drop('FAILED_PRECONDITION', 'ended')
    item.take()
    item.mark_saved(TaskVersion(3))

    assert item.saved.result() is None
    error = item.outcome.result()
    assert error is not None
    assert error.code == 'FAILED_PRECONDITION'


@pytest.mark.asyncio
async def test_interrupt_cancels_the_block_and_keeps_the_input() -> None:
    inputs = TaskInputs()
    entered = asyncio.Event()
    reached_end = False

    async def stream_reply() -> None:
        nonlocal reached_end
        await asyncio.sleep(10)
        reached_end = True

    async def agent() -> bool:
        async with inputs.interrupt_on_input() as interrupt:
            entered.set()
            await stream_reply()
        return interrupt.interrupted

    task = asyncio.create_task(agent())
    await asyncio.wait_for(entered.wait(), 5)
    inputs._put(_input('stop'))  # noqa: SLF001

    assert await asyncio.wait_for(task, 1)
    assert not reached_end
    assert _ids(inputs.pending()) == ['stop']


@pytest.mark.asyncio
async def test_interrupt_fires_on_input_that_arrived_before_the_block() -> None:
    inputs = TaskInputs()
    inputs._put(_input('early'))  # noqa: SLF001

    async with inputs.interrupt_on_input() as interrupt:
        await asyncio.sleep(10)

    assert interrupt.interrupted
    assert len(inputs.pending()) == 1


@pytest.mark.asyncio
async def test_interrupt_never_fires_on_a_closed_inbox() -> None:
    inputs = TaskInputs(closed=True)

    async with inputs.interrupt_on_input() as interrupt:
        await asyncio.sleep(0.01)

    assert not interrupt.interrupted


@pytest.mark.asyncio
async def test_block_that_finishes_is_not_interrupted() -> None:
    inputs = TaskInputs()

    async with inputs.interrupt_on_input() as interrupt:
        await asyncio.sleep(0)

    assert not interrupt.interrupted
    # The task can keep awaiting: no cancellation is left behind.
    await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_outside_cancellation_passes_through_the_scope() -> None:
    inputs = TaskInputs()
    entered = asyncio.Event()

    async def agent() -> None:
        async with inputs.interrupt_on_input():
            entered.set()
            await asyncio.sleep(10)

    task = asyncio.create_task(agent())
    await asyncio.wait_for(entered.wait(), 5)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.skipif(
    sys.version_info < (3, 11),
    reason='Python 3.10 cannot tell two cancellations of a task apart',
)
@pytest.mark.asyncio
async def test_outside_cancellation_racing_an_interrupt_passes_through() -> (
    None
):
    inputs = TaskInputs()
    entered = asyncio.Event()

    async def agent() -> None:
        async with inputs.interrupt_on_input():
            entered.set()
            await asyncio.sleep(10)

    task = asyncio.create_task(agent())
    await entered.wait()
    # Both cancellations land before the task runs again.
    inputs._put(_input('a'))  # noqa: SLF001
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
async def test_task_keeps_working_after_an_interrupt() -> None:
    inputs = TaskInputs()
    entered = asyncio.Event()

    async def agent() -> str:
        async with inputs.interrupt_on_input():
            entered.set()
            await asyncio.sleep(10)
        # An interrupted scope must not leave the task half-cancelled.
        await asyncio.sleep(0.01)
        return inputs.pending()[0].message.message_id

    task = asyncio.create_task(agent())
    await asyncio.wait_for(entered.wait(), 5)
    inputs._put(_input('next'))  # noqa: SLF001

    assert await asyncio.wait_for(task, 1) == 'next'


@pytest.mark.asyncio
async def test_nested_blocks_interrupt_only_the_innermost() -> None:
    inputs = TaskInputs()
    entered = asyncio.Event()

    async def agent() -> tuple[bool, bool, list[str]]:
        async with inputs.interrupt_on_input() as outer:
            async with inputs.interrupt_on_input() as inner:
                entered.set()
                await asyncio.sleep(10)
            read = _ids(inputs.pending())
            # The outer block keeps running after the inner one handled it.
            await asyncio.sleep(0.01)
        return outer.interrupted, inner.interrupted, read

    task = asyncio.create_task(agent())
    await entered.wait()
    inputs._put(_input('a'))  # noqa: SLF001

    assert await asyncio.wait_for(task, 1) == (False, True, ['a'])


@pytest.mark.asyncio
async def test_block_that_ends_before_the_interrupt_lands_leaves_no_cancel() -> (
    None
):
    inputs = TaskInputs()
    inputs._put(_input('early'))  # noqa: SLF001

    async with inputs.interrupt_on_input() as interrupt:
        pass  # Never suspends, so the cancellation is still pending here.
    # The task keeps working.
    await asyncio.sleep(0.01)

    assert interrupt.interrupted
    assert len(inputs.pending()) == 1


@pytest.mark.asyncio
async def test_error_leaving_an_interrupted_block_leaves_no_cancel() -> None:
    inputs = TaskInputs()
    inputs._put(_input('early'))  # noqa: SLF001

    with pytest.raises(ValueError, match='agent error'):
        async with inputs.interrupt_on_input():
            raise ValueError('agent error')
    # The agent's error handling can still await.
    await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_sync_cancelled_error_with_early_input_leaves_no_stale_cancel() -> (
    None
):
    inputs = TaskInputs()
    inputs._put(_input('early'))  # noqa: SLF001
    cancelled = asyncio.get_running_loop().create_future()
    cancelled.cancel()

    with pytest.raises(asyncio.CancelledError):
        async with inputs.interrupt_on_input():
            cancelled.result()
    # Next await must not crash with a leaked CancelledError.
    await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_sibling_tasks_both_interrupted_on_input() -> None:
    inputs = TaskInputs()
    entered_a, entered_b = asyncio.Event(), asyncio.Event()

    async def worker(entered: asyncio.Event) -> bool:
        async with inputs.interrupt_on_input() as interrupt:
            entered.set()
            await asyncio.sleep(10)
        return interrupt.interrupted

    t1 = asyncio.create_task(worker(entered_a))
    t2 = asyncio.create_task(worker(entered_b))
    await asyncio.gather(entered_a.wait(), entered_b.wait())
    inputs._put(_input('wake-both'))  # noqa: SLF001

    assert await asyncio.wait_for(asyncio.gather(t1, t2), 1) == [True, True]


@pytest.mark.skipif(
    sys.version_info < (3, 11),
    reason='Python 3.10 does not expose Task.cancelling()',
)
@pytest.mark.asyncio
async def test_external_cancel_and_interrupt_with_swallowed_cancel_propagates() -> (
    None
):
    """When body catches CancelledError after both interrupt and external cancel, external cancel still propagates."""
    inputs = TaskInputs()
    entered = asyncio.Event()

    async def agent() -> None:
        async with inputs.interrupt_on_input():
            entered.set()
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                pass

    task = asyncio.create_task(agent())
    await entered.wait()
    inputs._put(_input('a'))  # noqa: SLF001
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.skipif(
    sys.version_info < (3, 11),
    reason='Python 3.10 does not expose Task.cancelling()',
)
@pytest.mark.asyncio
async def test_external_cancel_and_interrupt_preserves_cancelling_count() -> (
    None
):
    """When an external cancel and an interrupt race, cancelling() is only decremented once."""
    inputs = TaskInputs()
    entered = asyncio.Event()
    observed_cancelling: list[int] = []

    async def agent() -> None:
        try:
            async with inputs.interrupt_on_input():
                entered.set()
                await asyncio.sleep(10)
        except asyncio.CancelledError:
            cur = asyncio.current_task()
            assert cur is not None
            observed_cancelling.append(cur.cancelling())
            raise

    task = asyncio.create_task(agent())
    await entered.wait()
    inputs._put(_input('a'))  # noqa: SLF001
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task
    assert observed_cancelling == [1]


@pytest.mark.asyncio
async def test_close_does_not_interrupt_scope_with_pending_input() -> None:
    """Closing the inbox wakes waiters without firing an active interrupt_on_input scope."""
    inputs = TaskInputs()
    entered = asyncio.Event()
    release = asyncio.Event()

    async def agent() -> bool:
        async with inputs.interrupt_on_input() as interrupt:
            entered.set()
            await release.wait()
        return interrupt.interrupted

    task = asyncio.create_task(agent())
    await entered.wait()
    inputs.close()
    release.set()

    assert await asyncio.wait_for(task, 1) is False


def test_live_inbox_is_built_outside_an_event_loop() -> None:
    """No asyncio primitive is created before the inbox is used in a loop."""
    from unittest.mock import Mock, patch

    from a2a.server.agent_execution._live_inbox import LiveInbox
    from a2a.server.agent_execution.active_task import ActiveTask
    from a2a.server.agent_execution.agent_executor import AgentExecutor
    from a2a.server.tasks.task_manager import TaskManager

    with patch.object(asyncio, 'Lock', side_effect=AssertionError):
        inbox = LiveInbox('t', live_input=True, enqueue_live_turn=lambda: True)

    async def admit() -> bool:
        active = ActiveTask(
            agent_executor=Mock(spec=AgentExecutor),
            task_id='t',
            task_manager=Mock(spec=TaskManager),
            live_input=True,
        )
        async with inbox.admission_lock, active._live.admission_lock:  # noqa: SLF001
            return (
                inbox.admission_lock.locked()
                and active._live.admission_lock.locked()  # noqa: SLF001
            )

    assert asyncio.run(admit()) is True
