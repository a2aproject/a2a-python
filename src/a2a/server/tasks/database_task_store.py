from __future__ import annotations

import asyncio
import logging

from typing import TYPE_CHECKING, Any, cast


try:
    from sqlalchemy import (
        Table,
        and_,
        case,
        delete,
        func,
        insert,
        or_,
        select,
        update,
    )
    from sqlalchemy.exc import DBAPIError, IntegrityError, OperationalError
    from sqlalchemy.ext.asyncio import (
        AsyncEngine,
        AsyncSession,
        async_sessionmaker,
    )
    from sqlalchemy.orm import class_mapper
except ImportError as e:
    raise ImportError(
        'DatabaseTaskStore requires SQLAlchemy and a database driver. '
        'Install with one of: '
        "'pip install a2a-sdk[postgresql]', "
        "'pip install a2a-sdk[mysql]', "
        "'pip install a2a-sdk[sqlite]', "
        "or 'pip install a2a-sdk[sql]'"
    ) from e
from google.protobuf.json_format import MessageToDict, ParseDict
from google.protobuf.timestamp_pb2 import Timestamp

from a2a.compat.v0_3.conversions import to_compat_task_status
from a2a.compat.v0_3.model_conversions import (
    compat_task_model_to_core,
)
from a2a.server.models import (
    Base,
    TaskEventModel,
    TaskModel,
    TaskVersionModel,
    create_task_event_model,
    create_task_model,
    create_task_version_model,
)
from a2a.server.owner_resolver import OwnerResolver, resolve_user_scope
from a2a.server.tasks.task_store import (
    ConcurrentTaskModificationError,
    StoredTask,
    TaskStore,
)
from a2a.server.tasks.version import TaskVersion
from a2a.types import a2a_pb2
from a2a.types.a2a_pb2 import Task
from a2a.utils.constants import (
    DEFAULT_LIST_TASKS_PAGE_SIZE,
    TERMINAL_TASK_STATES,
)
from a2a.utils.errors import InvalidParamsError
from a2a.utils.proto_utils import to_stream_response
from a2a.utils.task import (
    ListTasksCursor,
    decode_list_tasks_cursor,
    encode_list_tasks_cursor,
)


if TYPE_CHECKING:
    from collections.abc import Callable
    from datetime import datetime

    from a2a.server.context import ServerCallContext
    from a2a.server.events.event_queue import TaskEvent


logger = logging.getLogger(__name__)

# DB contention retry
_MAX_ATTEMPTS = 5
_RETRY_DELAY_S = 0.02
# Postgres deadlock and serialization failure. asyncpg reports these as a
# generic DBAPIError rather than OperationalError.
_TRANSIENT_ERROR_CODES = frozenset({'40P01', '40001'})


def _is_transient(error: DBAPIError) -> bool:
    """Whether `error` is DB contention that is safe to retry."""
    return (
        isinstance(error, OperationalError)
        or getattr(error.orig, 'sqlstate', None) in _TRANSIENT_ERROR_CODES
    )


def _datetime_to_ns(value: datetime) -> int:
    """Nanoseconds since the epoch for a stored (naive UTC) `last_updated`."""
    timestamp = Timestamp()
    timestamp.FromDatetime(value)
    return timestamp.ToNanoseconds()


def _ns_to_datetime(timestamp_ns: int) -> datetime:
    """Inverse of `_datetime_to_ns`, as a naive UTC datetime."""
    timestamp = Timestamp()
    timestamp.FromNanoseconds(timestamp_ns)
    return timestamp.ToDatetime()


def _as_int(version: TaskVersion) -> int:
    """Extracts the integer value of a version, or raises if not an int."""
    value = version._value  # noqa: SLF001
    if not isinstance(value, int):
        raise TypeError(
            'DatabaseTaskStore requires integer versions, got '
            f'{type(value).__name__}'
        )
    return value


class DatabaseTaskStore(TaskStore):
    """Versioned SQLAlchemy-based implementation of `TaskStore`.

    Persists tasks in ``tasks`` with optimistic concurrency control via the
    ``task_versions`` side table, and optionally records stream events in
    ``task_events`` (controlled by ``record_events``, defaulting to ``True``).
    """

    engine: AsyncEngine
    async_session_maker: async_sessionmaker[AsyncSession]
    create_table: bool
    _initialized: bool
    task_model: type[TaskModel]
    _version_model: type[TaskVersionModel]
    _event_model: type[TaskEventModel]
    owner_resolver: OwnerResolver
    core_to_model_conversion: Callable[[Task, str], TaskModel] | None = None
    model_to_core_conversion: Callable[[TaskModel], Task] | None = None

    def __init__(  # noqa: PLR0913
        self,
        engine: AsyncEngine,
        create_table: bool = True,
        table_name: str = 'tasks',
        owner_resolver: OwnerResolver = resolve_user_scope,
        core_to_model_conversion: Callable[[Task, str], TaskModel]
        | None = None,
        model_to_core_conversion: Callable[[TaskModel], Task] | None = None,
        event_table_name: str = 'task_events',
        version_table_name: str = 'task_versions',
        record_events: bool = True,
        max_attempts: int = _MAX_ATTEMPTS,
        retry_delay_s: float = _RETRY_DELAY_S,
    ) -> None:
        """Initializes the DatabaseTaskStore.

        Args:
            engine: An existing SQLAlchemy AsyncEngine to be used by Task Store.
            create_table: If true, create task/version/event tables on
                initialization. Set to False when managing schema with Alembic
                (requires migration ``b5e3d1c8a2f7`` or later).
            table_name: Name of the tasks table. Defaults to ``'tasks'``.
            owner_resolver: Function to resolve the owner from the context.
            core_to_model_conversion: Optional function to convert a Task to a
                TaskModel.
            model_to_core_conversion: Optional function to convert a TaskModel
                to a Task.
            event_table_name: Name of the task events table. Defaults to
                ``'task_events'``.
            version_table_name: Name of the task versions table. Defaults to
                ``'task_versions'``.
            record_events: Whether to append saved events to the event table
                (required for ``DatabaseTaskEventStream``). Single-replica
                deployments that do not use an event stream can pass ``False``
                to avoid writing ``task_events`` rows.
            max_attempts: Maximum attempts on transient DB contention.
            retry_delay_s: Linear backoff base in seconds between retries.
        """
        logger.debug(
            'Initializing DatabaseTaskStore with existing engine, table: %s',
            table_name,
        )
        self.engine = engine
        self.async_session_maker = async_sessionmaker(
            self.engine, expire_on_commit=False
        )
        self.create_table = create_table
        self._initialized = False
        self.owner_resolver = owner_resolver
        self.core_to_model_conversion = core_to_model_conversion
        self.model_to_core_conversion = model_to_core_conversion
        self._record_events = record_events
        self._max_attempts = max_attempts
        self._retry_delay_s = retry_delay_s

        self.task_model = (  # ty:ignore[invalid-assignment]
            TaskModel
            if table_name == 'tasks'
            else create_task_model(table_name)
        )
        self._version_model = (  # ty:ignore[invalid-assignment]
            TaskVersionModel
            if version_table_name == 'task_versions'
            else create_task_version_model(version_table_name)
        )
        self._event_model = (  # ty:ignore[invalid-assignment]
            TaskEventModel
            if event_table_name == 'task_events'
            else create_task_event_model(event_table_name)
        )

    async def initialize(self) -> None:
        """Initializes the database schema (task, version, and event tables)."""
        if self._initialized:
            return

        logger.debug('Initializing database schema...')
        if self.create_table:
            models: tuple[type[Any], ...] = (
                (self.task_model, self._version_model, self._event_model)
                if self._record_events
                else (self.task_model, self._version_model)
            )
            async with self.engine.begin() as conn:
                tables_to_create = [
                    table
                    for model in models
                    for table in class_mapper(model).tables
                    if isinstance(table, Table)
                ]
                await conn.run_sync(
                    Base.metadata.create_all, tables=tables_to_create
                )
        self._initialized = True
        logger.debug('Database schema initialized.')

    async def _ensure_initialized(self) -> None:
        """Ensure the database connection is initialized."""
        if not self._initialized:
            await self.initialize()

    def _to_orm(self, task: Task, owner: str) -> TaskModel:
        """Maps a Proto Task to a SQLAlchemy TaskModel instance."""
        if self.core_to_model_conversion:
            return self.core_to_model_conversion(task, owner)

        return self.task_model(
            id=task.id,
            context_id=task.context_id,
            kind='task',  # Default kind for tasks
            owner=owner,
            last_updated=(
                task.status.timestamp.ToDatetime()
                if task.status.HasField('timestamp')
                else None
            ),
            status=MessageToDict(task.status),
            artifacts=[MessageToDict(artifact) for artifact in task.artifacts],
            history=[MessageToDict(history) for history in task.history],
            task_metadata=(
                MessageToDict(task.metadata) if task.metadata.fields else None
            ),
            protocol_version='1.0',
            generation=task.generation,
            timeline=[MessageToDict(entry) for entry in task.timeline],
            created_at=(
                task.created_at.ToDatetime()
                if task.HasField('created_at')
                else None
            ),
            updated_at=(
                task.updated_at.ToDatetime()
                if task.HasField('updated_at')
                else None
            ),
        )

    def _from_orm(self, task_model: TaskModel) -> Task:
        """Maps a SQLAlchemy TaskModel to a Proto Task instance."""
        if self.model_to_core_conversion:
            return self.model_to_core_conversion(task_model)

        if task_model.protocol_version == '1.0':
            task = Task(
                id=task_model.id,
                context_id=task_model.context_id,
                generation=task_model.generation or 0,
            )
            # These JSON columns are annotated with proto types but hold plain
            # dicts at rest; ParseDict wants the dict view.
            if task_model.status:
                ParseDict(
                    cast('dict[str, Any]', task_model.status), task.status
                )
            if task_model.artifacts:
                for art_dict in task_model.artifacts:
                    art = task.artifacts.add()
                    ParseDict(cast('dict[str, Any]', art_dict), art)
            if task_model.history:
                for msg_dict in task_model.history:
                    msg = task.history.add()
                    ParseDict(cast('dict[str, Any]', msg_dict), msg)
            if task_model.task_metadata:
                task.metadata.update(task_model.task_metadata)
            if task_model.timeline:
                for entry_dict in task_model.timeline:
                    ParseDict(
                        cast('dict[str, Any]', entry_dict), task.timeline.add()
                    )
            if task_model.created_at:
                task.created_at.FromDatetime(task_model.created_at)
            if task_model.updated_at:
                task.updated_at.FromDatetime(task_model.updated_at)
            return task

        # Legacy conversion
        task = compat_task_model_to_core(task_model)
        task.generation = task_model.generation or 0
        return task

    async def save(
        self,
        task: Task,
        *,
        event: TaskEvent | None = None,
        prev: Task | None = None,
        prev_version: TaskVersion,
        context: ServerCallContext,
    ) -> TaskVersion:
        """Persists `task` with optimistic concurrency control.

        The version lives in ``task_versions``, not on the tasks row, and
        counts writes to the task: the first write sets 1 and every later
        write adds 1. When `event` is provided and `record_events` is True,
        it is appended to ``task_events`` in the same transaction, with the
        task's generation, for cross-replica replay.
        """
        del prev
        await self._ensure_initialized()
        owner = self.owner_resolver(context)
        attempts = 0
        while True:
            attempts += 1
            try:
                return await self._save_once(
                    task, event=event, prev_version=prev_version, owner=owner
                )
            except DBAPIError as e:
                if not _is_transient(e) or attempts >= self._max_attempts:
                    raise
                await asyncio.sleep(self._retry_delay_s * attempts)

    async def _save_once(
        self,
        task: Task,
        *,
        event: TaskEvent | None,
        prev_version: TaskVersion,
        owner: str,
    ) -> TaskVersion:
        model = self._to_orm(task, owner)

        # The task_versions row is written before the tasks row, so
        # concurrent writers cannot deadlock.
        async with self.async_session_maker.begin() as session:
            if prev_version.is_missing:
                new_version = 1
                await self._insert_version(session, task.id, owner, new_version)
                # Guard legacy rows that lack a task_versions entry.
                current = await self._current_task(session, task.id, owner)
                if (
                    current is not None
                    and current.status.state in TERMINAL_TASK_STATES
                ):
                    raise ConcurrentTaskModificationError(task.id)
            else:
                new_version = _as_int(prev_version) + 1
                result = await session.execute(
                    update(self._version_model)
                    .where(
                        and_(
                            self._version_model.task_id == task.id,
                            self._version_model.owner == owner,
                            self._version_model.version
                            == _as_int(prev_version),
                        )
                    )
                    .values(version=new_version)
                )
                if result.rowcount == 0:  # ty:ignore[unresolved-attribute]
                    raise ConcurrentTaskModificationError(task.id)
                # A terminal state is final. A writer holding the latest
                # version can still be stale: it reloaded after losing a race
                # to another writer while its executor kept producing events.
                current = await self._current_task(session, task.id, owner)
                if (
                    current is not None
                    and current.status.state in TERMINAL_TASK_STATES
                ):
                    raise ConcurrentTaskModificationError(task.id)

            await session.merge(model)

            if event is not None and self._record_events:
                await session.execute(
                    insert(self._event_model).values(
                        task_id=task.id,
                        owner=owner,
                        task_version=new_version,
                        generation=task.generation,
                        event_data=to_stream_response(
                            event
                        ).SerializeToString(),
                    )
                )

        return TaskVersion(new_version)

    async def update(
        self,
        task_id: str,
        change: Callable[[Task], TaskEvent | None],
        *,
        context: ServerCallContext,
    ) -> StoredTask | None:
        """Applies `change` to the current task in one locked transaction.

        The version row is locked before the task is read, so writers that
        compare-and-swap on it wait and `change` applies on the first
        attempt.
        """
        await self._ensure_initialized()
        owner = self.owner_resolver(context)
        attempts = 0
        while True:
            attempts += 1
            try:
                return await self._update_once(task_id, change, owner)
            except ConcurrentTaskModificationError:
                # Only a version row created concurrently gets here.
                if attempts >= self._max_attempts:
                    raise
            except DBAPIError as e:
                if not _is_transient(e) or attempts >= self._max_attempts:
                    raise
                await asyncio.sleep(self._retry_delay_s * attempts)

    async def _update_once(
        self,
        task_id: str,
        change: Callable[[Task], TaskEvent | None],
        owner: str,
    ) -> StoredTask | None:
        async with self.async_session_maker.begin() as session:
            stored_version = await self._lock_version(session, task_id, owner)
            row = (
                await session.execute(
                    select(self.task_model).where(
                        and_(
                            self.task_model.id == task_id,
                            self.task_model.owner == owner,
                        )
                    )
                )
            ).scalar_one_or_none()
            if row is None:
                return None
            task = self._from_orm(row)
            event = change(task)
            version = (
                TaskVersion(stored_version)
                if stored_version is not None
                else TaskVersion.MISSING
            )
            if event is None:
                return StoredTask(task, version)
            new_version = (stored_version or 0) + 1
            if stored_version is None:
                await self._insert_version(session, task_id, owner, new_version)
            else:
                result = await session.execute(
                    update(self._version_model)
                    .where(
                        and_(
                            self._version_model.task_id == task_id,
                            self._version_model.owner == owner,
                            self._version_model.version == stored_version,
                        )
                    )
                    .values(version=new_version)
                )
                if result.rowcount == 0:  # ty:ignore[unresolved-attribute]
                    raise ConcurrentTaskModificationError(task_id)
            await session.merge(self._to_orm(task, owner))
            if self._record_events:
                await session.execute(
                    insert(self._event_model).values(
                        task_id=task_id,
                        owner=owner,
                        task_version=new_version,
                        generation=task.generation,
                        event_data=to_stream_response(
                            event
                        ).SerializeToString(),
                    )
                )
        return StoredTask(task, TaskVersion(new_version))

    async def _lock_version(
        self, session: AsyncSession, task_id: str, owner: str
    ) -> int | None:
        """Locks the task's version row and returns its version.

        A no-op update rather than SELECT ... FOR UPDATE: it takes the same
        row lock on PostgreSQL and MySQL, and on SQLite, which has no row
        locks, it takes the database write lock up front.
        """
        where = and_(
            self._version_model.task_id == task_id,
            self._version_model.owner == owner,
        )
        await session.execute(
            update(self._version_model)
            .where(where)
            .values(version=self._version_model.version)
        )
        return (
            await session.execute(
                select(self._version_model.version).where(where)
            )
        ).scalar_one_or_none()

    async def get(
        self, task_id: str, context: ServerCallContext
    ) -> StoredTask | None:
        """Returns the task with its stored version, or None if absent.

        Retries transient contention (e.g. a lock held while another writer
        commits) rather than failing the read.
        """
        await self._ensure_initialized()
        owner = self.owner_resolver(context)
        attempts = 0
        while True:
            attempts += 1
            try:
                return await self._get_once(task_id, owner)
            except DBAPIError as e:
                if not _is_transient(e) or attempts >= self._max_attempts:
                    raise
                await asyncio.sleep(self._retry_delay_s * attempts)

    async def _get_once(self, task_id: str, owner: str) -> StoredTask | None:
        task_model = self.task_model
        version_model = self._version_model
        async with self.async_session_maker() as session:
            stmt = (
                select(task_model, version_model.version)
                .outerjoin(
                    version_model,
                    and_(
                        version_model.task_id == task_model.id,
                        version_model.owner == task_model.owner,
                    ),
                )
                .where(
                    and_(
                        task_model.id == task_id,
                        task_model.owner == owner,
                    )
                )
            )
            result = (await session.execute(stmt)).one_or_none()
            if result is None:
                return None
            row, version_value = result
            task = self._from_orm(row)
            version = (
                TaskVersion(version_value)
                if version_value is not None
                else TaskVersion.MISSING
            )
            return StoredTask(task, version)

    async def _current_task(
        self, session: AsyncSession, task_id: str, owner: str
    ) -> Task | None:
        task_model = self.task_model
        row = (
            await session.execute(
                select(task_model).where(
                    and_(
                        task_model.id == task_id,
                        task_model.owner == owner,
                    )
                )
            )
        ).scalar_one_or_none()
        return self._from_orm(row) if row is not None else None

    async def _insert_version(
        self, session: AsyncSession, task_id: str, owner: str, version: int
    ) -> None:
        # The insert is what makes one of two concurrent first writers lose.
        try:
            await session.execute(
                insert(self._version_model).values(
                    task_id=task_id, owner=owner, version=version
                )
            )
        except IntegrityError as e:
            raise ConcurrentTaskModificationError(task_id) from e

    async def list(
        self,
        params: a2a_pb2.ListTasksRequest,
        context: ServerCallContext,
    ) -> a2a_pb2.ListTasksResponse:
        """Retrieves tasks from the database based on provided parameters, for the given owner."""
        cursor: ListTasksCursor | None = None
        if params.page_token:
            cursor = decode_list_tasks_cursor(params.page_token)
            if cursor is None:
                raise InvalidParamsError(message='Invalid page token')

        await self._ensure_initialized()
        owner = self.owner_resolver(context)
        logger.debug('Listing tasks for owner %s with params %s', owner, params)

        async with self.async_session_maker() as session:
            timestamp_col = self.task_model.last_updated
            base_stmt = select(self.task_model).where(
                self.task_model.owner == owner
            )

            # Add filters
            if params.context_id:
                base_stmt = base_stmt.where(
                    self.task_model.context_id == params.context_id
                )
            if params.status:
                base_stmt = base_stmt.where(
                    self.task_model.status['state']
                    .as_string()
                    .in_(
                        [
                            a2a_pb2.TaskState.Name(params.status),
                            to_compat_task_status(
                                a2a_pb2.TaskStatus(state=params.status)
                            ).state.value,
                        ]
                    )
                )
            if params.HasField('status_timestamp_after'):
                last_updated_after = params.status_timestamp_after.ToDatetime()
                base_stmt = base_stmt.where(timestamp_col >= last_updated_after)

            # Get total count
            count_stmt = select(func.count()).select_from(base_stmt.alias())
            total_count = (await session.execute(count_stmt)).scalar_one()

            # Sort NULL timestamps last without binding a sentinel value, which
            # may fall outside a database's supported datetime range.
            stmt = base_stmt.order_by(
                case((timestamp_col.is_(None), 1), else_=0).asc(),
                timestamp_col.desc(),
                self.task_model.id.desc(),
            )

            if cursor is not None:
                stmt = stmt.where(self._after_cursor(cursor))

            page_size = params.page_size or DEFAULT_LIST_TASKS_PAGE_SIZE
            stmt = stmt.limit(page_size + 1)  # Add 1 for next page token

            result = await session.execute(stmt)
            tasks_models = result.scalars().all()
            page_models = tasks_models[:page_size]

            next_page_token = (
                encode_list_tasks_cursor(self._cursor_for(page_models[-1]))
                if len(tasks_models) == page_size + 1
                else None
            )

            return a2a_pb2.ListTasksResponse(
                tasks=[
                    self._from_orm(task_model) for task_model in page_models
                ],
                total_size=total_count,
                next_page_token=next_page_token,
                page_size=page_size,
            )

    @staticmethod
    def _cursor_for(task_model: TaskModel) -> ListTasksCursor:
        # From the stored column, not the proto, so the cursor compares equal
        # at the database's own timestamp precision.
        last_updated = task_model.last_updated
        return ListTasksCursor(
            timestamp_ns=_datetime_to_ns(last_updated)
            if last_updated is not None
            else None,
            task_id=task_model.id,
        )

    def _after_cursor(self, cursor: ListTasksCursor) -> Any:
        """Rows strictly after `cursor` in the `ListTasks` sort order."""
        timestamp_col = self.task_model.last_updated
        if cursor.timestamp_ns is None:
            return and_(
                timestamp_col.is_(None), self.task_model.id < cursor.task_id
            )
        try:
            cursor_timestamp = _ns_to_datetime(cursor.timestamp_ns)
        except (OverflowError, ValueError) as e:
            raise InvalidParamsError('Invalid page token') from e
        return or_(
            timestamp_col < cursor_timestamp,
            and_(
                timestamp_col == cursor_timestamp,
                self.task_model.id < cursor.task_id,
            ),
            timestamp_col.is_(None),
        )

    async def delete(self, task_id: str, context: ServerCallContext) -> None:
        """Deletes a task, its version row, and recorded events in one transaction."""
        await self._ensure_initialized()
        owner = self.owner_resolver(context)
        attempts = 0
        while True:
            attempts += 1
            try:
                return await self._delete_once(task_id, owner)
            except DBAPIError as e:
                if not _is_transient(e) or attempts >= self._max_attempts:
                    raise
                await asyncio.sleep(self._retry_delay_s * attempts)

    async def _delete_once(self, task_id: str, owner: str) -> None:
        # Lock task_versions before tasks to match _save_once's lock order and
        # prevent deadlocks or resurrection races between concurrent save/delete.
        async with self.async_session_maker.begin() as session:
            await session.execute(
                delete(self._version_model).where(
                    and_(
                        self._version_model.task_id == task_id,
                        self._version_model.owner == owner,
                    )
                )
            )
            if self._record_events:
                await session.execute(
                    delete(self._event_model).where(
                        and_(
                            self._event_model.task_id == task_id,
                            self._event_model.owner == owner,
                        )
                    )
                )
            result = await session.execute(
                delete(self.task_model).where(
                    and_(
                        self.task_model.id == task_id,
                        self.task_model.owner == owner,
                    )
                )
            )
            if result.rowcount > 0:  # ty:ignore[unresolved-attribute]
                logger.info(
                    'Task %s deleted successfully for owner %s.', task_id, owner
                )
            else:
                logger.warning(
                    'Attempted to delete nonexistent task with id: %s and owner %s',
                    task_id,
                    owner,
                )
