"""Shared enums, SQLAlchemy helpers, and protocols for `DatabaseWorkQueue`."""

from __future__ import annotations

import math
import secrets

from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING, Any, Protocol, TypeVar

from sqlalchemy import and_, select
from sqlalchemy.exc import (
    DBAPIError,
    DataError,
    IntegrityError,
    ProgrammingError,
)

from a2a.server.cluster.database_task_store import _is_transient
from a2a.server.models import (
    create_replica_model,
    create_task_claim_model,
    create_work_item_model,
)


if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Coroutine
    from contextlib import AbstractAsyncContextManager

    from sqlalchemy.ext.asyncio import AsyncSession

    from a2a.server.cluster.call_context_codec import CallContextCodec
    from a2a.server.cluster.work_queue import TaskWorker


T = TypeVar('T')


class WorkItemState(str, Enum):
    """Lifecycle states of a row in `a2a_work_items`."""

    PENDING = 'pending'
    ACCEPTED = 'accepted'
    DONE = 'done'
    EXPIRED = 'expired'


class WorkItemKind(str, Enum):
    """Supported request kinds stored in `a2a_work_items`."""

    SEND = 'send'
    CANCEL = 'cancel'
    LIVE = 'live'


UNAVAILABLE_MESSAGE = 'The replica that owns the task did not answer in time.'
REJOINING_MESSAGE = 'This replica is rejoining the cluster; try again.'
DEFAULT_ATTEMPTS = 5
# PostgreSQL's SQLSTATE for a lock wait cut short by lock_timeout.
LOCK_TIMEOUT_SQLSTATE = '55P03'
# Floor in seconds for the recovery timeout: enough for slow saves, not a hang.
MIN_RECOVERY_TIMEOUT = 30.0
# replica_id column is String(255) and join appends a 9-char '-xxxxxxxx' suffix.
MAX_REPLICA_NAME_LEN = 246


@dataclass(frozen=True)
class WorkQueueModels:
    """ORM model classes bound to the configured work-queue table names."""

    replica: Any
    claim: Any
    item: Any

    @classmethod
    def create(
        cls,
        *,
        replica_table_name: str = 'a2a_replicas',
        claim_table_name: str = 'a2a_task_claims',
        work_item_table_name: str = 'a2a_work_items',
    ) -> WorkQueueModels:
        return cls(
            replica=create_replica_model(replica_table_name),
            claim=create_task_claim_model(claim_table_name),
            item=create_work_item_model(work_item_table_name),
        )


class QueueRuntime(Protocol):
    """Internal runtime hooks exposed by `DatabaseWorkQueue` to `_wq`."""

    @property
    def models(self) -> WorkQueueModels: ...

    @property
    def poll_interval(self) -> float: ...

    @property
    def heartbeat_interval(self) -> float: ...

    @property
    def liveness_timeout(self) -> float: ...

    @property
    def admission_timeout(self) -> float: ...

    @property
    def codec(self) -> CallContextCodec: ...

    def now(self) -> float: ...

    def is_closed(self) -> bool: ...

    def has_worker(self) -> bool: ...

    def session(self) -> AbstractAsyncContextManager[AsyncSession]: ...

    def transaction(self) -> AbstractAsyncContextManager[AsyncSession]: ...

    def admission_lock(
        self, task_id: str
    ) -> AbstractAsyncContextManager[None]: ...

    async def retry(self, operation: Callable[[], Awaitable[T]]) -> T: ...

    def spawn(self, coro: Coroutine[Any, Any, Any]) -> Any: ...

    async def run_in_task(
        self,
        coro: Coroutine[Any, Any, T],
        *,
        on_abandoned: Callable[[T], None] | None = None,
    ) -> T: ...

    def require_worker(self) -> TaskWorker: ...


def is_contention(error: DBAPIError) -> bool:
    """Whether a transaction failed on contention and can run again.

    Includes a lock wait cut short by PostgreSQL `lock_timeout`.
    """
    return (
        _is_transient(error)
        or getattr(error.orig, 'sqlstate', None) == LOCK_TIMEOUT_SQLSTATE
    )


def is_permanent_db_error(error: BaseException) -> bool:
    """Whether a DB error cannot succeed on retry (e.g. invalid JSON/schema)."""
    return isinstance(error, (DataError, IntegrityError, ProgrammingError))


def new_epoch() -> int:
    """A claim token no earlier claim of the task can have had."""
    return secrets.randbits(62)


def lock_timeout_ms(heartbeat_interval: float) -> int:
    """Bounded lock wait in milliseconds (PostgreSQL treats 0ms as infinite)."""
    return max(1, int(heartbeat_interval * 2000))


def lock_timeout_seconds(heartbeat_interval: float) -> int:
    """Bounded lock wait in whole seconds for MySQL `innodb_lock_wait_timeout`."""
    return max(1, math.ceil(heartbeat_interval * 2))


def alive_replicas_subquery(replica_model: Any) -> Any:
    """Subquery of replica IDs currently marked alive."""
    return select(replica_model.replica_id).where(replica_model.dead.is_(False))


def waiting_tasks_subquery(item_model: Any) -> Any:
    """Subquery of task IDs with pending or accepted work items."""
    return select(item_model.task_id).where(
        item_model.state.in_(
            (WorkItemState.PENDING.value, WorkItemState.ACCEPTED.value)
        )
    )


def task_waiting_subquery(item_model: Any, task_id: Any) -> Any:
    """Subquery of pending or accepted work item IDs for one task."""
    return select(item_model.id).where(
        and_(
            item_model.task_id == task_id,
            item_model.state.in_(
                (WorkItemState.PENDING.value, WorkItemState.ACCEPTED.value)
            ),
        )
    )
