from abc import ABC, abstractmethod
from typing import TYPE_CHECKING

from a2a.server.context import ServerCallContext
from a2a.types.a2a_pb2 import ListTasksRequest, ListTasksResponse, Task


if TYPE_CHECKING:
    from a2a.server.cluster.task_store import VersionedTaskStore


class TaskStore(ABC):
    """Agent Task Store interface.

    Defines the methods for persisting and retrieving `Task` objects.
    """

    @property
    def tracks_generations(self) -> bool:
        """Whether this store persists and tracks task generations.

        Stores that initialize lazily (such as the built-in database stores)
        report a reliable value once any store operation (`get`, `save`,
        `list`, `delete`) has completed. A store that learns only during its
        first `save()` that it cannot track generations must itself store
        generation 0 for that write. A store that wraps another store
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
    async def save(self, task: Task, context: ServerCallContext) -> None:
        """Saves or updates a task in the store."""

    @abstractmethod
    async def get(
        self, task_id: str, context: ServerCallContext
    ) -> Task | None:
        """Retrieves a task from the store by ID."""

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


async def ensure_store_tracking_ready(
    store: 'TaskStore | VersionedTaskStore',
) -> None:
    """Calls the `_ensure_tracking_ready` hook of `store`.

    Does nothing for a store that does not have the hook, such as one that
    does not derive from the SDK's store classes.
    """
    hook = getattr(store, '_ensure_tracking_ready', None)
    if hook is not None:
        await hook()
