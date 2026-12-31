import asyncio
import contextlib
import logging

from unittest.mock import AsyncMock, Mock, patch

import pytest
import pytest_asyncio

from a2a.server.agent_execution.active_task import ActiveTask, EventConsumer
from a2a.server.agent_execution.agent_executor import AgentExecutor
from a2a.server.agent_execution.context import RequestContext
from a2a.server.context import ServerCallContext
from a2a.server.events import EventQueue as BaseEventQueue
from a2a.server.events.event_queue_v2 import EventQueueSource as EventQueue
from a2a.server.tasks.inmemory_task_store import InMemoryTaskStore
from a2a.server.tasks.push_notification_sender import PushNotificationSender
from a2a.server.tasks.task_manager import TaskManager
from a2a.types.a2a_pb2 import (
    CancelTaskRequest,
    Message,
    Task,
    TaskState,
    TaskStatus,
    TaskStatusUpdateEvent,
)
from a2a.utils._async_queue_compat import QueueShutDown, create_async_queue
from a2a.utils.errors import (
    InternalError,
    TaskNotCancelableError,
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

        await active_task.enqueue_request(request_context)
        await active_task.start(
            call_context=ServerCallContext(), create_task_if_missing=True
        )
        await asyncio.sleep(0.1)

        result = await active_task.cancel(request_context)

        # The returned task is CANCELED...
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
    @pytest.mark.parametrize(
        'declined_error',
        [
            UnsupportedOperationError(message='cancel is not supported'),
            TaskNotCancelableError(message='cannot cancel now'),
        ],
        ids=['unsupported-operation', 'task-not-cancelable'],
    )
    async def test_active_task_cancel_declined_by_executor_keeps_task_running(
        self,
        active_task: ActiveTask,
        agent_executor: Mock,
        request_context: Mock,
        task_manager: Mock,
        declined_error: Exception,
    ) -> None:
        """An executor that declines cancel() must not have its task failed or stopped."""
        stop_event = asyncio.Event()

        async def execute_mock(req: RequestContext, q: EventQueue) -> None:
            await stop_event.wait()

        agent_executor.execute = AsyncMock(side_effect=execute_mock)
        agent_executor.cancel = AsyncMock(side_effect=declined_error)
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
        await asyncio.sleep(0.1)

        with (
            patch.object(
                active_task._event_queue_agent,
                'enqueue_event',
                wraps=active_task._event_queue_agent.enqueue_event,
            ) as enqueue_spy,
            pytest.raises(type(declined_error)),
        ):
            await active_task.cancel(request_context)

        failed_writes = [
            call.args[0]
            for call in enqueue_spy.await_args_list
            if isinstance(call.args[0], TaskStatusUpdateEvent)
            and call.args[0].status.state == TaskState.TASK_STATE_FAILED
        ]
        assert failed_writes == []
        await asyncio.sleep(0.05)
        assert active_task._producer_task is not None
        assert not active_task._producer_task.done()
        assert not active_task.is_finished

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
        consumer._ack_pending = True  # as run() does after a dequeue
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


@pytest.mark.timeout(10)
@pytest.mark.asyncio
@pytest.mark.parametrize('evicted', [True, False], ids=['evicted', 'keeps-up'])
async def test_evicted_subscriber_gets_an_error_not_a_normal_end(evicted):
    """A dropped subscriber can tell the cut from the end of the stream.

    Both cases end in `QueueShutDown` on the tapped sink. Only the evicted one
    lost events, so only that one must raise.
    """
    release = asyncio.Event()

    async def execute(context, event_queue):
        await event_queue.enqueue_event(
            Task(
                id='task',
                context_id='ctx',
                status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
            )
        )
        await release.wait()
        for state in (
            TaskState.TASK_STATE_WORKING,
            TaskState.TASK_STATE_WORKING,
            TaskState.TASK_STATE_WORKING,
            TaskState.TASK_STATE_COMPLETED,
        ):
            await event_queue.enqueue_event(
                TaskStatusUpdateEvent(
                    task_id='task',
                    context_id='ctx',
                    status=TaskStatus(state=state),
                )
            )

    executor = Mock(spec=AgentExecutor)
    executor.execute = AsyncMock(side_effect=execute)
    context = ServerCallContext()
    active_task = ActiveTask(
        agent_executor=executor,
        task_id='task',
        task_manager=TaskManager(
            task_store=InMemoryTaskStore(),
            context=context,
            task_id='task',
            context_id='ctx',
            initial_message=None,
        ),
    )
    await active_task.start(context, create_task_if_missing=True)

    source = active_task._event_queue_subscribers
    real_tap = source.tap
    if evicted:
        source.tap = lambda **kwargs: real_tap(
            **{**kwargs, 'max_queue_size': 2}
        )

    stream = active_task.subscribe(
        request=RequestContext(context, task_id='task', context_id='ctx')
    )
    states = [(await stream.__anext__()).status.state]
    release.set()
    # Not reading while the agent finishes its turn.
    await active_task._is_finished.wait()
    await source.test_only_join_incoming_queue()

    if evicted:
        with pytest.raises(InternalError, match='fell too far behind'):
            async for event in stream:
                states.append(event.status.state)
        assert TaskState.TASK_STATE_COMPLETED not in states
    else:
        async for event in stream:
            states.append(event.status.state)
        assert states[-1] == TaskState.TASK_STATE_COMPLETED
    assert (await active_task.get_task()).status.state == (
        TaskState.TASK_STATE_COMPLETED
    )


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


@pytest.mark.asyncio
@pytest.mark.parametrize('queued_behind', [0, 1])
async def test_active_task_teardown_cancel_during_store_save_does_not_hang(
    queued_behind: int,
) -> None:
    """Producer then consumer cancelled while the consumer is in a store save."""
    in_save = asyncio.Event()

    class BlockingStore(InMemoryTaskStore):
        async def save(self, task: Task, context: ServerCallContext) -> None:
            in_save.set()
            await asyncio.Event().wait()

    class Executor(AgentExecutor):
        async def execute(
            self, context: RequestContext, event_queue: BaseEventQueue
        ) -> None:
            for _ in range(1 + queued_behind):
                await event_queue.enqueue_event(
                    Task(
                        id=context.task_id,
                        context_id=context.context_id,
                        status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
                    )
                )
            await asyncio.Event().wait()

        async def cancel(
            self, context: RequestContext, event_queue: BaseEventQueue
        ) -> None:
            return None

    call_context = ServerCallContext()
    task_manager = TaskManager(
        task_id='task-id',
        context_id='context-id',
        task_store=BlockingStore(),
        initial_message=None,
        context=call_context,
    )
    active_task = ActiveTask(
        agent_executor=Executor(),
        task_id='task-id',
        task_manager=task_manager,
        push_sender=Mock(spec=PushNotificationSender),
    )
    request_context = Mock(spec=RequestContext)
    request_context.message = None
    request_context.task_id = 'task-id'
    request_context.context_id = 'context-id'
    await active_task.enqueue_request(request_context)
    await active_task.start(
        call_context=call_context, create_task_if_missing=True
    )
    await asyncio.wait_for(in_save.wait(), timeout=2)

    producer = active_task._producer_task
    consumer = active_task._consumer_task
    assert producer is not None and consumer is not None
    # The order asyncio.run() teardown can hit: the producer reaches its
    # graceful close first, then the consumer is cancelled inside the save.
    producer.cancel()
    agent_queue = active_task._event_queue_agent
    for _ in range(100):
        if agent_queue._default_sink not in agent_queue._sinks:
            break
        await asyncio.sleep(0)
    assert agent_queue._default_sink not in agent_queue._sinks
    consumer.cancel()

    _, pending = await asyncio.wait({producer, consumer}, timeout=2)
    for task in pending:
        task.cancel()
    assert not pending
