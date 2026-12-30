"""`LegacyRequestHandler` releases a task's resources when its reader fails.

The reader is whatever consumes the task's event queue. Once it is gone, nobody
drains the queue, so nothing may wait for the queue to become empty.
"""

import asyncio

from collections.abc import Callable

import pytest

from a2a.helpers.proto_helpers import new_text_message, new_text_part
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.context import ServerCallContext
from a2a.server.events import EventQueue, InMemoryQueueManager
from a2a.server.request_handlers import LegacyRequestHandler
from a2a.server.tasks import InMemoryTaskStore, TaskUpdater
from a2a.types.a2a_pb2 import (
    AgentCapabilities,
    AgentCard,
    Role,
    SendMessageConfiguration,
    SendMessageRequest,
    Task,
    TaskState,
)


pytestmark = pytest.mark.asyncio

TIMEOUT = 5


class FailingTaskStore(InMemoryTaskStore):
    """Saves the submitted task, then fails as if the database went away."""

    async def save(
        self, task: Task, context: ServerCallContext | None = None
    ) -> None:
        if task.status.state != TaskState.TASK_STATE_SUBMITTED:
            raise RuntimeError('database unavailable')
        await super().save(task, context)


class FinishingExecutor(AgentExecutor):
    """Emits more events than the failed reader consumes, then returns."""

    async def execute(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        updater = TaskUpdater(event_queue, context.task_id, context.context_id)
        await updater.submit()
        # Lets a client disconnect before the store starts failing.
        await asyncio.sleep(0.05)
        await updater.start_work()
        for i in range(3):
            await updater.add_artifact([new_text_part(f'chunk {i}')])
        await self.finish()

    async def finish(self) -> None:
        pass

    async def cancel(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        raise NotImplementedError


class RunningExecutor(FinishingExecutor):
    """Emits the same events, then keeps working."""

    async def finish(self) -> None:
        await asyncio.Event().wait()


class RaisingOnCancelExecutor(FinishingExecutor):
    """Keeps working, and fails to clean up when it is cancelled."""

    async def finish(self) -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            raise ValueError('cleanup failed') from None


@pytest.fixture(
    params=[FinishingExecutor, RunningExecutor, RaisingOnCancelExecutor]
)
def handler(request: pytest.FixtureRequest) -> LegacyRequestHandler:
    return LegacyRequestHandler(
        agent_executor=request.param(),
        task_store=FailingTaskStore(),
        agent_card=AgentCard(capabilities=AgentCapabilities(streaming=True)),
        queue_manager=InMemoryQueueManager(),
    )


def make_request(*, return_immediately: bool = False) -> SendMessageRequest:
    return SendMessageRequest(
        message=new_text_message('Hello', role=Role.ROLE_USER),
        configuration=SendMessageConfiguration(
            return_immediately=return_immediately
        ),
    )


async def assert_released(handler: LegacyRequestHandler) -> None:
    """Asserts no producer, queue or background task outlives the failure."""

    async def wait_until(condition: Callable[[], bool]) -> None:
        while not condition():
            await asyncio.sleep(0.01)

    try:
        await asyncio.wait_for(
            wait_until(lambda: not handler._background_tasks), TIMEOUT
        )
    except asyncio.TimeoutError:
        names = sorted(task.get_name() for task in handler._background_tasks)
        # Unblocks the stuck tasks, which would hang the event loop's shutdown.
        for queue in handler._queue_manager._task_queue.values():
            await queue.close(immediate=True)
        pytest.fail(f'background tasks are stuck: {names}')
    assert handler._running_agents == {}
    assert handler._queue_manager._task_queue == {}


async def test_blocking_send(handler: LegacyRequestHandler) -> None:
    # With RaisingOnCancelExecutor the executor's own error may be the one
    # raised; either way the request must end.
    with pytest.raises((RuntimeError, ValueError)):
        await asyncio.wait_for(
            handler.on_message_send(make_request(), ServerCallContext()),
            TIMEOUT,
        )

    await assert_released(handler)


async def test_non_blocking_send(handler: LegacyRequestHandler) -> None:
    result = await handler.on_message_send(
        make_request(return_immediately=True), ServerCallContext()
    )

    assert isinstance(result, Task)
    await assert_released(handler)


async def test_stream(handler: LegacyRequestHandler) -> None:
    async def consume() -> None:
        async for _ in handler.on_message_send_stream(
            make_request(), ServerCallContext()
        ):
            pass

    with pytest.raises(RuntimeError, match='database unavailable'):
        await asyncio.wait_for(consume(), TIMEOUT)

    await assert_released(handler)


async def test_stream_after_client_disconnect(
    handler: LegacyRequestHandler,
) -> None:
    stream = handler.on_message_send_stream(make_request(), ServerCallContext())
    await anext(stream)
    await stream.aclose()

    await assert_released(handler)
