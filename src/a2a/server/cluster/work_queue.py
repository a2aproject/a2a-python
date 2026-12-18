"""Sticky-owner task router and RPC mailbox for clustered replicas.

Every message and cancel for a task goes through a `WorkQueue`. Unlike a
stateless competing-consumer message broker, this coordinator assigns each
task at most one owning replica at a time: an unowned task is claimed locally
where the request lands, and work arriving on any other replica is forwarded
to the owner.

The worker/claim handshake types (`WorkItem`, `Admission`, `Outcome`,
`TaskClaim`, `TaskWorker`) are provisional internal contracts that may change
without notice, and are not re-exported from `a2a.server.cluster`.
"""

from __future__ import annotations

import asyncio
import contextlib
import threading

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol


if TYPE_CHECKING:
    from collections.abc import (
        AsyncGenerator,
        AsyncIterator,
        Awaitable,
        Callable,
    )

    from a2a.server.cluster.version import TaskVersion
    from a2a.server.context import ServerCallContext
    from a2a.server.events.event_queue import TaskEvent
    from a2a.types.a2a_pb2 import (
        CancelTaskRequest,
        Message,
        SendMessageRequest,
        StreamError,
        Task,
    )


@dataclass(frozen=True)
class WorkItem:
    """One message or cancel for a task."""

    task_id: str
    request: SendMessageRequest | CancelTaskRequest
    call_context: ServerCallContext
    # True when the caller reads an event stream (SendStreamingMessage or the
    # opening request of a SendLiveMessage stream), not one result.
    streaming: bool = False
    # True for SendLiveMessage. With streaming the item opens the caller's
    # stream; without, it is a later message on a bidirectional live stream.
    live: bool = False
    # Set by the queue on the owner when the item came from another replica.
    forwarded: bool = False


@dataclass(frozen=True)
class Outcome:
    """What the caller of a finished item gets back."""

    # The send or cancel result. On a forwarded stream, only a direct Message
    # reply or a partially saved Task when no turn started.
    result: Task | Message | None = None
    # On a stream, the task versions before the turn's first saved event and
    # after its last one. `end_version` is None when the turn did not end on
    # its own, e.g. it was cancelled; the caller then reads to a final state.
    start_version: TaskVersion | None = None
    end_version: TaskVersion | None = None
    # For live input, why the agent did not get it, if it did not.
    stream_error: StreamError | None = None
    # For a forwarded streaming send that joined a running turn, the task
    # snapshot as saved with the input, yielded before tailing the log.
    opening: Task | None = None


@dataclass(frozen=True)
class Admission:
    """The owner's answer to `WorkQueue.submit`.

    `events` is the caller's own subscription to the turn, for a streaming
    send handled on this replica. Otherwise `outcome` resolves when the item
    is done, and raises the item's error.

    For a streaming send handled on another replica, `turn_start` resolves
    with the task version before the turn's first saved event, once the
    turn starts. The caller streams the shared log from there to
    `Outcome.end_version`.

    For live input, `turn_start` resolves with the task version once the
    message is saved, and is cancelled if it never is. `outcome` resolves
    once the agent has the input.
    """

    events: AsyncGenerator[TaskEvent, None] | None = None
    outcome: Awaitable[Outcome] | None = None
    turn_start: Awaitable[TaskVersion] | None = None


class ClaimLostError(Exception):
    """Another replica took over a task this replica owned."""


class TaskClaim(ABC):
    """This replica's ownership of one task.

    Each `ActiveTask` created for the task holds the claim until it is
    cleaned up. The task is given up once nothing holds the claim.
    """

    @abstractmethod
    def hold(self, on_lost: Callable[[], None]) -> None:
        """Records a holder; `on_lost` runs if another replica takes over."""

    @abstractmethod
    async def release(self, on_lost: Callable[[], None]) -> None:
        """Drops the holder registered with `on_lost`."""

    @abstractmethod
    async def turn_started(self) -> None:
        """Records that a turn runs, so a crash of this replica is recovered.

        Raises `ClaimLostError` if the task was taken over.
        """

    @abstractmethod
    async def turn_ended(self) -> None:
        """Records that the turn's last event is saved."""

    async def ensure_active(self) -> None:  # noqa: B027
        """Raises `ClaimLostError` if this replica no longer holds the claim."""


class TaskWorker(Protocol):
    """Runs a task's work on its owner. Implemented by the request handler."""

    async def handle(self, item: WorkItem, claim: TaskClaim) -> Admission:
        """Admits one item. Returns once the item is queued on the task.

        The queue serializes `handle` calls per task, so this must return once
        the item is queued rather than waiting for a running turn to finish.
        """
        ...

    async def recover(
        self, task_id: str, context: ServerCallContext, reason: str
    ) -> None:
        """Fails a task whose turn stopped before it ended, giving `reason`."""
        ...


class WorkQueue(ABC):
    """Decides which replica runs a task and delivers the task's work there.

    Every implementation guarantees that:

    1. At most one live replica owns a task.
    2. The owner admits a task's items one at a time, in submit order
       (serializing `TaskWorker.handle` per task without blocking admission
       on an already-running turn).
    3. A task whose owner died while a turn ran is passed to
       `TaskWorker.recover` on the next owner.
    4. Giving a task up never loses an item submitted at the same time.
    """

    @abstractmethod
    def register(self, worker: TaskWorker) -> None:
        """Sets the worker that runs items on this replica."""

    @abstractmethod
    async def submit(self, item: WorkItem) -> Admission:
        """Delivers `item` to the task's owner and returns its answer.

        The caller has already checked that the item's caller may act on the
        task; a queue does not check ownership again.
        """

    async def start(self) -> None:  # noqa: B027
        """Starts background work, if the queue has any."""

    async def aclose(self) -> None:  # noqa: B027
        """Stops taking work. Owned tasks are left to other replicas."""


class _LocalClaim(TaskClaim):
    def hold(self, on_lost: Callable[[], None]) -> None:
        pass

    async def release(self, on_lost: Callable[[], None]) -> None:
        pass

    async def turn_started(self) -> None:
        pass

    async def turn_ended(self) -> None:
        pass


LOCAL_CLAIM: TaskClaim = _LocalClaim()
"""The claim of a process that owns every task, such as a single replica."""


class _KeyedAsyncLocks:
    """Reference-counted per-key asyncio locks created lazily per event loop.

    Rejects concurrent acquisition of the same key from another event loop
    with `RuntimeError` and evicts each lock once its last holder exits.
    """

    def __init__(self, *, loop_error: str) -> None:
        self._guard = threading.Lock()
        self._loop_error = loop_error
        self._locks: dict[
            str, tuple[asyncio.Lock, asyncio.AbstractEventLoop, int]
        ] = {}

    def __contains__(self, key: str) -> bool:
        with self._guard:
            return key in self._locks

    def __bool__(self) -> bool:
        with self._guard:
            return bool(self._locks)

    def ref_count(self, key: str) -> int:
        with self._guard:
            entry = self._locks.get(key)
            return 0 if entry is None else entry[2]

    @contextlib.asynccontextmanager
    async def acquire(self, key: str) -> AsyncIterator[None]:
        loop = asyncio.get_running_loop()
        with self._guard:
            entry = self._locks.get(key)
            if entry is None:
                lock = asyncio.Lock()
                self._locks[key] = (lock, loop, 1)
            else:
                lock, owner_loop, refs = entry
                if owner_loop is not loop:
                    raise RuntimeError(self._loop_error)
                self._locks[key] = (lock, owner_loop, refs + 1)
        try:
            async with lock:
                yield
        finally:
            with self._guard:
                lock, owner_loop, refs = self._locks[key]
                if refs <= 1:
                    del self._locks[key]
                else:
                    self._locks[key] = (lock, owner_loop, refs - 1)


class InMemoryWorkQueue(WorkQueue):
    """Runs every task in this process. The default for a single replica."""

    def __init__(self) -> None:
        self._worker: TaskWorker | None = None
        # Reference-counted per-task locks created lazily on submit so no
        # asyncio primitive is bound at construction time and no lock is
        # evicted while another caller is queued on it.
        self._task_locks = _KeyedAsyncLocks(
            loop_error='InMemoryWorkQueue task admission cannot span event loops'
        )

    def register(self, worker: TaskWorker) -> None:  # noqa: D102
        if self._worker is not None:
            raise RuntimeError('A WorkQueue serves one request handler')
        self._worker = worker

    async def submit(self, item: WorkItem) -> Admission:  # noqa: D102
        if self._worker is None:
            raise RuntimeError('No TaskWorker is registered')
        worker = self._worker
        async with self._task_locks.acquire(item.task_id):
            return await worker.handle(item, LOCAL_CLAIM)
