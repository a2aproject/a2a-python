from __future__ import annotations

import contextlib
import contextvars
import logging

from dataclasses import dataclass
from typing import TYPE_CHECKING, cast

from a2a.plugins.types import TaskEventInfo
from a2a.server.tasks._timeline import (
    clear_untracked,
    mutation_time,
    next_generation,
    record_status_change,
    timeline_entry,
)
from a2a.types.a2a_pb2 import (
    Artifact,
    Message,
    Role,
    Task,
    TaskArtifactUpdateEvent,
    TaskMessageUpdateEvent,
    TaskState,
    TaskStatus,
    TaskStatusUpdateEvent,
)
from a2a.utils.constants import TERMINAL_TASK_STATES
from a2a.utils.errors import InvalidAgentResponseError, InvalidParamsError
from a2a.utils.telemetry import trace_function


if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence

    from a2a.plugins.manager import PluginManager
    from a2a.server.cluster.task_store import StoredTask, VersionedTaskStore
    from a2a.server.cluster.version import TaskVersion
    from a2a.server.context import ServerCallContext
    from a2a.server.events.event_queue import Event, TaskEvent
    from a2a.server.tasks.task_change_notifier import TaskChangeNotifier
    from a2a.server.tasks.task_store import TaskStore


logger = logging.getLogger(__name__)


class _WriteMarker:
    """Records whether the store accepted the write of one call's event."""

    __slots__ = ('accepted', 'event', 'manager')

    def __init__(self, manager: TaskManager, event: TaskEvent) -> None:
        self.manager: TaskManager | None = manager
        self.event: TaskEvent | None = event
        self.accepted = False

    def release(self) -> None:
        """Drops the manager and event references when the call ends.

        An asyncio task spawned during the call copies the `contextvars`
        context and keeps this marker alive until it finishes.
        """
        self.manager = None
        self.event = None


# The write of the current call that restores its event on failure. Held per
# call (each asyncio task has its own context) so that a reentrant or
# concurrent call on the same manager does not change another call's outcome.
_current_write: contextvars.ContextVar[_WriteMarker | None] = (
    contextvars.ContextVar('_current_write', default=None)
)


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


def _effective_role(artifact: Artifact) -> Role:
    """Returns the artifact's role, reading ROLE_UNSPECIFIED as ROLE_AGENT."""
    return artifact.role or Role.ROLE_AGENT


def _check_collaboration(
    artifact: Artifact, sender_role: Role, *, allow_collaboration: bool
) -> None:
    """Rejects an update to an artifact created by the other party if collaboration is disabled."""
    stored_role = _effective_role(artifact)
    if allow_collaboration or stored_role == sender_role:
        return
    message = (
        f'Artifact {artifact.artifact_id!r} was created with role '
        f'{Role.Name(stored_role)} and cannot be updated with role '
        f'{Role.Name(sender_role)}: artifact collaboration is disabled.'
    )
    if sender_role == Role.ROLE_USER:
        raise InvalidParamsError(message=message)
    raise InvalidAgentResponseError(message)


def _set_role(
    new_artifact: Artifact,
    existing_artifact: Artifact | None,
    sender_role: Role,
) -> None:
    """Sets the role of an artifact update; it is immutable once set.

    An existing artifact keeps its role (an unset role reads as
    `ROLE_AGENT`); a new artifact gets `sender_role`.
    """
    if existing_artifact is not None:
        new_artifact.role = _effective_role(existing_artifact)
        existing_artifact.role = new_artifact.role
    else:
        new_artifact.role = sender_role


@trace_function()
def append_artifact_to_task(
    task: Task,
    event: TaskArtifactUpdateEvent,
    *,
    record_timeline: bool = True,
    sender_role: Role = Role.ROLE_AGENT,
    allow_collaboration: bool = True,
) -> None:
    """Helper method for updating a Task object with new artifact data from an event.

    Handles creating the artifacts list if it doesn't exist, adding new artifacts,
    and appending parts to existing artifacts based on the `append` flag in the event.
    Also sets the artifact's `role` and generation bounds and keeps its
    `updated_at`, unless `record_timeline` is false.

    Args:
        task: The `Task` object to modify.
        event: The `TaskArtifactUpdateEvent` containing the artifact data.
        record_timeline: Whether to set `role`, `start_generation` and
            `end_generation` and copy `updated_at` onto the artifact. With
            ``False`` no role is written and the collaboration check does not
            apply.
        sender_role: Who sent the update: `ROLE_AGENT` for the agent,
            `ROLE_USER` for a client.
        allow_collaboration: Whether an update may target an artifact created
            with a different role. Applies only when `record_timeline` is true.

    Raises:
        InvalidAgentResponseError: If the agent updates a client artifact while
            collaboration is disabled, or appends to a nonexistent artifact.
        InvalidParamsError: If a client updates an agent artifact while
            collaboration is disabled, or appends to a nonexistent artifact.
    """
    new_artifact_data: Artifact = event.artifact
    artifact_id: str = new_artifact_data.artifact_id
    append_parts: bool = event.append

    existing_artifact: Artifact | None = None
    existing_artifact_list_index = -1

    # Find existing artifact by its id
    for i, art in enumerate(task.artifacts):
        if art.artifact_id == artifact_id:
            existing_artifact = art
            existing_artifact_list_index = i
            break

    if existing_artifact is None:
        if append_parts:
            # A2A spec (Section 4.2.2 TaskArtifactUpdateEvent,
            # https://a2a-protocol.org/v1.0.0/specification/#422-taskartifactupdateevent):
            #   "append — If true, the content of this artifact should be
            #    appended to a previously sent artifact."
            message = (
                f'append=True for nonexistent artifact_id={artifact_id!r} '
                f'in task {task.id!r}. The artifact must be created (append=False) '
                f'before appending parts to it.'
            )
            # From a client this is a bad request; from the agent, with no
            # prior artifact of this ID, it is an agent protocol violation
            # (#1038).
            raise (
                InvalidParamsError(message=message)
                if sender_role == Role.ROLE_USER
                else InvalidAgentResponseError(message)
            )
        # On the event first: a new artifact is copied from it below.
        # Like the generation bounds, the role is stored only where the
        # timeline is recorded and tracked.
        if record_timeline:
            _set_role(new_artifact_data, None, sender_role)
            _set_generation_bounds(
                new_artifact_data, None, next_generation(task)
            )
        logger.debug(
            'Adding new artifact with id %s for task %s',
            artifact_id,
            task.id,
        )
        task.artifacts.append(new_artifact_data)
        return

    # Like the generation bounds, the role is stored only where the timeline
    # is recorded and tracked; where it is not, there is no role to check.
    if record_timeline:
        _check_collaboration(
            existing_artifact,
            sender_role,
            allow_collaboration=allow_collaboration,
        )
        _set_role(new_artifact_data, existing_artifact, sender_role)
        _set_generation_bounds(
            new_artifact_data, existing_artifact, next_generation(task)
        )

    if not append_parts:
        # Replace the existing artifact entirely with the new data
        logger.debug(
            'Replacing artifact at id %s for task %s', artifact_id, task.id
        )
        task.artifacts[existing_artifact_list_index].CopyFrom(new_artifact_data)
        return

    # Append new parts to the existing artifact's part list
    logger.debug(
        'Appending parts to artifact id %s for task %s',
        artifact_id,
        task.id,
    )
    existing_artifact.parts.extend(new_artifact_data.parts)
    existing_artifact.metadata.update(dict(new_artifact_data.metadata.items()))
    if record_timeline:
        existing_artifact.start_generation = new_artifact_data.start_generation
        existing_artifact.end_generation = new_artifact_data.end_generation
        if new_artifact_data.HasField('updated_at'):
            existing_artifact.updated_at.CopyFrom(new_artifact_data.updated_at)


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
    `build_status` with the monotonic write timestamp, advances `generation`
    when `store.tracks_generations` is enabled (or stamps 0 otherwise), sets
    `updated_at` and appends the timeline entry when the store also tracks
    timelines, and records the matching `TaskStatusUpdateEvent`.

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
        generation, ts = record_status_change(
            current,
            build_status(current),
            tracks_generations=store.tracks_generations,
            tracks_timeline=store.tracks_timeline,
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


@dataclass(frozen=True)
class _AgentView:
    """The copy of a task that the agent works on during a follow-up turn."""

    task: Task
    view: Task
    # `view` as it was when its edits were last applied to `task`.
    applied: Task
    # The message shown in `view.status`, which `task` must not get.
    question: Message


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
        allow_artifact_collaboration: bool = True,
        initial_artifact_updates: Sequence[TaskArtifactUpdateEvent] = (),
        *,
        record_timeline: bool = True,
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
            allow_artifact_collaboration: Whether an artifact update may
                target an artifact created with a different `role`.
            initial_artifact_updates: Client artifact updates applied when the
                task is first created.
            record_timeline: Whether to populate timeline and write-time
                fields: `timeline`, `created_at`, and `updated_at` on the
                task; `start_generation`, `end_generation`, `updated_at`, and
                `role` on artifacts; event `timestamp`; and `status.timestamp`
                (always set to the write time on status updates and
                replacement `Task` events, and set on a new task only when
                unset). When ``False``, none of these fields are written and
                `allow_artifact_collaboration` is skipped because no artifact
                role is recorded.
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
        self._initial_artifact_updates = list(initial_artifact_updates)
        self._current_task: Task | None = None
        self._agent_view: _AgentView | None = None
        # Version of `_current_task` as last read/written. MISSING until a
        # versioned store reports a real version.
        self._current_version: TaskVersion = TaskVersion.MISSING
        # Transient: the event currently being persisted, read by _save_task.
        self._pending_event: TaskEvent | None = None
        # Transient: generation to assign when creating a new task with
        # initial client artifacts, read by _save_task.
        self._pending_generation: int | None = None
        self._plugins = (
            plugins if plugins is not None and plugins.has_task_hooks else None
        )
        self._change_notifier = change_notifier
        self._allow_artifact_collaboration = allow_artifact_collaboration
        # Bumped on every change to the cached snapshot, so a store read that
        # finishes after a newer write does not replace it.
        self._cache_epoch = 0
        # Monotonic count of writes accepted by the store, incremented before
        # notifications and plugin hooks run so callers can tell whether a
        # write committed even if a post-save hook is cancelled.
        self._writes_accepted = 0
        # State of the task as last read from or written to the store, None
        # if it is not known to exist. Tracked separately because writes
        # mutate `_current_task` in place before saving it.
        self._persisted_state: TaskState | None = None
        self._record_timeline = record_timeline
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

    @property
    def writes_accepted(self) -> int:
        """Monotonic count of writes accepted by the store on this manager."""
        return self._writes_accepted

    @contextlib.contextmanager
    def as_caller(self, context: ServerCallContext) -> Iterator[None]:
        """Temporarily scopes store and plugin calls to `context`.

        Callers must serialize concurrent operations on this `TaskManager`
        externally (e.g. under a write lock).
        """
        previous = self._call_context
        self._call_context = context
        try:
            yield
        finally:
            self._call_context = previous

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

        self.take_agent_edits()
        if self._current_task:
            return self._current_task

        return await self._load_from_store()

    def view_for_agent(self, task: Task) -> Task:
        """Returns `task` with the question a follow-up answers, if it has one.

        Saving a client message moves the question from `status.message` to the
        history. The last timeline status still has it, if it is the current
        status and its message is the last one in the history before the
        follow-ups. It is shown on a copy, so it is neither saved nor sent out.
        `execute()` and `cancel()` get the same copy.
        """
        if self._agent_view is not None and self._agent_view.task is task:
            return self._agent_view.view
        self._agent_view = None
        last = None
        follow_ups = 0
        for entry in reversed(task.timeline):
            if entry.HasField('status'):
                last = entry.status
                break
            follow_ups += entry.HasField('message')
        if (
            task.status.HasField('message')
            or last is None
            or not last.HasField('message')
            or last.timestamp != task.status.timestamp
            or last.state != task.status.state
            or task.history[-1 - follow_ups :][:1] != [last.message]
        ):
            return task
        view = Task()
        view.CopyFrom(task)
        view.status.message.CopyFrom(last.message)
        applied = Task()
        applied.CopyFrom(view)
        question = Message()
        question.CopyFrom(last.message)
        self._agent_view = _AgentView(task, view, applied, question)
        return view

    def take_agent_edits(self) -> None:
        """Applies the edits the agent made on its copy to the cached task."""
        shown = self._agent_view
        if (
            shown is None
            or self._current_task is not shown.task
            or shown.view == shown.applied
        ):
            return
        shown.task.CopyFrom(shown.view)
        if shown.view.status.message == shown.question:
            shown.task.status.ClearField('message')
        shown.applied.CopyFrom(shown.view)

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
        self,
        event: Task | TaskStatusUpdateEvent | TaskArtifactUpdateEvent,
        *,
        sender_role: Role = Role.ROLE_AGENT,
    ) -> Task | None:
        """Processes a task-related event (Task, Status, Artifact) and saves the updated task state.

        Ensures task and context IDs match or are set from the event.

        Args:
            event: The task-related event (`Task`, `TaskStatusUpdateEvent`, or `TaskArtifactUpdateEvent`).
            sender_role: Who sent a `TaskArtifactUpdateEvent`: `ROLE_AGENT`
                for the agent, `ROLE_USER` for a client-written artifact.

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
        if not self._record_timeline and not self._initial_artifact_updates:
            return await self._apply_and_save(event, sender_role)
        with self._restore_on_failure(event):
            return await self._apply_and_save(event, sender_role)

    @contextlib.contextmanager
    def _restore_on_failure(
        self,
        event: Task
        | TaskStatusUpdateEvent
        | TaskArtifactUpdateEvent
        | TaskMessageUpdateEvent,
    ) -> Iterator[None]:
        """Restores `event` if the write fails before the store accepts it.

        The server-owned fields are set on `event` itself. If the write fails,
        the event is restored so a retry with the same object does not take
        them for values the agent supplied.
        """
        original = type(event)()
        original.CopyFrom(event)
        marker = _WriteMarker(self, event)
        token = _current_write.set(marker)
        try:
            yield
        except BaseException:
            if not marker.accepted:
                self._restore_event(event, original)
            raise
        finally:
            _current_write.reset(token)
            marker.release()

    def _restore_event(
        self,
        event: Task
        | TaskStatusUpdateEvent
        | TaskArtifactUpdateEvent
        | TaskMessageUpdateEvent,
        original: Task
        | TaskStatusUpdateEvent
        | TaskArtifactUpdateEvent
        | TaskMessageUpdateEvent,
    ) -> None:
        """Restores `event` after a failed write; `generation` is kept."""
        generation = event.generation
        event.CopyFrom(original)
        event.generation = generation

    async def _apply_and_save(
        self,
        event: Task | TaskStatusUpdateEvent | TaskArtifactUpdateEvent,
        sender_role: Role,
    ) -> Task:
        """Applies `event` and saves the resulting task."""
        if isinstance(event, Task):
            is_new = self._current_task is None
            if self._record_timeline:
                self._stamp_task_event(event)
            elif is_new and self._initial_artifact_updates:
                self._apply_initial_to_task(event, timeline=False)
            self._pending_event = event
            self._pending_generation = (
                1 + len(self._initial_artifact_updates) if is_new else None
            )
            try:
                await self._save_task(event)
            finally:
                self._pending_event = None
                self._pending_generation = None
            return event

        # Apply the event to a copy; _save_task caches it only once the store
        # accepts it. If the save raises, the cached task still matches the
        # store, so the failure path does not take an unsaved terminal state
        # for a saved one, and `prev` is the task as last read. A task that
        # does not exist yet is created by this same save.
        task = await self._working_copy(event.task_id, event.context_id)
        if isinstance(event, TaskStatusUpdateEvent):
            self._apply_status_event(task, event)
        else:
            self._apply_artifact_event(task, event, sender_role)

        self._pending_event = event
        self._pending_generation = (
            next_generation(task) if self._current_task is None else None
        )
        try:
            await self._save_task(task)
        finally:
            self._pending_event = None
            self._pending_generation = None
        return task

    async def _working_copy(self, task_id: str, context_id: str) -> Task:
        """Returns a copy of the current task, or a new task to create."""
        current = await self.get_task()
        task = Task()
        if current is not None:
            task.CopyFrom(current)
        else:
            task.CopyFrom(self._init_task_obj(task_id, context_id))
            self._stamp_new_task(task)
            self._apply_initial_artifacts(
                task, timeline=self._timeline_tracked()
            )
        return task

    def _stamp_task_event(self, event: Task) -> None:
        """Sets the server-owned fields of a `Task` event.

        A `Task` replaces the task only when this manager already holds it;
        otherwise it is stamped as a new task. The store is not read here.
        When nothing was read before, the store's flags may become reliable
        only during the save; `_save_task` then clears what is untracked.
        """
        prev = self._current_task
        if prev is None:
            self._stamp_gen_initial_task(event)
        else:
            self._stamp_replacement_task(event, prev)

    def _apply_status_event(
        self, task: Task, event: TaskStatusUpdateEvent
    ) -> None:
        """Applies a status update to `task`, a copy of the current task.

        `status.timestamp`, the event timestamp, `updated_at` and the
        timeline entry all use the write time: the agent-supplied
        `status.timestamp` if set, else now, raised to the task's
        `updated_at` when earlier.
        """
        logger.debug(
            'Updating task %s status to: %s', task.id, event.status.state
        )
        if task.status.HasField('message'):
            task.history.append(task.status.message)
        if event.metadata:
            task.metadata.MergeFrom(event.metadata)
        if self._record_timeline:
            ts = mutation_time(task, event.status.timestamp)
            event.timestamp.CopyFrom(ts)
            event.status.timestamp.CopyFrom(ts)
            if self._timeline_tracked():
                task.timeline.append(
                    timeline_entry(
                        next_generation(task), ts, status=event.status
                    )
                )
                task.updated_at.CopyFrom(ts)
        task.status.CopyFrom(event.status)

    def _apply_artifact_event(
        self, task: Task, event: TaskArtifactUpdateEvent, sender_role: Role
    ) -> None:
        """Applies an artifact update to `task`, a copy of the current task."""
        logger.debug('Appending artifact to task %s', task.id)
        timeline = self._timeline_tracked()
        if timeline:
            ts = mutation_time(task, event.artifact.updated_at)
            event.artifact.updated_at.CopyFrom(ts)
            task.updated_at.CopyFrom(ts)
        append_artifact_to_task(
            task,
            event,
            record_timeline=timeline,
            sender_role=sender_role,
            allow_collaboration=self._allow_artifact_collaboration,
        )

    def check_client_artifacts(
        self, task: Task, updates: Sequence[TaskArtifactUpdateEvent]
    ) -> None:
        """Raises `InvalidParamsError` unless all `updates` apply to `task`, without saving."""
        if not updates:
            return
        probe = Task()
        probe.CopyFrom(task)
        timeline = self._timeline_tracked()
        for update in updates:
            event = TaskArtifactUpdateEvent()
            event.CopyFrom(update)
            append_artifact_to_task(
                probe,
                event,
                record_timeline=timeline,
                sender_role=Role.ROLE_USER,
                allow_collaboration=self._allow_artifact_collaboration,
            )

    async def save_client_artifact(
        self, update: TaskArtifactUpdateEvent
    ) -> tuple[TaskArtifactUpdateEvent, Task]:
        """Saves one client-written artifact update as one change."""
        task = await self.get_task()
        if task is None:
            raise InvalidParamsError(message=f'Task {self.task_id} not found')
        event = TaskArtifactUpdateEvent()
        event.CopyFrom(update)
        event.task_id = task.id
        event.context_id = task.context_id
        # Ignore any client-supplied timestamp; `_apply_artifact_event` passes
        # `updated_at` to `mutation_time` as a proposed time.
        event.artifact.ClearField('updated_at')
        saved = await self.save_task_event(event, sender_role=Role.ROLE_USER)
        return event, cast('Task', saved)

    async def append_client_message(
        self,
        message: Message,
        *,
        event: TaskMessageUpdateEvent | None = None,
    ) -> Task:
        """Adds a client message to an existing task as one change.

        The message is saved with a `TaskMessageUpdateEvent` carrying the new
        `generation` (stamping `event` in-place when passed), and the saved
        task is returned.

        Raises:
            ConcurrentTaskModificationError: If the task changed since it was
                last read.
        """
        current = await self.get_task()
        if current is None:
            raise InvalidParamsError(
                message=f'Task {self.task_id} does not exist'
            )
        task = Task()
        task.CopyFrom(current)
        self.update_with_message(message, task)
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
        restore_ctx = (
            self._restore_on_failure(update)
            if self._record_timeline and event is not None
            else contextlib.nullcontext()
        )
        with restore_ctx:
            if self._record_timeline:
                ts = mutation_time(current)
                if self._timeline_tracked():
                    task.timeline.append(
                        timeline_entry(
                            next_generation(current), ts, message=message
                        )
                    )
                    task.updated_at.CopyFrom(ts)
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
            self._stamp_new_task(task)
            self._apply_initial_artifacts(
                task, timeline=self._timeline_tracked()
            )
            self._pending_generation = 1 + len(self._initial_artifact_updates)
            try:
                await self._save_task(task)
            finally:
                self._pending_generation = None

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

    def _timeline_tracked(self) -> bool:
        """Whether this manager records timelines and the store keeps them."""
        store = self._versioned_store
        return (
            self._record_timeline
            and store.tracks_generations
            and store.tracks_timeline
        )

    def _stamp_new_task(self, task: Task) -> None:
        """Sets the server-owned fields of a task this manager creates.

        The task is created at generation 1, together with its request
        message. `status.timestamp` is set only when unset.
        """
        if not self._record_timeline:
            return
        ts = mutation_time(None)
        if not task.status.HasField('timestamp'):
            task.status.timestamp.CopyFrom(ts)
        if not self._timeline_tracked():
            return
        task.created_at.CopyFrom(ts)
        task.updated_at.CopyFrom(ts)
        if self._initial_message:
            task.timeline.append(
                timeline_entry(1, ts, message=self._initial_message)
            )

    def _apply_initial_artifacts(self, task: Task, *, timeline: bool) -> None:
        """Applies the creating request's client artifact updates to `task`.

        For `K` updates, advances `task.generation` from 1 (task creation)
        through `K + 1` in list order so each update gets its own generation
        per A2A 1.1 section 3.2.1. When `timeline` is false, client-supplied
        role, generation bounds, and timestamps are stripped and the
        collaboration check is skipped.
        """
        if not self._initial_artifact_updates:
            return
        saved_generation = task.generation
        task.generation = 1
        try:
            for update in self._initial_artifact_updates:
                client_event = TaskArtifactUpdateEvent()
                client_event.CopyFrom(update)
                if timeline:
                    client_event.artifact.ClearField('updated_at')
                    ts = mutation_time(task)
                    client_event.artifact.updated_at.CopyFrom(ts)
                    task.updated_at.CopyFrom(ts)
                else:
                    clear_untracked(
                        client_event,
                        tracks_generations=False,
                        tracks_timeline=False,
                    )
                append_artifact_to_task(
                    task,
                    client_event,
                    record_timeline=timeline,
                    sender_role=Role.ROLE_USER,
                    allow_collaboration=self._allow_artifact_collaboration,
                )
                task.generation += 1
        except BaseException:
            task.generation = saved_generation
            raise

    def _apply_initial_to_task(self, task: Task, *, timeline: bool) -> None:
        """Applies creating-request client updates before `task`'s own artifacts.

        Artifacts already on `task` come from the agent and are applied after
        the `K` client updates at generation `K + 1` via
        `append_artifact_to_task`, so ID collisions go through the same role
        and collaboration check.
        """
        agent_artifacts: list[Artifact] = []
        for art in task.artifacts:
            copy = Artifact()
            copy.CopyFrom(art)
            agent_artifacts.append(copy)
        del task.artifacts[:]
        saved_generation = task.generation
        try:
            self._apply_initial_artifacts(task, timeline=timeline)
            # Agent artifacts on the initial Task land at generation K+1;
            # append_artifact_to_task assigns `next_generation(task)`.
            task.generation = len(self._initial_artifact_updates)
            for art in agent_artifacts:
                agent_event = TaskArtifactUpdateEvent(
                    task_id=task.id,
                    context_id=task.context_id,
                    artifact=art,
                )
                if timeline:
                    ts = mutation_time(task)
                    agent_event.artifact.updated_at.CopyFrom(ts)
                    task.updated_at.CopyFrom(ts)
                elif self._record_timeline:
                    clear_untracked(
                        agent_event,
                        tracks_generations=False,
                        tracks_timeline=False,
                    )
                append_artifact_to_task(
                    task,
                    agent_event,
                    record_timeline=timeline,
                    sender_role=Role.ROLE_AGENT,
                    allow_collaboration=self._allow_artifact_collaboration,
                )
        finally:
            task.generation = saved_generation

    def _stamp_gen_initial_task(self, task: Task) -> None:
        """Sets the server-owned fields of a `Task` the agent creates.

        The task is created at generation 1, together with the request message,
        followed by the `K` client artifact updates from the creating request
        at generations `2..K+1`, then any artifacts the agent placed on the
        initial `Task` at generation `K+1` (1 when `K` is 0).
        """
        ts = mutation_time(None)
        if not task.status.HasField('timestamp'):
            task.status.timestamp.CopyFrom(ts)
        timeline = self._timeline_tracked()
        if not timeline:
            if self._initial_artifact_updates:
                self._apply_initial_to_task(task, timeline=False)
            return
        task.created_at.CopyFrom(ts)
        task.updated_at.CopyFrom(ts)
        del task.timeline[:]
        if self._initial_message:
            task.timeline.append(
                timeline_entry(1, ts, message=self._initial_message)
            )
        if self._initial_artifact_updates:
            self._apply_initial_to_task(task, timeline=True)
            return
        for artifact in task.artifacts:
            artifact.start_generation = artifact.end_generation = 1
            artifact.updated_at.CopyFrom(ts)
            artifact.role = Role.ROLE_AGENT

    def _stamp_replacement_task(self, task: Task, prev: Task) -> None:
        """Sets the server-owned fields of a `Task` that replaces `prev`.

        The stored `created_at` and `timeline` are kept, artifacts that already
        exist keep their `start_generation` and `role`, new artifacts get
        `ROLE_AGENT`, and the replacement is recorded as one status change at
        the next generation. `task` may be `prev` itself (the cached task,
        changed and saved back).
        """
        starts = {a.artifact_id: a.start_generation for a in prev.artifacts}
        roles = {a.artifact_id: _effective_role(a) for a in prev.artifacts}
        ts = mutation_time(prev, task.status.timestamp)
        task.status.timestamp.CopyFrom(ts)
        if not self._timeline_tracked():
            return
        generation = next_generation(prev)
        if task is not prev:
            if prev.HasField('created_at'):
                task.created_at.CopyFrom(prev.created_at)
            else:
                task.ClearField('created_at')
            del task.timeline[:]
            task.timeline.extend(prev.timeline)
        task.updated_at.CopyFrom(ts)
        task.timeline.append(timeline_entry(generation, ts, status=task.status))
        for artifact in task.artifacts:
            artifact.start_generation = (
                starts.get(artifact.artifact_id) or generation
            )
            artifact.end_generation = generation
            artifact.updated_at.CopyFrom(ts)
            artifact.role = roles.get(artifact.artifact_id, Role.ROLE_AGENT)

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
        return Task(
            id=task_id,
            context_id=context_id,
            status=TaskStatus(state=TaskState.TASK_STATE_SUBMITTED),
            history=history,
        )

    async def _save_task(self, task: Task) -> None:
        """Saves the task and updates the snapshot.

        Every task write goes through here except cancels and failure recovery,
        which apply the same rules via `update_non_terminal_status` and
        `VersionedTaskStore.update`. Advances `generation` by one per write
        (for a new task, `_pending_generation` or 1; 0 when untracked); the
        pending event gets the same value before reaching the store and any
        subscriber. Threads `_current_version` so a `VersionedTaskStore` can
        compare-and-swap, raising `ConcurrentTaskModificationError` if stale.
        """
        logger.debug('Saving task with id: %s', task.id)
        prev = self._current_task
        if self._versioned_store.tracks_generations:
            if prev is not None:
                task.generation = next_generation(prev)
            elif self._pending_generation is not None:
                task.generation = self._pending_generation
            else:
                task.generation = 1
        else:
            task.generation = 0
        event = self._pending_event
        if isinstance(
            event,
            TaskStatusUpdateEvent
            | TaskArtifactUpdateEvent
            | TaskMessageUpdateEvent,
        ):
            event.generation = task.generation
        self._clear_untracked_fields(task, event)
        self._current_version = await self._versioned_store.save(
            task,
            event=event,
            prev=prev,
            prev_version=self._current_version,
            context=self._call_context,
        )
        self._writes_accepted += 1
        marker = _current_write.get()
        if (
            marker is not None
            and marker.manager is self
            and marker.event is event
        ):
            marker.accepted = True
        # Stores that initialize lazily (e.g. database stores on a first write
        # with no prior read) finalize tracks_generations and tracks_timeline
        # during save().
        self._clear_untracked_fields(task, event)
        self._current_task = task
        self._initial_artifact_updates.clear()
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
                    event=event,
                    task=task,
                    context=self._call_context,
                )
            )

    def _clear_untracked_fields(
        self, task: Task, event: TaskEvent | None
    ) -> None:
        """Clears what the store does not track from `task` and `event`.

        Without generation tracking, `generation` is 0. Without timeline
        tracking, the fields of the timeline feature are unset (see
        `clear_untracked`). Without `record_timeline` only `generation` is
        handled, as this manager sets none of the other fields.
        """
        store = self._versioned_store
        if self._record_timeline:
            tracks_generations = store.tracks_generations
            tracks_timeline = store.tracks_timeline
            clear_untracked(
                task,
                tracks_generations=tracks_generations,
                tracks_timeline=tracks_timeline,
            )
            if event is not None and event is not task:
                clear_untracked(
                    event,
                    tracks_generations=tracks_generations,
                    tracks_timeline=tracks_timeline,
                )
        elif not store.tracks_generations:
            task.generation = 0
            if event is not None and not isinstance(event, Message):
                event.generation = 0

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
