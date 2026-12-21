from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass

from a2a.server.cluster.version import TaskVersion
from a2a.server.context import ServerCallContext
from a2a.server.events.event_queue import TaskEvent
from a2a.server.tasks.task_store import (
    TaskStore,
    ensure_store_tracking_ready,
)
from a2a.types.a2a_pb2 import ListTasksRequest, ListTasksResponse, Task


@dataclass(frozen=True)
class StoredTask:
    """A task together with the version it was read at."""

    task: Task
    version: TaskVersion


class ConcurrentTaskModificationError(Exception):
    """Raised by `VersionedTaskStore.save` or `VersionedTaskStore.update` on a stale write."""

    def __init__(self, task_id: str) -> None:
        super().__init__(
            f'Task {task_id} was modified concurrently by another writer'
        )
        self.task_id = task_id


class VersionedTaskStore(ABC):
    """A `TaskStore` variant with snapshot versioning to prevent concurrent re-writes."""

    @property
    def tracks_generations(self) -> bool:
        """Whether this store persists and tracks task generations.

        Stores that initialize lazily (such as the built-in database stores)
        report a reliable value once any store operation (`get`, `save`,
        `update`, `list`, `delete`) has completed. A store that learns only
        during its first `save()` that it cannot track generations must itself
        store generation 0 for that write. A store that wraps another store
        should forward this property to the wrapped store.
        """
        return True

    @property
    def tracks_timeline(self) -> bool:
        """Whether this store persists task timelines and task timestamps.

        Covers `Task.timeline`, `Task.created_at` and `Task.updated_at`. False
        whenever `tracks_generations` is false. Reliable at the same point as
        `tracks_generations`. A store that wraps another store should forward
        this property to the wrapped store.
        """
        return self.tracks_generations

    async def _ensure_tracking_ready(self) -> None:  # noqa: B027
        """Makes `tracks_generations` and `tracks_timeline` reliable.

        Called through `ensure_store_tracking_ready` before the flags are
        read on a store that may not have been used yet. Does nothing by
        default. A store that learns the flags lazily (for example from the
        database schema on its first operation) overrides this to do that
        step; a store that wraps another forwards the call.
        """

    @abstractmethod
    async def save(
        self,
        task: Task,
        *,
        event: TaskEvent | None,
        prev: Task | None,
        prev_version: TaskVersion,
        context: ServerCallContext,
    ) -> TaskVersion:
        """Persists `task` and returns its new version.

        Args:
            task: The task state to persist.
            event: The event that produced this state, or `None` for a direct
                write. Carries the same `generation` as `task`. Besides the
                events agents enqueue, this can be a `TaskMessageUpdateEvent`
                for a client message.
            prev: The task as previously read, for implementations that diff.
            prev_version: The version `task` was derived from. Implementations
                MUST raise `ConcurrentTaskModificationError` if the currently
                stored version differs. `TaskVersion.MISSING` marks a first
                write. Any write on top of a terminal stored task MUST raise
                `ConcurrentTaskModificationError`, even when `prev_version`
                matches: a terminal state is final.
            context: The server call context (used to resolve the owner).

        Returns:
            The new `TaskVersion` for the persisted task.

        Raises:
            ConcurrentTaskModificationError: If `prev_version` is stale.
        """

    @abstractmethod
    async def get(
        self, task_id: str, context: ServerCallContext
    ) -> StoredTask | None:
        """Retrieves a task with its version, or `None` if it does not exist."""

    @abstractmethod
    async def list(
        self,
        params: ListTasksRequest,
        context: ServerCallContext,
    ) -> ListTasksResponse:
        """Retrieves a list of tasks from the store."""

    @abstractmethod
    async def delete(self, task_id: str, context: ServerCallContext) -> None:
        """Deletes a task from the store by ID."""

    async def update(
        self,
        task_id: str,
        change: Callable[[Task], TaskEvent | None],
        *,
        context: ServerCallContext,
    ) -> StoredTask | None:
        """Applies `change` to the current task and saves the result.

        `change` edits the task it is given and returns the event for the
        write, or `None` to leave the task as it is. It always sees the
        latest state, so the write never discards another writer's change.
        This implementation re-reads and calls `change` again when another
        writer gets in first; stores that can lock the task should override
        it so `change` applies on the first attempt.

        Returns:
            The task after the change, or `None` if the task does not exist.
        """
        while True:
            stored = await self.get(task_id, context)
            if stored is None:
                return None
            task = Task()
            task.CopyFrom(stored.task)
            event = change(task)
            if event is None:
                return stored
            try:
                version = await self.save(
                    task,
                    event=event,
                    prev=stored.task,
                    prev_version=stored.version,
                    context=context,
                )
            except ConcurrentTaskModificationError:
                continue
            return StoredTask(task, version)


class LegacyTaskStoreAdapter(VersionedTaskStore):
    """Runs an unversioned `TaskStore` under the `VersionedTaskStore` interface."""

    def __init__(self, store: TaskStore) -> None:
        self._store = store

    @property
    def store(self) -> TaskStore:
        """The wrapped task store."""
        return self._store

    @property
    def tracks_generations(self) -> bool:
        """Whether the wrapped store persists and tracks task generations."""
        return bool(getattr(self._store, 'tracks_generations', True))

    @property
    def tracks_timeline(self) -> bool:
        """Whether the wrapped store persists task timelines and timestamps."""
        return self.tracks_generations and bool(
            getattr(self._store, 'tracks_timeline', True)
        )

    async def _ensure_tracking_ready(self) -> None:
        """Initializes the wrapped store when it prepares tracking lazily."""
        await ensure_store_tracking_ready(self._store)

    async def save(
        self,
        task: Task,
        *,
        event: TaskEvent | None,
        prev: Task | None,
        prev_version: TaskVersion,
        context: ServerCallContext,
    ) -> TaskVersion:
        """Saves via the wrapped store; ignores version args, returns MISSING."""
        del event, prev, prev_version  # unversioned store ignores these
        await self._store.save(task, context)
        return TaskVersion.MISSING

    async def get(
        self, task_id: str, context: ServerCallContext
    ) -> StoredTask | None:
        """Gets from the wrapped store, pairing the result with MISSING."""
        task = await self._store.get(task_id, context)
        if task is None:
            return None
        return StoredTask(task, TaskVersion.MISSING)

    async def list(
        self,
        params: ListTasksRequest,
        context: ServerCallContext,
    ) -> ListTasksResponse:
        """Lists tasks via the wrapped store."""
        return await self._store.list(params, context)

    async def delete(self, task_id: str, context: ServerCallContext) -> None:
        """Deletes a task via the wrapped store."""
        await self._store.delete(task_id, context)
