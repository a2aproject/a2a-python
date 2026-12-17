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
import warnings

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, cast

from a2a.server._feature_rules import (
    MESSAGE_UPDATE,
    OPEN_STREAM,
    server_feature_guard,
)
from a2a.server._stream_errors import StreamErrorCode
from a2a.server.agent_execution._live_inbox import (
    ENDED_MESSAGE,
    NO_TURN_MESSAGE,
    STREAM_INTERRUPTED_MESSAGE,
    UNTRACKED_GENERATION_MESSAGE,
    InputRejectedError,
    LiveInbox,
    QueuedInput,
)
from a2a.server.agent_execution.context import RequestContext


if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence

    from a2a.server.agent_execution.agent_executor import AgentExecutor
    from a2a.server.cluster.event_stream import TaskEventStream
    from a2a.server.cluster.work_queue import TaskClaim
    from a2a.server.context import ServerCallContext
    from a2a.server.events.event_queue import TaskEvent
    from a2a.server.tasks.push_notification_sender import (
        PushNotificationSender,
    )
    from a2a.server.tasks.task_manager import TaskManager
    from a2a.utils.feature_guard import FeatureGuard

from a2a.server.cluster.event_stream import publish_event
from a2a.server.cluster.task_store import ConcurrentTaskModificationError
from a2a.server.cluster.version import TaskVersion
from a2a.server.cluster.work_queue import LOCAL_CLAIM, ClaimLostError
from a2a.server.events.event_queue import EventQueue
from a2a.server.events.event_queue_v2 import (
    AsyncQueue,
    Event,
    EventQueueSink,
    EventQueueSource,
    QueueShutDown,
    create_async_queue,
)
from a2a.server.tasks import PushNotificationEvent
from a2a.server.tasks.push_notification_sender import send_push_notification
from a2a.server.tasks.task_manager import update_non_terminal_status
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
    InvalidParamsError,
    TaskGenerationMismatchError,
    TaskNotFoundError,
    UnsupportedOperationError,
)
from a2a.utils.task import is_final_event


# INTERRUPTED_TASK_STATES and TERMINAL_TASK_STATES stay importable from here.
__all__ = [
    'INTERRUPTED_TASK_STATES',
    'TERMINAL_TASK_STATES',
    'ActiveTask',
    'ActiveTaskReleasedError',
    'EventConsumer',
    'QueuedBehindTurnError',
]

logger = logging.getLogger(__name__)

# How many times a task write is tried when it keeps hitting
# `ConcurrentTaskModificationError`.
_MAX_APPEND_ATTEMPTS = 3


@dataclass
class _ClientSaveProgress:
    """Per-request save progress so retries resume without replay."""

    total_updates: int = 0
    message_saved: bool = False
    next_update: int = 0
    attempts: int = 0
    marked_turn: bool = False
    last_saved_version: TaskVersion = TaskVersion.MISSING

    @property
    def any_saved(self) -> bool:
        return self.message_saved or self.next_update > 0

    @property
    def dropped_updates(self) -> int:
        return self.total_updates - self.next_update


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


# Yielded first by `_subscription` and `_follow` once the tap (and any request
# or opening input) is registered.
_ATTACHED = object()


class _CancelCloseOutFailedError(Exception):
    """Internal signal that locking cancel close-out failed in the consumer."""


class QueuedBehindTurnError(Exception):
    """Raised by `attach` when its request was queued behind another turn."""


class _ClientMessage:
    """Live input for the consumer to save, in order with the agent's events."""

    def __init__(self, queued: QueuedInput, update: TaskMessageUpdateEvent):
        self.queued = queued
        self.update = update


class _Snapshot:
    """Asks the consumer to pass the current task to subscribers."""


class _RejectedMarker:
    """Wakes an opening live stream once the consumer has declined or saved its input."""

    def __init__(self, target: TaskMessageUpdateEvent) -> None:
        self.target = target


class _InputTaken:
    """In-band marker sent ahead of events produced after the agent took `target`."""

    def __init__(self, target: QueuedInput) -> None:
        self.target = target


class _TurnEventQueue(EventQueue):
    """Queue passed to `AgentExecutor.execute` for a live-input executor's turn.

    Flushes `_InputTaken` markers into the wrapped FIFO queue ahead of each
    agent event so that any event produced after the agent took an input is
    preceded by that input's marker, letting subscribers tell pre-take events
    from post-take events. Every other attribute delegates to the wrapped queue.
    """

    def __init__(
        self,
        inner: EventQueueSource,
        flush_taken: Callable[[], Awaitable[None]],
    ) -> None:
        self._inner = inner
        self._flush_taken = flush_taken

    async def enqueue_event(self, event: Event) -> None:
        await self._flush_taken()
        await self._inner.enqueue_event(event)

    def __getattr__(self, name: str) -> Any:
        if name == '_inner':
            raise AttributeError(name)
        return getattr(self._inner, name)


class _LoadTurn:
    """Serializes the producer's turn reload through `EventConsumer`.

    Runs the reload on the consumer under `_write_lock` in agent-queue
    order so it cannot race `_save_client_message` and overwrite
    `TaskManager._current_task` with a stale snapshot.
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

    Callers that get the task from `ActiveTaskRegistry.get_or_create` with
    `in_use=True` hold it via `try_use` and do not see this; a later request
    gets a new `ActiveTask`.
    """

    def __init__(self, task_id: str) -> None:
        super().__init__(f'Task {task_id} is already completed.')


def _terminal_status_event(task: Task) -> TaskStatusUpdateEvent:
    """The status event a live stream gets for a task that already ended."""
    event = TaskStatusUpdateEvent(
        task_id=task.id,
        context_id=task.context_id,
        status=task.status,
        generation=task.generation,
    )
    # The time of the write that ended the task; the spec requires it set.
    if task.HasField('updated_at'):
        event.timestamp.CopyFrom(task.updated_at)
        event.status.timestamp.CopyFrom(task.updated_at)
    elif task.status.HasField('timestamp'):
        event.timestamp.CopyFrom(task.status.timestamp)
    return event


def _server_status(state: TaskState, task_manager: TaskManager) -> TaskStatus:
    """A status the server writes itself (cancel, failure).

    When `task_manager` records timelines, `status.timestamp` is left unset so
    the write stamps it with the time it records for `updated_at`, the event
    and the timeline entry. Otherwise (including a manager that does not
    say) it is set to the current time here.
    """
    status = TaskStatus(state=state)
    if getattr(task_manager, '_record_timeline', False) is not True:
        status.timestamp.FromDatetime(datetime.now(timezone.utc))
    return status


def _canceled_event(
    task: Task, task_manager: TaskManager
) -> TaskStatusUpdateEvent:
    return TaskStatusUpdateEvent(
        task_id=task.id,
        context_id=task.context_id,
        status=_server_status(TaskState.TASK_STATE_CANCELED, task_manager),
    )


def _is_duplicate_live_message(task: Task, event: _ClientMessage) -> bool:
    """Whether `event`'s message_id is already in `task.history` with the same role."""
    if not event.update.HasField('message'):
        return False
    msg = event.update.message
    return bool(
        msg.message_id
        and any(
            m.message_id == msg.message_id and m.role == msg.role
            for m in task.history
        )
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
            if (
                self.active_task._cancelling
                and not self.active_task._is_finished.is_set()
                and not self.active_task._claim_lost
            ):
                await self._close_out_cancelling_on_shutdown()
        except _CancelCloseOutFailedError:
            return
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
            task.status.CopyFrom(
                _server_status(TaskState.TASK_STATE_FAILED, task_manager)
            )
            await task_manager.save_task_event(task)
            await self.active_task._publish(task)
            await send_push_notification(
                self.active_task._push_sender, task.id, task
            )
            self.active_task._task_created.set()
            self.active_task._state_settled = True
            return task, task
        if not task or task.status.state in TERMINAL_TASK_STATES:
            if task is not None:
                self.active_task._state_settled = True
            return None, None
        # Stamped with the failure time, which DatabaseTaskStore also uses for
        # last_updated.
        for _ in range(_MAX_APPEND_ATTEMPTS):
            status = _server_status(TaskState.TASK_STATE_FAILED, task_manager)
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
                    if task is not None:
                        self.active_task._state_settled = True
                    return None, None
                continue
            await self.active_task._publish(handled_event)
            await send_push_notification(
                self.active_task._push_sender, task.id, handled_event
            )
            self.active_task._state_settled = True
            return await task_manager.get_task(), handled_event
        # Still conflicting after retries; leave turn_running=True for recovery.
        self.active_task._failed_status_unwritten = True
        return None, None

    async def _process_event(self, event: Event) -> None:
        async with self.active_task._write_lock:
            finished_elsewhere = await self._process_event_locked(event)
        if finished_elsewhere:
            await self.active_task._close_subscriber_queue()
        elif (
            isinstance(event, _RequestCompleted | _ClientMessage | _Snapshot)
            and not self.fenced
        ):
            # release_if_idle checks _write_lock.locked(), so run it outside
            # the write lock once a turn, live input, or snapshot finishes.
            await self.active_task.release_if_idle()

    async def _fence_on_terminal(
        self,
        task: Task,
        *,
        ack_agent_queue: bool = True,
        cancel_producer: bool = True,
    ) -> None:
        """Fences the consumer after another writer ended the task."""
        self.fenced = True
        await self._enqueue_to_subscribers(
            task,
            task,
            publish=False,
            ack_agent_queue=ack_agent_queue,
            live_event=_terminal_status_event(task),
        )
        if cancel_producer:
            producer = self.active_task._producer_task
            if producer is not None and not producer.done():
                producer.cancel()
        await self._handle_terminal_state(task)

    async def _finish_cancel_close_out(
        self,
        cancelled_task: Task,
        cancel_event: TaskStatusUpdateEvent | None,
        *,
        ack_agent_queue: bool = True,
        cancel_producer: bool = True,
    ) -> bool:
        """Fans out a cancel close-out result; True if fenced on another writer."""
        if cancel_event is None:
            await self._fence_on_terminal(
                cancelled_task,
                ack_agent_queue=ack_agent_queue,
                cancel_producer=cancel_producer,
            )
            return True
        await self._enqueue_to_subscribers(
            cancel_event,
            cancelled_task,
            publish=False,
            ack_agent_queue=ack_agent_queue,
        )
        await self._handle_terminal_state(cancelled_task)
        return False

    async def _process_event_locked(self, event: Event) -> bool:
        """Applies `event`; True if another writer had finished the task."""
        if self.fenced:
            self._drop_fenced_event(event)
            return False
        if isinstance(event, _ClientMessage):
            return await self._save_client_message(event)
        try:
            await self._process_event_inner(event)
        except ConcurrentTaskModificationError:
            if self.producer_failed:
                raise
            # Another writer advanced this task
            logger.info(
                'Consumer[%s]: concurrent modification, reloading',
                self.active_task._task_id,
            )
            self.active_task._task_manager.invalidate()
            task = await self.active_task._task_manager.get_task()
            if task is not None and task.status.state in TERMINAL_TASK_STATES:
                if isinstance(event, _LoadTurn) and not event.result.done():
                    event.result.set_result(
                        (task, self.active_task._task_manager.current_version)
                    )
                await self._fence_on_terminal(task)
                return True
            try:
                await self._process_event_inner(event)
            except ConcurrentTaskModificationError:
                if not self.active_task._cancelling:
                    raise
                return await self._handle_cancel_conflict(event)
        return False

    async def _handle_cancel_conflict(self, event: Event) -> bool:
        """Handles a CAS save conflict while cancellation is in progress.

        Non-cancel updates already in flight are dropped so the consumer keeps
        draining subsequent events (including any producer exception or the
        CANCELED update). A CANCELED update falls back to the store's locking
        `update()` while `_event_queue_subscribers` is still open so local
        streams and blocking sends observe CANCELED.
        """
        if not (
            isinstance(event, TaskStatusUpdateEvent)
            and event.status.state == TaskState.TASK_STATE_CANCELED
        ):
            logger.debug(
                'Consumer[%s]: dropping conflicting %s during cancel',
                self.active_task._task_id,
                type(event).__name__,
            )
            self.active_task._event_queue_agent.task_done()
            return False

        status_message = (
            event.status.message if event.status.HasField('message') else None
        )
        try:
            (
                cancelled_task,
                cancel_event,
            ) = await self.active_task._write_canceled_locked(
                status_message=status_message
            )
        except ClaimLostError:
            raise
        except Exception as exc:
            logger.debug(
                'Consumer[%s]: locking cancel close-out failed; '
                'deferring to cancel(): %s',
                self.active_task._task_id,
                exc,
            )
            self.active_task._failed_status_unwritten = True
            self.active_task._event_queue_agent.task_done()
            raise _CancelCloseOutFailedError from exc

        return await self._finish_cancel_close_out(cancelled_task, cancel_event)

    async def _close_out_cancelling_on_shutdown(self) -> None:
        """Writes and fans out CANCELED if the agent queue closed mid-cancel.

        Covers the window where `cancel()` saw no persisted task yet (so it
        could not enqueue a CANCELED event) while the producer had already
        queued the initial Task before being cancelled.
        """
        async with self.active_task._write_lock:
            task = await self.active_task._task_manager.get_task()
            if task is None or task.status.state in TERMINAL_TASK_STATES:
                if task is not None:
                    self.active_task._state_settled = True
                return
            try:
                (
                    cancelled_task,
                    cancel_event,
                ) = await self.active_task._close_out_cancelled_with_event()
            except ClaimLostError:
                self.active_task._on_claim_lost()
                return
            except Exception as exc:  # noqa: BLE001
                logger.debug(
                    'Consumer[%s]: cancel close-out on shutdown failed: %s',
                    self.active_task._task_id,
                    exc,
                )
                self.active_task._failed_status_unwritten = True
                return
            await self._finish_cancel_close_out(
                cancelled_task,
                cancel_event,
                ack_agent_queue=False,
                cancel_producer=False,
            )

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
            event.queued.drop(
                StreamErrorCode.FAILED_PRECONDITION, ENDED_MESSAGE
            )
        elif isinstance(event, _LoadTurn) and not event.result.done():
            event.result.set_result(
                (None, self.active_task._task_manager.current_version)
            )
        self.active_task._event_queue_agent.task_done()

    async def _complete_request(self, event: _RequestCompleted) -> None:
        logger.debug(
            'Consumer[%s]: Request completed', self.active_task._task_id
        )
        # The agent queue is FIFO, so every event of the turn is saved.
        event.version = self.active_task._task_manager.current_version
        # Keep turn_running set while another turn is queued (saved inputs
        # this turn did not read, or a request whose message is saved), so a
        # shutdown or crash before that turn starts still recovers the task
        # instead of stranding a saved message.
        hand_off = (
            self.active_task._unfinished_turns > 1
            and not self.active_task._is_finished.is_set()
        )
        restarted = False
        try:
            if not hand_off:
                # `_ending_turn` lets `_attach` accept a new turn while
                # `turn_ended()` awaits; re-mark `turn_running` if one arrived.
                self.active_task._ending_turn = True
                await self.active_task._claim.turn_ended()
                if (
                    self.active_task._unfinished_turns > 1
                    and not self.active_task._is_finished.is_set()
                ):
                    await self.active_task._claim.turn_started()
                    restarted = True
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
            self.active_task._ending_turn = False
            if not hand_off and not restarted:
                self.active_task._turn_running = False
            self.active_task._request_lock.release()
            self.active_task._unfinished_turns = max(
                0, self.active_task._unfinished_turns - 1
            )

    async def _process_internal_event(self, event: Event) -> bool:
        """Handles internal control events that return early."""
        if isinstance(event, _LoadTurn):
            await self._load_turn(event)
            return True
        if isinstance(event, _InputTaken):
            await self._enqueue_to_subscribers(
                cast('Event', event), None, publish=False
            )
            return True
        if isinstance(event, _Snapshot):
            task = await self.active_task._task_manager.get_task()
            await self._enqueue_to_subscribers(cast('Event', event), task)
            return True
        return False

    async def _process_event_inner(self, event: Event) -> None:
        if await self._process_internal_event(event):
            return
        updated_task = None
        handled_event: (
            Task
            | TaskStatusUpdateEvent
            | TaskArtifactUpdateEvent
            | PushNotificationEvent
            | None
        ) = None

        if isinstance(event, _RequestCompleted):
            await self._complete_request(event)
        elif isinstance(event, _RequestStarted):
            logger.debug(
                'Consumer[%s]: Request started', self.active_task._task_id
            )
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
            if isinstance(event, Task):
                # Sends the saved task, which includes initial client artifacts.
                event = updated_task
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

    async def _save_client_message(self, event: _ClientMessage) -> bool:
        """Saves live input in causal order, then hands it to the agent.

        Returns True if another writer had already finished the task.
        """
        active_task = self.active_task
        task_manager = active_task._task_manager
        await active_task._claim.ensure_active()
        prev_context = task_manager._call_context
        task_manager._call_context = event.queued.input.call_context
        try:
            return await self._save_client_message_with_context(event)
        finally:
            task_manager._call_context = prev_context

    async def _reject_client_message(  # noqa: PLR0913
        self,
        event: _ClientMessage,
        task: Task | None,
        code: str,
        message: str,
        *,
        progress: _ClientSaveProgress | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        """Declines `event` and wakes any opening live stream with `task`."""
        if progress is not None and progress.marked_turn:
            progress.marked_turn = False
            await self._clear_marked_turn()
        event.queued.drop(code, message, metadata=metadata)
        await self._enqueue_to_subscribers(
            cast('Event', _RejectedMarker(event.update)),
            task,
            publish=False,
        )

    async def _check_live_message_preconditions(
        self, event: _ClientMessage, progress: _ClientSaveProgress
    ) -> Task | None:
        """Checks task state and `if_generation_match`; returns Task if admissible."""
        active_task = self.active_task
        task_manager = active_task._task_manager
        task = await task_manager.get_task()
        if task is None or task.status.state in TERMINAL_TASK_STATES:
            await self._reject_client_message(
                event,
                task,
                StreamErrorCode.FAILED_PRECONDITION,
                ENDED_MESSAGE,
                progress=progress,
            )
            return None
        if active_task._is_finished.is_set():
            await self._reject_client_message(
                event,
                task,
                StreamErrorCode.UNAVAILABLE,
                NO_TURN_MESSAGE,
                progress=progress,
            )
            return None
        expected_gen = event.queued.if_generation_match
        if expected_gen is not None:
            if not task_manager._versioned_store.tracks_generations:
                await self._reject_client_message(
                    event,
                    task,
                    StreamErrorCode.FAILED_PRECONDITION,
                    UNTRACKED_GENERATION_MESSAGE,
                    progress=progress,
                )
                return None
            if task.generation != expected_gen:
                # Re-read once in case another replica advanced the task.
                task_manager.invalidate()
                reloaded = await task_manager.get_task()
                if reloaded is not None:
                    task = reloaded
                    if task.status.state in TERMINAL_TASK_STATES:
                        await self._reject_client_message(
                            event,
                            task,
                            StreamErrorCode.FAILED_PRECONDITION,
                            ENDED_MESSAGE,
                            progress=progress,
                        )
                        return None
            if task.generation != expected_gen:
                mismatch = TaskGenerationMismatchError.for_task(
                    task.id, expected_gen, task.generation
                )
                await self._reject_client_message(
                    event,
                    task,
                    StreamErrorCode.ABORTED,
                    mismatch.message,
                    progress=progress,
                    metadata={
                        **(mismatch.data or {}),
                        'reason': 'TASK_GENERATION_MISMATCH',
                    },
                )
                return None
        return task

    def _can_mark_turn(self) -> bool:
        """Whether no turn is currently running or queued on this task."""
        active_task = self.active_task
        return (
            not active_task._live.has_open_inbox
            and not active_task._request_lock.locked()
            and not active_task._turn_running
            and active_task._unfinished_turns == 0
        )

    async def _clear_marked_turn(self) -> None:
        """Clears `turn_running` if no turn is currently running or queued."""
        active_task = self.active_task
        if (
            active_task._live.has_open_inbox
            or active_task._request_lock.locked()
            or active_task._unfinished_turns > 0
            or active_task._claim_lost
        ):
            return
        await active_task._end_turn()

    async def _prepare_live_input(
        self, event: _ClientMessage, progress: _ClientSaveProgress
    ) -> bool:
        """Validates `event` and checks for duplicates before its first write.

        Returns True when the request is ready to persist; False when it has
        already been declined or settled as an idempotent duplicate.
        """
        task_manager = self.active_task._task_manager
        task = await self._check_live_message_preconditions(event, progress)
        if task is None:
            return False
        try:
            # A StreamError must not change the task, so check all updates first.
            task_manager.check_client_artifacts(
                task, event.queued.input.artifact_updates
            )
        except InvalidParamsError as e:
            await self._reject_client_message(
                event,
                task,
                'INVALID_ARGUMENT',
                e.message,
                progress=progress,
            )
            return False
        if _is_duplicate_live_message(task, event):
            # Duplicate message_id already in history: idempotent no-op.
            if progress.marked_turn:
                progress.marked_turn = False
                await self._clear_marked_turn()
            event.queued.mark_saved(task_manager.current_version)
            event.queued.settle()
            await self._enqueue_to_subscribers(
                cast('Event', _RejectedMarker(event.update)),
                task,
                publish=False,
            )
            return False
        return True

    async def _finish_live_input(self, event: _ClientMessage) -> None:
        """Completes a fully saved live input: marks saved, runs hook, delivers."""
        active_task = self.active_task
        task_manager = active_task._task_manager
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
        # Wakes an opening live stream; each saved change was already sent.
        await self._enqueue_to_subscribers(
            cast('Event', _RejectedMarker(event.update)),
            await task_manager.get_task(),
            publish=False,
        )

    async def _stop_partial_live_input(
        self,
        event: _ClientMessage,
        task: Task | None,
        progress: _ClientSaveProgress,
        reason: str,
    ) -> bool:
        """Settles a partially saved live input without emitting StreamError."""
        task_manager = self.active_task._task_manager
        terminal = (
            task is not None and task.status.state in TERMINAL_TASK_STATES
        )
        level = logging.INFO if terminal else logging.WARNING
        logger.log(
            level,
            'Consumer[%s]: %s; saved message=%s, saved_artifacts=%d/%d, '
            'dropped_artifacts=%d',
            self.active_task._task_id,
            reason,
            progress.message_saved,
            progress.next_update,
            progress.total_updates,
            progress.dropped_updates,
        )
        event.queued.mark_saved(task_manager.current_version)
        event.queued.settle()
        if terminal and task is not None:
            await self._fence_on_terminal(task)
            return True
        await self._enqueue_to_subscribers(
            cast('Event', _RejectedMarker(event.update)),
            task,
            publish=False,
        )
        return False

    async def _save_live_steps(
        self, event: _ClientMessage, progress: _ClientSaveProgress
    ) -> None:
        """Persists and announces each remaining step of a live input."""
        active_task = self.active_task
        task_manager = active_task._task_manager
        if event.update.HasField('message') and not progress.message_saved:
            writes_before = task_manager._writes_accepted
            try:
                updated_task = await task_manager.append_client_message(
                    event.update.message,
                    event=event.update,
                )
            except asyncio.CancelledError:
                # `PluginManager.on_task_event` isolates plugin exceptions via
                # `_run_safely`, so only cancellation can interrupt a save after
                # the store accepted its write.
                if task_manager._writes_accepted != writes_before:
                    progress.message_saved = True
                    progress.attempts = 0
                    progress.last_saved_version = task_manager.current_version
                raise
            progress.message_saved = True
            progress.attempts = 0
            progress.last_saved_version = task_manager.current_version
            # A copy, so an opening stream waits for the marker sent below.
            message_event = TaskMessageUpdateEvent()
            message_event.CopyFrom(event.update)
            await active_task._fan_out(message_event, updated_task)
        artifact_updates = event.queued.input.artifact_updates
        while progress.next_update < len(artifact_updates):
            writes_before = task_manager._writes_accepted
            try:
                saved_event, saved = await task_manager.save_client_artifact(
                    artifact_updates[progress.next_update]
                )
            except asyncio.CancelledError:
                if task_manager._writes_accepted != writes_before:
                    progress.next_update += 1
                    progress.attempts = 0
                    progress.last_saved_version = task_manager.current_version
                raise
            progress.next_update += 1
            progress.attempts = 0
            progress.last_saved_version = task_manager.current_version
            await active_task._fan_out(saved_event, saved)

    async def _handle_live_conflict(
        self,
        event: _ClientMessage,
        progress: _ClientSaveProgress,
    ) -> tuple[bool, bool]:
        """Reloads after a save conflict; returns `(done, finished_elsewhere)`."""
        active_task = self.active_task
        task_manager = active_task._task_manager
        logger.info(
            'Consumer[%s]: concurrent modification while saving live input, '
            'reloading',
            active_task._task_id,
        )
        task_manager.invalidate()
        reloaded = await task_manager.get_task()
        if (
            reloaded is not None
            and reloaded.status.state in TERMINAL_TASK_STATES
        ):
            if progress.marked_turn:
                progress.marked_turn = False
                await self._clear_marked_turn()
            if progress.any_saved:
                finished_elsewhere = await self._stop_partial_live_input(
                    event,
                    reloaded,
                    progress,
                    (
                        'task reached terminal state '
                        f'{TaskState.Name(reloaded.status.state)} '
                        'mid-live-input'
                    ),
                )
                return True, finished_elsewhere
            event.queued.drop('FAILED_PRECONDITION', ENDED_MESSAGE)
            await self._fence_on_terminal(reloaded)
            return True, True
        return False, False

    async def _finish_exhausted_live_input(
        self,
        event: _ClientMessage,
        progress: _ClientSaveProgress,
    ) -> bool:
        """Handles a live input whose retries ran out on a non-terminal task."""
        latest = await self.active_task._task_manager.get_task()
        if progress.any_saved:
            return await self._stop_partial_live_input(
                event,
                latest,
                progress,
                f'giving up after {_MAX_APPEND_ATTEMPTS} conflicts mid-live-input',
            )
        await self._reject_client_message(
            event, latest, 'INTERNAL', 'The input could not be saved'
        )
        return False

    async def _mark_turn(self, progress: _ClientSaveProgress) -> None:
        """Records `turn_running=True` before the first write when idle."""
        if progress.marked_turn or not self._can_mark_turn():
            return
        active_task = self.active_task
        # Mark before awaiting so cancellation mid-call (including an isolated
        # work-queue write that still commits) clears `turn_running` if nothing
        # is saved.
        progress.marked_turn = True
        active_task._turn_running = True
        try:
            await active_task._claim.turn_started()
        except ClaimLostError:
            progress.marked_turn = False
            active_task._turn_running = False
            raise

    async def _prepare_and_mark_live_input(
        self, event: _ClientMessage, progress: _ClientSaveProgress
    ) -> bool:
        """Validates before the first write and marks `turn_running` when idle."""
        if not await self._prepare_live_input(event, progress):
            return False
        # If no turn is running or queued yet, record `turn_running=True`
        # durably BEFORE persisting so a crash or shutdown before
        # `_run_producer` dequeues `_LIVE_TURN` triggers recovery instead of
        # stranding an unanswered input.
        await self._mark_turn(progress)
        return True

    async def _settle_failed_live_input(
        self,
        event: _ClientMessage,
        progress: _ClientSaveProgress,
        error: BaseException,
    ) -> None:
        """Cleans up `turn_running` and settles `event.queued` on unexpected failure."""
        if progress.any_saved:
            # At least one write already mutated the task (A2A 1.1 §3.1.12):
            # settle without StreamError and keep `turn_running` set so
            # recovery owns the saved input if no terminal state is persisted.
            version = (
                progress.last_saved_version
                if not progress.last_saved_version.is_missing
                else self.active_task._task_manager.current_version
            )
            event.queued.mark_saved(version)
            event.queued.settle()
            return
        try:
            if progress.marked_turn and not isinstance(error, ClaimLostError):
                progress.marked_turn = False
                await self._clear_marked_turn()
        finally:
            if not isinstance(error, ClaimLostError | asyncio.CancelledError):
                event.queued.drop('INTERNAL', 'The input could not be saved')

    async def _save_client_message_with_context(
        self, event: _ClientMessage
    ) -> bool:
        """Saves a live input step by step, resuming on conflicts without replay."""
        task_manager = self.active_task._task_manager
        progress = _ClientSaveProgress(
            total_updates=len(event.queued.input.artifact_updates)
        )
        try:
            while progress.attempts < _MAX_APPEND_ATTEMPTS:
                if (
                    not progress.any_saved
                    and not await self._prepare_and_mark_live_input(
                        event, progress
                    )
                ):
                    return False
                try:
                    await self._save_live_steps(event, progress)
                except ConcurrentTaskModificationError:
                    progress.attempts += 1
                    done, finished_elsewhere = await self._handle_live_conflict(
                        event, progress
                    )
                    if done:
                        return finished_elsewhere
                    continue
                except InvalidParamsError:
                    if not progress.any_saved:
                        raise
                    if progress.marked_turn:
                        progress.marked_turn = False
                        await self._clear_marked_turn()
                    return await self._stop_partial_live_input(
                        event,
                        await task_manager.get_task(),
                        progress,
                        'remaining live artifact update became invalid '
                        'after concurrent modification',
                    )
                else:
                    await self._finish_live_input(event)
                    progress.marked_turn = False
                    return False

            if progress.marked_turn:
                progress.marked_turn = False
                await self._clear_marked_turn()
            return await self._finish_exhausted_live_input(event, progress)
        except BaseException as e:
            await self._settle_failed_live_input(event, progress, e)
            raise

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
        self.active_task._state_settled = True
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
        ack_agent_queue: bool = True,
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

        if ack_agent_queue:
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
        interrupted_task_timeout: float | None = None,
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
            interrupted_task_timeout: Deprecated and ignored; idle tasks are
                        released immediately once no turn or subscriber holds
                        them.
            claim: This replica's ownership of the task. The agent is
                        stopped if another replica takes the task over.
            live_input: Whether live input that arrives while a turn runs
                        goes to the turn's `RequestContext.inputs`. When
                        False it is declined.
        """
        del interrupted_task_timeout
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
        self._cancelling = False
        self._failed_status_unwritten = False
        # Set once a terminal or interrupted state is persisted (no recovery needed).
        self._state_settled = False
        self._turn_running = False
        self._ending_turn = False
        self._consumer_failed = False
        self._live_input = live_input
        # Set when the task is released while idle; see release_if_idle().
        self._released = False
        self._producer_started = False
        self._consumer_done = False
        self._cleaned_up = False
        # Callers holding this ActiveTask outside a subscription (via
        # `try_use()` or `cancel()`); blocks idle and claim release.
        self._pending_users = 0
        # Turns enqueued onto `_request_queue` whose consumer completion has
        # not finished yet; blocks `release_if_idle()` between
        # `_request_queue.get()` and `_request_lock.acquire()`.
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

        # Serializes producer-side `_InputTaken` marker flushes so concurrent
        # agent tasks inside `execute()` cannot enqueue an event ahead of an
        # in-flight marker when `_event_queue_agent` is backpressured.
        self._taken_flush_lock = asyncio.Lock()

        # _task_created is set when initial version of task is stored in DB.
        self._task_created = asyncio.Event()

        # `_is_finished` is set EXACTLY ONCE when the consumer loop exits, signifying
        # the absolute end of the task's active lifecycle.
        self._is_finished = asyncio.Event()

        # Set once start() either spawns background tasks or aborts/closes.
        self._start_done = asyncio.Event()
        self._background_cleanups: set[asyncio.Task[None]] = set()
        self._pending_turn_end: asyncio.Task[None] | None = None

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

        self._live = LiveInbox(
            task_id,
            live_input=live_input,
            enqueue_live_turn=self._enqueue_live_turn,
        )

        # Register the claim holder last so synchronous loss notifications
        # (for an already-inactive claim) find all fields initialized.
        claim.hold(self._on_claim_lost)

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

    @property
    def has_active_turn(self) -> bool:
        """Whether this replica currently has a turn running or queued.

        Used by the request handler to decide whether a cancel is handled by
        this `ActiveTask` or written directly to the task store. False once
        the task is finished.
        """
        return not self._is_finished.is_set() and (
            self._unfinished_turns > 0
            or self._request_lock.locked()
            or not self._request_queue.empty()
        )

    @property
    def delivers_input_live(self) -> bool:
        """Whether a send for this task should be delivered to live input.

        True when the executor takes live input, the task exists and has not
        finished, and either a turn is running or queued (and not ending) or
        the live inbox still holds active state.
        """
        return (
            self._live_input
            and not self._is_finished.is_set()
            and self._task_created.is_set()
            and (
                (self.has_active_turn and not self._ending_turn)
                or self._live.has_active_state
            )
        )

    def _enqueue_request_nowait(
        self, request_context: RequestContext
    ) -> uuid.UUID:
        request_id = uuid.uuid4()
        self._request_queue.put_nowait(
            (request_context, request_id, contextvars.copy_context())
        )
        return request_id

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
                queued.drop(
                    StreamErrorCode.UNAVAILABLE, 'The input was not taken'
                )
                self._live.untrack(queued)
                raise
            return update

    async def _skip_turn(self, *, started: bool) -> None:
        """Gives up a dequeued turn that has nothing to run."""
        # `_turn_running` may be carried over from the previous turn.
        if started or self._turn_running:
            self._turn_running = False
            await self._claim.turn_ended()
        self._request_lock.release()
        self._unfinished_turns = max(0, self._unfinished_turns - 1)
        self._request_queue.task_done()
        if not started:
            await self.release_if_idle()

    async def _drop_unread_inputs(self) -> None:
        """Settles all unread inputs once this ActiveTask finishes."""
        if not self._live.has_active_state:
            return
        terminal = False
        if self._live.has_unread and not self._claim_lost:
            with contextlib.suppress(Exception):
                # Read the store directly instead of invalidating the shared
                # TaskManager, which `cancel()` may already be using.
                stored = await self._task_manager._versioned_store.get(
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
                if self._claim_lost and self._producer_task is None:
                    await self._abort_unstarted_locked()
                    raise ClaimLostError(self._task_id)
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
                if self._claim_lost:
                    raise ClaimLostError(self._task_id)

                if task:
                    self._task_created.set()
                    if task.status.state in TERMINAL_TASK_STATES:
                        raise UnsupportedOperationError(
                            message=f'Task {task.id} is in terminal state: {TaskState.Name(task.status.state)}'
                        )
                elif not create_task_if_missing:
                    raise TaskNotFoundError

            except BaseException:
                logger.debug(
                    'ActiveTask[%s]: Setup failed, cleaning up',
                    self._task_id,
                )
                await self._abort_unstarted_locked()
                raise

            # Spawn the background tasks that drive the lifecycle.
            self._reference_count += 1
            self._producer_task = asyncio.create_task(
                self._run_producer(), name=f'producer:{self._task_id}'
            )
            self._consumer_task = asyncio.create_task(
                self._run_consumer(), name=f'consumer:{self._task_id}'
            )
            self._start_done.set()
            logger.debug(
                'ActiveTask[%s]: Background tasks created', self._task_id
            )

    def _track_cleanup(self, task: asyncio.Task[None]) -> None:
        self._background_cleanups.add(task)

        def _done(done_task: asyncio.Task[None]) -> None:
            self._background_cleanups.discard(done_task)
            if not done_task.cancelled():
                exc = done_task.exception()
                if exc is not None:
                    logger.error(
                        'ActiveTask[%s]: Background cleanup failed',
                        self._task_id,
                        exc_info=exc,
                    )

        task.add_done_callback(_done)

    async def _close_unstarted_resources(self, *, release_claim: bool) -> None:
        try:
            await self._event_queue_agent.close(immediate=True)
        finally:
            try:
                await self._event_queue_subscribers.close(immediate=True)
            finally:
                if release_claim:
                    await self._release_claim()

    async def _abort_unstarted_locked(self) -> None:
        """Tears down an unstarted task when `start()` fails or is cancelled.

        Must be called while holding `self._lock`. Marks the task finished and
        removes it from the registry synchronously, then closes both event
        queues (and releases the claim if no callers still hold `try_use`) in a
        shielded task so repeated cancellation cannot leave dispatchers or the
        claim leaked.
        """
        self._is_finished.set()
        self._request_queue.shutdown(immediate=True)
        self._start_done.set()
        if (
            self._reference_count == 0
            and not self._cleaned_up
            and self._on_cleanup
        ):
            self._cleaned_up = True
            self._on_cleanup(self)
        cleanup = asyncio.create_task(
            self._close_unstarted_resources(
                release_claim=self._pending_users == 0
            )
        )
        self._track_cleanup(cleanup)
        await asyncio.shield(cleanup)

    async def _abort_if_unstarted(self) -> None:
        """Aborts this task if `start()` was cancelled before running."""
        async with self._lock:
            if self._producer_task is None and not self._start_done.is_set():
                await self._abort_unstarted_locked()

    async def _wait_started(self) -> bool:
        """Waits until `start()` finishes; returns True if background tasks spawned."""
        await self._start_done.wait()
        return self._producer_task is not None

    async def _run_producer(self) -> None:
        """Executes the agent logic.

        This method encapsulates the external `AgentExecutor.execute` call. It ensures
        that regardless of how the agent finishes (success, unhandled exception, or
        cancellation), the underlying `_event_queue` is safely closed, which signals
        the consumer to wind down.

        Concurrency Guarantee:
        Runs as a detached asyncio.Task. Safe to cancel.
        """
        logger.debug('Producer[%s]: Started', self._task_id)
        self._producer_started = True
        try:
            while await self._run_next_turn():
                pass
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
            await self._flush_taken()
            await self._event_queue_agent.enqueue_event(cast('Event', e))

        finally:
            await self._close_producer_queues()
            logger.debug('Producer[%s]: Completed', self._task_id)

    async def _flush_taken(self) -> None:
        """Enqueues `_InputTaken` markers in-band for inputs the agent took."""
        async with self._taken_flush_lock:
            taken: QueuedInput | None = None
            try:
                while (taken := self._live.pop_next_taken()) is not None:
                    await self._event_queue_agent.enqueue_event(
                        cast('Event', _InputTaken(taken))
                    )
                    taken = None
            except BaseException:
                if taken is not None:
                    self._live.requeue_taken(taken)
                raise

    async def _run_next_turn(self) -> bool:
        """Runs one queued turn; returns False when the producer should stop."""
        item = await self._request_queue.get()
        await self._request_lock.acquire()
        # A turn queued behind one that finished the task never runs:
        # the previous turn's events are all saved once the lock is
        # free, so `_is_finished` is already set then.
        if self._released or self._claim_lost or self._is_finished.is_set():
            self._request_lock.release()
            self._unfinished_turns = max(0, self._unfinished_turns - 1)
            self._request_queue.task_done()
            return False
        if isinstance(item, _LiveTurn):
            turn = self._live.next_turn(finished=self._is_finished.is_set())
            if turn is None:
                await self._skip_turn(started=False)
                return True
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
        self._turn_running = True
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
            return True
        try:
            await self._flush_taken()
            await self._event_queue_agent.enqueue_event(cast('Event', started))
            event_queue: EventQueue = (
                _TurnEventQueue(self._event_queue_agent, self._flush_taken)
                if self._live_input
                else self._event_queue_agent
            )
            try:
                # Awaiting the child task propagates producer
                # cancellation.
                await sender_context.run(
                    asyncio.create_task,
                    self._agent_executor.execute(request_context, event_queue),
                )
            finally:
                self._live.close_turn()
            logger.debug(
                'Producer[%s]: Execution finished successfully',
                self._task_id,
            )
            await self._flush_taken()
            await self._event_queue_agent.enqueue_event(
                cast('Event', _RequestCompleted(request_id))
            )
        finally:
            self._request_queue.task_done()
        return True

    async def _close_producer_queues(self) -> None:
        self._request_queue.shutdown(immediate=True)
        await self._event_queue_agent.close(immediate=False)

    async def _close_subscriber_queue(self) -> None:
        """Flushes pending events to subscriber sinks and shuts them down.

        Does not wait for sinks to drain (`sink._queue.join()`), so a slow or
        stopped subscriber cannot stall cancellation, consumer teardown, or
        claim release. Reading subscribers still receive all buffered events
        before observing `QueueShutDown`.
        """
        queue = self._event_queue_subscribers
        async with queue._lock:
            if queue._is_closed and queue._dispatcher_task.done():
                return
            queue._is_closed = True
            queue._incoming_queue.shutdown(immediate=False)
            sinks_to_close = list(queue._sinks)

        if not queue._dispatcher_task.done():
            await queue._join_incoming_queue()
            queue._dispatcher_task_expected_to_cancel = True
            queue._dispatcher_task.cancel()

        for sink in sinks_to_close:
            async with sink._lock:
                if not sink._is_closed:
                    sink._is_closed = True
                    sink._queue.shutdown(immediate=False)
            await queue.remove_sink(sink)

        with contextlib.suppress(asyncio.CancelledError, Exception):
            await queue._dispatcher_task

    async def _run_turn_ended(self) -> None:
        with contextlib.suppress(Exception):
            await self._claim.turn_ended()

    async def _end_turn(self) -> None:
        """Records `turn_ended()` at most once for the current turn.

        Runs `claim.turn_ended()` in a tracked shielded task so a cancellation
        arriving mid-call cannot abort clearing `turn_running` halfway.
        """
        if self._claim_lost:
            return
        if not self._turn_running:
            pending = self._pending_turn_end
            if pending is not None and not pending.done():
                await asyncio.shield(pending)
            return
        self._turn_running = False
        cleanup = asyncio.create_task(self._run_turn_ended())
        self._pending_turn_end = cleanup
        self._track_cleanup(cleanup)
        await asyncio.shield(cleanup)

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
            await self._close_subscriber_queue()
            # A turn that failed or was cancelled never sent _RequestCompleted.
            # Only clear turn_running once a terminal or interrupted state is
            # persisted (or no task was created), so recovery still runs if
            # persistence failed.
            if (
                self._turn_running
                and not self._claim_lost
                and not self._failed_status_unwritten
                and (self._state_settled or not self._task_created.is_set())
            ):
                await self._end_turn()

            if self._producer_task and not self._producer_task.done():
                # Only cancel the producer when the consumer itself aborted
                # (failure with live input, or claim loss); otherwise let it
                # finish naturally.
                if (self._consumer_failed and self._live_input) or (
                    self._claim_lost
                ):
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
                self._consumer_done = True
            logger.debug('Consumer[%s]: Finishing', self._task_id)
            await self._maybe_cleanup()

    async def subscribe(  # noqa: PLR0913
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

        With `in_use`, the caller's `try_use` ends once the subscription is
        attached. `on_turn_start` gets the task version before the first
        saved event of `request`'s turn, and `on_turn_end` the version after
        its last one, just before the subscription ends.
        Payloads newer than the client's declared protocol version in
        `context` (or else `request`), such as `TaskMessageUpdateEvent` for a
        1.0 client, are withheld; a caller that declared no protocol version
        gets the events of a 1.0 client.

        Concurrency Guarantee:
        Uses `_lock` to safely increment and decrement `_reference_count`.
        Safely detaches its queue tap when the client disconnects or the task finishes,
        triggering `_maybe_cleanup()` to potentially garbage collect the ActiveTask.
        """
        subscription = self._subscription(
            request=request,
            include_initial_task=include_initial_task,
            replace_status_update_with_task=replace_status_update_with_task,
            in_use=in_use,
            on_turn_start=on_turn_start,
            on_turn_end=on_turn_end,
            context=context,
        )
        async with contextlib.aclosing(subscription):
            async for event in subscription:
                if event is not _ATTACHED:
                    yield cast('TaskEvent', event)

    async def attach(  # noqa: PLR0913
        self,
        *,
        request: RequestContext | None = None,
        include_initial_task: bool = False,
        replace_status_update_with_task: bool = False,
        in_use: bool = False,
        on_turn_start: Callable[[TaskVersion], None] | None = None,
        on_turn_end: Callable[[TaskVersion], None] | None = None,
        context: ServerCallContext | None = None,
        follow_task: bool = False,
        queue_behind_turn: bool = False,
    ) -> AsyncGenerator[TaskEvent, None]:
        """Subscribes like `subscribe`, attaching before it returns.

        Used by the request handler, which must know a request is queued
        before it admits the next one for the task. When this returns, the
        queue tap exists and `request` is queued, so a request attached later
        runs after it.

        Args:
            request: The request whose turn to run and stream, or None to
                observe the task without running a turn.
            include_initial_task: Whether to yield the current task first.
            replace_status_update_with_task: Whether to yield the updated task
                instead of each `TaskStatusUpdateEvent`.
            in_use: Whether to end the caller's `try_use` once attached.
            on_turn_start: Called with the task version before the first
                saved event of `request`'s turn.
            on_turn_end: Called with the task version after the last saved
                event of `request`'s turn.
            context: The call context; payloads newer than its declared
                protocol version, such as `TaskMessageUpdateEvent` for a 1.0
                client, are withheld. Defaults to `request`'s call context; a
                context that declared no protocol version gets the events of
                a 1.0 client.
            follow_task: For a caller on protocol 1.1 or later, keep the
                stream open after `request`'s turn ends while the task
                exists and is not finished, and end it at a terminal state
                (A2A 1.1 section 3.1.2). Such a stream is evicted if it
                falls behind the task, and then ends with `InternalError`.
            queue_behind_turn: Whether to queue `request` without a stream
                when a turn is running or queued ahead of it.

        Returns:
            The event stream, as `subscribe` would yield it. It must be
            closed, even if it is never iterated.

        Raises:
            ActiveTaskReleasedError: The task was released while idle.
            UnsupportedOperationError: The task is already finished.
            QueuedBehindTurnError: With `queue_behind_turn`, `request` was
                queued behind another turn; there is no stream to close.
        """
        subscription = self._subscription(
            request=request,
            include_initial_task=include_initial_task,
            replace_status_update_with_task=replace_status_update_with_task,
            in_use=in_use,
            on_turn_start=on_turn_start,
            on_turn_end=on_turn_end,
            context=context,
            follow_task=follow_task,
            queue_behind_turn=queue_behind_turn,
        )
        try:
            await anext(subscription)
        except BaseException:
            await subscription.aclose()
            raise
        return cast('AsyncGenerator[TaskEvent, None]', subscription)

    def _can_continue_observing(
        self,
        *,
        open_stream: bool,
        replied: bool,
        last_task: Task | None,
    ) -> bool:
        return (
            open_stream
            and self._task_created.is_set()
            and not replied
            and (
                last_task is None
                or last_task.status.state not in TERMINAL_TASK_STATES
            )
        )

    def _prepare_stream_event(
        self,
        event: Any,
        updated_task: Task | None,
        *,
        replace_status_update_with_task: bool,
        feature_guard: FeatureGuard,
        snapshot_generation: int,
    ) -> tuple[bool, Any]:
        """Applies status replacement and filters non-deliverable events."""
        if replace_status_update_with_task and isinstance(
            event, TaskStatusUpdateEvent
        ):
            logger.debug(
                'Subscriber[%s]: Replacing TaskStatusUpdateEvent with Task: %s',
                self._task_id,
                updated_task,
            )
            event = updated_task
        # Live-stream payloads, which 1.0 clients do not know, and events the
        # initial snapshot already includes are skipped.
        if (
            isinstance(event, _Snapshot | _RejectedMarker | _InputTaken)
            or not feature_guard.allows(MESSAGE_UPDATE, event)
            or _included_in_snapshot(event, snapshot_generation)
        ):
            return False, None
        return True, event

    async def _observe_after_turn(
        self,
        tapped_queue: EventQueueSink,
        feature_guard: FeatureGuard,
        *,
        replace_status_update_with_task: bool,
        snapshot_generation: int,
    ) -> AsyncGenerator[TaskEvent, None]:
        """Follows a task on `tapped_queue` after the request's turn completes."""
        while True:
            try:
                dequeued = await tapped_queue.dequeue_event()
                event, updated_task, live_event = _unpack_subscriber_item(
                    dequeued
                )
                if live_event is not None:
                    # Another turn's failure or a remote finish, as the status
                    # event a stream gets (never a raw exception or a
                    # mid-stream `Task`).
                    event = live_event
                logger.debug(
                    'Subscriber[%s] Dequeued event [%s]:\n %s\nUpdated task:\n%s\n',
                    self._task_id,
                    type(event).__name__,
                    event,
                    updated_task,
                )
                if isinstance(event, _RequestStarted):
                    tapped_queue.task_done()
                    logger.debug(
                        'Subscriber[%s]: Request started',
                        self._task_id,
                    )
                    continue
                if isinstance(event, BaseException | _RequestCompleted):
                    # Another request's error (its FAILED status, if written,
                    # came as `live_event`) or another turn's completion.
                    tapped_queue.task_done()
                    continue
                deliver, prepared = self._prepare_stream_event(
                    event,
                    updated_task,
                    replace_status_update_with_task=replace_status_update_with_task,
                    feature_guard=feature_guard,
                    snapshot_generation=snapshot_generation,
                )
                if not deliver:
                    tapped_queue.task_done()
                    continue
                try:
                    yield cast('TaskEvent', prepared)
                finally:
                    tapped_queue.task_done()
                if is_final_event(prepared):
                    return
            except QueueShutDown:
                if tapped_queue.evicted:
                    raise InternalError(
                        message='The stream fell too far behind the task'
                    ) from None
                if self._claim_lost:
                    raise ClaimLostError(self._task_id) from None
                # The task stopped here without a terminal state.
                raise InternalError(
                    message='Task stream interrupted; reconnect to continue'
                ) from None

    async def _subscription(  # noqa: PLR0912, PLR0913, PLR0915
        self,
        *,
        request: RequestContext | None,
        include_initial_task: bool,
        replace_status_update_with_task: bool,
        in_use: bool,
        on_turn_start: Callable[[TaskVersion], None] | None,
        on_turn_end: Callable[[TaskVersion], None] | None,
        follow_task: bool = False,
        queue_behind_turn: bool = False,
        context: ServerCallContext | None = None,
    ) -> AsyncGenerator[object, None]:
        """Yields `_ATTACHED` once attached, then the events of `subscribe`."""
        logger.debug('Subscribe[%s]: New subscriber', self._task_id)
        if context is None and request is not None:
            context = request.call_context
        feature_guard = server_feature_guard(context)
        open_stream = (
            follow_task
            and request is not None
            and feature_guard.allows(OPEN_STREAM, None)
        )

        # Passive observers (request is None) and streams that outlive their
        # turn can be evicted if they fall behind so they cannot wedge
        # dispatch. Other request-driving subscriptions must never be
        # silently evicted mid-turn.
        tapped_queue, request_id = await self._attach(
            request,
            in_use,
            evict_on_full=(request is None or open_stream),
            queue_behind_turn=queue_behind_turn,
        )
        # Set once the request's turn ends and the stream should follow the task.
        should_observe = False
        # The task as of the stream's position, and whether the turn replied
        # with a Message; `_is_finished` may already reflect later turns.
        last_task: Task | None = None
        replied = False

        # The tap may still receive events the snapshot already includes.
        snapshot_generation = 0
        # A request queued behind a running turn must not take that turn's
        # events, such as its final state, as its own.
        own_turn_started = request_id is None
        try:
            yield _ATTACHED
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
                    if updated_task is not None:
                        last_task = updated_task
                    logger.debug(
                        'Subscriber[%s] Dequeued event [%s]:\n %s\nUpdated task:\n%s\n',
                        self._task_id,
                        type(event).__name__,
                        event,
                        updated_task,
                    )
                    if isinstance(event, BaseException):
                        tapped_queue.task_done()
                        logger.debug(
                            'Subscriber[%s]: Raising exception: %s',
                            self._task_id,
                            event,
                        )
                        raise event

                    # Acknowledge internal lifecycle events before skipping them.
                    if isinstance(event, _RequestCompleted):
                        tapped_queue.task_done()
                        if request_id is None or event.request_id != request_id:
                            continue
                        logger.debug(
                            'Subscriber[%s]: Request completed',
                            self._task_id,
                        )
                        if on_turn_end is not None:
                            on_turn_end(event.version)
                        should_observe = self._can_continue_observing(
                            open_stream=open_stream,
                            replied=replied,
                            last_task=last_task,
                        )
                        break
                    if isinstance(event, _RequestStarted):
                        tapped_queue.task_done()
                        logger.debug(
                            'Subscriber[%s]: Request started',
                            self._task_id,
                        )
                        if event.request_id != request_id:
                            continue
                        own_turn_started = True
                        if on_turn_start is not None:
                            on_turn_start(event.version)
                        continue
                    if not own_turn_started:
                        tapped_queue.task_done()
                        continue
                    deliver, prepared = self._prepare_stream_event(
                        event,
                        updated_task,
                        replace_status_update_with_task=replace_status_update_with_task,
                        feature_guard=feature_guard,
                        snapshot_generation=snapshot_generation,
                    )
                    if not deliver:
                        tapped_queue.task_done()
                        continue
                    if isinstance(prepared, Message):
                        replied = True
                    try:
                        yield cast('TaskEvent', prepared)
                    finally:
                        tapped_queue.task_done()
                except QueueShutDown:
                    if open_stream and tapped_queue.evicted:
                        raise InternalError(
                            message='The stream fell too far behind the task'
                        ) from None
                    if request_id is not None and self._claim_lost:
                        raise ClaimLostError(self._task_id) from None
                    break

            if should_observe:
                async with contextlib.aclosing(
                    self._observe_after_turn(
                        tapped_queue,
                        feature_guard,
                        replace_status_update_with_task=replace_status_update_with_task,
                        snapshot_generation=snapshot_generation,
                    )
                ) as followed:
                    async for item in followed:
                        yield item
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
        says why. The stream includes the `TaskMessageUpdateEvent` of each
        live message, whatever protocol version the caller declared.
        """
        stream = self._follow(request=request, opening=opening, in_use=in_use)
        async with contextlib.aclosing(stream):
            async for event in stream:
                if event is not _ATTACHED:
                    yield cast('TaskEvent', event)

    async def attach_follow(
        self,
        *,
        request: RequestContext | None = None,
        opening: QueuedInput | None = None,
        in_use: bool = False,
    ) -> AsyncGenerator[TaskEvent, None]:
        """Follows like `follow`, attaching before it returns.

        When this returns, the queue tap exists and `request` is queued or
        `opening` admitted, so a request attached later runs after it. The
        returned stream must be closed, even if it is never iterated.
        """
        stream = self._follow(request=request, opening=opening, in_use=in_use)
        try:
            await anext(stream)
        except BaseException:
            await stream.aclose()
            raise
        return cast('AsyncGenerator[TaskEvent, None]', stream)

    async def _follow(
        self,
        *,
        request: RequestContext | None,
        opening: QueuedInput | None,
        in_use: bool,
    ) -> AsyncGenerator[object, None]:
        """Yields `_ATTACHED` once attached, then the events of `follow`."""
        tapped_queue, request_id = await self._attach(
            request, in_use, evict_on_full=True
        )
        try:
            marker = None if request else await self._open_live(opening)
            yield _ATTACHED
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
                    raise InternalError(message=STREAM_INTERRUPTED_MESSAGE)
                return
            async for event, _ in events:
                if not isinstance(
                    event,
                    _RequestStarted
                    | _RequestCompleted
                    | _Snapshot
                    | _RejectedMarker
                    | _InputTaken,
                ):
                    yield event
                    if is_final_event(event):
                        return
            if self._claim_lost or not self._is_finished.is_set():
                raise InternalError(message=STREAM_INTERRUPTED_MESSAGE)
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
                opening.drop(StreamErrorCode.FAILED_PRECONDITION, ENDED_MESSAGE)
                return None
        snapshot = _Snapshot()
        try:
            await self._event_queue_agent.enqueue_event(cast('Event', snapshot))
        except QueueShutDown:
            return None
        return snapshot

    async def attach_input(
        self,
        queued: QueuedInput,
        *,
        in_use: bool = False,
        replace_status_update_with_task: bool = False,
        context: ServerCallContext | None = None,
        follow_task: bool = False,
    ) -> AsyncGenerator[TaskEvent, None]:
        """Admits `queued` and returns its event stream, attaching before it returns.

        When this returns, the subscriber tap exists and `queued` is admitted,
        so a request handled later cannot overtake it. The returned stream
        yields the `Task` as saved with `queued`, then the task's subsequent
        events. Payloads newer than the declared protocol version in `context`
        (or else `queued.input.call_context`), such as `TaskMessageUpdateEvent`
        for a 1.0 or undeclared caller, are withheld. With `follow_task=True`
        for a caller on protocol 1.1 or later, the stream stays open across
        interrupted states, turn completion, and deduplicated inputs until a
        terminal state (A2A 1.1 section 3.1.2). Otherwise it ends at a
        terminal event, an interrupted state or turn completion after the agent
        took `queued`, or right after the first item when `queued` was
        deduplicated. The stream must be closed, even if it is never iterated.

        Raises:
            ActiveTaskReleasedError: The task was released while idle.
            InputRejectedError: Admission declined `queued`; nothing was saved.
        """
        stream = self._attach_input(
            queued,
            in_use=in_use,
            replace_status_update_with_task=replace_status_update_with_task,
            context=context,
            follow_task=follow_task,
        )
        try:
            await anext(stream)
        except BaseException:
            await stream.aclose()
            raise
        return cast('AsyncGenerator[TaskEvent, None]', stream)

    async def _attach_input(
        self,
        queued: QueuedInput,
        *,
        in_use: bool,
        replace_status_update_with_task: bool,
        context: ServerCallContext | None = None,
        follow_task: bool = False,
    ) -> AsyncGenerator[object, None]:
        """Yields `_ATTACHED` once attached and admitted, then `attach_input` events."""
        if context is None:
            context = queued.input.call_context
        feature_guard = server_feature_guard(context)
        open_stream = follow_task and feature_guard.allows(OPEN_STREAM, None)
        try:
            tapped_queue, _ = await self._attach(
                None, in_use, evict_on_full=True
            )
        except ActiveTaskReleasedError:
            raise
        except UnsupportedOperationError as e:
            queued.drop(StreamErrorCode.FAILED_PRECONDITION, e.message)
            raise InputRejectedError(
                StreamErrorCode.FAILED_PRECONDITION, e.message
            ) from None
        try:
            try:
                marker = await self.admit_input(queued)
            except InputRejectedError as e:
                queued.drop(e.stream_error.code, e.stream_error.message)
                raise
            except QueueShutDown:
                queued.drop(StreamErrorCode.FAILED_PRECONDITION, ENDED_MESSAGE)
                raise InputRejectedError(
                    StreamErrorCode.FAILED_PRECONDITION, ENDED_MESSAGE
                ) from None
            yield _ATTACHED
            async with contextlib.aclosing(_drain(tapped_queue)) as events:
                opening, duplicate = await self._await_input_opening(
                    tapped_queue, events, queued, marker
                )
            yield opening
            if open_stream:
                if self._can_continue_observing(
                    open_stream=open_stream,
                    replied=False,
                    last_task=opening,
                ):
                    async with contextlib.aclosing(
                        self._observe_after_turn(
                            tapped_queue,
                            feature_guard,
                            replace_status_update_with_task=(
                                replace_status_update_with_task
                            ),
                            snapshot_generation=0,
                        )
                    ) as followed:
                        async for item in followed:
                            yield item
                return
            if duplicate or is_final_event(opening):
                return
            async with contextlib.aclosing(_drain(tapped_queue)) as events:
                async for item in self._tail_input(
                    events,
                    queued,
                    opening,
                    replace_status_update_with_task=(
                        replace_status_update_with_task
                    ),
                    feature_guard=feature_guard,
                ):
                    yield item
        finally:
            await self._detach(tapped_queue)

    async def _await_input_opening(
        self,
        tapped_queue: EventQueueSink,
        events: AsyncGenerator[tuple[Any, Task | None], None],
        queued: QueuedInput,
        marker: TaskMessageUpdateEvent,
    ) -> tuple[Task, bool]:
        """Waits for `queued` to settle and returns `(opening_task, duplicate)`."""
        opening: Task | None = None
        duplicate = False
        try:
            async for event, task in events:
                if event is marker:
                    opening = task
                    break
                if (
                    isinstance(event, _RejectedMarker)
                    and event.target is marker
                ):
                    opening = task
                    duplicate = True
                    break
        except Exception:
            # `_drain` raises here only when the sink was evicted or when
            # `EventConsumer` forwarded an arbitrary producer/consumer failure
            # without writing a `FAILED` task (e.g., after a terminal state or
            # a failed save). Re-raise eviction; otherwise let `queued.saved`
            # and `queued.outcome` below decide the caller's error.
            if tapped_queue.evicted:
                raise
        saved_version = await asyncio.shield(queued.saved)
        if saved_version is None:
            error = await asyncio.shield(queued.outcome)
            if error is None:
                raise InputRejectedError(
                    StreamErrorCode.UNAVAILABLE, NO_TURN_MESSAGE
                )
            raise InputRejectedError.from_stream_error(error)
        if opening is None:
            if self._claim_lost:
                raise ClaimLostError(self._task_id)
            raise InternalError(message=STREAM_INTERRUPTED_MESSAGE)
        return opening, duplicate

    async def _tail_input(
        self,
        events: AsyncGenerator[tuple[Any, Task | None], None],
        queued: QueuedInput,
        opening: Task,
        *,
        replace_status_update_with_task: bool,
        feature_guard: FeatureGuard,
    ) -> AsyncGenerator[TaskEvent, None]:
        """Yields task events after `opening` until the turn taking `queued` stops."""
        taken = False
        latest_task: Task = opening
        last_yielded_task: Task = opening
        async for event, updated_task in events:
            if isinstance(event, _InputTaken):
                taken = taken or event.target is queued
                continue
            if isinstance(event, _RequestCompleted):
                if taken:
                    if (
                        replace_status_update_with_task
                        and latest_task is not last_yielded_task
                    ):
                        yield latest_task
                    return
                continue
            if isinstance(event, _RequestStarted | _Snapshot | _RejectedMarker):
                continue
            if updated_task is not None:
                latest_task = updated_task
            if not feature_guard.allows(MESSAGE_UPDATE, event):
                continue
            out: TaskEvent = (
                updated_task
                if (
                    replace_status_update_with_task
                    and isinstance(event, TaskStatusUpdateEvent)
                    and updated_task is not None
                )
                else event
            )
            if isinstance(out, Task):
                last_yielded_task = out
            yield out
            if _ends_input_stream(event, taken=taken):
                return
        if self._claim_lost:
            raise ClaimLostError(self._task_id)
        raise InternalError(message=STREAM_INTERRUPTED_MESSAGE)

    async def _attach(
        self,
        request: RequestContext | None,
        in_use: bool,
        *,
        evict_on_full: bool,
        queue_behind_turn: bool = False,
    ) -> tuple[EventQueueSink, uuid.UUID | None]:
        """Taps the subscriber queue and queues `request`, if any.

        Raises:
            QueuedBehindTurnError: With `queue_behind_turn`, a turn is running or
                queued ahead of `request`, which was queued without a tap.
        """
        async with self._lock_ending_use(in_use):
            if self._released:
                raise ActiveTaskReleasedError(self._task_id)
            if self._is_finished.is_set():
                raise UnsupportedOperationError(
                    f'Task {self._task_id} is already completed.'
                )
            if (
                queue_behind_turn
                and request is not None
                and self.has_active_turn
                and not self._ending_turn
            ):
                # Decided under `_lock` and queued without awaiting, so no
                # turn can slip in between.
                try:
                    self._enqueue_request_nowait(request)
                except QueueShutDown:
                    raise UnsupportedOperationError(
                        f'Task {self._task_id} is already completed.'
                    ) from None
                self._unfinished_turns += 1
                raise QueuedBehindTurnError
            self._reference_count += 1
            logger.debug(
                'Subscribe[%s]: Subscribers count: %d',
                self._task_id,
                self._reference_count,
            )
            tapped_queue = None
            try:
                tapped_queue = await self._event_queue_subscribers.tap(
                    evict_on_full=evict_on_full
                )
                if request is not None:
                    # A live-input turn can be queued without `_lock` while
                    # awaiting `tap()`; re-check and queue without awaiting.
                    behind = (
                        queue_behind_turn
                        and self.has_active_turn
                        and not self._ending_turn
                    )
                    request_id = self._enqueue_request_nowait(request)
                    self._unfinished_turns += 1
                    if behind:
                        raise QueuedBehindTurnError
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
            except BaseException:
                self._reference_count -= 1
                if tapped_queue is not None:
                    close_tap = asyncio.create_task(
                        tapped_queue.close(immediate=True)
                    )
                    self._track_cleanup(close_tap)
                    await asyncio.shield(close_tap)
                raise
        return tapped_queue, request_id

    def _schedule_release_if_idle(self) -> None:
        """Schedules `release_if_idle()` without awaiting `_lock` inline."""
        task = asyncio.create_task(self.release_if_idle())
        self._track_cleanup(task)

    @contextlib.asynccontextmanager
    async def _lock_ending_use(
        self, in_use: bool
    ) -> AsyncGenerator[None, None]:
        """Holds `_lock`, ending the caller's `try_use` once it is taken.

        The `try_use` ends even if the caller is cancelled while waiting,
        and deferred idle/cleanup checks are scheduled so the task and its
        claim are never leaked when `acquire()` or subscription setup is
        cancelled.
        """
        acquired = False
        try:
            await self._lock.acquire()
            acquired = True
        finally:
            if in_use:
                self.stop_using()
                if not acquired:
                    self._schedule_release_if_idle()
        exited_with_error = False
        try:
            yield
        except BaseException:
            exited_with_error = True
            raise
        finally:
            should_cleanup = in_use and self._needs_cleanup_locked()
            self._lock.release()
            if should_cleanup:
                cleanup = asyncio.create_task(self._maybe_cleanup())
                self._track_cleanup(cleanup)
                await asyncio.shield(cleanup)
            elif in_use and exited_with_error:
                self._schedule_release_if_idle()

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
        close_agent_queue = False
        # Hold `_pending_users` until `_close_out_cancelled()` finishes so
        # `_maybe_cleanup()` does not release the claim when the consumer exits.
        self._pending_users += 1
        try:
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
                    self._cancelling = True
                    try:
                        await self._agent_executor.cancel(
                            request_context, self._event_queue_agent
                        )
                        if task is not None:
                            # Saved by the consumer, so streams see it. Dropped
                            # if the executor already ended the task.
                            await self._event_queue_agent.enqueue_event(
                                _canceled_event(task, self._task_manager)
                            )
                    except BaseException as e:
                        self._cancelling = False
                        if isinstance(e, Exception):
                            logger.exception(
                                'Cancel[%s]: Agent cancel failed', self._task_id
                            )
                            await self._mark_task_as_failed(e)
                        raise
                    finally:
                        self._producer_task.cancel()
                        close_agent_queue = not self._producer_started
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
                if not self._event_queue_agent.is_closed():
                    await self._close_producer_queues()
            await self._is_finished.wait()
            async with self._write_lock:
                self._task_manager._call_context = call_context
                result = await self._close_out_cancelled()
            if result.status.state in TERMINAL_TASK_STATES:
                self._state_settled = True
                await self._end_turn()
            return result
        finally:
            try:
                if (
                    close_agent_queue
                    and not self._event_queue_agent.is_closed()
                ):
                    await self._close_producer_queues()
            finally:
                self._pending_users -= 1
            await self._maybe_cleanup()

    async def _write_canceled_unlocked(
        self,
    ) -> tuple[Task, TaskStatusUpdateEvent | None] | None:
        """Tries to write CANCELED via CAS; returns None if all retries conflict."""
        for _ in range(_MAX_APPEND_ATTEMPTS):
            self._task_manager.invalidate()
            task = await self._task_manager.get_task()
            if not task:
                raise RuntimeError('Task should have been created')
            if task.status.state in TERMINAL_TASK_STATES:
                return task, None
            await self._claim.ensure_active()
            event = _canceled_event(task, self._task_manager)
            try:
                cancelled = await self._task_manager.save_task_event(event)
            except ConcurrentTaskModificationError:
                continue
            if cancelled is None:
                raise RuntimeError('Task should have been created')
            # This write does not go through the agent queue (closed by now),
            # so it is published and pushed here.
            await self._publish(event)
            await send_push_notification(self._push_sender, cancelled.id, event)
            return cancelled, event
        return None

    async def _close_out_cancelled(self) -> Task:
        """Writes CANCELED unless the task already reached a terminal state.

        Used when the consumer exited without saving a terminal state: for
        example a task that was released while idle in a non-terminal state
        such as input-required, or a close-out by the consumer that failed
        on a conflict. A caller that cancelled is then never left polling a
        live task. The task is reloaded before the write, so a write by
        another replica is not lost. A task that reached another terminal
        state, e.g. COMPLETED, is returned as it is.
        """
        task, _ = await self._close_out_cancelled_with_event()
        return task

    async def _close_out_cancelled_with_event(
        self,
    ) -> tuple[Task, TaskStatusUpdateEvent | None]:
        """Writes CANCELED via CAS with locking fallback, returning the event."""
        unlocked_result = await self._write_canceled_unlocked()
        if unlocked_result is not None:
            return unlocked_result
        return await self._write_canceled_locked()

    async def _write_canceled_locked(
        self,
        *,
        status_message: Message | None = None,
    ) -> tuple[Task, TaskStatusUpdateEvent | None]:
        """Writes CANCELED via `store.update()`, returning `(task, event)`.

        Returns `(task, None)` when another writer already moved the task to a
        terminal state.
        """
        await self._claim.ensure_active()
        store = self._task_manager._versioned_store
        call_context = self._task_manager._call_context

        def build_status(_current: Task) -> TaskStatus:
            status = TaskStatus(state=TaskState.TASK_STATE_CANCELED)
            if status_message is not None:
                status.message.CopyFrom(status_message)
            return status

        try:
            stored, transition = await update_non_terminal_status(
                store, self._task_id, build_status, context=call_context
            )
        except ConcurrentTaskModificationError as e:
            raise InternalError(
                message=(
                    f'Task {self._task_id} could not be cancelled due to '
                    'concurrent modifications'
                )
            ) from e
        if stored is None:
            raise RuntimeError('Task should have been created')
        if transition is None:
            self._task_manager.invalidate()
            return stored.task, None

        await self._task_manager.adopt_external_write(
            stored,
            transition.from_state,
            transition.event,
            context=call_context,
        )
        await self._publish(transition.event)
        await send_push_notification(
            self._push_sender, stored.task.id, transition.event
        )
        return stored.task, transition.event

    def _check_append_preconditions(
        self,
        task: Task,
        if_generation_match: int | None,
        artifact_updates: Sequence[TaskArtifactUpdateEvent],
    ) -> None:
        """Checks `if_generation_match` and `artifact_updates` before any write."""
        if if_generation_match is not None:
            if not self._task_manager._versioned_store.tracks_generations:
                raise UnsupportedOperationError(
                    message=UNTRACKED_GENERATION_MESSAGE
                )
            if task.generation != if_generation_match:
                raise TaskGenerationMismatchError.for_task(
                    task.id,
                    if_generation_match,
                    task.generation,
                )
        # Rejects a bad update before anything is saved.
        self._task_manager.check_client_artifacts(task, artifact_updates)

    async def _append_steps(
        self,
        task: Task,
        message: Message | None,
        artifact_updates: Sequence[TaskArtifactUpdateEvent],
        progress: _ClientSaveProgress,
    ) -> Task:
        """Persists and announces each remaining step of a follow-up request."""
        saved = task
        if message is not None and not progress.message_saved:
            update = TaskMessageUpdateEvent(
                task_id=task.id,
                context_id=task.context_id,
                message=message,
            )
            saved = await self._task_manager.append_client_message(
                message, event=update
            )
            progress.message_saved = True
            progress.attempts = 0
            await self._fan_out(update, saved)
        while progress.next_update < len(artifact_updates):
            event, saved = await self._task_manager.save_client_artifact(
                artifact_updates[progress.next_update]
            )
            progress.next_update += 1
            progress.attempts = 0
            await self._fan_out(event, saved)
        return saved

    def _stop_partial_append(
        self,
        task: Task,
        progress: _ClientSaveProgress,
        reason: str,
        on_incomplete: Callable[[], None] | None,
    ) -> Task:
        """Logs a partial follow-up save, invokes `on_incomplete`, and returns `task`."""
        level = (
            logging.INFO
            if task.status.state in TERMINAL_TASK_STATES
            else logging.WARNING
        )
        logger.log(
            level,
            'ActiveTask[%s]: %s; saved message=%s, saved_artifacts=%d/%d, '
            'dropped_artifacts=%d',
            self._task_id,
            reason,
            progress.message_saved,
            progress.next_update,
            progress.total_updates,
            progress.dropped_updates,
        )
        if on_incomplete is not None:
            on_incomplete()
        return task

    async def _finish_exhausted_append(
        self,
        progress: _ClientSaveProgress,
        call_context: ServerCallContext,
        on_incomplete: Callable[[], None] | None,
    ) -> Task:
        """Handles exhausted conflicts in `append_client_message`."""
        if not progress.any_saved:
            raise InternalError(
                message=f'Task {self._task_id} kept changing; message not saved'
            )
        async with self._write_lock:
            request_context = self._task_manager._call_context
            self._task_manager._call_context = call_context
            try:
                self._task_manager.invalidate()
                latest = await self._task_manager.get_task()
            finally:
                self._task_manager._call_context = request_context
        if latest is None:
            raise TaskNotFoundError
        if latest.status.state in TERMINAL_TASK_STATES:
            await self._finish_stale()
            return self._stop_partial_append(
                latest,
                progress,
                (
                    'task reached terminal state '
                    f'{TaskState.Name(latest.status.state)} mid-request'
                ),
                on_incomplete,
            )
        return self._stop_partial_append(
            latest,
            progress,
            f'giving up after {_MAX_APPEND_ATTEMPTS} conflicts mid-request',
            on_incomplete,
        )

    async def append_client_message(
        self,
        message: Message | None,
        if_generation_match: int | None,
        call_context: ServerCallContext,
        artifact_updates: Sequence[TaskArtifactUpdateEvent] = (),
        *,
        on_incomplete: Callable[[], None] | None = None,
    ) -> Task:
        """Adds follow-up client input to the task before its turn starts.

        `message` (if any) is saved first, then each artifact update in
        order, one change and one event each (A2A 1.1 section 3.2.1). Raises
        `TaskGenerationMismatchError` if `if_generation_match` is set and
        differs from the task's generation, and `UnsupportedOperationError`
        if the task is terminal before anything is saved; in both cases
        nothing is saved. On a concurrent modification conflict, reloads and
        resumes from the failed step without replaying saved steps. If part of
        the request was already saved and the task reaches a terminal state or
        conflicts exhaust retries, stops without error, invokes `on_incomplete`
        if provided, and returns the reloaded task.
        """
        progress = _ClientSaveProgress(total_updates=len(artifact_updates))
        while progress.attempts < _MAX_APPEND_ATTEMPTS:
            terminal_task: Task | None = None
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
                    if task.status.state in TERMINAL_TASK_STATES:
                        terminal_task = task
                    else:
                        if not progress.any_saved:
                            self._check_append_preconditions(
                                task, if_generation_match, artifact_updates
                            )
                        try:
                            return await self._append_steps(
                                task, message, artifact_updates, progress
                            )
                        except ConcurrentTaskModificationError:
                            # Another writer changed the task; reload and resume
                            # from the failed step.
                            progress.attempts += 1
                            continue
                        except InvalidParamsError:
                            if not progress.any_saved:
                                raise
                            current = await self._task_manager.get_task()
                            return self._stop_partial_append(
                                current or task,
                                progress,
                                'remaining artifact update became invalid '
                                'after concurrent modification',
                                on_incomplete,
                            )
                finally:
                    self._task_manager._call_context = request_context
            # Finished elsewhere: this copy has nothing left to run.
            assert terminal_task is not None  # noqa: S101
            await self._finish_stale()
            if progress.any_saved:
                return self._stop_partial_append(
                    terminal_task,
                    progress,
                    (
                        'task reached terminal state '
                        f'{TaskState.Name(terminal_task.status.state)} '
                        'mid-request'
                    ),
                    on_incomplete,
                )
            raise UnsupportedOperationError(
                message=f'Task {terminal_task.id} is in terminal state: '
                f'{TaskState.Name(terminal_task.status.state)}'
            )
        return await self._finish_exhausted_append(
            progress, call_context, on_incomplete
        )

    async def _fan_out(self, event: TaskEvent, saved: Task) -> None:
        """Sends a saved client change to subscribers, other replicas and push."""
        saved_copy = Task()
        saved_copy.CopyFrom(saved)
        await self._event_queue_subscribers.enqueue_event(
            cast('Event', (event, saved_copy, None))
        )
        await self._publish(event)
        if isinstance(event, TaskArtifactUpdateEvent):
            await send_push_notification(self._push_sender, saved.id, event)

    async def _publish(self, event: TaskEvent) -> None:
        """Sends a saved event to other replicas."""
        await publish_event(
            self._event_stream,
            self._task_id,
            event,
            self._task_manager.current_version,
            self._task_manager._call_context,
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
            self._start_done.set()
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
        cleanups = list(self._background_cleanups)
        if cleanups:
            await asyncio.gather(*cleanups, return_exceptions=True)
        await self._drop_unread_inputs()
        await self._release_claim()

    async def _finish_stale(self) -> None:
        """Stops a copy whose task reached a terminal state elsewhere."""
        async with self._lock:
            self._state_settled = True
            self._is_finished.set()
            self._request_queue.shutdown(immediate=True)

    async def finish_from_remote(
        self,
        event: Task | TaskStatusUpdateEvent,
        task: Task,
    ) -> None:
        """Ends this task locally after a remote write persisted a terminal state.

        Used by the request handler after it wrote a terminal state directly
        to the task store, for example when it cancels a task that another
        replica runs. Delivers the terminal event to local subscribers without
        republishing to the shared event stream, and shuts down the idle
        producer and consumer so local streams end cleanly. Does nothing if
        the task is already finished.

        Args:
            event: The event that was written, or `task` itself to deliver the
                whole task.
            task: The stored task after the write.
        """
        close_agent_queue = False
        async with self._lock:
            if self._is_finished.is_set():
                return
            task_copy = Task()
            task_copy.CopyFrom(task)
            event_to_send: Event = task_copy if event is task else event
            if event is task:
                # Live streams never get a mid-stream `Task`.
                item: tuple[Any, ...] = (
                    event_to_send,
                    task_copy,
                    _terminal_status_event(task_copy),
                )
            else:
                item = (event_to_send, task_copy)
            await self._event_queue_subscribers.enqueue_event(cast('Any', item))
            self._state_settled = True
            self._is_finished.set()
            self._request_queue.shutdown(immediate=True)
            producer = self._producer_task
            if producer is not None and not producer.done():
                producer.cancel()
                close_agent_queue = not self._producer_started
        if close_agent_queue and not self._event_queue_agent.is_closed():
            await self._close_producer_queues()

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

    def schedule_idle_release(self) -> None:
        """Deprecated no-op; idle tasks are released immediately."""
        warnings.warn(
            'ActiveTask.schedule_idle_release is deprecated and ignored: '
            'idle tasks are now released immediately once no turn or '
            'subscriber holds them.',
            DeprecationWarning,
            stacklevel=2,
        )

    def cancel_idle_release(self) -> None:
        """Deprecated no-op; idle tasks are released immediately."""
        warnings.warn(
            'ActiveTask.cancel_idle_release is deprecated and ignored: '
            'idle tasks are now released immediately once no turn or '
            'subscriber holds them.',
            DeprecationWarning,
            stacklevel=2,
        )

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
                should_cleanup = self._needs_cleanup_locked()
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
            if (
                not self._producer_started
                and not self._event_queue_agent.is_closed()
            ):
                self._track_cleanup(
                    asyncio.create_task(
                        self._event_queue_agent.close(immediate=True)
                    )
                )

    async def _release_claim(self) -> None:
        pending = self._pending_turn_end
        if pending is not None and not pending.done():
            with contextlib.suppress(Exception):
                await asyncio.shield(pending)
        if not self._claim_released:
            self._claim_released = True
            await self._claim.release(self._on_claim_lost)

    def _cleanup_actions_locked(self) -> tuple[bool, bool]:
        """Returns `(release_claim, run_cleanup)`; caller must hold `_lock`."""
        if not self._is_finished.is_set() or self._pending_users != 0:
            return False, False
        release_claim = not self._claim_released and (
            self._consumer_done or self._consumer_task is None
        )
        run_cleanup = self._reference_count == 0 and not self._cleaned_up
        return release_claim, run_cleanup

    def _needs_cleanup_locked(self) -> bool:
        return any(self._cleanup_actions_locked())

    async def _maybe_cleanup(self) -> None:
        """Triggers cleanup if task is finished and has no subscribers.

        Releases the task claim as soon as the consumer and any pending callers
        are done, without waiting for slow subscribers to finish draining.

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
            release_claim, run_cleanup = self._cleanup_actions_locked()
            if run_cleanup:
                self._cleaned_up = True
                if self._on_cleanup:
                    logger.debug(
                        'Cleanup[%s]: Triggering cleanup', self._task_id
                    )
                    self._on_cleanup(self)
        if release_claim:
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


def _ends_input_stream(event: TaskEvent, *, taken: bool) -> bool:
    if is_final_event(event):
        return True
    return (
        taken
        and isinstance(event, TaskStatusUpdateEvent | Task)
        and event.status.state in INTERRUPTED_TASK_STATES
    )


async def _first_reply(
    events: AsyncGenerator[tuple[Any, Task | None], None],
) -> Task | Message | None:
    """The first reply of a turn: a Task or Message, or None if it has none.

    A first event that is not a Task or Message is replaced by the task that
    reflects it.
    """
    async for event, task in events:
        if isinstance(event, _Snapshot | _RejectedMarker | _InputTaken):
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
