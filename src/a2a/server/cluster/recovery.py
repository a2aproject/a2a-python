"""Fails tasks whose turn stopped with the replica that ran it."""

from __future__ import annotations

import uuid

from dataclasses import dataclass
from typing import TYPE_CHECKING

from a2a.server.cluster.event_stream import publish_event
from a2a.server.tasks.push_notification_sender import send_push_notification
from a2a.server.tasks.task_manager import update_non_terminal_status
from a2a.types.a2a_pb2 import (
    Message,
    Part,
    Role,
    Task,
    TaskState,
    TaskStatus,
    TaskStatusUpdateEvent,
)


if TYPE_CHECKING:
    from a2a.server.cluster.event_stream import TaskEventStream
    from a2a.server.cluster.task_store import VersionedTaskStore
    from a2a.server.cluster.version import TaskVersion
    from a2a.server.context import ServerCallContext
    from a2a.server.tasks.push_notification_sender import (
        PushNotificationSender,
    )


ABANDONED_TASK_REASON = 'The replica running this task stopped responding.'
SHUTDOWN_REASON = 'The server shut down while the task was running.'


@dataclass(frozen=True)
class FailedTask:
    """A FAILED write made by `fail_task`."""

    task: Task
    event: TaskStatusUpdateEvent
    previous_state: TaskState
    version: TaskVersion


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

    def build_status(current: Task) -> TaskStatus:
        return TaskStatus(
            state=TaskState.TASK_STATE_FAILED,
            message=Message(
                message_id=str(uuid.uuid4()),
                role=Role.ROLE_AGENT,
                task_id=task_id,
                context_id=current.context_id,
                parts=[Part(text=reason)],
            ),
        )

    _, transition = await update_non_terminal_status(
        task_store, task_id, build_status, context=context
    )
    if transition is None:
        return None
    stored = transition.stored
    await publish_event(
        event_stream, task_id, transition.event, stored.version, context
    )
    await send_push_notification(push_sender, task_id, transition.event)
    return FailedTask(
        stored.task,
        transition.event,
        transition.from_state,
        stored.version,
    )
