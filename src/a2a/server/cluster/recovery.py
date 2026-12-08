"""Fails tasks whose turn stopped with the replica that ran it."""

from __future__ import annotations

import logging
import uuid

from dataclasses import dataclass
from typing import TYPE_CHECKING

from a2a.server.cluster.event_stream import (
    VersionedEvent,
    _stream_accepts_context,
)
from a2a.server.tasks.push_notification_sender import send_push_notification
from a2a.server.tasks.task_manager import (
    _mutation_time,
    _next_generation,
    _timeline_entry,
)
from a2a.types.a2a_pb2 import (
    Message,
    Part,
    Role,
    Task,
    TaskState,
    TaskStatus,
    TaskStatusUpdateEvent,
)
from a2a.utils.constants import TERMINAL_TASK_STATES


if TYPE_CHECKING:
    from a2a.server.cluster.event_stream import TaskEventStream
    from a2a.server.cluster.task_store import VersionedTaskStore
    from a2a.server.context import ServerCallContext
    from a2a.server.tasks.push_notification_sender import (
        PushNotificationSender,
    )


logger = logging.getLogger(__name__)

ABANDONED_TASK_REASON = 'The replica running this task stopped responding.'
SHUTDOWN_REASON = 'The server shut down while the task was running.'


@dataclass(frozen=True)
class FailedTask:
    """A FAILED write made by `fail_task`."""

    task: Task
    event: TaskStatusUpdateEvent
    previous_state: TaskState


async def fail_task(  # noqa: PLR0913
    task_store: VersionedTaskStore,
    task_id: str,
    context: ServerCallContext,
    *,
    reason: str = ABANDONED_TASK_REASON,
    push_sender: PushNotificationSender | None = None,
    event_stream: TaskEventStream | None = None,
) -> FailedTask | None:
    """Marks the task FAILED unless it is already in a terminal state.

    Only invoked when the dead or shutting-down owner still had a turn in
    flight (`turn_running=True`). Any non-terminal state — including an
    interrupted state such as INPUT_REQUIRED where a follow-up user message
    was persisted before the agent emitted WORKING — is transitioned to
    FAILED so remote SubscribeToTask and GetTask waiters unblock.

    The write carries its event, which is also published to `event_stream`,
    so it ends SubscribeToTask streams on every replica. It is applied
    through the store's locking `update()`, so it wins against a replica
    that keeps writing the task, and bumps the version, so that replica
    stops at its next save.
    Returns what was written, or None if nothing was.
    """
    written: list[tuple[TaskState, TaskStatusUpdateEvent]] = []

    def fail(current: Task) -> TaskStatusUpdateEvent | None:
        written.clear()
        if current.status.state in TERMINAL_TASK_STATES:
            return None
        previous_state = current.status.state
        if current.status.HasField('message'):
            current.history.append(current.status.message)
        status = TaskStatus(
            state=TaskState.TASK_STATE_FAILED,
            message=Message(
                message_id=str(uuid.uuid4()),
                role=Role.ROLE_AGENT,
                task_id=task_id,
                context_id=current.context_id,
                parts=[Part(text=reason)],
            ),
        )
        ts = _mutation_time(current)
        status.timestamp.CopyFrom(ts)
        current.status.CopyFrom(status)
        current.updated_at.CopyFrom(ts)
        if task_store.tracks_generations:
            current.generation = _next_generation(current)
            current.timeline.append(
                _timeline_entry(current.generation, ts, status=status)
            )
        else:
            current.generation = 0
        event = TaskStatusUpdateEvent(
            task_id=task_id,
            context_id=current.context_id,
            status=status,
            generation=current.generation,
            timestamp=ts,
        )
        written.append((previous_state, event))
        return event

    stored = await task_store.update(task_id, fail, context=context)
    if stored is None or not written:
        return None
    previous_state, event = written[0]
    if event_stream is not None:
        versioned = VersionedEvent(event=event, version=stored.version)
        if _stream_accepts_context(event_stream, 'publish'):
            # TODO(ISSUE #1374): remove this check once ServerCallContext is a required parameter on TaskEventStream.
            await event_stream.publish(
                task_id,
                versioned,
                context=context,  # ty:ignore[unknown-argument]
            )
        else:
            await event_stream.publish(task_id, versioned)
    await send_push_notification(push_sender, task_id, event)
    return FailedTask(stored.task, event, previous_state)
