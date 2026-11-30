import asyncio

from collections.abc import AsyncGenerator
from contextlib import aclosing
from typing import Any

import pytest

from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.agent_execution.active_task import ActiveTask, EventConsumer
from a2a.server.context import ServerCallContext
from a2a.server.events.event_queue import Event, EventQueue
from a2a.server.events.event_queue_v2 import EventQueueSink, EventQueueSource
from a2a.server.request_handlers import DefaultRequestHandlerV2
from a2a.server.tasks import InMemoryTaskStore
from a2a.types.a2a_pb2 import (
    AgentCapabilities,
    AgentCard,
    Message,
    Part,
    Role,
    SendMessageRequest,
    Task,
    TaskState,
    TaskStatus,
    TaskStatusUpdateEvent,
)
from a2a.utils.errors import InvalidAgentResponseError


class _MessageExecutor(AgentExecutor):
    def __init__(self, outcome: str) -> None:
        self.outcome = outcome
        self.release = asyncio.Event()
        self.release_tail = asyncio.Event()
        if outcome in ('message', 'early-error'):
            self.release.set()

    async def execute(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        if self.outcome == 'status':
            await event_queue.enqueue_event(
                TaskStatusUpdateEvent(
                    task_id=context.task_id or '',
                    status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
                )
            )
            await self.release_tail.wait()
            return
        message = Message(
            message_id='reply',
            role=Role.ROLE_AGENT,
            parts=[Part(text='response')],
        )
        await event_queue.enqueue_event(message)
        await self.release.wait()
        if self.outcome in ('duplicate', 'duplicate-tail'):
            await event_queue.enqueue_event(message)
        elif self.outcome in ('task', 'task-tail'):
            await event_queue.enqueue_event(
                Task(
                    id=context.task_id or '',
                    status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
                )
            )
        elif self.outcome in ('error', 'save-error', 'early-error'):
            raise RuntimeError('executor failed after Message')
        if self.outcome.endswith('-tail'):
            await self.release_tail.wait()

    async def cancel(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        return None


@pytest.mark.asyncio
@pytest.mark.timeout(5)
@pytest.mark.parametrize('streaming', [False, True], ids=['send', 'stream'])
@pytest.mark.parametrize(
    ('capacity', 'outcome'),
    [
        (1, 'message'),
        (2, 'message'),
        (None, 'message'),
        (1, 'duplicate'),
        (1, 'task'),
        (1, 'error'),
        (1, 'early-error'),
        (1, 'save-error'),
        (1, 'cancel'),
        (1, 'duplicate-tail'),
        (None, 'duplicate-tail'),
        (1, 'task-tail'),
        (None, 'task-tail'),
        (1, 'status'),
        (None, 'status'),
        (1, 'force-close'),
        (1, 'consumer-cancel'),
    ],
)
async def test_evicted_message_send_finishes_validation(
    capacity: int | None,
    outcome: str,
    streaming: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resume_requester = asyncio.Event()
    delivery_ready = asyncio.Event()
    subscription_ended = asyncio.Event()
    fallback_started = asyncio.Event()
    message_received = asyncio.Event()
    original_dequeue = EventQueueSink.dequeue_event
    original_delivery = EventQueueSource._deliver_to_sink
    original_subscribe = ActiveTask.subscribe
    original_get_result = ActiveTask.get_result
    deliveries = 0
    active_tasks: list[ActiveTask] = []

    async def gated_dequeue(sink: EventQueueSink) -> Event:
        if sink._evict_on_full:
            await resume_requester.wait()
        return await original_dequeue(sink)

    async def observed_delivery(
        source: EventQueueSource,
        sink: EventQueueSink,
        event: Event,
    ) -> None:
        nonlocal deliveries
        await original_delivery(source, sink, event)
        if sink._evict_on_full:
            deliveries += 1
            required = 3 if capacity == 2 else 2
            if sink.is_closed() or deliveries >= required:
                delivery_ready.set()

    async def observed_subscribe(
        active: ActiveTask,
        **kwargs: Any,
    ) -> AsyncGenerator[Event, None]:
        active_tasks.append(active)
        try:
            async with aclosing(original_subscribe(active, **kwargs)) as sub:
                async for event in sub:
                    if isinstance(event, Message):
                        message_received.set()
                    yield event
        finally:
            subscription_ended.set()

    async def observed_get_result(active: ActiveTask) -> Message | Task:
        fallback_started.set()
        return await original_get_result(active)

    async def failing_status_write(consumer: EventConsumer) -> Task | None:
        raise ValueError('failure status could not be saved')

    monkeypatch.setattr(EventQueueSink, 'dequeue_event', gated_dequeue)
    monkeypatch.setattr(EventQueueSource, '_deliver_to_sink', observed_delivery)
    monkeypatch.setattr(ActiveTask, 'subscribe', observed_subscribe)
    monkeypatch.setattr(ActiveTask, 'get_result', observed_get_result)
    if outcome == 'save-error':
        monkeypatch.setattr(
            EventConsumer, '_write_failed_status', failing_status_write
        )
    executor = _MessageExecutor(outcome)
    kwargs = {} if capacity is None else {'max_event_queue_size': capacity}
    handler = DefaultRequestHandlerV2(
        agent_executor=executor,
        task_store=InMemoryTaskStore(),
        agent_card=AgentCard(
            name='message-test',
            version='1',
            capabilities=AgentCapabilities(streaming=True),
        ),
        **kwargs,
    )
    params = SendMessageRequest(
        message=Message(
            message_id='request',
            role=Role.ROLE_USER,
            parts=[Part(text='hello')],
        )
    )

    async def send() -> Message | Task:
        context = ServerCallContext()
        if streaming:
            events = [
                event
                async for event in handler.on_message_send_stream(
                    params, context
                )
            ]
            assert len(events) == 1
            assert isinstance(events[0], Message)
            return events[0]
        return await handler.on_message_send(params, context)

    request = asyncio.create_task(send())
    try:
        await delivery_ready.wait()
        if outcome == 'early-error':
            stored = await active_tasks[0].get_task()
            assert stored.status.state == TaskState.TASK_STATE_FAILED
        resume_requester.set()
        if capacity is not None:
            await fallback_started.wait()
        elif outcome == 'message':
            await subscription_ended.wait()
        elif outcome != 'status':
            await message_received.wait()
        if outcome not in ('message', 'early-error'):
            if outcome != 'status':
                assert not request.done()
        if outcome == 'cancel':
            request.cancel()
            with pytest.raises(asyncio.CancelledError):
                await request
            assert active_tasks[0]._consumer_task is not None
            assert not active_tasks[0]._consumer_task.cancelled()
            assert not active_tasks[0]._consumer_task.done()
        elif outcome in ('force-close', 'consumer-cancel'):
            active = active_tasks[0]
            if outcome == 'force-close':
                await asyncio.wait_for(active.aclose(), timeout=1)
            else:
                assert active._consumer_task is not None
                active._consumer_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(asyncio.shield(request), timeout=1)
        else:
            executor.release.set()
            if outcome in (
                'duplicate',
                'task',
                'duplicate-tail',
                'task-tail',
                'status',
            ):
                if outcome == 'status':
                    reason = 'Agent should enqueue Task'
                elif outcome.startswith('duplicate'):
                    reason = 'Multiple Message objects'
                else:
                    reason = 'in message mode'
                with pytest.raises(InvalidAgentResponseError, match=reason):
                    await asyncio.wait_for(asyncio.shield(request), timeout=1)
                assert not executor.release_tail.is_set()
            elif outcome in ('error', 'save-error', 'early-error'):
                with pytest.raises(RuntimeError, match='executor failed'):
                    await asyncio.wait_for(asyncio.shield(request), timeout=1)
            else:
                result = await asyncio.wait_for(
                    asyncio.shield(request), timeout=1
                )
                assert isinstance(result, Message)
                assert result.message_id == 'reply'
    finally:
        resume_requester.set()
        executor.release.set()
        executor.release_tail.set()
        if not request.done():
            request.cancel()
        await asyncio.wait_for(handler.aclose(), timeout=2)
        await asyncio.wait_for(
            asyncio.gather(request, return_exceptions=True),
            timeout=1,
        )

    assert request.done()
    assert not handler._active_task_registry._active_tasks
    assert all(
        task is None or task.done()
        for active in active_tasks
        for task in (active._producer_task, active._consumer_task)
    )
