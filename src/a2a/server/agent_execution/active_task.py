# ruff: noqa: TRY301, SLF001
"""Active Task execution and data flow architecture.

This module manages the lifecycle, execution, and data flow of an active A2A task.

High-Level Architecture:
- `AgentExecutor`: An interface with two main methods, `execute(...)` and `cancel(...)`,
  responsible for running the core agent logic.
- `ActiveTask`: Coordinates the execution. It runs a main agent loop in `ActiveTask._run_producer()`.

Data Flow and Event Handling:
1. Producer (`ActiveTask._run_producer`):
   - Listens for incoming requests from `ActiveTask._request_queue`.
   - Acquires `ActiveTask._request_lock` to ensure requests are processed sequentially.
   - Calls `AgentExecutor.execute()` passing `ActiveTask._event_queue_agent` as the primary communication channel.
   - Enqueues internal lifecycle events (e.g., `_RequestStarted`, `_RequestCompleted`) and
     exceptions to the same `ActiveTask._event_queue_agent`.

2. Consumer (`EventConsumer`):
   - Consumes events from `ActiveTask._event_queue_agent`.
   - Processes all events, updating task state and the database (`TaskManager`).
   - Upon receiving `_RequestCompleted`, it releases `ActiveTask._request_lock`, making the producer
     ready to process the next queued request.
   - Propagates relevant agent updates and state changes to `ActiveTask._event_queue_subscribers`.
   - Exception Handling: Re-raises exceptions dequeued from the agent queue, or raises its own validation
     errors (e.g., 'Received Message object in task mode.'). In case of failure, it updates the task
     state to failed and propagates the exception to `ActiveTask._event_queue_subscribers`.

3. Subscribers (`ActiveTask.subscribe`):
   - `ActiveTask._event_queue_subscribers` is not consumed directly. Instead, it is consumed by tapped
     queues created within the `ActiveTask.subscribe()` method.
   - The `ActiveTask.subscribe()` method is also used to actively run requests, creating a temporary
     subscription that yields events and automatically finishes once the request is completed.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import logging
import uuid

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, cast

from a2a.server.agent_execution._live_inbox import (
    ENDED_MESSAGE,
    NO_TURN_MESSAGE,
    LiveInbox,
)
from a2a.server.agent_execution.context import RequestContext
from a2a.server.agent_execution.inputs import (
    InputRejectedError,
    QueuedInput,
)


if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable

    from a2a.server.agent_execution.agent_executor import AgentExecutor
    from a2a.server.cluster.event_stream import TaskEventStream
    from a2a.server.cluster.work_queue import TaskClaim
    from a2a.server.context import ServerCallContext
    from a2a.server.events.event_queue import TaskEvent
    from a2a.server.tasks.push_notification_sender import (
        PushNotificationSender,
    )
    from a2a.server.tasks.task_manager import TaskManager

from a2a.server.cluster.event_stream import VersionedEvent
from a2a.server.cluster.work_queue import LOCAL_CLAIM, ClaimLostError
from a2a.server.events.event_queue import (
    AsyncQueue,
    Event,
    EventQueueSink,
    EventQueueSource,
    QueueShutDown,
    create_async_queue,
)
from a2a.server.tasks import PushNotificationEvent
from a2a.server.tasks.push_notification_sender import send_push_notification
from a2a.server.tasks.task_store import ConcurrentTaskModificationError
from a2a.server.tasks.version import TaskVersion
from a2a.types.a2a_pb2 import (
    CancelTaskRequest,
    Message,
    Task,
    TaskArtifactUpdateEvent,
    TaskMessageUpdateEvent,
    TaskState,
    TaskStatus,
    TaskStatusUpdateEvent,
)
from a2a.utils.constants import (
    INTERRUPTED_TASK_STATES,
    TERMINAL_TASK_STATES,
)
from a2a.utils.errors import (
    InternalError,
    InvalidAgentResponseError,
    TaskGenerationMismatchError,
    TaskNotFoundError,
    UnsupportedOperationError,
)
from a2a.utils.task import is_final_event
from a2a.utils.versions import version_supports_message_updates


# INTERRUPTED_TASK_STATES and TERMINAL_TASK_STATES stay importable from here.
__all__ = [
    'INTERRUPTED_TASK_STATES',
    'TERMINAL_TASK_STATES',
    'ActiveTask',
    'ActiveTaskReleasedError',
    'EventConsumer',
]

logger = logging.getLogger(__name__)

# Attempts to append a client message before giving up on a task that keeps
# changing underneath it.
_MAX_APPEND_ATTEMPTS = 3


def _included_in_snapshot(event: object, snapshot_generation: int) -> bool:
    return (
        snapshot_generation > 0
        and isinstance(
            event,
            Task
            | TaskStatusUpdateEvent
            | TaskArtifactUpdateEvent
            | TaskMessageUpdateEvent,
        )
        and 0 < event.generation <= snapshot_generation
    )


class _RequestStarted:
    def __init__(self, request_id: uuid.UUID, request_context: RequestContext):
        self.request_id = request_id
        self.request_context = request_context
        # The task version before the turn's first event.
        self.version = TaskVersion.MISSING


class _RequestCompleted:
    def __init__(self, request_id: uuid.UUID):
        self.request_id = request_id
        # Set by the consumer: the task version after the turn's last event.
        self.version = TaskVersion.MISSING


class _ClientMessage:
    """Live input for the consumer to save, in order with the agent's events."""

    def __init__(self, queued: QueuedInput, update: TaskMessageUpdateEvent):
        self.queued = queued
        self.update = update


class _Snapshot:
    """Asks the consumer to pass the current task to subscribers."""


class _RejectedMarker:
    """Wakes an opening live stream whose opening input was declined in consumer."""

    def __init__(self, target: TaskMessageUpdateEvent) -> None:
        self.target = target


class _LoadTurn:
    """Serializes the producer's turn reload through `EventConsumer`.

    Keeps all `TaskManager` invalidation/reads on the consumer task so a
    turn reload can never race `_save_client_message` and overwrite
    `_current_task` with a stale snapshot.
    """

    def __init__(
        self,
        call_context: ServerCallContext,
        result: asyncio.Future[tuple[Task | None, TaskVersion]],
    ) -> None:
        self.call_context = call_context
        self.result = result


class _LiveTurn:
    """Request-queue marker: start a turn for the oldest pending live input."""


_LIVE_TURN = _LiveTurn()


class ActiveTaskReleasedError(UnsupportedOperationError):
    """The `ActiveTask` was released while idle, before the caller attached.

    Callers that get the task from `ActiveTaskRegistry.get_or_create` hold it
    with `try_use` and never see this; a new request gets a new `ActiveTask`.
    """

    def __init__(self, task_id: str) -> None:
        super().__init__(f'Task {task_id} is already completed.')


def _canceled_event(task: Task) -> TaskStatusUpdateEvent:
    status = TaskStatus(state=TaskState.TASK_STATE_CANCELED)
    status.timestamp.FromDatetime(datetime.now(UTC))
    return TaskStatusUpdateEvent(
        task_id=task.id, context_id=task.context_id, status=status
    )


class EventConsumer:
    """Consumes events from the agent and updates system state."""

    def __init__(self, active_task: ActiveTask) -> None:
        self.active_task = active_task
        self.task_mode: bool | None = None
        # Set when the producer failed, so a request that failed before any
        # task was created still leaves a FAILED task behind.
        self.producer_failed = False
        # Set when another writer finished the task while this executor was
        # still running; the events it enqueues afterwards are dropped.
        self.fenced = False

    async def run(self) -> None:
        """Consumes events from the agent and updates system state."""
        logger.debug('Consumer[%s]: Started', self.active_task._task_id)
        try:
            while True:
                logger.debug(
                    'Consumer[%s]: Waiting for event',
                    self.active_task._task_id,
                )
                event = (
                    await self.active_task._event_queue_agent.dequeue_event()
                )
                logger.debug(
                    'Consumer[%s]: Dequeued event %s',
                    self.active_task._task_id,
                    type(event).__name__,
                )

                await self._process_event(event)

        except QueueShutDown:
            logger.debug(
                'Consumer[%s]: Event queue shut down',
                self.active_task._task_id,
            )
        except ClaimLostError:
            logger.warning(
                'Consumer[%s]: Lost task claim; stopping without failing task',
                self.active_task._task_id,
            )
            self.active_task._on_claim_lost()
        except Exception as e:
            logger.exception('Consumer[%s]: Failed', self.active_task._task_id)
            self.active_task._consumer_failed = True

            error: Exception = e
            if isinstance(e, ConcurrentTaskModificationError):
                # Other writers kept advancing the task; report a protocol error.
                error = InternalError(message=str(e))

            updated_task = None
            failed_event: Task | TaskStatusUpdateEvent | None = None
            try:
                async with self.active_task._write_lock:
                    (
                        updated_task,
                        failed_event,
                    ) = await self._write_failed_status()
            except ClaimLostError:
                logger.warning(
                    'Consumer[%s]: Lost task claim before writing FAILED',
                    self.active_task._task_id,
                )
                self.active_task._on_claim_lost()
                return
            finally:
                # Subscribers must always hear about the failure, or the
                # request waiting on them never returns.
                if not self.active_task._claim_lost:
                    await self._enqueue_to_subscribers(
                        cast('Event', error),
                        updated_task,
                        live_event=failed_event,
                    )

    async def _write_failed_status(
        self,
    ) -> tuple[Task | None, Task | TaskStatusUpdateEvent | None]:
        """Records FAILED once a failure ends the event stream.

        Returns `(updated_task, live_event)` where `live_event` is a
        `TaskStatusUpdateEvent(FAILED)` for an already-existing task (never a
        mid-stream `Task` snapshot per A2A 1.1 §3.1.2) or the initial `Task`
        when the request failed before any task was created.
        """
        await self.active_task._claim.ensure_active()
        task_manager = self.active_task._task_manager
        task = await task_manager.get_task()
        if task is None and self.producer_failed:
            task = task_manager._init_task_obj(
                self.active_task._task_id, task_manager.context_id or ''
            )
            task.status.state = TaskState.TASK_STATE_FAILED
            task.status.timestamp.FromDatetime(datetime.now(UTC))
            await task_manager.save_task_event(task)
            await self.active_task._publish(task)
            await send_push_notification(
                self.active_task._push_sender, task.id, task
            )
            self.active_task._task_created.set()
            return task, task
        if not task or task.status.state in TERMINAL_TASK_STATES:
            return None, None
        # Stamped with the failure time, which DatabaseTaskStore also uses for
        # last_updated.
        for _ in range(_MAX_APPEND_ATTEMPTS):
            status = TaskStatus(state=TaskState.TASK_STATE_FAILED)
            status.timestamp.FromDatetime(datetime.now(UTC))
            handled_event = TaskStatusUpdateEvent(
                task_id=task.id,
                context_id=task.context_id,
                status=status,
            )
            try:
                # Not _handle_task_event: that validates what the agent sent, and
                # this write must land even after the agent replied with a Message.
                await self._handle_task_modification_event(handled_event)
            except ConcurrentTaskModificationError:
                # Another writer advanced the task; reload and retry unless
                # it is already terminal or interrupted.
                self.active_task._task_manager.invalidate()
                task = await task_manager.get_task()
                if not task or task.status.state in (
                    TERMINAL_TASK_STATES | INTERRUPTED_TASK_STATES
                ):
                    return None, None
                continue
            await self.active_task._publish(handled_event)
            await send_push_notification(
                self.active_task._push_sender, task.id, handled_event
            )
            return await task_manager.get_task(), handled_event
        # Still conflicting after retries; leave turn_running=True for recovery.
        self.active_task._failed_status_unwritten = True
        return None, None

    async def _process_event(self, event: Event) -> None:
        async with self.active_task._write_lock:
            finished_elsewhere = await self._process_event_locked(event)
        if finished_elsewhere:
            # Waits for slow subscribers, so it runs without the write lock.
            await self.active_task._event_queue_subscribers.close(
                immediate=False
            )
        elif (
            isinstance(event, _RequestCompleted | _ClientMessage | _Snapshot)
            and not self.fenced
        ):
            # release_if_idle checks _write_lock.locked(), so run it outside
            # the write lock once a turn, live input, or snapshot finishes.
            await self.active_task.release_if_idle()

    async def _process_event_locked(self, event: Event) -> bool:
        """Applies `event`; True if another writer had finished the task."""
        if self.fenced:
            self._drop_fenced_event(event)
            return False
        try:
            await self._process_event_inner(event)
        except ConcurrentTaskModificationError:
            # Another writer advanced this task
            logger.info(
                'Consumer[%s]: concurrent modification, reloading',
                self.active_task._task_id,
            )
            self.active_task._task_manager.invalidate()
            task = await self.active_task._task_manager.get_task()
            if task is not None and task.status.state in TERMINAL_TASK_STATES:
                if isinstance(event, _ClientMessage):
                    event.queued.drop('FAILED_PRECONDITION', ENDED_MESSAGE)
                elif isinstance(event, _LoadTurn) and not event.result.done():
                    event.result.set_result(
                        (task, self.active_task._task_manager.current_version)
                    )
                self.fenced = True
                await self._enqueue_to_subscribers(
                    task,
                    task,
                    publish=False,
                    live_event=TaskStatusUpdateEvent(
                        task_id=task.id,
                        context_id=task.context_id,
                        status=task.status,
                        generation=task.generation,
                    ),
                )
                producer = self.active_task._producer_task
                if producer is not None and not producer.done():
                    producer.cancel()
                await self._handle_terminal_state(task)
                return True
            await self._process_event_inner(event)
        return False

    def _drop_fenced_event(self, event: Event) -> None:
        logger.debug(
            'Consumer[%s]: dropping %s from a fenced executor',
            self.active_task._task_id,
            type(event).__name__,
        )
        if isinstance(event, _RequestCompleted):
            self.active_task._request_lock.release()
            self.active_task._unfinished_turns = max(
                0, self.active_task._unfinished_turns - 1
            )
        elif isinstance(event, _ClientMessage):
            event.queued.drop('FAILED_PRECONDITION', ENDED_MESSAGE)
        elif isinstance(event, _LoadTurn) and not event.result.done():
            event.result.set_result(
                (None, self.active_task._task_manager.current_version)
            )
        self.active_task._event_queue_agent.task_done()

    async def _process_event_inner(self, event: Event) -> None:  # noqa: PLR0912
        updated_task = None
        handled_event: (
            Task
            | TaskStatusUpdateEvent
            | TaskArtifactUpdateEvent
            | PushNotificationEvent
            | None
        ) = None

        if isinstance(event, _RequestCompleted):
            logger.debug(
                'Consumer[%s]: Request completed', self.active_task._task_id
            )
            # The agent queue is FIFO, so every event of the turn is saved.
            event.version = self.active_task._task_manager.current_version
            try:
                await self.active_task._claim.turn_ended()
            except ClaimLostError:
                raise
            except Exception:
                # Every event of the turn is already persisted; do not mark a
                # healthy task FAILED because clearing turn_running blipped.
                logger.warning(
                    'Consumer[%s]: Recording turn_ended failed',
                    self.active_task._task_id,
                    exc_info=True,
                )
            finally:
                self.active_task._request_lock.release()
                self.active_task._unfinished_turns = max(
                    0, self.active_task._unfinished_turns - 1
                )
        elif isinstance(event, _RequestStarted):
            logger.debug(
                'Consumer[%s]: Request started', self.active_task._task_id
            )
        elif isinstance(event, _LoadTurn):
            await self._load_turn(event)
            return
        elif isinstance(event, _ClientMessage):
            await self._save_client_message(event)
            return
        elif isinstance(event, _Snapshot):
            task = await self.active_task._task_manager.get_task()
            await self._enqueue_to_subscribers(cast('Event', event), task)
            return
        elif isinstance(event, BaseException):
            # Only the producer enqueues exceptions, when a request fails.
            self.producer_failed = True
            raise event
        elif isinstance(event, Message):
            self._handle_message_event(event)
        elif isinstance(
            event,
            TaskStatusUpdateEvent
            | TaskArtifactUpdateEvent
            | PushNotificationEvent
            | Task,
        ):
            if isinstance(
                event, TaskStatusUpdateEvent | TaskArtifactUpdateEvent
            ):
                current = await self.active_task._task_manager.get_task()
                if (
                    current is not None
                    and current.status.state in TERMINAL_TASK_STATES
                ):
                    # A terminal task's status is final. New status updates should be dropped
                    logger.debug(
                        'Consumer[%s]: dropping %s for an already-terminal task',
                        self.active_task._task_id,
                        type(event).__name__,
                    )
                    self.active_task._event_queue_agent.task_done()
                    return
            updated_task = await self._handle_task_event(event)
            handled_event = updated_task if isinstance(event, Task) else event

        if updated_task is not None and handled_event is not None:
            await self._update_task_state(updated_task, handled_event)
            self.active_task._task_created.set()

        await self._enqueue_to_subscribers(event, updated_task)

        if isinstance(event, Message):
            self._handle_message_completion()

    async def _load_turn(self, event: _LoadTurn) -> None:
        task_manager = self.active_task._task_manager
        try:
            task_manager._call_context = event.call_context
            task_manager.invalidate()
            task = await task_manager.get_task()
            if not event.result.done():
                event.result.set_result((task, task_manager.current_version))
        except Exception as e:  # noqa: BLE001
            if not event.result.done():
                event.result.set_exception(e)
        finally:
            self.active_task._event_queue_agent.task_done()

    async def _save_client_message(self, event: _ClientMessage) -> None:
        """Saves live input in causal order, then hands it to the agent."""
        active_task = self.active_task
        task_manager = active_task._task_manager
        await active_task._claim.ensure_active()
        prev_context = task_manager._call_context
        task_manager._call_context = event.queued.input.call_context
        try:
            await self._save_client_message_with_context(event)
        finally:
            task_manager._call_context = prev_context

    async def _reject_client_message(
        self,
        event: _ClientMessage,
        task: Task | None,
        code: str,
        message: str,
        *,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        """Declines `event` and wakes any opening live stream with `task`."""
        event.queued.drop(code, message, metadata=metadata)
        await self._enqueue_to_subscribers(
            cast('Event', _RejectedMarker(event.update)),
            task,
            publish=False,
        )

    async def _check_live_message_preconditions(
        self, event: _ClientMessage
    ) -> Task | None:
        """Checks task state and `if_generation_match`; returns Task if admissible."""
        active_task = self.active_task
        task_manager = active_task._task_manager
        task = await task_manager.get_task()
        if task is None or task.status.state in TERMINAL_TASK_STATES:
            await self._reject_client_message(
                event, task, 'FAILED_PRECONDITION', ENDED_MESSAGE
            )
            return None
        if active_task._is_finished.is_set():
            await self._reject_client_message(
                event, task, 'UNAVAILABLE', NO_TURN_MESSAGE
            )
            return None
        expected_gen = event.queued.if_generation_match
        if expected_gen is not None and task.generation != expected_gen:
            # Re-read once in case another replica advanced the task.
            task_manager.invalidate()
            reloaded = await task_manager.get_task()
            if reloaded is not None:
                task = reloaded
                if task.status.state in TERMINAL_TASK_STATES:
                    await self._reject_client_message(
                        event, task, 'FAILED_PRECONDITION', ENDED_MESSAGE
                    )
                    return None
        if expected_gen is not None and task.generation != expected_gen:
            mismatch = TaskGenerationMismatchError.for_task(
                task.id, expected_gen, task.generation
            )
            await self._reject_client_message(
                event,
                task,
                'ABORTED',
                mismatch.message,
                metadata={
                    **(mismatch.data or {}),
                    'reason': 'TASK_GENERATION_MISMATCH',
                },
            )
            return None
        return task

    async def _save_client_message_with_context(
        self, event: _ClientMessage
    ) -> None:
        active_task = self.active_task
        task_manager = active_task._task_manager
        task = await self._check_live_message_preconditions(event)
        if task is None:
            return
        prev_gen = task.generation
        # If no turn is running yet, record `turn_running=True` durably BEFORE
        # persisting the message so a crash or shutdown before `_run_producer`
        # dequeues `_LIVE_TURN` triggers recovery instead of stranding an
        # unanswered message in `INPUT_REQUIRED`.
        marked_turn = False
        if (
            not active_task._live.has_open_inbox
            and not active_task._request_lock.locked()
        ):
            await active_task._claim.turn_started()
            marked_turn = True
        try:
            updated_task = await task_manager.append_client_message(
                event.update.message,
                event=event.update,
            )
        except ConcurrentTaskModificationError:
            if marked_turn:
                with contextlib.suppress(Exception):
                    await active_task._claim.turn_ended()
            raise
        except BaseException:
            if marked_turn:
                with contextlib.suppress(Exception):
                    await active_task._claim.turn_ended()
            event.queued.drop('INTERNAL', 'The message could not be saved')
            raise
        if updated_task.generation == prev_gen:
            # Duplicate message_id already in history: idempotent no-op.
            if marked_turn:
                with contextlib.suppress(Exception):
                    await active_task._claim.turn_ended()
            event.queued.mark_saved(task_manager.current_version)
            event.queued.settle()
            await self._enqueue_to_subscribers(
                cast('Event', _RejectedMarker(event.update)),
                updated_task,
                publish=False,
            )
            return
        event.queued.mark_saved(task_manager.current_version)
        if event.queued.on_saved is not None:
            try:
                await event.queued.on_saved()
            except Exception:
                logger.exception(
                    'Consumer[%s]: Applying a live request failed',
                    active_task._task_id,
                )
        active_task._live.deliver(
            event.queued, finished=active_task._is_finished.is_set()
        )
        await self._enqueue_to_subscribers(
            cast('Event', event.update), updated_task
        )

    def _handle_message_completion(self) -> None:
        # A direct Message has no task to continue, so finish like a terminal state.
        logger.debug(
            'Consumer[%s]: Message response, finishing',
            self.active_task._task_id,
        )
        self.active_task._is_finished.set()
        self.active_task._request_queue.shutdown(immediate=True)

    def _handle_message_event(self, event: Message) -> None:
        if self.task_mode is True:
            raise InvalidAgentResponseError(
                'Received Message object in task mode. Use TaskStatusUpdateEvent or TaskArtifactUpdateEvent instead.'
            )
        if self.task_mode is False:
            raise InvalidAgentResponseError(
                'Multiple Message objects received.'
            )
        self.task_mode = False

    async def _handle_task_event(
        self,
        event: Task
        | TaskStatusUpdateEvent
        | TaskArtifactUpdateEvent
        | PushNotificationEvent,
    ) -> Task:
        if self.task_mode is False:
            raise InvalidAgentResponseError(
                f'Received {type(event).__name__} in message mode. Use Task with TaskStatusUpdateEvent and TaskArtifactUpdateEvent instead.'
            )

        if isinstance(event, Task):
            await self._handle_initial_task(event)
        else:
            await self._handle_task_modification_event(event)

        self.task_mode = True
        task = await self.active_task._task_manager.get_task()
        if task is None:
            raise RuntimeError(f'Task {self.active_task.task_id} not found')
        return task

    async def _handle_initial_task(self, event: Task) -> None:
        await self.active_task._claim.ensure_active()
        existing_task = await self.active_task._task_manager.get_task()
        if existing_task:
            logger.error(
                'Task %s already exists. Ignoring task replacement.',
                self.active_task._task_id,
            )
        else:
            await self.active_task._task_manager.save_task_event(event)

    async def _handle_task_modification_event(
        self,
        event: TaskStatusUpdateEvent
        | TaskArtifactUpdateEvent
        | PushNotificationEvent,
    ) -> None:
        await self.active_task._claim.ensure_active()
        if (
            isinstance(event, TaskStatusUpdateEvent)
            and not self.active_task._task_created.is_set()
        ):
            task = await self.active_task._task_manager.get_task()
            if task is None:
                raise InvalidAgentResponseError(
                    f'Agent should enqueue Task before {type(event).__name__} event'
                )

        self.active_task._task_manager.context_id = event.context_id
        await self.active_task._task_manager.process(event)

    async def _update_task_state(
        self,
        updated_task: Task,
        event: Task
        | TaskStatusUpdateEvent
        | TaskArtifactUpdateEvent
        | PushNotificationEvent,
    ) -> None:
        is_terminal = updated_task.status.state in TERMINAL_TASK_STATES

        if is_terminal:
            await self._handle_terminal_state(updated_task)

        if isinstance(event, PushNotificationEvent):
            await send_push_notification(
                self.active_task._push_sender, self.active_task._task_id, event
            )

    async def _handle_terminal_state(self, updated_task: Task) -> None:
        logger.debug(
            'Consumer[%s]: Reached terminal state %s',
            self.active_task._task_id,
            updated_task.status.state,
        )
        self.active_task._is_finished.set()
        self.active_task._request_queue.shutdown(immediate=True)
        # Wake any execute() blocked in `async for item in context.inputs:`.
        self.active_task._live.close_active_inbox()

    async def _enqueue_to_subscribers(
        self,
        event: Event,
        updated_task: Task | None,
        *,
        publish: bool = True,
        live_event: Task | TaskStatusUpdateEvent | None = None,
    ) -> None:
        if updated_task is not None:
            updated_task_copy = Task()
            updated_task_copy.CopyFrom(updated_task)
            if event is updated_task:
                event = updated_task_copy
            updated_task = updated_task_copy

        logger.debug(
            'Consumer[%s]: Enqueuing\nEvent: %s\nUpdated Task: %s\n',
            self.active_task._task_id,
            event,
            updated_task,
        )
        await self.active_task._event_queue_subscribers.enqueue_event(
            cast('Any', (event, updated_task, live_event))
        )

        # Fan out to other replicas
        if publish and isinstance(event, Event | TaskMessageUpdateEvent):
            await self.active_task._publish(event)

        self.active_task._event_queue_agent.task_done()


class ActiveTask:
    """Manages the lifecycle and execution of an active A2A task.

    It coordinates between the agent's execution (the producer), the
    persistence and state management (the TaskManager), and the event
    distribution to subscribers (the consumer).

    Concurrency Guarantees:
    - This class is designed to be highly concurrent. It manages an internal
      producer-consumer model using `asyncio.Task`s.
    - `self._lock` (asyncio.Lock) ensures mutually exclusive access for critical
      lifecycle state changes, such as starting the task, subscribing, and
      determining if cleanup is safe to trigger.
    - `self._is_finished` (asyncio.Event) provides a thread-safe, non-blocking way
      for external observers and internal loops to check if the ActiveTask has
      permanently ceased execution and closed its queues.
    """

    def __init__(  # noqa: PLR0913
        self,
        agent_executor: AgentExecutor,
        task_id: str,
        task_manager: TaskManager,
        push_sender: PushNotificationSender | None = None,
        on_cleanup: Callable[[ActiveTask], None] | None = None,
        event_stream: TaskEventStream | None = None,
        claim: TaskClaim = LOCAL_CLAIM,
        live_input: bool = False,
    ) -> None:
        """Initializes the ActiveTask.

        Args:
            agent_executor: The executor to run the agent logic (producer).
            task_id: The unique identifier of the task being managed.
            task_manager: The manager for task state and database persistence.
            push_sender: Optional sender for out-of-band push notifications.
            on_cleanup: Optional callback triggered when the task is fully finished
                        and the last subscriber has disconnected. Used to prune
                        the task from the ActiveTaskRegistry.
            event_stream: Optional cross-replica stream; applied events are
                        published to it so other replicas can observe them.
            claim: This replica's ownership of the task. The agent is
                        stopped if another replica takes the task over.
            live_input: Whether live input that arrives while a turn runs
                        goes to the turn's `RequestContext.inputs`. When
                        False it is declined.
        """
        # --- Core Dependencies ---
        self._agent_executor = agent_executor
        self._task_id = task_id
        self._event_queue_agent = EventQueueSource()
        self._event_queue_subscribers = EventQueueSource(
            create_default_sink=False
        )
        self._task_manager = task_manager
        self._push_sender = push_sender
        self._on_cleanup = on_cleanup
        self._event_stream = event_stream
        self._claim = claim
        self._claim_released = False
        self._claim_lost = False
        self._failed_status_unwritten = False
        self._consumer_failed = False
        claim.hold(self._on_claim_lost)
        # Set when the task is released while idle; see release_if_idle().
        self._released = False
        # Callers that got this ActiveTask but have not subscribed yet.
        self._pending_users = 0
        # Turns enqueued onto _request_queue whose consumer completion has not
        # finished yet; prevents release_if_idle() during the handoff window
        # between producer.get() and producer._request_lock.acquire().
        self._unfinished_turns = 0

        # --- Synchronization Primitives ---
        # `_lock` protects structural lifecycle changes: start(), subscribe() counting,
        # and _maybe_cleanup() race conditions.
        self._lock = asyncio.Lock()

        # `_request_lock` protects parallel request processing.
        self._request_lock = asyncio.Lock()

        # `_write_lock` serializes the task writes and the reads they depend
        # on: the consumer's event saves, client messages and cancellation.
        self._write_lock = asyncio.Lock()

        # _task_created is set when initial version of task is stored in DB.
        self._task_created = asyncio.Event()

        # `_is_finished` is set EXACTLY ONCE when the consumer loop exits, signifying
        # the absolute end of the task's active lifecycle.
        self._is_finished = asyncio.Event()

        # --- Lifecycle State ---
        # The background task executing the agent logic.
        self._producer_task: asyncio.Task[None] | None = None
        # The background task reading from _event_queue and updating the DB.
        self._consumer_task: asyncio.Task[None] | None = None

        # Tracks how many active SSE/gRPC streams are currently tailing this task.
        # Protected by `_lock`.
        self._reference_count = 0

        # Queue for incoming requests
        self._request_queue: AsyncQueue[
            tuple[RequestContext, uuid.UUID, contextvars.Context] | _LiveTurn
        ] = create_async_queue()

        # Live input coordinator
        self._live = LiveInbox(
            task_id,
            live_input=live_input,
            enqueue_live_turn=self._enqueue_live_turn,
        )

    @property
    def task_id(self) -> str:
        """The ID of the task."""
        return self._task_id

    @property
    def version(self) -> TaskVersion:
        """The task version after the last event this replica saved or read."""
        return self._task_manager.current_version

    @property
    def is_finished(self) -> bool:
        """Whether the task's active lifecycle has ended."""
        return self._is_finished.is_set()

    async def enqueue_request(
        self, request_context: RequestContext
    ) -> uuid.UUID:
        """Enqueues a request for the active task to process.

        The caller's contextvars are captured so the producer runs
        `AgentExecutor.execute` in the context of the request that sent the
        message, not the request that started the producer.
        """
        request_id = uuid.uuid4()
        await self._request_queue.put(
            (request_context, request_id, contextvars.copy_context())
        )
        return request_id

    def _enqueue_live_turn(self) -> bool:
        try:
            self._request_queue.put_nowait(_LIVE_TURN)
        except QueueShutDown:
            return False
        self._unfinished_turns += 1
        return True

    async def admit_input(self, queued: QueuedInput) -> TaskMessageUpdateEvent:
        """Admits live input: saves it in causal order, then hands it to the agent."""
        async with self._live.admission_lock:
            turn_busy = (
                self._request_lock.locked()
                or not self._request_queue.empty()
                or self._unfinished_turns > 0
            )
            self._live.check_admissible(
                finished=self._is_finished.is_set(),
                task_created=self._task_created.is_set(),
                turn_busy=turn_busy,
            )
            update = self._live.track(queued)
            try:
                await self._event_queue_agent.enqueue_event(
                    cast('Event', _ClientMessage(queued, update))
                )
            except BaseException:
                queued.drop('UNAVAILABLE', 'The input was not taken')
                self._live.untrack(queued)
                raise
            return update

    async def _skip_turn(self, *, started: bool) -> None:
        """Gives up a dequeued turn that has nothing to run."""
        if started:
            await self._claim.turn_ended()
        self._request_lock.release()
        self._unfinished_turns = max(0, self._unfinished_turns - 1)
        self._request_queue.task_done()
        if not started:
            await self.release_if_idle()

    async def _drop_unread_inputs(self) -> None:
        """Settles all unread inputs once this ActiveTask finishes."""
        if not self._live.has_unread and not self._live.is_busy_for_non_live:
            return
        terminal = False
        if not self._claim_lost:
            with contextlib.suppress(Exception):
                # Read the store directly instead of invalidating the shared
                # TaskManager, which `cancel()` may already be using.
                stored = await self._task_manager.task_store.get(
                    self._task_id, self._task_manager._call_context
                )
                terminal = (
                    stored is not None
                    and stored.task.status.state in TERMINAL_TASK_STATES
                )
        self._live.settle_all(terminal=terminal)

    async def start(
        self,
        call_context: ServerCallContext,
        create_task_if_missing: bool = False,
    ) -> None:
        """Starts the active task background processes.

        Concurrency Guarantee:
        Uses `self._lock` to ensure the producer and consumer tasks are strictly
        singleton instances for the lifetime of this ActiveTask.
        """
        logger.debug('ActiveTask[%s]: Starting', self._task_id)
        async with self._lock:
            if self._is_finished.is_set():
                raise UnsupportedOperationError(
                    f'Task {self._task_id} is already completed. Cannot start it again.'
                )

            if (
                self._producer_task is not None
                and self._consumer_task is not None
            ):
                logger.debug(
                    'ActiveTask[%s]: Already started, ignoring start request',
                    self._task_id,
                )
                return

            logger.debug(
                'ActiveTask[%s]: Executing setup (call_context: %s, create_task_if_missing: %s)',
                self._task_id,
                call_context,
                create_task_if_missing,
            )
            try:
                self._task_manager._call_context = call_context
                task = await self._task_manager.get_task()
                logger.debug('TASK (start): %s', task)

                if task:
                    self._task_created.set()
                    if task.status.state in TERMINAL_TASK_STATES:
                        raise UnsupportedOperationError(
                            message=f'Task {task.id} is in terminal state: {TaskState.Name(task.status.state)}'
                        )
                elif not create_task_if_missing:
                    raise TaskNotFoundError

            except Exception:
                logger.debug(
                    'ActiveTask[%s]: Setup failed, cleaning up',
                    self._task_id,
                )
                self._is_finished.set()
                await self._event_queue_agent.close(immediate=True)
                await self._event_queue_subscribers.close(immediate=True)
                if self._reference_count == 0 and self._on_cleanup:
                    self._on_cleanup(self)
                await self._release_claim()
                raise

            # Spawn the background tasks that drive the lifecycle.
            self._reference_count += 1
            self._producer_task = asyncio.create_task(
                self._run_producer(), name=f'producer:{self._task_id}'
            )
            self._consumer_task = asyncio.create_task(
                self._run_consumer(), name=f'consumer:{self._task_id}'
            )
            logger.debug(
                'ActiveTask[%s]: Background tasks created', self._task_id
            )

    async def _run_producer(self) -> None:  # noqa: PLR0912, PLR0915
        """Executes the agent logic.

        This method encapsulates the external `AgentExecutor.execute` call. It ensures
        that regardless of how the agent finishes (success, unhandled exception, or
        cancellation), the underlying `_event_queue` is safely closed, which signals
        the consumer to wind down.

        Concurrency Guarantee:
        Runs as a detached asyncio.Task. Safe to cancel.
        """
        logger.debug('Producer[%s]: Started', self._task_id)
        try:
            while True:
                item = await self._request_queue.get()
                await self._request_lock.acquire()
                if self._released or self._claim_lost:
                    self._request_lock.release()
                    self._unfinished_turns = max(0, self._unfinished_turns - 1)
                    self._request_queue.task_done()
                    break
                if isinstance(item, _LiveTurn):
                    turn = self._live.next_turn(
                        finished=self._is_finished.is_set()
                    )
                    if turn is None:
                        await self._skip_turn(started=False)
                        continue
                    request_context, request_id, sender_context = turn
                else:
                    request_context, request_id, sender_context = item

                # Load/invalidate through EventConsumer so we never race
                # _save_client_message on TaskManager._current_task.
                loaded: asyncio.Future[tuple[Task | None, TaskVersion]] = (
                    asyncio.get_running_loop().create_future()
                )
                await self._event_queue_agent.enqueue_event(
                    cast(
                        'Event',
                        _LoadTurn(request_context.call_context, loaded),
                    )
                )
                task, version = await loaded
                # In cluster mode another replica may have finished the task
                # while this one waited for input.
                if (
                    self._event_stream is not None
                    and task is not None
                    and task.status.state in TERMINAL_TASK_STATES
                ):
                    raise UnsupportedOperationError(
                        message=f'Task {task.id} is in terminal state: {TaskState.Name(task.status.state)}'
                    )
                request_context.current_task = task
                await self._claim.turn_started()
                started = _RequestStarted(request_id, request_context)
                started.version = version

                logger.debug(
                    'Producer[%s]: Executing agent task %s',
                    self._task_id,
                    request_context.current_task,
                )

                if not self._live.open_turn(
                    request_context,
                    live_turn=item is _LIVE_TURN,
                    finished=self._is_finished.is_set(),
                ):
                    await self._skip_turn(started=True)
                    continue
                try:
                    await self._event_queue_agent.enqueue_event(
                        cast('Event', started)
                    )
                    try:
                        # Awaiting the child task propagates producer
                        # cancellation.
                        await sender_context.run(
                            asyncio.create_task,
                            self._agent_executor.execute(
                                request_context, self._event_queue_agent
                            ),
                        )
                    finally:
                        self._live.close_turn()
                    logger.debug(
                        'Producer[%s]: Execution finished successfully',
                        self._task_id,
                    )
                    await self._event_queue_agent.enqueue_event(
                        cast('Event', _RequestCompleted(request_id))
                    )
                finally:
                    self._request_queue.task_done()
        except asyncio.CancelledError:
            logger.debug('Producer[%s]: Cancelled', self._task_id)

        except QueueShutDown:
            logger.debug('Producer[%s]: Queue shut down', self._task_id)

        except ClaimLostError:
            # Another replica owns the task now; failing it here could
            # overwrite that replica's work.
            self._claim_lost = True
            logger.warning(
                'Producer[%s]: Another replica took the task over',
                self._task_id,
            )

        except Exception as e:
            logger.exception(
                'Producer[%s]: Execution failed',
                self._task_id,
            )
            # The consumer writes FAILED: writing here would race its save of
            # an event the executor enqueued just before raising.
            await self._event_queue_agent.enqueue_event(cast('Event', e))

        finally:
            await self._close_producer_queues()
            logger.debug('Producer[%s]: Completed', self._task_id)

    async def _close_producer_queues(self) -> None:
        self._request_queue.shutdown(immediate=True)
        await self._event_queue_agent.close(immediate=False)
        await self._event_queue_subscribers.close(immediate=False)

    async def _run_consumer(self) -> None:
        """Consumes events from the agent and updates system state."""
        try:
            await EventConsumer(self).run()
        finally:
            self._is_finished.set()
            self._unfinished_turns = 0
            self._request_queue.shutdown(immediate=True)
            # Close any open inbox before awaiting producer so execute()
            # awaiting `async for item in context.inputs` never deadlocks.
            self._live.close_active_inbox()
            await self._event_queue_agent.close(immediate=True)
            await self._event_queue_subscribers.close(immediate=False)
            # A turn that failed or was cancelled never sent _RequestCompleted.
            # When the claim was lost (or FAILED could not be persisted), keep
            # turn_running=True so recovery/takeover still fails the task.
            if (
                self._request_lock.locked()
                and not self._claim_lost
                and not self._failed_status_unwritten
            ):
                with contextlib.suppress(Exception):
                    await self._claim.turn_ended()

            if self._producer_task and not self._producer_task.done():
                # Only cancel the producer when the consumer itself aborted
                # (failure or claim loss); if the producer was already winding
                # down cleanly, let it finish naturally.
                if self._consumer_failed or self._claim_lost:
                    self._producer_task.cancel()
                try:
                    await self._producer_task
                except asyncio.CancelledError:
                    pass
                except Exception as e:  # noqa: BLE001
                    logger.debug(
                        'Consumer[%s]: Awaited producer_task raised %r',
                        self._task_id,
                        e,
                    )
            await self._drop_unread_inputs()

            async with self._lock:
                self._reference_count -= 1
            logger.debug('Consumer[%s]: Finishing', self._task_id)
            await self._maybe_cleanup()

    async def subscribe(  # noqa: PLR0912, PLR0913, PLR0915
        self,
        *,
        request: RequestContext | None = None,
        include_initial_task: bool = False,
        replace_status_update_with_task: bool = False,
        in_use: bool = False,
        on_turn_start: Callable[[TaskVersion], None] | None = None,
        on_turn_end: Callable[[TaskVersion], None] | None = None,
        context: ServerCallContext | None = None,
    ) -> AsyncGenerator[TaskEvent, None]:
        """Creates a queue tap and yields events as they are produced.

        `TaskMessageUpdateEvent` is yielded only to clients on A2A 1.1 or
        later, read from `context`, or else from `request`.
        """
        logger.debug('Subscribe[%s]: New subscriber', self._task_id)
        if context is None and request is not None:
            context = request.call_context
        supports_message_updates = (
            context is not None
            and version_supports_message_updates(context.protocol_version)
        )
        tapped_queue, request_id = await self._attach(
            request, in_use, evict_on_full=(request is None)
        )

        # The tap may still receive events the snapshot already includes.
        snapshot_generation = 0
        # A request queued behind a running turn must not take that turn's
        # events, such as its final state, as its own.
        own_turn_started = request_id is None
        try:
            if include_initial_task:
                logger.debug(
                    'Subscribe[%s]: Including initial task',
                    self._task_id,
                )
                task = await self.get_task()
                snapshot_generation = task.generation
                yield task

            while True:
                try:
                    dequeued = await tapped_queue.dequeue_event()
                    event, updated_task, _ = _unpack_subscriber_item(dequeued)
                    logger.debug(
                        'Subscriber[%s] Dequeued event [%s]:\n %s\nUpdated task:\n%s\n',
                        self._task_id,
                        type(event).__name__,
                        event,
                        updated_task,
                    )
                    if isinstance(event, BaseException):
                        logger.debug(
                            'Subscriber[%s]: Raising exception: %s',
                            self._task_id,
                            event,
                        )
                        tapped_queue.task_done()
                        raise event

                    if replace_status_update_with_task and isinstance(
                        event, TaskStatusUpdateEvent
                    ):
                        logger.debug(
                            'Subscriber[%s]: Replacing TaskStatusUpdateEvent with Task: %s',
                            self._task_id,
                            updated_task,
                        )
                        event = updated_task
                    # Acknowledge internal lifecycle events before skipping them.
                    if isinstance(event, _RequestStarted | _RequestCompleted):
                        tapped_queue.task_done()
                    if isinstance(event, _RequestCompleted):
                        if (
                            request_id is not None
                            and event.request_id == request_id
                        ):
                            logger.debug(
                                'Subscriber[%s]: Request completed',
                                self._task_id,
                            )
                            if on_turn_end is not None:
                                on_turn_end(event.version)
                            return
                        continue
                    elif isinstance(event, _RequestStarted):
                        logger.debug(
                            'Subscriber[%s]: Request started',
                            self._task_id,
                        )
                        if event.request_id == request_id:
                            own_turn_started = True
                            if on_turn_start is not None:
                                on_turn_start(event.version)
                        continue
                    # Live-stream payloads, which 1.0 clients do not know.
                    if (
                        not own_turn_started
                        or isinstance(event, _Snapshot | _RejectedMarker)
                        or (
                            isinstance(event, TaskMessageUpdateEvent)
                            and not supports_message_updates
                        )
                    ):
                        tapped_queue.task_done()
                        continue
                    if _included_in_snapshot(event, snapshot_generation):
                        tapped_queue.task_done()
                        continue
                    try:
                        yield cast('TaskEvent', event)
                    finally:
                        tapped_queue.task_done()
                except QueueShutDown:
                    if request_id is not None and self._claim_lost:
                        raise ClaimLostError(self._task_id) from None
                    break
        finally:
            await self._detach(tapped_queue)

    async def follow(
        self,
        *,
        request: RequestContext | None = None,
        opening: QueuedInput | None = None,
        in_use: bool = False,
    ) -> AsyncGenerator[TaskEvent, None]:
        """Yields a live stream's events across turns, until the task ends.

        With `request`, the stream opens with the reply to it, a `Task` or a
        `Message`. Otherwise it opens with the task: right after `opening`
        is saved, or as it is now. If `opening` is declined, its `outcome`
        says why. Unlike `subscribe`, the stream includes the
        `TaskMessageUpdateEvent` of each live input.
        """
        tapped_queue, request_id = await self._attach(
            request, in_use, evict_on_full=True
        )
        try:
            marker = None if request else await self._open_live(opening)
            if request is None and marker is None:
                # The task closed its agent queue between _attach and _open_live.
                task = await self._task_manager.get_task()
                if task is not None:
                    yield task
                return
            events = _drain(tapped_queue)
            opened, first = await self._await_live_opening(
                events, marker, request_id
            )
            if first is not None:
                yield first
                if is_final_event(first):
                    return
            if not opened:
                if self._claim_lost or (
                    first is not None and not is_final_event(first)
                ):
                    raise InternalError(
                        message='Task stream interrupted; reconnect to continue'
                    )
                return
            async for event, _ in events:
                if not isinstance(
                    event,
                    _RequestStarted
                    | _RequestCompleted
                    | _Snapshot
                    | _RejectedMarker,
                ):
                    yield event
                    if is_final_event(event):
                        return
            if self._claim_lost or not self._is_finished.is_set():
                raise InternalError(
                    message='Task stream interrupted; reconnect to continue'
                )
        finally:
            await self._detach(tapped_queue)

    async def _await_live_opening(
        self,
        events: AsyncGenerator[tuple[Any, Task | None], None],
        marker: TaskMessageUpdateEvent | _Snapshot | None,
        request_id: uuid.UUID | None,
    ) -> tuple[bool, TaskEvent | None]:
        """Advances `events` to the stream's opening point.

        Returns `(opened, first_event)`: when `opened` is False, the stream
        should end after yielding `first_event` (if any).
        """
        async for event, task in events:
            if event is marker or (
                isinstance(event, _RejectedMarker) and event.target is marker
            ):
                return True, task
            if (
                isinstance(event, _RequestStarted)
                and event.request_id == request_id
            ):
                first = await _first_reply(events)
                return first is not None, first
        if marker is not None:
            # The task ended before the stream's snapshot was taken.
            return False, await self._task_manager.get_task()
        return False, None

    async def _open_live(
        self, opening: QueuedInput | None
    ) -> TaskMessageUpdateEvent | _Snapshot | None:
        """Returns the event a live stream takes its snapshot at, or None if closed."""
        if opening is not None:
            try:
                return await self.admit_input(opening)
            except InputRejectedError as e:
                opening.drop(e.stream_error.code, e.stream_error.message)
            except QueueShutDown:
                opening.drop('FAILED_PRECONDITION', ENDED_MESSAGE)
                return None
        snapshot = _Snapshot()
        try:
            await self._event_queue_agent.enqueue_event(cast('Event', snapshot))
        except QueueShutDown:
            return None
        return snapshot

    async def _attach(
        self,
        request: RequestContext | None,
        in_use: bool,
        *,
        evict_on_full: bool,
    ) -> tuple[EventQueueSink, uuid.UUID | None]:
        """Taps the subscriber queue and queues `request`, if any."""
        async with self._lock_ending_use(in_use):
            if self._released:
                raise ActiveTaskReleasedError(self._task_id)
            if self._is_finished.is_set():
                raise UnsupportedOperationError(
                    f'Task {self._task_id} is already completed.'
                )
            self._reference_count += 1
            tapped_queue = None
            try:
                tapped_queue = await self._event_queue_subscribers.tap(
                    evict_on_full=evict_on_full
                )
                if request is not None:
                    request_id = await self.enqueue_request(request)
                    self._unfinished_turns += 1
                else:
                    request_id = None
            except QueueShutDown:
                # The task finished between the checks above and now.
                self._reference_count -= 1
                if tapped_queue is not None:
                    await tapped_queue.close(immediate=True)
                raise UnsupportedOperationError(
                    f'Task {self._task_id} is already completed.'
                ) from None
        return tapped_queue, request_id

    @contextlib.asynccontextmanager
    async def _lock_ending_use(
        self, in_use: bool
    ) -> AsyncGenerator[None, None]:
        """Holds `_lock`, ending the caller's `try_use` once it is taken.

        The `try_use` ends even if the caller is cancelled while waiting,
        or the task would never be released.
        """
        try:
            await self._lock.acquire()
        finally:
            if in_use:
                self.stop_using()
        try:
            yield
        finally:
            should_cleanup = (
                in_use
                and self._is_finished.is_set()
                and self._reference_count == 0
                and self._pending_users == 0
            )
            self._lock.release()
            if should_cleanup:
                await self._maybe_cleanup()

    async def _detach(self, tapped_queue: EventQueueSink) -> None:
        logger.debug('Subscribe[%s]: Unsubscribing', self._task_id)
        await tapped_queue.close(immediate=True)
        async with self._lock:
            self._reference_count -= 1
        # Evaluate if this was the last subscriber on a finished task.
        await self._maybe_cleanup()
        await self.release_if_idle()

    async def cancel(
        self,
        call_context: ServerCallContext,
        request: CancelTaskRequest | None = None,
    ) -> Task:
        """Cancels the running active task.

        The returned task carries a terminal state, which is written to the
        task store and sent to every stream of the task.

        Concurrency Guarantee:
        Uses `_lock` to ensure we don't attempt to cancel a producer that is
        already winding down or hasn't started. It fires the cancellation signal
        and blocks until the consumer processes the cancellation events.
        """
        logger.debug('Cancel[%s]: Cancelling task', self._task_id)

        producer = None
        async with self._lock:
            # TODO: Conflicts with call_context on the pending request.
            self._task_manager._call_context = call_context
            task = await self._task_manager.get_task()
            request_context = RequestContext(
                call_context=call_context,
                request=request,
                task_id=self._task_id,
                context_id=task.context_id if task else None,
                task=task,
            )
            if not self._is_finished.is_set() and self._producer_task:
                producer = self._producer_task
                logger.debug(
                    'Cancel[%s]: Cancelling producer task', self._task_id
                )
                try:
                    await self._agent_executor.cancel(
                        request_context, self._event_queue_agent
                    )
                    if task is not None:
                        # Saved by the consumer, so streams see it. Dropped
                        # if the executor already ended the task.
                        await self._event_queue_agent.enqueue_event(
                            _canceled_event(task)
                        )
                except Exception as e:
                    logger.exception(
                        'Cancel[%s]: Agent cancel failed', self._task_id
                    )
                    await self._mark_task_as_failed(e)
                    raise
                finally:
                    self._producer_task.cancel()
            else:
                logger.debug(
                    'Cancel[%s]: Task already finished [%s] or producer not started [%s], not cancelling',
                    self._task_id,
                    self._is_finished.is_set(),
                    self._producer_task,
                )

        if producer is not None:
            await asyncio.gather(producer, return_exceptions=True)
            # A producer cancelled before it first ran never closed its queues.
            await self._close_producer_queues()
        await self._is_finished.wait()
        async with self._write_lock:
            self._task_manager._call_context = call_context
            return await self._close_out_cancelled()

    async def _close_out_cancelled(self) -> Task:
        """Writes CANCELED unless the task already reached a terminal state.

        A cleanup-only executor.cancel() may not write a terminal state, and
        a task parked in a non-terminal state (e.g. input-required) has no
        running producer to write one either. Closing it out means a caller
        that cancelled is never left polling a live task. Another replica
        may write in between; the close-out then applies to its state.
        """
        for _ in range(_MAX_APPEND_ATTEMPTS):
            self._task_manager.invalidate()
            task = await self._task_manager.get_task()
            if not task:
                raise RuntimeError('Task should have been created')
            if task.status.state in TERMINAL_TASK_STATES:
                return task
            await self._claim.ensure_active()
            status = TaskStatus(state=TaskState.TASK_STATE_CANCELED)
            status.timestamp.FromDatetime(datetime.now(UTC))
            event = TaskStatusUpdateEvent(
                task_id=task.id,
                context_id=task.context_id,
                status=status,
            )
            try:
                cancelled = await self._task_manager.save_task_event(event)
            except ConcurrentTaskModificationError:
                continue
            if cancelled is None:
                raise RuntimeError('Task should have been created')
            # The queues are closed by now, so this write is published here.
            await self._publish(event)
            await send_push_notification(self._push_sender, cancelled.id, event)
            return cancelled
        raise InternalError(
            message=f'Task {self._task_id} could not be cancelled due to concurrent modifications'
        )

    async def append_client_message(
        self,
        message: Message,
        if_generation_match: int | None,
        call_context: ServerCallContext,
    ) -> Task:
        """Adds a follow-up client message to the task as one change.

        The message is saved before its turn starts. Raises
        `TaskGenerationMismatchError` if `if_generation_match` is set and
        differs from the task's generation, and `UnsupportedOperationError`
        if the task is terminal; in both cases nothing is saved.
        """
        for _ in range(_MAX_APPEND_ATTEMPTS):
            async with self._write_lock:
                # The consumer is excluded while the lock is held, so the
                # follow-up's own context can scope this read and write.
                request_context = self._task_manager._call_context
                self._task_manager._call_context = call_context
                try:
                    await self._claim.ensure_active()
                    self._task_manager.invalidate()
                    task = await self._task_manager.get_task()
                    if task is None:
                        raise TaskNotFoundError
                    terminal = task.status.state in TERMINAL_TASK_STATES
                    if not terminal:
                        if (
                            if_generation_match is not None
                            and task.generation != if_generation_match
                        ):
                            raise TaskGenerationMismatchError.for_task(
                                task.id, if_generation_match, task.generation
                            )
                        prev_gen = task.generation
                        update = TaskMessageUpdateEvent(
                            task_id=task.id,
                            context_id=task.context_id,
                            message=message,
                        )
                        try:
                            saved = (
                                await self._task_manager.append_client_message(
                                    message, event=update
                                )
                            )
                        except ConcurrentTaskModificationError:
                            # Another replica wrote in between; re-check.
                            continue
                        if saved.generation > prev_gen:
                            saved_copy = Task()
                            saved_copy.CopyFrom(saved)
                            await self._event_queue_subscribers.enqueue_event(
                                cast('Event', (update, saved_copy, None))
                            )
                            await self._publish(update)
                        return saved
                finally:
                    self._task_manager._call_context = request_context
            # Finished elsewhere: this copy has nothing left to run.
            await self._finish_stale()
            raise UnsupportedOperationError(
                message=f'Task {task.id} is in terminal state: '
                f'{TaskState.Name(task.status.state)}'
            )
        raise InternalError(
            message=f'Task {self._task_id} kept changing; message not saved'
        )

    async def _publish(self, event: TaskEvent) -> None:
        """Sends a saved event to other replicas."""
        stream = self._event_stream
        if stream is None:
            return
        versioned_event = VersionedEvent(
            event=event, version=self._task_manager.current_version
        )
        await stream.publish(
            self._task_id,
            versioned_event,
            context=self._task_manager._call_context,
        )

    async def aclose(self) -> None:
        """Force-closes the task's queues and drains its background tasks.

        Provides a bounded, public teardown for the producer and consumer
        ``asyncio.Task``s spawned in ``start()``. Without it, a producer
        wedged in its ``finally`` closing an abandoned subscriber sink can
        survive until event-loop shutdown and surface as
        ``Task was destroyed but it is pending!``.

        Always forces: the queues are closed with ``immediate=True`` and the
        background tasks are cancelled, so teardown is bounded even when a
        subscriber sink was never drained. It is safe to call multiple times.
        """
        # Shut down the request queue first, mirroring the producer's
        # ``finally``. If `start()` was never called, the producer/consumer
        # ``finally`` blocks never run, and without this a caller parked in
        # `enqueue_request()` would wait forever.
        self._request_queue.shutdown(immediate=True)
        await self._event_queue_agent.close(immediate=True)
        await self._event_queue_subscribers.close(immediate=True)
        # Set `_is_finished` and collect the background tasks under `_lock` so
        # this is mutually exclusive with `start()`, which refuses to spawn
        # once `_is_finished` is set. The lock is released before awaiting the
        # tasks, because their teardown re-acquires it.
        async with self._lock:
            self._is_finished.set()
            background_tasks = [
                task
                for task in (self._producer_task, self._consumer_task)
                if task is not None
            ]
            for task in background_tasks:
                task.cancel()
        if background_tasks:
            results = await asyncio.gather(
                *background_tasks, return_exceptions=True
            )
            for result in results:
                # CancelledError is a BaseException, so it is excluded here.
                if isinstance(result, Exception):
                    logger.error('Error during aclose', exc_info=result)
        await self._drop_unread_inputs()
        await self._release_claim()

    async def _finish_stale(self) -> None:
        """Stops a copy whose task reached a terminal state elsewhere."""
        async with self._lock:
            self._is_finished.set()
            self._request_queue.shutdown(immediate=True)

    def try_use(self) -> bool:
        """Keeps the task from being released until `stop_using` is called.

        Returns False if it was already released or finished.
        """
        if self._is_finished.is_set():
            return False
        self._pending_users += 1
        return True

    def stop_using(self) -> None:
        """Ends a `try_use`."""
        self._pending_users -= 1

    async def release_if_idle(self) -> None:
        """Finishes the task if nothing uses it, so its claim is given up.

        Idle means no turn is running or waiting, no live input is waiting
        for a turn, and no subscriber is attached. A follow-up recreates the
        `ActiveTask` from the store.
        """
        async with self._lock:
            if self._is_finished.is_set():
                # A caller (e.g. cancel close-out) may have held _pending_users
                # while the consumer exited; trigger deferred cleanup now.
                should_cleanup = (
                    self._reference_count == 0 and self._pending_users == 0
                )
            else:
                should_cleanup = False
                if (
                    self._producer_task is None
                    # The consumer holds one reference; more means subscribers.
                    or self._reference_count != 1
                    or self._pending_users
                    or self._unfinished_turns
                    or self._request_lock.locked()
                    # A client message is being saved and its turn follows.
                    or self._write_lock.locked()
                    or not self._request_queue.empty()
                    or self._live.has_unread
                ):
                    return
                logger.debug(
                    'ActiveTask[%s]: Releasing idle task', self._task_id
                )
                self._released = True
                self._is_finished.set()
                self._request_queue.shutdown(immediate=True)
                return
        if should_cleanup:
            await self._maybe_cleanup()

    def _on_claim_lost(self) -> None:
        """Stops the agent: another replica has taken the task over."""
        logger.warning(
            'ActiveTask[%s]: Another replica took over the task',
            self._task_id,
        )
        self._claim_lost = True
        self._is_finished.set()
        self._request_queue.shutdown(immediate=True)
        self._live.close_active_inbox()
        if self._producer_task is not None:
            self._producer_task.cancel()

    async def _release_claim(self) -> None:
        if not self._claim_released:
            self._claim_released = True
            await self._claim.release(self._on_claim_lost)

    async def _maybe_cleanup(self) -> None:
        """Triggers cleanup if task is finished and has no subscribers.

        Concurrency Guarantee:
        Protected by `_lock` to prevent race conditions where a new subscriber
        attaches at the exact moment the task decides to garbage collect itself.
        """
        async with self._lock:
            logger.debug(
                'Cleanup[%s]: Subscribers count: %d is_finished: %s',
                self._task_id,
                self._reference_count,
                self._is_finished.is_set(),
            )

            if not (
                self._is_finished.is_set()
                and self._reference_count == 0
                and self._pending_users == 0
            ):
                return
            if self._on_cleanup:
                logger.debug('Cleanup[%s]: Triggering cleanup', self._task_id)
                self._on_cleanup(self)
        await self._release_claim()

    async def _mark_task_as_failed(self, exception: Exception) -> Task | None:
        logger.debug('Marking task %s as failed: %s', self._task_id, exception)
        task = None
        if self._task_created.is_set():
            try:
                task = await self._task_manager.get_task()
                if (
                    task is not None
                    and task.status.state not in TERMINAL_TASK_STATES
                ):
                    await self._event_queue_agent.enqueue_event(
                        TaskStatusUpdateEvent(
                            task_id=task.id,
                            context_id=task.context_id,
                            status=TaskStatus(
                                state=TaskState.TASK_STATE_FAILED,
                            ),
                        )
                    )
            except QueueShutDown:
                pass
        return task

    @property
    def task_created(self) -> bool:
        """Whether a task exists, so ``get_task()`` will not block."""
        return self._task_created.is_set()

    async def get_task(self) -> Task:
        """Get task from db."""
        await self._task_created.wait()
        task = await self._task_manager.get_task()
        if not task:
            raise RuntimeError('Task should have been created')
        return task


_SUBSCRIBER_TRIPLE = 3


def _unpack_subscriber_item(
    dequeued: Any,
) -> tuple[Any, Task | None, Task | TaskStatusUpdateEvent | None]:
    if len(dequeued) == _SUBSCRIBER_TRIPLE:
        return dequeued
    event, updated_task = dequeued
    return event, updated_task, None


async def _first_reply(
    events: AsyncGenerator[tuple[Any, Task | None], None],
) -> Task | Message | None:
    """The first reply of a turn: a Task or Message, or None if it has none.

    A first event that is not a Task or Message is replaced by the task that
    reflects it.
    """
    async for event, task in events:
        if isinstance(event, _Snapshot | _RejectedMarker):
            continue
        if isinstance(event, Task | Message):
            return event
        if isinstance(event, _RequestCompleted) or task is None:
            return None
        return task
    return None


async def _drain(
    tapped_queue: EventQueueSink,
) -> AsyncGenerator[tuple[Any, Task | None], None]:
    """Yields a live subscriber's (event, task) pairs until the queue closes.

    A failure the consumer passed on is yielded as `TaskStatusUpdateEvent(FAILED)`
    (or the initial failed `Task` if none existed yet), never as a mid-stream
    `Task` snapshot (A2A 1.1 §3.1.2). Raises if no task was written or if the
    sink was evicted for falling behind.
    """
    while True:
        try:
            dequeued = await tapped_queue.dequeue_event()
        except QueueShutDown:
            if tapped_queue.evicted:
                raise InternalError(
                    message='The stream fell too far behind the task'
                ) from None
            return
        tapped_queue.task_done()
        event, updated_task, live_event = _unpack_subscriber_item(dequeued)
        if live_event is not None:
            event = live_event
        elif isinstance(event, BaseException):
            if updated_task is not None:
                event = updated_task
            else:
                raise event
        yield event, updated_task
