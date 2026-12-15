import logging
import threading

from collections.abc import Callable
from datetime import datetime
from typing import Any, cast


try:
    from sqlalchemy import Table, and_, case, delete, func, or_, select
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
from a2a.server.context import ServerCallContext
from a2a.server.models import (
    _TIMELINE_COLUMNS,
    Base,
    TaskModel,
    _get_legacy_task_model,
    _log_missing_generation_warning,
    _log_missing_timeline_warning,
    _table_has_column,
    _table_has_columns,
    create_task_model,
)
from a2a.server.owner_resolver import OwnerResolver, resolve_user_scope
from a2a.server.tasks.task_manager import _clear_untracked
from a2a.server.tasks.task_store import TaskStore
from a2a.types import a2a_pb2
from a2a.types.a2a_pb2 import Task
from a2a.utils.constants import DEFAULT_LIST_TASKS_PAGE_SIZE
from a2a.utils.errors import InvalidParamsError
from a2a.utils.task import (
    ListTasksCursor,
    decode_list_tasks_cursor,
    decode_page_token,
    encode_list_tasks_cursor,
)


logger = logging.getLogger(__name__)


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


class DatabaseTaskStore(TaskStore):
    """SQLAlchemy-based implementation of TaskStore.

    Stores task objects in a database supported by SQLAlchemy.
    """

    engine: AsyncEngine
    async_session_maker: async_sessionmaker[AsyncSession]
    create_table: bool
    _initialized: bool
    task_model: type[TaskModel]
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
    ) -> None:
        """Initializes the DatabaseTaskStore.

        Args:
            engine: An existing SQLAlchemy AsyncEngine to be used by Task Store
            create_table: If true, create tasks table on initialization.
            table_name: Name of the database table. Defaults to 'tasks'.
            owner_resolver: Function to resolve the owner from the context.
            core_to_model_conversion: Optional function to convert a Task to a TaskModel.
            model_to_core_conversion: Optional function to convert a TaskModel to a Task.
                On a database whose tasks table has no `generation` column yet,
                the hook receives a row object without that column (its
                `.generation` attribute returns `None`). The same holds for
                `timeline`, `created_at` and `updated_at` on a tasks table
                that has not run migration 9d1e6b2f4a85.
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

        self.task_model = (  # ty:ignore[invalid-assignment]
            TaskModel
            if table_name == 'tasks'
            else create_task_model(table_name)
        )
        self._query_model: type[Any] = self.task_model
        self._has_generation_column = True
        self._tasks_has_generation_column: bool | None = None
        self._has_timeline_columns = True
        self._warn_missing_generation = True
        self._missing_generation_warned = False
        self._missing_timeline_warned = False
        self._warn_lock = threading.Lock()
        if core_to_model_conversion or model_to_core_conversion:
            logger.info(
                'DatabaseTaskStore with a custom model conversion does not '
                'record task timelines, task timestamps or artifact '
                'generation bounds; the conversion defines the stored format.'
            )

    @property
    def tracks_generations(self) -> bool:
        """Whether the backing tasks table has the `generation` column.

        Reliable once `initialize()` or any store operation (`get`, `save`,
        `list`, `delete`) has completed.
        """
        return self._has_generation_column

    @property
    def tracks_timeline(self) -> bool:
        """Whether the tasks table has the `timeline`, `created_at` and `updated_at` columns.

        False whenever `tracks_generations` is false, and when a
        `core_to_model_conversion` or `model_to_core_conversion` is set (the
        conversion defines the stored format). Reliable once `initialize()`
        or any store operation has completed.
        """
        return (
            self._has_generation_column
            and self._has_timeline_columns
            and self.core_to_model_conversion is None
            and self.model_to_core_conversion is None
        )

    def _disable_generation_tracking(self) -> None:
        table = class_mapper(self.task_model).local_table
        self._query_model = _get_legacy_task_model(
            self.task_model.__tablename__, schema=table.schema
        )
        self._has_generation_column = False
        self._has_timeline_columns = False

    def _disable_timeline_tracking(self) -> None:
        if self._has_generation_column:
            table = class_mapper(self.task_model).local_table
            self._query_model = _get_legacy_task_model(
                self.task_model.__tablename__,
                schema=table.schema,
                has_generation=True,
            )
        self._has_timeline_columns = False

    async def initialize(self) -> None:
        """Initialize the database and create the table if needed."""
        if self._initialized:
            return

        logger.debug('Initializing database schema...')
        mapper = class_mapper(self.task_model)
        table_name = self.task_model.__tablename__
        schema = mapper.local_table.schema
        if self.create_table:
            async with self.engine.begin() as conn:
                tables_to_create = [
                    table for table in mapper.tables if isinstance(table, Table)
                ]
                await conn.run_sync(
                    Base.metadata.create_all, tables=tables_to_create
                )
                has_generation, has_timeline = await self._detect_columns(
                    conn, table_name, schema
                )
        else:
            async with self.engine.connect() as conn:
                has_generation, has_timeline = await self._detect_columns(
                    conn, table_name, schema
                )
        if has_generation is None:
            return
        self._tasks_has_generation_column = has_generation
        if has_generation and not has_timeline:
            self._disable_timeline_tracking()
            should_warn = False
            with self._warn_lock:
                if not self._missing_timeline_warned:
                    self._missing_timeline_warned = True
                    should_warn = True
            if should_warn:
                _log_missing_timeline_warning(table_name, logger)
        if not has_generation:
            self._disable_generation_tracking()
            if self._warn_missing_generation:
                should_warn = False
                with self._warn_lock:
                    if not self._missing_generation_warned:
                        self._missing_generation_warned = True
                        should_warn = True
                if should_warn:
                    _log_missing_generation_warning([table_name], logger)
        self._initialized = True
        logger.debug('Database schema initialized.')

    @staticmethod
    async def _detect_columns(
        conn: Any, table_name: str, schema: str | None
    ) -> tuple[bool | None, bool]:
        """Returns whether the tasks table has `generation` and the timeline columns.

        A table without `generation` predates the timeline columns, so they
        are reported missing without a second check.
        """
        has_generation = await conn.run_sync(
            _table_has_column, table_name, 'generation', schema
        )
        if not has_generation:
            return has_generation, False
        has_timeline = await conn.run_sync(
            _table_has_columns, table_name, _TIMELINE_COLUMNS, schema
        )
        return has_generation, bool(has_timeline)

    async def _ensure_initialized(self) -> None:
        """Ensure the database connection is initialized."""
        if not self._initialized:
            await self.initialize()

    def _to_orm(self, task: Task, owner: str) -> TaskModel:
        """Maps a Proto Task to a SQLAlchemy TaskModel instance."""
        if self.core_to_model_conversion:
            task_for_conversion = task
            if not self.tracks_timeline:
                task_for_conversion = Task()
                task_for_conversion.CopyFrom(task)
                self._drop_untracked_fields(task_for_conversion)
            db_task = self.core_to_model_conversion(task_for_conversion, owner)
            if self._query_model is not self.task_model and not isinstance(
                db_task, self._query_model
            ):
                legacy_kwargs: dict[str, Any] = {}
                for attr in class_mapper(self._query_model).column_attrs:
                    value = getattr(db_task, attr.key)
                    if value is None and attr.columns[0].default is not None:
                        continue
                    legacy_kwargs[attr.key] = value
                return self._query_model(**legacy_kwargs)
            return db_task

        kwargs: dict[str, Any] = {
            'id': task.id,
            'context_id': task.context_id,
            'kind': 'task',  # Default kind for tasks
            'owner': owner,
            'last_updated': (
                task.status.timestamp.ToDatetime()
                if task.status.HasField('timestamp')
                else None
            ),
            'status': MessageToDict(task.status),
            'artifacts': [
                self._artifact_to_dict(artifact) for artifact in task.artifacts
            ],
            'history': [MessageToDict(history) for history in task.history],
            'task_metadata': (
                MessageToDict(task.metadata) if task.metadata.fields else None
            ),
            'protocol_version': '1.0',
        }
        if self._has_generation_column:
            kwargs['generation'] = task.generation
        if self.tracks_timeline:
            kwargs['timeline'] = [
                MessageToDict(entry) for entry in task.timeline
            ]
            kwargs['created_at'] = (
                task.created_at.ToDatetime()
                if task.HasField('created_at')
                else None
            )
            kwargs['updated_at'] = (
                task.updated_at.ToDatetime()
                if task.HasField('updated_at')
                else None
            )
        return self._query_model(**kwargs)

    def _artifact_to_dict(self, artifact: a2a_pb2.Artifact) -> dict[str, Any]:
        """Serializes an artifact.

        Without timeline tracking the artifact's generation bounds,
        `updated_at` and `role` are left out, so older releases can read the
        JSON.
        """
        if self.tracks_timeline:
            return MessageToDict(artifact)
        untracked = a2a_pb2.Artifact()
        untracked.CopyFrom(artifact)
        untracked.ClearField('start_generation')
        untracked.ClearField('end_generation')
        untracked.ClearField('updated_at')
        untracked.ClearField('role')
        return MessageToDict(untracked)

    def _drop_untracked_fields(self, task: Task) -> None:
        """Clears the fields this store does not track."""
        _clear_untracked(
            task,
            tracks_generations=self._has_generation_column,
            tracks_timeline=self.tracks_timeline,
        )

    @staticmethod
    def _read_timeline_columns(task: Task, task_model: TaskModel) -> None:
        """Copies the `timeline`, `created_at` and `updated_at` columns to `task`."""
        if task_model.timeline:
            for entry_dict in task_model.timeline:
                ParseDict(
                    cast('dict[str, Any]', entry_dict), task.timeline.add()
                )
        if task_model.created_at:
            task.created_at.FromDatetime(task_model.created_at)
        if task_model.updated_at:
            task.updated_at.FromDatetime(task_model.updated_at)

    def _from_orm(self, task_model: TaskModel) -> Task:
        """Maps a SQLAlchemy TaskModel to a Proto Task instance."""
        if self.model_to_core_conversion:
            task = self.model_to_core_conversion(task_model)
            self._drop_untracked_fields(task)
            return task

        generation = (
            (task_model.generation or 0) if self._has_generation_column else 0
        )
        if task_model.protocol_version == '1.0':
            task = Task(
                id=task_model.id,
                context_id=task_model.context_id,
                generation=generation,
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
            if self.tracks_timeline:
                self._read_timeline_columns(task, task_model)
            self._drop_untracked_fields(task)
            return task

        # Legacy conversion
        task = compat_task_model_to_core(task_model)
        task.generation = generation
        self._drop_untracked_fields(task)
        return task

    async def save(self, task: Task, context: ServerCallContext) -> None:
        """Saves or updates a task in the database for the resolved owner."""
        await self._ensure_initialized()
        owner = self.owner_resolver(context)
        db_task = self._to_orm(task, owner)
        async with self.async_session_maker.begin() as session:
            await session.merge(db_task)
            logger.debug(
                'Task %s for owner %s saved/updated successfully.',
                task.id,
                owner,
            )

    async def get(
        self, task_id: str, context: ServerCallContext
    ) -> Task | None:
        """Retrieves a task from the database by ID, for the given owner."""
        await self._ensure_initialized()
        owner = self.owner_resolver(context)
        model = self._query_model
        async with self.async_session_maker() as session:
            stmt = select(model).where(
                and_(
                    model.id == task_id,
                    model.owner == owner,
                )
            )
            result = await session.execute(stmt)
            task_model = result.scalar_one_or_none()
            if task_model:
                task = self._from_orm(task_model)
                logger.debug(
                    'Task %s retrieved successfully for owner %s.',
                    task_id,
                    owner,
                )
                return task

            logger.debug(
                'Task %s not found in store for owner %s.', task_id, owner
            )
            return None

    async def list(
        self,
        params: a2a_pb2.ListTasksRequest,
        context: ServerCallContext,
    ) -> a2a_pb2.ListTasksResponse:
        """Retrieves tasks from the database based on provided parameters, for the given owner."""
        await self._ensure_initialized()
        owner = self.owner_resolver(context)
        logger.debug('Listing tasks for owner %s with params %s', owner, params)
        model = self._query_model

        async with self.async_session_maker() as session:
            timestamp_col = model.last_updated
            base_stmt = select(model).where(model.owner == owner)

            # Add filters
            if params.context_id:
                base_stmt = base_stmt.where(
                    model.context_id == params.context_id
                )
            if params.status:
                base_stmt = base_stmt.where(
                    model.status['state']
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
                model.id.desc(),
            )

            # Get paginated results. The page token carries the position of the
            # last task returned, so it stays valid if that task is updated or
            # deleted. A task updated mid-listing can move above the cursor and
            # be skipped.
            if params.page_token:
                cursor = decode_list_tasks_cursor(params.page_token)
                if cursor is None:
                    stmt = stmt.where(
                        await self._legacy_page_clause(
                            session, owner, params.page_token
                        )
                    )
                else:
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
        model = self._query_model
        timestamp_col = model.last_updated
        if cursor.timestamp_ns is None:
            return and_(timestamp_col.is_(None), model.id < cursor.task_id)
        try:
            cursor_timestamp = _ns_to_datetime(cursor.timestamp_ns)
        except (OverflowError, ValueError) as e:
            raise InvalidParamsError('Invalid page token') from e
        return or_(
            timestamp_col < cursor_timestamp,
            and_(
                timestamp_col == cursor_timestamp,
                model.id < cursor.task_id,
            ),
            timestamp_col.is_(None),
        )

    async def _legacy_page_clause(
        self, session: AsyncSession, owner: str, page_token: str
    ) -> Any:
        """Resolves a legacy page token, which names the first task of the page."""
        model = self._query_model
        timestamp_col = model.last_updated
        start_task_id = decode_page_token(page_token)
        start_task = (
            await session.execute(
                select(model).where(
                    and_(
                        model.id == start_task_id,
                        model.owner == owner,
                    )
                )
            )
        ).scalar_one_or_none()
        if not start_task:
            raise InvalidParamsError(f'Invalid page token: {page_token}')

        start_task_timestamp = start_task.last_updated
        if start_task_timestamp:
            return or_(
                and_(
                    timestamp_col == start_task_timestamp,
                    model.id <= start_task_id,
                ),
                timestamp_col < start_task_timestamp,
                timestamp_col.is_(None),
            )
        return and_(
            timestamp_col.is_(None),
            model.id <= start_task_id,
        )

    async def delete(self, task_id: str, context: ServerCallContext) -> None:
        """Deletes a task from the database by ID, for the given owner."""
        await self._ensure_initialized()
        owner = self.owner_resolver(context)
        model = self._query_model

        async with self.async_session_maker.begin() as session:
            stmt = delete(model).where(
                and_(
                    model.id == task_id,
                    model.owner == owner,
                )
            )
            result = await session.execute(stmt)
            # Commit is automatic when using session.begin()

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
