import asyncio
import logging
import threading

from collections.abc import AsyncGenerator, Coroutine, Sequence
from typing import Any, TypeVar


try:
    from sqlalchemy import ColumnElement, Row, Table, and_, select
    from sqlalchemy.exc import OperationalError
    from sqlalchemy.ext.asyncio import (
        AsyncEngine,
        async_sessionmaker,
    )
    from sqlalchemy.orm import class_mapper
except ImportError as e:
    raise ImportError(
        'DatabaseTaskEventStream requires SQLAlchemy and a database driver. '
        'Install with one of: '
        "'pip install a2a-sdk[postgresql]', "
        "'pip install a2a-sdk[mysql]', "
        "'pip install a2a-sdk[sqlite]', "
        "or 'pip install a2a-sdk[sql]'"
    ) from e

from a2a.server.cluster.event_stream import TaskEventStream, VersionedEvent
from a2a.server.cluster.version import TaskVersion
from a2a.server.context import ServerCallContext
from a2a.server.events.event_queue import TaskEvent
from a2a.server.models import (
    Base,
    TaskEventModel,
    _log_missing_generation_warning,
    _table_has_column,
    create_task_event_model,
)
from a2a.server.owner_resolver import OwnerResolver
from a2a.server.tasks.task_manager import _clear_untracked
from a2a.types.a2a_pb2 import Message, StreamResponse


logger = logging.getLogger(__name__)

_DEFAULT_POLL_INTERVAL_S = 0.5
_T = TypeVar('_T')


def _as_int(version: TaskVersion) -> int:
    """Extracts the integer value of a version, or raises if not an int."""
    value = version._value  # noqa: SLF001
    if not isinstance(value, int):
        raise TypeError(
            'DatabaseTaskEventStream requires integer versions, got '
            f'{type(value).__name__}'
        )
    return value


def stream_response_to_event(response: StreamResponse) -> TaskEvent:
    """Converts a `StreamResponse` proto back to an internal `TaskEvent`."""
    which = response.WhichOneof('payload')
    if which == 'task':
        return response.task
    if which == 'message':
        return response.message
    if which == 'status_update':
        return response.status_update
    if which == 'artifact_update':
        return response.artifact_update
    if which == 'message_update':
        return response.message_update
    raise ValueError(f'StreamResponse has no known payload set: {which!r}')


def _logged_event(
    event_data: bytes,
    generation: int | None,
    *,
    clear_generation: bool = False,
    clear_timeline: bool = False,
) -> TaskEvent:
    """Parses a logged event, taking the generation from its column.

    Events logged before `generation` existed carry 0 in their payload; the
    migration backfilled only the column. When `clear_generation` is set, any
    generation carried in the payload is cleared to 0. Untracked fields are
    cleared as when the event is written (see `_clear_untracked`).
    """
    response = StreamResponse()
    response.ParseFromString(event_data)
    event = stream_response_to_event(response)
    if isinstance(event, Message):
        return event
    if not clear_generation and generation and not event.generation:
        event.generation = generation
    _clear_untracked(
        event,
        tracks_generations=not clear_generation,
        tracks_timeline=not clear_timeline,
    )
    return event


class DatabaseTaskEventStream(TaskEventStream):
    """`TaskEventStream` backed by polling the shared ``task_events`` table."""

    _event_model: type[TaskEventModel]
    owner_resolver: OwnerResolver | None

    def __init__(
        self,
        engine: AsyncEngine,
        create_table: bool = True,
        table_name: str = 'task_events',
        poll_interval_s: float = _DEFAULT_POLL_INTERVAL_S,
        owner_resolver: OwnerResolver | None = None,
    ) -> None:
        """Initializes the stream over an existing SQLAlchemy AsyncEngine."""
        self._engine = engine
        self._session_maker = async_sessionmaker(engine, expire_on_commit=False)
        self._create_table = create_table
        self._poll_interval_s = poll_interval_s
        self._initialized = False
        self._has_generation_column = True
        self._missing_generation_warned = False
        self._warn_lock = threading.Lock()
        self._in_flight_queries: set[asyncio.Task[Any]] = set()
        self._in_flight_lock = threading.Lock()
        self.owner_resolver = owner_resolver
        self._event_model = (  # ty:ignore[invalid-assignment]
            TaskEventModel
            if table_name == 'task_events'
            else create_task_event_model(table_name)
        )

    @property
    def tracks_generations(self) -> bool:
        """Whether the backing event table has the `generation` column.

        Reliable once `initialize()` or a subscription has run.
        """
        return self._has_generation_column

    async def initialize(self) -> None:
        """Creates the ``task_events`` table if requested."""
        if self._initialized:
            return
        mapper = class_mapper(self._event_model)
        table_name = self._event_model.__tablename__
        schema = mapper.local_table.schema
        if self._create_table:
            async with self._engine.begin() as conn:
                tables = [t for t in mapper.tables if isinstance(t, Table)]
                await conn.run_sync(Base.metadata.create_all, tables=tables)
                has_generation = await conn.run_sync(
                    _table_has_column, table_name, 'generation', schema
                )
        else:
            async with self._engine.connect() as conn:
                has_generation = await conn.run_sync(
                    _table_has_column, table_name, 'generation', schema
                )
        if has_generation is None:
            return
        self._has_generation_column = has_generation
        if not has_generation:
            should_warn = False
            with self._warn_lock:
                if not self._missing_generation_warned:
                    self._missing_generation_warned = True
                    should_warn = True
            if should_warn:
                _log_missing_generation_warning([table_name], logger)
        self._initialized = True

    async def _run_in_task(self, coro: Coroutine[Any, Any, _T]) -> _T:
        """Runs a short DB round-trip in its own task outside caller cancel scopes.

        Streaming callers such as `sse-starlette` cancel through a level-triggered
        anyio cancel scope, which re-cancels every `await` during session teardown
        and leaves broken connections in the pool. Isolating each round-trip in an
        `asyncio.Task` lets the short read finish and return its connection cleanly
        even when the caller is cancelled.
        """
        task: asyncio.Task[_T] = asyncio.create_task(coro)
        with self._in_flight_lock:
            self._in_flight_queries.add(task)
        waiter: asyncio.Future[_T] = asyncio.get_running_loop().create_future()

        def _on_done(completed: asyncio.Task[_T]) -> None:
            with self._in_flight_lock:
                self._in_flight_queries.discard(completed)
            if completed.cancelled():
                if not waiter.done():
                    waiter.cancel()
                return
            exc = completed.exception()
            if waiter.done():
                if exc is not None:
                    logger.debug(
                        'Abandoned event-stream DB query failed',
                        exc_info=exc,
                    )
                return
            if exc is not None:
                waiter.set_exception(exc)
            else:
                waiter.set_result(completed.result())

        task.add_done_callback(_on_done)
        try:
            return await waiter
        except BaseException:
            if waiter.done() and not waiter.cancelled():
                waiter.exception()
            raise

    async def _ensure_initialized(self) -> None:
        if not self._initialized:
            await self._run_in_task(self.initialize())

    async def publish(
        self,
        task_id: str,
        event: VersionedEvent,
        context: ServerCallContext | None = None,
    ) -> None:
        """No-op: events are persisted transactionally by the task store."""
        del task_id, event, context

    async def _seq_at_or_before_version(
        self,
        task_id: str,
        after: TaskVersion,
        owner: str | None,
    ) -> int:
        """Seq to start polling from so nothing after `after` is missed."""
        if after.is_missing:
            return 0
        conditions = [
            self._event_model.task_id == task_id,
            self._event_model.task_version <= _as_int(after),
        ]
        if owner is not None:
            conditions.append(self._event_model.owner == owner)
        stmt = (
            select(self._event_model.seq)
            .where(and_(*conditions))
            .order_by(self._event_model.seq.desc())
            .limit(1)
        )
        async with self._session_maker() as session:
            result = (await session.execute(stmt)).scalar_one_or_none()
        return result or 0

    async def _fetch_rows(
        self,
        task_id: str,
        owner: str | None,
        cursor: int,
        *extra_conditions: ColumnElement[bool],
    ) -> Sequence[Row[Any]]:
        """Executes one poll query inside a self-contained session."""
        conditions = [
            self._event_model.task_id == task_id,
            self._event_model.seq > cursor,
            *extra_conditions,
        ]
        if owner is not None:
            conditions.append(self._event_model.owner == owner)
        if self._has_generation_column:
            stmt = (
                select(
                    self._event_model.seq,
                    self._event_model.task_version,
                    self._event_model.generation,
                    self._event_model.event_data,
                )
                .where(and_(*conditions))
                .order_by(self._event_model.seq.asc())
            )
        else:
            stmt = (
                select(
                    self._event_model.seq,
                    self._event_model.task_version,
                    self._event_model.event_data,
                )
                .where(and_(*conditions))
                .order_by(self._event_model.seq.asc())
            )
        async with self._session_maker() as session:
            return (await session.execute(stmt)).all()

    def _owner(self, context: ServerCallContext | None) -> str | None:
        if self.owner_resolver is None:
            return None
        return self.owner_resolver(context or ServerCallContext())

    async def subscribe(  # type: ignore[override]
        self,
        task_id: str,
        *,
        after: TaskVersion,
        context: ServerCallContext | None = None,
    ) -> AsyncGenerator[VersionedEvent, None]:
        """Polls the log for events of `task_id` newer than `after`."""
        await self._ensure_initialized()
        owner = self._owner(context)
        cursor = (
            0
            if after.is_missing
            else await self._run_in_task(
                self._seq_at_or_before_version(task_id, after, owner)
            )
        )
        async for versioned in self._poll(task_id, owner, cursor):
            if versioned.version.is_after(after):
                yield versioned

    async def subscribe_after_generation(  # type: ignore[override]
        self,
        task_id: str,
        *,
        after_generation: int,
        context: ServerCallContext | None = None,
    ) -> AsyncGenerator[VersionedEvent, None]:
        """Replays and follows events of `task_id` past `after_generation`."""
        await self._ensure_initialized()
        if not self._has_generation_column:
            raise NotImplementedError(
                f"Table '{self._event_model.__tablename__}' has no "
                "'generation' column"
            )
        async for versioned in self._poll(
            task_id,
            self._owner(context),
            0,
            self._event_model.generation > after_generation,
        ):
            yield versioned

    async def _poll(
        self,
        task_id: str,
        owner: str | None,
        cursor: int,
        *extra_conditions: ColumnElement[bool],
    ) -> AsyncGenerator[VersionedEvent, None]:
        while True:
            try:
                rows = await self._run_in_task(
                    self._fetch_rows(task_id, owner, cursor, *extra_conditions)
                )
            except OperationalError:
                logger.debug(
                    'Transient DB error polling events for %s; retrying',
                    task_id,
                    exc_info=True,
                )
                await asyncio.sleep(self._poll_interval_s)
                continue

            for row in rows:
                if self._has_generation_column:
                    seq, task_version, generation, event_data = row
                else:
                    seq, task_version, event_data = row
                    generation = None
                cursor = seq
                try:
                    event = _logged_event(
                        event_data,
                        generation,
                        clear_generation=not self._has_generation_column,
                    )
                except ValueError:
                    # Forward-compatibility (A2A 1.1 §3.2.3): skip payloads
                    # written by newer replicas that this server does not know.
                    logger.debug(
                        'Skipping unrecognized StreamResponse payload for task %s',
                        task_id,
                    )
                    continue
                yield VersionedEvent(
                    event=event,
                    version=TaskVersion(task_version),
                )

            if not rows:
                await asyncio.sleep(self._poll_interval_s)

    async def destroy(
        self, task_id: str, context: ServerCallContext | None = None
    ) -> None:
        """No-op: the append-only log is retained; subscribers stop on their own."""
        del task_id, context
