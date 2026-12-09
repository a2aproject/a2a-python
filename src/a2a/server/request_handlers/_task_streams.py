"""Unified local and cross-replica task stream subscriptions.

Shared by `DefaultRequestHandler` and `LiveStreamHandler` so neither
reaches into the other's private fields and remote-tailing / terminal checks
stay consistent across `SubscribeToTask` and `SendLiveMessage`.
"""

from __future__ import annotations

from contextlib import aclosing
from typing import TYPE_CHECKING

from a2a.server.agent_execution.active_task import ActiveTaskReleasedError
from a2a.types.a2a_pb2 import (
    Message,
    Task,
    TaskMessageUpdateEvent,
    TaskState,
    TaskStatusUpdateEvent,
)
from a2a.utils.constants import INTERRUPTED_TASK_STATES, TERMINAL_TASK_STATES
from a2a.utils.errors import TaskNotFoundError, UnsupportedOperationError
from a2a.utils.task import is_final_event
from a2a.utils.versions import version_supports_message_updates


if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from a2a.server.agent_execution.active_task import ActiveTask
    from a2a.server.agent_execution.active_task_registry import (
        ActiveTaskRegistry,
    )
    from a2a.server.cluster.event_stream import TaskEventStream, VersionedEvent
    from a2a.server.context import ServerCallContext
    from a2a.server.events import TaskEvent
    from a2a.server.tasks.task_store import TaskStore
    from a2a.server.tasks.version import TaskVersion


class TaskStreams:
    """Internal helper for subscribing to tasks locally or over `TaskEventStream`."""

    def __init__(
        self,
        registry: ActiveTaskRegistry,
        task_store: TaskStore,
        event_stream: TaskEventStream | None,
    ) -> None:
        self._registry = registry
        self._store = task_store
        self._event_stream = event_stream

    @property
    def has_remote_stream(self) -> bool:
        return self._event_stream is not None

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
        return stream.subscribe(task_id, after=after, context=context)

    @property
    def tracks_generations(self) -> bool:
        return (
            self._event_stream is not None
            and self._event_stream.tracks_generations
        )

    async def subscribe_plain(
        self,
        task_id: str,
        context: ServerCallContext,
        *,
        last_seen_generation: int | None = None,
    ) -> AsyncGenerator[TaskEvent, None]:
        """Serves `SubscribeToTask`: resume by generation, local fast path, or remote tail."""
        task, snapshot_version = await self.get_non_terminal(task_id, context)
        supports_message_updates = version_supports_message_updates(
            context.protocol_version
        )

        stream = self._event_stream
        if (
            last_seen_generation is not None
            and stream is not None
            and stream.tracks_generations
            and 0 < last_seen_generation <= task.generation
        ):
            # Resume: replay what followed the client's generation, with no
            # snapshot first. Otherwise the stream opens with a snapshot,
            # which the spec allows whenever the server cannot replay.
            async for event in self._tail_plain_events(
                self._subscribe_after_generation_raw(
                    stream, task_id, last_seen_generation, context
                ),
                current_generation=task.generation,
                supports_message_updates=supports_message_updates,
            ):
                yield event
            return

        if stream is None:
            active = await self._registry.get_or_create(
                task_id, call_context=context
            )
            async for event in _subscribe_local_guarded(
                active, supports_message_updates=supports_message_updates
            ):
                yield event
            return

        local = await self._registry.get(task_id)
        if local is not None and local.try_use():
            yielded_any = False
            try:
                async for event in _subscribe_local_guarded(
                    local, supports_message_updates=supports_message_updates
                ):
                    yielded_any = True
                    yield event
            except (ActiveTaskReleasedError, UnsupportedOperationError):
                if yielded_any:
                    raise
                task, snapshot_version = await self.get_non_terminal(
                    task_id, context
                )
            else:
                return

        async for event in self.tail_remote_plain(
            task_id, task, snapshot_version, context
        ):
            yield event

    async def tail_remote_plain(
        self,
        task_id: str,
        task: Task,
        snapshot_version: TaskVersion,
        context: ServerCallContext,
    ) -> AsyncGenerator[TaskEvent, None]:
        """Tails a task on another replica for `SubscribeToTask` clients."""
        yield task
        async for event in self._tail_plain_events(
            self.subscribe_raw(task_id, snapshot_version, context),
            current_generation=task.generation,
            after=snapshot_version,
            supports_message_updates=version_supports_message_updates(
                context.protocol_version
            ),
        ):
            yield event

    async def _tail_plain_events(
        self,
        subscription: AsyncGenerator[VersionedEvent, None],
        *,
        current_generation: int,
        after: TaskVersion | None = None,
        supports_message_updates: bool = False,
    ) -> AsyncGenerator[TaskEvent, None]:
        """Yields events until a terminal or current interrupted state.

        `TaskMessageUpdateEvent` is yielded only when `supports_message_updates` is set.
        """
        async with aclosing(subscription):
            async for versioned in subscription:
                if after is not None and not versioned.version.is_after(after):
                    continue
                event = versioned.event
                if (
                    isinstance(event, TaskMessageUpdateEvent)
                    and not supports_message_updates
                ):
                    continue
                yield event
                if isinstance(event, Message):
                    return
                if isinstance(event, TaskStatusUpdateEvent | Task):
                    state = event.status.state
                    if state in TERMINAL_TASK_STATES or (
                        state in INTERRUPTED_TASK_STATES
                        and event.generation >= current_generation
                    ):
                        return

    async def resume_live_from_generation(
        self,
        task_id: str,
        after_generation: int,
        context: ServerCallContext,
    ) -> AsyncGenerator[TaskEvent, None]:
        """Resumes a live stream after `after_generation` with no initial snapshot."""
        stream = self._event_stream
        if stream is None or not stream.tracks_generations:
            raise UnsupportedOperationError(
                message='Resuming by generation requires a generation-tracking event_stream'
            )
        async with aclosing(
            self._subscribe_after_generation_raw(
                stream, task_id, after_generation, context
            )
        ) as subscription:
            async for versioned in subscription:
                yield versioned.event
                if is_final_event(versioned.event):
                    return

    def _subscribe_after_generation_raw(
        self,
        stream: TaskEventStream,
        task_id: str,
        after_generation: int,
        context: ServerCallContext,
    ) -> AsyncGenerator[VersionedEvent, None]:
        return stream.subscribe_after_generation(
            task_id,
            after_generation=after_generation,
            context=context,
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
                yield versioned.event
                if is_final_event(versioned.event):
                    return


async def _subscribe_local_guarded(
    active_task: ActiveTask,
    *,
    supports_message_updates: bool = False,
) -> AsyncGenerator[TaskEvent, None]:
    in_use = True
    try:
        in_use = False
        async for event in active_task.subscribe(
            include_initial_task=True,
            in_use=True,
            supports_message_updates=supports_message_updates,
        ):
            yield event
    finally:
        if in_use:
            active_task.stop_using()
            await active_task.release_if_idle()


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
