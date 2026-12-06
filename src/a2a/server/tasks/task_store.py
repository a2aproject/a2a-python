from __future__ import annotations

import inspect

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from a2a.types.a2a_pb2 import Task


if TYPE_CHECKING:
    from collections.abc import Callable

    from a2a.server.context import ServerCallContext
    from a2a.server.events.event_queue import TaskEvent
    from a2a.server.tasks.version import TaskVersion
    from a2a.types.a2a_pb2 import ListTasksRequest, ListTasksResponse


@dataclass(frozen=True)
class StoredTask:
    """A task together with the version it was read at."""

    task: Task
    version: TaskVersion


class ConcurrentTaskModificationError(Exception):
    """Raised by `TaskStore.save` or `TaskStore.update` on a stale write."""

    def __init__(self, task_id: str) -> None:
        super().__init__(
            f'Task {task_id} was modified concurrently by another writer'
        )
        self.task_id = task_id


class TaskStore(ABC):
    """Versioned Agent Task Store interface.

    Defines the methods for persisting and retrieving `Task` objects with
    optimistic concurrency control via `TaskVersion`.
    """

    def __init_subclass__(cls, **kwargs: Any) -> None:
        """Verifies concrete subclasses implement the versioned `save` contract."""
        super().__init_subclass__(**kwargs)
        save_fn = cls.__dict__.get('save')
        if save_fn is None or getattr(save_fn, '__isabstractmethod__', False):
            return
        save_fn = getattr(save_fn, '__func__', save_fn)
        try:
            params = inspect.signature(save_fn).parameters
        except (TypeError, ValueError):
            return
        prev_param = params.get('prev_version')
        accepts_prev_version = (
            prev_param is not None
            and prev_param.kind is not inspect.Parameter.POSITIONAL_ONLY
        ) or any(
            p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
        )
        if not accepts_prev_version:
            raise TypeError(
                f'{cls.__name__}.save() must accept keyword argument '
                "'prev_version' (TaskStore uses versioned save/get in 2.0)"
            )

    @abstractmethod
    async def save(
        self,
        task: Task,
        *,
        event: TaskEvent | None = None,
        prev: Task | None = None,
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
