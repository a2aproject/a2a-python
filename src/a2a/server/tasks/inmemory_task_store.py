from __future__ import annotations

import logging
import threading

from dataclasses import dataclass
from typing import TYPE_CHECKING

from a2a.server.owner_resolver import OwnerResolver, resolve_user_scope
from a2a.server.tasks.task_store import (
    ConcurrentTaskModificationError,
    StoredTask,
    TaskStore,
)
from a2a.server.tasks.version import TaskVersion
from a2a.types import a2a_pb2
from a2a.types.a2a_pb2 import Task, TaskState
from a2a.utils.constants import (
    DEFAULT_LIST_TASKS_PAGE_SIZE,
    TERMINAL_TASK_STATES,
)
from a2a.utils.errors import InvalidParamsError
from a2a.utils.task import (
    ListTasksCursor,
    decode_list_tasks_cursor,
    decode_page_token,
    encode_list_tasks_cursor,
)


if TYPE_CHECKING:
    from collections.abc import Sequence

    from a2a.server.context import ServerCallContext
    from a2a.server.events.event_queue import Event


logger = logging.getLogger(__name__)


def _copy_task(task: Task) -> Task:
    copied = Task()
    copied.CopyFrom(task)
    return copied


def _as_int(version: TaskVersion) -> int:
    """Extracts the integer value of a version, or raises if not an int."""
    value = version._value  # noqa: SLF001
    if not isinstance(value, int):
        raise TypeError(
            'InMemoryTaskStore requires integer versions, got '
            f'{type(value).__name__}'
        )
    return value


def _list_sort_key(task: Task) -> tuple[bool, int, str]:
    """`ListTasks` sort key: `(has timestamp, timestamp, id)`, sorted descending."""
    has_timestamp = task.HasField('status') and task.status.HasField(
        'timestamp'
    )
    return (
        has_timestamp,
        task.status.timestamp.ToNanoseconds() if has_timestamp else 0,
        task.id,
    )


def _cursor_for(task: Task) -> ListTasksCursor:
    has_timestamp, timestamp_ns, task_id = _list_sort_key(task)
    return ListTasksCursor(
        timestamp_ns=timestamp_ns if has_timestamp else None, task_id=task_id
    )


@dataclass
class _Entry:
    task: Task
    version: int


class InMemoryTaskStore(TaskStore):
    """Versioned in-memory implementation of `TaskStore`.

    Stores deep copies of tasks keyed by owner and task ID so callers cannot
    corrupt stored snapshots by mutating returned objects. Uses a
    `threading.RLock` so a shared instance remains safe across multiple event
    loops and threads. Task data is lost when the server process stops.
    """

    def __init__(
        self,
        owner_resolver: OwnerResolver = resolve_user_scope,
    ) -> None:
        """Initializes the InMemoryTaskStore.

        Args:
            owner_resolver: Resolver for task owners.
        """
        logger.debug('Initializing InMemoryTaskStore')
        self._entries: dict[str, dict[str, _Entry]] = {}
        self.lock = threading.RLock()
        self.owner_resolver = owner_resolver

    def _get_owner_entries(self, owner: str) -> dict[str, _Entry]:
        return self._entries.get(owner, {})

    async def save(
        self,
        task: Task,
        *,
        event: Event | None = None,
        prev: Task | None = None,
        prev_version: TaskVersion,
        context: ServerCallContext,
    ) -> TaskVersion:
        """Saves or updates a task with compare-and-swap versioning."""
        del event, prev
        owner = self.owner_resolver(context)
        task_copy = _copy_task(task)
        expected = 0 if prev_version.is_missing else _as_int(prev_version)

        with self.lock:
            owner_entries = self._entries.get(owner)
            existing = owner_entries.get(task.id) if owner_entries else None
            if task.status.state == TaskState.TASK_STATE_CANCELED:
                if existing is None:
                    if not prev_version.is_missing:
                        raise ConcurrentTaskModificationError(task.id)
                    new_version = 1
                    stored_task = task_copy
                else:
                    if existing.task.status.state in TERMINAL_TASK_STATES:
                        raise ConcurrentTaskModificationError(task.id)
                    # Preserve concurrent history/artifact writes on the stored task.
                    stored_task = _copy_task(existing.task)
                    stored_task.status.CopyFrom(task_copy.status)
                    new_version = existing.version + 1
            elif prev_version.is_missing:
                if existing is not None:
                    raise ConcurrentTaskModificationError(task.id)
                new_version = 1
                stored_task = task_copy
            else:
                if existing is None or existing.version != expected:
                    raise ConcurrentTaskModificationError(task.id)
                new_version = expected + 1
                stored_task = task_copy

            self._entries.setdefault(owner, {})[task.id] = _Entry(
                task=stored_task, version=new_version
            )
            logger.debug(
                'Task %s for owner %s saved at version %d.',
                task.id,
                owner,
                new_version,
            )
            return TaskVersion(new_version)

    async def get(
        self, task_id: str, context: ServerCallContext
    ) -> StoredTask | None:
        """Retrieves a copy of a task and its version by ID for the given owner."""
        owner = self.owner_resolver(context)
        with self.lock:
            entry = self._get_owner_entries(owner).get(task_id)
            if entry is None:
                logger.debug(
                    'Task %s not found in store for owner %s.', task_id, owner
                )
                return None
            task = entry.task
            version = entry.version
        return StoredTask(_copy_task(task), TaskVersion(version))

    async def list(
        self,
        params: a2a_pb2.ListTasksRequest,
        context: ServerCallContext,
    ) -> a2a_pb2.ListTasksResponse:
        """Retrieves a list of copied tasks from the store for the given owner."""
        owner = self.owner_resolver(context)
        logger.debug('Listing tasks for owner %s with params %s', owner, params)

        with self.lock:
            tasks = [
                entry.task for entry in self._get_owner_entries(owner).values()
            ]

        # Filter tasks
        if params.context_id:
            tasks = [
                task for task in tasks if task.context_id == params.context_id
            ]
        if params.status:
            tasks = [
                task for task in tasks if task.status.state == params.status
            ]
        if params.HasField('status_timestamp_after'):
            last_updated_after_ns = (
                params.status_timestamp_after.ToNanoseconds()
            )
            tasks = [
                task
                for task in tasks
                if (
                    task.HasField('status')
                    and task.status.HasField('timestamp')
                    and task.status.timestamp.ToNanoseconds()
                    >= last_updated_after_ns
                )
            ]

        tasks.sort(key=_list_sort_key, reverse=True)

        total_size = len(tasks)
        start_idx = 0
        if params.page_token:
            cursor = decode_list_tasks_cursor(params.page_token)
            if cursor is None:
                start_idx = self._legacy_start_index(tasks, params.page_token)
            else:
                after = cursor.sort_key()
                start_idx = next(
                    (
                        i
                        for i, task in enumerate(tasks)
                        if _list_sort_key(task) < after
                    ),
                    total_size,
                )
        page_size = params.page_size or DEFAULT_LIST_TASKS_PAGE_SIZE
        end_idx = start_idx + page_size
        next_page_token = (
            encode_list_tasks_cursor(_cursor_for(tasks[end_idx - 1]))
            if end_idx < total_size
            else None
        )
        page_tasks = [_copy_task(task) for task in tasks[start_idx:end_idx]]

        return a2a_pb2.ListTasksResponse(
            next_page_token=next_page_token,
            tasks=page_tasks,
            total_size=total_size,
            page_size=page_size,
        )

    @staticmethod
    def _legacy_start_index(tasks: Sequence[Task], page_token: str) -> int:
        """Resolves a legacy page token, which names the first task of the page."""
        start_task_id = decode_page_token(page_token)
        for i, task in enumerate(tasks):
            if task.id == start_task_id:
                return i
        raise InvalidParamsError(f'Invalid page token: {page_token}')

    async def delete(self, task_id: str, context: ServerCallContext) -> None:
        """Deletes a task and its version from the in-memory store."""
        owner = self.owner_resolver(context)
        with self.lock:
            owner_entries = self._get_owner_entries(owner)
            if task_id not in owner_entries:
                logger.warning(
                    'Attempted to delete nonexistent task with id: %s for owner %s',
                    task_id,
                    owner,
                )
                return

            del owner_entries[task_id]
            logger.debug(
                'Task %s deleted successfully for owner %s.', task_id, owner
            )
            if not owner_entries:
                del self._entries[owner]
                logger.debug('Removed empty owner %s from store.', owner)
