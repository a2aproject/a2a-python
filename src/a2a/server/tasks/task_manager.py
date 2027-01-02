from __future__ import annotations

import logging

from typing import TYPE_CHECKING

from a2a.plugins.types import TaskEventInfo
from a2a.types.a2a_pb2 import (
    Artifact,
    Message,
    Task,
    TaskArtifactUpdateEvent,
    TaskState,
    TaskStatus,
    TaskStatusUpdateEvent,
)
from a2a.utils.errors import InvalidAgentResponseError, InvalidParamsError
from a2a.utils.telemetry import trace_function


if TYPE_CHECKING:
    from collections.abc import MutableSequence

    from a2a.plugins.manager import PluginManager
    from a2a.server.cluster.task_store import VersionedTaskStore
    from a2a.server.cluster.version import TaskVersion
    from a2a.server.context import ServerCallContext
    from a2a.server.events.event_queue import Event
    from a2a.server.tasks.task_store import TaskStore


logger = logging.getLogger(__name__)
_DEBUG = logging.DEBUG
_EXTENSION_SET_THRESHOLD = 16


def _merge_artifact_metadata(
    existing_artifact: Artifact, new_artifact_data: Artifact
) -> None:
    """Shallow-merge metadata entries from ``new_artifact_data`` into ``existing_artifact``."""
    if not existing_artifact.HasField('metadata'):
        if new_artifact_data.metadata.fields:
            existing_artifact.metadata.CopyFrom(new_artifact_data.metadata)
        return
    dst_fields = existing_artifact.metadata.fields
    src_fields = new_artifact_data.metadata.fields
    for key in src_fields:
        dst_fields.get_or_create(key).CopyFrom(src_fields[key])


def _merge_artifact_extensions(
    existing: MutableSequence[str], incoming: MutableSequence[str]
) -> None:
    """Append unique extension URIs from ``incoming`` while preserving order."""
    if len(existing) > _EXTENSION_SET_THRESHOLD and len(incoming) > 1:
        seen = set(existing)
        to_add: list[str] = []
        for uri in incoming:
            if uri not in seen:
                seen.add(uri)
                to_add.append(uri)
        if to_add:
            existing.extend(to_add)
        return

    for uri in incoming:
        if uri not in existing:
            existing.append(uri)


def _find_artifact_index(
    artifacts: MutableSequence[Artifact], artifact_id: str
) -> int | None:
    """Return the index of the first artifact matching ``artifact_id``, or ``None``."""
    if len(artifacts) == 1:
        return 0 if artifacts[0].artifact_id == artifact_id else None
    for i, art in enumerate(artifacts):
        if art.artifact_id == artifact_id:
            return i
    return None


def _replace_or_add_artifact(
    task: Task,
    artifact_id: str,
    new_artifact_data: Artifact,
) -> None:
    """Replace an existing artifact matching ``artifact_id`` or append a new one."""
    artifacts = task.artifacts
    existing_index = _find_artifact_index(artifacts, artifact_id)
    if existing_index is not None:
        if logger.isEnabledFor(_DEBUG):
            logger.debug(
                'Replacing artifact at id %s for task %s',
                artifact_id,
                task.id,
            )
        artifacts[existing_index].CopyFrom(new_artifact_data)
    else:
        if logger.isEnabledFor(_DEBUG):
            logger.debug(
                'Adding new artifact with id %s for task %s',
                artifact_id,
                task.id,
            )
        artifacts.append(new_artifact_data)


@trace_function()
def append_artifact_to_task(task: Task, event: TaskArtifactUpdateEvent) -> None:
    """Helper method for updating a Task object with new artifact data from an event.

    Handles creating the artifacts list if it doesn't exist, adding new artifacts,
    and appending parts to existing artifacts based on the `append` flag in the event.

    Args:
        task: The `Task` object to modify.
        event: The `TaskArtifactUpdateEvent` containing the artifact data.
    """
    new_artifact_data: Artifact = event.artifact
    artifact_id: str = new_artifact_data.artifact_id
    artifacts = task.artifacts

    if not event.append:
        _replace_or_add_artifact(task, artifact_id, new_artifact_data)
        return

    existing_artifact: Artifact | None = None
    if len(artifacts) == 1:
        candidate = artifacts[0]
        if candidate.artifact_id == artifact_id:
            existing_artifact = candidate
    else:
        for art in artifacts:
            if art.artifact_id == artifact_id:
                existing_artifact = art
                break

    if existing_artifact is None:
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

    if logger.isEnabledFor(_DEBUG):
        logger.debug(
            'Appending parts to artifact id %s for task %s',
            artifact_id,
            task.id,
        )
    existing_artifact.parts.extend(new_artifact_data.parts)
    if new_artifact_data.HasField('metadata'):
        _merge_artifact_metadata(existing_artifact, new_artifact_data)
    new_extensions = new_artifact_data.extensions
    if new_extensions:
        _merge_artifact_extensions(existing_artifact.extensions, new_extensions)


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
        self._pending_event: Event | None = None
        self._plugins = (
            plugins if plugins is not None and plugins.has_task_hooks else None
        )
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

    @property
    def current_version(self) -> TaskVersion:
        """The version of the most recently read/written task snapshot."""
        return self._current_version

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

        logger.debug(
            'Attempting to get task from store with id: %s', self.task_id
        )
        from a2a.server.cluster.version import TaskVersion  # noqa: PLC0415

        stored = await self._versioned_store.get(
            self.task_id, self._call_context
        )
        if stored is not None:
            self._current_task = stored.task
            self._current_version = stored.version
            self._persisted_state = stored.task.status.state
            logger.debug('Task %s retrieved successfully.', self.task_id)
        else:
            self._current_task = None
            self._current_version = TaskVersion.MISSING
            self._persisted_state = None
            logger.debug('Task %s not found.', self.task_id)
        return self._current_task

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
            self._pending_event = event
            try:
                await self._save_task(event)
            finally:
                self._pending_event = None
            return event

        # Apply the event to a copy; _save_task caches it only once the store
        # accepts it. If the save raises, the cached task still matches the
        # store, so the failure path does not take an unsaved terminal state
        # for a saved one, and `prev` is the task as last read.
        task = Task()
        task.CopyFrom(await self.ensure_task(event))

        if isinstance(event, TaskStatusUpdateEvent):
            logger.debug(
                'Updating task %s status to: %s', task.id, event.status.state
            )
            if task.status.HasField('message'):
                task.history.append(task.status.message)
            if event.metadata:
                task.metadata.MergeFrom(event.metadata)
            task.status.CopyFrom(event.status)
        else:
            logger.debug('Appending artifact to task %s', task.id)
            append_artifact_to_task(task, event)

        self._pending_event = event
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
        from a2a.server.cluster.version import TaskVersion  # noqa: PLC0415

        task: Task | None = self._current_task
        if not task and self.task_id:
            logger.debug(
                'Attempting to retrieve existing task with id: %s', self.task_id
            )
            stored = await self._versioned_store.get(
                self.task_id, self._call_context
            )
            if stored is not None:
                task = stored.task
                self._current_version = stored.version
                self._persisted_state = stored.task.status.state
            else:
                self._current_version = TaskVersion.MISSING
                self._persisted_state = None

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

        Threads `_current_version` so a VersionedTaskStore can compare-and-swap;
        raises ConcurrentTaskModificationError on a stale write.
        """
        logger.debug('Saving task with id: %s', task.id)
        prev = self._current_task
        self._current_version = await self._versioned_store.save(
            task,
            event=self._pending_event,
            prev=prev,
            prev_version=self._current_version,
            context=self._call_context,
        )
        self._current_task = task
        if not self.task_id:
            logger.info('New task created with id: %s', task.id)
            self.task_id = task.id
            self.context_id = task.context_id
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
        return task
