import logging
import threading

from collections.abc import Sequence
from datetime import datetime
from typing import TYPE_CHECKING, Any


if TYPE_CHECKING:
    from typing_extensions import override
else:

    def override(func):  # noqa: ANN001, ANN201
        """Override decorator."""
        return func


from a2a.types.a2a_pb2 import Artifact, Message, TaskStatus, TimelineEntry


try:
    from sqlalchemy import (
        JSON,
        BigInteger,
        Boolean,
        DateTime,
        Index,
        Integer,
        LargeBinary,
        String,
        inspect,
    )
    from sqlalchemy.dialects import mysql
    from sqlalchemy.engine import Connection
    from sqlalchemy.orm import (
        DeclarativeBase,
        Mapped,
        declared_attr,
        mapped_column,
    )
except ImportError as e:
    raise ImportError(
        'Database models require SQLAlchemy. '
        'Install with one of: '
        "'pip install a2a-sdk[postgresql]', "
        "'pip install a2a-sdk[mysql]', "
        "'pip install a2a-sdk[sqlite]', "
        "or 'pip install a2a-sdk[sql]'"
    ) from e


# Base class for all database models
class Base(DeclarativeBase):
    """Base class for declarative models in A2A SDK."""


# TaskMixin that can be used with any table name
class TaskMixin:
    """Mixin providing standard task columns with proper type handling."""

    id: Mapped[str] = mapped_column(String(36), primary_key=True, index=True)
    context_id: Mapped[str] = mapped_column(String(36), nullable=False)
    kind: Mapped[str] = mapped_column(
        String(16), nullable=False, default='task'
    )
    owner: Mapped[str] = mapped_column(String(255), nullable=True)
    last_updated: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True
    )
    status: Mapped[TaskStatus] = mapped_column(JSON, nullable=False)
    artifacts: Mapped[list[Artifact] | None] = mapped_column(
        JSON, nullable=True
    )
    history: Mapped[list[Message] | None] = mapped_column(JSON, nullable=True)
    protocol_version: Mapped[str | None] = mapped_column(
        String(16), nullable=True
    )
    generation: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    timeline: Mapped[list[TimelineEntry] | None] = mapped_column(
        JSON, nullable=True
    )
    created_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    # Using declared_attr to avoid conflict with Pydantic's metadata
    @declared_attr
    @classmethod
    def task_metadata(cls) -> Mapped[dict[str, Any] | None]:
        """Define the 'metadata' column, avoiding name conflicts with Pydantic."""
        return mapped_column(JSON, nullable=True, name='metadata')

    @override
    def __repr__(self) -> str:
        """Return a string representation of the task."""
        return (
            f'<{self.__class__.__name__}(id="{self.id}", '
            f'context_id="{self.context_id}", status="{self.status}")>'
        )

    @declared_attr.directive
    @classmethod
    def __table_args__(cls) -> tuple[Any, ...]:
        """Define a composite index (owner, last_updated) for each table that uses the mixin."""
        tablename = getattr(cls, '__tablename__', 'tasks')
        return (
            Index(
                f'idx_{tablename}_owner_last_updated', 'owner', 'last_updated'
            ),
        )


def create_task_model(
    table_name: str = 'tasks', base: type[DeclarativeBase] = Base
) -> type:
    """Create a TaskModel class with a configurable table name.

    Args:
        table_name: Name of the database table. Defaults to 'tasks'.
        base: Base declarative class to use. Defaults to the SDK's Base class.

    Returns:
        TaskModel class with the specified table name.

    Example:
        .. code-block:: python

            # Create a task model with default table name
            TaskModel = create_task_model()

            # Create a task model with custom table name
            CustomTaskModel = create_task_model('my_tasks')

            # Use with a custom base
            from myapp.database import Base as MyBase

            TaskModel = create_task_model('tasks', MyBase)
    """

    class TaskModel(TaskMixin, base):  # type: ignore
        __tablename__ = table_name

        @override
        def __repr__(self) -> str:
            """Return a string representation of the task."""
            return (
                f'<TaskModel[{table_name}](id="{self.id}", '
                f'context_id="{self.context_id}", status="{self.status}")>'
            )

    # Set a dynamic name for better debugging
    TaskModel.__name__ = f'TaskModel_{table_name}'
    TaskModel.__qualname__ = f'TaskModel_{table_name}'

    return TaskModel


# Default TaskModel for backward compatibility
class TaskModel(TaskMixin, Base):
    """Default task model with standard table name."""

    __tablename__ = 'tasks'


# PushNotificationConfigMixin that can be used with any table name
class PushNotificationConfigMixin:
    """Mixin providing standard push notification config columns."""

    task_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    config_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    config_data: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    owner: Mapped[str] = mapped_column(String(255), nullable=True, index=True)
    protocol_version: Mapped[str | None] = mapped_column(
        String(16), nullable=True
    )

    @override
    def __repr__(self) -> str:
        """Return a string representation of the push notification config."""
        return (
            f'<{self.__class__.__name__}(task_id="{self.task_id}", '
            f'config_id="{self.config_id}")>'
        )


def create_push_notification_config_model(
    table_name: str = 'push_notification_configs',
    base: type[DeclarativeBase] = Base,
) -> type:
    """Create a PushNotificationConfigModel class with a configurable table name."""

    class PushNotificationConfigModel(PushNotificationConfigMixin, base):  # type: ignore
        __tablename__ = table_name

        @override
        def __repr__(self) -> str:
            """Return a string representation of the push notification config."""
            return (
                f'<PushNotificationConfigModel[{table_name}]('
                f'task_id="{self.task_id}", config_id="{self.config_id}")>'
            )

    PushNotificationConfigModel.__name__ = (
        f'PushNotificationConfigModel_{table_name}'
    )
    PushNotificationConfigModel.__qualname__ = (
        f'PushNotificationConfigModel_{table_name}'
    )

    return PushNotificationConfigModel


# Default PushNotificationConfigModel for backward compatibility
class PushNotificationConfigModel(PushNotificationConfigMixin, Base):
    """Default push notification config model with standard table name."""

    __tablename__ = 'push_notification_configs'


# TaskEventMixin: append-only log of task events for the clustered event stream.
class TaskEventMixin:
    """Mixin providing columns for an append-only task-event log.

    Written transactionally with the task row by the clustered
    `VersionedTaskStore` and read by `DatabaseTaskEventStream`. Only used by
    `a2a.server.cluster`; unused by the default single-process stores.
    """

    seq: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer, 'sqlite'),
        primary_key=True,
        autoincrement=True,
    )
    task_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    owner: Mapped[str] = mapped_column(String(255), nullable=True)
    # Task version produced by applying this event.
    task_version: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # Task generation after this event; replay cursor for clients.
    generation: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # Serialized StreamResponse proto for the event.
    event_data: Mapped[bytes] = mapped_column(
        LargeBinary().with_variant(mysql.LONGBLOB(), 'mysql'), nullable=False
    )

    @override
    def __repr__(self) -> str:
        """Return a string representation of the task event."""
        return (
            f'<{self.__class__.__name__}(seq={getattr(self, "seq", None)}, '
            f'task_id="{self.task_id}", task_version={self.task_version})>'
        )


def create_task_event_model(
    table_name: str = 'task_events', base: type[DeclarativeBase] = Base
) -> type:
    """Create a TaskEventModel class with a configurable table name."""

    class TaskEventModel(TaskEventMixin, base):  # type: ignore
        __tablename__ = table_name

    TaskEventModel.__name__ = f'TaskEventModel_{table_name}'
    TaskEventModel.__qualname__ = f'TaskEventModel_{table_name}'
    return TaskEventModel


# Default TaskEventModel for backward compatibility.
class TaskEventModel(TaskEventMixin, Base):
    """Default task-event model with standard table name."""

    __tablename__ = 'task_events'


class TaskVersionMixin:
    """Mixin providing the compare-and-swap version for a task."""

    task_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner: Mapped[str] = mapped_column(String(255), nullable=True)
    version: Mapped[int] = mapped_column(BigInteger, nullable=False)


def create_task_version_model(
    table_name: str = 'task_versions',
    base: type[DeclarativeBase] = Base,
) -> type:
    """Create a TaskVersionModel class with a configurable table name."""

    class TaskVersionModel(TaskVersionMixin, base):  # type: ignore
        __tablename__ = table_name

    TaskVersionModel.__name__ = f'TaskVersionModel_{table_name}'
    TaskVersionModel.__qualname__ = f'TaskVersionModel_{table_name}'
    return TaskVersionModel


# Default TaskVersionModel for backward compatibility.
class TaskVersionModel(TaskVersionMixin, Base):
    """Default task-version model with standard table name."""

    __tablename__ = 'task_versions'


class _LegacyBase(DeclarativeBase):
    """Private declarative base for pre-migration table mappings."""


class _PreTimelineBase(DeclarativeBase):
    """Private declarative base for tables without the timeline columns.

    Separate from `_LegacyBase` so both variants can map the same table name.
    """


# Columns added by migration 9d1e6b2f4a85. A table missing any of them is
# treated as missing all of them.
_TIMELINE_COLUMNS = ('timeline', 'created_at', 'updated_at')


class _LegacyTaskColumns:
    """The `TaskMixin` columns every supported tasks table has."""

    id: Mapped[str] = mapped_column(String(36), primary_key=True, index=True)
    context_id: Mapped[str] = mapped_column(String(36), nullable=False)
    kind: Mapped[str] = mapped_column(
        String(16), nullable=False, default='task'
    )
    owner: Mapped[str] = mapped_column(String(255), nullable=True)
    last_updated: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True
    )
    status: Mapped[TaskStatus] = mapped_column(JSON, nullable=False)
    artifacts: Mapped[list[Artifact] | None] = mapped_column(
        JSON, nullable=True
    )
    history: Mapped[list[Message] | None] = mapped_column(JSON, nullable=True)
    protocol_version: Mapped[str | None] = mapped_column(
        String(16), nullable=True
    )

    @declared_attr
    @classmethod
    def task_metadata(cls) -> Mapped[dict[str, Any] | None]:
        """Define the 'metadata' column, avoiding name conflicts with Pydantic."""
        return mapped_column(JSON, nullable=True, name='metadata')

    @property
    def timeline(self) -> list[TimelineEntry] | None:
        """Tables before migration 9d1e6b2f4a85 have no `timeline` column."""
        return None

    @property
    def created_at(self) -> datetime | None:
        """Tables before migration 9d1e6b2f4a85 have no `created_at` column."""
        return None

    @property
    def updated_at(self) -> datetime | None:
        """Tables before migration 9d1e6b2f4a85 have no `updated_at` column."""
        return None


class _LegacyTaskMixin(_LegacyTaskColumns):
    """`TaskMixin` without `generation` (and the later columns) for un-migrated tables."""

    @property
    def generation(self) -> int | None:
        """Un-migrated task tables have no `generation` column."""
        return None


class _PreTimelineTaskMixin(_LegacyTaskColumns):
    """`TaskMixin` without the timeline columns, for tables before 9d1e6b2f4a85."""

    generation: Mapped[int | None] = mapped_column(BigInteger, nullable=True)


_LEGACY_MODEL_LOCK = threading.Lock()
_LEGACY_TASK_MODELS: dict[tuple[str, str | None], type[Any]] = {}
_PRE_TIMELINE_TASK_MODELS: dict[tuple[str, str | None], type[Any]] = {}


def _get_legacy_task_model(
    table_name: str,
    schema: str | None = None,
    *,
    has_generation: bool = False,
) -> type[Any]:
    """Returns a cached ORM model for `(table_name, schema)` without newer columns.

    Without `has_generation` the model omits `generation` and the timeline
    columns; with it, only the timeline columns.
    """
    key = (table_name, schema)
    if has_generation:
        cache, prefix = _PRE_TIMELINE_TASK_MODELS, '_PreTimelineTaskModel'
        bases: tuple[type, ...] = (_PreTimelineTaskMixin, _PreTimelineBase)
    else:
        cache, prefix = _LEGACY_TASK_MODELS, '_LegacyTaskModel'
        bases = (_LegacyTaskMixin, _LegacyBase)
    with _LEGACY_MODEL_LOCK:
        cached = cache.get(key)
        if cached is not None:
            return cached
        class_name = f'{prefix}_{len(cache)}_{table_name}'
        attrs: dict[str, Any] = {
            '__tablename__': table_name,
            '__module__': __name__,
            '__qualname__': class_name,
        }
        if schema is not None:
            attrs['__table_args__'] = {'schema': schema}
        cls = type(class_name, bases, attrs)
        cache[key] = cls
        return cls


_CASE_INSENSITIVE_DIALECTS = frozenset({'sqlite', 'mysql'})


def _table_has_column(
    sync_conn: Connection,
    table_name: str,
    column_name: str,
    schema: str | None = None,
) -> bool | None:
    """Returns whether `table_name` has `column_name`, or `None` if the table is absent."""
    inspector = inspect(sync_conn)
    if not inspector.has_table(table_name, schema=schema):
        return None
    columns = inspector.get_columns(table_name, schema=schema)
    if sync_conn.dialect.name in _CASE_INSENSITIVE_DIALECTS:
        target = column_name.lower()
        return any(col['name'].lower() == target for col in columns)
    return any(col['name'] == column_name for col in columns)


def _table_has_columns(
    sync_conn: Connection,
    table_name: str,
    column_names: Sequence[str],
    schema: str | None = None,
) -> bool | None:
    """Returns whether `table_name` has all `column_names`, or `None` if the table is absent."""
    inspector = inspect(sync_conn)
    if not inspector.has_table(table_name, schema=schema):
        return None
    columns = inspector.get_columns(table_name, schema=schema)
    if sync_conn.dialect.name in _CASE_INSENSITIVE_DIALECTS:
        present = {col['name'].lower() for col in columns}
        return all(name.lower() in present for name in column_names)
    present = {col['name'] for col in columns}
    return all(name in present for name in column_names)


def _log_missing_timeline_warning(table_name: str, log: logging.Logger) -> None:
    """Logs one warning naming a tasks table lacking the timeline columns."""
    log.warning(
        "Table '%s' lacks the 'timeline', 'created_at' or 'updated_at' "
        'column; task timelines and task timestamps are not recorded until '
        "the database migration is applied (run 'a2a-db upgrade', revision "
        '9d1e6b2f4a85).',
        table_name,
    )


def _log_missing_generation_warning(
    table_names: Sequence[str], log: logging.Logger
) -> None:
    """Logs one warning naming the table(s) lacking the `generation` column."""
    if len(table_names) == 1:
        log.warning(
            "Table '%s' has no 'generation' column; task generation tracking "
            'is disabled until the database migration is applied '
            "(run 'a2a-db upgrade', revision 7c2f4e91b0d3).",
            table_names[0],
        )
    else:
        tables = ', '.join(f"'{name}'" for name in table_names)
        log.warning(
            "Tables %s have no 'generation' column; task generation tracking "
            'is disabled until the database migration is applied '
            "(run 'a2a-db upgrade', revision 7c2f4e91b0d3).",
            tables,
        )


# Work-queue tables, used by `DatabaseWorkQueue` to route a task's work to
# the one replica that owns it. Only used by `a2a.server.cluster`.
_WORK_QUEUE_MODEL_LOCK = threading.Lock()
_WORK_QUEUE_MODEL_CACHE_ATTR = '_a2a_work_queue_models'


def _get_work_queue_model(
    kind: str,
    table_name: str,
    base: type[DeclarativeBase],
    mixin: type,
    class_name: str,
) -> type:
    """Returns a cached work-queue ORM model for `(kind, table_name, base)`.

    The per-base dictionary lives on `base` itself rather than in a
    module-level dict so custom `DeclarativeBase` classes and their generated
    models can be garbage collected once unreferenced, while staying alive as
    long as `base` (and its `MetaData`) remains alive.
    """
    key = (kind, table_name)
    with _WORK_QUEUE_MODEL_LOCK:
        per_base: dict[tuple[str, str], type] | None = base.__dict__.get(
            _WORK_QUEUE_MODEL_CACHE_ATTR
        )
        if per_base is None:
            per_base = {}
            setattr(base, _WORK_QUEUE_MODEL_CACHE_ATTR, per_base)
        cached = per_base.get(key)
        if cached is not None:
            return cached
        cls = type(
            class_name,
            (mixin, base),
            {
                '__tablename__': table_name,
                '__module__': __name__,
                '__qualname__': class_name,
            },
        )
        per_base[key] = cls
        return cls


class ReplicaMixin:
    """Mixin for one row per replica; `beat` grows while the replica is alive."""

    replica_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    beat: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # Set by another replica that saw `beat` stop moving.
    dead: Mapped[bool] = mapped_column(Boolean, nullable=False)


def create_replica_model(
    table_name: str = 'a2a_replicas',
    base: type[DeclarativeBase] = Base,
) -> type:
    """Create (or return cached) ReplicaModel class with a configurable table name."""
    if table_name == 'a2a_replicas' and base is Base:
        return ReplicaModel
    return _get_work_queue_model(
        'replica', table_name, base, ReplicaMixin, f'ReplicaModel_{table_name}'
    )


class ReplicaModel(ReplicaMixin, Base):
    """One row per replica. `beat` grows while the replica is alive."""

    __tablename__ = 'a2a_replicas'


class TaskClaimMixin:
    """Mixin for one row per owned task."""

    task_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    replica_id: Mapped[str] = mapped_column(
        String(255), nullable=False, index=True
    )
    # New on every claim and takeover, so a replica that lost the task
    # cannot write with the one it had.
    epoch: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # The encoded call context of a request for the task, so another replica
    # can read and fail the task as its owner.
    context: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    # Set while a turn runs; tells the next owner whether to fail the task.
    turn_running: Mapped[bool] = mapped_column(Boolean, nullable=False)


def create_task_claim_model(
    table_name: str = 'a2a_task_claims',
    base: type[DeclarativeBase] = Base,
) -> type:
    """Create (or return cached) TaskClaimModel class with a configurable table name."""
    if table_name == 'a2a_task_claims' and base is Base:
        return TaskClaimModel
    return _get_work_queue_model(
        'claim',
        table_name,
        base,
        TaskClaimMixin,
        f'TaskClaimModel_{table_name}',
    )


class TaskClaimModel(TaskClaimMixin, Base):
    """One row per owned task."""

    __tablename__ = 'a2a_task_claims'


class WorkItemMixin:
    """Mixin for a message or cancel waiting for, or admitted by, a task's owner."""

    @declared_attr.directive
    @classmethod
    def __table_args__(cls) -> tuple[Any, ...]:
        """Table indexes and SQLite autoincrement option."""
        table = getattr(cls, '__tablename__', 'a2a_work_items')
        # SQLite would reuse the ID of the newest row once it is deleted, and a
        # replica could then act on a stale ID that names another item.
        return (
            Index(f'ix_{table}_state_task_id', 'state', 'task_id'),
            {'sqlite_autoincrement': True},
        )

    id: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer, 'sqlite'),
        primary_key=True,
        autoincrement=True,
    )
    task_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    # pending | accepted | done | expired
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    # The replica waiting for the answer; its items are deleted if it dies.
    submitter: Mapped[str] = mapped_column(String(255), nullable=False)
    # send | cancel | live
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    streaming: Mapped[bool] = mapped_column(Boolean, nullable=False)
    # The serialized request: a SendMessageRequest or a CancelTaskRequest.
    request: Mapped[bytes] = mapped_column(
        LargeBinary().with_variant(mysql.LONGBLOB(), 'mysql'), nullable=False
    )
    # The encoded call context of the request.
    context: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    # For a streaming send, the task version where its turn started. For
    # live input, the version once its message was saved.
    turn_start: Mapped[Any] = mapped_column(JSON, nullable=True)
    # The owner's answer: a serialized result or error, set with `done`.
    result: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)


def create_work_item_model(
    table_name: str = 'a2a_work_items',
    base: type[DeclarativeBase] = Base,
) -> type:
    """Create (or return cached) WorkItemModel class with a configurable table name."""
    if table_name == 'a2a_work_items' and base is Base:
        return WorkItemModel
    return _get_work_queue_model(
        'item',
        table_name,
        base,
        WorkItemMixin,
        f'WorkItemModel_{table_name}',
    )


class WorkItemModel(WorkItemMixin, Base):
    """A message or cancel waiting for, or admitted by, a task's owner."""

    __tablename__ = 'a2a_work_items'
