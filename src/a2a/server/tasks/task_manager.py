from __future__ import annotations

import logging

from dataclasses import dataclass
from typing import TYPE_CHECKING

from google.protobuf.timestamp_pb2 import Timestamp

from a2a.plugins.types import TaskEventInfo
from a2a.types.a2a_pb2 import (
    Artifact,
    Message,
    Task,
    TaskArtifactUpdateEvent,
    TaskMessageUpdateEvent,
    TaskState,
    TaskStatus,
    TaskStatusUpdateEvent,
    TimelineEntry,
)
from a2a.utils.constants import TERMINAL_TASK_STATES
from a2a.utils.errors import InvalidAgentResponseError, InvalidParamsError
from a2a.utils.telemetry import trace_function


if TYPE_CHECKING:
    from collections.abc import Callable

    from a2a.plugins.manager import PluginManager
    from a2a.server.cluster.task_store import StoredTask, VersionedTaskStore
    from a2a.server.cluster.version import TaskVersion
    from a2a.server.context import ServerCallContext
    from a2a.server.events.event_queue import Event, TaskEvent
    from a2a.server.tasks.task_change_notifier import TaskChangeNotifier
    from a2a.server.tasks.task_store import TaskStore


logger = logging.getLogger(__name__)


def _next_generation(task: Task) -> int:
    """Returns the `generation` the next save gives `task`."""
    return task.generation + 1


def _mutation_time(
    prev: Task | None, proposed: Timestamp | None = None
) -> Timestamp:
    """Returns the time to record for a write that follows `prev`."""
    ts = Timestamp()
    if proposed is not None and proposed.ByteSize():
        ts.CopyFrom(proposed)
    else:
        ts.GetCurrentTime()
    if prev is not None and prev.HasField('updated_at'):
        last = prev.updated_at
        if (ts.seconds, ts.nanos) < (last.seconds, last.nanos):
            ts.CopyFrom(last)
    return ts


def _timeline_entry(
    generation: int,
    timestamp: Timestamp,
    *,
    message: Message | None = None,
    status: TaskStatus | None = None,
) -> TimelineEntry:
    """Builds a timeline entry for a client `message` or an agent `status`."""
    entry = TimelineEntry(
        generation=generation,
        message=message,
        status=status,
        timestamp=timestamp,
    )
    if status is not None:
        entry.status.timestamp.CopyFrom(timestamp)
    return entry


def _record_status_change(
    task: Task, status: TaskStatus, *, tracks_generations: bool
) -> tuple[int, Timestamp]:
    """Applies a server-written `status` to `task` outside `TaskManager`.

    Used by the writes that go through `VersionedTaskStore.update` (cancel,
    failure recovery). Sets the status, `updated_at` and the next
    `generation`, and appends the timeline entry when generations are
    tracked. Returns the generation and the write time, which the caller puts
    on the status event.
    """
    ts = _mutation_time(task)
    status.timestamp.CopyFrom(ts)
    task.status.CopyFrom(status)
    task.updated_at.CopyFrom(ts)
    if tracks_generations:
        task.generation = _next_generation(task)
        task.timeline.append(
            _timeline_entry(task.generation, ts, status=status)
        )
    else:
        task.generation = 0
    return task.generation, ts


def _set_generation_bounds(
    new_artifact: Artifact,
    existing_artifact: Artifact | None,
    generation: int,
) -> None:
    """Sets the generation bounds of an artifact update.

    `start_generation` is set  only once: when the artifact first appears.
    `end_generation` is the generation of the latest update.
    """
    if existing_artifact is not None and existing_artifact.start_generation:
        new_artifact.start_generation = existing_artifact.start_generation
    else:
        new_artifact.start_generation = generation
    new_artifact.end_generation = generation


@trace_function()
def append_artifact_to_task(task: Task, event: TaskArtifactUpdateEvent) -> None:
    """Helper method for updating a Task object with new artifact data from an event.

    Handles creating the artifacts list if it doesn't exist, adding new artifacts,
    and appending parts to existing artifacts based on the `append` flag in the event.
    Also sets the artifact's generation bounds.

    Args:
        task: The `Task` object to modify.
        event: The `TaskArtifactUpdateEvent` containing the artifact data.
    """
    new_artifact_data: Artifact = event.artifact
    artifact_id: str = new_artifact_data.artifact_id
    append_parts: bool = event.append

    existing_artifact: Artifact | None = None
    existing_artifact_list_index: int | None = None

    # Find existing artifact by its id
    for i, art in enumerate(task.artifacts):
        if art.artifact_id == artifact_id:
            existing_artifact = art
            existing_artifact_list_index = i
            break

    # On the event first: a new or replaced artifact is copied from it below.
    _set_generation_bounds(
        new_artifact_data, existing_artifact, _next_generation(task)
    )

    if not append_parts:
        # This represents the first chunk for this artifact index.
        if existing_artifact_list_index is not None:
            # Replace the existing artifact entirely with the new data
            logger.debug(
                'Replacing artifact at id %s for task %s', artifact_id, task.id
            )
            task.artifacts[existing_artifact_list_index].CopyFrom(
                new_artifact_data
            )
        else:
            # Append the new artifact since no artifact with this index exists yet
            logger.debug(
                'Adding new artifact with id %s for task %s',
                artifact_id,
                task.id,
            )
            task.artifacts.append(new_artifact_data)
    elif existing_artifact:
        # Append new parts to the existing artifact's part list
        logger.debug(
            'Appending parts to artifact id %s for task %s',
            artifact_id,
            task.id,
        )
        existing_artifact.parts.extend(new_artifact_data.parts)
        existing_artifact.metadata.update(
            dict(new_artifact_data.metadata.items())
        )
        existing_artifact.start_generation = new_artifact_data.start_generation
        existing_artifact.end_generation = new_artifact_data.end_generation
        if new_artifact_data.HasField('updated_at'):
            existing_artifact.updated_at.CopyFrom(new_artifact_data.updated_at)
    else:
        # A2A spec (Section 4.2.2 TaskArtifactUpdateEvent,
        # https://a2a-protocol.org/v1.0.0/specification/#422-taskartifactupdateevent):
        #   "append — If true, the content of this artifact should be
        #    appended to a previously sent artifact."
        # append=True with no prior artifact of this ID is an agent
        # protocol violation (#1038).
        raise InvalidAgentResponseError(
            f'append=True for nonexistent artifact_id={artifact_id!r} '
            f'in task {task.id!r}. The artifact must be created (append=False) '
            f'before appending parts to it.'
        )


@dataclass(frozen=True)
class StatusTransition:
    """The result of writing a new status to a non-terminal task."""

    stored: StoredTask
    from_state: TaskState
    event: TaskStatusUpdateEvent


async def update_non_terminal_status(
    store: VersionedTaskStore,
    task_id: str,
    build_status: Callable[[Task], TaskStatus],
    *,
    context: ServerCallContext,
) -> tuple[StoredTask | None, StatusTransition | None]:
    """Transitions a non-terminal task's status through `store.update()`.

    Leaves terminal tasks untouched. When the task is non-terminal, moves any
    existing status message into `history`, applies the status returned by
    `build_status` with a UTC timestamp, advances `generation` when
    `store.tracks_generations` is enabled (or stamps 0 otherwise), and records
    the matching `TaskStatusUpdateEvent`.

    Returns:
        `(None, None)` if the task does not exist;
        `(stored, None)` if the task was already in a terminal state;
        `(stored, transition)` when the status write was committed.
    """
    written: list[tuple[TaskState, TaskStatusUpdateEvent]] = []

    def apply(current: Task) -> TaskStatusUpdateEvent | None:
        written.clear()
        if current.status.state in TERMINAL_TASK_STATES:
            return None
        from_state = current.status.state
        if current.status.HasField('message'):
            current.history.append(current.status.message)
        generation, ts = _record_status_change(
            current,
            build_status(current),
            tracks_generations=store.tracks_generations,
        )
        event = TaskStatusUpdateEvent(
            task_id=task_id,
            context_id=current.context_id,
            status=current.status,
            generation=generation,
            timestamp=ts,
        )
        written.append((from_state, event))
        return event

    stored = await store.update(task_id, apply, context=context)
    if stored is None:
        return None, None
    if not written:
        return stored, None
    from_state, event = written[0]
    return stored, StatusTransition(stored, from_state, event)


class TaskManager:
    """Helps manage a task's lifecycle during execution of a request.

    Responsible for retrieving, saving, and updating the `Task` object based on
    events received from the agent.
    """

    def __init__(  # noqa: PLR0913
        self,
        task_store: TaskStore | VersionedTaskStore,
        context: ServerCallContext,
        task_id: str | None,
        context_id: str | None,
        initial_message: Message | None,
        plugins: PluginManager | None = None,
        change_notifier: TaskChangeNotifier | None = None,
    ):
        """Initializes the TaskManager.

        Args:
            task_store: The `TaskStore` (or `VersionedTaskStore`) for
                persistence.
            context: The `ServerCallContext` that this task is produced under.
            task_id: The ID of the task, if known from the request.
            context_id: The ID of the context, if known from the request.
            initial_message: The `Message` that initiated the task, if any.
                             Used when creating a new task object.
            plugins: Plugin manager notified of every successful task write
                via `on_task_event`. ``None`` disables the notifications.
            change_notifier: Signaled after every successful task write.
        """
        if task_id is not None and not (isinstance(task_id, str) and task_id):
            raise ValueError('Task ID must be a non-empty string')

        # Imported lazily to avoid an import cycle: the cluster package imports
        # from a2a.server.tasks, which imports this module.
        from a2a.server.cluster.task_store import (  # noqa: PLC0415
            LegacyTaskStoreAdapter,
            VersionedTaskStore,
        )
        from a2a.server.cluster.version import TaskVersion  # noqa: PLC0415

        self.task_store = task_store
        self._versioned_store: VersionedTaskStore = (
            task_store
            if isinstance(task_store, VersionedTaskStore)
            else LegacyTaskStoreAdapter(task_store)
        )
        self._call_context: ServerCallContext = context
        self.task_id = task_id
        self.context_id = context_id
        self._initial_message = initial_message
        self._current_task: Task | None = None
        # Version of `_current_task` as last read/written. MISSING until a
        # versioned store reports a real version.
        self._current_version: TaskVersion = TaskVersion.MISSING
        # Transient: the event currently being persisted, read by _save_task.
        self._pending_event: TaskEvent | None = None
        self._plugins = (
            plugins if plugins is not None and plugins.has_task_hooks else None
        )
        self._change_notifier = change_notifier
        # Bumped on every change to the cached snapshot, so a store read that
        # finishes after a newer write does not replace it.
        self._cache_epoch = 0
        # State of the task as last read from or written to the store, None
        # if it is not known to exist. Tracked separately because writes
        # mutate `_current_task` in place before saving it.
        self._persisted_state: TaskState | None = None
        logger.debug(
            'TaskManager initialized with task_id: %s, context_id: %s',
            task_id,
            context_id,
        )

    def invalidate(self) -> None:
        """Drops the cached snapshot so the next read hits the store.

        Only safe at a request boundary; used to pick up state another replica
        may have advanced.
        """
        from a2a.server.cluster.version import TaskVersion  # noqa: PLC0415

        self._current_task = None
        self._current_version = TaskVersion.MISSING
        self._persisted_state = None
        self._cache_epoch += 1

    @property
    def current_version(self) -> TaskVersion:
        """The version of the most recently read/written task snapshot."""
        return self._current_version

    async def adopt_external_write(
        self,
        stored: StoredTask,
        from_state: TaskState | None,
        event: TaskEvent | None,
        *,
        context: ServerCallContext | None = None,
    ) -> None:
        """Adopts a task write made directly against the store.

        Updates the cached snapshot, bumps the cache epoch, notifies change
        waiters, and awaits task observer plugins with the resulting event.
        """
        self._current_task = stored.task
        self._current_version = stored.version
        self._persisted_state = stored.task.status.state
        self._cache_epoch += 1
        if self._change_notifier is not None:
            self._change_notifier.notify(stored.task.id)
        if self._plugins is not None:
            await self._plugins.on_task_event(
                TaskEventInfo(
                    task_id=stored.task.id,
                    from_state=from_state,
                    to_state=stored.task.status.state,
                    event=event,
                    task=stored.task,
                    context=self._call_context if context is None else context,
                )
            )

    async def get_task(self) -> Task | None:
        """Retrieves the current task object, either from memory or the store.

        If `task_id` is set, it first checks the in-memory `_current_task`,
        then attempts to load it from the `task_store`.

        Returns:
            The `Task` object if found, otherwise `None`.
        """
        if not self.task_id:
            logger.debug('task_id is not set, cannot get task.')
            return None

        if self._current_task:
            return self._current_task

        return await self._load_from_store()

    async def _load_from_store(self) -> Task | None:
        """Reads the task from the store and caches it.

        If the cache changed while the read was in flight, the newer cached
        snapshot wins.
        """
        while self.task_id:
            epoch = self._cache_epoch
            stored = await self._versioned_store.get(
                self.task_id, self._call_context
            )
            if epoch != self._cache_epoch:
                if self._current_task is not None:
                    return self._current_task
                # Invalidated during the read; it may predate the change.
                continue
            if stored is None:
                return None
            self._cache_epoch += 1
            self._current_task = stored.task
            self._current_version = stored.version
            self._persisted_state = stored.task.status.state
            return stored.task
        return None

    async def save_task_event(
        self, event: Task | TaskStatusUpdateEvent | TaskArtifactUpdateEvent
    ) -> Task | None:
        """Processes a task-related event (Task, Status, Artifact) and saves the updated task state.

        Ensures task and context IDs match or are set from the event.

        Args:
            event: The task-related event (`Task`, `TaskStatusUpdateEvent`, or `TaskArtifactUpdateEvent`).

        Returns:
            The updated `Task` object after processing the event.

        Raises:
            InvalidParamsError: If the task ID in the event conflicts with the TaskManager's ID
                         when the TaskManager's ID is already set.
        """
        task_id_from_event = (
            event.id if isinstance(event, Task) else event.task_id
        )
        # If task id is known, make sure it is matched
        if self.task_id and self.task_id != task_id_from_event:
            raise InvalidParamsError(
                message=f"Task in event doesn't match TaskManager {self.task_id} : {task_id_from_event}"
            )
        if not self.task_id:
            self.task_id = task_id_from_event
        if self.context_id and self.context_id != event.context_id:
            raise InvalidParamsError(
                message=f"Context in event doesn't match TaskManager {self.context_id} : {event.context_id}"
            )
        if not self.context_id:
            self.context_id = event.context_id

        logger.debug(
            'Processing save of task event of type %s for task_id: %s',
            type(event).__name__,
            task_id_from_event,
        )
        if isinstance(event, Task):
            self._stamp_gen_initial_task(event)
            self._pending_event = event
            try:
                await self._save_task(event)
            finally:
                self._pending_event = None
            return event

        # Apply the event to a copy; _save_task caches it only once the store
        # accepts it. If the save raises, the cached task still matches the
        # store, so the failure path does not take an unsaved terminal state
        # for a saved one, and `prev` is the task as last read. A task that
        # does not exist yet is created by this same save.
        task = Task()
        task.CopyFrom(
            await self.get_task()
            or self._init_task_obj(event.task_id, event.context_id)
        )

        if isinstance(event, TaskStatusUpdateEvent):
            logger.debug(
                'Updating task %s status to: %s', task.id, event.status.state
            )
            if task.status.HasField('message'):
                task.history.append(task.status.message)
            if event.metadata:
                task.metadata.MergeFrom(event.metadata)
            ts = _mutation_time(task, event.status.timestamp)
            event.timestamp.CopyFrom(ts)
            event.status.timestamp.CopyFrom(ts)
            task.status.CopyFrom(event.status)
            task.timeline.append(
                _timeline_entry(_next_generation(task), ts, status=event.status)
            )
        else:
            logger.debug('Appending artifact to task %s', task.id)
            ts = _mutation_time(task, event.artifact.updated_at)
            event.artifact.updated_at.CopyFrom(ts)
            append_artifact_to_task(task, event)
        task.updated_at.CopyFrom(ts)

        self._pending_event = event
        try:
            await self._save_task(task)
        finally:
            self._pending_event = None
        return task

    async def append_client_message(
        self,
        message: Message,
        *,
        event: TaskMessageUpdateEvent | None = None,
        deduplicate: bool = False,
    ) -> Task:
        """Adds a client message to an existing task as one change.

        The message is saved with a `TaskMessageUpdateEvent` carrying the new
        `generation` (stamping `event` in-place when passed), and the saved
        task is returned. With `deduplicate`, a message whose non-empty
        `message_id` is already in the history with the same role is not
        saved again, and the current task is returned unchanged.

        Raises:
            ConcurrentTaskModificationError: If the task changed since it was
                last read.
        """
        current = await self.get_task()
        if current is None:
            raise InvalidParamsError(
                message=f'Task {self.task_id} does not exist'
            )
        if (
            deduplicate
            and message.message_id
            and any(
                m.message_id == message.message_id and m.role == message.role
                for m in current.history
            )
        ):
            return current
        task = Task()
        task.CopyFrom(current)
        self.update_with_message(message, task)
        ts = _mutation_time(current)
        task.timeline.append(
            _timeline_entry(_next_generation(current), ts, message=message)
        )
        task.updated_at.CopyFrom(ts)
        # `update_with_message` caches `task`; restore `current` so `_save_task`
        # sees the stored `prev` and a failed save does not dirty the cache.
        self._current_task = current
        update = (
            event
            if event is not None
            else TaskMessageUpdateEvent(
                task_id=task.id, context_id=task.context_id, message=message
            )
        )
        update.timestamp.CopyFrom(ts)
        self._pending_event = update
        try:
            await self._save_task(task)
        finally:
            self._pending_event = None
        return task

    async def ensure_task_id(self, task_id: str, context_id: str) -> Task:
        """Ensures a Task object exists in memory, loading from store or creating new if needed.

        Args:
            task_id: The ID for the new task.
            context_id: The context ID for the new task.

        Returns:
            An existing or newly created `Task` object.
        """
        task: Task | None = self._current_task
        if not task and self.task_id:
            task = await self._load_from_store()

        if not task:
            logger.info(
                'Task not found or task_id not set. Creating new task for event (task_id: %s, context_id: %s).',
                task_id,
                context_id,
            )
            # streaming agent did not previously stream task object.
            # Create a task object with the available information and persist the event
            task = self._init_task_obj(task_id, context_id)
            await self._save_task(task)

        return task

    async def ensure_task(
        self, event: TaskStatusUpdateEvent | TaskArtifactUpdateEvent
    ) -> Task:
        """Ensures a Task object exists in memory, loading from store or creating new if needed.

        Args:
            event: The task-related event triggering the need for a Task object.

        Returns:
            An existing or newly created `Task` object.
        """
        return await self.ensure_task_id(event.task_id, event.context_id)

    async def process(self, event: Event) -> Event:
        """Processes an event, updates the task state if applicable, stores it, and returns the event.

        If the event is task-related (`Task`, `TaskStatusUpdateEvent`, `TaskArtifactUpdateEvent`),
        the internal task state is updated and persisted.

        Args:
            event: The event object received from the agent.

        Returns:
            The same event object that was processed.
        """
        if isinstance(
            event, Task | TaskStatusUpdateEvent | TaskArtifactUpdateEvent
        ):
            await self.save_task_event(event)

        return event

    def _stamp_gen_initial_task(self, task: Task) -> None:
        """Sets the server-owned fields of a `Task` the agent creates.

        The task is created at generation 1, together with the request message
        and any initial artifacts, all recorded at the creation time.
        """
        ts = _mutation_time(None)
        task.created_at.CopyFrom(ts)
        task.updated_at.CopyFrom(ts)
        if not task.status.HasField('timestamp'):
            task.status.timestamp.CopyFrom(ts)
        del task.timeline[:]
        if self._initial_message:
            task.timeline.append(
                _timeline_entry(1, ts, message=self._initial_message)
            )
        for artifact in task.artifacts:
            artifact.start_generation = artifact.end_generation = 1
            artifact.updated_at.CopyFrom(ts)

    def _init_task_obj(self, task_id: str, context_id: str) -> Task:
        """Initializes a new task object in memory.

        Args:
            task_id: The ID for the new task.
            context_id: The context ID for the new task.

        Returns:
            A new `Task` object with initial status and potentially the initial message in history.
        """
        logger.debug(
            'Initializing new Task object with task_id: %s, context_id: %s',
            task_id,
            context_id,
        )
        history = [self._initial_message] if self._initial_message else []
        ts = _mutation_time(None)
        # The task is created at generation 1, together with its request message.
        timeline = (
            [_timeline_entry(1, ts, message=self._initial_message)]
            if self._initial_message
            else []
        )
        return Task(
            id=task_id,
            context_id=context_id,
            status=TaskStatus(
                state=TaskState.TASK_STATE_SUBMITTED, timestamp=ts
            ),
            history=history,
            timeline=timeline,
            created_at=ts,
            updated_at=ts,
        )

    async def _save_task(self, task: Task) -> None:
        """Saves the task and updates the snapshot.

        Every task write goes through here, except a cancel from another
        replica, which applies the same rule in `VersionedTaskStore.update`.
        This is where `generation` advances: by one on each write, starting
        at 1 for a new task. The pending event gets the same value before it
        reaches the store and any subscriber. Threads `_current_version` so a
        VersionedTaskStore can compare-and-swap; raises
        ConcurrentTaskModificationError on a stale write.
        """
        logger.debug('Saving task with id: %s', task.id)
        prev = self._current_task
        if self._versioned_store.tracks_generations:
            task.generation = _next_generation(prev) if prev is not None else 1
        else:
            task.generation = 0
        if isinstance(
            self._pending_event,
            TaskStatusUpdateEvent
            | TaskArtifactUpdateEvent
            | TaskMessageUpdateEvent,
        ):
            self._pending_event.generation = task.generation
        self._current_version = await self._versioned_store.save(
            task,
            event=self._pending_event,
            prev=prev,
            prev_version=self._current_version,
            context=self._call_context,
        )
        # Stores that initialize lazily (e.g. database stores on a first write
        # with no prior read) finalize tracks_generations during save().
        if not self._versioned_store.tracks_generations:
            task.generation = 0
            if isinstance(
                self._pending_event,
                TaskStatusUpdateEvent
                | TaskArtifactUpdateEvent
                | TaskMessageUpdateEvent,
            ):
                self._pending_event.generation = 0
        self._current_task = task
        self._cache_epoch += 1
        if not self.task_id:
            logger.info('New task created with id: %s', task.id)
            self.task_id = task.id
            self.context_id = task.context_id
        if self._change_notifier is not None:
            self._change_notifier.notify(task.id)
        from_state = self._persisted_state
        self._persisted_state = task.status.state
        if self._plugins is not None:
            await self._plugins.on_task_event(
                TaskEventInfo(
                    task_id=task.id,
                    from_state=from_state,
                    to_state=task.status.state,
                    event=self._pending_event,
                    task=task,
                    context=self._call_context,
                )
            )

    def update_with_message(self, message: Message, task: Task) -> Task:
        """Updates a task object in memory by adding a new message to its history.

        If the task has a message in its current status, that message is moved
        to the history first.

        Args:
            message: The new `Message` to add to the history.
            task: The `Task` object to update.

        Returns:
            The updated `Task` object (updated in-place).
        """
        if task.status.HasField('message'):
            task.history.append(task.status.message)
            task.status.ClearField('message')
        task.history.append(message)
        self._current_task = task
        self._cache_epoch += 1
        return task
