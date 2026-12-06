from __future__ import annotations

import inspect

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any


if TYPE_CHECKING:
    from a2a.server.context import ServerCallContext
    from a2a.server.events.event_queue import Event
    from a2a.server.tasks.version import TaskVersion
    from a2a.types.a2a_pb2 import ListTasksRequest, ListTasksResponse, Task


@dataclass(frozen=True)
class StoredTask:
    """A task together with the version it was read at."""

    task: Task
    version: TaskVersion


class ConcurrentTaskModificationError(Exception):
    """Raised by `TaskStore.save` when `prev_version` is stale."""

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
        event: Event | None = None,
        prev: Task | None = None,
        prev_version: TaskVersion,
        context: ServerCallContext,
    ) -> TaskVersion:
        """Persists `task` and returns its new version.

        Args:
            task: The task state to persist.
            event: The event that produced this state, or `None` for a direct
                write.
            prev: The task as previously read, for implementations that diff.
            prev_version: The version `task` was derived from. Implementations
                MUST raise `ConcurrentTaskModificationError` if the currently
                stored version differs. `TaskVersion.MISSING` marks a first
                write. A write moving `task` to CANCELED updates the status of
                an existing non-terminal stored task without a version check
                (preserving concurrent history/artifact writes), creates the
                task at version 1 when `prev_version` is `TaskVersion.MISSING`
                and no row exists, and raises `ConcurrentTaskModificationError`
                if the stored task is already terminal or absent with a
                non-missing `prev_version`.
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
