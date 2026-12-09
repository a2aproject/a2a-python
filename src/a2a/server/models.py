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
    )
    from sqlalchemy.dialects import mysql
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

    Written transactionally with the task row by `DatabaseTaskStore` when
    `record_events=True` and read by `DatabaseTaskEventStream`.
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


# Work-queue tables, used by `DatabaseWorkQueue` to route a task's work to
# the one replica that owns it. Only used by `a2a.server.cluster`.
_WORK_QUEUE_MODEL_CACHE: dict[tuple[str, str, type[DeclarativeBase]], type] = {}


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
    key = ('replica', table_name, base)
    cached = _WORK_QUEUE_MODEL_CACHE.get(key)
    if cached is not None:
        return cached

    class CustomReplicaModel(ReplicaMixin, base):  # type: ignore
        __tablename__ = table_name

    CustomReplicaModel.__name__ = f'ReplicaModel_{table_name}'
    CustomReplicaModel.__qualname__ = f'ReplicaModel_{table_name}'
    _WORK_QUEUE_MODEL_CACHE[key] = CustomReplicaModel
    return CustomReplicaModel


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
    key = ('claim', table_name, base)
    cached = _WORK_QUEUE_MODEL_CACHE.get(key)
    if cached is not None:
        return cached

    class CustomTaskClaimModel(TaskClaimMixin, base):  # type: ignore
        __tablename__ = table_name

    CustomTaskClaimModel.__name__ = f'TaskClaimModel_{table_name}'
    CustomTaskClaimModel.__qualname__ = f'TaskClaimModel_{table_name}'
    _WORK_QUEUE_MODEL_CACHE[key] = CustomTaskClaimModel
    return CustomTaskClaimModel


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
    key = ('item', table_name, base)
    cached = _WORK_QUEUE_MODEL_CACHE.get(key)
    if cached is not None:
        return cached

    class CustomWorkItemModel(WorkItemMixin, base):  # type: ignore
        __tablename__ = table_name

    CustomWorkItemModel.__name__ = f'WorkItemModel_{table_name}'
    CustomWorkItemModel.__qualname__ = f'WorkItemModel_{table_name}'
    _WORK_QUEUE_MODEL_CACHE[key] = CustomWorkItemModel
    return CustomWorkItemModel


class WorkItemModel(WorkItemMixin, Base):
    """A message or cancel waiting for, or admitted by, a task's owner."""

    __tablename__ = 'a2a_work_items'
