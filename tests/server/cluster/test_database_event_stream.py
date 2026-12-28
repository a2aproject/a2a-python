"""Tests for `DatabaseTaskEventStream` including a multi-replica simulation."""

import asyncio
import contextlib
import os
import uuid
import warnings

from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio

from _pytest.mark.structures import ParameterSet


pytest.importorskip('sqlalchemy', reason='Database tests require SQLAlchemy')

from a2a.auth.user import User
from a2a.server.cluster import TaskVersion, VersionedEvent
from a2a.server.cluster.database_event_stream import (
    DatabaseTaskEventStream,
    stream_response_to_event,
)
from a2a.server.cluster.database_task_store import VersionedDatabaseTaskStore
from a2a.server.cluster.event_stream import (
    TaskEventStream,
    _stream_accepts_context,
)
from a2a.server.context import ServerCallContext
from a2a.server.models import Base
from a2a.server.owner_resolver import resolve_user_scope
from a2a.types.a2a_pb2 import (
    Message,
    Part,
    Role,
    StreamResponse,
    Task,
    TaskArtifactUpdateEvent,
    TaskState,
    TaskStatus,
    TaskStatusUpdateEvent,
)
from sqlalchemy import event, text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    create_async_engine,
)


def _enforce_sqlite_foreign_keys(engine: AsyncEngine) -> None:
    """Make SQLite enforce foreign keys, matching Postgres and MySQL.

    SQLite ignores foreign keys unless asked, so without this a FK bug passes
    the SQLite tests and only fails against the real engines in CI.
    """
    if engine.dialect.name != 'sqlite':
        return

    @event.listens_for(engine.sync_engine, 'connect')
    def _set_sqlite_pragma(dbapi_conn, _):  # noqa: ANN001, ANN202
        dbapi_conn.execute('PRAGMA foreign_keys=ON')


class SampleUser(User):
    def __init__(self, user_name: str):
        self._user_name = user_name

    @property
    def is_authenticated(self) -> bool:
        return True

    @property
    def user_name(self) -> str:
        return self._user_name


TEST_CONTEXT = ServerCallContext(user=SampleUser('test_user'))

POSTGRES_TEST_DSN = os.environ.get('POSTGRES_TEST_DSN')
MYSQL_TEST_DSN = os.environ.get('MYSQL_TEST_DSN')


def _sqlite_dsn() -> str:
    # Unique shared-cache in-memory DB per test so multiple engines see the
    # same data while different tests never collide.
    name = f'eventstream_{uuid.uuid4().hex}'
    return f'sqlite+aiosqlite:///file:{name}?mode=memory&cache=shared&uri=true'


DB_CONFIGS: list[ParameterSet | tuple[str | None, str]] = [
    pytest.param(('sqlite', 'sqlite'), id='sqlite')
]
if POSTGRES_TEST_DSN:
    DB_CONFIGS.append(
        pytest.param((POSTGRES_TEST_DSN, 'postgresql'), id='postgresql')
    )
else:
    DB_CONFIGS.append(
        pytest.param(
            (None, 'postgresql'),
            marks=pytest.mark.skip(reason='POSTGRES_TEST_DSN not set'),
            id='postgresql_skipped',
        )
    )
if MYSQL_TEST_DSN:
    DB_CONFIGS.append(pytest.param((MYSQL_TEST_DSN, 'mysql'), id='mysql'))
else:
    DB_CONFIGS.append(
        pytest.param(
            (None, 'mysql'),
            marks=pytest.mark.skip(reason='MYSQL_TEST_DSN not set'),
            id='mysql_skipped',
        )
    )


def create_task(task_id: str = 'task-abc') -> Task:
    return Task(
        id=task_id,
        context_id='ctx',
        status=TaskStatus(state=TaskState.TASK_STATE_SUBMITTED),
    )


def status_event(
    task_id: str = 'task-abc',
    state: TaskState = TaskState.TASK_STATE_WORKING,
) -> TaskStatusUpdateEvent:
    return TaskStatusUpdateEvent(
        task_id=task_id,
        context_id='ctx',
        status=TaskStatus(state=state),
    )


@pytest_asyncio.fixture(params=DB_CONFIGS)
async def db_url(request) -> AsyncGenerator[str, None]:
    param, dialect = request.param
    if param is None:
        pytest.skip(f'DSN for {dialect} not set.')
    url = _sqlite_dsn() if param == 'sqlite' else param

    engine = create_async_engine(url)
    _enforce_sqlite_foreign_keys(engine)
    # Keep one connection open for the whole test so a shared-cache in-memory
    # SQLite database is not torn down while other engines connect to it.
    keepalive = await engine.connect()
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        yield url
    finally:
        await keepalive.close()
        await engine.dispose()


# --- Pure serialization helper tests (no DB needed) ---


def test_stream_response_to_event_roundtrips_all_kinds() -> None:
    task = create_task()
    msg = Message(
        message_id='m1', role=Role.ROLE_AGENT, parts=[Part(text='hi')]
    )
    status = status_event()
    artifact = TaskArtifactUpdateEvent(task_id='task-abc', context_id='ctx')

    for event in (task, msg, status, artifact):
        response = StreamResponse()
        # Round-trip through serialize to mimic DB storage.
        from a2a.utils.proto_utils import to_stream_response

        response = to_stream_response(event)
        raw = response.SerializeToString()
        parsed = StreamResponse()
        parsed.ParseFromString(raw)
        assert stream_response_to_event(parsed) == event


def test_stream_response_to_event_raises_on_empty() -> None:
    with pytest.raises(ValueError, match='no known payload'):
        stream_response_to_event(StreamResponse())


def test_as_int_rejects_non_integer_version() -> None:
    from a2a.server.cluster.database_event_stream import _as_int

    with pytest.raises(TypeError, match='integer versions'):
        _as_int(TaskVersion('etag'))


class _LegacyStream(TaskEventStream):
    """A `TaskEventStream` with no `context` support, for compat testing."""

    async def publish(self, task_id: str, event: VersionedEvent) -> None:
        pass

    async def subscribe(
        self, task_id: str, *, after: TaskVersion
    ) -> AsyncGenerator[VersionedEvent, None]:
        return
        yield  # unreachable; makes this an async generator function

    async def destroy(self, task_id: str) -> None:
        pass


def test_stream_accepts_context_warns_once_per_type() -> None:
    """A non-updated stream is detected once and cached, not re-warned per call."""
    stream = _LegacyStream()
    with pytest.warns(DeprecationWarning, match='does not accept'):
        assert _stream_accepts_context(stream, 'publish') is False
    with warnings.catch_warnings():
        warnings.simplefilter('error')
        assert _stream_accepts_context(stream, 'publish') is False


@pytest.mark.asyncio
@pytest.mark.timeout(10)
async def test_initialize_creates_table_and_is_idempotent(
    tmp_path,
) -> None:
    # A dedicated file-backed SQLite DB (not shared-cache in-memory) so
    # create_table=True owns the schema with no cross-engine contention.
    url = f'sqlite+aiosqlite:///{tmp_path / "events.db"}'
    engine = create_async_engine(url)
    try:
        stream = DatabaseTaskEventStream(engine=engine, create_table=True)
        await stream.initialize()
        # Second call is a no-op (already initialized) -> early-return path.
        await stream.initialize()
        # Subscribing seeds the cursor from an empty table (0) without error.
        agen = stream.subscribe('task-abc', after=TaskVersion.MISSING)
        consumer = asyncio.ensure_future(agen.__anext__())
        await asyncio.sleep(0.05)
        consumer.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await consumer
        await agen.aclose()
    finally:
        await engine.dispose()


# --- Integration tests (shared DB across store + stream) ---


@pytest.mark.asyncio
@pytest.mark.timeout(10)
async def test_stream_delivers_events_written_by_store(db_url: str) -> None:
    """A store writes events; a stream on a SEPARATE engine reads them.

    This simulates the producing replica (store) and a subscribing replica
    (stream) sharing one database.
    """
    store_engine = create_async_engine(db_url)
    stream_engine = create_async_engine(db_url)
    _enforce_sqlite_foreign_keys(store_engine)
    _enforce_sqlite_foreign_keys(stream_engine)
    try:
        store = VersionedDatabaseTaskStore(
            engine=store_engine, create_table=False
        )
        stream = DatabaseTaskEventStream(
            engine=stream_engine, create_table=False, poll_interval_s=0.05
        )
        await store.initialize()
        await stream.initialize()

        # Snapshot version (as a subscriber would have after reading the task).
        v1 = await store.save(
            create_task(),
            event=None,
            prev=None,
            prev_version=TaskVersion.MISSING,
            context=TEST_CONTEXT,
        )

        received: list[TaskState] = []

        async def consume() -> None:
            async for ve in stream.subscribe('task-abc', after=v1):
                received.append(ve.event.status.state)
                if ve.event.status.state == TaskState.TASK_STATE_COMPLETED:
                    return

        consumer = asyncio.create_task(consume())
        await asyncio.sleep(0.1)  # subscriber captures the tail cursor

        # Producer writes two events with the task, in transaction.
        v2 = await store.save(
            create_task(),
            event=status_event(state=TaskState.TASK_STATE_WORKING),
            prev=None,
            prev_version=v1,
            context=TEST_CONTEXT,
        )
        await store.save(
            create_task(),
            event=status_event(state=TaskState.TASK_STATE_COMPLETED),
            prev=None,
            prev_version=v2,
            context=TEST_CONTEXT,
        )

        await asyncio.wait_for(consumer, timeout=8)
        assert received == [
            TaskState.TASK_STATE_WORKING,
            TaskState.TASK_STATE_COMPLETED,
        ]
    finally:
        await store_engine.dispose()
        await stream_engine.dispose()


@pytest.mark.asyncio
@pytest.mark.timeout(10)
async def test_owner_context_succeeds_on_all_methods(db_url: str) -> None:
    """The owner's context sees its own events and is accepted everywhere."""
    task_id = 'task-owner-ctx'
    store_engine = create_async_engine(db_url)
    stream_engine = create_async_engine(db_url)
    _enforce_sqlite_foreign_keys(store_engine)
    _enforce_sqlite_foreign_keys(stream_engine)
    try:
        store = VersionedDatabaseTaskStore(
            engine=store_engine, create_table=False
        )
        stream = DatabaseTaskEventStream(
            engine=stream_engine,
            create_table=False,
            owner_resolver=resolve_user_scope,
        )
        await store.initialize()
        await stream.initialize()

        v1 = await store.save(
            create_task(task_id),
            event=None,
            prev=None,
            prev_version=TaskVersion.MISSING,
            context=TEST_CONTEXT,
        )
        v2 = await store.save(
            create_task(task_id),
            event=status_event(task_id, state=TaskState.TASK_STATE_WORKING),
            prev=None,
            prev_version=v1,
            context=TEST_CONTEXT,
        )

        agen = stream.subscribe(task_id, after=v1, context=TEST_CONTEXT)
        received = await asyncio.wait_for(agen.__anext__(), timeout=5)
        assert received.event.status.state == TaskState.TASK_STATE_WORKING
        await agen.aclose()

        await stream.publish(
            task_id,
            VersionedEvent(create_task(task_id), v2),
            context=TEST_CONTEXT,
        )
        await stream.destroy(task_id, context=TEST_CONTEXT)
    finally:
        await store_engine.dispose()
        await stream_engine.dispose()


@pytest.mark.asyncio
@pytest.mark.timeout(10)
async def test_other_owner_context_does_not_receive_events(db_url: str) -> None:
    """A different owner does not see events belonging to another owner."""
    task_id = 'task-other-owner'
    store_engine = create_async_engine(db_url)
    stream_engine = create_async_engine(db_url)
    _enforce_sqlite_foreign_keys(store_engine)
    _enforce_sqlite_foreign_keys(stream_engine)
    try:
        store = VersionedDatabaseTaskStore(
            engine=store_engine, create_table=False
        )
        stream = DatabaseTaskEventStream(
            engine=stream_engine,
            create_table=False,
            owner_resolver=resolve_user_scope,
        )
        await store.initialize()
        await stream.initialize()

        v1 = await store.save(
            create_task(task_id),
            event=None,
            prev=None,
            prev_version=TaskVersion.MISSING,
            context=TEST_CONTEXT,
        )
        await store.save(
            create_task(task_id),
            event=status_event(task_id, state=TaskState.TASK_STATE_WORKING),
            prev=None,
            prev_version=v1,
            context=TEST_CONTEXT,
        )
        other = ServerCallContext(user=SampleUser('someone_else'))

        agen = stream.subscribe(task_id, after=v1, context=other)
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(agen.__anext__(), timeout=0.15)
        await agen.aclose()
    finally:
        await store_engine.dispose()
        await stream_engine.dispose()


@pytest.mark.asyncio
@pytest.mark.timeout(10)
async def test_publish_is_noop(db_url: str) -> None:
    stream_engine = create_async_engine(db_url)
    try:
        stream = DatabaseTaskEventStream(
            engine=stream_engine, create_table=False
        )
        await stream.initialize()
        # publish is a no-op for the DB stream; must not raise.
        await stream.publish(
            'task-abc', VersionedEvent(create_task(), TaskVersion(1))
        )
        await stream.destroy('task-abc')  # also a no-op
    finally:
        await stream_engine.dispose()


@pytest.mark.asyncio
@pytest.mark.timeout(10)
async def test_stream_resumes_after_connection_is_terminated(
    db_url: str,
) -> None:
    """A dropped connection must not end the subscription."""
    if not db_url.startswith('postgresql'):
        pytest.skip('needs pg_terminate_backend')
    app_name = f'stream-{uuid.uuid4().hex}'
    task_id = str(uuid.uuid4())
    store_engine = create_async_engine(db_url)
    stream_engine = create_async_engine(
        db_url, connect_args={'server_settings': {'application_name': app_name}}
    )
    try:
        store = VersionedDatabaseTaskStore(
            engine=store_engine, create_table=False
        )
        stream = DatabaseTaskEventStream(
            engine=stream_engine, create_table=False, poll_interval_s=0.05
        )
        v1 = await store.save(
            create_task(task_id),
            event=status_event(task_id),
            prev=None,
            prev_version=TaskVersion.MISSING,
            context=TEST_CONTEXT,
        )
        events = stream.subscribe(task_id, after=TaskVersion.MISSING)
        first = await events.__anext__()
        assert first.event.status.state == TaskState.TASK_STATE_WORKING
        pending = asyncio.ensure_future(events.__anext__())
        await asyncio.sleep(0.2)  # let the poll loop go idle

        async with store_engine.connect() as conn:
            terminated = await conn.execute(
                text(
                    'SELECT pg_terminate_backend(pid) FROM pg_stat_activity '
                    'WHERE application_name = :app_name'
                ),
                {'app_name': app_name},
            )
            assert terminated.all()
        await store.save(
            create_task(task_id),
            event=status_event(task_id, state=TaskState.TASK_STATE_COMPLETED),
            prev=None,
            prev_version=v1,
            context=TEST_CONTEXT,
        )

        second = await asyncio.wait_for(pending, timeout=5)
        assert second.event.status.state == TaskState.TASK_STATE_COMPLETED
        await events.aclose()
    finally:
        await store_engine.dispose()
        await stream_engine.dispose()


@pytest.mark.asyncio
@pytest.mark.timeout(10)
async def test_stream_raises_errors_that_are_not_disconnects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = create_async_engine(
        f'sqlite+aiosqlite:///{tmp_path / "events.db"}'
    )

    async def fail(*args: object, **kwargs: object) -> None:
        raise ProgrammingError('SELECT', {}, Exception('bad query'))

    try:
        stream = DatabaseTaskEventStream(engine=engine)
        await stream.initialize()
        monkeypatch.setattr(AsyncSession, 'execute', fail)
        with pytest.raises(ProgrammingError):
            await stream.subscribe(
                'task-abc', after=TaskVersion.MISSING
            ).__anext__()
    finally:
        await engine.dispose()


class _ServerStartingUpError(Exception):
    """Stands in for asyncpg's `CannotConnectNowError`."""

    sqlstate = '57P03'


class _HandshakeLostError(Exception):
    """Stands in for asyncpg's `ConnectionDoesNotExistError`."""

    sqlstate = '08003'


class InternalClientError(Exception):
    """Stands in for asyncpg's error of the same name."""


@pytest.mark.asyncio
@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    'error',
    [
        ConnectionRefusedError,
        OSError,
        asyncio.TimeoutError,
        _HandshakeLostError,
        _ServerStartingUpError,
        InternalClientError,
    ],
)
async def test_stream_retries_a_failed_connect(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    error: type[Exception],
) -> None:
    engine = create_async_engine(
        f'sqlite+aiosqlite:///{tmp_path / "events.db"}'
    )
    execute = AsyncSession.execute
    calls = 0

    async def refuse_once(
        self: AsyncSession, *args: Any, **kwargs: Any
    ) -> object:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise error
        return await execute(self, *args, **kwargs)

    try:
        store = VersionedDatabaseTaskStore(engine=engine)
        stream = DatabaseTaskEventStream(engine=engine, poll_interval_s=0.05)
        await store.initialize()
        await stream.initialize()
        await store.save(
            create_task(),
            event=status_event(),
            prev=None,
            prev_version=TaskVersion.MISSING,
            context=TEST_CONTEXT,
        )
        monkeypatch.setattr(AsyncSession, 'execute', refuse_once)
        events = stream.subscribe('task-abc', after=TaskVersion.MISSING)
        first = await events.__anext__()
        assert first.event.status.state == TaskState.TASK_STATE_WORKING
        await events.aclose()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.timeout(10)
async def test_stream_starts_on_a_terminated_pooled_connection(
    db_url: str,
) -> None:
    """The first cursor lookup must survive a disconnect too."""
    if not db_url.startswith('postgresql'):
        pytest.skip('needs pg_terminate_backend')
    app_name = f'stream-{uuid.uuid4().hex}'
    task_id = str(uuid.uuid4())
    store_engine = create_async_engine(db_url)
    stream_engine = create_async_engine(
        db_url, connect_args={'server_settings': {'application_name': app_name}}
    )
    try:
        store = VersionedDatabaseTaskStore(
            engine=store_engine, create_table=False
        )
        stream = DatabaseTaskEventStream(
            engine=stream_engine, create_table=False, poll_interval_s=0.05
        )
        v1 = await store.save(
            create_task(task_id),
            event=None,
            prev=None,
            prev_version=TaskVersion.MISSING,
            context=TEST_CONTEXT,
        )
        await store.save(
            create_task(task_id),
            event=status_event(task_id),
            prev=None,
            prev_version=v1,
            context=TEST_CONTEXT,
        )
        async with stream_engine.connect() as conn:
            await conn.execute(text('SELECT 1'))  # leave one in the pool
        async with store_engine.connect() as conn:
            terminated = await conn.execute(
                text(
                    'SELECT pg_terminate_backend(pid) FROM pg_stat_activity '
                    'WHERE application_name = :app_name'
                ),
                {'app_name': app_name},
            )
            assert terminated.all()
        await asyncio.sleep(0.2)

        events = stream.subscribe(task_id, after=v1)
        first = await asyncio.wait_for(events.__anext__(), timeout=5)
        assert first.event.status.state == TaskState.TASK_STATE_WORKING
        await events.aclose()
    finally:
        await store_engine.dispose()
        await stream_engine.dispose()
