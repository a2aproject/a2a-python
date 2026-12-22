"""Tests for serving databases that do not have the `generation` column yet.

Covers `DatabaseTaskStore`, `VersionedDatabaseTaskStore`, and
`DatabaseTaskEventStream` (including custom table names and mixed-schema
states) on SQLite always, and on PostgreSQL / MySQL when their DSNs are set.
"""

import asyncio
import contextlib
import logging
import os
import uuid
import warnings

from collections.abc import AsyncGenerator, AsyncIterator, Callable
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import pytest_asyncio


pytest.importorskip('sqlalchemy', reason='Database tests require SQLAlchemy')

from a2a.compat.v0_3.model_conversions import (
    compat_task_model_to_core,
    core_to_compat_task_model,
)
from a2a.helpers.proto_helpers import new_task_from_user_message
from a2a.plugins.base import TaskObserverPlugin
from a2a.plugins.manager import SequentialPluginManager
from a2a.plugins.types import TaskEventInfo
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.cluster import (
    DatabaseTaskEventStream,
    DatabaseWorkQueue,
    LegacyTaskStoreAdapter,
    StoredTask,
    TaskEventStream,
    TaskVersion,
    VersionedDatabaseTaskStore,
    VersionedEvent,
    VersionedTaskStore,
    WorkQueue,
)
from a2a.server.context import ServerCallContext
from a2a.server.events import EventQueue
from a2a.server.events.event_queue import TaskEvent
from a2a.server.models import (
    Base,
    TaskEventModel,
    TaskModel,
    TaskVersionModel,
    _get_legacy_task_model,
    _table_has_column,
    create_task_event_model,
    create_task_model,
    create_task_version_model,
)
from a2a.server.owner_resolver import resolve_user_scope
from a2a.server.request_handlers import (
    DefaultRequestHandlerV2,
    LegacyRequestHandler,
)
from a2a.server.tasks import (
    DatabaseTaskStore,
    InMemoryTaskStore,
    PushNotificationEvent,
    PushNotificationSender,
    TaskManager,
    TaskStore,
    TaskUpdater,
)
from a2a.types.a2a_pb2 import (
    AgentCapabilities,
    AgentCard,
    Artifact,
    CancelTaskRequest,
    GetTaskRequest,
    ListTasksRequest,
    ListTasksResponse,
    Message,
    Part,
    Role,
    SendMessageConfiguration,
    SendMessageRequest,
    StreamError,
    StreamRequest,
    StreamResponse,
    SubscribeToTaskRequest,
    Task,
    TaskArtifactUpdateEvent,
    TaskMessageUpdateEvent,
    TaskState,
    TaskStatus,
    TaskStatusUpdateEvent,
)
from a2a.utils.errors import UnsupportedOperationError
from a2a.utils.proto_utils import to_stream_response
from google.protobuf.json_format import MessageToDict
from sqlalchemy import Table, event, insert, inspect, text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.orm import DeclarativeBase, class_mapper

from .conftest import (
    InMemoryTaskEventStream,
    LongRunningAgent,
    VersionedInMemoryTaskStore,
    wait_for_state,
)


_DSNS = [
    pytest.param(dsn, id=name)
    for name, dsn in (
        ('postgresql', os.environ.get('POSTGRES_TEST_DSN')),
        ('mysql', os.environ.get('MYSQL_TEST_DSN')),
    )
    if dsn
]


def _agent_card() -> AgentCard:
    return AgentCard(
        capabilities=AgentCapabilities(streaming=True, push_notifications=True)
    )


def _message(message_id: str, task: Task | None = None) -> Message:
    msg = Message(
        message_id=message_id,
        role=Role.ROLE_USER,
        parts=[Part(text='hello')],
    )
    if task is not None:
        msg.task_id = task.id
        msg.context_id = task.context_id
    return msg


def _event_generation(event: object) -> int:
    assert isinstance(
        event,
        Task
        | TaskStatusUpdateEvent
        | TaskArtifactUpdateEvent
        | TaskMessageUpdateEvent,
    )
    return event.generation


class _RecordingPlugin(TaskObserverPlugin):
    """Records every TaskEventInfo emitted by TaskManager / remote cancel."""

    name = 'recording'

    def __init__(self) -> None:
        self.task_generations: list[int] = []
        self.event_generations: list[int] = []

    async def on_task_event(self, info: TaskEventInfo) -> None:
        self.task_generations.append(info.task.generation)
        if info.event is not None and not isinstance(info.event, Message):
            self.event_generations.append(_event_generation(info.event))


class _RecordingPushSender(PushNotificationSender):
    """Records the generation of every push payload."""

    def __init__(self) -> None:
        self.generations: list[int] = []

    async def send_notification(
        self, task_id: str, event: PushNotificationEvent
    ) -> None:
        del task_id
        self.generations.append(_event_generation(event))


class _TwoTurnGatedAgent(AgentExecutor):
    """Turn 1 asks for input; turn 2 waits on `release`, adds artifact, completes."""

    def __init__(self) -> None:
        self.working = asyncio.Event()
        self.release = asyncio.Event()

    async def execute(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        task = context.current_task
        if task is None:
            task = new_task_from_user_message(context.message)
            await event_queue.enqueue_event(task)
            await TaskUpdater(
                event_queue, task.id, task.context_id
            ).requires_input()
            return
        updater = TaskUpdater(event_queue, task.id, task.context_id)
        await updater.start_work()
        self.working.set()
        await self.release.wait()
        await updater.add_artifact([Part(text='done')])
        await updater.complete()

    async def cancel(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        pass


def _task(
    task_id: str,
    *,
    context_id: str = 'ctx-1',
    state: TaskState = TaskState.TASK_STATE_WORKING,
    generation: int = 0,
) -> Task:
    return Task(
        id=task_id,
        context_id=context_id,
        status=TaskStatus(state=state),
        generation=generation,
    )


async def _collect(agen: AsyncIterator[object]) -> list[object]:
    return [ev async for ev in agen]


async def _column_names(engine: AsyncEngine, table_name: str) -> set[str]:
    async with engine.connect() as conn:
        cols = await conn.run_sync(
            lambda sync_conn: inspect(sync_conn).get_columns(table_name)
        )
    return {col['name'].lower() for col in cols}


async def _drop_generation_column(engine: AsyncEngine, table_name: str) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            text(f'ALTER TABLE {table_name} DROP COLUMN generation')
        )


def _assert_no_timeline_fields(task: Task) -> None:
    """No field of the timeline feature, on the task or its artifacts."""
    assert not task.timeline
    assert not task.HasField('created_at')
    assert not task.HasField('updated_at')
    for artifact in task.artifacts:
        assert artifact.start_generation == 0
        assert artifact.end_generation == 0
        assert not artifact.HasField('updated_at')
        assert artifact.role == Role.ROLE_UNSPECIFIED


def _assert_payload_without_timeline_fields(payload: object) -> None:
    if isinstance(payload, Task):
        _assert_no_timeline_fields(payload)
    elif isinstance(payload, TaskArtifactUpdateEvent):
        assert payload.artifact.start_generation == 0
        assert payload.artifact.end_generation == 0
        assert not payload.artifact.HasField('updated_at')
        assert payload.artifact.role == Role.ROLE_UNSPECIFIED


def _migration_warnings(
    records: list[logging.LogRecord],
) -> list[logging.LogRecord]:
    return [
        rec
        for rec in records
        if rec.levelno == logging.WARNING and '4e8b1f6a2c9d' in rec.getMessage()
    ]


@contextlib.asynccontextmanager
async def _engine_for(
    dsn: str,
    *,
    drop: tuple[str, ...] = (),
    create_all: bool = False,
    models: tuple[type, ...] = (),
    wal: bool = False,
) -> AsyncGenerator[AsyncEngine, None]:
    engine = create_async_engine(dsn)
    if wal and dsn.startswith('sqlite'):

        @event.listens_for(engine.sync_engine, 'connect')
        def _sqlite_pragmas(dbapi_conn: Any, _record: object) -> None:
            cursor = dbapi_conn.cursor()
            cursor.execute('PRAGMA journal_mode=WAL')
            cursor.execute('PRAGMA busy_timeout=5000')
            cursor.close()

    try:
        if create_all or models:
            tables = (
                [
                    t
                    for model in models
                    for t in class_mapper(model).tables
                    if isinstance(t, Table)
                ]
                if models
                else None
            )
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all, tables=tables)
        for table in drop:
            await _drop_generation_column(engine, table)
        yield engine
    finally:
        await engine.dispose()


class _UntrackedStore(InMemoryTaskStore):
    def __init__(
        self,
        *,
        tracks_generations: bool = False,
        tracks_timeline: bool = False,
    ) -> None:
        super().__init__()
        self._tracks_generations = tracks_generations
        self._tracks_timeline = tracks_timeline

    @property
    def tracks_generations(self) -> bool:
        return self._tracks_generations

    @property
    def tracks_timeline(self) -> bool:
        return self._tracks_generations and self._tracks_timeline


@contextlib.asynccontextmanager
async def _open_handler(
    store: TaskStore | VersionedTaskStore,
    agent: AgentExecutor,
    *,
    stream: TaskEventStream | None = None,
    push_sender: PushNotificationSender | None = None,
    plugin: TaskObserverPlugin | None = None,
    work_queue: WorkQueue | None = None,
    long_poll_timeout: float = 30.0,
) -> AsyncGenerator[DefaultRequestHandlerV2, None]:
    handler = DefaultRequestHandlerV2(
        agent_executor=agent,
        task_store=store,
        agent_card=_agent_card(),
        event_stream=stream,
        push_sender=push_sender,
        plugins=SequentialPluginManager(plugin) if plugin is not None else None,
        work_queue=work_queue,
        long_poll_timeout=long_poll_timeout,
    )
    if work_queue is not None:
        await work_queue.start()
    try:
        yield handler
    finally:
        await handler.aclose()


async def _logged_payloads(engine: AsyncEngine) -> list[object]:
    async with engine.connect() as conn:
        rows = (
            await conn.execute(text('SELECT event_data FROM task_events'))
        ).all()
    payloads: list[object] = []
    for (raw,) in rows:
        sr = StreamResponse()
        sr.ParseFromString(raw)
        which = sr.WhichOneof('payload')
        assert which is not None
        payloads.append(getattr(sr, which))
    return payloads


@pytest_asyncio.fixture(params=['sqlite', *_DSNS])
async def db_dsn(request, tmp_path) -> AsyncGenerator[str, None]:
    """Yields a fresh database DSN and cleans up default tables afterwards."""
    dsn = (
        f'sqlite+aiosqlite:///{tmp_path / "no_gen.db"}'
        if request.param == 'sqlite'
        else request.param
    )
    engine = create_async_engine(dsn)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    try:
        yield dsn
    finally:
        with contextlib.suppress(Exception):
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.drop_all)
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_database_task_store_without_generation_column(
    db_dsn: str, caplog: pytest.LogCaptureFixture
) -> None:
    """DatabaseTaskStore serves all operations with generation=0 and warns once."""
    async with _engine_for(db_dsn, drop=('tasks',)) as engine:
        assert 'generation' not in await _column_names(engine, 'tasks')
        store = DatabaseTaskStore(engine=engine, create_table=True)
        agent = _TwoTurnGatedAgent()
        plugin, push_sender = _RecordingPlugin(), _RecordingPushSender()
        ctx = ServerCallContext()

        with caplog.at_level(logging.WARNING):
            async with _open_handler(
                store, agent, push_sender=push_sender, plugin=plugin
            ) as handler:
                task = await handler.on_message_send(
                    SendMessageRequest(message=_message('m1')), ctx
                )
                assert isinstance(task, Task)
                assert task.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
                assert task.generation == 0
                assert store.tracks_generations is False

                agent.release.set()
                streamed = await _collect(
                    handler.on_message_send_stream(
                        SendMessageRequest(message=_message('m2', task)), ctx
                    )
                )
                assert streamed and all(
                    _event_generation(ev) == 0 for ev in streamed
                )

                fetched = await handler.on_get_task(
                    GetTaskRequest(id=task.id), ctx
                )
                assert fetched is not None
                assert fetched.status.state == TaskState.TASK_STATE_COMPLETED
                assert fetched.generation == 0
                _assert_no_timeline_fields(fetched)
                assert store.tracks_timeline is False

                task2 = await handler.on_message_send(
                    SendMessageRequest(message=_message('m3')), ctx
                )
                assert isinstance(task2, Task) and task2.generation == 0
                canceled = await handler.on_cancel_task(
                    CancelTaskRequest(id=task2.id), ctx
                )
                assert canceled is not None
                assert canceled.status.state == TaskState.TASK_STATE_CANCELED
                assert canceled.generation == 0
                _assert_no_timeline_fields(canceled)

                page1 = await handler.on_list_tasks(
                    ListTasksRequest(page_size=1), ctx
                )
                assert len(page1.tasks) == 1 and page1.tasks[0].generation == 0
                assert page1.next_page_token
                page2 = await handler.on_list_tasks(
                    ListTasksRequest(
                        page_size=1, page_token=page1.next_page_token
                    ),
                    ctx,
                )
                assert len(page2.tasks) == 1 and page2.tasks[0].generation == 0

                await store.delete(task2.id, ctx)
                assert await store.get(task2.id, ctx) is None

        assert 'generation' not in await _column_names(engine, 'tasks')
        assert plugin.task_generations and all(
            g == 0 for g in plugin.task_generations
        )
        assert plugin.event_generations and all(
            g == 0 for g in plugin.event_generations
        )
        assert push_sender.generations and all(
            g == 0 for g in push_sender.generations
        )

        warnings = _migration_warnings(caplog.records)
        assert len(warnings) == 1
        msg = warnings[0].getMessage()
        assert (
            "'tasks'" in msg
            and 'a2a-db upgrade' in msg
            and '4e8b1f6a2c9d' in msg
        )


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_versioned_store_and_stream_without_generation_column(
    db_dsn: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Cluster store + event stream serve all operations with generation=0."""
    async with (
        _engine_for(db_dsn, drop=('tasks', 'task_events')) as engine_a,
        _engine_for(db_dsn) as engine_b,
    ):
        store_a = VersionedDatabaseTaskStore(engine=engine_a, create_table=True)
        stream_a = DatabaseTaskEventStream(
            engine=engine_a, create_table=True, poll_interval_s=0.02
        )
        store_b = VersionedDatabaseTaskStore(
            engine=engine_b, create_table=False
        )
        stream_b = DatabaseTaskEventStream(
            engine=engine_b, create_table=False, poll_interval_s=0.02
        )
        agent_a, cancel_agent = _TwoTurnGatedAgent(), LongRunningAgent()
        plugin_a, plugin_b = _RecordingPlugin(), _RecordingPlugin()
        push_a = _RecordingPushSender()
        ctx = ServerCallContext()

        with caplog.at_level(logging.WARNING):
            async with (
                _open_handler(
                    store_a,
                    agent_a,
                    stream=stream_a,
                    push_sender=push_a,
                    plugin=plugin_a,
                ) as replica_a,
                _open_handler(
                    store_b, cancel_agent, stream=stream_b, plugin=plugin_b
                ) as replica_b,
            ):
                # 1. New task on fresh replica A.
                task = await replica_a.on_message_send(
                    SendMessageRequest(message=_message('c1')), ctx
                )
                assert isinstance(task, Task) and task.generation == 0
                assert store_a.tracks_generations is False

                # 2. Follow-up on replica A, cross-replica subscribe on replica B.
                follow_up = asyncio.create_task(
                    replica_a.on_message_send(
                        SendMessageRequest(message=_message('c2', task)), ctx
                    )
                )
                await asyncio.wait_for(agent_a.working.wait(), timeout=5)
                await wait_for_state(
                    store_a, task.id, TaskState.TASK_STATE_WORKING, ctx
                )

                sub_gen = replica_b.on_subscribe_to_task(
                    SubscribeToTaskRequest(id=task.id), ctx
                )
                async with contextlib.aclosing(sub_gen):
                    first_ev = await asyncio.wait_for(
                        sub_gen.__anext__(), timeout=5
                    )
                    agent_a.release.set()
                    rest_ev = await asyncio.wait_for(
                        _collect(sub_gen), timeout=10
                    )
                sub_events = [first_ev, *rest_ev]

                done = await asyncio.wait_for(follow_up, timeout=10)
                assert isinstance(done, Task) and done.generation == 0
                assert done.status.state == TaskState.TASK_STATE_COMPLETED
                _assert_no_timeline_fields(done)
                assert store_a.tracks_timeline is False
                assert sub_events and all(
                    _event_generation(ev) == 0 for ev in sub_events
                )
                assert store_b.tracks_generations is False
                assert stream_b.tracks_generations is False

                # 3. Cross-replica cancel: replica B runs task, replica A cancels.
                run_b = asyncio.create_task(
                    replica_b.on_message_send(
                        SendMessageRequest(message=_message('c3')), ctx
                    )
                )
                await asyncio.wait_for(cancel_agent.working.wait(), timeout=5)
                running: list[Task] = []
                for _ in range(100):
                    listed = await replica_a.on_list_tasks(
                        ListTasksRequest(), ctx
                    )
                    assert all(t.generation == 0 for t in listed.tasks)
                    running = [
                        t
                        for t in listed.tasks
                        if t.status.state == TaskState.TASK_STATE_WORKING
                    ]
                    if running:
                        break
                    await asyncio.sleep(0.02)
                assert len(running) == 1
                canceled = await replica_a.on_cancel_task(
                    CancelTaskRequest(id=running[0].id), ctx
                )
                assert canceled is not None and canceled.generation == 0
                assert canceled.status.state == TaskState.TASK_STATE_CANCELED
                _assert_no_timeline_fields(canceled)
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(run_b, timeout=5)

                # 4. GetTask and Delete.
                fetched = await replica_b.on_get_task(
                    GetTaskRequest(id=running[0].id), ctx
                )
                assert fetched is not None and fetched.generation == 0
                await store_a.delete(running[0].id, ctx)
                assert await store_b.get(running[0].id, ctx) is None

        payloads = await _logged_payloads(engine_a)
        assert payloads
        for payload in payloads:
            if not isinstance(payload, Message):
                assert _event_generation(payload) == 0
            _assert_payload_without_timeline_fields(payload)

        assert 'generation' not in await _column_names(engine_a, 'tasks')
        assert 'generation' not in await _column_names(engine_a, 'task_events')
        assert plugin_a.task_generations and all(
            g == 0 for g in plugin_a.task_generations
        )
        assert all(g == 0 for g in plugin_a.event_generations)
        assert plugin_b.task_generations and all(
            g == 0 for g in plugin_b.task_generations
        )
        assert push_a.generations and all(g == 0 for g in push_a.generations)

        # store_a, store_b, and stream_b warn once; stream_a only published (no-op).
        warnings = _migration_warnings(caplog.records)
        assert len(warnings) == 3
        store_warnings = [
            w for w in warnings if w.name.endswith('database_task_store')
        ]
        stream_warnings = [
            w for w in warnings if w.name.endswith('database_event_stream')
        ]
        assert len(store_warnings) == 2 and len(stream_warnings) == 1
        for w in store_warnings:
            msg = w.getMessage()
            assert "'tasks'" in msg and "'task_events'" in msg
            assert 'a2a-db upgrade' in msg
        stream_msg = stream_warnings[0].getMessage()
        assert "'task_events'" in stream_msg and 'a2a-db upgrade' in stream_msg

        uninit_stream = DatabaseTaskEventStream(
            engine=engine_b, create_table=False
        )
        assert uninit_stream.tracks_generations is True
        async with contextlib.aclosing(
            uninit_stream.subscribe_after_generation(
                task.id, after_generation=1, context=ctx
            )
        ) as gen:
            with pytest.raises(NotImplementedError):
                await gen.__anext__()
        assert uninit_stream.tracks_generations is False


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_custom_table_names_without_generation_column(
    db_dsn: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Custom table names are detected, served with generation=0, and named in warnings."""
    suffix = uuid.uuid4().hex[:8]
    plain_tasks = f'custom_plain_tasks_{suffix}'
    ver_tasks = f'custom_ver_tasks_{suffix}'
    ver_events = f'custom_ver_events_{suffix}'
    ver_versions = f'custom_ver_versions_{suffix}'
    stream_events = f'custom_stream_events_{suffix}'

    async with _engine_for(db_dsn) as engine:
        plain_store = DatabaseTaskStore(
            engine=engine, create_table=False, table_name=plain_tasks
        )
        versioned_store = VersionedDatabaseTaskStore(
            engine=engine,
            create_table=False,
            table_name=ver_tasks,
            event_table_name=ver_events,
            version_table_name=ver_versions,
        )
        stream = DatabaseTaskEventStream(
            engine=engine,
            create_table=False,
            table_name=stream_events,
            poll_interval_s=0.02,
        )
        custom_tables = [
            t
            for model in (
                plain_store.task_model,
                versioned_store._db.task_model,
                versioned_store._event_model,
                versioned_store._version_model,
                stream._event_model,
            )
            for t in class_mapper(model).tables
            if isinstance(t, Table)
        ]
        try:
            async with engine.begin() as conn:
                await conn.run_sync(
                    Base.metadata.drop_all, tables=custom_tables
                )
                await conn.run_sync(
                    Base.metadata.create_all, tables=custom_tables
                )
            for table in (plain_tasks, ver_tasks, ver_events, stream_events):
                await _drop_generation_column(engine, table)

            ctx = ServerCallContext()
            with caplog.at_level(logging.WARNING):
                await plain_store.save(_task('ct-1', generation=3), ctx)
                got = await plain_store.get('ct-1', ctx)
                assert got is not None and got.generation == 0
                assert plain_store.tracks_generations is False
                await plain_store.delete('ct-1', ctx)

                async with _open_handler(
                    versioned_store, _TwoTurnGatedAgent()
                ) as handler:
                    created = await handler.on_message_send(
                        SendMessageRequest(message=_message('cm1')), ctx
                    )
                    assert isinstance(created, Task) and created.generation == 0
                    assert versioned_store.tracks_generations is False

                seeded_ev = TaskStatusUpdateEvent(
                    task_id='stream-custom-1',
                    context_id='ctx-s',
                    status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
                    generation=7,
                )
                async with engine.begin() as conn:
                    await conn.execute(
                        insert(stream._event_model).values(
                            task_id='stream-custom-1',
                            owner=resolve_user_scope(ctx),
                            task_version=1,
                            event_data=to_stream_response(
                                seeded_ev
                            ).SerializeToString(),
                        )
                    )
                await stream.initialize()
                assert stream.tracks_generations is False
                replayed: list[int] = []
                async for ve in stream.subscribe(
                    'stream-custom-1', after=TaskVersion.MISSING, context=ctx
                ):
                    replayed.append(_event_generation(ve.event))
                    break
                assert replayed == [0]

            msgs = [w.getMessage() for w in _migration_warnings(caplog.records)]
            assert len(msgs) == 3
            assert any(
                f"'{plain_tasks}'" in m and ver_events not in m for m in msgs
            )
            assert any(
                f"'{ver_tasks}'" in m and f"'{ver_events}'" in m for m in msgs
            )
            assert any(
                f"'{stream_events}'" in m and ver_tasks not in m for m in msgs
            )
        finally:
            with contextlib.suppress(Exception):
                async with engine.begin() as conn:
                    await conn.run_sync(
                        Base.metadata.drop_all, tables=custom_tables
                    )


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize('missing_table', ['tasks', 'task_events'])
async def test_mixed_schema_treats_generation_as_untracked(
    db_dsn: str, missing_table: str, caplog: pytest.LogCaptureFixture
) -> None:
    """When only one of tasks or task_events has generation, disable everywhere."""
    ctx = ServerCallContext()
    async with _engine_for(db_dsn) as engine:
        if missing_table == 'task_events':
            seed_id = 'pre-seeded'
            await DatabaseTaskStore(engine=engine, create_table=False).save(
                _task(seed_id, context_id='ctx-seed', generation=9), ctx
            )
        else:
            seed_id = 'pre-seeded-mixed'
            seed_task = _task(seed_id, context_id='ctx-seed', generation=3)
            await VersionedDatabaseTaskStore(
                engine=engine, create_table=False
            ).save(
                seed_task,
                event=seed_task,
                prev=None,
                prev_version=TaskVersion.MISSING,
                context=ctx,
            )
            owner = resolve_user_scope(ctx)
            rows = [
                {
                    'task_id': seed_id,
                    'owner': owner,
                    'task_version': version,
                    'generation': gen,
                    'event_data': to_stream_response(
                        TaskStatusUpdateEvent(
                            task_id=seed_id,
                            context_id='ctx-seed',
                            status=TaskStatus(state=state),
                            generation=gen,
                        )
                    ).SerializeToString(),
                }
                for version, gen, state in (
                    (2, 4, TaskState.TASK_STATE_WORKING),
                    (3, 5, TaskState.TASK_STATE_COMPLETED),
                )
            ]
            async with engine.begin() as conn:
                await conn.execute(insert(TaskEventModel).values(rows))

        await _drop_generation_column(engine, missing_table)

        store = VersionedDatabaseTaskStore(engine=engine, create_table=False)
        stream = DatabaseTaskEventStream(
            engine=engine, create_table=False, poll_interval_s=0.02
        )
        plugin = _RecordingPlugin()
        with caplog.at_level(logging.WARNING):
            async with _open_handler(
                store, _TwoTurnGatedAgent(), stream=stream, plugin=plugin
            ) as handler:
                seeded = await handler.on_get_task(
                    GetTaskRequest(id=seed_id), ctx
                )
                assert seeded is not None and seeded.generation == 0
                assert store.tracks_generations is False

                if missing_table == 'tasks':
                    # Pre-existing non-zero event rows must also surface as 0,
                    # whether last_seen_generation is unset or set.
                    for req in (
                        SubscribeToTaskRequest(id=seed_id),
                        SubscribeToTaskRequest(
                            id=seed_id, last_seen_generation=1
                        ),
                    ):
                        sub_events = await asyncio.wait_for(
                            _collect(handler.on_subscribe_to_task(req, ctx)),
                            timeout=10,
                        )
                        assert isinstance(sub_events[0], Task)
                        assert [_event_generation(ev) for ev in sub_events] == [
                            0,
                            0,
                            0,
                        ]

                task = await handler.on_message_send(
                    SendMessageRequest(message=_message('mm1')), ctx
                )
                assert isinstance(task, Task) and task.generation == 0

        assert plugin.task_generations and all(
            g == 0 for g in plugin.task_generations
        )
        assert all(g == 0 for g in plugin.event_generations)

        store_warnings = [
            w
            for w in _migration_warnings(caplog.records)
            if w.name.endswith('database_task_store')
        ]
        assert len(store_warnings) == 1
        other_table = 'task_events' if missing_table == 'tasks' else 'tasks'
        msg = store_warnings[0].getMessage()
        assert f"'{missing_table}'" in msg and f"'{other_table}'" not in msg


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_new_instance_tracks_generations_after_column_added(
    db_dsn: str, caplog: pytest.LogCaptureFixture
) -> None:
    """After adding the generation column, fresh store/stream instances track again."""
    ctx = ServerCallContext()
    async with _engine_for(db_dsn, drop=('tasks', 'task_events')) as engine:
        old_store = VersionedDatabaseTaskStore(
            engine=engine, create_table=False
        )
        old_stream = DatabaseTaskEventStream(
            engine=engine, create_table=False, poll_interval_s=0.02
        )
        await old_store.initialize()
        await old_stream.initialize()
        assert old_store.tracks_generations is False
        assert old_stream.tracks_generations is False

        async with engine.begin() as conn:
            await conn.execute(
                text('ALTER TABLE tasks ADD COLUMN generation BIGINT')
            )
            await conn.execute(
                text('ALTER TABLE task_events ADD COLUMN generation BIGINT')
            )

        caplog.clear()
        with caplog.at_level(logging.WARNING):
            new_plain = DatabaseTaskStore(engine=engine, create_table=False)
            await new_plain.save(_task('plain-1', generation=2), ctx)
            got_plain = await new_plain.get('plain-1', ctx)
            assert new_plain.tracks_generations is True
            assert got_plain is not None and got_plain.generation == 2

            new_store = VersionedDatabaseTaskStore(
                engine=engine, create_table=False
            )
            t1 = _task('ver-1', generation=2)
            v1 = await new_store.save(
                t1,
                event=t1,
                prev=None,
                prev_version=TaskVersion.MISSING,
                context=ctx,
            )
            t2 = _task(
                'ver-1', state=TaskState.TASK_STATE_COMPLETED, generation=3
            )
            ev2 = TaskStatusUpdateEvent(
                task_id='ver-1',
                context_id='ctx-1',
                status=TaskStatus(state=TaskState.TASK_STATE_COMPLETED),
                generation=3,
            )
            await new_store.save(
                t2, event=ev2, prev=t1, prev_version=v1, context=ctx
            )
            got_ver = await new_store.get('ver-1', ctx)
            assert new_store.tracks_generations is True
            assert got_ver is not None and got_ver.task.generation == 3

            new_stream = DatabaseTaskEventStream(
                engine=engine, create_table=False, poll_interval_s=0.02
            )
            replayed: list[int] = []
            async for ve in new_stream.subscribe(
                'ver-1', after=TaskVersion.MISSING, context=ctx
            ):
                replayed.append(_event_generation(ve.event))
                if len(replayed) == 2:
                    break
            assert new_stream.tracks_generations is True
            assert replayed == [2, 3]

        assert _migration_warnings(caplog.records) == []


def _create_pre_migration_tables(db_path: Path) -> None:
    import sqlite3

    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TABLE tasks (
            id VARCHAR(36) PRIMARY KEY,
            context_id VARCHAR(36) NOT NULL,
            kind VARCHAR(16) NOT NULL,
            status TEXT,
            artifacts TEXT,
            history TEXT,
            metadata TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE push_notification_configs (
            task_id VARCHAR(36),
            config_id VARCHAR(255),
            config_data BLOB NOT NULL,
            PRIMARY KEY (task_id, config_id)
        )
        """
    )
    conn.commit()
    conn.close()


def _upgrade(async_url: str, revision: str) -> None:
    from a2a.a2a_db_cli import run_migrations

    with (
        patch('logging.basicConfig'),
        patch('logging.config.fileConfig'),
        patch(
            'sys.argv',
            ['a2a-db', '--database-url', async_url, 'upgrade', revision],
        ),
    ):
        run_migrations()


@pytest.mark.timeout(30)
def test_timeline_columns_missing_then_added_by_alembic_upgrade(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A table at b5e3d1c8a2f7 works untracked; 4e8b1f6a2c9d backfills and enables tracking."""
    pytest.importorskip('alembic', reason='Alembic required for migration test')

    db_path = tmp_path / 'timeline_upgrade.db'
    async_url = f'sqlite+aiosqlite:///{db_path}'
    _create_pre_migration_tables(db_path)
    _upgrade(async_url, 'b5e3d1c8a2f7')

    async def _run_before() -> Task:
        async with _engine_for(async_url) as engine:
            store = VersionedDatabaseTaskStore(
                engine=engine, create_table=False
            )
            stream = DatabaseTaskEventStream(
                engine=engine, create_table=False, poll_interval_s=0.02
            )
            async with _open_handler(
                store, _TwoTurnGatedAgent(), stream=stream
            ) as handler:
                task = await handler.on_message_send(
                    SendMessageRequest(message=_message('pre-1')),
                    ServerCallContext(),
                )
            assert isinstance(task, Task)
            assert task.generation == 0
            _assert_no_timeline_fields(task)
            assert store.tracks_generations is False
            assert store.tracks_timeline is False
            assert store.as_task_store.tracks_timeline is False
            assert (
                LegacyTaskStoreAdapter(store.as_task_store).tracks_timeline
                is False
            )
            payloads = await _logged_payloads(engine)
            assert payloads
            for payload in payloads:
                assert _event_generation(payload) == 0
                _assert_payload_without_timeline_fields(payload)
                if isinstance(payload, TaskStatusUpdateEvent):
                    assert payload.HasField('timestamp')
            return task

    caplog.clear()
    with caplog.at_level(logging.WARNING):
        pre_task = asyncio.run(_run_before())
    assert len(_migration_warnings(caplog.records)) == 1

    _upgrade(async_url, '4e8b1f6a2c9d')

    async def _run_after() -> None:
        async with _engine_for(async_url) as engine:
            store = VersionedDatabaseTaskStore(
                engine=engine, create_table=False
            )
            stream = DatabaseTaskEventStream(
                engine=engine, create_table=False, poll_interval_s=0.02
            )
            agent = _TwoTurnGatedAgent()
            agent.release.set()
            ctx = ServerCallContext()
            async with _open_handler(store, agent, stream=stream) as handler:
                # Existing task was backfilled to generation 2 by the migration.
                fetched = await handler.on_get_task(
                    GetTaskRequest(id=pre_task.id), ctx
                )
                assert fetched is not None
                assert store.tracks_generations is True
                assert store.tracks_timeline is True
                assert fetched.generation == 2

                # Follow-up continues incrementing from the backfilled generation.
                done = await handler.on_message_send(
                    SendMessageRequest(message=_message('post-2', fetched)), ctx
                )
                assert isinstance(done, Task)
                assert done.generation == 6
                assert [
                    (e.generation, e.WhichOneof('entry')) for e in done.timeline
                ] == [(3, 'message'), (4, 'status'), (6, 'status')]
                assert done.artifacts
                assert done.artifacts[0].start_generation == 5
                assert done.artifacts[0].end_generation == 5
                assert done.artifacts[0].HasField('updated_at')
                assert done.artifacts[0].role == Role.ROLE_AGENT
                assert done.updated_at == done.timeline[-1].timestamp

                fresh = await handler.on_message_send(
                    SendMessageRequest(message=_message('post-new')), ctx
                )
                assert isinstance(fresh, Task)
                assert fresh.generation == 2
                assert fresh.HasField('created_at')
                assert fresh.updated_at == fresh.timeline[-1].timestamp
                assert [
                    (e.generation, e.WhichOneof('entry'))
                    for e in fresh.timeline
                ] == [(1, 'message'), (2, 'status')]

    caplog.clear()
    with caplog.at_level(logging.WARNING):
        asyncio.run(_run_after())
    assert _migration_warnings(caplog.records) == []


@pytest.mark.asyncio
@pytest.mark.timeout(20)
async def test_detection_runs_once_not_per_request(tmp_path) -> None:
    """Column detection happens once at initialize(), not per request."""
    dsn = f'sqlite+aiosqlite:///{tmp_path / "once.db"}'
    async with _engine_for(
        dsn, create_all=True, drop=('tasks', 'task_events')
    ) as engine:
        store = VersionedDatabaseTaskStore(engine=engine, create_table=False)
        stream = DatabaseTaskEventStream(
            engine=engine, create_table=False, poll_interval_s=0.02
        )
        ctx = ServerCallContext()
        calls: list[tuple[str, str, str | None]] = []

        def spy(
            sync_conn: Connection,
            table_name: str,
            column_name: str,
            schema: str | None = None,
        ) -> bool | None:
            calls.append((table_name, column_name, schema))
            return _table_has_column(sync_conn, table_name, column_name, schema)

        with (
            patch(
                'a2a.server.tasks.database_task_store._table_has_column',
                side_effect=spy,
            ),
            patch(
                'a2a.server.cluster.database_task_store._table_has_column',
                side_effect=spy,
            ),
            patch(
                'a2a.server.cluster.database_event_stream._table_has_column',
                side_effect=spy,
            ),
        ):
            for i in range(2):
                t = _task(f't-{i}')
                await store.save(
                    t,
                    event=t,
                    prev=None,
                    prev_version=TaskVersion.MISSING,
                    context=ctx,
                )
                await store.get(t.id, ctx)
                await store.list(ListTasksRequest(), ctx)

            await stream.initialize()
            await stream.initialize()

        assert calls == [
            ('tasks', 'generation', None),
            ('task_events', 'generation', None),
            ('task_events', 'generation', None),
        ]


@pytest.mark.asyncio
async def test_custom_subclasses_keep_working_and_get_generations() -> None:
    """Base TaskStore/VersionedTaskStore default to True; TaskEventStream to False."""

    class _CustomTaskStore(TaskStore):
        async def save(self, task: Task, context: ServerCallContext) -> None:
            raise NotImplementedError

        async def get(
            self, task_id: str, context: ServerCallContext
        ) -> Task | None:
            raise NotImplementedError

        async def list(
            self, params: ListTasksRequest, context: ServerCallContext
        ) -> ListTasksResponse:
            raise NotImplementedError

        async def delete(
            self, task_id: str, context: ServerCallContext
        ) -> None:
            raise NotImplementedError

    class _CustomVersionedStore(VersionedTaskStore):
        async def save(
            self,
            task: Task,
            *,
            event: TaskEvent | None,
            prev: Task | None,
            prev_version: TaskVersion,
            context: ServerCallContext,
        ) -> TaskVersion:
            raise NotImplementedError

        async def get(
            self, task_id: str, context: ServerCallContext
        ) -> StoredTask | None:
            raise NotImplementedError

        async def list(
            self, params: ListTasksRequest, context: ServerCallContext
        ) -> ListTasksResponse:
            raise NotImplementedError

        async def delete(
            self, task_id: str, context: ServerCallContext
        ) -> None:
            raise NotImplementedError

    class _CustomStream(TaskEventStream):
        async def publish(self, task_id: str, event: VersionedEvent) -> None:
            return

        def subscribe(
            self, task_id: str, *, after: TaskVersion
        ) -> AsyncGenerator[VersionedEvent, None]:
            raise NotImplementedError

        async def destroy(self, task_id: str) -> None:
            raise NotImplementedError

    custom_store = _CustomTaskStore()
    custom_versioned = _CustomVersionedStore()
    custom_stream = _CustomStream()

    assert custom_store.tracks_generations is True
    assert LegacyTaskStoreAdapter(custom_store).tracks_generations is True
    assert custom_versioned.tracks_generations is True
    assert custom_stream.tracks_generations is False

    async with _open_handler(
        InMemoryTaskStore(), _TwoTurnGatedAgent(), stream=custom_stream
    ) as handler:
        task = await handler.on_message_send(
            SendMessageRequest(message=_message('cs1')), ServerCallContext()
        )
        assert isinstance(task, Task) and task.generation == 2


def _task_column_specs(model: type) -> dict[str, tuple]:
    def _column_spec(col) -> tuple:  # noqa: ANN001
        default_spec = (
            (type(col.default), col.default.arg)
            if col.default is not None
            else None
        )
        server_default_spec = (
            (type(col.server_default), col.server_default.arg)
            if col.server_default is not None
            else None
        )
        return (
            type(col.type),
            repr(col.type),
            col.nullable,
            col.primary_key,
            default_spec,
            server_default_spec,
        )

    return {
        col.name: _column_spec(col)
        for col in class_mapper(model).local_table.columns
    }


_A2A_1_1_TASK_COLUMNS = ('generation', 'timeline', 'created_at', 'updated_at')


def test_legacy_task_model_matches_task_model_without_generation() -> None:
    """The pre-migration task model stays in column parity with TaskModel minus A2A 1.1 columns."""
    task_cols = _task_column_specs(TaskModel)
    omitted = set(_A2A_1_1_TASK_COLUMNS)
    assert omitted <= set(task_cols)
    for table_name, schema in (('tasks', None), ('custom_tasks', 'alt')):
        legacy_model = _get_legacy_task_model(table_name, schema=schema)
        assert legacy_model is _get_legacy_task_model(table_name, schema=schema)
        assert class_mapper(legacy_model).local_table.schema == schema
        assert _task_column_specs(legacy_model) == {
            name: spec
            for name, spec in task_cols.items()
            if name not in omitted
        }
        assert {
            attr.key for attr in class_mapper(legacy_model).column_attrs
        } == {
            attr.key for attr in class_mapper(TaskModel).column_attrs
        } - omitted
        row = legacy_model()
        assert row.generation is None
        assert row.timeline is None
        assert row.created_at is None
        assert row.updated_at is None


@pytest.mark.asyncio
@pytest.mark.timeout(20)
async def test_legacy_handler_and_proxy_store_first_request_without_column(
    tmp_path,
) -> None:
    """LegacyRequestHandler stamps generation 0 on the first request, even via a proxy store."""

    class _ProxyTaskStore(TaskStore):
        def __init__(self, wrapped: TaskStore) -> None:
            self._wrapped = wrapped

        @property
        def tracks_generations(self) -> bool:
            return self._wrapped.tracks_generations

        async def save(self, task: Task, context: ServerCallContext) -> None:
            await self._wrapped.save(task, context)

        async def get(
            self, task_id: str, context: ServerCallContext
        ) -> Task | None:
            return await self._wrapped.get(task_id, context)

        async def list(
            self, params: ListTasksRequest, context: ServerCallContext
        ) -> ListTasksResponse:
            return await self._wrapped.list(params, context)

        async def delete(
            self, task_id: str, context: ServerCallContext
        ) -> None:
            await self._wrapped.delete(task_id, context)

    dsn = f'sqlite+aiosqlite:///{tmp_path / "legacy_first.db"}'
    ctx = ServerCallContext()
    async with _engine_for(dsn, create_all=True, drop=('tasks',)) as engine:
        unary_inner = DatabaseTaskStore(engine=engine, create_table=False)
        unary_handler = LegacyRequestHandler(
            agent_executor=_TwoTurnGatedAgent(),
            task_store=_ProxyTaskStore(unary_inner),
            agent_card=_agent_card(),
        )
        unary_task = await unary_handler.on_message_send(
            SendMessageRequest(message=_message('leg-u1')), ctx
        )
        assert isinstance(unary_task, Task) and unary_task.generation == 0
        assert unary_inner.tracks_generations is False

        stream_inner = DatabaseTaskStore(engine=engine, create_table=False)
        stream_handler = LegacyRequestHandler(
            agent_executor=_TwoTurnGatedAgent(),
            task_store=_ProxyTaskStore(stream_inner),
            agent_card=_agent_card(),
        )
        events = await _collect(
            stream_handler.on_message_send_stream(
                SendMessageRequest(message=_message('leg-p1')), ctx
            )
        )
        assert [_event_generation(ev) for ev in events] == [0, 0]
        assert stream_inner.tracks_generations is False


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize('with_generation', [False, True])
async def test_late_table_creation_with_create_table_false(
    db_dsn: str, with_generation: bool, caplog: pytest.LogCaptureFixture
) -> None:
    """create_table=False defers detection until tables exist, then inspects once."""
    engine = create_async_engine(db_dsn)
    ctx = ServerCallContext()
    try:
        # Start with no tables in the database.
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)

        plain_store = DatabaseTaskStore(engine=engine, create_table=False)
        versioned_store = VersionedDatabaseTaskStore(
            engine=engine, create_table=False
        )
        stream = DatabaseTaskEventStream(
            engine=engine, create_table=False, poll_interval_s=0.02
        )

        with caplog.at_level(logging.WARNING):
            # Calling initialize() before tables exist does not latch or warn.
            await plain_store.initialize()
            await versioned_store.initialize()
            await stream.initialize()
            assert _migration_warnings(caplog.records) == []

            # Provision the tables externally.
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            if not with_generation:
                await _drop_generation_column(engine, 'tasks')
                await _drop_generation_column(engine, 'task_events')

            # Subsequent operations now detect the actual schema once.
            task = Task(
                id='late-t1',
                context_id='ctx-late',
                status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
                generation=3,
            )
            await plain_store.save(task, ctx)
            got_plain = await plain_store.get('late-t1', ctx)
            assert got_plain is not None
            assert plain_store.tracks_generations is with_generation
            assert got_plain.generation == (3 if with_generation else 0)

            task2 = Task(
                id='late-t2',
                context_id='ctx-late',
                status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
                generation=4,
            )
            await versioned_store.save(
                task2,
                event=task2,
                prev=None,
                prev_version=TaskVersion.MISSING,
                context=ctx,
            )
            got_ver = await versioned_store.get('late-t2', ctx)
            assert got_ver is not None
            assert versioned_store.tracks_generations is with_generation
            assert got_ver.task.generation == (4 if with_generation else 0)

            await stream.initialize()
            assert stream.tracks_generations is with_generation

            # Repeated calls after provisioning do not emit extra warnings.
            await plain_store.initialize()
            await versioned_store.initialize()
            await stream.initialize()

        warnings = _migration_warnings(caplog.records)
        if with_generation:
            assert warnings == []
        else:
            assert len(warnings) == 3
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.timeout(20)
@pytest.mark.parametrize('present_table', ['tasks', 'task_events'])
async def test_versioned_store_partial_provisioning_without_generation_column(
    tmp_path, present_table: str, caplog: pytest.LogCaptureFixture
) -> None:
    """When one table lacks generation and the other is absent, tracking turns off at once."""
    present_model, absent_model = (
        (TaskModel, TaskEventModel)
        if present_table == 'tasks'
        else (TaskEventModel, TaskModel)
    )
    dsn = f'sqlite+aiosqlite:///{tmp_path / f"partial_{present_table}.db"}'
    ctx = ServerCallContext()
    async with _engine_for(
        dsn,
        models=(present_model, TaskVersionModel),
        drop=(present_table,),
    ) as engine:
        if present_table == 'tasks':
            await DatabaseTaskStore(engine=engine, create_table=False).save(
                _task(
                    'partial-1',
                    context_id='ctx-p',
                    state=TaskState.TASK_STATE_INPUT_REQUIRED,
                ),
                ctx,
            )

        caplog.clear()
        vstore = VersionedDatabaseTaskStore(engine=engine, create_table=False)
        with caplog.at_level(logging.WARNING):
            if present_table == 'tasks':
                got = await vstore.get('partial-1', ctx)
                assert got is not None and got.task.generation == 0
            else:
                await vstore.initialize()

            assert vstore.tracks_generations is False
            assert vstore.as_task_store.tracks_generations is False
            assert vstore._initialized is False
            warnings = _migration_warnings(caplog.records)
            assert len(warnings) == 1
            assert f"'{present_table}'" in warnings[0].getMessage()

            # Re-initializing while the other table is absent does not warn again.
            await vstore.initialize()
            assert vstore._initialized is False
            assert len(_migration_warnings(caplog.records)) == 1

            # Once the absent table appears (even with generation), init finishes untracked.
            async with engine.begin() as conn:
                await conn.run_sync(
                    Base.metadata.create_all, tables=[absent_model.__table__]
                )
            await vstore.initialize()
            assert vstore._initialized is True
            assert vstore.tracks_generations is False
            assert vstore.as_task_store.tracks_generations is False
            assert len(_migration_warnings(caplog.records)) == 1


@pytest.mark.asyncio
@pytest.mark.timeout(20)
async def test_table_has_column_case_sensitivity_by_dialect(
    db_dsn: str,
) -> None:
    """SQLite and MySQL match column names case-insensitively; PostgreSQL matches exactly."""
    engine = create_async_engine(db_dsn)
    ctx = ServerCallContext()
    try:
        await _drop_generation_column(engine, 'tasks')
        dialect = engine.dialect.name
        if dialect == 'postgresql':
            # Quoted uppercase "GENERATION" is distinct from unquoted generation.
            async with engine.begin() as conn:
                await conn.execute(
                    text('ALTER TABLE tasks ADD COLUMN "GENERATION" BIGINT')
                )
                assert (
                    await conn.run_sync(
                        _table_has_column, 'tasks', 'generation'
                    )
                    is False
                )
                assert (
                    await conn.run_sync(
                        _table_has_column, 'tasks', 'GENERATION'
                    )
                    is True
                )
        else:
            # SQLite and MySQL treat unquoted column names case-insensitively.
            async with engine.begin() as conn:
                await conn.execute(
                    text('ALTER TABLE tasks ADD COLUMN GENERATION BIGINT')
                )
                assert (
                    await conn.run_sync(
                        _table_has_column, 'tasks', 'generation'
                    )
                    is True
                )
            store = DatabaseTaskStore(engine=engine, create_table=False)
            await store.save(
                Task(
                    id='upper-col-1',
                    context_id='ctx-uc',
                    status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
                    generation=3,
                ),
                ctx,
            )
            got = await store.get('upper-col-1', ctx)
            assert got is not None
            assert store.tracks_generations is True
            assert got.generation == 3
    finally:
        await engine.dispose()


def test_table_has_column_unknown_dialect_defaults_to_exact() -> None:
    """Unknown dialects default to exact column-name matching."""
    from types import SimpleNamespace

    fake_conn = SimpleNamespace(dialect=SimpleNamespace(name='otherdb'))
    fake_inspector = SimpleNamespace(
        has_table=lambda _t, schema=None: True,
        get_columns=lambda _t, schema=None: [{'name': 'GENERATION'}],
    )
    with patch('a2a.server.models.inspect', return_value=fake_inspector):
        assert _table_has_column(fake_conn, 'tasks', 'generation') is False  # type: ignore[arg-type]
        assert _table_has_column(fake_conn, 'tasks', 'GENERATION') is True  # type: ignore[arg-type]


_LEGACY_ARTIFACT_KEYS = {
    'artifactId',
    'name',
    'description',
    'parts',
    'metadata',
    'extensions',
}


def _timeline_task(task_id: str) -> Task:
    """A task carrying every field of the timeline feature."""
    return Task(
        id=task_id,
        context_id='ctx',
        status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
        generation=3,
        created_at={'seconds': 1_000},
        updated_at={'seconds': 2_000},
        timeline=[{'generation': 1, 'message': _message(f'{task_id}-m')}],
        artifacts=[
            Artifact(
                artifact_id='a-1',
                parts=[Part(text='x')],
                start_generation=2,
                end_generation=3,
                updated_at={'seconds': 2_000},
                role=Role.ROLE_AGENT,
            )
        ],
    )


async def _drop_a2a_1_1_columns(
    engine: AsyncEngine,
    *,
    tasks_table: str = 'tasks',
    events_table: str | None = None,
) -> None:
    async with engine.begin() as conn:
        for column in _A2A_1_1_TASK_COLUMNS:
            await conn.execute(
                text(f'ALTER TABLE {tasks_table} DROP COLUMN {column}')
            )
        if events_table is not None:
            await conn.execute(
                text(f'ALTER TABLE {events_table} DROP COLUMN generation')
            )


@pytest.mark.asyncio
@pytest.mark.timeout(20)
@pytest.mark.parametrize('with_columns', [True, False])
async def test_conversion_hooks_disable_timeline_tracking(
    tmp_path: Path, with_columns: bool, caplog: pytest.LogCaptureFixture
) -> None:
    """With a conversion hook the store tracks no timeline, columns or not."""
    dsn = f'sqlite+aiosqlite:///{tmp_path / "conv_hooks.db"}'
    ctx = ServerCallContext()
    seen: list[Task] = []
    seen_model_attrs: dict[str, object] = {}

    def _to_model(task: Task, owner: str) -> TaskModel:
        copy = Task()
        copy.CopyFrom(task)
        seen.append(copy)
        return TaskModel(
            id=task.id,
            context_id=task.context_id,
            kind='task',
            owner=owner,
            status=MessageToDict(task.status),
            artifacts=[MessageToDict(a) for a in task.artifacts],
            history=[],
            protocol_version='1.0',
        )

    def _to_core(model: TaskModel) -> Task:
        # A hook that returns every field, as a custom format might.
        seen_model_attrs['generation'] = model.generation
        seen_model_attrs['timeline'] = model.timeline
        seen_model_attrs['created_at'] = model.created_at
        seen_model_attrs['updated_at'] = model.updated_at
        task = _timeline_task(model.id)
        task.context_id = model.context_id
        return task

    async with _engine_for(dsn, create_all=True) as engine:
        if not with_columns:
            await _drop_a2a_1_1_columns(engine)
        with caplog.at_level(logging.INFO):
            store = DatabaseTaskStore(
                engine=engine,
                create_table=False,
                core_to_model_conversion=_to_model,
                model_to_core_conversion=_to_core,
            )
        assert any(
            'custom model conversion' in rec.getMessage()
            for rec in caplog.records
            if rec.levelno == logging.INFO
        )
        caller_task = _timeline_task('conv-1')
        caller_task.generation = 5
        await store.save(caller_task, ctx)
        assert caller_task.generation == 5
        got = await store.get('conv-1', ctx)

        assert store.tracks_generations is with_columns
        assert store.tracks_timeline is False
        [hooked] = seen
        _assert_no_timeline_fields(hooked)
        assert hooked.generation == (5 if with_columns else 0)
        assert got is not None
        _assert_no_timeline_fields(got)
        assert got.generation == (3 if with_columns else 0)
        if not with_columns:
            assert seen_model_attrs == {
                'generation': None,
                'timeline': None,
                'created_at': None,
                'updated_at': None,
            }

        # Compat round-trip: core_to_model_conversion alone exercises
        # compat_task_model_to_core on read and preserves caller immutability.
        compat_gens: list[int] = []

        def _spy_compat(task: Task, owner: str) -> TaskModel:
            compat_gens.append(task.generation)
            return core_to_compat_task_model(task, owner)

        compat_store = DatabaseTaskStore(
            engine=engine,
            create_table=False,
            core_to_model_conversion=_spy_compat,
        )
        assert compat_store.tracks_timeline is False
        tm = TaskManager(
            task_store=compat_store,
            context=ctx,
            task_id=None,
            context_id=None,
            initial_message=None,
        )
        saved = await tm.save_task_event(_task('conv-compat-tm'))
        assert saved is not None
        assert compat_gens == [1 if with_columns else 0]
        assert saved.generation == (1 if with_columns else 0)

        compat_caller = _task('conv-compat-direct', generation=5)
        await compat_store.save(compat_caller, ctx)
        assert compat_caller.generation == 5
        assert compat_gens[-1] == (5 if with_columns else 0)
        got_compat = await compat_store.get('conv-compat-direct', ctx)
        assert got_compat is not None
        assert got_compat.generation == (5 if with_columns else 0)
        _assert_no_timeline_fields(got_compat)

        assert (
            DatabaseTaskStore(
                engine=engine, model_to_core_conversion=_to_core
            ).tracks_timeline
            is False
        )


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_compat_conversion_custom_table_without_generation_column(
    db_dsn: str,
) -> None:
    """v0.3 conversion writes and updates a custom table without 1.1 columns."""
    table_name = f'custom_v03_tasks_{uuid.uuid4().hex[:8]}'
    task_id, ctx = 'v03-custom-no-gen', ServerCallContext()
    async with _engine_for(db_dsn) as engine:
        store = DatabaseTaskStore(
            engine=engine,
            create_table=False,
            table_name=table_name,
            core_to_model_conversion=core_to_compat_task_model,
            model_to_core_conversion=compat_task_model_to_core,
        )
        table = Base.metadata.tables[table_name]
        try:
            async with engine.begin() as conn:
                await conn.run_sync(table.create)
            await _drop_a2a_1_1_columns(engine, tasks_table=table_name)
            legacy = _get_legacy_task_model(table_name)

            await store.save(_task(task_id, generation=3), ctx)
            async with store.async_session_maker() as session:
                row = await session.get(legacy, task_id)
                assert row is not None and row.status['state'] == 'working'
                assert await session.get(TaskModel, task_id) is None

            done = TaskState.TASK_STATE_COMPLETED
            await store.save(_task(task_id, state=done, generation=5), ctx)
            got = await store.get(task_id, ctx)
            assert got is not None and got.status.state == done
            assert got.generation == 0 and not store.tracks_generations
            _assert_no_timeline_fields(got)

            assert await _column_names(engine, table_name) == {
                c.name for c in class_mapper(legacy).local_table.columns
            }
            async with store.async_session_maker() as session:
                row = await session.get(legacy, task_id)
                assert row is not None and row.protocol_version == '0.3'
                assert row.kind == 'task' and row.status['state'] == 'completed'
                assert await session.get(TaskModel, task_id) is None
        finally:
            with contextlib.suppress(Exception):
                async with engine.begin() as conn:
                    await conn.run_sync(table.drop, checkfirst=True)
            Base.metadata.remove(table)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_non_default_schema_and_case_sensitive_column_on_postgresql(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Detection honors non-default PostgreSQL schemas across DB stores and stream."""
    pg_dsn = os.environ.get('POSTGRES_TEST_DSN')
    if not pg_dsn:
        pytest.skip('POSTGRES_TEST_DSN not set')

    schema_name = f'a2a_alt_{uuid.uuid4().hex[:8]}'

    class _AltBase(DeclarativeBase):
        pass

    _AltBase.metadata.schema = schema_name
    alt_task_model = create_task_model('tasks', _AltBase)
    alt_event_model = create_task_event_model('task_events', _AltBase)
    alt_version_model = create_task_version_model('task_versions', _AltBase)

    engine = create_async_engine(pg_dsn)
    ctx = ServerCallContext()
    try:
        async with engine.begin() as conn:
            await conn.execute(text(f'CREATE SCHEMA {schema_name}'))
            await conn.run_sync(_AltBase.metadata.create_all)
            for table in ('tasks', 'task_events'):
                await conn.execute(
                    text(
                        f'ALTER TABLE {schema_name}.{table} DROP COLUMN generation'
                    )
                )
            assert (
                await conn.run_sync(
                    _table_has_column, 'tasks', 'generation', schema_name
                )
                is False
            )

        store = DatabaseTaskStore(engine=engine, create_table=False)
        store.task_model = alt_task_model  # type: ignore[assignment]
        store._query_model = alt_task_model

        vstore = VersionedDatabaseTaskStore(engine=engine, create_table=False)
        vstore._db.task_model = alt_task_model  # type: ignore[assignment]
        vstore._db._query_model = alt_task_model
        vstore._event_model = alt_event_model  # type: ignore[assignment]
        vstore._version_model = alt_version_model  # type: ignore[assignment]

        stream = DatabaseTaskEventStream(
            engine=engine, create_table=False, poll_interval_s=0.02
        )
        stream._event_model = alt_event_model  # type: ignore[assignment]

        with caplog.at_level(logging.WARNING):
            await store.save(
                _task('pg-schema-1', context_id='ctx-pg', generation=2), ctx
            )
            got = await store.get('pg-schema-1', ctx)
            assert got is not None and got.generation == 0
            assert store.tracks_generations is False

            t2 = _task('pg-schema-2', context_id='ctx-pg', generation=3)
            await vstore.save(
                t2,
                event=t2,
                prev=None,
                prev_version=TaskVersion.MISSING,
                context=ctx,
            )
            got_v = await vstore.get('pg-schema-2', ctx)
            assert got_v is not None and got_v.task.generation == 0
            assert vstore.tracks_generations is False

            await stream.initialize()
            assert stream.tracks_generations is False

        assert len(_migration_warnings(caplog.records)) == 3
    finally:
        with contextlib.suppress(Exception):
            async with engine.begin() as conn:
                await conn.execute(
                    text(f'DROP SCHEMA IF EXISTS {schema_name} CASCADE')
                )
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.timeout(10)
async def test_long_poll_get_task_returns_immediately_without_generation_column() -> (
    None
):
    """GetTask with current_generation returns immediately when untracked."""
    store = _UntrackedStore()
    ctx = ServerCallContext(protocol_version='1.1')
    await store.save(
        _task('lp-1', state=TaskState.TASK_STATE_INPUT_REQUIRED), ctx
    )
    async with _open_handler(
        store, _TwoTurnGatedAgent(), long_poll_timeout=10.0
    ) as handler:
        for current_gen in (0, 5):
            fetched = await asyncio.wait_for(
                handler.on_get_task(
                    GetTaskRequest(id='lp-1', current_generation=current_gen),
                    ctx,
                ),
                timeout=2.0,
            )
            assert fetched is not None
            assert fetched.id == 'lp-1'
            assert fetched.generation == 0


@pytest.mark.asyncio
@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    ('exc', 'expect_warning'),
    [
        pytest.param(
            NotImplementedError('no generation column'),
            False,
            id='not_implemented',
        ),
        pytest.param(
            RuntimeError('stream watch exploded'),
            True,
            id='runtime_error',
        ),
    ],
)
async def test_long_poll_tolerates_stream_watch_errors_and_logs_unexpected(
    exc: Exception,
    expect_warning: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Long-poll ignores NotImplementedError and logs unexpected watch errors."""

    class _FailingWatchStream(InMemoryTaskEventStream):
        def __init__(self) -> None:
            super().__init__()
            self.called = asyncio.Event()

        @property
        def tracks_generations(self) -> bool:
            return True

        def subscribe_after_generation(
            self,
            task_id: str,
            *,
            after_generation: int,
            context: ServerCallContext | None = None,
        ) -> AsyncGenerator[VersionedEvent, None]:
            del task_id, after_generation, context

            async def _gen() -> AsyncGenerator[VersionedEvent, None]:
                if False:
                    yield VersionedEvent(Task(), TaskVersion.MISSING)
                self.called.set()
                raise exc

            return _gen()

    store = InMemoryTaskStore()
    stream = _FailingWatchStream()
    ctx = ServerCallContext(protocol_version='1.1')
    await store.save(
        _task('we-1', state=TaskState.TASK_STATE_INPUT_REQUIRED, generation=1),
        ctx,
    )
    with caplog.at_level(logging.WARNING):
        async with _open_handler(
            store, _TwoTurnGatedAgent(), stream=stream, long_poll_timeout=0.1
        ) as handler:
            res = await handler.on_get_task(
                GetTaskRequest(id='we-1', current_generation=1), ctx
            )
    assert stream.called.is_set()
    assert res is not None and res.id == 'we-1'
    watch_warnings = [
        rec
        for rec in caplog.records
        if rec.levelno == logging.WARNING and 'we-1' in rec.getMessage()
    ]
    assert len(watch_warnings) == int(expect_warning)


@pytest.mark.asyncio
@pytest.mark.timeout(10)
async def test_if_generation_match_without_generation_column() -> None:
    """Follow-ups with ifGenerationMatch fail with UnsupportedOperationError when untracked."""
    store = _UntrackedStore()
    agent = _TwoTurnGatedAgent()
    ctx = ServerCallContext()
    task = _task('igm-1', state=TaskState.TASK_STATE_INPUT_REQUIRED)
    await store.save(task, ctx)
    match = 'generation is not tracked.*migration'
    async with _open_handler(store, agent) as handler:
        for expected_gen in (0, 1):
            req = SendMessageRequest(
                message=_message(f'igm-rej-{expected_gen}', task),
                configuration=SendMessageConfiguration(
                    if_generation_match=expected_gen
                ),
            )
            with pytest.raises(UnsupportedOperationError, match=match):
                await handler.on_message_send(req, ctx)

        stream_req = SendMessageRequest(
            message=_message('igm-stream-rej', task),
            configuration=SendMessageConfiguration(if_generation_match=0),
        )
        with pytest.raises(UnsupportedOperationError, match=match):
            await _collect(handler.on_message_send_stream(stream_req, ctx))

        still = await handler.on_get_task(GetTaskRequest(id=task.id), ctx)
        assert still is not None and not still.history
        assert still.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
        assert still.generation == 0

        agent.release.set()
        done = await handler.on_message_send(
            SendMessageRequest(message=_message('igm-ok', task)), ctx
        )
        assert isinstance(done, Task) and done.generation == 0
        assert done.status.state == TaskState.TASK_STATE_COMPLETED


@pytest.mark.asyncio
@pytest.mark.timeout(10)
async def test_subscribe_with_last_seen_generation_opens_with_snapshot_without_column() -> (
    None
):
    """SubscribeToTask with last_seen_generation opens with a Task snapshot."""
    store = _UntrackedStore()
    stream = InMemoryTaskEventStream()
    agent = _TwoTurnGatedAgent()
    ctx = ServerCallContext()
    async with _open_handler(store, agent, stream=stream) as handler:
        task = await handler.on_message_send(
            SendMessageRequest(message=_message('sub-1')), ctx
        )
        assert isinstance(task, Task) and task.generation == 0

        follow_up = asyncio.create_task(
            handler.on_message_send(
                SendMessageRequest(message=_message('sub-2', task)), ctx
            )
        )
        await asyncio.wait_for(agent.working.wait(), timeout=5)
        await wait_for_state(
            LegacyTaskStoreAdapter(store),
            task.id,
            TaskState.TASK_STATE_WORKING,
            ctx,
        )

        gens = [
            handler.on_subscribe_to_task(
                SubscribeToTaskRequest(id=task.id, last_seen_generation=g), ctx
            )
            for g in (1, 0)
        ]
        async with contextlib.aclosing(gens[0]), contextlib.aclosing(gens[1]):
            firsts = [
                await asyncio.wait_for(gen.__anext__(), timeout=5)
                for gen in gens
            ]
            agent.release.set()
            await asyncio.wait_for(follow_up, timeout=5)
            streams = [
                [first, *await asyncio.wait_for(_collect(gen), timeout=5)]
                for first, gen in zip(firsts, gens, strict=True)
            ]

    for events in streams:
        assert events and isinstance(events[0], Task)
        assert all(_event_generation(ev) == 0 for ev in events)


@pytest.mark.asyncio
@pytest.mark.timeout(10)
@pytest.mark.parametrize('yield_first', [False, True])
async def test_subscribe_after_generation_propagates_not_implemented_after_first_event(
    yield_first: bool,
) -> None:
    """NotImplementedError falls back before the first event and propagates after."""

    class _NotImplementedStream(InMemoryTaskEventStream):
        def __init__(self) -> None:
            super().__init__()
            self.calls = 0

        @property
        def tracks_generations(self) -> bool:
            return True

        async def publish(
            self,
            task_id: str,
            event: VersionedEvent,
            context: ServerCallContext | None = None,
        ) -> None:
            del context
            await super().publish(task_id, event)

        def subscribe(
            self,
            task_id: str,
            *,
            after: TaskVersion,
            context: ServerCallContext | None = None,
        ) -> AsyncGenerator[VersionedEvent, None]:
            del context
            return super().subscribe(task_id, after=after)

        def subscribe_after_generation(
            self,
            task_id: str,
            *,
            after_generation: int,
            context: ServerCallContext | None = None,
        ) -> AsyncGenerator[VersionedEvent, None]:
            del after_generation, context

            async def _gen() -> AsyncGenerator[VersionedEvent, None]:
                self.calls += 1
                if yield_first:
                    yield VersionedEvent(
                        TaskStatusUpdateEvent(
                            task_id=task_id,
                            context_id='ctx-1',
                            status=TaskStatus(
                                state=TaskState.TASK_STATE_WORKING
                            ),
                            generation=2,
                        ),
                        TaskVersion(2),
                    )
                raise NotImplementedError('raised after first event')

            return _gen()

    store = InMemoryTaskStore()
    stream = _NotImplementedStream()
    ctx = ServerCallContext()
    if not yield_first:
        async with (
            _open_handler(store, _TwoTurnGatedAgent(), stream=stream) as local,
            _open_handler(store, _TwoTurnGatedAgent(), stream=stream) as remote,
        ):
            created = await local.on_message_send(
                SendMessageRequest(message=_message('ni-1')), ctx
            )
            assert isinstance(created, Task) and created.generation == 2
            for handler in (local, remote):
                sub = handler.on_subscribe_to_task(
                    SubscribeToTaskRequest(
                        id=created.id, last_seen_generation=1
                    ),
                    ctx,
                )
                async with contextlib.aclosing(sub):
                    first = await asyncio.wait_for(sub.__anext__(), timeout=5)
                assert isinstance(first, Task)
                assert first.id == created.id
                assert first.generation == created.generation
        assert stream.calls == 2
        return

    await store.save(_task('t-after-first', generation=2), ctx)
    async with _open_handler(
        store, _TwoTurnGatedAgent(), stream=stream
    ) as handler:
        received: list[object] = []
        with pytest.raises(
            NotImplementedError, match='raised after first event'
        ):
            async for event in handler.on_subscribe_to_task(
                SubscribeToTaskRequest(
                    id='t-after-first', last_seen_generation=1
                ),
                ctx,
            ):
                received.append(event)
        assert stream.calls == 1
        assert len(received) == 1
        assert isinstance(received[0], TaskStatusUpdateEvent)


class _LiveReadingAgent(AgentExecutor):
    """Agent that accepts live inputs while working and emits an artifact on finish."""

    @property
    def supports_live_input(self) -> bool:
        return True

    def __init__(self) -> None:
        self.seen: list[str] = []
        self.reading = asyncio.Event()

    async def execute(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        assert context.message is not None
        if context.current_task is None:
            await event_queue.enqueue_event(
                new_task_from_user_message(context.message)
            )
        updater = TaskUpdater(
            event_queue,
            str(context.task_id or ''),
            str(context.context_id or ''),
        )
        text = context.get_user_input()
        self.seen.append(text)
        await updater.start_work()
        if text == 'read':
            self.reading.set()
            async for item in context.inputs:
                part_text = item.message.parts[0].text
                self.seen.append(part_text)
                if part_text == 'done':
                    break
        if text == 'finish':
            await updater.add_artifact(
                [Part(text='result')], artifact_id='art-1'
            )
            await updater.complete()
            return
        await updater.requires_input()

    async def cancel(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        del context, event_queue


def _live_msg(
    text: str,
    message_id: str,
    task_id: str = '',
    *,
    if_generation_match: int | None = None,
) -> SendMessageRequest:
    msg = Message(
        role=Role.ROLE_USER,
        message_id=message_id,
        parts=[Part(text=text)],
    )
    if task_id:
        msg.task_id = task_id
    req = SendMessageRequest(message=msg)
    if if_generation_match is not None:
        req.configuration.CopyFrom(
            SendMessageConfiguration(if_generation_match=if_generation_match)
        )
    return req


class _LiveDriver:
    """Drives `DefaultRequestHandlerV2.on_send_live_message` with an async uplink."""

    def __init__(
        self,
        handler: DefaultRequestHandlerV2,
        first: StreamRequest,
        context: ServerCallContext,
    ) -> None:
        self.events: list[TaskEvent | StreamError] = []
        self._requests: asyncio.Queue[StreamRequest | None] = asyncio.Queue()
        self._requests.put_nowait(first)
        self._changed = asyncio.Event()
        self._task = asyncio.create_task(
            self._read(handler.on_send_live_message(self._uplink(), context))
        )

    async def __aenter__(self) -> '_LiveDriver':
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.close()

    async def _uplink(self) -> AsyncIterator[StreamRequest]:
        while (req := await self._requests.get()) is not None:
            yield req

    async def _read(
        self, stream: AsyncIterator[TaskEvent | StreamError]
    ) -> None:
        try:
            async for event in stream:
                self.events.append(event)
                self._changed.set()
        finally:
            self._changed.set()

    def send(self, req: SendMessageRequest) -> None:
        self._requests.put_nowait(StreamRequest(request=req))

    async def until(
        self,
        predicate: Callable[[TaskEvent | StreamError], bool],
        timeout: float = 15.0,
    ) -> TaskEvent | StreamError:
        async def _wait() -> TaskEvent | StreamError:
            while True:
                for ev in self.events:
                    if predicate(ev):
                        return ev
                if self._task.done():
                    self._task.result()
                    raise AssertionError('Live stream ended before condition')
                self._changed.clear()
                await self._changed.wait()

        return await asyncio.wait_for(_wait(), timeout=timeout)

    async def end(self, timeout: float = 15.0) -> list[TaskEvent | StreamError]:
        await asyncio.wait_for(self._task, timeout=timeout)
        return self.events

    async def close(self) -> None:
        self._task.cancel()
        await asyncio.gather(self._task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_live_stream_stamps_generation_zero_without_column(
    db_dsn: str,
) -> None:
    """Live streams produce and forward generation 0 for all events when the generation column is absent."""
    async with (
        _engine_for(db_dsn, drop=('tasks', 'task_events'), wal=True) as eng_a,
        _engine_for(db_dsn, wal=True) as eng_b,
    ):
        agent_a = _LiveReadingAgent()
        async with (
            _open_handler(
                VersionedDatabaseTaskStore(engine=eng_a, create_table=False),
                agent_a,
                stream=DatabaseTaskEventStream(
                    engine=eng_a, create_table=False, poll_interval_s=0.02
                ),
                work_queue=DatabaseWorkQueue(
                    eng_a,
                    replica_name='live-no-gen-a',
                    create_table=False,
                    poll_interval=0.02,
                ),
            ) as replica_a,
            _open_handler(
                VersionedDatabaseTaskStore(engine=eng_b, create_table=False),
                _LiveReadingAgent(),
                stream=DatabaseTaskEventStream(
                    engine=eng_b, create_table=False, poll_interval_s=0.02
                ),
                work_queue=DatabaseWorkQueue(
                    eng_b,
                    replica_name='live-no-gen-b',
                    create_table=False,
                    poll_interval=0.02,
                ),
            ) as replica_b,
        ):
            ctx = ServerCallContext()
            async with _LiveDriver(
                replica_a,
                StreamRequest(request=_live_msg('read', 'm-1')),
                ctx,
            ) as owner:
                snapshot = await owner.until(lambda e: isinstance(e, Task))
                assert isinstance(snapshot, Task) and snapshot.generation == 0
                await asyncio.wait_for(agent_a.reading.wait(), timeout=10)

                async with _LiveDriver(
                    replica_b,
                    StreamRequest(
                        subscribe=SubscribeToTaskRequest(id=snapshot.id)
                    ),
                    ctx,
                ) as remote:
                    remote_snap = await remote.until(
                        lambda e: isinstance(e, Task)
                    )
                    assert (
                        isinstance(remote_snap, Task)
                        and remote_snap.generation == 0
                    )

                    # Send live input, duplicate it (idempotent), then end the read turn.
                    remote.send(_live_msg('note', 'm-note'))
                    await remote.until(
                        lambda e: (
                            isinstance(e, TaskMessageUpdateEvent)
                            and e.message.message_id == 'm-note'
                        )
                    )
                    remote.send(_live_msg('note', 'm-note'))
                    remote.send(_live_msg('done', 'm-done'))
                    await remote.until(
                        lambda e: (
                            isinstance(e, TaskStatusUpdateEvent)
                            and e.status.state
                            == TaskState.TASK_STATE_INPUT_REQUIRED
                        )
                    )
                    remote.send(_live_msg('finish', 'm-finish'))
                    owner_events = await owner.end()
                    remote_events = await remote.end()

            assert agent_a.seen == ['read', 'note', 'done', 'finish']
            for events in (owner_events, remote_events):
                msg_updates = [
                    e for e in events if isinstance(e, TaskMessageUpdateEvent)
                ]
                assert [e.message.message_id for e in msg_updates] == [
                    'm-note',
                    'm-done',
                    'm-finish',
                ]
                assert any(
                    isinstance(e, TaskArtifactUpdateEvent) for e in events
                )
                assert all(_event_generation(e) == 0 for e in events)


@pytest.mark.asyncio
@pytest.mark.timeout(10)
async def test_live_subscribe_with_last_seen_generation_opens_with_snapshot_without_column() -> (
    None
):
    """Live subscribe with last_seen_generation opens with a snapshot when generation tracking is off."""
    store = _UntrackedStore()
    stream = InMemoryTaskEventStream()
    ctx = ServerCallContext()
    async with _open_handler(
        store, _LiveReadingAgent(), stream=stream
    ) as handler:
        task = await handler.on_message_send(_live_msg('init', 'm-init'), ctx)
        assert isinstance(task, Task) and task.generation == 0

        async with _LiveDriver(
            handler,
            StreamRequest(
                subscribe=SubscribeToTaskRequest(
                    id=task.id, last_seen_generation=1
                )
            ),
            ctx,
        ) as driver:
            first = await driver.until(lambda _e: True)
            assert isinstance(first, Task)
            assert first.id == task.id and first.generation == 0

            driver.send(_live_msg('finish', 'm-fin'))
            events = await driver.end()

        assert isinstance(events[0], Task)
        assert isinstance(events[-1], TaskStatusUpdateEvent)
        assert events[-1].status.state == TaskState.TASK_STATE_COMPLETED
        assert all(_event_generation(e) == 0 for e in events)


@pytest.mark.asyncio
@pytest.mark.timeout(10)
async def test_live_if_generation_match_rejected_without_column() -> None:
    """if_generation_match on a live stream without generation tracking fails with UnsupportedOperationError."""
    store = _UntrackedStore()
    stream = InMemoryTaskEventStream()
    ctx = ServerCallContext()

    async def _one(req: StreamRequest) -> AsyncIterator[StreamRequest]:
        yield req

    async with _open_handler(
        store, _LiveReadingAgent(), stream=stream
    ) as handler:
        task = await handler.on_message_send(_live_msg('init', 'm-init'), ctx)
        assert isinstance(task, Task) and task.generation == 0

        # Opening live request with if_generation_match fails immediately.
        opening_req = _live_msg(
            'bad-open', 'm-bad-open', task_id=task.id, if_generation_match=0
        )
        with pytest.raises(
            UnsupportedOperationError, match='ifGenerationMatch'
        ):
            await _collect(
                handler.on_send_live_message(
                    _one(StreamRequest(request=opening_req)), ctx
                )
            )
        stored = await store.get(task.id, ctx)
        assert stored is not None
        assert [m.message_id for m in stored.history] == ['m-init']

        # Later uplink with if_generation_match yields an in-band StreamError;
        # subsequent uplink without it succeeds.
        async with _LiveDriver(
            handler,
            StreamRequest(subscribe=SubscribeToTaskRequest(id=task.id)),
            ctx,
        ) as driver:
            snap = await driver.until(lambda e: isinstance(e, Task))
            assert isinstance(snap, Task) and snap.generation == 0

            driver.send(
                _live_msg(
                    'bad-up', 'm-bad-up', task_id=task.id, if_generation_match=0
                )
            )
            err = await driver.until(lambda e: isinstance(e, StreamError))
            assert isinstance(err, StreamError)
            assert err.code == 'FAILED_PRECONDITION'
            assert 'ifGenerationMatch' in err.message
            assert err.reference_id == 'm-bad-up'

            stored = await store.get(task.id, ctx)
            assert stored is not None
            assert [m.message_id for m in stored.history] == ['m-init']

            driver.send(_live_msg('finish', 'm-finish'))
            events = await driver.end()

        assert any(
            isinstance(e, TaskStatusUpdateEvent)
            and e.status.state == TaskState.TASK_STATE_COMPLETED
            for e in events
        )
        non_errors = [e for e in events if not isinstance(e, StreamError)]
        assert all(_event_generation(e) == 0 for e in non_errors)


async def _stored_artifact_dicts(engine: AsyncEngine) -> list[dict]:
    import json

    async with engine.connect() as conn:
        rows = (await conn.execute(text('SELECT artifacts FROM tasks'))).all()
    dicts: list[dict] = []
    for (raw,) in rows:
        value = json.loads(raw) if isinstance(raw, str) else raw
        dicts.extend(value or [])
    return dicts


@pytest.mark.parametrize('migrated', [False, True])
@pytest.mark.timeout(30)
def test_untracked_timeline_stores_only_fields_older_releases_read(
    tmp_path: Path, migrated: bool
) -> None:
    """Artifacts JSON, roles, and timeline fields follow schema migration state.

    At release 1.4.0 (`b5e3d1c8a2f7`), both TaskManager and DatabaseTaskStore
    omit timeline fields and artifact `role`. With the timeline columns,
    agent artifacts carry `ROLE_AGENT` and timeline fields across reads,
    artifacts JSON, and event logs.
    """
    db_path = tmp_path / f'timeline_{migrated}.db'
    async_url = f'sqlite+aiosqlite:///{db_path}'
    if not migrated:
        pytest.importorskip(
            'alembic', reason='Alembic required for migration test'
        )
        _create_pre_migration_tables(db_path)
        _upgrade(async_url, 'b5e3d1c8a2f7')

    async def _run() -> None:
        async with _engine_for(async_url, create_all=migrated) as engine:
            store = VersionedDatabaseTaskStore(
                engine=engine, create_table=False
            )
            ctx = ServerCallContext()
            tm = TaskManager(
                task_store=store,
                context=ctx,
                task_id=None,
                context_id=None,
                initial_message=_message('leg-m1'),
            )
            created = Task(
                id='leg-1',
                context_id='ctx',
                status=TaskStatus(state=TaskState.TASK_STATE_SUBMITTED),
                artifacts=[
                    Artifact(
                        artifact_id='a-0',
                        parts=[Part(text='0')],
                        role=Role.ROLE_USER,
                    )
                ],
            )
            await tm.save_task_event(created)
            await tm.save_task_event(
                TaskStatusUpdateEvent(
                    task_id='leg-1',
                    context_id='ctx',
                    status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
                )
            )
            new = TaskArtifactUpdateEvent(
                task_id='leg-1',
                context_id='ctx',
                artifact=Artifact(
                    artifact_id='a-1',
                    parts=[Part(text='x')],
                    role=Role.ROLE_USER,
                ),
            )
            after_new = await tm.save_task_event(new)
            chunk = TaskArtifactUpdateEvent(
                task_id='leg-1',
                context_id='ctx',
                append=True,
                artifact=Artifact(
                    artifact_id='a-1',
                    parts=[Part(text='y')],
                    role=Role.ROLE_AGENT,
                ),
            )
            returned = await tm.save_task_event(chunk)
            assert after_new is not None and returned is not None
            replacement = Task()
            replacement.CopyFrom(returned)
            replacement.artifacts.add(
                artifact_id='a-2', parts=[Part(text='z')], role=Role.ROLE_USER
            )
            await tm.save_task_event(replacement)
            stored = await store.get('leg-1', ctx)
            assert stored is not None

            assert store.tracks_timeline is migrated
            expected_role = (
                Role.ROLE_AGENT if migrated else Role.ROLE_UNSPECIFIED
            )
            for event in (new, chunk):
                assert event.artifact.role == expected_role
            tasks = [created, after_new, returned, replacement, stored.task]
            payloads = await _logged_payloads(engine)
            assert payloads

            if migrated:
                for task in tasks:
                    assert task.artifacts
                    assert task.timeline
                    assert task.HasField('created_at')
                    assert task.HasField('updated_at')
                    for artifact in task.artifacts:
                        assert artifact.role == Role.ROLE_AGENT
                        assert artifact.start_generation > 0
                        assert (
                            artifact.end_generation >= artifact.start_generation
                        )
                        assert artifact.HasField('updated_at')
                dicts = await _stored_artifact_dicts(engine)
                assert len(dicts) == 3
                for artifact in dicts:
                    assert artifact['role'] == 'ROLE_AGENT'
                for payload in payloads:
                    if isinstance(payload, Task):
                        assert all(
                            a.role == Role.ROLE_AGENT for a in payload.artifacts
                        )
                    elif isinstance(payload, TaskArtifactUpdateEvent):
                        assert payload.artifact.role == Role.ROLE_AGENT
            else:
                for task in tasks:
                    _assert_no_timeline_fields(task)
                for payload in payloads:
                    _assert_payload_without_timeline_fields(payload)

                # DatabaseTaskStore.save itself omits role and timeline keys.
                plain = DatabaseTaskStore(engine=engine, create_table=False)
                await plain.save(
                    Task(
                        id='role-direct',
                        context_id='ctx',
                        status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
                        artifacts=[
                            Artifact(
                                artifact_id='a-direct',
                                parts=[Part(text='d')],
                                role=Role.ROLE_USER,
                            )
                        ],
                    ),
                    ctx,
                )
                direct = await plain.get('role-direct', ctx)
                assert direct is not None
                _assert_no_timeline_fields(direct)

                dicts = await _stored_artifact_dicts(engine)
                assert len(dicts) == 4
                for artifact in dicts:
                    assert 'role' not in artifact
                    assert set(artifact) <= _LEGACY_ARTIFACT_KEYS

    asyncio.run(_run())


@pytest.mark.asyncio
@pytest.mark.timeout(20)
async def test_lazy_first_save_on_unmigrated_table(tmp_path) -> None:
    """A first write with no prior read stores none of the timeline fields."""
    dsn = f'sqlite+aiosqlite:///{tmp_path / "lazy.db"}'
    engine = create_async_engine(dsn)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        await _drop_a2a_1_1_columns(engine, events_table='task_events')
        for store in (
            DatabaseTaskStore(engine=engine, create_table=False),
            VersionedDatabaseTaskStore(engine=engine, create_table=False),
        ):
            task_id = f'lazy-{type(store).__name__}'
            tm = TaskManager(
                task_store=store,
                context=ServerCallContext(),
                task_id=None,
                context_id=None,
                initial_message=_message(f'{task_id}-m'),
            )
            saved = await tm.save_task_event(
                Task(
                    id=task_id,
                    context_id='ctx',
                    status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
                    artifacts=[
                        Artifact(artifact_id='a', parts=[Part(text='x')])
                    ],
                )
            )
            assert saved is not None
            assert saved.generation == 0
            assert store.tracks_generations is False
            assert store.tracks_timeline is False
            _assert_no_timeline_fields(saved)
        for artifact in await _stored_artifact_dicts(engine):
            assert set(artifact) <= _LEGACY_ARTIFACT_KEYS
        payloads = await _logged_payloads(engine)
        assert payloads
        for payload in payloads:
            assert _event_generation(payload) == 0
            _assert_payload_without_timeline_fields(payload)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.timeout(20)
async def test_concurrent_save_cleans_own_event_on_lazy_untracked_store() -> (
    None
):
    """Post-save cleanup and plugin hooks use the event captured by that save.

    When a lazy store learns during an awaiting save() that the table lacks the
    1.1 columns and a second concurrent save finishes before the first resumes,
    the first save must still strip untracked fields from its own event and
    deliver that event to plugins.
    """

    class _LazyUntrackedStore(VersionedInMemoryTaskStore):
        def __init__(self) -> None:
            super().__init__()
            self._tracks = True
            self.first_save_entered = asyncio.Event()
            self.allow_first_save_finish = asyncio.Event()
            self._save_calls = 0

        @property
        def tracks_generations(self) -> bool:
            return self._tracks

        @property
        def tracks_timeline(self) -> bool:
            return self._tracks

        async def save(
            self,
            task: Task,
            *,
            event: TaskEvent | None,
            prev: Task | None,
            prev_version: TaskVersion,
            context: ServerCallContext,
        ) -> TaskVersion:
            self._save_calls += 1
            if self._save_calls == 1:
                self._tracks = False
                self.first_save_entered.set()
                await self.allow_first_save_finish.wait()
            return await super().save(
                task,
                event=event,
                prev=prev,
                prev_version=prev_version,
                context=context,
            )

    class _EventCapturingPlugin(TaskObserverPlugin):
        name = 'event-capture'

        def __init__(self) -> None:
            self.events: list[object] = []

        async def on_task_event(self, info: TaskEventInfo) -> None:
            self.events.append(info.event)

    store = _LazyUntrackedStore()
    plugin = _EventCapturingPlugin()
    tm = TaskManager(
        task_store=store,
        context=ServerCallContext(),
        task_id='t-1',
        context_id='c-1',
        initial_message=None,
        plugins=SequentialPluginManager(plugin),
    )

    event1 = TaskArtifactUpdateEvent(
        task_id='t-1',
        context_id='c-1',
        artifact=Artifact(artifact_id='a-1', parts=[Part(text='hello')]),
    )
    event2 = TaskStatusUpdateEvent(
        task_id='t-1',
        context_id='c-1',
        status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
    )

    first_save = asyncio.create_task(tm.save_task_event(event1))
    await store.first_save_entered.wait()
    await tm.save_task_event(event2)
    store.allow_first_save_finish.set()
    await first_save

    assert event1.generation == 0
    _assert_payload_without_timeline_fields(event1)
    assert plugin.events == [event2, event1]


def test_logged_events_are_cleaned_like_written_events() -> None:
    """_logged_event strips untracked fields when clear_generation is set."""
    from a2a.server.cluster.database_event_stream import _logged_event

    raw = to_stream_response(_timeline_task('raw')).SerializeToString()
    parsed = _logged_event(raw, 5, clear_generation=True)
    assert isinstance(parsed, Task)
    assert parsed.generation == 0
    _assert_no_timeline_fields(parsed)

    kept = _logged_event(raw, 5)
    assert isinstance(kept, Task)
    assert kept.generation == 3
    assert kept.timeline


class _FanOutStream(TaskEventStream):
    """Hands the same event objects to every subscriber, like an in-process broker."""

    def __init__(self, events: list[VersionedEvent]) -> None:
        self.events = events

    @property
    def tracks_generations(self) -> bool:
        return True

    async def publish(self, task_id: str, event: VersionedEvent) -> None:
        raise NotImplementedError

    def subscribe(
        self,
        task_id: str,
        *,
        after: TaskVersion,
        context: ServerCallContext | None = None,
    ) -> AsyncGenerator[VersionedEvent, None]:
        del task_id, context

        async def _gen() -> AsyncGenerator[VersionedEvent, None]:
            for versioned in self.events:
                if versioned.version.is_after(after):
                    yield versioned

        return _gen()

    def subscribe_after_generation(
        self,
        task_id: str,
        *,
        after_generation: int,
        context: ServerCallContext | None = None,
    ) -> AsyncGenerator[VersionedEvent, None]:
        del task_id, context

        async def _gen() -> AsyncGenerator[VersionedEvent, None]:
            for versioned in self.events:
                if _event_generation(versioned.event) > after_generation:
                    yield versioned

        return _gen()

    async def destroy(self, task_id: str) -> None:
        pass


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize('tracks_generations', [True, False])
async def test_cleaning_for_one_subscriber_leaves_shared_events_unchanged(
    tracks_generations: bool,
) -> None:
    """Read-side cleaning copies mutated events instead of changing them in place."""
    shared_task = _timeline_task('shared')
    shared_task.generation = 1
    shared_task.status.state = TaskState.TASK_STATE_WORKING
    shared_artifact = TaskArtifactUpdateEvent(
        task_id='shared',
        context_id='ctx',
        generation=2,
        artifact=Artifact(
            artifact_id='a-1',
            parts=[Part(text='x')],
            start_generation=2,
            end_generation=2,
            updated_at={'seconds': 3_000},
        ),
    )
    shared_message = TaskMessageUpdateEvent(
        task_id='shared',
        context_id='ctx',
        generation=3,
        message=Message(message_id='m-2', role=Role.ROLE_USER),
    )
    shared_done = TaskStatusUpdateEvent(
        task_id='shared',
        context_id='ctx',
        generation=4,
        status=TaskStatus(state=TaskState.TASK_STATE_COMPLETED),
        timestamp={'seconds': 4_000},
    )
    shared: list[TaskEvent] = [
        shared_task,
        shared_artifact,
        shared_message,
        shared_done,
    ]
    originals = [type(e).FromString(e.SerializeToString()) for e in shared]
    stream = _FanOutStream(
        [
            VersionedEvent(event=e, version=TaskVersion(n))
            for n, e in enumerate(shared, start=1)
        ]
    )
    store = _UntrackedStore(
        tracks_generations=tracks_generations, tracks_timeline=False
    )
    ctx = ServerCallContext()
    seed = _timeline_task('shared')
    seed.status.state = TaskState.TASK_STATE_WORKING
    await store.save(seed, ctx)

    async with _open_handler(
        store, _TwoTurnGatedAgent(), stream=stream
    ) as handler:
        streams = handler._task_streams
        tailed = await _collect(
            handler._tail_events(
                stream.subscribe('shared', after=TaskVersion.MISSING),
                after=TaskVersion.MISSING,
            )
        )
        # tail_remote_live replays after the stored snapshot's version; the
        # in-memory store reports none, so every log event is newer.
        live_a, live_b = await asyncio.gather(
            _collect(streams.tail_remote_live('shared', ctx)),
            _collect(streams.tail_remote_live('shared', ctx)),
        )
        results: dict[str, tuple[list[object], list[TaskEvent]]] = {
            'tail_events': (
                tailed,
                [shared_task, shared_artifact, shared_done],
            ),
            'tail_remote_live_1': (live_a[1:], shared),
            'tail_remote_live_2': (live_b[1:], shared),
        }
        if tracks_generations:
            results['resume_live'] = (
                await _collect(
                    streams.resume_live_from_generation('shared', 0, ctx)
                ),
                shared,
            )

    for site, (events, expected) in results.items():
        assert len(events) == len(expected), site
        for event, original in zip(events, expected, strict=True):
            _assert_payload_without_timeline_fields(event)
            if tracks_generations:
                assert _event_generation(event) == _event_generation(
                    original
                ), site
                if isinstance(original, Task | TaskArtifactUpdateEvent):
                    assert event is not original, site
                else:
                    assert event is original, site
            else:
                assert event is not original, site
                assert _event_generation(event) == 0, site
        assert isinstance(events[-1], TaskStatusUpdateEvent), site
        assert events[-1].timestamp.seconds == 4_000, site

    if not tracks_generations:
        assert all(
            a is not b for a, b in zip(live_a[1:], live_b[1:], strict=True)
        )
    assert shared == originals


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize('kind', ['plain', 'copying', 'versioned'])
async def test_forwarded_new_task_stream_on_an_untouched_store(
    tmp_path: Path, kind: str
) -> None:
    """A forwarded new task is cleaned although nothing read the store yet."""
    from a2a.server.tasks.copying_task_store import CopyingTaskStoreAdapter

    dsn = f'sqlite+aiosqlite:///{tmp_path / "fwd_new.db"}'
    async with _engine_for(dsn, create_all=True) as engine:
        await _drop_a2a_1_1_columns(engine, events_table='task_events')

        db = DatabaseTaskStore(engine=engine, create_table=False)
        store: TaskStore | VersionedTaskStore = {
            'plain': lambda: db,
            'copying': lambda: CopyingTaskStoreAdapter(db),
            'versioned': lambda: VersionedDatabaseTaskStore(
                engine=engine, create_table=False
            ),
        }[kind]()
        logged = _timeline_task('fwd-new')
        logged.generation = 1
        logged.status.state = TaskState.TASK_STATE_COMPLETED

        async def _fake_turn_events(
            subscription: object,
            admission: object,
            *,
            live: bool = False,
            context: object = None,
        ) -> AsyncGenerator[TaskEvent, None]:
            del subscription, admission, live, context
            yield logged

        with warnings.catch_warnings():
            warnings.simplefilter('ignore')
            async with _open_handler(
                store, _TwoTurnGatedAgent(), stream=_FanOutStream([])
            ) as handler:
                with patch(
                    'a2a.server.request_handlers.default_request_handler_v2._turn_events',
                    _fake_turn_events,
                ):
                    events = await _collect(
                        handler._forwarded_events(
                            'fwd-new',
                            TaskVersion.MISSING,
                            None,
                            ServerCallContext(),
                        )
                    )

        [event] = events
        assert isinstance(event, Task)
        assert store.tracks_generations is False
        assert store.tracks_timeline is False
        _assert_no_timeline_fields(event)
        assert event.generation == 0
        assert logged.timeline


@pytest.mark.asyncio
async def test_tracking_hook_leaves_a_third_party_store_alone() -> None:
    """Tracking hooks and handlers do not call initialize or _ensure_initialized."""
    from unittest.mock import AsyncMock

    from a2a.server.tasks.task_store import ensure_store_tracking_ready

    class _ThirdPartyStore(TaskStore):
        def __init__(self) -> None:
            self._inner = InMemoryTaskStore()
            self._initialized = False
            self.initialize = AsyncMock()
            self.ensure_calls: list[str] = []

        async def _ensure_initialized(self, token: str) -> None:
            self.ensure_calls.append(token)
            self._initialized = bool(token)

        async def save(self, task: Task, context: ServerCallContext) -> None:
            await self._ensure_initialized('ok')
            await self._inner.save(task, context)

        async def get(
            self, task_id: str, context: ServerCallContext
        ) -> Task | None:
            await self._ensure_initialized('ok')
            return await self._inner.get(task_id, context)

        async def list(
            self, params: ListTasksRequest, context: ServerCallContext
        ) -> ListTasksResponse:
            await self._ensure_initialized('ok')
            return await self._inner.list(params, context)

        async def delete(
            self, task_id: str, context: ServerCallContext
        ) -> None:
            await self._ensure_initialized('ok')
            await self._inner.delete(task_id, context)

    store = _ThirdPartyStore()
    await ensure_store_tracking_ready(store)
    await ensure_store_tracking_ready(LegacyTaskStoreAdapter(store))
    store.initialize.assert_not_called()
    assert store.ensure_calls == []

    async with _open_handler(store, _TwoTurnGatedAgent()) as v2_handler:
        v2_stream = await _collect(
            v2_handler.on_message_send_stream(
                SendMessageRequest(message=_message('col-v2')),
                ServerCallContext(),
            )
        )
    assert [_event_generation(ev) for ev in v2_stream] == [1, 2]
    store.initialize.assert_not_called()

    legacy_store = _ThirdPartyStore()
    legacy_handler = LegacyRequestHandler(
        agent_executor=_TwoTurnGatedAgent(),
        task_store=legacy_store,
        agent_card=_agent_card(),
    )
    legacy_stream = await _collect(
        legacy_handler.on_message_send_stream(
            SendMessageRequest(message=_message('col-leg')),
            ServerCallContext(),
        )
    )
    assert [_event_generation(ev) for ev in legacy_stream] == [1, 2]
    legacy_store.initialize.assert_not_called()


@pytest.mark.asyncio
async def test_tracking_hook_needs_no_database_modules() -> None:
    """Preparing tracking on an in-memory store imports no database module."""
    import sys

    from a2a.server.tasks.task_store import ensure_store_tracking_ready

    handler = DefaultRequestHandlerV2(
        agent_executor=_TwoTurnGatedAgent(),
        task_store=InMemoryTaskStore(),
        agent_card=_agent_card(),
    )
    blocked = {
        'a2a.server.cluster.database_task_store': None,
        'a2a.server.tasks.database_task_store': None,
    }
    try:
        with patch.dict(sys.modules, blocked):
            await ensure_store_tracking_ready(handler._versioned_store)  # noqa: SLF001
    finally:
        await handler.aclose()
