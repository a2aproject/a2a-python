import asyncio
import time

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from a2a.server.events.event_consumer import EventConsumer
from a2a.server.events.event_queue import (
    EventQueueLegacy,
    QueueShutDown,
)
from a2a.types.a2a_pb2 import (
    Artifact,
    Message,
    Part,
    Role,
    Task,
    TaskArtifactUpdateEvent,
    TaskState,
    TaskStatus,
    TaskStatusUpdateEvent,
)
from pydantic import ValidationError


def _status_event(
    state: TaskState, task_id: str = 'task-1'
) -> TaskStatusUpdateEvent:
    return TaskStatusUpdateEvent(
        task_id=task_id,
        context_id='ctx-1',
        status=TaskStatus(state=state),
    )


def _artifact_event(idx: int = 0) -> TaskArtifactUpdateEvent:
    return TaskArtifactUpdateEvent(
        task_id='task-1',
        context_id='ctx-1',
        artifact=Artifact(
            artifact_id='art-1',
            parts=[Part(text=f'chunk-{idx}')],
        ),
        append=True,
        last_chunk=False,
    )


def _message_event(msg_id: str = 'final') -> Message:
    return Message(
        message_id=msg_id,
        role=Role.ROLE_AGENT,
        parts=[Part(text='done')],
    )


def _task_event(state: TaskState) -> Task:
    return Task(
        id='task-1',
        context_id='ctx-1',
        status=TaskStatus(state=state),
    )


class _LightweightQueue:
    """Minimal queue double without EventQueueLegacy locking or tracing."""

    def __init__(self, events: list[Any]) -> None:
        self._queue: asyncio.Queue[Any] = asyncio.Queue(
            maxsize=len(events) + 16
        )
        for event in events:
            self._queue.put_nowait(event)
        self.closed = False
        self.task_done_count = 0
        self.call_order: list[str] = []

    async def dequeue_event(self) -> Any:
        return await self._queue.get()

    def task_done(self) -> None:
        self._queue.task_done()
        self.task_done_count += 1
        self.call_order.append('task_done')

    def is_closed(self) -> bool:
        return self.closed

    async def close(self, immediate: bool = False) -> None:
        del immediate
        self.closed = True
        self.call_order.append('close')


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'terminal_state',
    [
        TaskState.TASK_STATE_COMPLETED,
        TaskState.TASK_STATE_CANCELED,
        TaskState.TASK_STATE_FAILED,
        TaskState.TASK_STATE_REJECTED,
        TaskState.TASK_STATE_UNSPECIFIED,
        TaskState.TASK_STATE_INPUT_REQUIRED,
    ],
)
async def test_all_terminal_task_states_close_before_yield(
    terminal_state: TaskState,
) -> None:
    """Every terminal TaskState closes the queue before yielding the event."""
    terminal = _status_event(terminal_state)
    queue = _LightweightQueue([_artifact_event(0), terminal])
    consumer = EventConsumer(queue)  # type: ignore[arg-type]

    received = []
    async for event in consumer.consume_all():
        if event is terminal:
            assert queue.call_order == ['task_done', 'task_done', 'close']
        received.append(event)

    assert received == [_artifact_event(0), terminal]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'non_terminal_state',
    [
        TaskState.TASK_STATE_SUBMITTED,
        TaskState.TASK_STATE_WORKING,
        TaskState.TASK_STATE_AUTH_REQUIRED,
    ],
)
async def test_non_terminal_task_states_do_not_close_queue(
    non_terminal_state: TaskState,
) -> None:
    """Non-terminal Task states keep the consumer running until closed."""
    first = _task_event(non_terminal_state)
    final = _message_event('done')
    queue = _LightweightQueue([first, final])
    consumer = EventConsumer(queue)  # type: ignore[arg-type]

    received = []
    async for event in consumer.consume_all():
        received.append(event)
        if event is first:
            assert not queue.closed

    assert received == [first, final]
    assert queue.closed


@pytest.mark.asyncio
async def test_message_event_closes_before_yield() -> None:
    """A direct Message event closes the queue before yielding."""
    msg = _message_event('direct-reply')
    queue = _LightweightQueue([msg])
    consumer = EventConsumer(queue)  # type: ignore[arg-type]

    received = []
    async for event in consumer.consume_all():
        assert queue.call_order == ['task_done', 'close']
        received.append(event)

    assert received == [msg]


@pytest.mark.asyncio
async def test_idle_timeout_propagates_agent_task_exception_within_bound() -> (
    None
):
    """An idle consumer wakes within _timeout and raises callback errors."""
    queue = EventQueueLegacy()
    consumer = EventConsumer(queue)
    consumer._timeout = 0.05

    received: list[object] = []

    async def failing_agent() -> None:
        await queue.enqueue_event(_status_event(TaskState.TASK_STATE_WORKING))
        await asyncio.sleep(0.02)
        raise RuntimeError('agent crashed while idle')

    async def consume() -> None:
        async for event in consumer.consume_all():
            received.append(event)

    producer = asyncio.create_task(failing_agent())
    producer.add_done_callback(consumer.agent_task_callback)

    t0 = time.monotonic()
    with pytest.raises(RuntimeError, match='agent crashed while idle'):
        await asyncio.wait_for(consume(), timeout=1.0)
    elapsed = time.monotonic() - t0

    assert len(received) == 1
    # Failure happened at ~20ms; wakeup must occur within one _timeout window.
    assert elapsed < 0.25


@pytest.mark.asyncio
async def test_intermittent_events_across_multiple_timeout_windows() -> None:
    """Events spanning longer than _timeout are all delivered cleanly."""
    queue = EventQueueLegacy()
    consumer = EventConsumer(queue)
    consumer._timeout = 0.02

    count = 6

    async def slow_producer() -> None:
        for i in range(count):
            await asyncio.sleep(0.015)
            await queue.enqueue_event(_artifact_event(i))
        await queue.enqueue_event(_message_event('final'))

    producer = asyncio.create_task(slow_producer())
    producer.add_done_callback(consumer.agent_task_callback)

    received = [event async for event in consumer.consume_all()]
    await producer

    assert len(received) == count + 1
    assert isinstance(received[-1], Message)


@pytest.mark.asyncio
async def test_slow_caller_exceeding_timeout_during_yield_is_not_cancelled() -> (
    None
):
    """Timer expiry while suspended at yield does not cancel the consumer."""
    queue = _LightweightQueue([_artifact_event(0), _message_event('end')])
    consumer = EventConsumer(queue)  # type: ignore[arg-type]
    consumer._timeout = 0.01

    gen = consumer.consume_all()
    first = await anext(gen)
    assert isinstance(first, TaskArtifactUpdateEvent)

    # Sleep well past _timeout while the generator is suspended at `yield`.
    await asyncio.sleep(0.04)

    second = await anext(gen)
    assert isinstance(second, Message)
    with pytest.raises(StopAsyncIteration):
        await anext(gen)


@pytest.mark.asyncio
async def test_external_cancellation_propagates_and_cleans_up_timer() -> None:
    """External cancellation raises CancelledError and leaves no active timer."""
    queue = EventQueueLegacy()
    consumer = EventConsumer(queue)
    consumer._timeout = 0.05

    loop = asyncio.get_running_loop()
    scheduled: list[Any] = getattr(loop, '_scheduled')
    scheduled_before = len(scheduled)

    task = asyncio.create_task(
        _drain_consumer(consumer),
    )
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    active_handles = [h for h in scheduled if not h.cancelled()]
    assert len(active_handles) <= scheduled_before


@pytest.mark.asyncio
async def test_early_generator_close_cleans_up_timer() -> None:
    """Breaking early out of consume_all cancels the timer handle."""
    queue = EventQueueLegacy()
    consumer = EventConsumer(queue)
    consumer._timeout = 5.0

    for i in range(5):
        await queue.enqueue_event(_artifact_event(i))

    loop = asyncio.get_running_loop()
    scheduled: list[Any] = getattr(loop, '_scheduled')
    scheduled_before = len(scheduled)

    gen = consumer.consume_all()
    first = await anext(gen)
    assert isinstance(first, TaskArtifactUpdateEvent)
    await gen.aclose()

    active_handles = [h for h in scheduled if not h.cancelled()]
    assert len(active_handles) <= scheduled_before


@pytest.mark.asyncio
async def test_same_tick_enqueue_and_timeout_drops_no_events() -> None:
    """An item enqueued right as the timeout fires is still consumed."""
    queue = EventQueueLegacy()
    consumer = EventConsumer(queue)
    consumer._timeout = 0.01

    async def producer() -> None:
        await asyncio.sleep(0.01)
        for i in range(20):
            await queue.enqueue_event(_artifact_event(i))
        await queue.enqueue_event(_message_event('last'))

    prod_task = asyncio.create_task(producer())
    received = [event async for event in consumer.consume_all()]
    await prod_task

    assert len(received) == 21
    assert isinstance(received[-1], Message)


@pytest.mark.asyncio
async def test_general_exception_sets_stored_exception_and_raises() -> None:
    """Unexpected exceptions from dequeue_event are logged and re-raised."""
    queue = AsyncMock(spec=EventQueueLegacy)
    queue.dequeue_event.side_effect = RuntimeError('boom')

    consumer = EventConsumer(queue)
    with patch('a2a.server.events.event_consumer.logger') as mock_logger:
        with pytest.raises(RuntimeError, match='boom'):
            async for _ in consumer.consume_all():
                pass

        mock_logger.exception.assert_called_once_with(
            'Stopping event consumption due to exception'
        )


@pytest.mark.asyncio
async def test_timeout_error_from_dequeue_continues_polling() -> None:
    """Direct TimeoutError from dequeue_event continues polling cleanly."""
    final = _message_event('after-timeout')
    queue = AsyncMock(spec=EventQueueLegacy)
    queue.dequeue_event.side_effect = [TimeoutError('transient'), final]

    consumer = EventConsumer(queue)
    received = [event async for event in consumer.consume_all()]

    assert received == [final]
    assert queue.task_done.call_count == 1
    queue.close.assert_awaited_once_with(True)


@pytest.mark.asyncio
async def test_validation_error_continues_polling() -> None:
    """ValidationError is logged and polling continues to the next event."""
    final = _message_event('after-validation')
    queue = AsyncMock(spec=EventQueueLegacy)
    queue.dequeue_event.side_effect = [
        ValidationError.from_exception_data(title='BadEvent', line_errors=[]),
        final,
    ]

    consumer = EventConsumer(queue)
    with patch('a2a.server.events.event_consumer.logger') as mock_logger:
        received = [event async for event in consumer.consume_all()]
        mock_logger.exception.assert_called_once_with(
            'Invalid event format received'
        )

    assert received == [final]


@pytest.mark.asyncio
async def test_debug_logging_emits_when_enabled_and_skips_when_disabled() -> (
    None
):
    """Per-event debug logs fire only when DEBUG logging is enabled."""
    events = [_artifact_event(0), _message_event('done')]

    queue_disabled = _LightweightQueue(events)
    consumer_disabled = EventConsumer(queue_disabled)  # type: ignore[arg-type]
    with patch('a2a.server.events.event_consumer.logger') as mock_logger:
        mock_logger.isEnabledFor.return_value = False
        received = [event async for event in consumer_disabled.consume_all()]
        assert len(received) == 2
        # Only the initial 'Starting to consume...' debug call happens.
        mock_logger.debug.assert_called_once_with(
            'Starting to consume all events from the queue.'
        )

    queue_enabled = _LightweightQueue(events)
    consumer_enabled = EventConsumer(queue_enabled)  # type: ignore[arg-type]
    with patch('a2a.server.events.event_consumer.logger') as mock_logger:
        mock_logger.isEnabledFor.return_value = True
        received = [event async for event in consumer_enabled.consume_all()]
        assert len(received) == 2
        assert mock_logger.debug.call_count == 6


@pytest.mark.asyncio
async def test_timeout_none_waits_without_timer() -> None:
    """Setting _timeout to None waits for events without arming a timer."""
    queue = EventQueueLegacy()
    consumer = EventConsumer(queue)
    consumer._timeout = None  # type: ignore[assignment]

    async def delayed_put() -> None:
        await asyncio.sleep(0.01)
        await queue.enqueue_event(_message_event('no-timer'))

    put_task = asyncio.create_task(delayed_put())
    received = [event async for event in consumer.consume_all()]
    await put_task

    assert len(received) == 1
    assert isinstance(received[0], Message)


@pytest.mark.asyncio
async def test_timeout_zero_yields_buffered_and_retries_empty() -> None:
    """A zero timeout still consumes buffered events and retries empty reads."""
    queue = EventQueueLegacy()
    consumer = EventConsumer(queue)
    consumer._timeout = 0.0

    await queue.enqueue_event(_message_event('zero-timeout'))
    received = [event async for event in consumer.consume_all()]
    assert len(received) == 1


@pytest.mark.asyncio
async def test_burst_consumption_avoids_per_event_wait_for() -> None:
    """High-volume burst consumption does not call asyncio.wait_for per event."""
    n = 1000
    events: list[object] = [_artifact_event(i) for i in range(n - 1)]
    events.append(_message_event('final'))

    queue = _LightweightQueue(events)
    consumer = EventConsumer(queue)  # type: ignore[arg-type]

    with patch(
        'asyncio.wait_for',
        side_effect=AssertionError('wait_for should not be called per event'),
    ):
        count = 0
        async for _ in consumer.consume_all():
            count += 1

    assert count == n
    assert queue.task_done_count == n


@pytest.mark.asyncio
async def test_external_cancel_wins_when_racing_with_timeout() -> None:
    """External task cancellation is not swallowed by timeout handling."""
    queue = EventQueueLegacy()
    consumer = EventConsumer(queue)
    consumer._timeout = 0.02

    async def wait_forever() -> list[object]:
        return [event async for event in consumer.consume_all()]

    task = asyncio.create_task(wait_forever())
    await asyncio.sleep(0.02)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
async def test_queue_shutdown_stops_cleanly_on_open_then_close() -> None:
    """QueueShutDown with is_closed=False retries until closed."""
    final = _message_event('after-shutdown')
    queue = MagicMock(spec=EventQueueLegacy)
    queue.dequeue_event = AsyncMock(
        side_effect=[QueueShutDown('transient'), final]
    )
    queue.is_closed.return_value = False

    consumer = EventConsumer(queue)
    received = [event async for event in consumer.consume_all()]
    assert received == [final]


@pytest.mark.asyncio
async def test_direct_await_path_uses_task_cancellation_counter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify the Python 3.11+ direct-await timeout and cancel-count semantics."""
    from a2a.server.events import event_consumer as ec

    current = asyncio.current_task()
    assert current is not None

    cancel_counts = {current: 0}

    def fake_cancelling(task: asyncio.Task[Any]) -> int:
        return cancel_counts.get(task, 0)

    def fake_uncancel(task: asyncio.Task[Any]) -> int:
        if cancel_counts.get(task, 0) > 0:
            cancel_counts[task] -= 1
        return cancel_counts.get(task, 0)

    monkeypatch.setattr(ec, '_TASK_CANCEL_COUNT', fake_cancelling)
    monkeypatch.setattr(ec, '_TASK_REVERT_CANCEL', fake_uncancel)

    # 1. Idle timeout increments and reverts cancel count, then delivers event.
    queue = EventQueueLegacy()
    consumer = EventConsumer(queue)
    consumer._timeout = 0.01

    async def delayed_put() -> None:
        await asyncio.sleep(0.025)
        await queue.enqueue_event(_message_event('py311-timeout-ok'))

    put_task = asyncio.create_task(delayed_put())
    received = [event async for event in consumer.consume_all()]
    await put_task
    assert len(received) == 1
    assert cancel_counts[current] == 0

    # 2. External cancel arriving concurrently with timeout is NOT swallowed.
    queue2 = EventQueueLegacy()
    consumer2 = EventConsumer(queue2)
    consumer2._timeout = 0.01

    async def consume_second() -> list[Any]:
        return [event async for event in consumer2.consume_all()]

    consumer_task = asyncio.create_task(consume_second())
    await asyncio.sleep(0.005)
    # Simulate an external cancel racing with the timeout in the same tick.
    cancel_counts[consumer_task] = 1
    consumer_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await consumer_task
    assert cancel_counts[consumer_task] == 1


async def _drain_consumer(consumer: EventConsumer) -> list[object]:
    return [event async for event in consumer.consume_all()]
