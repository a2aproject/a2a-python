import asyncio
import contextlib
import logging

from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from typing import Any, Literal
from unittest.mock import AsyncMock, Mock, patch

import pytest
import pytest_asyncio

from a2a.plugins.base import TaskObserverPlugin
from a2a.plugins.manager import PluginManager, SequentialPluginManager
from a2a.plugins.types import TaskEventInfo
from a2a.server.agent_execution.active_task import ActiveTask, EventConsumer
from a2a.server.agent_execution.active_task_registry import ActiveTaskRegistry
from a2a.server.agent_execution.agent_executor import AgentExecutor
from a2a.server.agent_execution.context import RequestContext
from a2a.server.cluster import (
    ConcurrentTaskModificationError,
    StoredTask,
    TaskEventStream,
    TaskVersion,
    VersionedEvent,
    VersionedTaskStore,
)
from a2a.server.cluster.work_queue import (
    LOCAL_CLAIM,
    ClaimLostError,
    TaskClaim,
)
from a2a.server.context import ServerCallContext
from a2a.server.events.event_queue import EventQueue as BaseEventQueue
from a2a.server.events.event_queue_v2 import EventQueueSource as EventQueue
from a2a.server.tasks.inmemory_task_store import InMemoryTaskStore
from a2a.server.tasks.push_notification_sender import PushNotificationSender
from a2a.server.tasks.task_change_notifier import TaskChangeNotifier
from a2a.server.tasks.task_manager import TaskManager
from a2a.server.tasks.task_store import TaskStore
from a2a.types.a2a_pb2 import (
    CancelTaskRequest,
    ListTasksRequest,
    ListTasksResponse,
    Message,
    Part,
    Role,
    Task,
    TaskState,
    TaskStatus,
    TaskStatusUpdateEvent,
)
from a2a.utils._async_queue_compat import QueueShutDown, create_async_queue
from a2a.utils.errors import (
    InternalError,
    TaskNotFoundError,
    UnsupportedOperationError,
)


logger = logging.getLogger(__name__)


class TestActiveTask:
    """Tests for the ActiveTask class."""

    @pytest.fixture
    def agent_executor(self) -> Mock:
        return Mock(spec=AgentExecutor)

    @pytest.fixture
    def task_manager(self) -> Mock:
        tm = Mock(spec=TaskManager)
        tm.process = AsyncMock(side_effect=lambda x: x)
        tm.get_task = AsyncMock(return_value=None)
        tm.context_id = 'test-context-id'
        tm._init_task_obj = Mock(return_value=Task(id='test-task-id'))
        tm.ensure_task_id = AsyncMock(return_value=Task(id='test-task-id'))
        tm.save_task_event = AsyncMock()
        return tm

    @pytest_asyncio.fixture
    async def event_queue(self) -> EventQueue:
        return EventQueue()

    @pytest.fixture
    def push_sender(self) -> Mock:
        ps = Mock(spec=PushNotificationSender)
        ps.send_notification = AsyncMock()
        return ps

    @pytest.fixture
    def request_context(self) -> Mock:
        return Mock(spec=RequestContext)

    @pytest_asyncio.fixture
    async def active_task(
        self,
        agent_executor: Mock,
        task_manager: Mock,
        push_sender: Mock,
    ) -> ActiveTask:
        return ActiveTask(
            agent_executor=agent_executor,
            task_id='test-task-id',
            task_manager=task_manager,
            push_sender=push_sender,
        )

    @pytest.mark.asyncio
    async def test_active_task_already_started(
        self, active_task: ActiveTask, request_context: Mock
    ) -> None:
        """Test starting a task that is already started."""
        await active_task.enqueue_request(request_context)
        await active_task.start(
            call_context=ServerCallContext(), create_task_if_missing=True
        )
        # Enqueuing and starting again should not raise errors
        await active_task.enqueue_request(request_context)
        await active_task.start(
            call_context=ServerCallContext(), create_task_if_missing=True
        )
        assert active_task._producer_task is not None

    @pytest.mark.asyncio
    async def test_active_task_cancel(
        self,
        active_task: ActiveTask,
        agent_executor: Mock,
        request_context: Mock,
        task_manager: Mock,
    ) -> None:
        """Test canceling an ActiveTask."""
        stop_event = asyncio.Event()

        async def execute_mock(req, q):
            await stop_event.wait()

        agent_executor.execute = AsyncMock(side_effect=execute_mock)
        agent_executor.cancel = AsyncMock()
        task_manager.get_task.side_effect = [
            Task(
                id='test-task-id',
                status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
            )
        ] + [
            Task(
                id='test-task-id',
                status=TaskStatus(state=TaskState.TASK_STATE_COMPLETED),
            )
        ] * 10

        await active_task.enqueue_request(request_context)
        await active_task.start(
            call_context=ServerCallContext(), create_task_if_missing=True
        )

        # Give it a moment to start
        await asyncio.sleep(0.1)

        await active_task.cancel(request_context)

        agent_executor.cancel.assert_called_once()
        stop_event.set()

    @pytest.mark.asyncio
    async def test_active_task_cancel_forwards_request_metadata(
        self,
        active_task: ActiveTask,
        agent_executor: Mock,
        request_context: Mock,
        task_manager: Mock,
    ) -> None:
        """Test ActiveTask.cancel passes CancelTaskRequest metadata to AgentExecutor.cancel."""
        started = asyncio.Event()
        stop_event = asyncio.Event()

        async def execute_mock(
            _ctx: RequestContext, _queue: EventQueue
        ) -> None:
            started.set()
            await stop_event.wait()

        agent_executor.execute = AsyncMock(side_effect=execute_mock)
        agent_executor.cancel = AsyncMock()
        task_manager.get_task.side_effect = [
            Task(
                id='test-task-id',
                context_id='ctx-1',
                status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
            )
        ] * 5 + [
            Task(
                id='test-task-id',
                context_id='ctx-1',
                status=TaskStatus(state=TaskState.TASK_STATE_CANCELED),
            )
        ] * 5

        await active_task.enqueue_request(request_context)
        await active_task.start(
            call_context=ServerCallContext(), create_task_if_missing=True
        )
        await asyncio.wait_for(started.wait(), timeout=5)

        cancel_req = CancelTaskRequest(
            id='test-task-id',
            metadata={'reason': 'user_aborted', 'actor': 'alice'},
        )
        await active_task.cancel(ServerCallContext(), request=cancel_req)

        agent_executor.cancel.assert_awaited_once()
        cancel_ctx: RequestContext = agent_executor.cancel.call_args.args[0]
        assert cancel_ctx.metadata == {
            'reason': 'user_aborted',
            'actor': 'alice',
        }
        assert cancel_ctx.message is None
        assert cancel_ctx.task_id == 'test-task-id'
        assert cancel_ctx.context_id == 'ctx-1'
        stop_event.set()

    @pytest.mark.asyncio
    async def test_active_task_cancel_producer_cancelled_on_cancellederror(
        self,
        active_task: ActiveTask,
        agent_executor: Mock,
        request_context: Mock,
        task_manager: Mock,
    ) -> None:
        """Regression: executor.cancel() raising asyncio.CancelledError must
        still cancel the producer task.

        asyncio.CancelledError is a BaseException, so `except Exception` does
        not catch it. The producer cancel therefore lives in a `finally`;
        without it the producer would leak as a pending task on this path.
        """
        hang = asyncio.Event()
        producer_cancelled = asyncio.Event()

        async def execute_mock(req, q):
            try:
                await hang.wait()
            except asyncio.CancelledError:
                producer_cancelled.set()
                raise

        agent_executor.execute = AsyncMock(side_effect=execute_mock)
        agent_executor.cancel = AsyncMock(side_effect=asyncio.CancelledError)
        task_manager.get_task = AsyncMock(
            return_value=Task(
                id='test-task-id',
                status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
            )
        )

        await active_task.enqueue_request(request_context)
        await active_task.start(
            call_context=ServerCallContext(), create_task_if_missing=True
        )
        await asyncio.sleep(0.1)  # let the producer reach `await hang.wait()`
        assert active_task._producer_task is not None

        # The CancelledError from executor.cancel propagates out of cancel()...
        with pytest.raises(asyncio.CancelledError):
            await active_task.cancel(request_context)
        agent_executor.cancel.assert_awaited_once()

        # ...but the producer must have received the cancellation, not been
        # left blocked on `hang.wait()`. `_run_producer` swallows the
        # CancelledError and returns, so the executor's coroutine seeing it is
        # the signal that `_producer_task.cancel()` actually fired. Without the
        # `finally` this event never sets and the producer leaks pending.
        for _ in range(50):
            if producer_cancelled.is_set():
                break
            await asyncio.sleep(0.01)
        assert producer_cancelled.is_set(), (
            'producer was never cancelled -> it leaked as a pending task'
        )
        hang.set()
        await active_task.aclose()

    @pytest.mark.asyncio
    async def test_active_task_cancel_does_not_mutate_shared_task(
        self,
        active_task: ActiveTask,
        agent_executor: Mock,
        request_context: Mock,
        task_manager: Mock,
    ) -> None:
        """cancel() must not write the terminal state onto the shared task.

        get_task() returns _task_manager._current_task, which may already have
        been yielded to a subscriber. The terminal write goes onto a copy so
        that reference does not change under the reader.
        """
        stop_event = asyncio.Event()

        async def execute_mock(req, q):
            await stop_event.wait()

        shared = Task(
            id='test-task-id',
            status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
        )
        agent_executor.execute = AsyncMock(side_effect=execute_mock)
        agent_executor.cancel = AsyncMock()
        task_manager.get_task = AsyncMock(return_value=shared)

        async def save_task_event(event):
            # TaskManager applies status events to a copy.
            updated = Task()
            updated.CopyFrom(shared)
            updated.status.CopyFrom(event.status)
            return updated

        task_manager.save_task_event = AsyncMock(side_effect=save_task_event)

        await active_task.enqueue_request(request_context)
        await active_task.start(
            call_context=ServerCallContext(), create_task_if_missing=True
        )
        await asyncio.sleep(0.1)

        result = await active_task.cancel(request_context)

        # The close-out is one status update event...
        (event,) = task_manager.save_task_event.await_args.args
        assert isinstance(event, TaskStatusUpdateEvent)
        assert event.status.state == TaskState.TASK_STATE_CANCELED
        # ...the returned task is CANCELED...
        assert result.status.state == TaskState.TASK_STATE_CANCELED
        # ...but the shared object get_task handed out is untouched.
        assert result is not shared
        assert shared.status.state == TaskState.TASK_STATE_WORKING
        stop_event.set()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ('final_state', 'cancel_error_message', 'expected_failed_count'),
        [
            (TaskState.TASK_STATE_COMPLETED, 'cancel lost the race', 0),
            (TaskState.TASK_STATE_WORKING, 'agent cancel blew up', 1),
        ],
        ids=['terminal-task-not-overwritten', 'active-task-still-marks-failed'],
    )
    async def test_active_task_cancel_exception_marks_failed_only_when_not_terminal(
        self,
        active_task: ActiveTask,
        agent_executor: Mock,
        request_context: Mock,
        task_manager: Mock,
        final_state: TaskState,
        cancel_error_message: str,
        expected_failed_count: int,
    ) -> None:
        """Regression test: FAILED is enqueued only if the task was not already terminal when cancel() failed."""
        stop_event = asyncio.Event()

        async def execute_mock(req: RequestContext, q: EventQueue) -> None:
            await stop_event.wait()

        get_task_calls = 0

        async def get_task_side_effect() -> Task | None:
            nonlocal get_task_calls
            get_task_calls += 1
            # start()'s existence check needs a non-terminal task so it sets _task_created.
            if get_task_calls == 1:
                return Task(
                    id='test-task-id',
                    status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
                )
            return Task(id='test-task-id', status=TaskStatus(state=final_state))

        agent_executor.execute = AsyncMock(side_effect=execute_mock)
        agent_executor.cancel = AsyncMock(
            side_effect=RuntimeError(cancel_error_message)
        )
        task_manager.get_task = AsyncMock(side_effect=get_task_side_effect)

        await active_task.enqueue_request(request_context)
        await active_task.start(
            call_context=ServerCallContext(), create_task_if_missing=True
        )
        await asyncio.sleep(0.1)
        # Precondition: the guard under test only applies once this is set.
        assert active_task._task_created.is_set()

        with patch.object(
            active_task._event_queue_agent,
            'enqueue_event',
            wraps=active_task._event_queue_agent.enqueue_event,
        ) as enqueue_spy:
            with pytest.raises(RuntimeError, match=cancel_error_message):
                await active_task.cancel(request_context)

        failed_writes = [
            call.args[0]
            for call in enqueue_spy.await_args_list
            if isinstance(call.args[0], TaskStatusUpdateEvent)
            and call.args[0].status.state == TaskState.TASK_STATE_FAILED
        ]
        assert len(failed_writes) == expected_failed_count
        assert all(write.task_id == 'test-task-id' for write in failed_writes)

        stop_event.set()
        await active_task.aclose()

    @pytest.mark.asyncio
    async def test_event_consumer_drops_status_update_for_terminal_task(
        self,
        active_task: ActiveTask,
        task_manager: Mock,
    ) -> None:
        """Regression test: FAILED update enqueued before the task turned terminal must be dropped at apply-time too."""
        task_manager.get_task = AsyncMock(
            return_value=Task(
                id='test-task-id',
                status=TaskStatus(state=TaskState.TASK_STATE_COMPLETED),
            )
        )

        stale_failed_event = TaskStatusUpdateEvent(
            task_id='test-task-id',
            status=TaskStatus(state=TaskState.TASK_STATE_FAILED),
        )
        await active_task._event_queue_agent.enqueue_event(stale_failed_event)
        # Round-trip through the queue so task_done() below has a matching get().
        dequeued = await active_task._event_queue_agent.dequeue_event()

        # Not started: exercising the consumer's guard directly needs no
        # producer/consumer loop.
        consumer = EventConsumer(active_task)
        with patch.object(
            active_task._event_queue_subscribers,
            'enqueue_event',
            wraps=active_task._event_queue_subscribers.enqueue_event,
        ) as subscriber_spy:
            await consumer._process_event(dequeued)

        # Dropped event must reach neither TaskManager nor subscribers.
        task_manager.ensure_task_id.assert_not_awaited()
        task_manager.process.assert_not_awaited()
        subscriber_spy.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_active_task_interrupted_auth(
        self,
        active_task: ActiveTask,
        agent_executor: Mock,
        request_context: Mock,
        task_manager: Mock,
    ) -> None:
        """Test task interruption due to AUTH_REQUIRED."""
        task_obj = Task(
            id='test-task-id',
            status=TaskStatus(state=TaskState.TASK_STATE_AUTH_REQUIRED),
        )

        async def execute_mock(req, q):
            await q.enqueue_event(
                TaskStatusUpdateEvent(
                    task_id='test-task-id',
                    status=TaskStatus(state=TaskState.TASK_STATE_AUTH_REQUIRED),
                )
            )

        agent_executor.execute = AsyncMock(side_effect=execute_mock)
        task_manager.get_task.side_effect = [
            Task(
                id='test-task-id',
                status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
            )
        ] + [task_obj] * 10

        await active_task.start(
            call_context=ServerCallContext(), create_task_if_missing=True
        )

        events = [
            e async for e in active_task.subscribe(request=request_context)
        ]

        result = events[0] if events else None
        assert (
            getattr(result, 'id', getattr(result, 'task_id', None))
            == 'test-task-id'
        )
        assert result.status.state == TaskState.TASK_STATE_AUTH_REQUIRED

    @pytest.mark.asyncio
    async def test_active_task_interrupted_input(
        self,
        active_task: ActiveTask,
        agent_executor: Mock,
        request_context: Mock,
        task_manager: Mock,
    ) -> None:
        """Test task interruption due to INPUT_REQUIRED."""
        task_obj = Task(
            id='test-task-id',
            status=TaskStatus(state=TaskState.TASK_STATE_INPUT_REQUIRED),
        )

        async def execute_mock(req, q):
            await q.enqueue_event(
                Task(
                    id='test-task-id',
                    status=TaskStatus(
                        state=TaskState.TASK_STATE_INPUT_REQUIRED
                    ),
                )
            )

        agent_executor.execute = AsyncMock(side_effect=execute_mock)
        task_manager.get_task.side_effect = [
            Task(
                id='test-task-id',
                status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
            )
        ] + [task_obj] * 10

        await active_task.start(
            call_context=ServerCallContext(), create_task_if_missing=True
        )

        events = [
            e async for e in active_task.subscribe(request=request_context)
        ]

        result = events[-1] if events else None
        assert result.id == 'test-task-id'
        assert result.status.state == TaskState.TASK_STATE_INPUT_REQUIRED

    @pytest.mark.asyncio
    async def test_active_task_producer_failure(
        self,
        active_task: ActiveTask,
        agent_executor: Mock,
        request_context: Mock,
    ) -> None:
        """Test ActiveTask behavior when the producer fails."""
        agent_executor.execute = AsyncMock(
            side_effect=ValueError('Producer crashed')
        )

        await active_task.enqueue_request(request_context)
        await active_task.start(
            call_context=ServerCallContext(), create_task_if_missing=True
        )

        # We need to wait a bit for the producer to fail and set the exception
        for _ in range(10):
            try:
                async for _ in active_task.subscribe():
                    pass
            except ValueError:
                return
            await asyncio.sleep(0.05)

        pytest.fail('Producer failure was not raised')

    @pytest.mark.asyncio
    async def test_active_task_push_notification(
        self,
        active_task: ActiveTask,
        agent_executor: Mock,
        request_context: Mock,
        push_sender: Mock,
        task_manager: Mock,
    ) -> None:
        """Test push notification sending."""
        task_obj = Task(
            id='test-task-id',
            status=TaskStatus(state=TaskState.TASK_STATE_COMPLETED),
        )

        async def execute_mock(req, q):
            await q.enqueue_event(task_obj)

        agent_executor.execute = AsyncMock(side_effect=execute_mock)
        task_manager.get_task.side_effect = [
            Task(
                id='test-task-id',
                status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
            )
        ] + [task_obj] * 10

        await active_task.start(
            call_context=ServerCallContext(), create_task_if_missing=True
        )

        async for _ in active_task.subscribe(request=request_context):
            pass

        push_sender.send_notification.assert_called()

    @pytest.mark.asyncio
    async def test_active_task_consumer_failure(
        self,
        active_task: ActiveTask,
        agent_executor: Mock,
        request_context: Mock,
    ) -> None:
        """Test behavior when the consumer task fails."""
        # Mock dequeue_event to raise exception
        active_task._event_queue_agent.dequeue_event = AsyncMock(
            side_effect=RuntimeError('Consumer crash')
        )

        await active_task.enqueue_request(request_context)
        await active_task.start(
            call_context=ServerCallContext(), create_task_if_missing=True
        )

        # We need to wait for the consumer to fail
        for _ in range(10):
            try:
                async for _ in active_task.subscribe():
                    pass
            except RuntimeError as e:
                if str(e) == 'Consumer crash':
                    return
            await asyncio.sleep(0.05)

        pytest.fail('Consumer failure was not raised')

    @pytest.mark.asyncio
    async def test_active_task_subscribe_exception_handling(
        self,
        active_task: ActiveTask,
        agent_executor: Mock,
        request_context: Mock,
        task_manager: Mock,
    ) -> None:
        """Test exception handling in subscribe."""
        event = asyncio.Event()

        task_manager.get_task.return_value = Task(
            id='test-task-id',
            status=TaskStatus(state=TaskState.TASK_STATE_SUBMITTED),
        )

        async def execute_mock(req, q):
            await q.enqueue_event(
                Task(
                    id='test-task-id',
                    status=TaskStatus(state=TaskState.TASK_STATE_SUBMITTED),
                )
            )
            await event.wait()
            raise ValueError('Producer failure')

        agent_executor.execute = AsyncMock(side_effect=execute_mock)

        await active_task.enqueue_request(request_context)
        await active_task.start(
            call_context=ServerCallContext(), create_task_if_missing=True
        )

        subscriber = active_task.subscribe()
        task = await anext(subscriber)
        assert task.status.state == TaskState.TASK_STATE_SUBMITTED

        # Now trigger the exception
        event.set()

        with pytest.raises(ValueError, match='Producer failure'):
            await anext(subscriber)

    @pytest.mark.asyncio
    async def test_active_task_cancel_not_started(
        self, active_task: ActiveTask, request_context: Mock
    ) -> None:
        """Test canceling a task that was never started."""
        # TODO: Implement this test

    @pytest.mark.asyncio
    async def test_active_task_cancel_already_finished(
        self,
        active_task: ActiveTask,
        agent_executor: Mock,
        request_context: Mock,
        task_manager: Mock,
    ) -> None:
        """Test canceling a task that is already finished."""
        task_obj = Task(
            id='test-task-id',
            status=TaskStatus(state=TaskState.TASK_STATE_COMPLETED),
        )

        async def execute_mock(req, q):
            active_task._request_queue.shutdown(immediate=True)

        agent_executor.execute = AsyncMock(side_effect=execute_mock)
        task_manager.get_task.side_effect = [
            Task(
                id='test-task-id',
                status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
            )
        ] + [task_obj] * 10

        await active_task.start(
            call_context=ServerCallContext(), create_task_if_missing=True
        )

        async for _ in active_task.subscribe(request=request_context):
            pass

        await active_task._is_finished.wait()

        # Now it is finished
        await active_task.cancel(request_context)

        # agent_executor.cancel should NOT be called
        agent_executor.cancel.assert_not_called()

    @pytest.mark.asyncio
    async def test_active_task_subscribe_cancelled_during_wait(
        self,
        active_task: ActiveTask,
        agent_executor: Mock,
        request_context: Mock,
    ) -> None:
        """Test subscribe when it is cancelled while waiting for events."""

        async def slow_execute(req, q):
            await asyncio.sleep(10)

        agent_executor.execute = AsyncMock(side_effect=slow_execute)

        await active_task.enqueue_request(request_context)
        await active_task.start(
            call_context=ServerCallContext(), create_task_if_missing=True
        )

        it = active_task.subscribe()
        it_obj = it.__aiter__()

        # This task will be waiting inside the loop in subscribe()
        task = asyncio.create_task(it_obj.__anext__())
        await asyncio.sleep(0.2)

        task.cancel()

        # The cancellation belongs to the caller, so subscribe() must re-raise
        # it rather than end the stream as if the task had finished.
        with pytest.raises(asyncio.CancelledError):
            await task

        await it.aclose()

    @pytest.mark.asyncio
    async def test_active_task_subscribe_queue_shutdown(
        self,
        active_task: ActiveTask,
        agent_executor: Mock,
        request_context: Mock,
    ) -> None:
        """Test subscribe when the queue is shut down."""

        async def long_execute(*args, **kwargs):
            await asyncio.sleep(10)

        agent_executor.execute = AsyncMock(side_effect=long_execute)
        await active_task.enqueue_request(request_context)
        await active_task.start(
            call_context=ServerCallContext(), create_task_if_missing=True
        )

        tapped = await active_task._event_queue_subscribers.tap()

        with patch.object(
            active_task._event_queue_subscribers, 'tap', return_value=tapped
        ):
            # Close the queue while subscribe is waiting
            async def close_later():
                await asyncio.sleep(0.2)
                await tapped.close()

            _ = asyncio.create_task(close_later())

            async for _ in active_task.subscribe():
                pass

        # Should finish normally after QueueShutDown

    @pytest.mark.asyncio
    async def test_active_task_subscribe_yield_then_shutdown(
        self,
        active_task: ActiveTask,
        agent_executor: Mock,
        request_context: Mock,
    ) -> None:
        """Test subscribe when an event is yielded and then the queue is shut down."""
        msg = Message(message_id='m1')

        async def execute_mock(req, q):
            await q.enqueue_event(msg)
            await asyncio.sleep(0.5)
            # Finish producer
            active_task._request_queue.shutdown(immediate=True)

        agent_executor.execute = AsyncMock(side_effect=execute_mock)
        await active_task.enqueue_request(request_context)
        await active_task.start(
            call_context=ServerCallContext(), create_task_if_missing=True
        )

        events = [event async for event in active_task.subscribe()]
        assert len(events) == 1
        assert events[0] == msg

    @pytest.mark.asyncio
    async def test_active_task_task_sets_result_first(
        self,
        active_task: ActiveTask,
        agent_executor: Mock,
        request_context: Mock,
        task_manager: Mock,
    ) -> None:
        """Test that enqueuing a Task sets result_available when no result yet."""
        task_obj = Task(
            id='test-task-id',
            status=TaskStatus(state=TaskState.TASK_STATE_COMPLETED),
        )

        async def execute_mock(req, q):
            # No result available yet
            await q.enqueue_event(task_obj)

        agent_executor.execute = AsyncMock(side_effect=execute_mock)
        task_manager.get_task.side_effect = [
            Task(
                id='test-task-id',
                status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
            )
        ] + [task_obj] * 10

        await active_task.start(
            call_context=ServerCallContext(), create_task_if_missing=True
        )

        events = [
            e async for e in active_task.subscribe(request=request_context)
        ]

        result = events[-1] if events else None
        assert result == task_obj

    @pytest.mark.asyncio
    async def test_active_task_subscribe_cancelled_during_yield(
        self,
        active_task: ActiveTask,
        agent_executor: Mock,
        request_context: Mock,
    ) -> None:
        """Test subscribe cancellation while yielding (GeneratorExit)."""
        msg = Message(message_id='m1')

        async def execute_mock(req, q):
            await q.enqueue_event(msg)
            await asyncio.sleep(10)

        agent_executor.execute = AsyncMock(side_effect=execute_mock)
        await active_task.enqueue_request(request_context)
        await active_task.start(
            call_context=ServerCallContext(), create_task_if_missing=True
        )

        it = active_task.subscribe()
        async for event in it:
            assert event == msg
            # Cancel while we have the event (inside the loop)
            await it.aclose()
            break

    @pytest.mark.asyncio
    async def test_active_task_cancel_when_already_closed(
        self,
        active_task: ActiveTask,
        agent_executor: Mock,
        request_context: Mock,
        task_manager: Mock,
    ) -> None:
        """Test cancel when the event queue is already closed."""

        async def execute_mock(req, q):
            active_task._request_queue.shutdown(immediate=True)

        agent_executor.execute = AsyncMock(side_effect=execute_mock)
        task_manager.get_task.return_value = Task(id='test')
        await active_task.enqueue_request(request_context)
        await active_task.start(
            call_context=ServerCallContext(), create_task_if_missing=True
        )

        # Forced queue close.
        await active_task._event_queue_agent.close()
        await active_task._event_queue_subscribers.close()

        # Now cancel the task itself.
        await active_task.cancel(request_context)
        # wait() was removed, no need to wait here.

        # Cancel again should not do anything.
        await active_task.cancel(request_context)
        # wait() was removed, no need to wait here.

    @pytest.mark.asyncio
    async def test_active_task_subscribe_dequeue_failure(
        self,
        active_task: ActiveTask,
        agent_executor: Mock,
        request_context: Mock,
    ) -> None:
        """Test subscribe when dequeue_event fails on the tapped queue."""

        async def slow_execute(req, q):
            await asyncio.sleep(10)

        agent_executor.execute = AsyncMock(side_effect=slow_execute)
        await active_task.enqueue_request(request_context)
        await active_task.start(
            call_context=ServerCallContext(), create_task_if_missing=True
        )

        mock_tapped_queue = Mock(spec=EventQueue)
        mock_tapped_queue.dequeue_event = AsyncMock(
            side_effect=RuntimeError('Tapped queue crash')
        )
        mock_tapped_queue.close = AsyncMock()

        with (
            patch.object(
                active_task._event_queue_subscribers,
                'tap',
                return_value=mock_tapped_queue,
            ),
            pytest.raises(RuntimeError, match='Tapped queue crash'),
        ):
            async for _ in active_task.subscribe():
                pass

        mock_tapped_queue.close.assert_called_once()

    @pytest.mark.asyncio
    async def test_active_task_consumer_interrupted_multiple_times(
        self,
        active_task: ActiveTask,
        agent_executor: Mock,
        request_context: Mock,
        task_manager: Mock,
    ) -> None:
        """Test consumer receiving multiple interrupting events."""
        task_obj = Task(
            id='test-task-id',
            status=TaskStatus(state=TaskState.TASK_STATE_AUTH_REQUIRED),
        )

        async def execute_mock(req, q):
            await q.enqueue_event(
                TaskStatusUpdateEvent(
                    task_id='test-task-id',
                    status=TaskStatus(state=TaskState.TASK_STATE_AUTH_REQUIRED),
                )
            )
            await q.enqueue_event(
                TaskStatusUpdateEvent(
                    task_id='test-task-id',
                    status=TaskStatus(
                        state=TaskState.TASK_STATE_INPUT_REQUIRED
                    ),
                )
            )

        agent_executor.execute = AsyncMock(side_effect=execute_mock)
        task_manager.get_task.side_effect = [
            Task(
                id='test-task-id',
                status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
            )
        ] + [task_obj] * 10

        await active_task.start(
            call_context=ServerCallContext(), create_task_if_missing=True
        )

        events = [
            e async for e in active_task.subscribe(request=request_context)
        ]

        result = events[0] if events else None
        assert result.status.state == TaskState.TASK_STATE_AUTH_REQUIRED

    @pytest.mark.asyncio
    async def test_active_task_subscribe_immediate_finish(
        self,
        active_task: ActiveTask,
        agent_executor: Mock,
        request_context: Mock,
    ) -> None:
        """Test subscribe when the task finishes immediately."""

        async def execute_mock(req, q):
            active_task._request_queue.shutdown(immediate=True)

        agent_executor.execute = AsyncMock(side_effect=execute_mock)

        await active_task.enqueue_request(request_context)
        await active_task.start(
            call_context=ServerCallContext(), create_task_if_missing=True
        )

        # Wait for it to finish
        await active_task._is_finished.wait()

        with pytest.raises(
            UnsupportedOperationError, match=r'Task .* is already completed'
        ):
            async for _ in active_task.subscribe():
                pass

    @pytest.mark.asyncio
    async def test_active_task_start_producer_immediate_error(
        self,
        active_task: ActiveTask,
        agent_executor: Mock,
        request_context: Mock,
    ) -> None:
        """Test start when producer fails immediately."""
        agent_executor.execute = AsyncMock(
            side_effect=ValueError('Quick failure')
        )

        await active_task.enqueue_request(request_context)
        await active_task.start(
            call_context=ServerCallContext(), create_task_if_missing=True
        )

        # Consumer should also finish
        with pytest.raises(ValueError, match='Quick failure'):
            async for _ in active_task.subscribe():
                pass

    @pytest.mark.asyncio
    async def test_active_task_subscribe_finished_during_wait(
        self,
        active_task: ActiveTask,
        agent_executor: Mock,
        request_context: Mock,
    ) -> None:
        """Test subscribe when the task finishes while waiting for an event."""

        async def slow_execute(req, q):
            # Do nothing and just finish
            await asyncio.sleep(0.5)
            active_task._request_queue.shutdown(immediate=True)

        agent_executor.execute = AsyncMock(side_effect=slow_execute)

        await active_task.enqueue_request(request_context)
        await active_task.start(
            call_context=ServerCallContext(), create_task_if_missing=True
        )

        async def consume():
            async for _ in active_task.subscribe():
                pass

        task = asyncio.create_task(consume())
        await asyncio.sleep(0.2)

        # Task is still running, subscribe is waiting.
        # Now it finishes.
        await asyncio.sleep(0.5)
        await task  # Should finish normally

    @pytest.mark.asyncio
    async def test_active_task_maybe_cleanup_not_finished(
        self,
        agent_executor: Mock,
        task_manager: Mock,
        push_sender: Mock,
    ) -> None:
        """Test that cleanup is not called if task is not finished."""
        on_cleanup = Mock()
        active_task = ActiveTask(
            agent_executor=agent_executor,
            task_id='test-task-id',
            task_manager=task_manager,
            push_sender=push_sender,
            on_cleanup=on_cleanup,
        )

        # Explicitly call private _maybe_cleanup to verify it respects finished state
        await active_task._maybe_cleanup()
        on_cleanup.assert_not_called()

    @pytest.mark.asyncio
    async def test_active_task_subscribe_inner_exception(
        self,
        active_task: ActiveTask,
        agent_executor: Mock,
        request_context: Mock,
    ) -> None:
        """Test the generic exception block in subscribe."""

        async def slow_execute(req, q):
            await asyncio.sleep(10)

        agent_executor.execute = AsyncMock(side_effect=slow_execute)
        await active_task.enqueue_request(request_context)
        await active_task.start(
            call_context=ServerCallContext(), create_task_if_missing=True
        )

        mock_tapped_queue = Mock(spec=EventQueue)
        # dequeue_event returns a task that fails
        mock_tapped_queue.dequeue_event = AsyncMock(
            side_effect=Exception('Inner error')
        )
        mock_tapped_queue.close = AsyncMock()

        with (
            patch.object(
                active_task._event_queue_subscribers,
                'tap',
                return_value=mock_tapped_queue,
            ),
            pytest.raises(Exception, match='Inner error'),
        ):
            async for _ in active_task.subscribe():
                pass

    @pytest.mark.asyncio
    @pytest.mark.timeout(5)
    async def test_active_task_cancel_while_subscribed_frees_producer(
        self,
        active_task: ActiveTask,
        agent_executor: Mock,
        request_context: Mock,
        task_manager: Mock,
    ) -> None:
        """Regression (#1322): cancelling a stream frees its producer."""
        hang = asyncio.Event()
        executing = asyncio.Event()

        async def execute_mock(req, q):
            executing.set()
            await hang.wait()  # long-running work, cancelled from outside

        agent_executor.execute = AsyncMock(side_effect=execute_mock)
        task_manager.get_task = AsyncMock(
            return_value=Task(
                id='test-task-id',
                status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
            )
        )

        await active_task.enqueue_request(request_context)
        await active_task.start(
            call_context=ServerCallContext(), create_task_if_missing=True
        )
        producer = active_task._producer_task
        assert producer is not None

        # Subscribe before cancellation so the lifecycle event requires an ack.
        subscription = active_task.subscribe(request=request_context)

        async def drain() -> None:
            async for _event in subscription:
                pass

        reader = asyncio.create_task(drain())
        # Ensure cancellation reaches _run_producer's cleanup path.
        await asyncio.wait_for(executing.wait(), timeout=2)
        producer.cancel()

        # Graceful cleanup must not wait on an unacknowledged lifecycle event.
        await asyncio.wait_for(asyncio.shield(producer), timeout=2)

        reader.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await reader
        hang.set()
        await active_task.aclose()

    @pytest.mark.asyncio
    async def test_active_task_subscribe_acks_raised_exception(
        self,
        active_task: ActiveTask,
    ) -> None:
        """A re-raised queue exception is still acknowledged."""
        tapped_queue = Mock(spec=EventQueue)
        tapped_queue.dequeue_event = AsyncMock(
            return_value=(RuntimeError('boom'), None)
        )
        tapped_queue.close = AsyncMock()

        with (
            patch.object(
                active_task._event_queue_subscribers,
                'tap',
                return_value=tapped_queue,
            ),
            pytest.raises(RuntimeError, match='boom'),
        ):
            await anext(active_task.subscribe())

        tapped_queue.task_done.assert_called_once_with()


@pytest.mark.asyncio
async def test_active_task_subscribe_include_initial_task():
    agent_executor = Mock()
    task_manager = Mock()
    request_context = Mock(spec=RequestContext)

    active_task = ActiveTask(
        agent_executor=agent_executor,
        task_id='test-task-id',
        task_manager=task_manager,
        push_sender=Mock(),
    )

    initial_task = Task(
        id='test-task-id', status=TaskStatus(state=TaskState.TASK_STATE_WORKING)
    )

    async def execute_mock(req, q):
        active_task._request_queue.shutdown(immediate=True)

    agent_executor.execute = AsyncMock(side_effect=execute_mock)
    task_manager.get_task = AsyncMock(return_value=initial_task)
    task_manager.save_task_event = AsyncMock()

    await active_task.enqueue_request(request_context)
    await active_task.start(
        call_context=ServerCallContext(), create_task_if_missing=True
    )

    events = [e async for e in active_task.subscribe(include_initial_task=True)]

    # Verify that the first yielded event is the initial task
    assert len(events) >= 1
    assert events[0] == initial_task


@pytest.mark.timeout(1)
@pytest.mark.asyncio
async def test_active_task_subscribe_request_parameter():
    agent_executor = Mock()
    task_manager = Mock()
    request_context = Mock(spec=RequestContext)

    active_task = ActiveTask(
        agent_executor=agent_executor,
        task_id='test-task-id',
        task_manager=task_manager,
        push_sender=Mock(),
    )

    async def execute_mock(req, q):
        # We simulate the task finishing successfully, so it will emit _RequestCompleted
        pass

    agent_executor.execute = AsyncMock(side_effect=execute_mock)
    agent_executor.cancel = AsyncMock()
    task_manager.get_task = AsyncMock(
        return_value=Task(
            id='test-task-id',
            status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
        )
    )
    task_manager.save_task_event = AsyncMock()
    task_manager.process = AsyncMock(side_effect=lambda x: x)

    await active_task.start(
        call_context=ServerCallContext(), create_task_if_missing=True
    )

    # Pass request_context directly to subscribe without enqueuing manually
    events = [e async for e in active_task.subscribe(request=request_context)]

    # Should complete without error, and yield no events (just _RequestCompleted which is hidden)
    assert len(events) == 0

    await active_task.cancel(request_context)


@pytest.mark.timeout(5)
@pytest.mark.asyncio
async def test_producer_awaited_on_normal_completion():
    """Verify producer is awaited before cleanup to prevent GC warnings.

    Regression test for #1121: when the consumer finishes first (normal
    completion path), the producer must be awaited before
    _maybe_cleanup() releases the ActiveTask reference, otherwise asyncio
    logs "Task was destroyed but it is pending!".
    """
    agent_executor = Mock()
    task_manager = Mock()
    cleanup_called = False

    def on_cleanup(_task: ActiveTask) -> None:
        nonlocal cleanup_called
        cleanup_called = True

    active_task = ActiveTask(
        agent_executor=agent_executor,
        task_id='test-task-id',
        task_manager=task_manager,
        on_cleanup=on_cleanup,
    )

    execute_started = asyncio.Event()
    execute_barrier = asyncio.Event()

    async def execute_mock(req, q):
        execute_started.set()
        await execute_barrier.wait()

    agent_executor.execute = AsyncMock(side_effect=execute_mock)
    agent_executor.cancel = AsyncMock()
    task_manager.get_task = AsyncMock(
        return_value=Task(
            id='test-task-id',
            status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
        )
    )
    task_manager.save_task_event = AsyncMock()
    task_manager.ensure_task_id = AsyncMock(
        return_value=Task(
            id='test-task-id',
            status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
        )
    )
    task_manager.process = AsyncMock(side_effect=lambda x: x)

    request_context = Mock(spec=RequestContext)
    request_context.call_context = ServerCallContext()
    request_context.context_id = 'test-context'
    request_context.message = None

    await active_task.enqueue_request(request_context)
    await active_task.start(
        call_context=ServerCallContext(), create_task_if_missing=True
    )

    await execute_started.wait()

    if active_task._consumer_task:
        active_task._consumer_task.cancel()

        # Release the producer so it can finish its work and loop back
        # to get(), where it will receive QueueShutDown.
        execute_barrier.set()

        try:
            await active_task._consumer_task
        except asyncio.CancelledError:
            pass

    await active_task._is_finished.wait()

    assert active_task._producer_task is not None
    assert active_task._producer_task.done(), (
        'Producer task should be done after consumer teardown'
    )
    assert cleanup_called, (
        'on_cleanup should be called after producer is drained'
    )


@pytest.mark.timeout(5)
@pytest.mark.asyncio
async def test_active_task_aclose_reaps_background_tasks():
    """aclose() drains a live producer and consumer."""
    agent_executor = Mock()
    task_manager = Mock()
    request_context = Mock(spec=RequestContext)

    active_task = ActiveTask(
        agent_executor=agent_executor,
        task_id='test-task-id',
        task_manager=task_manager,
        push_sender=Mock(),
    )

    async def slow_execute(req, q):
        await asyncio.sleep(10)

    agent_executor.execute = AsyncMock(side_effect=slow_execute)
    task_manager.get_task = AsyncMock(
        return_value=Task(
            id='test-task-id',
            status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
        )
    )

    await active_task.enqueue_request(request_context)
    await active_task.start(
        call_context=ServerCallContext(), create_task_if_missing=True
    )

    await active_task.aclose()

    assert active_task._producer_task is not None
    assert active_task._producer_task.done()
    assert active_task._consumer_task is not None
    assert active_task._consumer_task.done()
    assert active_task._is_finished.is_set()


@pytest.mark.timeout(5)
@pytest.mark.asyncio
async def test_active_task_aclose_force_closes_undrained_subscriber():
    """aclose() unblocks past an undrained subscriber sink.

    Reproduces issue #1101: a graceful close(immediate=False) would block
    forever on the leaked sink's join().
    """
    agent_executor = Mock()
    task_manager = Mock()
    request_context = Mock(spec=RequestContext)

    active_task = ActiveTask(
        agent_executor=agent_executor,
        task_id='test-task-id',
        task_manager=task_manager,
        push_sender=Mock(),
    )

    async def slow_execute(req, q):
        await asyncio.sleep(10)

    agent_executor.execute = AsyncMock(side_effect=slow_execute)
    task_manager.get_task = AsyncMock(
        return_value=Task(
            id='test-task-id',
            status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
        )
    )

    await active_task.enqueue_request(request_context)
    await active_task.start(
        call_context=ServerCallContext(), create_task_if_missing=True
    )

    # Leak a subscriber sink and push an event into it without draining it.
    leaked = await active_task._event_queue_subscribers.tap()
    await active_task._event_queue_subscribers.enqueue_event(Message())
    await asyncio.sleep(0.05)

    await active_task.aclose()

    assert active_task._producer_task is not None
    assert active_task._producer_task.done()
    assert leaked.is_closed()


@pytest.mark.timeout(5)
@pytest.mark.asyncio
async def test_active_task_aclose_never_started_shuts_down_request_queue():
    """aclose() on a never-started task shuts down the request queue.

    If start() was never called, the producer and consumer `finally` blocks
    that normally shut down `_request_queue` never run, so without this a
    caller parked in `enqueue_request()` would never be released.
    """
    active_task = ActiveTask(
        agent_executor=Mock(),
        task_id='test-task-id',
        task_manager=Mock(),
        push_sender=Mock(),
    )

    # Swap in a bounded queue and fill it so the next enqueue_request parks.
    active_task._request_queue = create_async_queue(maxsize=1)
    await active_task.enqueue_request(Mock(spec=RequestContext))
    waiter = asyncio.create_task(
        active_task.enqueue_request(Mock(spec=RequestContext))
    )
    await asyncio.sleep(0.05)
    assert not waiter.done()

    await active_task.aclose()

    # The parked waiter is released with the shutdown error, and any
    # subsequent enqueue fails fast instead of hanging.
    with pytest.raises(QueueShutDown):
        await waiter
    with pytest.raises(QueueShutDown):
        await active_task.enqueue_request(Mock(spec=RequestContext))


@pytest.mark.timeout(5)
@pytest.mark.asyncio
async def test_subscriber_taps_are_evict_on_full():
    """Subscriber sinks opt into evict-on-full dispatch.

    A subscriber can be abandoned (non-blocking send whose response already
    returned), so its sink must never wedge dispatch for other subscribers.
    """
    agent_executor = Mock()
    task_manager = Mock()

    active_task = ActiveTask(
        agent_executor=agent_executor,
        task_id='test-task-id',
        task_manager=task_manager,
        push_sender=Mock(),
    )

    async def slow_execute(req, q):
        await asyncio.sleep(10)

    agent_executor.execute = AsyncMock(side_effect=slow_execute)
    task_manager.get_task = AsyncMock(
        return_value=Task(
            id='test-task-id',
            status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
        )
    )
    await active_task.enqueue_request(Mock(spec=RequestContext))
    await active_task.start(
        call_context=ServerCallContext(), create_task_if_missing=True
    )

    subscriber = active_task.subscribe(include_initial_task=True)
    task = await anext(subscriber)
    assert task.id == 'test-task-id'

    sinks = active_task._event_queue_subscribers._sinks
    assert sinks, 'subscribe should have tapped a sink'
    assert all(sink._evict_on_full for sink in sinks)

    await subscriber.aclose()
    background = [
        t
        for t in (active_task._producer_task, active_task._consumer_task)
        if t is not None
    ]
    for t in background:
        t.cancel()
    await asyncio.gather(*background, return_exceptions=True)


@pytest.mark.timeout(5)
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('stored_task', 'expected_error'),
    [
        (
            Task(
                id='test-task-id',
                status=TaskStatus(state=TaskState.TASK_STATE_COMPLETED),
            ),
            UnsupportedOperationError,
        ),
        (None, TaskNotFoundError),
    ],
)
async def test_active_task_start_setup_failure_closes_event_queues(
    stored_task, expected_error
):
    """A failed start() closes both event queues.

    Each EventQueueSource starts its dispatcher task when it is created, so
    without this the dispatchers stay pending until garbage collection and
    surface as ``Task was destroyed but it is pending!``.
    """
    task_manager = Mock()
    task_manager.get_task = AsyncMock(return_value=stored_task)

    active_task = ActiveTask(
        agent_executor=Mock(),
        task_id='test-task-id',
        task_manager=task_manager,
        push_sender=Mock(),
    )

    with pytest.raises(expected_error):
        await active_task.start(
            call_context=ServerCallContext(), create_task_if_missing=False
        )

    assert active_task._event_queue_agent._dispatcher_task.done()
    assert active_task._event_queue_subscribers._dispatcher_task.done()


class _NoopExecutor(AgentExecutor):
    def __init__(self, *, cancel_error: Exception | None = None) -> None:
        self._cancel_error = cancel_error

    async def execute(
        self, context: RequestContext, event_queue: BaseEventQueue
    ) -> None:
        del context, event_queue

    async def cancel(
        self, context: RequestContext, event_queue: BaseEventQueue
    ) -> None:
        del context, event_queue
        if self._cancel_error is not None:
            raise self._cancel_error


class _FuncExecutor(AgentExecutor):
    def __init__(
        self,
        on_execute: Callable[[RequestContext, BaseEventQueue], Awaitable[None]],
    ) -> None:
        self._on_execute = on_execute

    async def execute(
        self, context: RequestContext, event_queue: BaseEventQueue
    ) -> None:
        await self._on_execute(context, event_queue)

    async def cancel(
        self, context: RequestContext, event_queue: BaseEventQueue
    ) -> None:
        del context, event_queue


class _WorkingExecutor(AgentExecutor):
    def __init__(
        self,
        task_id: str,
        context_id: str,
        *,
        working_gate: asyncio.Event | None = None,
        hold: asyncio.Event | None = None,
        after_working_error: Exception | None = None,
        cancel_entered: asyncio.Event | None = None,
        cancel_gate: asyncio.Event | None = None,
    ) -> None:
        self.task_id = task_id
        self.context_id = context_id
        self.working_gate = working_gate
        self.hold = hold
        self.after_working_error = after_working_error
        self.cancel_entered = cancel_entered
        self.cancel_gate = cancel_gate

    async def execute(
        self, context: RequestContext, event_queue: BaseEventQueue
    ) -> None:
        del context
        await event_queue.enqueue_event(
            Task(
                id=self.task_id,
                context_id=self.context_id,
                status=TaskStatus(state=TaskState.TASK_STATE_SUBMITTED),
            )
        )
        if self.working_gate is not None:
            await self.working_gate.wait()
        await event_queue.enqueue_event(
            TaskStatusUpdateEvent(
                task_id=self.task_id,
                context_id=self.context_id,
                status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
            )
        )
        if self.after_working_error is not None:
            raise self.after_working_error
        if self.hold is not None:
            await self.hold.wait()

    async def cancel(
        self, context: RequestContext, event_queue: BaseEventQueue
    ) -> None:
        del context, event_queue
        if self.cancel_entered is not None:
            self.cancel_entered.set()
        if self.cancel_gate is not None:
            await self.cancel_gate.wait()


class _TrackingClaim(TaskClaim):
    def __init__(
        self,
        task_id: str = 't-1',
        *,
        on_turn_ended: Exception | None = None,
    ) -> None:
        self._task_id = task_id
        self._on_turn_ended = on_turn_ended
        self._holders: list[Callable[[], None]] = []
        self.active = True
        self.released = 0
        self.events: list[str] = []
        self.turn_ended_event = asyncio.Event()
        self.released_event = asyncio.Event()

    def hold(self, on_lost: Callable[[], None]) -> None:
        self._holders.append(on_lost)

    async def release(self, on_lost: Callable[[], None]) -> None:
        if on_lost in self._holders:
            self._holders.remove(on_lost)
        self.released += 1
        self.events.append('release')
        self.released_event.set()

    async def turn_started(self) -> None:
        self.events.append('turn_started')

    async def turn_ended(self) -> None:
        self.events.append('turn_ended')
        self.turn_ended_event.set()
        if self._on_turn_ended is not None:
            raise self._on_turn_ended

    async def ensure_active(self) -> None:
        if not self.active:
            raise ClaimLostError(self._task_id)

    def lose(self) -> None:
        for on_lost in list(self._holders):
            on_lost()


class _FaultyVersionedStore(VersionedTaskStore):
    def __init__(
        self,
        initial: Task | None = None,
        *,
        conflict_save: bool = False,
        conflict_update: bool = False,
        before_save: Callable[[Task], Awaitable[None]] | None = None,
        on_save: Callable[[Task], None] | None = None,
        before_update: Callable[[Task], None] | None = None,
    ) -> None:
        self._task: Task | None = None
        self._version = 0
        if initial is not None:
            self._task = Task()
            self._task.CopyFrom(initial)
            self._version = 1
        self.conflict_save = conflict_save
        self.conflict_update = conflict_update
        self.before_save = before_save
        self.on_save = on_save
        self.before_update = before_update
        self.update_calls = 0

    async def save(
        self,
        task: Task,
        *,
        event: Any,
        prev: Task | None,
        prev_version: TaskVersion,
        context: ServerCallContext,
    ) -> TaskVersion:
        del event, prev, prev_version, context
        if self.before_save is not None:
            await self.before_save(task)
        if self.conflict_save:
            raise ConcurrentTaskModificationError(task.id)
        copy = Task()
        copy.CopyFrom(task)
        self._task = copy
        self._version += 1
        if self.on_save is not None:
            self.on_save(copy)
        return TaskVersion(self._version)

    async def update(
        self,
        task_id: str,
        change: Callable[[Task], Any],
        *,
        context: ServerCallContext,
    ) -> StoredTask | None:
        del context
        if self.conflict_update:
            raise ConcurrentTaskModificationError(task_id)
        self.update_calls += 1
        if self._task is None or self._task.id != task_id:
            return None
        if self.before_update is not None:
            self.before_update(self._task)
            self._version += 1
        copy = Task()
        copy.CopyFrom(self._task)
        if change(copy) is None:
            return StoredTask(copy, TaskVersion(self._version))
        self._task = copy
        self._version += 1
        return StoredTask(copy, TaskVersion(self._version))

    async def get(
        self, task_id: str, context: ServerCallContext
    ) -> StoredTask | None:
        del context
        if self._task is None or self._task.id != task_id:
            return None
        copy = Task()
        copy.CopyFrom(self._task)
        return StoredTask(copy, TaskVersion(self._version))

    async def list(
        self, params: ListTasksRequest, context: ServerCallContext
    ) -> ListTasksResponse:
        del params, context
        return ListTasksResponse()

    async def delete(self, task_id: str, context: ServerCallContext) -> None:
        del task_id, context


class _RecordingStream(TaskEventStream):
    def __init__(self) -> None:
        self.published: list[VersionedEvent] = []

    async def publish(
        self,
        task_id: str,
        event: VersionedEvent,
        *,
        context: ServerCallContext | None = None,
    ) -> None:
        del task_id, context
        self.published.append(event)

    async def subscribe(
        self, task_id: str, *, after: TaskVersion
    ) -> AsyncGenerator[VersionedEvent, None]:
        del task_id
        if False:
            yield VersionedEvent(event=Task(), version=after)

    async def destroy(self, task_id: str) -> None:
        del task_id


class _RecordingPlugin(TaskObserverPlugin):
    name = 'rec'

    def __init__(self) -> None:
        self.infos: list[TaskEventInfo] = []

    async def on_task_event(self, info: TaskEventInfo) -> None:
        self.infos.append(info)


class _SignalingLock(asyncio.Lock):
    def __init__(self) -> None:
        super().__init__()
        self.waiting = asyncio.Event()

    async def acquire(self) -> Literal[True]:
        self.waiting.set()
        return await super().acquire()


def _request_context(task_id: str, context_id: str) -> RequestContext:
    return RequestContext(
        call_context=ServerCallContext(),
        task_id=task_id,
        context_id=context_id,
    )


def _make_active_task(
    executor: AgentExecutor | None = None,
    *,
    task_id: str = 't-1',
    context_id: str | None = None,
    store: TaskStore | VersionedTaskStore | None = None,
    claim: TaskClaim = LOCAL_CLAIM,
    push_sender: PushNotificationSender | None = None,
    event_stream: TaskEventStream | None = None,
    on_cleanup: Callable[[ActiveTask], None] | None = None,
    plugins: PluginManager | None = None,
    change_notifier: TaskChangeNotifier | None = None,
    live_input: bool = False,
) -> ActiveTask:
    tm = TaskManager(
        task_id=task_id,
        context_id=context_id or f'c-{task_id}',
        task_store=InMemoryTaskStore() if store is None else store,
        initial_message=None,
        context=ServerCallContext(),
        plugins=plugins,
        change_notifier=change_notifier,
    )
    return ActiveTask(
        agent_executor=executor or _NoopExecutor(),
        task_id=task_id,
        task_manager=tm,
        push_sender=push_sender,
        on_cleanup=on_cleanup,
        event_stream=event_stream,
        claim=claim,
        live_input=live_input,
    )


async def _collect(stream: AsyncIterator[object]) -> list[object]:
    return [ev async for ev in stream]


async def _cancel_waiting_subscriber(active: ActiveTask) -> None:
    lock = _SignalingLock()
    active._lock = lock
    await lock.acquire()
    lock.waiting.clear()
    sub = active.subscribe(include_initial_task=True, in_use=True)
    sub_task = asyncio.create_task(anext(sub))
    await asyncio.wait_for(lock.waiting.wait(), timeout=2.0)
    sub_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await sub_task
    lock.release()


@pytest.mark.timeout(5)
@pytest.mark.asyncio
async def test_release_if_idle_does_not_release_with_unfinished_turn() -> None:
    """release_if_idle must not close ActiveTask during producer lock handoff."""
    started = asyncio.Event()
    release_exec = asyncio.Event()

    async def _run(_ctx: RequestContext, q: BaseEventQueue) -> None:
        started.set()
        await release_exec.wait()
        await q.enqueue_event(
            Task(
                id='t-race',
                context_id='c-race',
                status=TaskStatus(state=TaskState.TASK_STATE_INPUT_REQUIRED),
            )
        )

    active = _make_active_task(
        _FuncExecutor(_run), task_id='t-race', context_id='c-race'
    )
    lock = _SignalingLock()
    active._request_lock = lock
    await active.start(ServerCallContext(), create_task_if_missing=True)
    try:
        # Hold _request_lock so the producer dequeues the turn and parks on
        # _request_lock.acquire() with an empty _request_queue.
        await lock.acquire()
        lock.waiting.clear()
        await active.enqueue_request(_request_context('t-race', 'c-race'))
        active._unfinished_turns += 1
        await asyncio.wait_for(lock.waiting.wait(), timeout=2.0)
        assert active._request_queue.empty()

        # Exact race window: empty queue, unlocked lock, producer not yet resumed.
        lock.release()
        await active.release_if_idle()
        assert not active.is_finished
        assert not active._released
        await asyncio.wait_for(started.wait(), timeout=2.0)
        release_exec.set()
    finally:
        await active.aclose()


@pytest.mark.timeout(5)
@pytest.mark.asyncio
@pytest.mark.parametrize(
    'turn_ended_error',
    [ClaimLostError('t-inp'), RuntimeError('transient db error')],
    ids=['claim_lost', 'transient_db'],
)
async def test_turn_ended_error_does_not_overwrite_input_required_to_failed(
    turn_ended_error: Exception,
) -> None:
    """ClaimLostError or transient DB blip in turn_ended must keep INPUT_REQUIRED."""
    store = InMemoryTaskStore()

    async def _emit_input(_ctx: RequestContext, q: BaseEventQueue) -> None:
        await q.enqueue_event(
            Task(
                id='t-inp',
                context_id='c-inp',
                status=TaskStatus(state=TaskState.TASK_STATE_INPUT_REQUIRED),
            )
        )

    active = _make_active_task(
        _FuncExecutor(_emit_input),
        task_id='t-inp',
        context_id='c-inp',
        store=store,
        claim=_TrackingClaim('t-inp', on_turn_ended=turn_ended_error),
    )
    await active.start(ServerCallContext(), create_task_if_missing=True)
    with contextlib.suppress(ClaimLostError):
        async for _ in active.subscribe(
            request=_request_context('t-inp', 'c-inp')
        ):
            pass
    await active.aclose()

    stored = await store.get('t-inp', ServerCallContext())
    assert stored is not None
    assert stored.status.state == TaskState.TASK_STATE_INPUT_REQUIRED


@pytest.mark.timeout(5)
@pytest.mark.asyncio
async def test_claim_ensure_active_fences_mid_turn_writes() -> None:
    """A claim failing ensure_active() blocks mid-turn store writes."""
    first_saved = asyncio.Event()
    claim = _TrackingClaim('t-fence')
    store = _FaultyVersionedStore(on_save=lambda _t: first_saved.set())

    async def _two_step(_ctx: RequestContext, q: BaseEventQueue) -> None:
        await q.enqueue_event(
            Task(
                id='t-fence',
                context_id='c-fence',
                status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
            )
        )
        await asyncio.wait_for(first_saved.wait(), timeout=2.0)
        claim.active = False
        await q.enqueue_event(
            TaskStatusUpdateEvent(
                task_id='t-fence',
                context_id='c-fence',
                status=TaskStatus(state=TaskState.TASK_STATE_COMPLETED),
            )
        )

    active = _make_active_task(
        _FuncExecutor(_two_step),
        task_id='t-fence',
        context_id='c-fence',
        store=store,
        claim=claim,
    )
    await active.start(ServerCallContext(), create_task_if_missing=True)
    with pytest.raises(ClaimLostError):
        async for _ in active.subscribe(
            request=_request_context('t-fence', 'c-fence')
        ):
            pass
    await active.aclose()

    stored = await store.get('t-fence', ServerCallContext())
    assert stored is not None
    assert stored.task.status.state == TaskState.TASK_STATE_WORKING


@pytest.mark.timeout(5)
@pytest.mark.asyncio
async def test_cancel_fallback_stamps_timestamp_and_preserves_status_message() -> (
    None
):
    """Fallback CANCELED write stamps timestamp and moves prior status.message to history."""
    store = InMemoryTaskStore()
    await store.save(
        Task(
            id='t-can',
            context_id='c-can',
            status=TaskStatus(
                state=TaskState.TASK_STATE_INPUT_REQUIRED,
                message=Message(
                    message_id='agent-prompt',
                    role=Role.ROLE_AGENT,
                    parts=[Part(text='need more info')],
                ),
            ),
        ),
        ServerCallContext(),
    )
    active = _make_active_task(task_id='t-can', context_id='c-can', store=store)
    active._is_finished.set()
    result = await active.cancel(ServerCallContext())
    assert result.status.state == TaskState.TASK_STATE_CANCELED
    assert result.status.HasField('timestamp')
    assert not result.status.HasField('message')
    assert [m.message_id for m in result.history] == ['agent-prompt']
    await active.aclose()


@pytest.mark.asyncio
async def test_deprecated_idle_release_methods_and_init_param() -> None:
    """ActiveTask and ActiveTaskRegistry accept deprecated interrupted_task_timeout
    in their base positions and keep idle-release methods as deprecated no-ops."""
    store = InMemoryTaskStore()
    registry = ActiveTaskRegistry(
        _NoopExecutor(), store, None, None, 5.0, None, None
    )
    tm = TaskManager(
        task_id='t-depr',
        context_id='c-depr',
        task_store=store,
        initial_message=None,
        context=ServerCallContext(),
    )
    active = ActiveTask(_NoopExecutor(), 't-depr', tm, None, None, None, 5.0)
    with pytest.warns(DeprecationWarning, match='schedule_idle_release'):
        active.schedule_idle_release()
    with pytest.warns(DeprecationWarning, match='cancel_idle_release'):
        active.cancel_idle_release()
    assert not active.is_finished
    await active.aclose()
    await registry.aclose()


@pytest.mark.timeout(5)
@pytest.mark.asyncio
async def test_cancel_close_out_falls_back_to_locking_update_when_cas_loses() -> (
    None
):
    """When CAS save keeps conflicting, ActiveTask.cancel falls back to store.update()
    without writing FAILED and delivers all notifications."""
    initial = Task(
        id='t-busy',
        context_id='c-busy',
        generation=3,
        status=TaskStatus(
            state=TaskState.TASK_STATE_WORKING,
            message=Message(
                message_id='m-status',
                role=Role.ROLE_AGENT,
                parts=[Part(text='working')],
            ),
        ),
    )
    store = _FaultyVersionedStore(initial, conflict_save=True)
    stream = _RecordingStream()
    push = Mock(spec=PushNotificationSender)
    push.send_notification = AsyncMock()
    plugin = _RecordingPlugin()
    notifier = TaskChangeNotifier()
    active = _make_active_task(
        task_id='t-busy',
        context_id='c-busy',
        store=store,
        push_sender=push,
        event_stream=stream,
        plugins=SequentialPluginManager(plugin),
        change_notifier=notifier,
    )
    await active.start(ServerCallContext(), create_task_if_missing=False)
    try:
        with notifier.watch('t-busy') as changed:
            cancelled = await active.cancel(ServerCallContext())
            assert changed.is_set()
    finally:
        await active.aclose()

    assert store.update_calls == 1
    assert cancelled.status.state == TaskState.TASK_STATE_CANCELED
    assert cancelled.generation == 4
    assert [m.message_id for m in cancelled.history] == ['m-status']
    assert len(stream.published) == 1
    assert isinstance(stream.published[0].event, TaskStatusUpdateEvent)
    assert (
        stream.published[0].event.status.state == TaskState.TASK_STATE_CANCELED
    )
    assert stream.published[0].event.generation == 4
    assert len(push.send_notification.await_args_list) == 1
    assert push.send_notification.await_args_list[0].args[0] == 't-busy'
    assert len(plugin.infos) == 1
    assert plugin.infos[0].from_state == TaskState.TASK_STATE_WORKING
    assert plugin.infos[0].to_state == TaskState.TASK_STATE_CANCELED
    assert plugin.infos[0].task.generation == 4


@pytest.mark.timeout(5)
@pytest.mark.asyncio
async def test_cancel_with_slow_subscriber_returns_and_releases_claim() -> None:
    """A slow subscriber must not block cancel(), turn_ended(), or claim release,
    while reading subscribers still receive every buffered event including CANCELED."""
    working_gate = asyncio.Event()
    never = asyncio.Event()
    claim = _TrackingClaim('t-slow')
    active = _make_active_task(
        _WorkingExecutor(
            't-slow', 'c-slow', working_gate=working_gate, hold=never
        ),
        task_id='t-slow',
        context_id='c-slow',
        claim=claim,
    )
    await active.start(ServerCallContext(), create_task_if_missing=True)
    slow_sub = active.subscribe(request=_request_context('t-slow', 'c-slow'))
    fast_sub = active.subscribe(include_initial_task=True)
    try:
        # Both subscribers read the initial Task; slow_sub then stops reading.
        assert isinstance(
            await asyncio.wait_for(anext(slow_sub), timeout=2.0), Task
        )
        assert isinstance(
            await asyncio.wait_for(anext(fast_sub), timeout=2.0), Task
        )
        working_gate.set()
        working_fast = await asyncio.wait_for(anext(fast_sub), timeout=2.0)
        assert isinstance(working_fast, TaskStatusUpdateEvent)
        assert working_fast.status.state == TaskState.TASK_STATE_WORKING

        cancelled = await asyncio.wait_for(
            active.cancel(ServerCallContext()), timeout=2.0
        )
        assert cancelled.status.state == TaskState.TASK_STATE_CANCELED

        await asyncio.wait_for(claim.turn_ended_event.wait(), timeout=2.0)
        await asyncio.wait_for(claim.released_event.wait(), timeout=2.0)

        fast_remaining = [e async for e in fast_sub]
        assert len(fast_remaining) == 1
        assert isinstance(fast_remaining[0], TaskStatusUpdateEvent)
        assert fast_remaining[0].status.state == TaskState.TASK_STATE_CANCELED

        slow_remaining = [e async for e in slow_sub]
        assert [
            e.status.state
            for e in slow_remaining
            if isinstance(e, TaskStatusUpdateEvent)
        ] == [TaskState.TASK_STATE_WORKING, TaskState.TASK_STATE_CANCELED]
    finally:
        working_gate.set()
        never.set()
        await slow_sub.aclose()
        await fast_sub.aclose()
        await active.aclose()


@pytest.mark.timeout(5)
@pytest.mark.asyncio
async def test_start_then_immediate_cancel_raising_cleans_up_without_leaking() -> (
    None
):
    """If cancel() raises before the producer runs its first step, consumer
    and dispatchers still terminate and release the claim cleanly."""
    store = InMemoryTaskStore()
    await store.save(
        Task(
            id='t-imm-cancel',
            context_id='c-imm-cancel',
            status=TaskStatus(state=TaskState.TASK_STATE_INPUT_REQUIRED),
        ),
        ServerCallContext(),
    )
    cleaned_event = asyncio.Event()
    claim = _TrackingClaim('t-imm-cancel')
    active = _make_active_task(
        _NoopExecutor(cancel_error=UnsupportedOperationError('no')),
        task_id='t-imm-cancel',
        context_id='c-imm-cancel',
        store=store,
        on_cleanup=lambda _t: cleaned_event.set(),
        claim=claim,
    )
    try:
        await active.start(ServerCallContext(), create_task_if_missing=False)
        with pytest.raises(UnsupportedOperationError):
            await active.cancel(ServerCallContext())
        assert active._consumer_task is not None
        assert active._producer_task is not None
        await asyncio.wait_for(active._consumer_task, timeout=2.0)
        await asyncio.wait_for(cleaned_event.wait(), timeout=2.0)
        await asyncio.wait_for(claim.released_event.wait(), timeout=2.0)
        assert active._producer_task.done()
        assert active._event_queue_agent._dispatcher_task.done()
        assert active._event_queue_subscribers._dispatcher_task.done()
    finally:
        await active.aclose()


@pytest.mark.timeout(5)
@pytest.mark.asyncio
async def test_failed_cancel_close_out_keeps_turn_running_for_recovery() -> (
    None
):
    """When cancel close-out cannot persist a terminal state, turn_ended() must
    not be called so recovery can still fail the non-terminal task."""
    working_saved = asyncio.Event()
    never = asyncio.Event()
    store = _FaultyVersionedStore(
        on_save=lambda t: (
            working_saved.set()
            if t.status.state == TaskState.TASK_STATE_WORKING
            else None
        )
    )
    claim = _TrackingClaim('t-unwritten')
    active = _make_active_task(
        _WorkingExecutor('t-unwritten', 'c-unwritten', hold=never),
        task_id='t-unwritten',
        context_id='c-unwritten',
        store=store,
        claim=claim,
    )
    await active.start(ServerCallContext(), create_task_if_missing=True)
    drainer = asyncio.create_task(
        _collect(
            active.subscribe(
                request=_request_context('t-unwritten', 'c-unwritten')
            )
        )
    )
    try:
        await asyncio.wait_for(working_saved.wait(), timeout=2.0)
        store.conflict_save = True
        store.conflict_update = True

        with pytest.raises(InternalError, match='concurrent modifications'):
            await active.cancel(ServerCallContext())

        events = await asyncio.wait_for(drainer, timeout=2.0)
        stored = await store.get('t-unwritten', ServerCallContext())
        assert stored is not None
        assert stored.task.status.state == TaskState.TASK_STATE_WORKING
        assert claim.events == ['turn_started', 'release']
        assert any(
            isinstance(ev, Task | TaskStatusUpdateEvent)
            and ev.status.state == TaskState.TASK_STATE_WORKING
            for ev in events
        )
    finally:
        never.set()
        if not drainer.done():
            drainer.cancel()
            with contextlib.suppress(BaseException):
                await drainer
        await active.aclose()


@pytest.mark.timeout(5)
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('agent_error_kind', 'expected_type', 'expected_match'),
    [
        ('runtime_error', RuntimeError, 'agent boom'),
        (
            'concurrent_error',
            InternalError,
            'executor raised conflict',
        ),
    ],
)
async def test_cancel_does_not_swallow_genuine_producer_failure(
    agent_error_kind: str,
    expected_type: type[Exception],
    expected_match: str,
) -> None:
    """A conflicting non-cancel event ahead of a producer exception during
    cancellation must not discard the producer's failure, nor may a producer
    raising ConcurrentTaskModificationError be hidden by cancellation."""
    error_to_raise: Exception = (
        ConcurrentTaskModificationError('executor raised conflict')
        if agent_error_kind == 'concurrent_error'
        else RuntimeError('agent boom')
    )
    submitted_saved = asyncio.Event()
    working_first_save_entered = asyncio.Event()
    working_second_save_entered = asyncio.Event()
    allow_working_conflict = asyncio.Event()
    emit_working_and_fail = asyncio.Event()
    cancel_entered = asyncio.Event()
    allow_cancel_return = asyncio.Event()
    conflict_working = False
    working_attempts = 0

    async def _before_save(task: Task) -> None:
        nonlocal working_attempts
        if (
            conflict_working
            and task.status.state == TaskState.TASK_STATE_WORKING
        ):
            working_attempts += 1
            working_first_save_entered.set()
            await allow_working_conflict.wait()
            if working_attempts >= 2:
                working_second_save_entered.set()
            raise ConcurrentTaskModificationError(task.id)

    store = _FaultyVersionedStore(
        before_save=_before_save,
        on_save=lambda t: (
            submitted_saved.set()
            if t.status.state == TaskState.TASK_STATE_SUBMITTED
            else None
        ),
    )
    active = _make_active_task(
        _WorkingExecutor(
            't-fail-cancel',
            'c-fail-cancel',
            working_gate=emit_working_and_fail,
            after_working_error=error_to_raise,
            cancel_entered=cancel_entered,
            cancel_gate=allow_cancel_return,
        ),
        task_id='t-fail-cancel',
        context_id='c-fail-cancel',
        store=store,
    )
    await active.start(ServerCallContext(), create_task_if_missing=True)
    drainer = asyncio.create_task(
        _collect(
            active.subscribe(
                request=_request_context('t-fail-cancel', 'c-fail-cancel')
            )
        )
    )
    cancel_task: asyncio.Task[Task] | None = None
    try:
        await asyncio.wait_for(submitted_saved.wait(), timeout=2.0)
        conflict_working = True
        emit_working_and_fail.set()
        await asyncio.wait_for(working_first_save_entered.wait(), timeout=2.0)

        cancel_task = asyncio.create_task(active.cancel(ServerCallContext()))
        await asyncio.wait_for(cancel_entered.wait(), timeout=2.0)
        allow_working_conflict.set()
        await asyncio.wait_for(working_second_save_entered.wait(), timeout=2.0)
        allow_cancel_return.set()

        with pytest.raises(expected_type, match=expected_match):
            await asyncio.wait_for(drainer, timeout=2.0)

        cancel_res = await asyncio.wait_for(cancel_task, timeout=2.0)
        assert cancel_res.status.state == TaskState.TASK_STATE_FAILED
    finally:
        emit_working_and_fail.set()
        allow_working_conflict.set()
        allow_cancel_return.set()
        if cancel_task is not None and not cancel_task.done():
            cancel_task.cancel()
            with contextlib.suppress(BaseException):
                await cancel_task
        if not drainer.done():
            drainer.cancel()
            with contextlib.suppress(BaseException):
                await drainer
        await active.aclose()


@pytest.mark.timeout(5)
@pytest.mark.asyncio
@pytest.mark.parametrize('state', ['idle', 'busy', 'finished'])
async def test_lock_ending_use_cancel_while_waiting_releases_idle_task_and_claim(
    state: str,
) -> None:
    """Cancelling a caller waiting on `_lock.acquire()` inside
    `_lock_ending_use(in_use=True)` releases an idle or already-finished task
    and its claim, while preserving a task with another live subscriber."""
    store = InMemoryTaskStore()
    tid = f'task-lock-cancel-{state}'
    await store.save(
        Task(
            id=tid,
            context_id='ctx-1',
            status=TaskStatus(state=TaskState.TASK_STATE_INPUT_REQUIRED),
        ),
        ServerCallContext(),
    )
    claim = _TrackingClaim(tid)
    registry = ActiveTaskRegistry(
        agent_executor=_NoopExecutor(),
        task_store=store,
    )
    try:
        active = await registry.get_or_create(
            tid, call_context=ServerCallContext(), claim=claim, in_use=True
        )
        if state == 'busy':
            real_sub = active.subscribe(include_initial_task=True, in_use=True)
            initial = await asyncio.wait_for(anext(real_sub), timeout=2.0)
            assert isinstance(initial, Task)
            assert active.try_use()
            await _cancel_waiting_subscriber(active)
            if active._background_cleanups:
                await asyncio.gather(*list(active._background_cleanups))
            assert active._pending_users == 0
            assert not active.is_finished
            assert claim.released == 0

            await real_sub.aclose()
            await asyncio.wait_for(claim.released_event.wait(), timeout=2.0)
            assert active.is_finished
            assert claim.released == 1
            return

        if state == 'finished':
            # Finish while pending_users=1 so consumer cleanup defers.
            active._is_finished.set()
            active._request_queue.shutdown(immediate=True)
            assert active._consumer_task is not None
            await asyncio.wait_for(active._consumer_task, timeout=2.0)
            assert claim.released == 0
            assert await registry.get(tid) is active

        await _cancel_waiting_subscriber(active)
        await asyncio.wait_for(claim.released_event.wait(), timeout=2.0)
        await asyncio.wait_for(active._is_finished.wait(), timeout=2.0)
        if registry._cleanup_tasks:
            await asyncio.wait_for(
                asyncio.gather(*list(registry._cleanup_tasks)), timeout=2.0
            )
        assert active._pending_users == 0
        assert active.is_finished
        assert await registry.get(tid) is None
        assert claim.released == 1
    finally:
        await registry.aclose()


@pytest.mark.timeout(5)
@pytest.mark.asyncio
async def test_cancel_locking_close_out_returns_task_completed_meanwhile() -> (
    None
):
    """The cancel close-out returns a task another writer completed meanwhile,
    also when it falls back to the store's locking update()."""
    initial = Task(
        id='t-done',
        context_id='c-done',
        status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
    )

    def _complete(task: Task) -> None:
        task.status.state = TaskState.TASK_STATE_COMPLETED

    store = _FaultyVersionedStore(
        initial, conflict_save=True, before_update=_complete
    )
    active = _make_active_task(
        task_id='t-done', context_id='c-done', store=store
    )
    try:
        async with active._write_lock:
            result = await active._close_out_cancelled()
    finally:
        await active.aclose()

    assert store.update_calls == 1
    assert result.status.state == TaskState.TASK_STATE_COMPLETED
    stored = await store.get('t-done', ServerCallContext())
    assert stored is not None
    assert stored.version == TaskVersion(2)


@pytest.mark.timeout(5)
@pytest.mark.asyncio
async def test_claim_lost_immediately_after_start_unblocks_consumer() -> None:
    """Losing the claim right after start() before the producer steps still
    closes the agent queue, unblocks the consumer, and releases the claim."""
    claim = _TrackingClaim('t-claim-lost-before-producer')
    cleaned_up = asyncio.Event()
    active = _make_active_task(
        task_id='t-claim-lost-before-producer',
        context_id='c-claim-lost-before-producer',
        on_cleanup=lambda _t: cleaned_up.set(),
        claim=claim,
    )
    try:
        await active.start(ServerCallContext(), create_task_if_missing=True)
        assert active._producer_task is not None
        assert active._consumer_task is not None
        assert active._producer_started is False

        # Claim loss arrives before _producer_task runs its first step.
        claim.lose()

        await asyncio.wait_for(
            asyncio.shield(active._consumer_task), timeout=1.0
        )
        assert active._consumer_done is True
        assert active._producer_task.done()
        assert active._event_queue_agent.is_closed()
        assert claim.released_event.is_set()
        assert cleaned_up.is_set()
    finally:
        await active.aclose()


class _InvalidFirstEventThenWorkExecutor(AgentExecutor):
    """Enqueues a status update before any Task, then keeps working."""

    def __init__(self) -> None:
        self.release = asyncio.Event()
        self.finished = asyncio.Event()
        self.cancelled = asyncio.Event()

    async def execute(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        await event_queue.enqueue_event(
            TaskStatusUpdateEvent(
                task_id=context.task_id or 't',
                context_id=context.context_id or 'c',
                status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
            )
        )
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            self.cancelled.set()
            raise
        self.finished.set()

    async def cancel(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        pass


@pytest.mark.asyncio
@pytest.mark.parametrize('live_input', [False, True])
async def test_consumer_failure_cancels_the_executor_only_with_live_input(
    live_input: bool,
) -> None:
    from a2a.server.request_handlers.default_request_handler_v2 import (
        DefaultRequestHandlerV2,
    )
    from a2a.server.tasks import InMemoryTaskStore
    from a2a.types.a2a_pb2 import (
        AgentCard,
        Part,
        Role,
        SendMessageRequest,
    )
    from a2a.utils.errors import InvalidAgentResponseError

    executor = _InvalidFirstEventThenWorkExecutor()
    # Once the subscriber queue is closed, the failed consumer decides
    # whether to cancel the executor and then waits for it.
    consumer_closed = asyncio.Event()
    close_subscriber_queue = ActiveTask._close_subscriber_queue

    async def close_and_signal(self: ActiveTask) -> None:
        await close_subscriber_queue(self)
        consumer_closed.set()

    handler = DefaultRequestHandlerV2(
        agent_executor=executor,
        task_store=InMemoryTaskStore(),
        agent_card=AgentCard(name='t', description='t', version='1.0'),
        live_input=live_input,
    )
    try:
        with patch.object(
            ActiveTask, '_close_subscriber_queue', close_and_signal
        ):
            with pytest.raises(InvalidAgentResponseError):
                await asyncio.wait_for(
                    handler.on_message_send(
                        SendMessageRequest(
                            message=Message(
                                message_id='m-1',
                                role=Role.ROLE_USER,
                                parts=[Part(text='hi')],
                            )
                        ),
                        ServerCallContext(),
                    ),
                    timeout=10,
                )
            await asyncio.wait_for(consumer_closed.wait(), timeout=10)
        if live_input:
            await asyncio.wait_for(executor.cancelled.wait(), timeout=10)
        else:
            executor.release.set()
            await asyncio.wait_for(executor.finished.wait(), timeout=10)
    finally:
        executor.release.set()
        await handler.aclose()

    assert executor.cancelled.is_set() is live_input
    assert executor.finished.is_set() is not live_input


class _GatedTurnsExecutor(AgentExecutor):
    """Creates the task, holds the first turn, then asks for input."""

    def __init__(self) -> None:
        self.holding = asyncio.Event()
        self.release = asyncio.Event()

    async def execute(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        if context.current_task is None:
            await event_queue.enqueue_event(
                Task(
                    id='t-turns',
                    context_id='c-turns',
                    status=TaskStatus(state=TaskState.TASK_STATE_SUBMITTED),
                )
            )
            self.holding.set()
            await self.release.wait()
        await event_queue.enqueue_event(
            TaskStatusUpdateEvent(
                task_id='t-turns',
                context_id='c-turns',
                status=TaskStatus(state=TaskState.TASK_STATE_INPUT_REQUIRED),
            )
        )

    async def cancel(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        pass


@pytest.mark.asyncio
async def test_turn_running_is_kept_for_a_queued_turn() -> None:
    claim = _TrackingClaim('t-turns')
    executor = _GatedTurnsExecutor()
    active = _make_active_task(
        executor, task_id='t-turns', context_id='c-turns', claim=claim
    )
    await active.start(ServerCallContext(), create_task_if_missing=True)
    try:
        first_stream = await active.attach(
            request=_request_context('t-turns', 'c-turns')
        )
        first = asyncio.create_task(_collect(first_stream))
        await asyncio.wait_for(executor.holding.wait(), timeout=10)
        second_stream = await active.attach(
            request=_request_context('t-turns', 'c-turns')
        )
        second = asyncio.create_task(_collect(second_stream))
        executor.release.set()
        await asyncio.wait_for(asyncio.gather(first, second), timeout=10)
    finally:
        executor.release.set()
        await active.aclose()

    assert [e for e in claim.events if e != 'release'] == [
        'turn_started',
        'turn_started',
        'turn_ended',
    ]


@pytest.mark.asyncio
async def test_finish_from_remote_ends_a_live_stream_with_a_status_event() -> (
    None
):
    executor = _GatedTurnsExecutor()
    active = _make_active_task(
        executor, task_id='t-turns', context_id='c-turns', live_input=True
    )
    await active.start(ServerCallContext(), create_task_if_missing=True)
    first_turn = asyncio.create_task(
        _collect(
            active.subscribe(request=_request_context('t-turns', 'c-turns'))
        )
    )
    try:
        await asyncio.wait_for(executor.holding.wait(), timeout=10)
        live = active.follow()
        assert isinstance(await anext(live), Task)
        live_events = asyncio.create_task(_collect(live))
        ordinary = active.subscribe(include_initial_task=True)
        assert isinstance(await anext(ordinary), Task)
        ordinary_events = asyncio.create_task(_collect(ordinary))

        stored = await asyncio.wait_for(active.get_task(), timeout=10)
        canceled = Task()
        canceled.CopyFrom(stored)
        canceled.status.state = TaskState.TASK_STATE_CANCELED
        canceled.generation = stored.generation + 1
        await active.finish_from_remote(canceled, canceled)

        live_result = await asyncio.wait_for(live_events, timeout=10)
        ordinary_result = await asyncio.wait_for(ordinary_events, timeout=10)
    finally:
        executor.release.set()
        await asyncio.gather(first_turn, return_exceptions=True)
        await active.aclose()

    assert len(live_result) == 1
    assert isinstance(live_result[0], TaskStatusUpdateEvent)
    assert live_result[0].status.state == TaskState.TASK_STATE_CANCELED
    assert isinstance(ordinary_result[-1], Task)
    assert ordinary_result[-1].status.state == TaskState.TASK_STATE_CANCELED


@pytest.mark.timeout(10)
@pytest.mark.asyncio
async def test_attach_queue_behind_turn_rechecks_after_tap_for_live_turn() -> (
    None
):
    """A live turn queued while _attach awaits tap() still causes a
    returnImmediately follow-up to take the queue-behind path and release its
    tap and reference."""
    from a2a.server.agent_execution.active_task import QueuedBehindTurnError
    from a2a.server.tasks.inmemory_task_store import InMemoryTaskStore

    store = InMemoryTaskStore()
    active = ActiveTask(
        agent_executor=Mock(),
        task_id='t-live-race',
        task_manager=TaskManager(
            task_id='t-live-race',
            context_id='c-live-race',
            task_store=store,
            initial_message=None,
            context=ServerCallContext(),
        ),
        live_input=True,
    )
    try:
        assert not active.has_active_turn
        assert active._reference_count == 0

        entering_tap = asyncio.Event()
        allow_tap = asyncio.Event()
        real_tap = active._event_queue_subscribers.tap

        async def _gated_tap(*args, **kwargs):  # noqa: ANN002, ANN003
            entering_tap.set()
            await allow_tap.wait()
            return await real_tap(*args, **kwargs)

        active._event_queue_subscribers.tap = _gated_tap  # type: ignore[method-assign]
        request = RequestContext(
            call_context=ServerCallContext(),
            task_id='t-live-race',
            context_id='c-live-race',
        )
        attaching = asyncio.create_task(
            active.attach(request=request, queue_behind_turn=True)
        )
        await asyncio.wait_for(entering_tap.wait(), timeout=5)
        assert active._reference_count == 1

        # A live-input turn slips into _request_queue while _attach awaits tap().
        assert active._enqueue_live_turn() is True
        allow_tap.set()

        with pytest.raises(QueuedBehindTurnError):
            stream = await asyncio.wait_for(attaching, timeout=5)
            await stream.aclose()

        assert active._reference_count == 0
        assert len(active._event_queue_subscribers._sinks) == 0
        assert active._unfinished_turns == 2
        assert active._request_queue.qsize() == 2
    finally:
        allow_tap.set()
        await active.aclose()
