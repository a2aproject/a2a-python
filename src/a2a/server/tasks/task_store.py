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
        """Whether this store persists task generations.

        Reliable after the first store operation; wrappers should forward it.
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
        """Initializes tracking flags before they are read.

        Lazy stores override this; wrappers forward it.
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
