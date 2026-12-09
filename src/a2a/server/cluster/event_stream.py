from abc import ABC, abstractmethod
from collections.abc import AsyncGenerator
from dataclasses import dataclass

from a2a.server.context import ServerCallContext
from a2a.server.events.event_queue import StoredEvent
from a2a.server.tasks.version import TaskVersion


@dataclass(frozen=True)
class VersionedEvent:
    """An event together with the task version produced by applying it."""

    event: StoredEvent
    version: TaskVersion


class TaskEventStream(ABC):
    """Delivers task events across replicas.

    A stream backed by a durable event log sets `tracks_generations` and
    implements `subscribe_after_generation`, which lets a long-polling
    `GetTask` wake on writes made by other replicas and lets clients resume
    from the last `generation` they saw.
    """

    tracks_generations: bool = False

    @abstractmethod
    async def publish(
        self,
        task_id: str,
        event: VersionedEvent,
        *,
        context: ServerCallContext,
    ) -> None:
        """Publishes one event for `task_id` to all replicas.

        Args:
            task_id: Identifier of the task the event belongs to.
            event: The event and the task version produced by applying it.
            context: Call context whose owner the event belongs to (used by
                owner-scoped implementations for tenant/user isolation).
        """

    @abstractmethod
    def subscribe(
        self,
        task_id: str,
        *,
        after: TaskVersion,
        context: ServerCallContext,
    ) -> AsyncGenerator[VersionedEvent, None]:
        """Yields events for `task_id` newer than `after` visible to `context`."""

    @abstractmethod
    async def destroy(
        self,
        task_id: str,
        *,
        context: ServerCallContext,
    ) -> None:
        """Releases resources for a task that has reached a terminal state."""

    def subscribe_after_generation(
        self,
        task_id: str,
        *,
        after_generation: int,
        context: ServerCallContext,
    ) -> AsyncGenerator[VersionedEvent, None]:
        """Yields events for `task_id` whose generation is above the given one.

        Replays logged events first, then follows new ones. Only available
        when `tracks_generations` is true.
        """
        raise NotImplementedError
