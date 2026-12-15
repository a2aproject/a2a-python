import asyncio
import contextlib
import logging

from typing import cast
from unittest.mock import AsyncMock, Mock, patch

import pytest
import pytest_asyncio

from a2a.server.agent_execution.active_task import ActiveTask, EventConsumer
from a2a.server.agent_execution.agent_executor import AgentExecutor
from a2a.server.agent_execution.context import RequestContext
from a2a.server.context import ServerCallContext
from a2a.server.events.event_queue_v2 import EventQueueSource as EventQueue
from a2a.server.tasks.push_notification_sender import PushNotificationSender
from a2a.server.tasks.task_manager import TaskManager
from a2a.types.a2a_pb2 import (
    CancelTaskRequest,
    Message,
    Task,
    TaskMessageUpdateEvent,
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
    async def test_subscriber_cancelled_while_waiting_ends_its_use(
        self,
        active_task: ActiveTask,
    ) -> None:
        """Otherwise the task would never be released while idle."""
        assert active_task.try_use()
        await active_task._lock.acquire()
        subscriber = asyncio.create_task(
            anext(
                active_task.subscribe(in_use=True, context=ServerCallContext())
            )
        )
        await asyncio.sleep(0)
        subscriber.cancel()
        with pytest.raises(asyncio.CancelledError):
            await subscriber
        active_task._lock.release()

        assert active_task._pending_users == 0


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
    """A message update already in the snapshot is not sent again; a later one is."""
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

    def update(text: str, generation: int) -> TaskMessageUpdateEvent:
        return TaskMessageUpdateEvent(
            task_id='test-task-id',
            message=Message(message_id=text),
            generation=generation,
        )

    events = await active_task.attach(
        include_initial_task=True,
        context=ServerCallContext(protocol_version='1.1'),
    )
    try:
        snapshot = await anext(events)
        assert isinstance(snapshot, Task)
        for event in (update('covered', 3), update('later', 4)):
            await active_task._event_queue_subscribers.enqueue_event(
                (event, None)  # type: ignore[arg-type]
            )
        following = await asyncio.wait_for(anext(events), timeout=2)
    finally:
        await events.aclose()

    assert isinstance(following, TaskMessageUpdateEvent)
    assert following.message.message_id == 'later'
    assert following.generation == 4


@pytest.mark.timeout(5)
@pytest.mark.asyncio
@pytest.mark.parametrize('method', ['subscribe', 'attach'])
async def test_subscribe_without_context_withholds_message_update(
    method: str,
):
    """Without a context, subscribe and attach work and stream as for 1.0."""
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

    if method == 'subscribe':
        events = active_task.subscribe(include_initial_task=True)
    else:
        events = await active_task.attach(include_initial_task=True)
    try:
        snapshot = await anext(events)
        assert isinstance(snapshot, Task)
        for event in (
            TaskMessageUpdateEvent(
                task_id='test-task-id',
                message=Message(message_id='m'),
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
        following = await asyncio.wait_for(anext(events), timeout=2)
    finally:
        await events.aclose()

    assert isinstance(following, TaskStatusUpdateEvent)
    assert following.generation == 5


@pytest.mark.timeout(5)
@pytest.mark.asyncio
@pytest.mark.parametrize('method', ['subscribe', 'attach'])
@pytest.mark.parametrize(
    ('make_call_context', 'sees_update'),
    [
        (ServerCallContext, False),
        (lambda: ServerCallContext(protocol_version='1.0'), False),
        (lambda: ServerCallContext(protocol_version='1.1'), True),
    ],
    ids=['undeclared', '1.0', '1.1'],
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
                task_id='test-task-id',
                message=Message(message_id='m'),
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


@pytest.mark.timeout(5)
@pytest.mark.asyncio
async def test_release_if_idle_does_not_release_with_unfinished_turn() -> None:
    """release_if_idle must not close ActiveTask during producer lock handoff."""
    from a2a.server.tasks.inmemory_task_store import InMemoryTaskStore
    from a2a.server.tasks.task_manager import TaskManager

    store = InMemoryTaskStore()
    tm = TaskManager(
        task_id='t-race',
        context_id='c-race',
        task_store=store,
        initial_message=None,
        context=ServerCallContext(),
    )
    started = asyncio.Event()
    release_exec = asyncio.Event()
    calls = 0

    class Executor:
        async def execute(self, ctx, q):
            nonlocal calls
            calls += 1
            started.set()
            await release_exec.wait()
            await q.enqueue_event(
                Task(
                    id='t-race',
                    context_id='c-race',
                    status=TaskStatus(
                        state=TaskState.TASK_STATE_INPUT_REQUIRED
                    ),
                )
            )

        async def cancel(self, ctx, q):
            pass

    active = ActiveTask(
        agent_executor=Executor(),  # ty: ignore[invalid-argument-type]
        task_id='t-race',
        task_manager=tm,
    )
    await active.start(ServerCallContext(), create_task_if_missing=True)
    try:
        # Hold _request_lock so a queued turn gets dequeued by producer and
        # parks on _request_lock.acquire() with an empty _request_queue.
        await active._request_lock.acquire()
        req = RequestContext(
            call_context=ServerCallContext(),
            task_id='t-race',
            context_id='c-race',
        )
        # Simulate subscribe incrementing _unfinished_turns and enqueueing.
        await active.enqueue_request(req)
        active._unfinished_turns += 1
        # Wait until producer has dequeued the item and is waiting on lock.
        for _ in range(50):
            if active._request_queue.empty():
                break
            await asyncio.sleep(0.01)
        assert active._request_queue.empty()
        # Release lock: the exact race window where queue is empty and lock is
        # unlocked before producer resumes!
        active._request_lock.release()
        await active.release_if_idle()
        assert not active.is_finished
        assert not active._released
        await asyncio.wait_for(started.wait(), 2)
        release_exec.set()
    finally:
        await active.aclose()


@pytest.mark.timeout(5)
@pytest.mark.asyncio
@pytest.mark.parametrize(
    'turn_ended_error',
    ['claim_lost', 'transient_db'],
)
async def test_turn_ended_error_does_not_overwrite_input_required_to_failed(
    turn_ended_error: str,
) -> None:
    """ClaimLostError or transient DB blip in turn_ended must keep INPUT_REQUIRED."""
    from a2a.server.cluster.work_queue import ClaimLostError, TaskClaim
    from a2a.server.tasks.inmemory_task_store import InMemoryTaskStore
    from a2a.server.tasks.task_manager import TaskManager

    class FaultyClaim(TaskClaim):
        def hold(self, on_lost):
            self._on_lost = on_lost

        async def release(self, on_lost):
            pass

        async def turn_started(self):
            pass

        async def turn_ended(self):
            if turn_ended_error == 'claim_lost':
                raise ClaimLostError('t-inp')
            raise RuntimeError('transient db error')

    store = InMemoryTaskStore()
    tm = TaskManager(
        task_id='t-inp',
        context_id='c-inp',
        task_store=store,
        initial_message=None,
        context=ServerCallContext(),
    )

    class InputExecutor:
        async def execute(self, ctx, q):
            await q.enqueue_event(
                Task(
                    id='t-inp',
                    context_id='c-inp',
                    status=TaskStatus(
                        state=TaskState.TASK_STATE_INPUT_REQUIRED
                    ),
                )
            )

        async def cancel(self, ctx, q):
            pass

    active = ActiveTask(
        agent_executor=InputExecutor(),  # ty: ignore[invalid-argument-type]
        task_id='t-inp',
        task_manager=tm,
        claim=FaultyClaim(),
    )
    await active.start(ServerCallContext(), create_task_if_missing=True)
    req = RequestContext(
        call_context=ServerCallContext(),
        task_id='t-inp',
        context_id='c-inp',
    )
    with contextlib.suppress(ClaimLostError):
        async for _ in active.subscribe(
            request=req, context=ServerCallContext()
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
    from a2a.server.cluster.work_queue import ClaimLostError, TaskClaim
    from a2a.server.tasks.inmemory_task_store import InMemoryTaskStore
    from a2a.server.tasks.task_manager import TaskManager

    class FencedClaim(TaskClaim):
        def __init__(self) -> None:
            self.active = True

        def hold(self, on_lost):
            pass

        async def release(self, on_lost):
            pass

        async def turn_started(self):
            pass

        async def turn_ended(self):
            pass

        async def ensure_active(self):
            if not self.active:
                raise ClaimLostError('t-fence')

    claim = FencedClaim()
    store = InMemoryTaskStore()
    tm = TaskManager(
        task_id='t-fence',
        context_id='c-fence',
        task_store=store,
        initial_message=None,
        context=ServerCallContext(),
    )

    class TwoStepExecutor:
        async def execute(self, ctx, q):
            await q.enqueue_event(
                Task(
                    id='t-fence',
                    context_id='c-fence',
                    status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
                )
            )
            # Fence the claim once the first write is saved.
            for _ in range(200):
                if await store.get('t-fence', ServerCallContext()) is not None:
                    break
                await asyncio.sleep(0.01)
            claim.active = False
            await q.enqueue_event(
                TaskStatusUpdateEvent(
                    task_id='t-fence',
                    context_id='c-fence',
                    status=TaskStatus(state=TaskState.TASK_STATE_COMPLETED),
                )
            )

        async def cancel(self, ctx, q):
            pass

    active = ActiveTask(
        agent_executor=TwoStepExecutor(),  # ty: ignore[invalid-argument-type]
        task_id='t-fence',
        task_manager=tm,
        claim=claim,
    )
    await active.start(ServerCallContext(), create_task_if_missing=True)
    req = RequestContext(
        call_context=ServerCallContext(),
        task_id='t-fence',
        context_id='c-fence',
    )
    with pytest.raises(ClaimLostError):
        async for _ in active.subscribe(
            request=req, context=ServerCallContext()
        ):
            pass
    await active.aclose()

    stored = await store.get('t-fence', ServerCallContext())
    assert stored is not None
    assert stored.status.state == TaskState.TASK_STATE_WORKING


@pytest.mark.timeout(5)
@pytest.mark.asyncio
async def test_cancel_fallback_stamps_timestamp_and_preserves_status_message() -> (
    None
):
    """Fallback CANCELED write stamps timestamp and moves prior status.message to history."""
    from a2a.server.tasks.inmemory_task_store import InMemoryTaskStore
    from a2a.server.tasks.task_manager import TaskManager
    from a2a.types.a2a_pb2 import Part, Role

    store = InMemoryTaskStore()
    prior_msg = Message(
        message_id='agent-prompt',
        role=Role.ROLE_AGENT,
        parts=[Part(text='need more info')],
    )
    await store.save(
        Task(
            id='t-can',
            context_id='c-can',
            status=TaskStatus(
                state=TaskState.TASK_STATE_INPUT_REQUIRED,
                message=prior_msg,
            ),
        ),
        ServerCallContext(),
    )
    tm = TaskManager(
        task_id='t-can',
        context_id='c-can',
        task_store=store,
        initial_message=None,
        context=ServerCallContext(),
    )

    class NoopExecutor:
        async def execute(self, ctx, q):
            pass

        async def cancel(self, ctx, q):
            pass

    active = ActiveTask(
        agent_executor=NoopExecutor(),  # ty: ignore[invalid-argument-type]
        task_id='t-can',
        task_manager=tm,
    )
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
    from a2a.server.agent_execution.active_task_registry import (
        ActiveTaskRegistry,
    )
    from a2a.server.tasks.inmemory_task_store import InMemoryTaskStore
    from a2a.server.tasks.task_manager import TaskManager

    class NoopExecutor:
        async def execute(self, ctx, q):
            pass

        async def cancel(self, ctx, q):
            pass

    store = InMemoryTaskStore()
    registry = ActiveTaskRegistry(
        NoopExecutor(),  # ty: ignore[invalid-argument-type]
        store,
        None,
        None,
        5.0,
        None,
        None,
    )
    tm = TaskManager(
        task_id='t-depr',
        context_id='c-depr',
        task_store=store,
        initial_message=None,
        context=ServerCallContext(),
    )
    active = ActiveTask(
        NoopExecutor(),  # ty: ignore[invalid-argument-type]
        't-depr',
        tm,
        None,
        None,
        None,
        5.0,
    )
    with pytest.warns(DeprecationWarning, match='schedule_idle_release'):
        active.schedule_idle_release()
    with pytest.warns(DeprecationWarning, match='cancel_idle_release'):
        active.cancel_idle_release()
    assert not active.is_finished
    await active.aclose()
    await registry.aclose()


@pytest.mark.timeout(5)
@pytest.mark.asyncio
@pytest.mark.parametrize('tracks_generations', [True, False])
async def test_cancel_close_out_falls_back_to_locking_update_when_cas_loses(
    tracks_generations: bool,
) -> None:
    """When CAS save keeps conflicting, ActiveTask.cancel falls back to store.update()
    without writing FAILED and delivers all notifications."""
    from a2a.plugins.base import TaskObserverPlugin
    from a2a.plugins.manager import SequentialPluginManager
    from a2a.plugins.types import TaskEventInfo
    from a2a.server.cluster import (
        ConcurrentTaskModificationError,
        StoredTask,
        TaskEventStream,
        TaskVersion,
        VersionedEvent,
        VersionedTaskStore,
    )
    from a2a.server.tasks.push_notification_sender import PushNotificationSender
    from a2a.server.tasks.task_change_notifier import TaskChangeNotifier
    from a2a.server.tasks.task_manager import TaskManager
    from a2a.types.a2a_pb2 import ListTasksResponse, Part, Role

    class _AlwaysConflictSaveStore(VersionedTaskStore):
        def __init__(self, initial: Task) -> None:
            self._task = Task()
            self._task.CopyFrom(initial)
            self._version = 1
            self.update_calls = 0

        @property
        def tracks_generations(self) -> bool:
            return tracks_generations

        async def save(
            self,
            task: Task,
            *,
            event,
            prev,
            prev_version: TaskVersion,
            context: ServerCallContext,
        ) -> TaskVersion:
            raise ConcurrentTaskModificationError(task.id)

        async def update(
            self, task_id: str, change, *, context: ServerCallContext
        ) -> StoredTask | None:
            self.update_calls += 1
            copy = Task()
            copy.CopyFrom(self._task)
            event = change(copy)
            if event is None:
                return StoredTask(copy, TaskVersion(self._version))
            self._task = copy
            self._version += 1
            return StoredTask(copy, TaskVersion(self._version))

        async def get(
            self, task_id: str, context: ServerCallContext
        ) -> StoredTask | None:
            copy = Task()
            copy.CopyFrom(self._task)
            return StoredTask(copy, TaskVersion(self._version))

        async def list(self, params, context):
            return ListTasksResponse()

        async def delete(self, task_id: str, context: ServerCallContext):
            pass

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
            self.published.append(event)

        async def subscribe(self, task_id: str, *, after: TaskVersion):
            if False:
                yield VersionedEvent(event=Task(), version=after)

        async def destroy(self, task_id: str) -> None:
            pass

    class _RecordingPush(PushNotificationSender):
        def __init__(self) -> None:
            self.events: list[tuple[str, object]] = []

        async def send_notification(self, task_id: str, event) -> None:
            self.events.append((task_id, event))

    class _RecordingPlugin(TaskObserverPlugin):
        name = 'rec'

        def __init__(self) -> None:
            self.infos: list[TaskEventInfo] = []

        async def on_task_event(self, info: TaskEventInfo) -> None:
            self.infos.append(info)

    class _NoopExecutor:
        async def execute(self, ctx, q):
            pass

        async def cancel(self, ctx, q):
            pass

    initial = Task(
        id='t-busy',
        context_id='c-busy',
        generation=3 if tracks_generations else 0,
        status=TaskStatus(
            state=TaskState.TASK_STATE_WORKING,
            message=Message(
                message_id='m-status',
                role=Role.ROLE_AGENT,
                parts=[Part(text='working')],
            ),
        ),
    )
    store = _AlwaysConflictSaveStore(initial)
    stream = _RecordingStream()
    push = _RecordingPush()
    plugin = _RecordingPlugin()
    notifier = TaskChangeNotifier()
    tm = TaskManager(
        task_id='t-busy',
        context_id='c-busy',
        task_store=store,
        initial_message=None,
        context=ServerCallContext(),
        plugins=SequentialPluginManager(plugin),
        change_notifier=notifier,
    )
    active = ActiveTask(
        agent_executor=_NoopExecutor(),  # ty: ignore[invalid-argument-type]
        task_id='t-busy',
        task_manager=tm,
        push_sender=push,
        event_stream=stream,
    )
    await active.start(ServerCallContext(), create_task_if_missing=False)
    try:
        with notifier.watch('t-busy') as changed:
            cancelled = await active.cancel(ServerCallContext())
            assert changed.is_set()
    finally:
        await active.aclose()

    expected_gen = 4 if tracks_generations else 0
    assert store.update_calls == 1
    assert cancelled.status.state == TaskState.TASK_STATE_CANCELED
    assert cancelled.generation == expected_gen
    assert [m.message_id for m in cancelled.history] == ['m-status']
    assert len(stream.published) == 1
    assert isinstance(stream.published[0].event, TaskStatusUpdateEvent)
    assert (
        stream.published[0].event.status.state == TaskState.TASK_STATE_CANCELED
    )
    assert stream.published[0].event.generation == expected_gen
    assert len(push.events) == 1
    assert push.events[0][0] == 't-busy'
    assert len(plugin.infos) == 1
    assert plugin.infos[0].from_state == TaskState.TASK_STATE_WORKING
    assert plugin.infos[0].to_state == TaskState.TASK_STATE_CANCELED
    assert plugin.infos[0].task.generation == expected_gen


@pytest.mark.timeout(5)
@pytest.mark.asyncio
async def test_cancel_with_slow_subscriber_returns_and_releases_claim() -> None:
    """A slow subscriber must not block cancel(), turn_ended(), or claim release,
    while reading subscribers still receive every buffered event including CANCELED."""
    from a2a.server.cluster.work_queue import TaskClaim
    from a2a.server.tasks.inmemory_task_store import InMemoryTaskStore
    from a2a.server.tasks.task_manager import TaskManager

    class _TrackingClaim(TaskClaim):
        def __init__(self) -> None:
            self.turn_ended_event = asyncio.Event()
            self.released_event = asyncio.Event()

        def hold(self, on_lost):
            pass

        async def release(self, on_lost):
            self.released_event.set()

        async def turn_started(self):
            pass

        async def turn_ended(self):
            self.turn_ended_event.set()

    working_gate = asyncio.Event()
    never = asyncio.Event()

    class _WorkingExecutor:
        async def execute(self, ctx, q):
            await q.enqueue_event(
                Task(
                    id='t-slow',
                    context_id='c-slow',
                    status=TaskStatus(state=TaskState.TASK_STATE_SUBMITTED),
                )
            )
            await working_gate.wait()
            await q.enqueue_event(
                TaskStatusUpdateEvent(
                    task_id='t-slow',
                    context_id='c-slow',
                    status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
                )
            )
            await never.wait()

        async def cancel(self, ctx, q):
            pass

    store = InMemoryTaskStore()
    claim = _TrackingClaim()
    tm = TaskManager(
        task_id='t-slow',
        context_id='c-slow',
        task_store=store,
        initial_message=None,
        context=ServerCallContext(),
    )
    active = ActiveTask(
        agent_executor=_WorkingExecutor(),  # ty: ignore[invalid-argument-type]
        task_id='t-slow',
        task_manager=tm,
        claim=claim,
    )
    await active.start(ServerCallContext(), create_task_if_missing=True)
    req = RequestContext(
        call_context=ServerCallContext(),
        task_id='t-slow',
        context_id='c-slow',
    )
    slow_sub = active.subscribe(request=req)
    fast_sub = active.subscribe(include_initial_task=True)
    try:
        # Both subscribers read the initial Task; slow_sub then stops reading.
        first_slow = await asyncio.wait_for(anext(slow_sub), timeout=2.0)
        assert isinstance(first_slow, Task)
        first_fast = await asyncio.wait_for(anext(fast_sub), timeout=2.0)
        assert isinstance(first_fast, Task)
        # Emit WORKING while slow_sub is paused; fast_sub observes it, proving
        # it has been dispatched to slow_sub's sink too.
        working_gate.set()
        working_fast = await asyncio.wait_for(anext(fast_sub), timeout=2.0)
        assert isinstance(working_fast, TaskStatusUpdateEvent)
        assert working_fast.status.state == TaskState.TASK_STATE_WORKING

        cancelled = await asyncio.wait_for(
            active.cancel(ServerCallContext()), timeout=2.0
        )
        assert cancelled.status.state == TaskState.TASK_STATE_CANCELED

        # Neither turn_ended nor claim release may wait for slow_sub to drain or close.
        await asyncio.wait_for(claim.turn_ended_event.wait(), timeout=2.0)
        await asyncio.wait_for(claim.released_event.wait(), timeout=2.0)

        # Reading subscriber receives the final CANCELED event and ends cleanly.
        fast_remaining = [e async for e in fast_sub]
        assert len(fast_remaining) == 1
        assert isinstance(fast_remaining[0], TaskStatusUpdateEvent)
        assert fast_remaining[0].status.state == TaskState.TASK_STATE_CANCELED

        # If slow_sub later resumes, it still receives every buffered event.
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
    from a2a.server.cluster.work_queue import TaskClaim
    from a2a.server.tasks.inmemory_task_store import InMemoryTaskStore
    from a2a.server.tasks.task_manager import TaskManager

    class _TrackingClaim(TaskClaim):
        def __init__(self) -> None:
            self.released_event = asyncio.Event()

        def hold(self, on_lost):
            pass

        async def release(self, on_lost):
            self.released_event.set()

        async def turn_started(self):
            pass

        async def turn_ended(self):
            pass

    class _SyncRaiseCancel:
        async def execute(self, ctx, q):
            pass

        async def cancel(self, ctx, q):
            raise UnsupportedOperationError('no')

    store = InMemoryTaskStore()
    await store.save(
        Task(
            id='t-imm-cancel',
            context_id='c-imm-cancel',
            status=TaskStatus(state=TaskState.TASK_STATE_INPUT_REQUIRED),
        ),
        ServerCallContext(),
    )
    tm = TaskManager(
        task_id='t-imm-cancel',
        context_id='c-imm-cancel',
        task_store=store,
        initial_message=None,
        context=ServerCallContext(),
    )
    cleaned_event = asyncio.Event()
    claim = _TrackingClaim()
    active = ActiveTask(
        agent_executor=_SyncRaiseCancel(),  # ty: ignore[invalid-argument-type]
        task_id='t-imm-cancel',
        task_manager=tm,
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
    from a2a.server.cluster import (
        ConcurrentTaskModificationError,
        StoredTask,
        TaskVersion,
        VersionedTaskStore,
    )
    from a2a.server.cluster.work_queue import TaskClaim
    from a2a.server.tasks.task_manager import TaskManager
    from a2a.types.a2a_pb2 import ListTasksResponse

    class _ControlledStore(VersionedTaskStore):
        def __init__(self) -> None:
            self._task: Task | None = None
            self._version = 0
            self.working_saved = asyncio.Event()
            self.conflict_all = False

        async def save(
            self,
            task: Task,
            *,
            event,
            prev,
            prev_version: TaskVersion,
            context: ServerCallContext,
        ) -> TaskVersion:
            if self.conflict_all:
                raise ConcurrentTaskModificationError(task.id)
            copy = Task()
            copy.CopyFrom(task)
            self._task = copy
            self._version += 1
            if copy.status.state == TaskState.TASK_STATE_WORKING:
                self.working_saved.set()
            return TaskVersion(self._version)

        async def update(
            self, task_id: str, change, *, context: ServerCallContext
        ) -> StoredTask | None:
            if self.conflict_all:
                raise ConcurrentTaskModificationError(task_id)
            if self._task is None:
                return None
            copy = Task()
            copy.CopyFrom(self._task)
            ev = change(copy)
            if ev is None:
                return StoredTask(copy, TaskVersion(self._version))
            self._task = copy
            self._version += 1
            return StoredTask(copy, TaskVersion(self._version))

        async def get(
            self, task_id: str, context: ServerCallContext
        ) -> StoredTask | None:
            if self._task is None or self._task.id != task_id:
                return None
            copy = Task()
            copy.CopyFrom(self._task)
            return StoredTask(copy, TaskVersion(self._version))

        async def list(self, params, context):
            return ListTasksResponse()

        async def delete(self, task_id: str, context: ServerCallContext):
            pass

    claim_events: list[str] = []

    class _TrackingClaim(TaskClaim):
        def hold(self, on_lost):
            pass

        async def release(self, on_lost):
            claim_events.append('release')

        async def turn_started(self):
            claim_events.append('turn_started')

        async def turn_ended(self):
            claim_events.append('turn_ended')

    never = asyncio.Event()

    class _WorkingExecutor:
        async def execute(self, ctx, q):
            await q.enqueue_event(
                Task(
                    id='t-unwritten',
                    context_id='c-unwritten',
                    status=TaskStatus(state=TaskState.TASK_STATE_SUBMITTED),
                )
            )
            await q.enqueue_event(
                TaskStatusUpdateEvent(
                    task_id='t-unwritten',
                    context_id='c-unwritten',
                    status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
                )
            )
            await never.wait()

        async def cancel(self, ctx, q):
            pass

    store = _ControlledStore()
    claim = _TrackingClaim()
    tm = TaskManager(
        task_id='t-unwritten',
        context_id='c-unwritten',
        task_store=store,
        initial_message=None,
        context=ServerCallContext(),
    )
    active = ActiveTask(
        agent_executor=_WorkingExecutor(),  # ty: ignore[invalid-argument-type]
        task_id='t-unwritten',
        task_manager=tm,
        claim=claim,
    )
    await active.start(ServerCallContext(), create_task_if_missing=True)
    req = RequestContext(
        call_context=ServerCallContext(),
        task_id='t-unwritten',
        context_id='c-unwritten',
    )
    sub = active.subscribe(request=req)
    stream_states: list[TaskState] = []

    async def _drain() -> None:
        async for ev in sub:
            if isinstance(ev, Task | TaskStatusUpdateEvent):
                stream_states.append(ev.status.state)

    drainer = asyncio.create_task(_drain())
    try:
        await asyncio.wait_for(store.working_saved.wait(), timeout=2.0)
        store.conflict_all = True

        with pytest.raises(InternalError, match='concurrent modifications'):
            await active.cancel(ServerCallContext())

        await asyncio.wait_for(drainer, timeout=2.0)
        stored = await store.get('t-unwritten', ServerCallContext())
        assert stored is not None
        assert stored.task.status.state == TaskState.TASK_STATE_WORKING
        assert claim_events == ['turn_started', 'release']
        assert TaskState.TASK_STATE_WORKING in stream_states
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
    from a2a.server.cluster import (
        ConcurrentTaskModificationError,
        StoredTask,
        TaskVersion,
        VersionedTaskStore,
    )
    from a2a.server.tasks.task_manager import TaskManager
    from a2a.types.a2a_pb2 import ListTasksResponse

    error_to_raise: Exception = (
        ConcurrentTaskModificationError('executor raised conflict')
        if agent_error_kind == 'concurrent_error'
        else RuntimeError('agent boom')
    )

    working_first_save_entered = asyncio.Event()
    working_second_save_entered = asyncio.Event()
    allow_working_conflict = asyncio.Event()
    cancel_entered = asyncio.Event()
    allow_cancel_return = asyncio.Event()

    class _GatedConflictStore(VersionedTaskStore):
        def __init__(self) -> None:
            self._task: Task | None = None
            self._version = 0
            self.submitted_saved = asyncio.Event()
            self.conflict_working = False
            self._working_attempts = 0

        async def save(
            self,
            task: Task,
            *,
            event,
            prev,
            prev_version: TaskVersion,
            context: ServerCallContext,
        ) -> TaskVersion:
            if (
                self.conflict_working
                and task.status.state == TaskState.TASK_STATE_WORKING
            ):
                self._working_attempts += 1
                working_first_save_entered.set()
                await allow_working_conflict.wait()
                if self._working_attempts >= 2:
                    working_second_save_entered.set()
                raise ConcurrentTaskModificationError(task.id)
            copy = Task()
            copy.CopyFrom(task)
            self._task = copy
            self._version += 1
            if copy.status.state == TaskState.TASK_STATE_SUBMITTED:
                self.submitted_saved.set()
            return TaskVersion(self._version)

        async def get(
            self, task_id: str, context: ServerCallContext
        ) -> StoredTask | None:
            if self._task is None or self._task.id != task_id:
                return None
            copy = Task()
            copy.CopyFrom(self._task)
            return StoredTask(copy, TaskVersion(self._version))

        async def list(self, params, context):
            return ListTasksResponse()

        async def delete(self, task_id: str, context: ServerCallContext):
            pass

    emit_working_and_fail = asyncio.Event()

    class _FailingExecutor:
        async def execute(self, ctx, q):
            await q.enqueue_event(
                Task(
                    id='t-fail-cancel',
                    context_id='c-fail-cancel',
                    status=TaskStatus(state=TaskState.TASK_STATE_SUBMITTED),
                )
            )
            await emit_working_and_fail.wait()
            await q.enqueue_event(
                TaskStatusUpdateEvent(
                    task_id='t-fail-cancel',
                    context_id='c-fail-cancel',
                    status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
                )
            )
            raise error_to_raise

        async def cancel(self, ctx, q):
            cancel_entered.set()
            await allow_cancel_return.wait()

    store = _GatedConflictStore()
    tm = TaskManager(
        task_id='t-fail-cancel',
        context_id='c-fail-cancel',
        task_store=store,
        initial_message=None,
        context=ServerCallContext(),
    )
    active = ActiveTask(
        agent_executor=_FailingExecutor(),  # ty: ignore[invalid-argument-type]
        task_id='t-fail-cancel',
        task_manager=tm,
    )
    await active.start(ServerCallContext(), create_task_if_missing=True)
    req = RequestContext(
        call_context=ServerCallContext(),
        task_id='t-fail-cancel',
        context_id='c-fail-cancel',
    )
    sub = active.subscribe(request=req)

    async def _drain() -> None:
        async for _ in sub:
            pass

    drainer = asyncio.create_task(_drain())
    cancel_task: asyncio.Task[Task] | None = None
    try:
        await asyncio.wait_for(store.submitted_saved.wait(), timeout=2.0)
        store.conflict_working = True
        # Enqueue WORKING followed immediately by the producer raising.
        emit_working_and_fail.set()
        await asyncio.wait_for(working_first_save_entered.wait(), timeout=2.0)

        # Start cancel so _cancelling is True before the WORKING conflict resolves.
        cancel_task = asyncio.create_task(active.cancel(ServerCallContext()))
        await asyncio.wait_for(cancel_entered.wait(), timeout=2.0)
        allow_working_conflict.set()
        await asyncio.wait_for(working_second_save_entered.wait(), timeout=2.0)
        allow_cancel_return.set()

        # The subscriber must still receive the producer's genuine exception.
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
async def test_lock_ending_use_cancel_while_waiting_releases_idle_task_and_claim() -> (
    None
):
    """Cancelling a caller waiting on `_lock.acquire()` inside
    `_lock_ending_use(in_use=True)` must not leak the ActiveTask or its claim."""
    from a2a.server.agent_execution.active_task_registry import (
        ActiveTaskRegistry,
    )
    from a2a.server.cluster.work_queue import TaskClaim
    from a2a.server.tasks.inmemory_task_store import InMemoryTaskStore

    class _TrackClaim(TaskClaim):
        def __init__(self) -> None:
            self.released = 0
            self.released_event = asyncio.Event()

        def hold(self, on_lost) -> None:
            del on_lost

        async def release(self, on_lost) -> None:
            del on_lost
            self.released += 1
            self.released_event.set()

        async def turn_started(self) -> None:
            return None

        async def turn_ended(self) -> None:
            return None

    class _NoopAgent:
        async def execute(self, ctx, q) -> None:
            return None

        async def cancel(self, ctx, q) -> None:
            return None

    store = InMemoryTaskStore()
    tid = 'task-lock-cancel-idle'
    await store.save(
        Task(
            id=tid,
            context_id='ctx-1',
            status=TaskStatus(state=TaskState.TASK_STATE_INPUT_REQUIRED),
        ),
        ServerCallContext(),
    )
    claim = _TrackClaim()
    registry = ActiveTaskRegistry(
        agent_executor=_NoopAgent(),  # ty: ignore[invalid-argument-type]
        task_store=store,
    )
    try:
        active = await registry.get_or_create(
            tid, call_context=ServerCallContext(), claim=claim, in_use=True
        )
        await active._lock.acquire()
        waiting = asyncio.Event()
        orig_acquire = active._lock.acquire

        async def _signaling_acquire() -> bool:
            waiting.set()
            return await orig_acquire()

        active._lock.acquire = _signaling_acquire  # type: ignore[method-assign]
        sub = active.subscribe(include_initial_task=True, in_use=True)
        sub_task = asyncio.create_task(anext(sub))
        await asyncio.wait_for(waiting.wait(), timeout=2.0)

        active._lock.acquire = orig_acquire  # type: ignore[method-assign]
        sub_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await sub_task

        active._lock.release()
        await asyncio.wait_for(claim.released_event.wait(), timeout=2.0)
        await asyncio.wait_for(active._is_finished.wait(), timeout=2.0)
        for _ in range(50):
            if await registry.get(tid) is None:
                break
            await asyncio.sleep(0)

        assert active._pending_users == 0
        assert active.is_finished
        assert await registry.get(tid) is None
        assert claim.released == 1
    finally:
        await registry.aclose()


@pytest.mark.timeout(5)
@pytest.mark.asyncio
async def test_lock_ending_use_cancel_while_waiting_cleans_up_finished_task_and_preserves_busy_task() -> (
    None
):
    """Cancelled `_lock_ending_use(in_use=True)` cleans up an already-finished
    task and does not prematurely release a task with another subscriber."""
    from a2a.server.agent_execution.active_task_registry import (
        ActiveTaskRegistry,
    )
    from a2a.server.cluster.work_queue import TaskClaim
    from a2a.server.tasks.inmemory_task_store import InMemoryTaskStore

    class _TrackClaim(TaskClaim):
        def __init__(self) -> None:
            self.released = 0
            self.released_event = asyncio.Event()

        def hold(self, on_lost) -> None:
            del on_lost

        async def release(self, on_lost) -> None:
            del on_lost
            self.released += 1
            self.released_event.set()

        async def turn_started(self) -> None:
            return None

        async def turn_ended(self) -> None:
            return None

    class _NoopAgent:
        async def execute(self, ctx, q) -> None:
            return None

        async def cancel(self, ctx, q) -> None:
            return None

    store = InMemoryTaskStore()
    registry = ActiveTaskRegistry(
        agent_executor=_NoopAgent(),  # ty: ignore[invalid-argument-type]
        task_store=store,
    )
    try:
        # Case 1: busy task with an attached subscriber stays alive when a
        # second caller is cancelled waiting for `_lock`, then releases once
        # the real subscriber disconnects.
        tid_busy = 'task-lock-cancel-busy'
        await store.save(
            Task(
                id=tid_busy,
                context_id='ctx-1',
                status=TaskStatus(state=TaskState.TASK_STATE_INPUT_REQUIRED),
            ),
            ServerCallContext(),
        )
        busy_claim = _TrackClaim()
        active = await registry.get_or_create(
            tid_busy,
            call_context=ServerCallContext(),
            claim=busy_claim,
            in_use=True,
        )
        real_sub = active.subscribe(include_initial_task=True, in_use=True)
        initial = await asyncio.wait_for(anext(real_sub), timeout=2.0)
        assert isinstance(initial, Task)

        assert active.try_use()
        await active._lock.acquire()
        waiting = asyncio.Event()
        orig_acquire = active._lock.acquire

        async def _signaling_acquire() -> bool:
            waiting.set()
            return await orig_acquire()

        active._lock.acquire = _signaling_acquire  # type: ignore[method-assign]
        cancelled_sub = active.subscribe(include_initial_task=True, in_use=True)
        cancelled_task = asyncio.create_task(anext(cancelled_sub))
        await asyncio.wait_for(waiting.wait(), timeout=2.0)

        active._lock.acquire = orig_acquire  # type: ignore[method-assign]
        cancelled_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await cancelled_task
        active._lock.release()

        # Drain scheduled idle check and confirm the busy task is still live.
        if active._background_cleanups:
            await asyncio.gather(*list(active._background_cleanups))
        assert active._pending_users == 0
        assert not active.is_finished
        assert busy_claim.released == 0

        await real_sub.aclose()
        await asyncio.wait_for(busy_claim.released_event.wait(), timeout=2.0)
        assert active.is_finished
        assert busy_claim.released == 1

        # Case 2: task finishes while caller waits on `_lock` with `in_use=True`
        # and is cancelled; deferred cleanup still prunes registry and claim.
        tid_done = 'task-lock-cancel-done'
        await store.save(
            Task(
                id=tid_done,
                context_id='ctx-2',
                status=TaskStatus(state=TaskState.TASK_STATE_INPUT_REQUIRED),
            ),
            ServerCallContext(),
        )
        done_claim = _TrackClaim()
        active_done = await registry.get_or_create(
            tid_done,
            call_context=ServerCallContext(),
            claim=done_claim,
            in_use=True,
        )
        # Finish the task while pending_users=1 so consumer cleanup defers.
        active_done._is_finished.set()
        active_done._request_queue.shutdown(immediate=True)
        assert active_done._consumer_task is not None
        await asyncio.wait_for(active_done._consumer_task, timeout=2.0)
        assert done_claim.released == 0
        assert await registry.get(tid_done) is active_done

        await active_done._lock.acquire()
        waiting_done = asyncio.Event()
        orig_done_acquire = active_done._lock.acquire

        async def _signaling_done_acquire() -> bool:
            waiting_done.set()
            return await orig_done_acquire()

        active_done._lock.acquire = _signaling_done_acquire  # type: ignore[method-assign]
        sub_done = active_done.subscribe(include_initial_task=True, in_use=True)
        sub_done_task = asyncio.create_task(anext(sub_done))
        await asyncio.wait_for(waiting_done.wait(), timeout=2.0)

        active_done._lock.acquire = orig_done_acquire  # type: ignore[method-assign]
        sub_done_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await sub_done_task
        active_done._lock.release()

        await asyncio.wait_for(done_claim.released_event.wait(), timeout=2.0)
        for _ in range(50):
            if await registry.get(tid_done) is None:
                break
            await asyncio.sleep(0)
        assert active_done._pending_users == 0
        assert await registry.get(tid_done) is None
        assert done_claim.released == 1
    finally:
        await registry.aclose()


@pytest.mark.timeout(5)
@pytest.mark.asyncio
async def test_cancel_locking_close_out_returns_task_completed_meanwhile() -> (
    None
):
    """The cancel close-out returns a task another writer completed meanwhile,
    also when it falls back to the store's locking update()."""
    from a2a.server.cluster import (
        ConcurrentTaskModificationError,
        StoredTask,
        TaskVersion,
        VersionedTaskStore,
    )
    from a2a.server.tasks.task_manager import TaskManager
    from a2a.types.a2a_pb2 import ListTasksResponse

    class _CompletesBeforeUpdateStore(VersionedTaskStore):
        def __init__(self, initial: Task) -> None:
            self._task = Task()
            self._task.CopyFrom(initial)
            self._version = 1
            self.update_calls = 0

        async def save(
            self,
            task: Task,
            *,
            event,
            prev,
            prev_version: TaskVersion,
            context: ServerCallContext,
        ) -> TaskVersion:
            raise ConcurrentTaskModificationError(task.id)

        async def update(
            self, task_id: str, change, *, context: ServerCallContext
        ) -> StoredTask | None:
            self.update_calls += 1
            # The busy writer completes the task first.
            self._task.status.state = TaskState.TASK_STATE_COMPLETED
            self._version += 1
            copy = Task()
            copy.CopyFrom(self._task)
            assert change(copy) is None
            return StoredTask(copy, TaskVersion(self._version))

        async def get(
            self, task_id: str, context: ServerCallContext
        ) -> StoredTask | None:
            copy = Task()
            copy.CopyFrom(self._task)
            return StoredTask(copy, TaskVersion(self._version))

        async def list(self, params, context):
            return ListTasksResponse()

        async def delete(self, task_id: str, context: ServerCallContext):
            pass

    class _NoopExecutor:
        async def execute(self, ctx, q):
            pass

        async def cancel(self, ctx, q):
            pass

    store = _CompletesBeforeUpdateStore(
        Task(
            id='t-done',
            context_id='c-done',
            status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
        )
    )
    tm = TaskManager(
        task_id='t-done',
        context_id='c-done',
        task_store=store,
        initial_message=None,
        context=ServerCallContext(),
    )
    active = ActiveTask(
        agent_executor=_NoopExecutor(),  # ty: ignore[invalid-argument-type]
        task_id='t-done',
        task_manager=tm,
        push_sender=None,
    )
    await active.start(ServerCallContext(), create_task_if_missing=False)
    try:
        # The close-out step of cancel(), after every CAS save lost.
        async with active._write_lock:
            result = await active._close_out_cancelled()
    finally:
        await active.aclose()

    assert store.update_calls == 1
    assert result.status.state == TaskState.TASK_STATE_COMPLETED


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


class _LiveInvalidFirstEventThenWorkExecutor(
    _InvalidFirstEventThenWorkExecutor
):
    @property
    def supports_live_input(self) -> bool:
        return True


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

    executor = (
        _LiveInvalidFirstEventThenWorkExecutor()
        if live_input
        else _InvalidFirstEventThenWorkExecutor()
    )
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
@pytest.mark.parametrize('live_input', [False, True])
async def test_turn_running_is_kept_for_a_queued_turn(
    live_input: bool,
) -> None:
    from a2a.server.cluster.work_queue import TaskClaim
    from a2a.server.tasks import InMemoryTaskStore

    claim_events: list[str] = []

    class _RecordingClaim(TaskClaim):
        def hold(self, on_lost):  # noqa: ANN001
            pass

        async def release(self, on_lost):  # noqa: ANN001
            pass

        async def turn_started(self) -> None:
            claim_events.append('turn_started')

        async def turn_ended(self) -> None:
            claim_events.append('turn_ended')

    executor = _GatedTurnsExecutor()
    active = ActiveTask(
        agent_executor=executor,
        task_id='t-turns',
        task_manager=TaskManager(
            task_id='t-turns',
            context_id='c-turns',
            task_store=InMemoryTaskStore(),
            initial_message=None,
            context=ServerCallContext(),
        ),
        claim=_RecordingClaim(),
        live_input=live_input,
    )

    async def run_turn() -> None:
        request = RequestContext(
            call_context=ServerCallContext(),
            task_id='t-turns',
            context_id='c-turns',
        )
        async for _ in active.subscribe(request=request):
            pass

    await active.start(ServerCallContext(), create_task_if_missing=True)
    try:
        first = asyncio.create_task(run_turn())
        await asyncio.wait_for(executor.holding.wait(), timeout=10)
        second = asyncio.create_task(run_turn())

        async def second_turn_queued() -> None:
            while active._unfinished_turns < 2:  # noqa: ASYNC110
                await asyncio.sleep(0)

        await asyncio.wait_for(second_turn_queued(), timeout=10)
        executor.release.set()
        await asyncio.wait_for(asyncio.gather(first, second), timeout=10)
    finally:
        executor.release.set()
        await active.aclose()

    assert claim_events == ['turn_started', 'turn_started', 'turn_ended']


@pytest.mark.asyncio
async def test_finish_from_remote_ends_a_live_stream_with_a_status_event() -> (
    None
):
    from a2a.server.tasks import InMemoryTaskStore

    store = InMemoryTaskStore()
    executor = _GatedTurnsExecutor()
    active = ActiveTask(
        agent_executor=executor,
        task_id='t-turns',
        task_manager=TaskManager(
            task_id='t-turns',
            context_id='c-turns',
            task_store=store,
            initial_message=None,
            context=ServerCallContext(),
        ),
        live_input=True,
    )
    await active.start(ServerCallContext(), create_task_if_missing=True)
    first_turn = asyncio.create_task(
        _collect(
            active.subscribe(
                request=RequestContext(
                    call_context=ServerCallContext(),
                    task_id='t-turns',
                    context_id='c-turns',
                )
            )
        )
    )
    try:
        await asyncio.wait_for(executor.holding.wait(), timeout=10)

        async def task_saved() -> Task:
            while (
                task := await store.get('t-turns', ServerCallContext())
            ) is None:  # noqa: ASYNC110
                await asyncio.sleep(0)
            return task

        stored = await asyncio.wait_for(task_saved(), timeout=10)
        live = active.follow()
        assert isinstance(await anext(live), Task)
        live_events = asyncio.create_task(_collect(live))
        ordinary = active.subscribe(include_initial_task=True)
        assert isinstance(await anext(ordinary), Task)
        ordinary_events = asyncio.create_task(_collect(ordinary))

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


async def _collect(stream) -> list:  # noqa: ANN001
    return [event async for event in stream]


def _turns_task(store) -> ActiveTask:  # noqa: ANN001
    return ActiveTask(
        agent_executor=_GatedTurnsExecutor(),
        task_id='t-turns',
        task_manager=TaskManager(
            task_id='t-turns',
            context_id='c-turns',
            task_store=store,
            initial_message=None,
            context=ServerCallContext(),
        ),
    )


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
    from a2a.server.tasks import InMemoryTaskStore

    active = _turns_task(InMemoryTaskStore())
    executor = cast('_GatedTurnsExecutor', active._agent_executor)
    executor.release.set()
    await active.start(ServerCallContext(), create_task_if_missing=True)
    try:
        stream = await active.attach(
            request=RequestContext(
                call_context=context, task_id='t-turns', context_id='c-turns'
            ),
            context=context,
            follow_task=True,
        )
        [sink] = active._event_queue_subscribers._sinks
        assert sink._evict_on_full is open_stream
        events: list = []
        reader = asyncio.create_task(_collect_into(stream, events))
        done, _ = await asyncio.wait({reader}, timeout=0.5)
        assert [type(e) for e in events] == [Task, TaskStatusUpdateEvent]
        assert bool(done) is not open_stream
        if open_stream:
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)
    finally:
        await active.aclose()


async def _collect_into(stream, events: list) -> None:  # noqa: ANN001
    async for event in stream:
        events.append(event)


@pytest.mark.timeout(10)
@pytest.mark.asyncio
async def test_open_stream_gets_a_remote_finish_as_a_status_event() -> None:
    """A 1.1 stream that outlived its turn ends with a status event, never
    a mid-stream `Task`, when the task is finished from another replica."""
    from a2a.server.tasks import InMemoryTaskStore

    store = InMemoryTaskStore()
    active = _turns_task(store)
    executor = cast('_GatedTurnsExecutor', active._agent_executor)
    executor.release.set()
    await active.start(ServerCallContext(), create_task_if_missing=True)
    context = ServerCallContext(protocol_version='1.1')
    try:
        stream = await active.attach(
            request=RequestContext(
                call_context=context, task_id='t-turns', context_id='c-turns'
            ),
            context=context,
            follow_task=True,
        )
        assert isinstance(await anext(stream), Task)
        interrupted = await anext(stream)
        assert interrupted.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
        rest = asyncio.create_task(_collect(stream))
        # The turn has ended, so the stream now follows the task.
        while active.has_active_turn:  # noqa: ASYNC110
            await asyncio.sleep(0.01)
        stored = await store.get('t-turns', ServerCallContext())
        assert stored is not None
        canceled = Task()
        canceled.CopyFrom(stored)
        canceled.status.state = TaskState.TASK_STATE_CANCELED
        await active.finish_from_remote(canceled, canceled)
        result = await asyncio.wait_for(rest, timeout=5)
    finally:
        await active.aclose()

    assert len(result) == 1
    assert isinstance(result[0], TaskStatusUpdateEvent)
    assert result[0].status.state == TaskState.TASK_STATE_CANCELED


@pytest.mark.timeout(5)
@pytest.mark.asyncio
@pytest.mark.parametrize('tracks_timeline', [True, False])
async def test_cancel_locking_write_records_timeline_and_timestamp(
    tracks_timeline: bool,
) -> None:
    """The locking cancel write records what TaskManager writes record."""
    from a2a.server.cluster import StoredTask, TaskVersion, VersionedTaskStore
    from a2a.types.a2a_pb2 import ListTasksResponse
    from google.protobuf.timestamp_pb2 import Timestamp

    future = Timestamp(seconds=2_000_000_000)

    class _Store(VersionedTaskStore):
        def __init__(self, initial: Task) -> None:
            self.task = initial
            self.version = 1

        @property
        def tracks_timeline(self) -> bool:
            return tracks_timeline

        async def save(self, task, *, event, prev, prev_version, context):
            assert prev_version == TaskVersion(self.version)
            self.task = Task()
            self.task.CopyFrom(task)
            self.version += 1
            return TaskVersion(self.version)

        async def get(self, task_id, context):
            copy = Task()
            copy.CopyFrom(self.task)
            return StoredTask(copy, TaskVersion(self.version))

        async def list(self, params, context):
            return ListTasksResponse()

        async def delete(self, task_id, context):
            pass

    initial = Task(
        id='t-cancel',
        context_id='c-cancel',
        status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
        generation=4,
    )
    if tracks_timeline:
        initial.updated_at.CopyFrom(future)
    store = _Store(initial)
    tm = TaskManager(
        task_id='t-cancel',
        context_id='c-cancel',
        task_store=store,
        initial_message=None,
        context=ServerCallContext(),
    )
    active = ActiveTask(
        agent_executor=Mock(),
        task_id='t-cancel',
        task_manager=tm,
    )

    task, event = await active._write_canceled_locked()

    assert event is not None
    assert task.status.state == TaskState.TASK_STATE_CANCELED
    assert task.generation == event.generation == 5
    assert event.HasField('timestamp')
    assert event.status.timestamp == event.timestamp
    assert task.status.timestamp == event.timestamp
    if tracks_timeline:
        assert event.timestamp == future
        assert task.updated_at == event.timestamp
        entry = task.timeline[-1]
        assert entry.generation == 5
        assert entry.timestamp == event.timestamp
        assert entry.status.state == TaskState.TASK_STATE_CANCELED
    else:
        assert not task.timeline
        assert not task.HasField('updated_at')
    assert store.task == task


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
    from a2a.server.tasks.inmemory_task_store import InMemoryTaskStore
    from google.protobuf.timestamp_pb2 import Timestamp

    store = InMemoryTaskStore()
    await store.save(
        Task(
            id='t-g6',
            context_id='c-g6',
            status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
            generation=2,
            updated_at=Timestamp(seconds=2_000_000_000),
        ),
        ServerCallContext(),
    )
    tm = TaskManager(
        task_id='t-g6',
        context_id='c-g6',
        task_store=store,
        initial_message=None,
        context=ServerCallContext(),
        record_timeline=record_timeline,
    )
    return tm, store


def _assert_one_write_time(task: Task, event: TaskStatusUpdateEvent) -> None:
    from google.protobuf.timestamp_pb2 import Timestamp

    future = Timestamp(seconds=2_000_000_000)
    assert event.status.timestamp == event.timestamp == future
    assert task.status.timestamp == task.updated_at == event.timestamp
    assert task.timeline[-1].timestamp == event.timestamp
    assert task.timeline[-1].status.timestamp == event.timestamp


@pytest.mark.timeout(5)
@pytest.mark.asyncio
@pytest.mark.parametrize('path', ['unlocked', 'consumer'])
async def test_server_cancel_status_uses_the_write_time(path: str) -> None:
    """A server-written CANCELED carries the time recorded for the write."""
    from a2a.server.agent_execution.active_task import _canceled_event

    tm, _ = await _future_task_manager()
    active = ActiveTask(agent_executor=Mock(), task_id='t-g6', task_manager=tm)
    if path == 'unlocked':
        result = await active._write_canceled_unlocked()
        assert result is not None
        task, event = result
        assert event is not None
    else:
        # The event the cancel path enqueues; the consumer saves it.
        current = await tm.get_task()
        assert current is not None
        event = _canceled_event(current, tm)
        assert not event.status.HasField('timestamp')
        saved = await tm.save_task_event(event)
        assert saved is not None
        task = saved
    assert task.status.state == TaskState.TASK_STATE_CANCELED
    _assert_one_write_time(task, event)


@pytest.mark.timeout(5)
@pytest.mark.asyncio
async def test_server_failed_status_uses_the_write_time() -> None:
    """The FAILED status written after a consumer failure has the write time."""
    tm, _ = await _future_task_manager()
    active = ActiveTask(agent_executor=Mock(), task_id='t-g6', task_manager=tm)
    task, event = await EventConsumer(active)._write_failed_status()

    assert isinstance(event, TaskStatusUpdateEvent)
    assert task is not None
    assert task.status.state == TaskState.TASK_STATE_FAILED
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
    """Without timeline recording the server still sets status.timestamp."""
    from a2a.server.agent_execution.active_task import _canceled_event

    tm, store = await _future_task_manager(record_timeline=False)
    current = await tm.get_task()
    assert current is not None
    assert _canceled_event(current, tm).status.HasField('timestamp')
    active = ActiveTask(agent_executor=Mock(), task_id='t-g6', task_manager=tm)
    task, event = await EventConsumer(active)._write_failed_status()

    assert isinstance(event, TaskStatusUpdateEvent)
    assert task is not None
    assert event.status.HasField('timestamp')
    assert task.status.timestamp == event.status.timestamp
    assert not event.HasField('timestamp')
    assert not task.timeline


@pytest.mark.timeout(5)
@pytest.mark.asyncio
@pytest.mark.parametrize('source', ['cancel', 'agent'])
async def test_consumer_retry_after_a_conflict_uses_the_retry_write_time(
    source: str,
) -> None:
    """A status saved again after a conflict carries the retry's write time.

    Another writer advances the task (to a later `updated_at`) and the first
    save of the event conflicts; the consumer retries with the same event
    object.
    """
    from a2a.server.agent_execution.active_task import _canceled_event
    from a2a.server.cluster import ConcurrentTaskModificationError
    from a2a.server.tasks.inmemory_task_store import InMemoryTaskStore
    from google.protobuf.timestamp_pb2 import Timestamp

    future = Timestamp(seconds=2_000_000_000)

    class _ConflictOnceStore(InMemoryTaskStore):
        conflict = False

        async def save(self, task, context=None) -> None:  # noqa: ANN001
            if self.conflict:
                self.conflict = False
                stored = await self.get(task.id, context)
                assert stored is not None
                stored.generation += 1
                stored.updated_at.CopyFrom(future)
                await super().save(stored, context)
                raise ConcurrentTaskModificationError(task.id)
            await super().save(task, context)

    store = _ConflictOnceStore()
    await store.save(
        Task(
            id='t-retry',
            context_id='c-retry',
            status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
            generation=2,
        ),
        ServerCallContext(),
    )
    tm = TaskManager(
        task_id='t-retry',
        context_id='c-retry',
        task_store=store,
        initial_message=None,
        context=ServerCallContext(),
    )
    current = await tm.get_task()
    assert current is not None
    if source == 'cancel':
        event = _canceled_event(current, tm)
    else:
        event = TaskStatusUpdateEvent(
            task_id='t-retry',
            context_id='c-retry',
            status=TaskStatus(state=TaskState.TASK_STATE_INPUT_REQUIRED),
        )
    assert not event.status.HasField('timestamp')
    active = ActiveTask(
        agent_executor=Mock(), task_id='t-retry', task_manager=tm
    )
    consumer = EventConsumer(active)
    consumer.task_mode = True
    active._task_created.set()
    # The consumer acknowledges the event on the agent queue it came from.
    await active._event_queue_agent.enqueue_event(event)
    assert await active._event_queue_agent.dequeue_event() is event
    store.conflict = True

    assert await consumer._process_event_locked(event) is False

    task = await tm.get_task()
    assert task is not None
    assert task.status.state == event.status.state
    assert task.generation == event.generation == 4
    assert event.status.timestamp == event.timestamp == future
    assert task.status.timestamp == task.updated_at == future
    assert task.timeline[-1].timestamp == future
    assert task.timeline[-1].status.timestamp == future


@pytest.mark.parametrize(
    'make_manager',
    [Mock, lambda: AsyncMock(spec=TaskManager)],
    ids=['magic_mock', 'async_mock_spec'],
)
def test_server_status_with_a_mock_manager_sets_a_timestamp(
    make_manager,  # noqa: ANN001
) -> None:
    """A manager that does not say it records timelines gets a timestamp."""
    from unittest.mock import MagicMock

    from a2a.server.agent_execution.active_task import _server_status

    for manager in (make_manager(), MagicMock()):
        status = _server_status(TaskState.TASK_STATE_CANCELED, manager)
        assert status.state == TaskState.TASK_STATE_CANCELED
        assert status.HasField('timestamp')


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
