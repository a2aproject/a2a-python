"""Unified local and cross-replica task stream subscriptions.

Shared by `DefaultRequestHandlerV2` and `LiveStreamHandler` so neither
reaches into the other's private fields and remote-tailing / terminal checks
stay consistent across `SubscribeToTask` and `SendLiveMessage`.
"""

from __future__ import annotations

from contextlib import aclosing
from typing import TYPE_CHECKING

from a2a.server.agent_execution.active_task import ActiveTaskReleasedError
from a2a.server.cluster.event_stream import _stream_accepts_context
from a2a.server.tasks.task_manager import _cleaned_for
from a2a.types.a2a_pb2 import (
    Task,
    TaskState,
)
from a2a.utils.constants import TERMINAL_TASK_STATES
from a2a.utils.errors import TaskNotFoundError, UnsupportedOperationError
from a2a.utils.task import is_final_event


if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from a2a.server.agent_execution.active_task import ActiveTask
    from a2a.server.agent_execution.active_task_registry import (
        ActiveTaskRegistry,
    )
    from a2a.server.cluster.event_stream import TaskEventStream, VersionedEvent
    from a2a.server.cluster.task_store import VersionedTaskStore
    from a2a.server.cluster.version import TaskVersion
    from a2a.server.context import ServerCallContext
    from a2a.server.events import TaskEvent


class TaskStreams:
    """Internal helper for subscribing to tasks locally or over `TaskEventStream`."""

    def __init__(
        self,
        registry: ActiveTaskRegistry,
        versioned_store: VersionedTaskStore,
        event_stream: TaskEventStream | None,
    ) -> None:
        self._registry = registry
        self._store = versioned_store
        self._event_stream = event_stream

    @property
    def has_remote_stream(self) -> bool:
        return self._event_stream is not None

    async def get(self, task_id: str, context: ServerCallContext) -> Task:
        """Reads `task_id`, raising `TaskNotFoundError`."""
        stored = await self._store.get(task_id, context)
        if stored is None:
            raise TaskNotFoundError
        return stored.task

    async def get_non_terminal(
        self, task_id: str, context: ServerCallContext
    ) -> tuple[Task, TaskVersion]:
        """Reads `task_id`, raising `TaskNotFoundError` or `UnsupportedOperationError`."""
        stored = await self._store.get(task_id, context)
        if stored is None:
            raise TaskNotFoundError
        if stored.task.status.state in TERMINAL_TASK_STATES:
            raise UnsupportedOperationError(
                message=f'Task {task_id} is in terminal state: '
                f'{TaskState.Name(stored.task.status.state)}'
            )
        return stored.task, stored.version

    def subscribe_raw(
        self,
        task_id: str,
        after: TaskVersion,
        context: ServerCallContext,
    ) -> AsyncGenerator[VersionedEvent, None]:
        """Subscribes directly to the configured cross-replica `TaskEventStream`."""
        stream = self._event_stream
        if stream is None:
            raise UnsupportedOperationError(
                message='Streaming a task run by another replica needs an '
                'event_stream'
            )
        if _stream_accepts_context(stream, 'subscribe'):
            # TODO(ISSUE #1374): remove this check once ServerCallContext is a required parameter on TaskEventStream.
            return stream.subscribe(
                task_id,
                after=after,
                context=context,  # ty:ignore[unknown-argument]
            )
        return stream.subscribe(task_id, after=after)

    @property
    def tracks_generations(self) -> bool:
        return (
            self._store.tracks_generations
            and self._event_stream is not None
            and self._event_stream.tracks_generations
        )

    async def can_resume_from_generation(self) -> bool:
        """Whether both store and event stream track generations."""
        stream = self._event_stream
        if not self._store.tracks_generations or stream is None:
            return False
        return stream.tracks_generations

    async def resume_live_from_generation(
        self,
        task_id: str,
        after_generation: int,
        context: ServerCallContext,
    ) -> AsyncGenerator[TaskEvent, None]:
        """Resumes a live stream after `after_generation` with no initial snapshot."""
        stream = self._event_stream
        if stream is None or not await self.can_resume_from_generation():
            raise UnsupportedOperationError(
                message='Resuming by generation requires a generation-tracking event_stream'
            )
        async with aclosing(
            self._subscribe_after_generation_raw(
                stream, task_id, after_generation, context
            )
        ) as subscription:
            async for versioned in subscription:
                event = _cleaned_for(versioned.event, self._store)
                yield event
                if is_final_event(event):
                    return

    def _subscribe_after_generation_raw(
        self,
        stream: TaskEventStream,
        task_id: str,
        after_generation: int,
        context: ServerCallContext,
    ) -> AsyncGenerator[VersionedEvent, None]:
        if _stream_accepts_context(stream, 'subscribe_after_generation'):
            return stream.subscribe_after_generation(
                task_id,
                after_generation=after_generation,
                context=context,
            )
        return stream.subscribe_after_generation(
            task_id, after_generation=after_generation
        )

    async def attach_live(
        self,
        task_id: str,
        context: ServerCallContext,
        *,
        after: TaskVersion | None = None,
    ) -> AsyncGenerator[TaskEvent, None]:
        """Attaches a live stream to an existing task locally or via the log.

        When `after` is supplied (the version at which an opening live message
        was persisted on another replica), remote tailing subscribes from
        `after` *before* yielding the task snapshot so no event between `after`
        and the latest stored snapshot can be missed.
        """
        local = await self._registry.get(task_id)
        if local is not None and local.try_use():
            yielded_any = False
            try:
                async for event in _follow_local_guarded(local):
                    yielded_any = True
                    yield event
            except (ActiveTaskReleasedError, UnsupportedOperationError):
                if yielded_any:
                    raise
                # Task finished or lost its claim before follow() attached;
                # fall through to the store/remote stream below.
            else:
                return
        elif self._event_stream is None:
            try:
                active = await self._registry.get_or_create(
                    task_id, call_context=context
                )
            except UnsupportedOperationError:
                stored = await self._store.get(task_id, context)
                if stored is None:
                    raise
                yield stored.task
                return
            async for event in _follow_local_guarded(active):
                yield event
            return

        async for event in self.tail_remote_live(task_id, context, after=after):
            yield event

    async def tail_remote_live(
        self,
        task_id: str,
        context: ServerCallContext,
        *,
        after: TaskVersion | None = None,
    ) -> AsyncGenerator[TaskEvent, None]:
        """Follows a task on another replica across turns until a terminal state."""
        stored = await self._store.get(task_id, context)
        if stored is None:
            raise TaskNotFoundError
        # Always anchor the subscription to `stored.version`: `stored.task`
        # already reflects every event through `stored.version`, so replaying
        # from an earlier `after` version would duplicate events (such as
        # append=True artifact chunks) that are already in the snapshot.
        replay_after = stored.version
        if stored.task.status.state in TERMINAL_TASK_STATES:
            yield stored.task
            return
        async with aclosing(
            self.subscribe_raw(task_id, replay_after, context)
        ) as subscription:
            yield stored.task
            async for versioned in subscription:
                if not versioned.version.is_after(replay_after):
                    continue
                event = _cleaned_for(versioned.event, self._store)
                yield event
                if is_final_event(event):
                    return


async def _follow_local_guarded(
    active_task: ActiveTask,
) -> AsyncGenerator[TaskEvent, None]:
    in_use = True
    try:
        in_use = False
        async for event in active_task.follow(in_use=True):
            yield event
    finally:
        if in_use:
            active_task.stop_using()
            await active_task.release_if_idle()
