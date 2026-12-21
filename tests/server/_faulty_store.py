"""Fault-injecting in-memory VersionedTaskStore double for tests."""

import asyncio

from collections.abc import Callable

from a2a.server.cluster import (
    ConcurrentTaskModificationError,
    StoredTask,
    TaskVersion,
    VersionedTaskStore,
)
from a2a.server.context import ServerCallContext
from a2a.server.events.event_queue import TaskEvent
from a2a.server.tasks.inmemory_task_store import InMemoryTaskStore
from a2a.types.a2a_pb2 import (
    ListTasksRequest,
    ListTasksResponse,
    Task,
    TaskArtifactUpdateEvent,
)


class FaultInjectingVersionedStore(VersionedTaskStore):
    """In-memory CAS VersionedTaskStore with deterministic conflict/error/gate hooks."""

    def __init__(self) -> None:
        self._inner = InMemoryTaskStore()
        self._versions: dict[str, int] = {}
        self.calls = 0
        self.fail_on_calls: set[int] = set()
        self.always_fail_artifacts: set[str] = set()
        self.on_fail: dict[int, Callable[[], object]] = {}
        self.raise_on_calls: dict[int, BaseException] = {}
        self.gate_on_call: int | None = None
        self.gate_entered = asyncio.Event()
        self.gate_release = asyncio.Event()

    async def save(
        self,
        task: Task,
        *,
        event: TaskEvent | None,
        prev: Task | None,
        prev_version: TaskVersion,
        context: ServerCallContext,
    ) -> TaskVersion:
        """Persists `task` after applying any configured gate, error, or conflict hook."""
        del prev
        self.calls += 1
        idx = self.calls
        if self.gate_on_call == idx:
            self.gate_on_call = None
            self.gate_entered.set()
            await self.gate_release.wait()
        if idx in self.raise_on_calls:
            raise self.raise_on_calls.pop(idx)
        if idx in self.fail_on_calls or (
            isinstance(event, TaskArtifactUpdateEvent)
            and event.artifact.artifact_id in self.always_fail_artifacts
        ):
            cb = self.on_fail.pop(idx, None)
            if cb is not None:
                res = cb()
                if asyncio.iscoroutine(res):
                    await res
            raise ConcurrentTaskModificationError(task.id)
        cur = self._versions.get(task.id, 0)
        if not prev_version.is_missing and TaskVersion(cur) != prev_version:
            raise ConcurrentTaskModificationError(task.id)
        new_ver = cur + 1
        copy = Task()
        copy.CopyFrom(task)
        await self._inner.save(copy, context)
        self._versions[task.id] = new_ver
        return TaskVersion(new_ver)

    async def get(
        self, task_id: str, context: ServerCallContext
    ) -> StoredTask | None:
        """Returns a defensive copy of the stored task with its current version."""
        task = await self._inner.get(task_id, context)
        if task is None:
            return None
        copy = Task()
        copy.CopyFrom(task)
        return StoredTask(copy, TaskVersion(self._versions.get(task_id, 0)))

    async def list(
        self, params: ListTasksRequest, context: ServerCallContext
    ) -> ListTasksResponse:
        """Delegates listing to the underlying in-memory task store."""
        return await self._inner.list(params, context)

    async def delete(self, task_id: str, context: ServerCallContext) -> None:
        """Deletes the task and clears its tracked version."""
        await self._inner.delete(task_id, context)
        self._versions.pop(task_id, None)
