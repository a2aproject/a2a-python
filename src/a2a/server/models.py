from datetime import datetime
from typing import TYPE_CHECKING, Any, TypeVar


if TYPE_CHECKING:
    from sqlalchemy import Table
    from sqlalchemy.ext.asyncio import AsyncEngine
    from typing_extensions import override
else:

    def override(func):  # noqa: ANN001, ANN201
        """Override decorator."""
        return func


from a2a.types.a2a_pb2 import Artifact, Message, TaskStatus


try:
    from sqlalchemy import (
        JSON,
        BigInteger,
        DateTime,
        Index,
        Integer,
        LargeBinary,
        String,
        inspect,
    )
    from sqlalchemy.exc import (
        IntegrityError,
        OperationalError,
        ProgrammingError,
    )
    from sqlalchemy.orm import (
        DeclarativeBase,
        Mapped,
        class_mapper,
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


ModelT = TypeVar('ModelT')


def as_model(model: Any, model_class: type[ModelT]) -> ModelT:
    """Returns `model` as a `model_class` instance, copying only the column attributes it set."""
    if isinstance(model, model_class):
        return model
    values = inspect(model).dict
    return model_class(
        **{
            attr.key: values[attr.key]
            for attr in class_mapper(model_class).column_attrs
            if attr.key in values
        }
    )


# Base class for all database models
class Base(DeclarativeBase):
    """Base class for declarative models in A2A SDK."""


class _TaskJSON(JSON):
    """Keep booleans distinct from numbers during ORM change detection."""

    @override
    def compare_values(self, x: Any, y: Any) -> bool:
        """Compare nested JSON without treating true as 1 or false as 0."""
        if x is y:
            return True
        if isinstance(x, dict) and isinstance(y, dict):
            if len(x) != len(y):
                return False
            for key, value in x.items():
                if key not in y or not self.compare_values(value, y[key]):
                    return False
            return True
        if isinstance(x, list) and isinstance(y, list):
            return len(x) == len(y) and all(map(self.compare_values, x, y))
        return isinstance(x, bool) == isinstance(y, bool) and x == y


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
    status: Mapped[TaskStatus] = mapped_column(_TaskJSON, nullable=False)
    artifacts: Mapped[list[Artifact] | None] = mapped_column(
        _TaskJSON, nullable=True
    )
    history: Mapped[list[Message] | None] = mapped_column(
        _TaskJSON, nullable=True
    )
    protocol_version: Mapped[str | None] = mapped_column(
        String(16), nullable=True
    )

    # Using declared_attr to avoid conflict with Pydantic's metadata
    @declared_attr
    @classmethod
    def task_metadata(cls) -> Mapped[dict[str, Any] | None]:
        """Define the 'metadata' column, avoiding name conflicts with Pydantic."""
        return mapped_column(_TaskJSON, nullable=True, name='metadata')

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
    # Serialized StreamResponse proto for the event.
    event_data: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)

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


async def _create_tables(engine: 'AsyncEngine', tables: 'list[Table]') -> None:
    """Creates `tables` if missing, safe when replicas start at the same time.

    `create_all` checks for a table and then creates it, so a concurrent
    creator can make it fail. Each table gets its own transaction, so losing
    one does not roll back the others, and the error is re-raised only if the
    table is still missing.
    """
    for table in tables:
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all, tables=[table])
        except (  # noqa: PERF203
            IntegrityError,
            OperationalError,
            ProgrammingError,
        ) as error:
            # A lost race fails on the table itself, so an index error is real.
            if 'INDEX' in str(error.statement).split()[:3]:
                raise
            async with engine.connect() as conn:
                exists = await conn.run_sync(
                    lambda sync_conn, t=table: inspect(sync_conn).has_table(
                        t.name, schema=t.schema
                    )
                )
            if not exists:
                raise
