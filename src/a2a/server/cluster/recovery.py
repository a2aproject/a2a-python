"""Fails tasks whose turn stopped with the replica that ran it."""

from __future__ import annotations

import logging
import uuid

from dataclasses import dataclass
from typing import TYPE_CHECKING

from a2a.server.cluster.event_stream import VersionedEvent
from a2a.server.tasks.push_notification_sender import send_push_notification
from a2a.server.tasks.task_manager import (
    _mutation_time,
    _next_generation,
    _timeline_entry,
)
from a2a.server.tasks.task_store import ConcurrentTaskModificationError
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
    from a2a.server.context import ServerCallContext
    from a2a.server.tasks.push_notification_sender import (
        PushNotificationSender,
    )
    from a2a.server.tasks.task_store import TaskStore


logger = logging.getLogger(__name__)

ABANDONED_TASK_REASON = 'The replica running this task stopped responding.'
SHUTDOWN_REASON = 'The server shut down while the task was running.'


_MAX_ATTEMPTS = 5


@dataclass(frozen=True)
class FailedTask:
    """A FAILED write made by `fail_task`."""

    task: Task
    event: TaskStatusUpdateEvent
    previous_state: TaskState


async def fail_task(  # noqa: PLR0913
    task_store: TaskStore,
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
    so it ends SubscribeToTask streams on every replica. It bumps the
    version, so a replica still writing the task stops at its next save.
    Returns what was written, or None if nothing was.
    """
    for _ in range(_MAX_ATTEMPTS):
        stored = await task_store.get(task_id, context)
        if stored is None or stored.task.status.state in TERMINAL_TASK_STATES:
            return None
        failed = Task()
        failed.CopyFrom(stored.task)
        if failed.status.HasField('message'):
            failed.history.append(failed.status.message)
        status = TaskStatus(
            state=TaskState.TASK_STATE_FAILED,
            message=Message(
                message_id=str(uuid.uuid4()),
                role=Role.ROLE_AGENT,
                task_id=task_id,
                context_id=failed.context_id,
                parts=[Part(text=reason)],
            ),
        )
        ts = _mutation_time(stored.task)
        status.timestamp.CopyFrom(ts)
        failed.status.CopyFrom(status)
        failed.updated_at.CopyFrom(ts)
        failed.generation = _next_generation(stored.task)
        failed.timeline.append(
            _timeline_entry(failed.generation, ts, status=status)
        )
        event = TaskStatusUpdateEvent(
            task_id=task_id,
            context_id=failed.context_id,
            status=status,
            generation=failed.generation,
            timestamp=ts,
        )
        try:
            version = await task_store.save(
                failed,
                event=event,
                prev=stored.task,
                prev_version=stored.version,
                context=context,
            )
        except ConcurrentTaskModificationError:
            continue
        if event_stream is not None:
            versioned = VersionedEvent(event=event, version=version)
            await event_stream.publish(
                task_id,
                versioned,
                context=context,
            )
        await send_push_notification(push_sender, task_id, event)
        return FailedTask(failed, event, stored.task.status.state)
    raise ConcurrentTaskModificationError(task_id)
