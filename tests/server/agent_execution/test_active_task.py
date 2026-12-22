import asyncio
import contextlib
import logging

from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from typing import Any, Literal
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest
import pytest_asyncio

from a2a.helpers.proto_helpers import new_task_from_user_message
from a2a.plugins.base import TaskObserverPlugin
from a2a.plugins.manager import PluginManager, SequentialPluginManager
from a2a.plugins.types import TaskEventInfo
from a2a.server._stream_errors import StreamErrorCode
from a2a.server.agent_execution._live_inbox import (
    _MAX_UNREAD_INPUTS,
    InputRejectedError,
    QueuedInput,
)
from a2a.server.agent_execution.active_task import (
    ActiveTask,
    EventConsumer,
    _ClientMessage,
    _InputTaken,
    _TurnEventQueue,
    _canceled_event,
    _is_duplicate_live_message,
    _server_status,
)
from a2a.server.agent_execution.active_task_registry import ActiveTaskRegistry
from a2a.server.agent_execution.agent_executor import AgentExecutor
from a2a.server.agent_execution.context import RequestContext
from a2a.server.agent_execution.inputs import ClientInput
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
from a2a.server.tasks import TaskUpdater
from a2a.server.tasks.inmemory_task_store import InMemoryTaskStore
from a2a.server.tasks.push_notification_sender import PushNotificationSender
from a2a.server.tasks.task_change_notifier import TaskChangeNotifier
from a2a.server.tasks.task_manager import TaskManager
from a2a.server.tasks.task_store import TaskStore
from a2a.types.a2a_pb2 import (
    Artifact,
    CancelTaskRequest,
    ListTasksRequest,
    ListTasksResponse,
    Message,
    Part,
    Role,
    SendMessageRequest,
    StreamError,
    Task,
    TaskArtifactUpdateEvent,
    TaskMessageUpdateEvent,
    TaskState,
    TaskStatus,
    TaskStatusUpdateEvent,
)
from a2a.utils._async_queue_compat import QueueShutDown, create_async_queue
from a2a.utils.errors import (
    InternalError,
    InvalidAgentResponseError,
    TaskNotFoundError,
    UnsupportedOperationError,
)
from google.protobuf.json_format import MessageToDict
from google.protobuf.timestamp_pb2 import Timestamp
from tests.server._faulty_store import FaultInjectingVersionedStore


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
            e
            async for e in active_task.subscribe(
                request=request_context, context=ServerCallContext()
            )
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
            e
            async for e in active_task.subscribe(
                request=request_context, context=ServerCallContext()
            )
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
                async for _ in active_task.subscribe(
                    context=ServerCallContext()
                ):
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

        async for _ in active_task.subscribe(
            request=request_context, context=ServerCallContext()
        ):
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
                async for _ in active_task.subscribe(
                    context=ServerCallContext()
                ):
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

        subscriber = active_task.subscribe(context=ServerCallContext())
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

        async for _ in active_task.subscribe(
            request=request_context, context=ServerCallContext()
        ):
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

        it = active_task.subscribe(context=ServerCallContext())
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

            async for _ in active_task.subscribe(context=ServerCallContext()):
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

        events = [
            event
            async for event in active_task.subscribe(
                context=ServerCallContext()
            )
        ]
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
            e
            async for e in active_task.subscribe(
                request=request_context, context=ServerCallContext()
            )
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

        it = active_task.subscribe(context=ServerCallContext())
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
            async for _ in active_task.subscribe(context=ServerCallContext()):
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
            e
            async for e in active_task.subscribe(
                request=request_context, context=ServerCallContext()
            )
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
            async for _ in active_task.subscribe(context=ServerCallContext()):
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
            async for _ in active_task.subscribe(context=ServerCallContext()):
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
            async for _ in active_task.subscribe(context=ServerCallContext()):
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
            async for _ in active_task.subscribe(context=ServerCallContext()):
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
        subscription = active_task.subscribe(
            request=request_context, context=ServerCallContext()
        )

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
            await anext(active_task.subscribe(context=ServerCallContext()))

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

    events = [
        e
        async for e in active_task.subscribe(
            include_initial_task=True, context=ServerCallContext()
        )
    ]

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
    events = [
        e
        async for e in active_task.subscribe(
            request=request_context, context=ServerCallContext()
        )
    ]

    # Should complete without error, and yield no events (just _RequestCompleted which is hidden)
    assert len(events) == 0

    await active_task.cancel(request_context)


@pytest.mark.timeout(5)
@pytest.mark.asyncio
async def test_subscribe_skips_message_update_covered_by_the_snapshot():
    """A message update already in the snapshot is not sent again."""
    task_manager = Mock()
    task_manager.get_task = AsyncMock(
        return_value=Task(
            id='test-task-id',
            status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
            generation=3,
        )
    )
    active_task = ActiveTask(
        agent_executor=Mock(),
        task_id='test-task-id',
        task_manager=task_manager,
        push_sender=Mock(),
    )
    active_task._task_created.set()

    def update(message_id: str, generation: int) -> TaskMessageUpdateEvent:
        return TaskMessageUpdateEvent(
            task_id='test-task-id',
            message=Message(message_id=message_id),
            generation=generation,
        )

    events = active_task.subscribe(
        include_initial_task=True,
        context=ServerCallContext(protocol_version='1.1'),
    )
    try:
        assert isinstance(await anext(events), Task)
        for event in (update('covered', 3), update('later', 4)):
            await active_task._event_queue_subscribers.enqueue_event(
                (event, None)  # type: ignore[arg-type]
            )
        following = await asyncio.wait_for(anext(events), timeout=2)
    finally:
        await events.aclose()

    assert isinstance(following, TaskMessageUpdateEvent)
    assert following.message.message_id == 'later'


@pytest.mark.timeout(5)
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('mode', 'req_ver', 'ctx_ver', 'sees_update'),
    [
        ('passive', None, None, False),
        ('passive', None, '1.0', False),
        ('passive', None, '1.1', True),
        ('request', '1.0', None, False),
        ('request', '1.1', None, True),
        ('request', '1.1', '1.0', False),
        ('request', '1.0', '1.1', True),
    ],
)
async def test_attach_with_and_without_context_for_message_updates(
    mode: str,
    req_ver: str | None,
    ctx_ver: str | None,
    sees_update: bool,
) -> None:
    """`attach` gates message updates by explicit `context`, falling back to
    `request.call_context` for request streams and withholding on passive ones.
    """
    ctx_kwargs: dict[str, Any] = (
        {}
        if ctx_ver is None
        else {'context': ServerCallContext(protocol_version=ctx_ver)}
    )
    task_manager = Mock()
    task_manager.get_task = AsyncMock(
        return_value=Task(
            id='test-task-id',
            status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
            generation=3 if mode == 'passive' else 0,
        )
    )
    task_manager.save_task_event = AsyncMock()
    task_manager.process = AsyncMock(side_effect=lambda x: x)

    async def _emit(_req: RequestContext, queue: EventQueue) -> None:
        await queue.enqueue_event(
            TaskMessageUpdateEvent(
                task_id='test-task-id',
                message=Message(message_id='msg-1'),
            )
        )

    agent_executor = Mock(
        execute=AsyncMock(side_effect=_emit), cancel=AsyncMock()
    )
    active_task = ActiveTask(
        agent_executor=agent_executor,
        task_id='test-task-id',
        task_manager=task_manager,
        push_sender=AsyncMock(),
    )

    if mode == 'passive':
        active_task._task_created.set()
        events = await active_task.attach(
            include_initial_task=True, **ctx_kwargs
        )
        try:
            assert isinstance(await anext(events), Task)
            for event in (
                TaskMessageUpdateEvent(
                    task_id='test-task-id',
                    message=Message(message_id='msg-1'),
                    generation=4,
                ),
                TaskStatusUpdateEvent(
                    task_id='test-task-id',
                    status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
                    generation=5,
                ),
            ):
                await active_task._event_queue_subscribers.enqueue_event(
                    (event, None)  # type: ignore[arg-type]
                )
            nxt = await asyncio.wait_for(anext(events), timeout=2)
        finally:
            await events.aclose()
        expected_type: type[object] = (
            TaskMessageUpdateEvent if sees_update else TaskStatusUpdateEvent
        )
        assert isinstance(nxt, expected_type)
        return

    assert req_ver is not None
    request_context = Mock(spec=RequestContext)
    request_context.call_context = ServerCallContext(protocol_version=req_ver)
    await active_task.start(
        call_context=ServerCallContext(), create_task_if_missing=True
    )
    stream = await active_task.attach(request=request_context, **ctx_kwargs)
    collected = [event async for event in stream]
    await active_task.cancel(request_context)
    expected = [TaskMessageUpdateEvent] if sees_update else []
    assert [type(e) for e in collected] == expected


@pytest.mark.timeout(5)
@pytest.mark.asyncio
@pytest.mark.parametrize('method', ['subscribe', 'attach'])
@pytest.mark.parametrize(
    ('make_call_context', 'sees_update'),
    [
        pytest.param(ServerCallContext, False, id='undeclared'),
        pytest.param(
            lambda: ServerCallContext(protocol_version='1.0'), False, id='1.0'
        ),
        pytest.param(
            lambda: ServerCallContext(protocol_version='1.1'), True, id='1.1'
        ),
    ],
)
async def test_subscribe_without_context_uses_the_request_call_context(
    method: str, make_call_context, sees_update: bool
):
    """Without `context`, the version `request`'s call context declared decides."""
    agent_executor = Mock()
    task_manager = Mock()
    request_context = Mock(spec=RequestContext)
    request_context.call_context = make_call_context()

    active_task = ActiveTask(
        agent_executor=agent_executor,
        task_id='test-task-id',
        task_manager=task_manager,
        push_sender=Mock(),
    )

    async def execute_mock(req, q):
        # Through the agent's queue, so it arrives inside the request's turn.
        await q.enqueue_event(
            TaskMessageUpdateEvent(
                task_id='test-task-id', message=Message(message_id='m')
            )
        )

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

    if method == 'subscribe':
        stream = active_task.subscribe(request=request_context)
    else:
        stream = await active_task.attach(request=request_context)
    events = [event async for event in stream]

    expected = [TaskMessageUpdateEvent] if sees_update else []
    assert [type(event) for event in events] == expected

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

    subscriber = active_task.subscribe(
        include_initial_task=True, context=ServerCallContext()
    )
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
    ('lookup_outcome', 'expected_error'),
    [
        (
            Task(
                id='test-task-id',
                status=TaskStatus(state=TaskState.TASK_STATE_COMPLETED),
            ),
            UnsupportedOperationError,
        ),
        (None, TaskNotFoundError),
        (asyncio.CancelledError(), asyncio.CancelledError),
    ],
)
async def test_active_task_start_setup_failure_closes_event_queues(
    lookup_outcome: Task | asyncio.CancelledError | None,
    expected_error: type[BaseException],
) -> None:
    """A failed start() closes both event queues.

    Each EventQueueSource starts its dispatcher task when it is created, so
    without this the dispatchers stay pending until garbage collection and
    surface as ``Task was destroyed but it is pending!``.
    """
    task_manager = Mock()
    task_manager.get_task = AsyncMock(side_effect=[lookup_outcome])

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

    assert active_task.is_finished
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
            request=_request_context('t-inp', 'c-inp'),
            context=ServerCallContext(),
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
            request=_request_context('t-fence', 'c-fence'),
            context=ServerCallContext(),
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
    # The cancel is a timeline write like any other.
    assert result.updated_at == result.status.timestamp
    assert result.timeline[-1].status.state == TaskState.TASK_STATE_CANCELED
    assert result.timeline[-1].generation == result.generation
    assert result.timeline[-1].timestamp == result.updated_at
    await active.aclose()


def test_terminal_status_event_carries_the_last_write_time() -> None:
    from a2a.server.agent_execution.active_task import _terminal_status_event
    from google.protobuf.timestamp_pb2 import Timestamp

    task = Task(
        id='t-1',
        context_id='c-1',
        status=TaskStatus(
            state=TaskState.TASK_STATE_COMPLETED,
            timestamp=Timestamp(seconds=100),
        ),
        generation=4,
        updated_at=Timestamp(seconds=200),
    )
    assert _terminal_status_event(task).timestamp == Timestamp(seconds=200)

    task.ClearField('updated_at')
    assert _terminal_status_event(task).timestamp == Timestamp(seconds=100)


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
    future = Timestamp(seconds=2_000_000_000)
    initial = Task(
        id='t-busy',
        context_id='c-busy',
        generation=3,
        updated_at=future,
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
    event = stream.published[0].event
    assert isinstance(event, TaskStatusUpdateEvent)
    assert event.status.state == TaskState.TASK_STATE_CANCELED
    assert event.generation == 4
    assert event.HasField('timestamp')
    assert event.status.timestamp == event.timestamp == future
    assert cancelled.status.timestamp == cancelled.updated_at == future
    entry = cancelled.timeline[-1]
    assert entry.generation == 4
    assert entry.timestamp == future
    assert entry.status.state == TaskState.TASK_STATE_CANCELED
    stored = await store.get('t-busy', ServerCallContext())
    assert stored is not None
    assert stored.task == cancelled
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


@pytest.mark.asyncio
@pytest.mark.parametrize('live_input', [False, True])
async def test_consumer_failure_cancels_the_executor_only_with_live_input(
    live_input: bool,
) -> None:
    release = asyncio.Event()
    finished = asyncio.Event()
    cancelled = asyncio.Event()

    async def _run(
        context: RequestContext, event_queue: BaseEventQueue
    ) -> None:
        await event_queue.enqueue_event(
            TaskStatusUpdateEvent(
                task_id=context.task_id or 't-cf',
                context_id=context.context_id or 'c-cf',
                status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
            )
        )
        try:
            await release.wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise
        finished.set()

    claim = _TrackingClaim('t-cf')
    active = _make_active_task(
        _FuncExecutor(_run),
        task_id='t-cf',
        context_id='c-cf',
        claim=claim,
        live_input=live_input,
    )
    await active.start(ServerCallContext(), create_task_if_missing=True)
    try:
        with pytest.raises(InvalidAgentResponseError):
            await asyncio.wait_for(
                _collect(
                    active.subscribe(request=_request_context('t-cf', 'c-cf'))
                ),
                timeout=10,
            )
        # Consumer ends the turn right before deciding whether to cancel the
        # still-running producer and awaiting it.
        await asyncio.wait_for(claim.turn_ended_event.wait(), timeout=10)
        if live_input:
            await asyncio.wait_for(cancelled.wait(), timeout=10)
        else:
            release.set()
            await asyncio.wait_for(finished.wait(), timeout=10)
    finally:
        release.set()
        await active.aclose()

    assert cancelled.is_set() is live_input
    assert finished.is_set() is not live_input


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


@pytest.mark.timeout(10)
@pytest.mark.asyncio
async def test_finish_from_remote_ends_a_live_stream_with_a_status_event() -> (
    None
):
    """Remote finish delivers a status event to follow and 1.1 open streams,
    and the terminal Task to an ordinary subscribe stream."""
    executor = _GatedTurnsExecutor()
    executor.release.set()
    active = _make_active_task(
        executor, task_id='t-turns', context_id='c-turns', live_input=True
    )
    await active.start(ServerCallContext(), create_task_if_missing=True)
    context_1_1 = ServerCallContext(protocol_version='1.1')
    turn_ended = asyncio.Event()
    try:
        followed = await active.attach(
            request=RequestContext(
                call_context=context_1_1,
                task_id='t-turns',
                context_id='c-turns',
            ),
            context=context_1_1,
            follow_task=True,
            on_turn_end=lambda _v: turn_ended.set(),
        )
        assert isinstance(await anext(followed), Task)
        interrupted = await anext(followed)
        assert isinstance(interrupted, TaskStatusUpdateEvent)
        assert interrupted.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
        followed_events = asyncio.create_task(_collect(followed))
        await asyncio.wait_for(turn_ended.wait(), timeout=10)

        live = active.follow()
        assert isinstance(await anext(live), Task)
        live_events = asyncio.create_task(_collect(live))
        ordinary = active.subscribe(
            include_initial_task=True, context=ServerCallContext()
        )
        assert isinstance(await anext(ordinary), Task)
        ordinary_events = asyncio.create_task(_collect(ordinary))

        stored = await asyncio.wait_for(active.get_task(), timeout=10)
        canceled = Task()
        canceled.CopyFrom(stored)
        canceled.status.state = TaskState.TASK_STATE_CANCELED
        canceled.generation = stored.generation + 1
        await active.finish_from_remote(canceled, canceled)

        followed_result = await asyncio.wait_for(followed_events, timeout=10)
        live_result = await asyncio.wait_for(live_events, timeout=10)
        ordinary_result = await asyncio.wait_for(ordinary_events, timeout=10)
    finally:
        await active.aclose()

    for result in (live_result, followed_result):
        assert len(result) == 1
        assert isinstance(result[0], TaskStatusUpdateEvent)
        assert result[0].status.state == TaskState.TASK_STATE_CANCELED
    assert isinstance(ordinary_result[-1], Task)
    assert ordinary_result[-1].status.state == TaskState.TASK_STATE_CANCELED


@pytest.mark.timeout(10)
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('context', 'open_stream'),
    [
        pytest.param(ServerCallContext(), False, id='undeclared'),
        pytest.param(
            ServerCallContext(protocol_version='1.0'), False, id='1.0'
        ),
        pytest.param(ServerCallContext(protocol_version='1.1'), True, id='1.1'),
    ],
)
async def test_follow_task_opens_an_evictable_stream_only_for_1_1(
    context: ServerCallContext, open_stream: bool
) -> None:
    """`follow_task` keeps a declared 1.1 caller's stream open past the turn,
    on a sink that is evicted rather than blocking dispatch; for any other
    caller the stream is turn-scoped, as without `follow_task`."""
    executor = _GatedTurnsExecutor()
    executor.release.set()
    active = _make_active_task(
        executor, task_id='t-turns', context_id='c-turns'
    )
    await active.start(ServerCallContext(), create_task_if_missing=True)
    turn_ended = asyncio.Event()
    try:
        stream = await active.attach(
            request=RequestContext(
                call_context=context, task_id='t-turns', context_id='c-turns'
            ),
            context=context,
            follow_task=True,
            on_turn_end=lambda _v: turn_ended.set(),
        )
        [sink] = active._event_queue_subscribers._sinks
        assert sink._evict_on_full is open_stream
        events: list[object] = []
        got_post_turn = asyncio.Event()

        async def _read() -> None:
            async for event in stream:
                events.append(event)
                if len(events) == 3:
                    got_post_turn.set()

        reader = asyncio.create_task(_read())
        if not open_stream:
            await asyncio.wait_for(reader, timeout=5)
            assert [type(e) for e in events] == [Task, TaskStatusUpdateEvent]
        else:
            await asyncio.wait_for(turn_ended.wait(), timeout=5)
            assert [type(e) for e in events] == [Task, TaskStatusUpdateEvent]
            assert not reader.done()
            assert sink in active._event_queue_subscribers._sinks
            second = await active.attach(
                request=_request_context('t-turns', 'c-turns'),
                context=ServerCallContext(),
            )
            await asyncio.wait_for(_collect(second), timeout=5)
            await asyncio.wait_for(got_post_turn.wait(), timeout=5)
            assert not reader.done()
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)
    finally:
        await active.aclose()


def test_terminal_status_event_carries_timestamp() -> None:
    """The synthesized terminal event has the time of the task's last write."""
    from a2a.server.agent_execution.active_task import _terminal_status_event
    from google.protobuf.timestamp_pb2 import Timestamp

    status_time = Timestamp(seconds=1_000)
    updated = Timestamp(seconds=2_000)
    task = Task(
        id='t-term',
        context_id='c-term',
        status=TaskStatus(
            state=TaskState.TASK_STATE_CANCELED, timestamp=status_time
        ),
        generation=3,
    )
    assert _terminal_status_event(task).timestamp == status_time

    task.updated_at.CopyFrom(updated)
    event = _terminal_status_event(task)
    assert event.timestamp == updated
    assert event.status.timestamp == updated
    assert task.status.timestamp == status_time
    assert event.generation == 3

    task.status.ClearField('timestamp')
    event = _terminal_status_event(task)
    assert event.timestamp == updated
    assert event.status.timestamp == updated
    assert not task.status.HasField('timestamp')

    task.ClearField('updated_at')
    assert not _terminal_status_event(task).HasField('timestamp')


async def _future_task_manager(
    *, record_timeline: bool = True
) -> tuple[TaskManager, object]:
    store = InMemoryTaskStore()
    await store.save(
        Task(
            id='t-srv',
            context_id='c-srv',
            status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
            generation=2,
            updated_at=Timestamp(seconds=2_000_000_000),
        ),
        ServerCallContext(),
    )
    tm = TaskManager(
        task_id='t-srv',
        context_id='c-srv',
        task_store=store,
        initial_message=None,
        context=ServerCallContext(),
        record_timeline=record_timeline,
    )
    return tm, store


def _assert_one_write_time(task: Task, event: TaskStatusUpdateEvent) -> None:
    future = Timestamp(seconds=2_000_000_000)
    assert event.status.timestamp == event.timestamp == future
    assert task.status.timestamp == task.updated_at == event.timestamp
    assert task.timeline[-1].timestamp == event.timestamp
    assert task.timeline[-1].status.timestamp == event.timestamp


@pytest.mark.timeout(5)
@pytest.mark.asyncio
@pytest.mark.parametrize(
    'path', ['cancel_unlocked', 'cancel_consumer', 'failed']
)
async def test_server_cancel_status_uses_the_write_time(path: str) -> None:
    """A server-written CANCELED or FAILED status carries the write time."""
    tm, _ = await _future_task_manager()
    active = ActiveTask(agent_executor=Mock(), task_id='t-srv', task_manager=tm)
    if path == 'cancel_unlocked':
        result = await active._write_canceled_unlocked()
        assert result is not None
        task, event = result
        assert event is not None
        expected_state = TaskState.TASK_STATE_CANCELED
    elif path == 'cancel_consumer':
        # The event the cancel path enqueues; the consumer saves it.
        current = await tm.get_task()
        assert current is not None
        event = _canceled_event(current, tm)
        assert not event.status.HasField('timestamp')
        saved = await tm.save_task_event(event)
        assert saved is not None
        task = saved
        expected_state = TaskState.TASK_STATE_CANCELED
    else:
        saved, failed_event = await EventConsumer(active)._write_failed_status()
        assert isinstance(failed_event, TaskStatusUpdateEvent)
        assert saved is not None
        task, event = saved, failed_event
        expected_state = TaskState.TASK_STATE_FAILED
    assert task.status.state == expected_state
    _assert_one_write_time(task, event)


@pytest.mark.timeout(5)
@pytest.mark.asyncio
async def test_server_failed_new_task_status_uses_the_creation_time() -> None:
    """A FAILED task created by the failure path has one creation time."""
    from a2a.server.tasks.inmemory_task_store import InMemoryTaskStore

    tm = TaskManager(
        task_id='t-new',
        context_id='c-new',
        task_store=InMemoryTaskStore(),
        initial_message=None,
        context=ServerCallContext(),
    )
    active = ActiveTask(agent_executor=Mock(), task_id='t-new', task_manager=tm)
    consumer = EventConsumer(active)
    consumer.producer_failed = True
    task, event = await consumer._write_failed_status()

    assert isinstance(event, Task)
    assert task is event
    assert task.status.state == TaskState.TASK_STATE_FAILED
    assert task.status.HasField('timestamp')
    assert task.status.timestamp == task.updated_at == task.created_at


@pytest.mark.timeout(5)
@pytest.mark.asyncio
async def test_server_statuses_keep_a_timestamp_without_timelines() -> None:
    """Without timeline recording (or on mock managers) server statuses set timestamp."""
    tm, _ = await _future_task_manager(record_timeline=False)
    current = await tm.get_task()
    assert current is not None
    assert _canceled_event(current, tm).status.HasField('timestamp')
    active = ActiveTask(agent_executor=Mock(), task_id='t-srv', task_manager=tm)
    task, event = await EventConsumer(active)._write_failed_status()

    assert isinstance(event, TaskStatusUpdateEvent)
    assert task is not None
    assert event.status.HasField('timestamp')
    assert task.status.timestamp == event.status.timestamp
    assert not event.HasField('timestamp')
    assert not task.timeline

    managers: tuple[Any, ...] = (
        Mock(),
        MagicMock(),
        AsyncMock(spec=TaskManager),
    )
    for manager in managers:
        status = _server_status(TaskState.TASK_STATE_CANCELED, manager)
        assert status.state == TaskState.TASK_STATE_CANCELED
        assert status.HasField('timestamp')


@pytest.mark.timeout(5)
@pytest.mark.asyncio
async def test_consumer_retry_after_a_conflict_uses_the_retry_write_time() -> (
    None
):
    """A status saved again after a conflict carries the retry's write time."""
    future = Timestamp(seconds=2_000_000_000)

    async def conflict_once(_task: Task) -> None:
        store.before_save = None
        assert store._task is not None
        store._task.generation += 1
        store._task.updated_at.CopyFrom(future)
        store._version += 1
        raise ConcurrentTaskModificationError('t-retry')

    store = _FaultyVersionedStore(
        Task(
            id='t-retry',
            context_id='c-retry',
            status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
            generation=2,
        ),
        before_save=conflict_once,
    )
    active = _make_active_task(
        task_id='t-retry', context_id='c-retry', store=store
    )
    tm = active._task_manager
    event = TaskStatusUpdateEvent(
        task_id='t-retry',
        context_id='c-retry',
        status=TaskStatus(state=TaskState.TASK_STATE_INPUT_REQUIRED),
    )
    assert not event.status.HasField('timestamp')
    consumer = EventConsumer(active)
    consumer.task_mode = True
    active._task_created.set()
    await active._event_queue_agent.enqueue_event(event)
    assert await active._event_queue_agent.dequeue_event() is event

    assert await consumer._process_event_locked(event) is False

    task = await tm.get_task()
    assert task is not None
    assert task.status.state == event.status.state
    assert task.generation == event.generation == 4
    _assert_one_write_time(task, event)


@pytest.mark.timeout(5)
@pytest.mark.asyncio
async def test_server_status_on_a_store_without_timelines_has_a_timestamp() -> (
    None
):
    """With record_timeline on a store without timelines the status is stamped."""
    from a2a.server.agent_execution.active_task import _canceled_event
    from a2a.server.tasks.inmemory_task_store import InMemoryTaskStore

    class _PreTimelineStore(InMemoryTaskStore):
        @property
        def tracks_timeline(self) -> bool:
            return False

    store = _PreTimelineStore()
    await store.save(
        Task(
            id='t-pre',
            context_id='c-pre',
            status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
        ),
        ServerCallContext(),
    )
    tm = TaskManager(
        task_id='t-pre',
        context_id='c-pre',
        task_store=store,
        initial_message=None,
        context=ServerCallContext(),
    )
    current = await tm.get_task()
    assert current is not None
    canceled = await tm.save_task_event(_canceled_event(current, tm))
    assert canceled is not None
    assert canceled.status.HasField('timestamp')
    assert not canceled.timeline

    tm.invalidate()
    await store.save(current, ServerCallContext())
    active = ActiveTask(agent_executor=Mock(), task_id='t-pre', task_manager=tm)
    task, event = await EventConsumer(active)._write_failed_status()
    assert isinstance(event, TaskStatusUpdateEvent)
    assert task is not None
    assert event.status.HasField('timestamp')
    assert task.status.timestamp == event.status.timestamp
    stored = await store.get('t-pre', ServerCallContext())
    assert stored is not None
    assert stored.status.HasField('timestamp')
    assert not stored.timeline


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


def _art_update(
    task_id: str,
    context_id: str,
    artifact_id: str,
    text: str,
    *,
    append: bool = False,
) -> TaskArtifactUpdateEvent:
    return TaskArtifactUpdateEvent(
        task_id=task_id,
        context_id=context_id,
        append=append,
        artifact=Artifact(artifact_id=artifact_id, parts=[Part(text=text)]),
    )


class _SpyClaim(TaskClaim):
    def __init__(self) -> None:
        self.turn_running = False
        self.events: list[str] = []
        self.turn_started_calls = 0
        self.gate_turn_started_call: int | None = None
        self.turn_started_entered = asyncio.Event()
        self.turn_started_release = asyncio.Event()
        self.turn_ended_calls = 0
        self.gate_turn_ended_call: int | None = None
        self.turn_ended_entered = asyncio.Event()
        self.turn_ended_release = asyncio.Event()
        self.turn_ended_event = asyncio.Event()
        self.turn_ended_cancelled = False
        self.turn_ended_completed = False

    def hold(self, on_lost: Callable[[], None]) -> None:
        del on_lost

    async def release(self, on_lost: Callable[[], None]) -> None:
        del on_lost
        self.events.append('release')

    async def turn_started(self) -> None:
        self.turn_started_calls += 1
        self.turn_running = True
        self.events.append('turn_started')
        if self.gate_turn_started_call == self.turn_started_calls:
            self.gate_turn_started_call = None
            self.turn_started_entered.set()
            await self.turn_started_release.wait()

    async def turn_ended(self) -> None:
        self.turn_ended_calls += 1
        if self.gate_turn_ended_call == self.turn_ended_calls:
            self.gate_turn_ended_call = None
            self.turn_ended_entered.set()
            try:
                await self.turn_ended_release.wait()
            except asyncio.CancelledError:
                self.turn_ended_cancelled = True
                raise
            self.turn_ended_completed = True
        self.turn_running = False
        self.events.append('turn_ended')
        self.turn_ended_event.set()


class _LiveFollowupExecutor(AgentExecutor):
    @property
    def supports_live_input(self) -> bool:
        return True

    def __init__(self) -> None:
        self.turns: list[tuple[str | None, list[str]]] = []
        self.cancel_called = asyncio.Event()

    async def execute(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        from a2a.helpers.proto_helpers import new_task_from_user_message
        from a2a.server.tasks import TaskUpdater

        task = context.current_task
        if task is None:
            assert context.message is not None
            task = new_task_from_user_message(context.message)
            await event_queue.enqueue_event(task)  # type: ignore[arg-type]
            updater = TaskUpdater(event_queue, task.id, task.context_id)  # type: ignore[arg-type]
            await updater.add_artifact([Part(text='init')], artifact_id='a1')
            await updater.requires_input()
            return
        msg_id = context.message.message_id if context.message else None
        art_ids = [u.artifact.artifact_id for u in context.artifact_updates]
        self.turns.append((msg_id, art_ids))
        updater = TaskUpdater(
            event_queue,  # type: ignore[arg-type]
            str(context.task_id),
            str(context.context_id),
        )
        if context.message and context.get_user_input() == 'finish':
            await updater.complete()
        else:
            await updater.requires_input()

    async def cancel(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        del context, event_queue
        self.cancel_called.set()


def _live_queued_input(
    task_id: str,
    context_id: str,
    message_id: str | None,
    text: str | None,
    artifact_updates: tuple[TaskArtifactUpdateEvent, ...] = (),
    *,
    if_generation_match: int | None = None,
    on_saved: Callable[[], Awaitable[None]] | None = None,
) -> QueuedInput:
    ctx = ServerCallContext(protocol_version='1.1')
    message = (
        Message(
            message_id=message_id,
            role=Role.ROLE_USER,
            task_id=task_id,
            context_id=context_id,
            parts=[Part(text=text or '')],
        )
        if message_id is not None
        else None
    )
    req = SendMessageRequest(
        message=message,
        artifact_updates=list(artifact_updates),
    )
    req_ctx = RequestContext(
        call_context=ctx,
        request=req,
        task_id=task_id,
        context_id=context_id,
    )
    return QueuedInput(
        ClientInput(message, ctx, artifact_updates=artifact_updates),
        req_ctx,
        if_generation_match=if_generation_match,
        on_saved=on_saved,
    )


async def _mutate_stored_task(
    store: FaultInjectingVersionedStore,
    ctx: ServerCallContext,
    mutate: Callable[[Task], None] | None = None,
    task_id: str = 't-live',
) -> None:
    stored = await store.get(task_id, ctx)
    assert stored is not None
    copy = Task()
    copy.CopyFrom(stored.task)
    if mutate is not None:
        mutate(copy)
    copy.generation += 1
    await store.save(
        copy,
        event=None,
        prev=stored.task,
        prev_version=stored.version,
        context=ctx,
    )


async def _cancel_in_store(
    store: FaultInjectingVersionedStore,
    ctx: ServerCallContext,
    task_id: str = 't-live',
) -> None:
    def _mark_canceled(task: Task) -> None:
        task.status.state = TaskState.TASK_STATE_CANCELED

    await _mutate_stored_task(store, ctx, _mark_canceled, task_id=task_id)


async def _start_live_waiting_task(
    *,
    store: FaultInjectingVersionedStore | TaskStore | None = None,
    claim: _SpyClaim | None = None,
    executor: AgentExecutor | None = None,
    plugins: PluginManager | None = None,
) -> tuple[
    ActiveTask,
    Any,
    _SpyClaim,
    Any,
    ServerCallContext,
    AsyncGenerator[Any, None],
    asyncio.Task[Any],
]:
    store_obj: Any = FaultInjectingVersionedStore() if store is None else store
    claim_obj = _SpyClaim() if claim is None else claim
    executor_obj: Any = (
        _LiveFollowupExecutor() if executor is None else executor
    )
    ctx = ServerCallContext(protocol_version='1.1')
    init_msg = Message(
        message_id='m1',
        role=Role.ROLE_USER,
        task_id='t-live',
        context_id='c-live',
        parts=[Part(text='start')],
    )
    tm = TaskManager(
        task_store=store_obj,
        context=ctx,
        task_id='t-live',
        context_id='c-live',
        initial_message=init_msg,
        plugins=plugins,
    )
    active = ActiveTask(
        agent_executor=executor_obj,
        task_id='t-live',
        task_manager=tm,
        claim=claim_obj,
        live_input=True,
    )
    await active.start(ctx, create_task_if_missing=True)
    req0 = RequestContext(
        call_context=ctx,
        request=SendMessageRequest(message=init_msg),
        task_id='t-live',
        context_id='c-live',
    )
    turn0_done = asyncio.Event()
    keeper = await active.attach(
        request=req0,
        follow_task=True,
        on_turn_end=lambda _: turn0_done.set(),
        context=ServerCallContext(protocol_version='1.1'),
    )
    keeper_task: asyncio.Task[Any] = asyncio.create_task(_collect(keeper))
    await asyncio.wait_for(turn0_done.wait(), timeout=5)
    assert claim_obj.turn_running is False
    return active, store_obj, claim_obj, executor_obj, ctx, keeper, keeper_task


async def _close_live_task(
    active: ActiveTask,
    keeper: AsyncGenerator[Any, None],
    keeper_task: asyncio.Task[Any],
) -> None:
    keeper_task.cancel()
    await asyncio.gather(keeper_task, return_exceptions=True)
    await keeper.aclose()
    await active.aclose()


@pytest.mark.timeout(10)
@pytest.mark.asyncio
async def test_live_input_conflict_resumes_without_replay_or_duplicate() -> (
    None
):
    """Conflicts on live input resume from the failed step without re-checking ifGenerationMatch or doubling."""
    (
        active,
        store,
        claim,
        executor,
        ctx,
        keeper,
        keeper_task,
    ) = await _start_live_waiting_task()
    sub = None
    drain_task = None
    try:
        # Calls so far: 1=Task, 2=a1(agent), 3=INPUT_REQUIRED (gen=3).
        assert store.calls == 3

        sub_events: list[object] = []
        sub = await active.attach(
            include_initial_task=True,
            context=ServerCallContext(protocol_version='1.1'),
        )
        initial_snap = await anext(sub)
        assert isinstance(initial_snap, Task)
        assert initial_snap.generation == 3

        async def _drain_sub() -> None:
            async for ev in sub:
                sub_events.append(ev)
                if (
                    isinstance(ev, TaskStatusUpdateEvent)
                    and ev.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
                ):
                    break

        drain_task = asyncio.create_task(_drain_sub())
        on_saved_calls = 0

        async def _on_saved() -> None:
            nonlocal on_saved_calls
            on_saved_calls += 1

        # m2 succeeds (call 4), a1 append conflicts once (call 5 -> 6), a2 conflicts once (call 7 -> 8).
        store.fail_on_calls = {5, 7}
        claim.turn_ended_event.clear()
        q1 = _live_queued_input(
            't-live',
            'c-live',
            'm2',
            'go',
            artifact_updates=(
                _art_update('t-live', 'c-live', 'a1', 'chunk', append=True),
                _art_update('t-live', 'c-live', 'a2', 'second'),
            ),
            if_generation_match=initial_snap.generation,
            on_saved=_on_saved,
        )
        await active.admit_input(q1)
        assert await asyncio.wait_for(q1.saved, timeout=5) is not None
        assert await asyncio.wait_for(q1.outcome, timeout=5) is None
        assert on_saved_calls == 1
        await asyncio.wait_for(drain_task, timeout=5)
        await asyncio.wait_for(claim.turn_ended_event.wait(), timeout=5)

        stored = await store.get('t-live', ctx)
        assert stored is not None
        assert [m.message_id for m in stored.task.history] == ['m1', 'm2']
        by_id = {a.artifact_id: a for a in stored.task.artifacts}
        assert [p.text for p in by_id['a1'].parts] == ['init', 'chunk']
        assert [p.text for p in by_id['a2'].parts] == ['second']
        assert executor.turns == [('m2', ['a1', 'a2'])]
        assert claim.turn_running is False
        assert (
            [
                (type(e).__name__, e.generation)  # type: ignore[attr-defined]
                for e in sub_events[:4]
            ]
            == [
                ('TaskMessageUpdateEvent', 4),
                ('TaskArtifactUpdateEvent', 5),
                ('TaskArtifactUpdateEvent', 6),
                ('TaskStatusUpdateEvent', 7),
            ]
        )
    finally:
        if drain_task is not None and not drain_task.done():
            drain_task.cancel()
            await asyncio.gather(drain_task, return_exceptions=True)
        if sub is not None:
            await sub.aclose()
        await _close_live_task(active, keeper, keeper_task)


@pytest.mark.timeout(10)
@pytest.mark.asyncio
async def test_live_input_duplicate_with_artifacts_is_idempotent_noop() -> None:
    """A pre-existing duplicate message_id skips artifacts, on_saved, and turn delivery."""
    (
        active,
        store,
        claim,
        executor,
        ctx,
        keeper,
        keeper_task,
    ) = await _start_live_waiting_task()
    try:
        on_saved_calls = 0

        async def _on_saved() -> None:
            nonlocal on_saved_calls
            on_saved_calls += 1

        dup = _live_queued_input(
            't-live',
            'c-live',
            'm1',
            'start',
            artifact_updates=(
                TaskArtifactUpdateEvent(
                    task_id='t-live',
                    context_id='c-live',
                    artifact=Artifact(
                        artifact_id='a-dup', parts=[Part(text='ignored')]
                    ),
                ),
            ),
            on_saved=_on_saved,
        )
        await active.admit_input(dup)
        assert await asyncio.wait_for(dup.saved, timeout=5) is not None
        assert await asyncio.wait_for(dup.outcome, timeout=5) is None
        assert on_saved_calls == 0
        assert executor.turns == []
        assert claim.turn_running is False
        stored = await store.get('t-live', ctx)
        assert stored is not None
        assert [a.artifact_id for a in stored.task.artifacts] == ['a1']
    finally:
        await _close_live_task(active, keeper, keeper_task)


@pytest.mark.parametrize(
    ('msg_id', 'expected'),
    [('m-1', True), ('agent-1', False), ('', False), (None, False)],
)
def test_is_duplicate_live_message_matches_only_seen_id_of_same_role(
    msg_id: str | None,
    expected: bool,
) -> None:
    task = Task(
        id='t-1',
        context_id='c-1',
        status=TaskStatus(state=TaskState.TASK_STATE_INPUT_REQUIRED),
        history=[
            Message(message_id='m-1', role=Role.ROLE_USER),
            Message(message_id='agent-1', role=Role.ROLE_AGENT),
            Message(role=Role.ROLE_USER),
        ],
    )
    msg = (
        None
        if msg_id is None
        else Message(message_id=msg_id, role=Role.ROLE_USER)
    )
    event = _ClientMessage(
        Mock(),
        TaskMessageUpdateEvent(task_id='t-1', context_id='c-1', message=msg),
    )
    assert _is_duplicate_live_message(task, event) is expected


@pytest.mark.timeout(10)
@pytest.mark.asyncio
async def test_live_input_conflict_first_write_terminal_rejects_without_mutation() -> (
    None
):
    """A conflict before anything saved when the task turned terminal emits FAILED_PRECONDITION."""
    (
        active,
        store,
        claim,
        executor,
        ctx,
        keeper,
        keeper_task,
    ) = await _start_live_waiting_task()
    try:
        first_call = store.calls + 1
        store.fail_on_calls = {first_call}
        store.on_fail = {first_call: lambda: _cancel_in_store(store, ctx)}

        q1 = _live_queued_input(
            't-live',
            'c-live',
            'm2',
            'late',
            artifact_updates=(_art_update('t-live', 'c-live', 'a2', 'nope'),),
        )
        await active.admit_input(q1)
        assert await asyncio.wait_for(q1.saved, timeout=5) is None
        err = await asyncio.wait_for(q1.outcome, timeout=5)
        assert err is not None
        assert err.code == 'FAILED_PRECONDITION'
        assert executor.turns == []
        assert claim.turn_running is False
        stored = await store.get('t-live', ctx)
        assert stored is not None
        assert [m.message_id for m in stored.task.history] == ['m1']
    finally:
        await _close_live_task(active, keeper, keeper_task)


@pytest.mark.timeout(10)
@pytest.mark.asyncio
@pytest.mark.parametrize('kind', ['terminal', 'exhausted'])
async def test_live_input_partial_save_settles_without_stream_error(
    kind: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Partial live save reaching terminal or exhausting retries settles without StreamError."""
    (
        active,
        store,
        claim,
        executor,
        ctx,
        keeper,
        keeper_task,
    ) = await _start_live_waiting_task()
    try:
        on_saved_calls = 0

        async def _on_saved() -> None:
            nonlocal on_saved_calls
            on_saved_calls += 1

        if kind == 'terminal':
            a2_call = store.calls + 2
            store.fail_on_calls = {a2_call}
            store.on_fail = {a2_call: lambda: _cancel_in_store(store, ctx)}
        else:
            store.always_fail_artifacts = {'a2'}

        q1 = _live_queued_input(
            't-live',
            'c-live',
            'm2',
            'partial',
            artifact_updates=(
                _art_update('t-live', 'c-live', 'a2', 'dropped'),
            ),
            on_saved=_on_saved,
        )
        with caplog.at_level(
            logging.INFO, logger='a2a.server.agent_execution.active_task'
        ):
            await active.admit_input(q1)
            assert await asyncio.wait_for(q1.saved, timeout=5) is not None
            assert await asyncio.wait_for(q1.outcome, timeout=5) is None

        assert on_saved_calls == 0
        assert executor.turns == []
        assert claim.turn_running is False
        stored = await store.get('t-live', ctx)
        assert stored is not None
        assert [m.message_id for m in stored.task.history] == ['m1', 'm2']
        assert [a.artifact_id for a in stored.task.artifacts] == ['a1']

        expected_level = logging.INFO if kind == 'terminal' else logging.WARNING
        lines = [
            rec.getMessage()
            for rec in caplog.records
            if rec.levelno == expected_level
            and 'mid-live-input' in rec.getMessage()
        ]
        assert len(lines) == 1
        assert 'saved message=True' in lines[0]
        assert 'saved_artifacts=0/1' in lines[0]
        assert 'dropped_artifacts=1' in lines[0]
    finally:
        await _close_live_task(active, keeper, keeper_task)


@pytest.mark.timeout(10)
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('exit_path', 'expected_code', 'expected_history'),
    [
        ('validation_after_conflict', 'ABORTED', ['m1']),
        ('duplicate_after_conflict', None, ['m1', 'm2']),
        ('cancel_during_save', None, ['m1', 'm2']),
        ('aclose_during_save', 'UNAVAILABLE', ['m1']),
        ('aclose_during_turn_started', 'UNAVAILABLE', ['m1']),
        ('exhausted_conflicts', 'INTERNAL', ['m1']),
        ('internal_error', 'INTERNAL', ['m1']),
    ],
)
async def test_live_input_turn_running_cleared_on_every_non_turn_exit(
    exit_path: str,
    expected_code: str | None,
    expected_history: list[str],
) -> None:
    """`claim.turn_running` set before the first write is cleared on every non-turn exit."""
    (
        active,
        store,
        claim,
        executor,
        ctx,
        keeper,
        keeper_task,
    ) = await _start_live_waiting_task()
    try:
        next_call = store.calls + 1
        if_gen_match: int | None = None

        if exit_path == 'validation_after_conflict':
            stored = await store.get('t-live', ctx)
            assert stored is not None
            if_gen_match = stored.task.generation
            store.fail_on_calls = {next_call}
            store.on_fail = {next_call: lambda: _mutate_stored_task(store, ctx)}
        elif exit_path == 'duplicate_after_conflict':

            def _add_dup(task: Task) -> None:
                task.history.append(
                    Message(
                        message_id='m2',
                        role=Role.ROLE_USER,
                        parts=[Part(text='from-elsewhere')],
                    )
                )

            store.fail_on_calls = {next_call}
            store.on_fail = {
                next_call: lambda: _mutate_stored_task(store, ctx, _add_dup)
            }
        elif exit_path in ('cancel_during_save', 'aclose_during_save'):
            store.gate_on_call = next_call
        elif exit_path == 'aclose_during_turn_started':
            claim.gate_turn_started_call = claim.turn_started_calls + 1
        elif exit_path == 'exhausted_conflicts':
            store.fail_on_calls = {next_call, next_call + 1, next_call + 2}
        else:
            store.raise_on_calls = {next_call: RuntimeError('db down')}

        q1 = _live_queued_input(
            't-live',
            'c-live',
            'm2',
            'go',
            if_generation_match=if_gen_match,
        )
        await active.admit_input(q1)

        if exit_path == 'cancel_during_save':
            await asyncio.wait_for(store.gate_entered.wait(), timeout=5)
            assert claim.turn_running is True
            cancel_task = asyncio.create_task(active.cancel(ctx))
            await asyncio.wait_for(executor.cancel_called.wait(), timeout=5)
            store.gate_release.set()
            canceled = await asyncio.wait_for(cancel_task, timeout=5)
            assert canceled.status.state == TaskState.TASK_STATE_CANCELED
        elif exit_path == 'aclose_during_save':
            await asyncio.wait_for(store.gate_entered.wait(), timeout=5)
            assert claim.turn_running is True
            await asyncio.wait_for(active.aclose(), timeout=5)
        elif exit_path == 'aclose_during_turn_started':
            await asyncio.wait_for(claim.turn_started_entered.wait(), timeout=5)
            assert claim.turn_running is True
            await asyncio.wait_for(active.aclose(), timeout=5)
        elif exit_path == 'internal_error':
            assert active._consumer_task is not None
            await asyncio.wait_for(
                asyncio.shield(active._consumer_task), timeout=5
            )

        outcome = await asyncio.wait_for(q1.outcome, timeout=5)
        if expected_code is None:
            assert outcome is None
        else:
            assert outcome is not None
            assert outcome.code == expected_code
            assert await asyncio.wait_for(q1.saved, timeout=5) is None
        assert executor.turns == []
        assert claim.turn_running is False
        stored_after = await store.get('t-live', ctx)
        assert stored_after is not None
        assert [m.message_id for m in stored_after.task.history] == (
            expected_history
        )
        assert [a.artifact_id for a in stored_after.task.artifacts] == ['a1']
    finally:
        claim.turn_started_release.set()
        store.gate_release.set()
        await _close_live_task(active, keeper, keeper_task)


@pytest.mark.timeout(10)
@pytest.mark.asyncio
async def test_live_input_turn_running_kept_while_turn_running_or_queued() -> (
    None
):
    """Duplicate or invalid live inputs never clear `turn_running` while a turn is queued/running."""
    (
        active,
        _,
        claim,
        executor,
        _,
        keeper,
        keeper_task,
    ) = await _start_live_waiting_task()
    orig_acquire = active._request_lock.acquire
    acq_entered = asyncio.Event()
    acq_release = asyncio.Event()
    gate_next = True

    async def _gated_acquire() -> bool:
        nonlocal gate_next
        if gate_next:
            gate_next = False
            acq_entered.set()
            await acq_release.wait()
        return await orig_acquire()

    active._request_lock.acquire = _gated_acquire  # type: ignore[method-assign]
    try:
        q1 = _live_queued_input(
            't-live',
            'c-live',
            'm2',
            'step2',
            artifact_updates=(_art_update('t-live', 'c-live', 'a2', 'ok'),),
        )
        await active.admit_input(q1)
        await asyncio.wait_for(q1.saved, timeout=5)
        await asyncio.wait_for(acq_entered.wait(), timeout=5)
        # Producer has popped _LIVE_TURN but has not acquired _request_lock yet.
        assert not active._request_lock.locked()
        assert claim.turn_running is True
        events_at_gate = len(claim.events)

        # While q1's turn is queued before _request_lock, send a duplicate
        # AND an invalid input: neither may clear claim.turn_running.
        q_dup = _live_queued_input('t-live', 'c-live', 'm2', 'step2')
        q_bad = _live_queued_input(
            't-live',
            'c-live',
            None,
            None,
            artifact_updates=(
                _art_update('t-live', 'c-live', 'missing', 'bad', append=True),
            ),
        )
        await active.admit_input(q_dup)
        await active.admit_input(q_bad)
        assert await asyncio.wait_for(q_dup.outcome, timeout=5) is None
        bad_err = await asyncio.wait_for(q_bad.outcome, timeout=5)
        assert bad_err is not None and bad_err.code == 'INVALID_ARGUMENT'

        assert claim.turn_running is True
        assert 'turn_ended' not in claim.events[events_at_gate:]

        claim.turn_ended_event.clear()
        acq_release.set()
        await asyncio.wait_for(claim.turn_ended_event.wait(), timeout=5)
        assert claim.turn_running is False
        assert executor.turns == [('m2', ['a2'])]
    finally:
        acq_release.set()
        active._request_lock.acquire = orig_acquire  # type: ignore[method-assign]
        await _close_live_task(active, keeper, keeper_task)


@pytest.mark.timeout(10)
@pytest.mark.asyncio
async def test_live_input_cancel_during_turn_ended_cleanup_completes_clear() -> (
    None
):
    """A second cancellation during `turn_ended()` cleanup must not abort clearing `turn_running`."""
    (
        active,
        store,
        claim,
        _,
        _,
        keeper,
        keeper_task,
    ) = await _start_live_waiting_task()
    try:
        claim.gate_turn_ended_call = 2
        store.gate_on_call = store.calls + 1

        q1 = _live_queued_input('t-live', 'c-live', 'm2', 'go')
        await active.admit_input(q1)
        await asyncio.wait_for(store.gate_entered.wait(), timeout=5)

        assert active._consumer_task is not None
        active._consumer_task.cancel()
        await asyncio.wait_for(claim.turn_ended_entered.wait(), timeout=2)

        # Cancel the consumer a second time while turn_ended() is suspended.
        active._consumer_task.cancel()
        await asyncio.sleep(0)
        claim.turn_ended_release.set()
        await asyncio.wait_for(active.aclose(), timeout=5)

        assert claim.turn_ended_cancelled is False
        assert claim.turn_ended_completed is True
        assert claim.turn_running is False
    finally:
        claim.turn_ended_release.set()
        store.gate_release.set()
        await _close_live_task(active, keeper, keeper_task)


@pytest.mark.timeout(10)
@pytest.mark.asyncio
@pytest.mark.parametrize(
    'cancel_point',
    [
        'on_saved',
        'second_step_save',
        'conflict_reload',
    ],
)
async def test_live_input_aclose_after_save_keeps_turn_running_and_settles_without_error(
    cancel_point: str,
) -> None:
    """Cancelling consumer after any write persists keeps `turn_running` set and emits no StreamError."""
    (
        active,
        store,
        claim,
        executor,
        ctx,
        keeper,
        keeper_task,
    ) = await _start_live_waiting_task()
    gate_entered = asyncio.Event()
    gate_release = asyncio.Event()
    orig_get = store.get

    async def _gated_on_saved() -> None:
        gate_entered.set()
        await gate_release.wait()

    try:
        artifact_updates: tuple[TaskArtifactUpdateEvent, ...] = ()
        on_saved = None

        if cancel_point == 'on_saved':
            on_saved = _gated_on_saved
        elif cancel_point == 'second_step_save':
            store.gate_on_call = store.calls + 2
            artifact_updates = (_art_update('t-live', 'c-live', 'a2', 'data'),)
        else:
            store.fail_on_calls = {store.calls + 2}
            gate_next_get = False

            async def _on_second_step_conflict() -> None:
                nonlocal gate_next_get
                gate_next_get = True

            store.on_fail = {store.calls + 2: _on_second_step_conflict}

            async def _gated_get(
                task_id: str, context: ServerCallContext
            ) -> StoredTask | None:
                nonlocal gate_next_get
                if gate_next_get:
                    gate_next_get = False
                    gate_entered.set()
                    await gate_release.wait()
                return await orig_get(task_id, context)

            store.get = _gated_get  # type: ignore[method-assign]
            artifact_updates = (_art_update('t-live', 'c-live', 'a2', 'data'),)

        q1 = _live_queued_input(
            't-live',
            'c-live',
            'm2',
            'must-be-answered',
            artifact_updates=artifact_updates,
            on_saved=on_saved,
        )
        await active.admit_input(q1)
        if cancel_point == 'second_step_save':
            await asyncio.wait_for(store.gate_entered.wait(), timeout=5)
        else:
            await asyncio.wait_for(gate_entered.wait(), timeout=5)

        stored_before_close = await orig_get('t-live', ctx)
        assert stored_before_close is not None
        assert [m.message_id for m in stored_before_close.task.history] == [
            'm1',
            'm2',
        ]
        assert claim.turn_running is True

        await asyncio.wait_for(active.aclose(), timeout=5)

        assert executor.turns == []
        saved_ver = await asyncio.wait_for(q1.saved, timeout=5)
        assert saved_ver is not None and not saved_ver.is_missing
        assert await asyncio.wait_for(q1.outcome, timeout=5) is None
        assert claim.turn_running is True
    finally:
        gate_release.set()
        store.gate_release.set()
        store.get = orig_get  # type: ignore[method-assign]
        await _close_live_task(active, keeper, keeper_task)


@pytest.mark.timeout(10)
@pytest.mark.asyncio
async def test_live_input_internal_error_after_save_keeps_turn_running_for_recovery() -> (
    None
):
    """When an internal error follows a saved step and FAILED cannot persist, `turn_running` stays set."""

    class _WorkingLiveExecutor(AgentExecutor):
        @property
        def supports_live_input(self) -> bool:
            return True

        async def execute(
            self, context: RequestContext, event_queue: EventQueue
        ) -> None:
            task = context.current_task
            if task is None:
                assert context.message is not None
                task = new_task_from_user_message(context.message)
                await event_queue.enqueue_event(task)  # type: ignore[arg-type]
            updater = TaskUpdater(
                event_queue,  # type: ignore[arg-type]
                task.id,
                task.context_id,
            )
            await updater.start_work()

        async def cancel(
            self, context: RequestContext, event_queue: EventQueue
        ) -> None:
            del context, event_queue

    (
        active,
        store,
        claim,
        _,
        ctx,
        keeper,
        keeper_task,
    ) = await _start_live_waiting_task(executor=_WorkingLiveExecutor())
    try:
        a2_call = store.calls + 2
        store.raise_on_calls[a2_call] = RuntimeError('db write error')
        store.fail_on_calls = {a2_call + 1, a2_call + 2, a2_call + 3}

        q1 = _live_queued_input(
            't-live',
            'c-live',
            'm2',
            'persist-then-fail',
            artifact_updates=(_art_update('t-live', 'c-live', 'a2', 'data'),),
        )
        await active.admit_input(q1)
        assert active._consumer_task is not None
        await asyncio.wait_for(asyncio.shield(active._consumer_task), timeout=5)

        stored = await store.get('t-live', ctx)
        assert stored is not None
        assert [m.message_id for m in stored.task.history] == ['m1', 'm2']
        assert stored.task.status.state == TaskState.TASK_STATE_WORKING
        assert active._failed_status_unwritten is True
        assert await asyncio.wait_for(q1.outcome, timeout=5) is None
        assert claim.turn_running is True
    finally:
        await _close_live_task(active, keeper, keeper_task)


@pytest.mark.timeout(10)
@pytest.mark.asyncio
@pytest.mark.parametrize('artifacts_only', [False, True])
async def test_live_input_aclose_during_on_task_event_after_commit_emits_no_stream_error(
    artifacts_only: bool,
) -> None:
    """Cancellation in `on_task_event` after store commit must not emit StreamError or clear `turn_running`."""

    class _GateOnEventPlugin(TaskObserverPlugin):
        def __init__(self, target_type: type[object]) -> None:
            self.target_type = target_type
            self.armed = False
            self.entered = asyncio.Event()
            self.release = asyncio.Event()

        async def on_task_event(self, info: TaskEventInfo) -> None:
            if self.armed and isinstance(info.event, self.target_type):
                self.armed = False
                self.entered.set()
                await self.release.wait()

    plugin = _GateOnEventPlugin(
        TaskArtifactUpdateEvent if artifacts_only else TaskMessageUpdateEvent
    )
    (
        active,
        store,
        claim,
        _,
        ctx,
        keeper,
        keeper_task,
    ) = await _start_live_waiting_task(
        store=InMemoryTaskStore(),
        plugins=SequentialPluginManager(plugin),
    )
    try:
        plugin.armed = True
        before = await store.get('t-live', ctx)
        assert before is not None
        gen_before = before.generation

        if artifacts_only:
            q1 = _live_queued_input(
                't-live',
                'c-live',
                None,
                None,
                artifact_updates=(_art_update('t-live', 'c-live', 'a2', 'v1'),),
            )
        else:
            q1 = _live_queued_input('t-live', 'c-live', 'm2', 'hello')

        await active.admit_input(q1)
        await asyncio.wait_for(plugin.entered.wait(), timeout=5)

        after_commit = await store.get('t-live', ctx)
        assert after_commit is not None
        assert after_commit.generation == gen_before + 1

        await asyncio.wait_for(active.aclose(), timeout=5)

        outcome = await asyncio.wait_for(q1.outcome, timeout=5)
        assert not isinstance(outcome, StreamError)
        assert outcome is None
        assert claim.turn_running is True
    finally:
        plugin.release.set()
        await _close_live_task(active, keeper, keeper_task)


@pytest.mark.timeout(10)
@pytest.mark.asyncio
async def test_live_input_non_terminal_shutdown_before_deliver_keeps_turn_running() -> (
    None
):
    """If delivery fails after a message saves without a terminal state, `turn_running` stays set."""
    (
        active,
        store,
        claim,
        executor,
        ctx,
        keeper,
        keeper_task,
    ) = await _start_live_waiting_task()

    from a2a.server.agent_execution.active_task import _LiveInputDone

    marker_sent = asyncio.Event()
    orig_enqueue = active._event_queue_subscribers.enqueue_event

    async def _spy_enqueue(item) -> None:  # noqa: ANN001
        await orig_enqueue(item)
        if isinstance(item, tuple) and isinstance(item[0], _LiveInputDone):
            marker_sent.set()

    active._event_queue_subscribers.enqueue_event = _spy_enqueue  # type: ignore[method-assign]

    async def _shutdown_request_queue() -> None:
        # Simulate non-terminal shutdown arriving before deliver() queues a turn.
        active._request_queue.shutdown(immediate=True)

    try:
        q1 = _live_queued_input(
            't-live', 'c-live', 'm2', 'saved', on_saved=_shutdown_request_queue
        )
        await active.admit_input(q1)
        await asyncio.wait_for(marker_sent.wait(), timeout=5)
        await asyncio.wait_for(active.aclose(), timeout=5)

        stored = await store.get('t-live', ctx)
        assert stored is not None
        assert [m.message_id for m in stored.task.history] == ['m1', 'm2']
        assert not active._live._live_turn_queued
        assert active._unfinished_turns == 0
        assert executor.turns == []
        assert await asyncio.wait_for(q1.outcome, timeout=5) is None
        assert claim.turn_running is True
    finally:
        active._event_queue_subscribers.enqueue_event = orig_enqueue  # type: ignore[method-assign]
        await _close_live_task(active, keeper, keeper_task)


def _queued_input(
    task_id: str,
    context_id: str,
    text: str,
    *,
    message_id: str | None = None,
    if_generation_match: int | None = None,
    protocol_version: str | None = None,
) -> QueuedInput:
    msg = Message(
        message_id=message_id or f'msg-{text}',
        role=Role.ROLE_USER,
        task_id=task_id,
        context_id=context_id,
        parts=[Part(text=text)],
    )
    ctx = (
        ServerCallContext(protocol_version=protocol_version)
        if protocol_version is not None
        else ServerCallContext()
    )
    req_ctx = RequestContext(
        call_context=ctx,
        request=SendMessageRequest(message=msg),
        task_id=task_id,
        context_id=context_id,
    )
    return QueuedInput(
        ClientInput(msg, ctx),
        req_ctx,
        if_generation_match=if_generation_match,
    )


@contextlib.asynccontextmanager
async def _turns_task(
    executor: AgentExecutor | None = None,
    *,
    task_id: str = 't-turns',
    context_id: str = 'c-turns',
    store: TaskStore | VersionedTaskStore | None = None,
    ready: asyncio.Event | None = None,
    release: tuple[asyncio.Event, ...] = (),
    live_input: bool = True,
    turn_ended: asyncio.Event | None = None,
) -> AsyncIterator[ActiveTask]:
    if executor is None:
        turns_executor = _GatedTurnsExecutor()
        executor = turns_executor
        ready = turns_executor.holding
        release = (turns_executor.release,)
    active = _make_active_task(
        executor,
        task_id=task_id,
        context_id=context_id,
        store=store,
        live_input=live_input,
    )
    await active.start(ServerCallContext(), create_task_if_missing=True)
    turn = asyncio.create_task(
        _collect(
            active.subscribe(
                request=_request_context(task_id, context_id),
                on_turn_end=(
                    None if turn_ended is None else lambda _v: turn_ended.set()
                ),
            )
        )
    )
    try:
        if ready is not None:
            await asyncio.wait_for(ready.wait(), timeout=5)
        await asyncio.wait_for(active._task_created.wait(), timeout=5)
        yield active
    finally:
        for ev in release:
            ev.set()
        await active.aclose()
        await asyncio.gather(turn, return_exceptions=True)


@pytest.mark.timeout(10)
@pytest.mark.asyncio
async def test_attach_input_declines_on_admission_and_stale_generation() -> (
    None
):
    """Admission declines and stale generation fail with InputRejectedError."""
    store = InMemoryTaskStore()
    async with _turns_task(store=store) as active:
        stored_before = await store.get('t-turns', ServerCallContext())
        assert stored_before is not None

        stale = _queued_input(
            't-turns',
            'c-turns',
            'stale',
            if_generation_match=stored_before.generation + 99,
        )
        stream = await active.attach_input(stale)
        async with contextlib.aclosing(stream):
            with pytest.raises(InputRejectedError) as exc_info:
                await anext(stream)
        assert exc_info.value.stream_error.code == StreamErrorCode.ABORTED
        meta = MessageToDict(exc_info.value.stream_error.metadata)
        assert meta['taskId'] == 't-turns'
        assert meta['expectedGeneration'] == str(stored_before.generation + 99)
        assert meta['currentGeneration'] == str(stored_before.generation)

        stored_after = await store.get('t-turns', ServerCallContext())
        assert stored_after is not None
        assert len(stored_after.history) == len(stored_before.history)

        fillers = [
            _queued_input('t-turns', 'c-turns', f'fill-{i}')
            for i in range(_MAX_UNREAD_INPUTS)
        ]
        for filler in fillers:
            active._live.track(filler)
        try:
            with pytest.raises(InputRejectedError) as full_exc:
                await active.attach_input(
                    _queued_input('t-turns', 'c-turns', 'overflow')
                )
            assert (
                full_exc.value.stream_error.code
                == StreamErrorCode.RESOURCE_EXHAUSTED
            )
        finally:
            for filler in fillers:
                active._live.untrack(filler)

        active._is_finished.set()
        with pytest.raises(InputRejectedError) as finished_exc:
            await active.attach_input(
                _queued_input('t-turns', 'c-turns', 'late')
            )
        assert (
            finished_exc.value.stream_error.code
            == StreamErrorCode.FAILED_PRECONDITION
        )


@pytest.mark.timeout(10)
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('failure_mode', 'expected_code'),
    [
        ('earlier_event', StreamErrorCode.FAILED_PRECONDITION),
        ('save_error', StreamErrorCode.INTERNAL),
    ],
)
async def test_attach_input_fails_when_consumer_closes_before_settlement(
    failure_mode: str,
    expected_code: StreamErrorCode,
) -> None:
    """Subscriber queue closing on consumer failure raises InputRejectedError."""
    created = asyncio.Event()
    proceed = asyncio.Event()
    bad_enqueued = asyncio.Event()
    done = asyncio.Event()

    async def _execute(_ctx: RequestContext, q: BaseEventQueue) -> None:
        await q.enqueue_event(
            Task(
                id='t-fail',
                context_id='c-fail',
                status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
            )
        )
        created.set()
        await proceed.wait()
        if failure_mode == 'earlier_event':
            await q.enqueue_event(
                Message(
                    message_id='bad-msg',
                    role=Role.ROLE_AGENT,
                    parts=[Part(text='illegal')],
                )
            )
            bad_enqueued.set()
        else:
            await done.wait()

    async with _turns_task(
        _FuncExecutor(_execute),
        task_id='t-fail',
        context_id='c-fail',
        ready=created,
        release=(proceed, done),
    ) as active:
        queued = _queued_input('t-fail', 'c-fail', 'never-saved')
        with contextlib.ExitStack() as stack:
            if failure_mode == 'earlier_event':
                # Hold _write_lock so the bad Message stays queued ahead of input.
                async with active._write_lock:
                    proceed.set()
                    await asyncio.wait_for(bad_enqueued.wait(), timeout=5)
                    stream = await active.attach_input(queued)
            else:
                stack.enter_context(
                    patch.object(
                        active._task_manager,
                        'append_client_message',
                        AsyncMock(side_effect=RuntimeError('store boom')),
                    )
                )
                stream = await active.attach_input(queued)

            async with contextlib.aclosing(stream):
                with pytest.raises(InputRejectedError) as exc_info:
                    await asyncio.wait_for(anext(stream), timeout=5)
        assert exc_info.value.stream_error.code == expected_code


@pytest.mark.timeout(10)
@pytest.mark.asyncio
async def test_attach_input_in_band_marker_within_turn_and_across_turns() -> (
    None
):
    """In-band taken markers delimit events within a turn and across turns."""
    turn1_ready = asyncio.Event()
    turn1_emit_and_read = asyncio.Event()
    turn1_finish = asyncio.Event()
    turn2_started = asyncio.Event()
    executions = 0

    async def _execute(
        context: RequestContext, event_queue: BaseEventQueue
    ) -> None:
        nonlocal executions
        executions += 1
        if executions == 1:
            await event_queue.enqueue_event(
                Task(
                    id='t-mark',
                    context_id='c-mark',
                    status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
                )
            )
            turn1_ready.set()
            await turn1_emit_and_read.wait()
            # Pre-take INPUT_REQUIRED must not end the caller's stream.
            await event_queue.enqueue_event(
                TaskStatusUpdateEvent(
                    task_id='t-mark',
                    context_id='c-mark',
                    status=TaskStatus(
                        state=TaskState.TASK_STATE_INPUT_REQUIRED
                    ),
                )
            )
            first_item = await anext(aiter(context.inputs))
            assert first_item.message.parts[0].text == 'in-turn'
            for state in (
                TaskState.TASK_STATE_WORKING,
                TaskState.TASK_STATE_INPUT_REQUIRED,
            ):
                await event_queue.enqueue_event(
                    TaskStatusUpdateEvent(
                        task_id='t-mark',
                        context_id='c-mark',
                        status=TaskStatus(state=state),
                    )
                )
            await turn1_finish.wait()
        else:
            turn2_started.set()
            await event_queue.enqueue_event(
                _art_update('t-mark', 'c-mark', 'art-2', 'from-t2')
            )

    async with _turns_task(
        _FuncExecutor(_execute),
        task_id='t-mark',
        context_id='c-mark',
        ready=turn1_ready,
        release=(turn1_emit_and_read, turn1_finish),
    ) as active:
        stream1 = await active.attach_input(
            _queued_input('t-mark', 'c-mark', 'in-turn', protocol_version='1.1')
        )
        first_event = await asyncio.wait_for(anext(stream1), timeout=5)
        assert isinstance(first_event, Task)
        assert [m.message_id for m in first_event.history] == ['msg-in-turn']

        stream2 = await active.attach_input(
            _queued_input('t-mark', 'c-mark', 'next-turn'),
            replace_status_update_with_task=True,
        )
        assert isinstance(
            await asyncio.wait_for(anext(stream2), timeout=5), Task
        )

        dup_stream = await active.attach_input(
            _queued_input(
                't-mark', 'c-mark', 'dup-copy', message_id='msg-in-turn'
            )
        )
        dup_events = await asyncio.wait_for(_collect(dup_stream), timeout=5)
        assert len(dup_events) == 1
        assert isinstance(dup_events[0], Task)

        turn1_emit_and_read.set()
        rest1 = await asyncio.wait_for(_collect(stream1), timeout=5)
        assert any(isinstance(e, TaskMessageUpdateEvent) for e in rest1)
        assert [
            e.status.state
            for e in rest1
            if isinstance(e, TaskStatusUpdateEvent)
        ] == [
            TaskState.TASK_STATE_INPUT_REQUIRED,
            TaskState.TASK_STATE_WORKING,
            TaskState.TASK_STATE_INPUT_REQUIRED,
        ]

        collect2 = asyncio.create_task(_collect(stream2))
        turn1_finish.set()
        await asyncio.wait_for(turn2_started.wait(), timeout=5)
        rest2 = await asyncio.wait_for(collect2, timeout=5)
        tasks2 = [e for e in rest2 if isinstance(e, Task)]
        assert tasks2
        assert [a.artifact_id for a in tasks2[-1].artifacts] == ['art-2']
        assert executions == 2


@pytest.mark.timeout(10)
@pytest.mark.asyncio
async def test_delivers_input_live_property() -> None:
    """`delivers_input_live` requires live_input, created, unfinished, and active turn or inbox."""
    non_live = _make_active_task(
        task_id='t-prop', context_id='c-prop', live_input=False
    )
    live = _make_active_task(
        task_id='t-prop', context_id='c-prop', live_input=True
    )
    try:
        non_live._task_created.set()
        non_live._unfinished_turns = 1
        assert non_live.delivers_input_live is False

        live._unfinished_turns = 1
        assert live.delivers_input_live is False

        live._task_created.set()
        assert live.delivers_input_live is True

        live._ending_turn = True
        assert live.delivers_input_live is False

        live._ending_turn = False
        live._unfinished_turns = 0
        assert live.delivers_input_live is False
        queued = _queued_input('t-prop', 'c-prop', 'pending')
        live._live.track(queued)
        assert live.delivers_input_live is True
        queued.settle()
        assert live.delivers_input_live is False

        live._unfinished_turns = 1
        live._is_finished.set()
        assert live.delivers_input_live is False
    finally:
        await non_live.aclose()
        await live.aclose()


@pytest.mark.timeout(10)
@pytest.mark.asyncio
async def test_turn_event_queue_delegates_other_attributes_to_wrapped_queue() -> (
    None
):
    """`_TurnEventQueue` delegates non-`enqueue_event` attributes to the wrapped queue."""
    inner = EventQueue()
    flushed = False

    async def _flush() -> None:
        nonlocal flushed
        flushed = True

    wrapped = _TurnEventQueue(inner, _flush)
    assert wrapped.is_closed() is False
    await wrapped.enqueue_event(
        Task(
            id='t-delegate',
            context_id='c-delegate',
            status=TaskStatus(state=TaskState.TASK_STATE_COMPLETED),
        )
    )
    assert flushed is True
    await wrapped.close(immediate=True)
    assert wrapped.is_closed() is True


@pytest.mark.timeout(10)
@pytest.mark.asyncio
async def test_concurrent_agent_tasks_emit_one_input_taken_marker_before_post_take_events() -> (
    None
):
    """Concurrent tasks inside execute() emit one `_InputTaken` ahead of every post-take event."""
    active = _make_active_task(
        task_id='t-conc', context_id='c-conc', live_input=True
    )
    lock = _SignalingLock()
    active._taken_flush_lock = lock
    flushing_marker = asyncio.Event()
    release_marker = asyncio.Event()
    enqueued: list[object] = []

    async def _gated_enqueue(event: object) -> None:
        if isinstance(event, _InputTaken):
            flushing_marker.set()
            await release_marker.wait()
        enqueued.append(event)

    try:
        queued = _queued_input('t-conc', 'c-conc', 'trigger')
        active._live.deliver(queued, finished=False)
        queued.take()
        queue = _TurnEventQueue(active._event_queue_agent, active._flush_taken)
        art_1 = _art_update('t-conc', 'c-conc', 'art-1', 'one')
        art_2 = _art_update('t-conc', 'c-conc', 'art-2', 'two')

        with patch.object(
            active._event_queue_agent,
            'enqueue_event',
            side_effect=_gated_enqueue,
        ):
            t1 = asyncio.create_task(queue.enqueue_event(art_1))
            await asyncio.wait_for(flushing_marker.wait(), timeout=5)
            lock.waiting.clear()
            t2 = asyncio.create_task(queue.enqueue_event(art_2))
            await asyncio.wait_for(lock.waiting.wait(), timeout=5)
            release_marker.set()
            await asyncio.wait_for(asyncio.gather(t1, t2), timeout=5)

        taken_indices = [
            i
            for i, ev in enumerate(enqueued)
            if isinstance(ev, _InputTaken) and ev.target is queued
        ]
        art_indices = [
            i
            for i, ev in enumerate(enqueued)
            if isinstance(ev, TaskArtifactUpdateEvent)
            and ev.artifact.artifact_id in ('art-1', 'art-2')
        ]
        assert len(taken_indices) == 1
        assert len(art_indices) == 2
        assert all(taken_indices[0] < i for i in art_indices)
    finally:
        release_marker.set()
        await active.aclose()


@pytest.mark.timeout(10)
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('queued_ver', 'explicit_ver', 'sees_update', 'unary_rest'),
    [
        ('1.0', None, False, False),
        ('1.1', None, True, False),
        ('1.1', '1.0', False, False),
        ('1.0', '1.1', True, False),
        ('1.1', '1.0', False, True),
    ],
)
async def test_attach_input_message_updates_follow_context(
    queued_ver: str,
    explicit_ver: str | None,
    sees_update: bool,
    unary_rest: bool,
) -> None:
    """`attach_input` filters message updates by explicit `context`, falling back to `queued.input.call_context`."""
    ready = asyncio.Event()
    read_gate = asyncio.Event()

    async def _execute(
        context: RequestContext, event_queue: BaseEventQueue
    ) -> None:
        await event_queue.enqueue_event(
            Task(
                id='t-ctx',
                context_id='c-ctx',
                status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
            )
        )
        ready.set()
        await read_gate.wait()
        await anext(aiter(context.inputs))
        if not unary_rest:
            await event_queue.enqueue_event(
                TaskStatusUpdateEvent(
                    task_id='t-ctx',
                    context_id='c-ctx',
                    status=TaskStatus(state=TaskState.TASK_STATE_COMPLETED),
                )
            )

    ctx_kwargs: dict[str, Any] = (
        {}
        if explicit_ver is None
        else {'context': ServerCallContext(protocol_version=explicit_ver)}
    )
    async with _turns_task(
        _FuncExecutor(_execute),
        task_id='t-ctx',
        context_id='c-ctx',
        ready=ready,
        release=(read_gate,),
    ) as active:
        q1 = _queued_input(
            't-ctx', 'c-ctx', 'first', protocol_version=queued_ver
        )
        stream = await active.attach_input(
            q1,
            replace_status_update_with_task=unary_rest,
            **ctx_kwargs,
        )
        async with contextlib.aclosing(stream):
            opening = await asyncio.wait_for(anext(stream), timeout=5)
            assert isinstance(opening, Task)

            q2 = _queued_input('t-ctx', 'c-ctx', 'second')
            await active.admit_input(q2)
            await asyncio.wait_for(asyncio.shield(q2.saved), timeout=5)

            read_gate.set()
            events = await asyncio.wait_for(_collect(stream), timeout=5)

    expected = ['msg-second'] if sees_update else []
    assert [
        e.message.message_id
        for e in events
        if isinstance(e, TaskMessageUpdateEvent)
    ] == expected
    if unary_rest:
        tasks = [e for e in events if isinstance(e, Task)]
        assert tasks
        assert [m.message_id for m in tasks[-1].history] == [
            'msg-first',
            'msg-second',
        ]


@pytest.mark.timeout(10)
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('version', 'stays_open'),
    [
        pytest.param('1.0', False, id='1.0'),
        pytest.param(None, False, id='undeclared'),
        pytest.param('1.1', True, id='1.1'),
    ],
)
async def test_attach_input_follow_task_stays_open_only_for_declared_1_1(
    version: str | None, stays_open: bool
) -> None:
    """With `follow_task=True`, `attach_input` stays open across interrupted states,
    turn completion, and deduplicated inputs only for declared 1.1+ callers."""
    ready = asyncio.Event()
    read_gate = asyncio.Event()
    turn1_interrupted = asyncio.Event()
    turn1_finish = asyncio.Event()
    turn1_ended = asyncio.Event()
    executions = 0

    async def _execute(
        context: RequestContext, event_queue: BaseEventQueue
    ) -> None:
        nonlocal executions
        executions += 1
        if executions == 1:
            await event_queue.enqueue_event(
                Task(
                    id='t-open',
                    context_id='c-open',
                    status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
                )
            )
            ready.set()
            await read_gate.wait()
            await anext(aiter(context.inputs))
            await event_queue.enqueue_event(
                TaskStatusUpdateEvent(
                    task_id='t-open',
                    context_id='c-open',
                    status=TaskStatus(
                        state=TaskState.TASK_STATE_INPUT_REQUIRED
                    ),
                )
            )
            turn1_interrupted.set()
            await turn1_finish.wait()
            return
        await event_queue.enqueue_event(
            TaskStatusUpdateEvent(
                task_id='t-open',
                context_id='c-open',
                status=TaskStatus(state=TaskState.TASK_STATE_COMPLETED),
            )
        )

    caller_context = (
        ServerCallContext(protocol_version=version)
        if version is not None
        else ServerCallContext()
    )
    async with _turns_task(
        _FuncExecutor(_execute),
        task_id='t-open',
        context_id='c-open',
        ready=ready,
        release=(read_gate, turn1_finish),
        turn_ended=turn1_ended,
    ) as active:
        stream = await active.attach_input(
            _queued_input('t-open', 'c-open', 'first'),
            context=caller_context,
            follow_task=True,
        )
        assert isinstance(
            await asyncio.wait_for(anext(stream), timeout=5), Task
        )

        # Duplicate message_id while turn 1 runs.
        dup_stream = await active.attach_input(
            _queued_input(
                't-open', 'c-open', 'dup-copy', message_id='msg-first'
            ),
            context=caller_context,
            follow_task=True,
        )
        assert isinstance(
            await asyncio.wait_for(anext(dup_stream), timeout=5), Task
        )

        dup_rest_task = asyncio.create_task(_collect(dup_stream))
        rest_task = asyncio.create_task(_collect(stream))

        if not stays_open:
            assert await asyncio.wait_for(dup_rest_task, timeout=5) == []

        read_gate.set()
        await asyncio.wait_for(turn1_interrupted.wait(), timeout=5)

        if not stays_open:
            rest = await asyncio.wait_for(rest_task, timeout=5)
            assert isinstance(rest[-1], TaskStatusUpdateEvent)
            assert rest[-1].status.state == TaskState.TASK_STATE_INPUT_REQUIRED
            assert not any(isinstance(e, TaskMessageUpdateEvent) for e in rest)
            turn1_finish.set()
            await asyncio.wait_for(turn1_ended.wait(), timeout=5)
        else:
            # Stays open across INPUT_REQUIRED and turn 1 completion.
            turn1_finish.set()
            await asyncio.wait_for(turn1_ended.wait(), timeout=5)
            assert not rest_task.done()
            assert not dup_rest_task.done()

            # A second live input starts turn 2 and completes both streams.
            await active.admit_input(
                _queued_input('t-open', 'c-open', 'finish')
            )
            rest = await asyncio.wait_for(rest_task, timeout=5)
            dup_rest = await asyncio.wait_for(dup_rest_task, timeout=5)
            for tail in (rest, dup_rest):
                assert isinstance(tail[-1], TaskStatusUpdateEvent)
                assert tail[-1].status.state == TaskState.TASK_STATE_COMPLETED
                assert [
                    e.message.message_id
                    for e in tail
                    if isinstance(e, TaskMessageUpdateEvent)
                ] == ['msg-finish']
            assert executions == 2
