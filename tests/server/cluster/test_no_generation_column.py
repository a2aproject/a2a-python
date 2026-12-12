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

from collections.abc import AsyncGenerator, AsyncIterator
from unittest.mock import patch

import pytest
import pytest_asyncio


pytest.importorskip('sqlalchemy', reason='Database tests require SQLAlchemy')

from a2a.compat.v0_3.model_conversions import core_to_compat_task_model
from a2a.helpers.proto_helpers import new_task_from_user_message
from a2a.plugins.base import TaskObserverPlugin
from a2a.plugins.manager import SequentialPluginManager
from a2a.plugins.types import TaskEventInfo
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.cluster import (
    DatabaseTaskEventStream,
    LegacyTaskStoreAdapter,
    StoredTask,
    TaskEventStream,
    TaskVersion,
    VersionedDatabaseTaskStore,
    VersionedEvent,
    VersionedTaskStore,
)
from a2a.server.context import ServerCallContext
from a2a.server.events import EventQueue
from a2a.server.events.event_queue import StoredEvent
from a2a.server.models import (
    _TIMELINE_COLUMNS,
    Base,
    TaskEventModel,
    TaskModel,
    _get_legacy_task_model,
    _table_has_column,
    _table_has_columns,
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
    SendMessageRequest,
    StreamResponse,
    SubscribeToTaskRequest,
    Task,
    TaskArtifactUpdateEvent,
    TaskMessageUpdateEvent,
    TaskState,
    TaskStatus,
    TaskStatusUpdateEvent,
)
from a2a.utils.proto_utils import to_stream_response
from google.protobuf.json_format import MessageToDict
from sqlalchemy import Table, insert, inspect, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.orm import DeclarativeBase, class_mapper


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


class _CancelableAgent(AgentExecutor):
    """Enters WORKING and waits until cancelled."""

    def __init__(self) -> None:
        self.working = asyncio.Event()
        self.task_id: str | None = None

    async def execute(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        task = new_task_from_user_message(context.message)
        self.task_id = task.id
        await event_queue.enqueue_event(task)
        updater = TaskUpdater(event_queue, task.id, task.context_id)
        await updater.start_work()
        self.working.set()
        try:
            for _ in range(200):
                await asyncio.sleep(0.05)
                await updater.update_status(TaskState.TASK_STATE_WORKING)
        except asyncio.CancelledError:
            raise

    async def cancel(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        pass


async def _collect(agen: AsyncIterator[object]) -> list[object]:
    return [ev async for ev in agen]


async def _wait_for_state(
    store: VersionedTaskStore,
    task_id: str,
    state: TaskState,
    ctx: ServerCallContext,
) -> None:
    for _ in range(100):
        stored = await store.get(task_id, ctx)
        if stored is not None and stored.task.status.state == state:
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f'Task {task_id} did not reach {state}')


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
    """Without `generation`, nothing of the timeline feature is stored."""
    assert not task.timeline
    assert not task.HasField('created_at')
    assert not task.HasField('updated_at')
    for artifact in task.artifacts:
        assert artifact.start_generation == 0
        assert artifact.end_generation == 0
        assert artifact.role == Role.ROLE_UNSPECIFIED


def _migration_warnings(
    records: list[logging.LogRecord],
) -> list[logging.LogRecord]:
    return [
        rec
        for rec in records
        if rec.levelno == logging.WARNING and '7c2f4e91b0d3' in rec.getMessage()
    ]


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
    engine = create_async_engine(db_dsn)
    try:
        await _drop_generation_column(engine, 'tasks')
        assert 'generation' not in await _column_names(engine, 'tasks')

        # Fresh un-initialized store with create_table=True.
        store = DatabaseTaskStore(engine=engine, create_table=True)
        agent = _TwoTurnGatedAgent()
        plugin = _RecordingPlugin()
        push_sender = _RecordingPushSender()
        handler = DefaultRequestHandlerV2(
            agent_executor=agent,
            task_store=store,
            agent_card=_agent_card(),
            push_sender=push_sender,
            plugins=SequentialPluginManager(plugin),
        )
        ctx = ServerCallContext()

        with caplog.at_level(logging.WARNING):
            try:
                # 1. First request on fresh process: new task (unary).
                task = await handler.on_message_send(
                    SendMessageRequest(message=_message('m1')), ctx
                )
                assert isinstance(task, Task)
                assert task.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
                assert task.generation == 0
                assert store.tracks_generations is False
                assert LegacyTaskStoreAdapter(store).tracks_generations is False

                # 2. Follow-up message (streaming).
                agent.release.set()
                streamed = [
                    ev
                    async for ev in handler.on_message_send_stream(
                        SendMessageRequest(message=_message('m2', task)), ctx
                    )
                ]
                assert streamed
                assert all(_event_generation(ev) == 0 for ev in streamed)

                # 3. GetTask.
                fetched = await handler.on_get_task(
                    GetTaskRequest(id=task.id), ctx
                )
                assert fetched is not None
                assert fetched.status.state == TaskState.TASK_STATE_COMPLETED
                assert fetched.generation == 0
                _assert_no_timeline_fields(fetched)
                assert store.tracks_timeline is False

                # 4. Second task + local cancel.
                task2 = await handler.on_message_send(
                    SendMessageRequest(message=_message('m3')), ctx
                )
                assert isinstance(task2, Task)
                assert task2.generation == 0
                canceled = await handler.on_cancel_task(
                    CancelTaskRequest(id=task2.id), ctx
                )
                assert canceled is not None
                assert canceled.status.state == TaskState.TASK_STATE_CANCELED
                assert canceled.generation == 0
                _assert_no_timeline_fields(canceled)

                # 5. ListTasks (with pagination).
                page1 = await handler.on_list_tasks(
                    ListTasksRequest(page_size=1), ctx
                )
                assert len(page1.tasks) == 1
                assert page1.tasks[0].generation == 0
                assert page1.next_page_token
                page2 = await handler.on_list_tasks(
                    ListTasksRequest(
                        page_size=1, page_token=page1.next_page_token
                    ),
                    ctx,
                )
                assert len(page2.tasks) == 1
                assert page2.tasks[0].generation == 0

                # 6. Delete.
                await store.delete(task2.id, ctx)
                assert await store.get(task2.id, ctx) is None

                # 7. v0.3 custom core_to_model_conversion still saves cleanly.
                store.core_to_model_conversion = core_to_compat_task_model
                compat_task = Task(
                    id='compat-no-gen',
                    context_id='ctx-compat',
                    status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
                    generation=5,
                )
                await store.save(compat_task, ctx)
                loaded_compat = await store.get('compat-no-gen', ctx)
                assert loaded_compat is not None
                assert loaded_compat.generation == 0
                store.core_to_model_conversion = None
            finally:
                await handler.aclose()

        # Schema must remain untouched.
        assert 'generation' not in await _column_names(engine, 'tasks')

        # Plugin hooks and push payloads saw generation 0 everywhere.
        assert plugin.task_generations
        assert all(g == 0 for g in plugin.task_generations)
        assert plugin.event_generations
        assert all(g == 0 for g in plugin.event_generations)
        assert push_sender.generations
        assert all(g == 0 for g in push_sender.generations)

        # Exactly one warning naming the table and migration.
        warnings = _migration_warnings(caplog.records)
        assert len(warnings) == 1
        msg = warnings[0].getMessage()
        assert "'tasks'" in msg
        assert 'a2a-db upgrade' in msg
        assert '7c2f4e91b0d3' in msg
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_versioned_store_and_stream_without_generation_column(
    db_dsn: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Cluster store + event stream serve all operations with generation=0."""
    engine_a = create_async_engine(db_dsn)
    engine_b = create_async_engine(db_dsn)
    try:
        await _drop_generation_column(engine_a, 'tasks')
        await _drop_generation_column(engine_a, 'task_events')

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
        agent_a = _TwoTurnGatedAgent()
        cancel_agent = _CancelableAgent()
        plugin_a = _RecordingPlugin()
        plugin_b = _RecordingPlugin()
        push_a = _RecordingPushSender()

        replica_a = DefaultRequestHandlerV2(
            agent_executor=agent_a,
            task_store=store_a,
            agent_card=_agent_card(),
            event_stream=stream_a,
            push_sender=push_a,
            plugins=SequentialPluginManager(plugin_a),
        )
        replica_b = DefaultRequestHandlerV2(
            agent_executor=cancel_agent,
            task_store=store_b,
            agent_card=_agent_card(),
            event_stream=stream_b,
            plugins=SequentialPluginManager(plugin_b),
        )
        ctx = ServerCallContext()

        with caplog.at_level(logging.WARNING):
            try:
                # 1. New task on fresh replica A.
                task = await replica_a.on_message_send(
                    SendMessageRequest(message=_message('c1')), ctx
                )
                assert isinstance(task, Task)
                assert task.generation == 0
                assert store_a.tracks_generations is False

                # 2. Follow-up on replica A, cross-replica subscribe on replica B.
                follow_up = asyncio.create_task(
                    replica_a.on_message_send(
                        SendMessageRequest(message=_message('c2', task)), ctx
                    )
                )
                await asyncio.wait_for(agent_a.working.wait(), timeout=5)
                await _wait_for_state(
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
                assert isinstance(done, Task)
                assert done.status.state == TaskState.TASK_STATE_COMPLETED
                assert done.generation == 0
                _assert_no_timeline_fields(done)
                assert store_a.tracks_timeline is False
                assert sub_events
                assert all(_event_generation(ev) == 0 for ev in sub_events)
                assert store_b.tracks_generations is False
                assert stream_b.tracks_generations is False

                # 3. Cross-replica cancel: replica B runs task, replica A cancels.
                run_b = asyncio.create_task(
                    replica_b.on_message_send(
                        SendMessageRequest(message=_message('c3')), ctx
                    )
                )
                await asyncio.wait_for(cancel_agent.working.wait(), timeout=5)
                assert cancel_agent.task_id is not None
                await _wait_for_state(
                    store_a,
                    cancel_agent.task_id,
                    TaskState.TASK_STATE_WORKING,
                    ctx,
                )
                listed = await replica_a.on_list_tasks(ListTasksRequest(), ctx)
                assert all(t.generation == 0 for t in listed.tasks)
                running = [
                    t
                    for t in listed.tasks
                    if t.status.state == TaskState.TASK_STATE_WORKING
                ]
                assert len(running) == 1
                canceled = await replica_a.on_cancel_task(
                    CancelTaskRequest(id=running[0].id), ctx
                )
                assert canceled is not None
                assert canceled.status.state == TaskState.TASK_STATE_CANCELED
                assert canceled.generation == 0
                _assert_no_timeline_fields(canceled)
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(run_b, timeout=5)

                # 4. GetTask and Delete.
                fetched = await replica_b.on_get_task(
                    GetTaskRequest(id=running[0].id), ctx
                )
                assert fetched is not None
                assert fetched.generation == 0
                await store_a.delete(running[0].id, ctx)
                assert await store_b.get(running[0].id, ctx) is None
            finally:
                await replica_a.aclose()
                await replica_b.aclose()

        # Verify persisted event log payloads all carry generation 0.
        async with store_a._db.async_session_maker() as session:  # noqa: SLF001
            rows = (
                await session.execute(
                    select(store_a._event_model.event_data)  # noqa: SLF001
                )
            ).scalars()
            logged_payloads = list(rows)
        assert logged_payloads
        for raw in logged_payloads:
            sr = StreamResponse()
            sr.ParseFromString(raw)
            which = sr.WhichOneof('payload')
            assert which is not None
            payload = getattr(sr, which)
            if not isinstance(payload, Message):
                assert payload.generation == 0
            if isinstance(payload, Task):
                _assert_no_timeline_fields(payload)
            elif which == 'artifact_update':
                assert payload.artifact.start_generation == 0
                assert payload.artifact.end_generation == 0

        # Schema must remain untouched.
        assert 'generation' not in await _column_names(engine_a, 'tasks')
        assert 'generation' not in await _column_names(engine_a, 'task_events')

        # Plugins and push payloads saw generation 0 everywhere.
        assert plugin_a.task_generations
        assert all(g == 0 for g in plugin_a.task_generations)
        assert all(g == 0 for g in plugin_a.event_generations)
        assert plugin_b.task_generations
        assert all(g == 0 for g in plugin_b.task_generations)
        assert push_a.generations
        assert all(g == 0 for g in push_a.generations)

        # store_a (1), store_b (1), stream_b (1); stream_a was only
        # published to (no-op) so it never initialized.
        warnings = _migration_warnings(caplog.records)
        assert len(warnings) == 3
        store_warnings = [
            w for w in warnings if w.name.endswith('database_task_store')
        ]
        stream_warnings = [
            w for w in warnings if w.name.endswith('database_event_stream')
        ]
        assert len(store_warnings) == 2
        assert len(stream_warnings) == 1
        for w in store_warnings:
            text_msg = w.getMessage()
            assert "'tasks'" in text_msg
            assert "'task_events'" in text_msg
            assert 'a2a-db upgrade' in text_msg
        assert "'task_events'" in stream_warnings[0].getMessage()
        assert 'a2a-db upgrade' in stream_warnings[0].getMessage()
    finally:
        await engine_a.dispose()
        await engine_b.dispose()


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_custom_table_names_without_generation_column(
    db_dsn: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Custom table names are detected, served with generation=0, and named in warnings."""
    suffix = uuid.uuid4().hex[:8]
    plain_tasks_table = f'custom_plain_tasks_{suffix}'
    ver_tasks_table = f'custom_ver_tasks_{suffix}'
    ver_events_table = f'custom_ver_events_{suffix}'
    ver_versions_table = f'custom_ver_versions_{suffix}'
    stream_events_table = f'custom_stream_events_{suffix}'

    engine = create_async_engine(db_dsn)
    plain_store = DatabaseTaskStore(
        engine=engine, create_table=False, table_name=plain_tasks_table
    )
    versioned_store = VersionedDatabaseTaskStore(
        engine=engine,
        create_table=False,
        table_name=ver_tasks_table,
        event_table_name=ver_events_table,
        version_table_name=ver_versions_table,
    )
    stream = DatabaseTaskEventStream(
        engine=engine,
        create_table=False,
        table_name=stream_events_table,
        poll_interval_s=0.02,
    )
    custom_tables = [
        t
        for model in (
            plain_store.task_model,
            versioned_store._db.task_model,  # noqa: SLF001
            versioned_store._event_model,  # noqa: SLF001
            versioned_store._version_model,  # noqa: SLF001
            stream._event_model,  # noqa: SLF001
        )
        for t in class_mapper(model).tables
        if isinstance(t, Table)
    ]
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all, tables=custom_tables)
            await conn.run_sync(Base.metadata.create_all, tables=custom_tables)
        await _drop_generation_column(engine, plain_tasks_table)
        await _drop_generation_column(engine, ver_tasks_table)
        await _drop_generation_column(engine, ver_events_table)
        await _drop_generation_column(engine, stream_events_table)

        ctx = ServerCallContext()

        with caplog.at_level(logging.WARNING):
            # Plain DatabaseTaskStore on custom table.
            t1 = Task(
                id='ct-1',
                context_id='ctx-1',
                status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
            )
            await plain_store.save(t1, ctx)
            got = await plain_store.get('ct-1', ctx)
            assert got is not None
            assert got.generation == 0
            assert plain_store.tracks_generations is False
            await plain_store.delete('ct-1', ctx)

            # VersionedDatabaseTaskStore on custom tables.
            agent = _TwoTurnGatedAgent()
            agent.release.set()
            handler = DefaultRequestHandlerV2(
                agent_executor=agent,
                task_store=versioned_store,
                agent_card=_agent_card(),
            )
            try:
                created = await handler.on_message_send(
                    SendMessageRequest(message=_message('cm1')), ctx
                )
                assert isinstance(created, Task)
                assert created.generation == 0
                assert versioned_store.tracks_generations is False
            finally:
                await handler.aclose()

            # DatabaseTaskEventStream on its own custom table.
            seeded_ev = TaskStatusUpdateEvent(
                task_id='stream-custom-1',
                context_id='ctx-s',
                status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
                generation=7,
            )
            async with engine.begin() as conn:
                await conn.execute(
                    insert(stream._event_model).values(  # noqa: SLF001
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

        warnings = _migration_warnings(caplog.records)
        assert len(warnings) == 3
        msgs = [w.getMessage() for w in warnings]
        assert any(
            f"'{plain_tasks_table}'" in m and ver_events_table not in m
            for m in msgs
        )
        assert any(
            f"'{ver_tasks_table}'" in m and f"'{ver_events_table}'" in m
            for m in msgs
        )
        assert any(
            f"'{stream_events_table}'" in m and ver_tasks_table not in m
            for m in msgs
        )
    finally:
        with contextlib.suppress(Exception):
            async with engine.begin() as conn:
                await conn.run_sync(
                    Base.metadata.drop_all, tables=custom_tables
                )
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize('missing_table', ['tasks', 'task_events'])
async def test_mixed_schema_treats_generation_as_untracked(
    db_dsn: str, missing_table: str, caplog: pytest.LogCaptureFixture
) -> None:
    """When only one of tasks or task_events has generation, disable everywhere."""
    engine = create_async_engine(db_dsn)
    ctx = ServerCallContext()
    try:
        if missing_table == 'task_events':
            # Pre-seed a task row with a non-zero generation before dropping
            # task_events.generation: reads must still report 0.
            seed_store = DatabaseTaskStore(engine=engine, create_table=False)
            await seed_store.save(
                Task(
                    id='pre-seeded',
                    context_id='ctx-seed',
                    status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
                    generation=9,
                ),
                ctx,
            )
        else:
            # Pre-seed a task and pre-existing event rows carrying a non-zero
            # generation in both the column and the serialized payload before
            # dropping tasks.generation.
            seed_vstore = VersionedDatabaseTaskStore(
                engine=engine, create_table=False
            )
            seed_task = Task(
                id='pre-seeded-mixed',
                context_id='ctx-seed',
                status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
                generation=3,
            )
            await seed_vstore.save(
                seed_task,
                event=seed_task,
                prev=None,
                prev_version=TaskVersion.MISSING,
                context=ctx,
            )
            pre_working = TaskStatusUpdateEvent(
                task_id='pre-seeded-mixed',
                context_id='ctx-seed',
                status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
                generation=4,
            )
            pre_done = TaskStatusUpdateEvent(
                task_id='pre-seeded-mixed',
                context_id='ctx-seed',
                status=TaskStatus(state=TaskState.TASK_STATE_COMPLETED),
                generation=5,
            )
            owner = resolve_user_scope(ctx)
            async with engine.begin() as conn:
                await conn.execute(
                    insert(TaskEventModel).values(
                        [
                            {
                                'task_id': 'pre-seeded-mixed',
                                'owner': owner,
                                'task_version': 2,
                                'generation': 4,
                                'event_data': to_stream_response(
                                    pre_working
                                ).SerializeToString(),
                            },
                            {
                                'task_id': 'pre-seeded-mixed',
                                'owner': owner,
                                'task_version': 3,
                                'generation': 5,
                                'event_data': to_stream_response(
                                    pre_done
                                ).SerializeToString(),
                            },
                        ]
                    )
                )
        await _drop_generation_column(engine, missing_table)

        store = VersionedDatabaseTaskStore(engine=engine, create_table=False)
        stream = DatabaseTaskEventStream(
            engine=engine, create_table=False, poll_interval_s=0.02
        )
        agent = _TwoTurnGatedAgent()
        agent.release.set()
        plugin = _RecordingPlugin()
        handler = DefaultRequestHandlerV2(
            agent_executor=agent,
            task_store=store,
            agent_card=_agent_card(),
            event_stream=stream,
            plugins=SequentialPluginManager(plugin),
            long_poll_timeout=10.0,
        )

        with caplog.at_level(logging.WARNING):
            try:
                if missing_table == 'task_events':
                    seeded = await handler.on_get_task(
                        GetTaskRequest(id='pre-seeded'), ctx
                    )
                    assert seeded is not None
                    assert seeded.generation == 0
                else:
                    seeded = await handler.on_get_task(
                        GetTaskRequest(id='pre-seeded-mixed'), ctx
                    )
                    assert seeded is not None
                    assert seeded.generation == 0

                    # Remote subscription through the handler sees generation 0
                    # on both the snapshot and pre-existing non-zero event rows,
                    # whether last_seen_generation is unset or set.
                    for req in (
                        SubscribeToTaskRequest(id='pre-seeded-mixed'),
                        SubscribeToTaskRequest(
                            id='pre-seeded-mixed', last_seen_generation=1
                        ),
                    ):
                        sub_events = await asyncio.wait_for(
                            _collect(handler.on_subscribe_to_task(req, ctx)),
                            timeout=10,
                        )
                        assert len(sub_events) == 3
                        assert isinstance(sub_events[0], Task)
                        assert [_event_generation(ev) for ev in sub_events] == [
                            0,
                            0,
                            0,
                        ]

                task = await handler.on_message_send(
                    SendMessageRequest(message=_message('mm1')), ctx
                )
                assert isinstance(task, Task)
                assert task.generation == 0
                assert store.tracks_generations is False

                # Long-poll GetTask returns immediately on mixed schemas.
                polled = await asyncio.wait_for(
                    handler.on_get_task(
                        GetTaskRequest(id=task.id, current_generation=0), ctx
                    ),
                    timeout=2.0,
                )
                assert polled is not None
                assert polled.generation == 0

                # ifGenerationMatch is rejected on mixed schemas.
                from a2a.types.a2a_pb2 import SendMessageConfiguration
                from a2a.utils.errors import UnsupportedOperationError

                with pytest.raises(UnsupportedOperationError):
                    await handler.on_message_send(
                        SendMessageRequest(
                            message=_message('mm-cond', task),
                            configuration=SendMessageConfiguration(
                                if_generation_match=0
                            ),
                        ),
                        ctx,
                    )

                streamed = [
                    ev
                    async for ev in handler.on_message_send_stream(
                        SendMessageRequest(message=_message('mm2', task)), ctx
                    )
                ]
                assert streamed
                assert all(_event_generation(ev) == 0 for ev in streamed)

                listed = await handler.on_list_tasks(ListTasksRequest(), ctx)
                assert listed.tasks
                assert all(t.generation == 0 for t in listed.tasks)

                replayed: list[int] = []
                async for ve in stream.subscribe(
                    task.id, after=TaskVersion.MISSING, context=ctx
                ):
                    replayed.append(_event_generation(ve.event))
                    if len(replayed) == 2:
                        break
                assert replayed == [0, 0]
            finally:
                await handler.aclose()

        assert plugin.task_generations
        assert all(g == 0 for g in plugin.task_generations)
        assert all(g == 0 for g in plugin.event_generations)

        store_warnings = [
            w
            for w in _migration_warnings(caplog.records)
            if w.name.endswith('database_task_store')
        ]
        assert len(store_warnings) == 1
        assert f"'{missing_table}'" in store_warnings[0].getMessage()
        other_table = 'task_events' if missing_table == 'tasks' else 'tasks'
        assert f"'{other_table}'" not in store_warnings[0].getMessage()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_new_instance_tracks_generations_after_column_added(
    db_dsn: str, caplog: pytest.LogCaptureFixture
) -> None:
    """After adding the generation column, fresh store/stream instances track again."""
    engine = create_async_engine(db_dsn)
    try:
        await _drop_generation_column(engine, 'tasks')
        await _drop_generation_column(engine, 'task_events')

        # Old instance sees un-migrated schema.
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

        # Apply schema change (equivalent to running migration 7c2f4e91b0d3).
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
            new_store = VersionedDatabaseTaskStore(
                engine=engine, create_table=False
            )
            new_stream = DatabaseTaskEventStream(
                engine=engine, create_table=False, poll_interval_s=0.02
            )
            agent = _TwoTurnGatedAgent()
            agent.release.set()
            handler = DefaultRequestHandlerV2(
                agent_executor=agent,
                task_store=new_store,
                agent_card=_agent_card(),
                event_stream=new_stream,
            )
            ctx = ServerCallContext()
            try:
                await new_plain.initialize()
                assert new_plain.tracks_generations is True

                task = await handler.on_message_send(
                    SendMessageRequest(message=_message('am1')), ctx
                )
                assert isinstance(task, Task)
                assert new_store.tracks_generations is True
                assert task.generation == 2

                streamed = [
                    ev
                    async for ev in handler.on_message_send_stream(
                        SendMessageRequest(message=_message('am2', task)), ctx
                    )
                ]
                assert [_event_generation(ev) for ev in streamed] == [4, 5, 6]

                replayed: list[int] = []
                async for ve in new_stream.subscribe(
                    task.id, after=TaskVersion.MISSING, context=ctx
                ):
                    replayed.append(_event_generation(ve.event))
                    if len(replayed) == 6:
                        break
                assert new_stream.tracks_generations is True
                assert replayed == [1, 2, 3, 4, 5, 6]
            finally:
                await handler.aclose()

        assert _migration_warnings(caplog.records) == []
    finally:
        await engine.dispose()


@pytest.mark.timeout(30)
def test_tracks_generations_after_alembic_upgrade(
    tmp_path, caplog: pytest.LogCaptureFixture
) -> None:
    """Running the real 7c2f4e91b0d3 Alembic migration enables generation tracking."""
    pytest.importorskip('alembic', reason='Alembic required for migration test')
    import sqlite3

    from a2a.a2a_db_cli import run_migrations

    db_path = tmp_path / 'alembic_upgrade.db'
    async_url = f'sqlite+aiosqlite:///{db_path}'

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

    with (
        patch('logging.basicConfig'),
        patch('logging.config.fileConfig'),
        patch(
            'sys.argv',
            ['a2a-db', '--database-url', async_url, 'upgrade', 'b5e3d1c8a2f7'],
        ),
    ):
        run_migrations()

    async def _run_before() -> Task:
        engine_before = create_async_engine(async_url)
        try:
            store_before = VersionedDatabaseTaskStore(
                engine=engine_before, create_table=False
            )
            agent_before = _TwoTurnGatedAgent()
            handler_before = DefaultRequestHandlerV2(
                agent_executor=agent_before,
                task_store=store_before,
                agent_card=_agent_card(),
                event_stream=DatabaseTaskEventStream(
                    engine=engine_before,
                    create_table=False,
                    poll_interval_s=0.02,
                ),
            )
            try:
                task = await handler_before.on_message_send(
                    SendMessageRequest(message=_message('pre-1')),
                    ServerCallContext(),
                )
                assert isinstance(task, Task)
                assert task.generation == 0
                assert store_before.tracks_generations is False
                return task
            finally:
                await handler_before.aclose()
        finally:
            await engine_before.dispose()

    task = asyncio.run(_run_before())

    with (
        patch('logging.basicConfig'),
        patch('logging.config.fileConfig'),
        patch(
            'sys.argv',
            ['a2a-db', '--database-url', async_url, 'upgrade', '7c2f4e91b0d3'],
        ),
    ):
        run_migrations()

    async def _run_after() -> None:
        engine_after = create_async_engine(async_url)
        try:
            store_after = VersionedDatabaseTaskStore(
                engine=engine_after, create_table=False
            )
            stream_after = DatabaseTaskEventStream(
                engine=engine_after, create_table=False, poll_interval_s=0.02
            )
            agent_after = _TwoTurnGatedAgent()
            agent_after.release.set()
            handler_after = DefaultRequestHandlerV2(
                agent_executor=agent_after,
                task_store=store_after,
                agent_card=_agent_card(),
                event_stream=stream_after,
            )
            ctx = ServerCallContext()
            try:
                # Existing task was backfilled to version=2 by the migration.
                fetched = await handler_after.on_get_task(
                    GetTaskRequest(id=task.id), ctx
                )
                assert fetched is not None
                assert store_after.tracks_generations is True
                assert fetched.generation == 2

                # Follow-up continues incrementing from the backfilled generation.
                done = await handler_after.on_message_send(
                    SendMessageRequest(message=_message('post-2', fetched)),
                    ctx,
                )
                assert isinstance(done, Task)
                assert done.generation == 6
            finally:
                await handler_after.aclose()
        finally:
            await engine_after.dispose()

    caplog.clear()
    with caplog.at_level(logging.WARNING):
        asyncio.run(_run_after())
    assert _migration_warnings(caplog.records) == []


def _timeline_warnings(
    records: list[logging.LogRecord],
) -> list[logging.LogRecord]:
    return [
        rec
        for rec in records
        if rec.levelno == logging.WARNING and '9d1e6b2f4a85' in rec.getMessage()
    ]


def _create_pre_migration_tables(db_path) -> None:  # noqa: ANN001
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


async def _exercise_every_writer(
    async_url: str, task_id: str
) -> tuple[VersionedDatabaseTaskStore, list[Task], list[object]]:
    """Writes one task through every writer of task state.

    TaskManager (create, status, client message, artifact), `fail_task`, the
    locking cancel in `ActiveTask` and the remote cancel in the handler.
    Returns the store, every task as read back, and the written events.
    """
    from a2a.server.agent_execution.active_task import ActiveTask
    from a2a.server.cluster.recovery import fail_task

    engine = create_async_engine(async_url)
    store = VersionedDatabaseTaskStore(engine=engine, create_table=False)
    stream = DatabaseTaskEventStream(
        engine=engine, create_table=False, poll_interval_s=0.02
    )
    ctx = ServerCallContext()
    reads: list[Task] = []
    events: list[object] = []
    try:
        tm = TaskManager(
            task_store=store,
            context=ctx,
            task_id=None,
            context_id=None,
            initial_message=_message(f'{task_id}-m1'),
        )
        await tm.save_task_event(
            Task(
                id=task_id,
                context_id='ctx',
                status=TaskStatus(state=TaskState.TASK_STATE_SUBMITTED),
            )
        )
        status = TaskStatusUpdateEvent(
            task_id=task_id,
            context_id='ctx',
            status=TaskStatus(state=TaskState.TASK_STATE_INPUT_REQUIRED),
        )
        await tm.save_task_event(status)
        message_event = TaskMessageUpdateEvent(
            task_id=task_id, context_id='ctx', message=_message('m2')
        )
        await tm.append_client_message(_message('m2'), event=message_event)
        artifact = TaskArtifactUpdateEvent(
            task_id=task_id,
            context_id='ctx',
            artifact=Artifact(artifact_id='a-1', parts=[Part(text='x')]),
        )
        await tm.save_task_event(artifact)
        events += [status, message_event, artifact]
        stored = await store.get(task_id, ctx)
        assert stored is not None
        reads.append(stored.task)

        failed = await fail_task(store, task_id, ctx, event_stream=stream)
        assert failed is not None
        events.append(failed.event)
        reads.append(failed.task)

        # Locking cancel of ActiveTask, on a second task.
        cancel_id = f'{task_id}-a'
        tm_a = TaskManager(
            task_store=store,
            context=ctx,
            task_id=None,
            context_id=None,
            initial_message=None,
        )
        await tm_a.save_task_event(
            Task(
                id=cancel_id,
                context_id='ctx',
                status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
            )
        )
        active = ActiveTask(
            agent_executor=_CancelableAgent(),
            task_id=cancel_id,
            task_manager=tm_a,
        )
        cancelled, cancel_event = await active._write_canceled_locked()  # noqa: SLF001
        assert cancel_event is not None
        assert cancelled.status.state == TaskState.TASK_STATE_CANCELED
        events.append(cancel_event)
        stored = await store.get(cancel_id, ctx)
        assert stored is not None
        reads.append(stored.task)

        # Remote cancel of the handler, on a third task.
        remote_id = f'{task_id}-r'
        tm_r = TaskManager(
            task_store=store,
            context=ctx,
            task_id=None,
            context_id=None,
            initial_message=None,
        )
        await tm_r.save_task_event(
            Task(
                id=remote_id,
                context_id='ctx',
                status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
            )
        )
        with pytest.warns(UserWarning, match='without a shared work_queue'):
            handler = DefaultRequestHandlerV2(
                agent_executor=_CancelableAgent(),
                task_store=store,
                agent_card=_agent_card(),
                event_stream=stream,
            )
        try:
            remote = await handler.on_cancel_task(
                CancelTaskRequest(id=remote_id), ctx
            )
        finally:
            await handler.aclose()
        assert remote is not None
        assert remote.status.state == TaskState.TASK_STATE_CANCELED
        async with store._db.async_session_maker() as session:  # noqa: SLF001
            raw = (
                await session.execute(
                    select(store._event_model.event_data)  # noqa: SLF001
                    .where(store._event_model.task_id == remote_id)  # noqa: SLF001
                    .order_by(store._event_model.seq.desc())  # noqa: SLF001
                    .limit(1)
                )
            ).scalar_one()
        logged = StreamResponse()
        logged.ParseFromString(raw)
        events.append(logged.status_update)
        stored = await store.get(remote_id, ctx)
        assert stored is not None
        reads.append(stored.task)
        return store, reads, events
    finally:
        await engine.dispose()


@pytest.mark.timeout(30)
def test_timeline_columns_missing_then_added_by_alembic_upgrade(
    tmp_path, caplog: pytest.LogCaptureFixture
) -> None:
    """A table at c4f2a91e7d30 works without timelines; 9d1e6b2f4a85 enables them."""
    pytest.importorskip('alembic', reason='Alembic required for migration test')

    db_path = tmp_path / 'timeline_upgrade.db'
    async_url = f'sqlite+aiosqlite:///{db_path}'
    _create_pre_migration_tables(db_path)
    _upgrade(async_url, 'c4f2a91e7d30')

    caplog.clear()
    with caplog.at_level(logging.WARNING):
        store, reads, events = asyncio.run(
            _exercise_every_writer(async_url, 'pre')
        )
    assert store.tracks_generations is True
    assert store.tracks_timeline is False
    assert store.as_task_store.tracks_timeline is False
    assert LegacyTaskStoreAdapter(store.as_task_store).tracks_timeline is False
    for task in reads:
        assert task.generation > 0
        assert not task.timeline
        assert not task.HasField('created_at')
        assert not task.HasField('updated_at')
    created = reads[0]
    assert created.generation == 4
    # Artifact bounds and updated_at need the migration too.
    assert (
        created.artifacts[0].start_generation,
        created.artifacts[0].end_generation,
    ) == (0, 0)
    assert not created.artifacts[0].HasField('updated_at')
    assert created.artifacts[0].role == Role.ROLE_UNSPECIFIED
    assert reads[1].status.state == TaskState.TASK_STATE_FAILED
    assert reads[1].generation == 5
    for event in events:
        assert _event_generation(event) > 0
    for event in events:
        if not isinstance(event, TaskArtifactUpdateEvent):
            assert event.HasField('timestamp')
    assert len(_timeline_warnings(caplog.records)) == 1
    assert _migration_warnings(caplog.records) == []

    _upgrade(async_url, '9d1e6b2f4a85')

    caplog.clear()
    with caplog.at_level(logging.WARNING):
        store, reads, events = asyncio.run(
            _exercise_every_writer(async_url, 'post')
        )
    assert store.tracks_generations is True
    assert store.tracks_timeline is True
    created = reads[0]
    assert [
        (e.generation, e.WhichOneof('entry')) for e in created.timeline
    ] == [(1, 'message'), (2, 'status'), (3, 'message')]
    assert created.HasField('created_at')
    assert created.updated_at == created.artifacts[0].updated_at
    assert created.artifacts[0].role == Role.ROLE_AGENT
    for task in reads[1:]:
        entry = task.timeline[-1]
        assert entry.generation == task.generation
        assert entry.status.state == task.status.state
        assert task.updated_at == entry.timestamp
    for event in events[3:]:
        assert isinstance(event, TaskStatusUpdateEvent)
        assert event.HasField('timestamp')
    assert _timeline_warnings(caplog.records) == []


@pytest.mark.asyncio
@pytest.mark.timeout(20)
async def test_direct_task_manager_first_write_detects_missing_column(
    tmp_path, caplog: pytest.LogCaptureFixture
) -> None:
    """Direct TaskManager.save_task_event without a prior get() stamps 0."""
    dsn = f'sqlite+aiosqlite:///{tmp_path / "direct_tm.db"}'
    engine = create_async_engine(dsn)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        await _drop_generation_column(engine, 'tasks')
        await _drop_generation_column(engine, 'task_events')

        store = DatabaseTaskStore(engine=engine, create_table=False)
        ctx = ServerCallContext()
        tm = TaskManager(
            task_store=store,
            context=ctx,
            task_id=None,
            context_id=None,
            initial_message=None,
        )
        with caplog.at_level(logging.WARNING):
            saved = await tm.save_task_event(
                Task(
                    id='tm-1',
                    context_id='ctx-1',
                    status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
                )
            )
        assert saved is not None
        assert saved.generation == 0
        assert store.tracks_generations is False
        assert len(_migration_warnings(caplog.records)) == 1

        # Same for a fresh VersionedDatabaseTaskStore: both the returned Task
        # and the persisted event payload carry generation 0.
        vstore = VersionedDatabaseTaskStore(engine=engine, create_table=False)
        tm_v = TaskManager(
            task_store=vstore,
            context=ctx,
            task_id=None,
            context_id=None,
            initial_message=None,
        )
        saved_v = await tm_v.save_task_event(
            Task(
                id='tm-v-1',
                context_id='ctx-1',
                status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
            )
        )
        assert saved_v is not None
        assert saved_v.generation == 0
        assert vstore.tracks_generations is False
        async with vstore._db.async_session_maker() as session:  # noqa: SLF001
            raw = (
                await session.execute(
                    select(vstore._event_model.event_data).where(  # noqa: SLF001
                        vstore._event_model.task_id == 'tm-v-1'  # noqa: SLF001
                    )
                )
            ).scalar_one()
        sr = StreamResponse()
        sr.ParseFromString(raw)
        assert sr.task.generation == 0
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.timeout(20)
async def test_detection_runs_once_not_per_request(tmp_path) -> None:
    """Column detection happens once at initialize(), not per request."""
    dsn = f'sqlite+aiosqlite:///{tmp_path / "once.db"}'
    engine = create_async_engine(dsn)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        await _drop_generation_column(engine, 'tasks')
        await _drop_generation_column(engine, 'task_events')

        store = VersionedDatabaseTaskStore(engine=engine, create_table=False)
        stream = DatabaseTaskEventStream(
            engine=engine, create_table=False, poll_interval_s=0.02
        )
        ctx = ServerCallContext()

        from a2a.server import models as server_models

        calls: list[tuple[str, str, str | None]] = []
        orig = server_models._table_has_column  # noqa: SLF001

        def spy(
            sync_conn,  # noqa: ANN001
            table_name: str,
            column_name: str,
            schema: str | None = None,
        ) -> bool | None:
            calls.append((table_name, column_name, schema))
            return orig(sync_conn, table_name, column_name, schema)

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
            for i in range(4):
                t = Task(
                    id=f't-{i}',
                    context_id='ctx',
                    status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
                )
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
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_custom_subclasses_keep_working_and_get_generations() -> None:
    """Custom TaskStore, VersionedTaskStore, and TaskEventStream subclasses work."""

    class _CustomTaskStore(TaskStore):
        def __init__(self) -> None:
            self._inner = InMemoryTaskStore()

        async def save(self, task: Task, context: ServerCallContext) -> None:
            await self._inner.save(task, context)

        async def get(
            self, task_id: str, context: ServerCallContext
        ) -> Task | None:
            return await self._inner.get(task_id, context)

        async def list(
            self, params: ListTasksRequest, context: ServerCallContext
        ) -> ListTasksResponse:
            return await self._inner.list(params, context)

        async def delete(
            self, task_id: str, context: ServerCallContext
        ) -> None:
            await self._inner.delete(task_id, context)

    class _CustomVersionedStore(VersionedTaskStore):
        def __init__(self) -> None:
            self._inner = InMemoryTaskStore()
            self._ver = 0

        async def save(
            self,
            task: Task,
            *,
            event: StoredEvent | None,
            prev: Task | None,
            prev_version: TaskVersion,
            context: ServerCallContext,
        ) -> TaskVersion:
            del event, prev, prev_version
            self._ver += 1
            await self._inner.save(task, context)
            return TaskVersion(self._ver)

        async def get(
            self, task_id: str, context: ServerCallContext
        ) -> StoredTask | None:
            task = await self._inner.get(task_id, context)
            if task is None:
                return None
            return StoredTask(task, TaskVersion(self._ver))

        async def list(
            self, params: ListTasksRequest, context: ServerCallContext
        ) -> ListTasksResponse:
            return await self._inner.list(params, context)

        async def delete(
            self, task_id: str, context: ServerCallContext
        ) -> None:
            await self._inner.delete(task_id, context)

    class _CustomStream(TaskEventStream):
        async def publish(self, task_id: str, event: VersionedEvent) -> None:
            del task_id, event

        async def subscribe(  # type: ignore[override]
            self, task_id: str, *, after: TaskVersion
        ) -> AsyncGenerator[VersionedEvent, None]:
            del task_id, after
            if False:
                yield VersionedEvent(Task(), TaskVersion.MISSING)

        async def destroy(self, task_id: str) -> None:
            del task_id

    custom_store = _CustomTaskStore()
    custom_versioned = _CustomVersionedStore()
    custom_stream = _CustomStream()

    assert custom_store.tracks_generations is True
    assert LegacyTaskStoreAdapter(custom_store).tracks_generations is True
    assert custom_versioned.tracks_generations is True
    assert custom_stream.tracks_generations is False

    for store in (custom_store, custom_versioned):
        agent = _TwoTurnGatedAgent()
        handler = DefaultRequestHandlerV2(
            agent_executor=agent,
            task_store=store,
            agent_card=_agent_card(),
            event_stream=(
                custom_stream if isinstance(store, VersionedTaskStore) else None
            ),
        )
        try:
            task = await handler.on_message_send(
                SendMessageRequest(message=_message('cs1')),
                ServerCallContext(),
            )
            assert isinstance(task, Task)
            assert task.generation == 2
        finally:
            await handler.aclose()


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


_TIMELINE_COLUMN_NAMES = {'timeline', 'created_at', 'updated_at'}


def test_legacy_task_model_matches_task_model_without_generation() -> None:
    """The pre-migration task model stays in column parity with TaskModel minus generation.

    It also omits the timeline columns: a table without `generation` predates
    migration 9d1e6b2f4a85.
    """
    task_cols = _task_column_specs(TaskModel)
    legacy_model = _get_legacy_task_model('tasks')
    omitted = {'generation'} | _TIMELINE_COLUMN_NAMES
    assert _task_column_specs(legacy_model) == {
        name: spec for name, spec in task_cols.items() if name not in omitted
    }
    assert {attr.key for attr in class_mapper(legacy_model).column_attrs} == {
        attr.key for attr in class_mapper(TaskModel).column_attrs
    } - omitted
    assert legacy_model().generation is None
    assert legacy_model().timeline is None


@pytest.mark.parametrize(
    ('has_generation', 'omitted'),
    [
        (False, {'generation'} | _TIMELINE_COLUMN_NAMES),
        (True, _TIMELINE_COLUMN_NAMES),
    ],
)
def test_task_model_variants_have_expected_columns(
    has_generation: bool, omitted: set[str]
) -> None:
    """Each table mapping names exactly the columns its schema has."""
    task_cols = _task_column_specs(TaskModel)
    assert _TIMELINE_COLUMN_NAMES | {'generation'} <= set(task_cols)
    for table_name, schema in (('tasks', None), ('custom_tasks', 'alt')):
        model = _get_legacy_task_model(
            table_name, schema=schema, has_generation=has_generation
        )
        assert model is _get_legacy_task_model(
            table_name, schema=schema, has_generation=has_generation
        )
        assert class_mapper(model).local_table.schema == schema
        assert _task_column_specs(model) == {
            name: spec
            for name, spec in task_cols.items()
            if name not in omitted
        }
        row = model()
        assert row.timeline is None
        assert row.created_at is None
        assert row.updated_at is None
    assert _get_legacy_task_model(
        'tasks', has_generation=True
    ) is not _get_legacy_task_model('tasks')


@pytest.mark.asyncio
@pytest.mark.timeout(20)
async def test_custom_store_with_colliding_private_attributes_works() -> None:
    """Handlers never probe private _initialized/_ensure_initialized attributes."""

    class _CollidingCustomStore(TaskStore):
        def __init__(self) -> None:
            self._inner = InMemoryTaskStore()
            self._initialized = False

        async def _ensure_initialized(self, token: str) -> None:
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

    # Works through DefaultRequestHandlerV2.
    v2_store = _CollidingCustomStore()
    v2_handler = DefaultRequestHandlerV2(
        agent_executor=_TwoTurnGatedAgent(),
        task_store=v2_store,
        agent_card=_agent_card(),
    )
    try:
        v2_stream = [
            ev
            async for ev in v2_handler.on_message_send_stream(
                SendMessageRequest(message=_message('col-v2')),
                ServerCallContext(),
            )
        ]
        assert [_event_generation(ev) for ev in v2_stream] == [1, 2]
    finally:
        await v2_handler.aclose()

    # Works through LegacyRequestHandler as the first request.
    legacy_store = _CollidingCustomStore()
    legacy_handler = LegacyRequestHandler(
        agent_executor=_TwoTurnGatedAgent(),
        task_store=legacy_store,
        agent_card=_agent_card(),
    )
    legacy_stream = [
        ev
        async for ev in legacy_handler.on_message_send_stream(
            SendMessageRequest(message=_message('col-leg')),
            ServerCallContext(),
        )
    ]
    assert [_event_generation(ev) for ev in legacy_stream] == [1, 2]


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
    engine = create_async_engine(dsn)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        await _drop_generation_column(engine, 'tasks')
        ctx = ServerCallContext()

        # 1. Direct DatabaseTaskStore, brand-new task, unary first request.
        direct_unary_store = DatabaseTaskStore(
            engine=engine, create_table=False
        )
        unary_handler = LegacyRequestHandler(
            agent_executor=_TwoTurnGatedAgent(),
            task_store=direct_unary_store,
            agent_card=_agent_card(),
        )
        unary_task = await unary_handler.on_message_send(
            SendMessageRequest(message=_message('leg-u1')), ctx
        )
        assert isinstance(unary_task, Task)
        assert unary_task.generation == 0
        assert direct_unary_store.tracks_generations is False

        # 2. Direct DatabaseTaskStore, brand-new task, streaming first request.
        direct_stream_store = DatabaseTaskStore(
            engine=engine, create_table=False
        )
        stream_handler = LegacyRequestHandler(
            agent_executor=_TwoTurnGatedAgent(),
            task_store=direct_stream_store,
            agent_card=_agent_card(),
        )
        stream_events = [
            ev
            async for ev in stream_handler.on_message_send_stream(
                SendMessageRequest(message=_message('leg-s1')), ctx
            )
        ]
        assert len(stream_events) == 2
        assert [_event_generation(ev) for ev in stream_events] == [0, 0]
        assert direct_stream_store.tracks_generations is False

        # 3. Proxy wrapping DatabaseTaskStore, streaming first request.
        proxy_inner = DatabaseTaskStore(engine=engine, create_table=False)
        proxy_handler = LegacyRequestHandler(
            agent_executor=_TwoTurnGatedAgent(),
            task_store=_ProxyTaskStore(proxy_inner),
            agent_card=_agent_card(),
        )
        proxy_events = [
            ev
            async for ev in proxy_handler.on_message_send_stream(
                SendMessageRequest(message=_message('leg-p1')), ctx
            )
        ]
        assert len(proxy_events) == 2
        assert [_event_generation(ev) for ev in proxy_events] == [0, 0]
        assert proxy_inner.tracks_generations is False
    finally:
        await engine.dispose()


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
async def test_versioned_store_partial_provisioning_without_generation_column(
    tmp_path, caplog: pytest.LogCaptureFixture
) -> None:
    """When one table lacks generation and the other is absent, tracking turns off at once."""
    from a2a.server.models import TaskVersionModel

    # Case A: tasks exists without generation; task_events is absent.
    engine_a = create_async_engine(
        f'sqlite+aiosqlite:///{tmp_path / "partial_tasks.db"}'
    )
    ctx = ServerCallContext()
    try:
        async with engine_a.begin() as conn:
            await conn.run_sync(
                Base.metadata.create_all,
                tables=[TaskModel.__table__, TaskVersionModel.__table__],
            )
        await _drop_generation_column(engine_a, 'tasks')

        plain = DatabaseTaskStore(engine=engine_a, create_table=False)
        await plain.save(
            Task(
                id='partial-1',
                context_id='ctx-p',
                status=TaskStatus(state=TaskState.TASK_STATE_INPUT_REQUIRED),
            ),
            ctx,
        )

        caplog.clear()
        vstore = VersionedDatabaseTaskStore(engine=engine_a, create_table=False)
        with caplog.at_level(logging.WARNING):
            got = await vstore.get('partial-1', ctx)
            assert got is not None
            assert got.task.generation == 0
            assert vstore.tracks_generations is False
            assert vstore.as_task_store.tracks_generations is False
            # Absent task_events keeps initialization open for re-checks.
            assert vstore._initialized is False  # noqa: SLF001

            first_warnings = _migration_warnings(caplog.records)
            assert len(first_warnings) == 1
            assert "'tasks'" in first_warnings[0].getMessage()

            # Re-initializing while task_events is still absent does not warn again.
            await vstore.initialize()
            assert vstore._initialized is False  # noqa: SLF001
            assert len(_migration_warnings(caplog.records)) == 1

            # Long-poll GetTask returns at once instead of holding for long_poll_timeout.
            handler = DefaultRequestHandlerV2(
                agent_executor=_TwoTurnGatedAgent(),
                task_store=vstore,
                agent_card=_agent_card(),
                event_stream=DatabaseTaskEventStream(
                    engine=engine_a, create_table=False, poll_interval_s=0.02
                ),
                long_poll_timeout=10.0,
            )
            try:
                polled = await asyncio.wait_for(
                    handler.on_get_task(
                        GetTaskRequest(id='partial-1', current_generation=0),
                        ctx,
                    ),
                    timeout=1.0,
                )
                assert polled is not None
                assert polled.generation == 0

                # ifGenerationMatch is rejected with UnsupportedOperationError.
                from a2a.types.a2a_pb2 import SendMessageConfiguration
                from a2a.utils.errors import UnsupportedOperationError

                with pytest.raises(UnsupportedOperationError):
                    await handler.on_message_send(
                        SendMessageRequest(
                            message=_message('partial-igm', got.task),
                            configuration=SendMessageConfiguration(
                                if_generation_match=1
                            ),
                        ),
                        ctx,
                    )
            finally:
                await handler.aclose()

            # Once task_events appears (even with generation), initialization completes
            # with tracking still disabled and no second warning.
            async with engine_a.begin() as conn:
                await conn.run_sync(
                    Base.metadata.create_all, tables=[TaskEventModel.__table__]
                )
            await vstore.initialize()
            assert vstore._initialized is True  # noqa: SLF001
            assert vstore.tracks_generations is False
            assert vstore.as_task_store.tracks_generations is False
            assert len(_migration_warnings(caplog.records)) == 1
    finally:
        await engine_a.dispose()

    # Case B: task_events exists without generation; tasks is absent.
    engine_b = create_async_engine(
        f'sqlite+aiosqlite:///{tmp_path / "partial_events.db"}'
    )
    try:
        async with engine_b.begin() as conn:
            await conn.run_sync(
                Base.metadata.create_all,
                tables=[TaskEventModel.__table__, TaskVersionModel.__table__],
            )
        await _drop_generation_column(engine_b, 'task_events')

        caplog.clear()
        vstore_b = VersionedDatabaseTaskStore(
            engine=engine_b, create_table=False
        )
        with caplog.at_level(logging.WARNING):
            await vstore_b.initialize()
            assert vstore_b.tracks_generations is False
            assert vstore_b.as_task_store.tracks_generations is False
            assert vstore_b._initialized is False  # noqa: SLF001
            warnings_b = _migration_warnings(caplog.records)
            assert len(warnings_b) == 1
            assert "'task_events'" in warnings_b[0].getMessage()

            # Once tasks appears (with generation), initialization completes with
            # tracking still disabled and still only one warning.
            async with engine_b.begin() as conn:
                await conn.run_sync(
                    Base.metadata.create_all, tables=[TaskModel.__table__]
                )
            await vstore_b.initialize()
            assert vstore_b._initialized is True  # noqa: SLF001
            assert vstore_b.tracks_generations is False
            assert vstore_b.as_task_store.tracks_generations is False
            assert len(_migration_warnings(caplog.records)) == 1
    finally:
        await engine_b.dispose()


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


@pytest.mark.asyncio
@pytest.mark.timeout(20)
async def test_custom_core_to_model_conversion_receives_zero_generation_copy_without_column(
    tmp_path,
) -> None:
    """Without a generation column, core_to_model_conversion sees generation 0 on a copy."""
    dsn = f'sqlite+aiosqlite:///{tmp_path / "conv_zero_gen.db"}'
    engine = create_async_engine(dsn)
    ctx = ServerCallContext()
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        await _drop_generation_column(engine, 'tasks')

        seen_generations: list[int] = []

        def _spy_conversion(task: Task, owner: str) -> TaskModel:
            seen_generations.append(task.generation)
            return core_to_compat_task_model(task, owner)

        # 1. First write via TaskManager (no prior read) passes generation 0 to the hook.
        store_tm = DatabaseTaskStore(
            engine=engine,
            create_table=False,
            core_to_model_conversion=_spy_conversion,
        )
        tm = TaskManager(
            task_store=store_tm,
            context=ctx,
            task_id=None,
            context_id=None,
            initial_message=None,
        )
        saved = await tm.save_task_event(
            Task(
                id='conv-tm-1',
                context_id='ctx-c',
                status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
            )
        )
        assert seen_generations == [0]
        assert saved.generation == 0

        # 2. Direct save() passes a copy with generation 0 without mutating caller's task.
        seen_generations.clear()
        caller_task = Task(
            id='conv-direct-1',
            context_id='ctx-c',
            status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
            generation=5,
        )
        await store_tm.save(caller_task, ctx)
        assert seen_generations == [0]
        assert caller_task.generation == 5
        got = await store_tm.get('conv-direct-1', ctx)
        assert got is not None
        assert got.generation == 0
    finally:
        await engine.dispose()


_F1_ARTIFACT_KEYS = {
    'artifactId',
    'name',
    'description',
    'parts',
    'metadata',
    'extensions',
}


def _assert_no_f1_fields(task: Task) -> None:
    """No field of the timeline feature, on the task or its artifacts."""
    assert not task.timeline
    assert not task.HasField('created_at')
    assert not task.HasField('updated_at')
    for artifact in task.artifacts:
        assert artifact.start_generation == 0
        assert artifact.end_generation == 0
        assert not artifact.HasField('updated_at')
        assert artifact.role == Role.ROLE_UNSPECIFIED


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


async def _drop_timeline_columns(
    engine: AsyncEngine, table_name: str, columns: tuple[str, ...]
) -> None:
    async with engine.begin() as conn:
        for column in columns:
            await conn.execute(
                text(f'ALTER TABLE {table_name} DROP COLUMN {column}')
            )


@pytest.mark.asyncio
@pytest.mark.timeout(20)
@pytest.mark.parametrize('with_columns', [True, False])
async def test_conversion_hooks_disable_timeline_tracking(
    tmp_path, with_columns: bool, caplog: pytest.LogCaptureFixture
) -> None:
    """With a conversion hook the store tracks no timeline, columns or not."""
    dsn = f'sqlite+aiosqlite:///{tmp_path / "conv_hooks.db"}'
    engine = create_async_engine(dsn)
    ctx = ServerCallContext()
    seen: list[Task] = []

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
        task = _timeline_task(model.id)
        task.context_id = model.context_id
        return task

    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        if not with_columns:
            await _drop_timeline_columns(engine, 'tasks', _TIMELINE_COLUMNS)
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
        await store.save(_timeline_task('conv-1'), ctx)
        got = await store.get('conv-1', ctx)

        assert store.tracks_generations is True
        assert store.tracks_timeline is False
        [hooked] = seen
        _assert_no_f1_fields(hooked)
        assert got is not None
        _assert_no_f1_fields(got)
        assert got.generation == 3
        for only in (
            {'core_to_model_conversion': _to_model},
            {'model_to_core_conversion': _to_core},
        ):
            assert (
                DatabaseTaskStore(engine=engine, **only).tracks_timeline  # type: ignore[arg-type]
                is False
            )
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_non_default_schema_and_case_sensitive_column_on_postgresql(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Detection honors non-default PostgreSQL schemas and exact column names."""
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
            await conn.execute(
                text(f'ALTER TABLE {schema_name}.tasks DROP COLUMN generation')
            )
            await conn.execute(
                text(
                    f'ALTER TABLE {schema_name}.task_events DROP COLUMN generation'
                )
            )
            # Quoted uppercase "GENERATION" must not match unquoted generation.
            await conn.execute(
                text(
                    f'ALTER TABLE {schema_name}.tasks ADD COLUMN "GENERATION" BIGINT'
                )
            )
            has_col = await conn.run_sync(
                _table_has_column, 'tasks', 'generation', schema_name
            )
            assert has_col is False

        store = DatabaseTaskStore(engine=engine, create_table=False)
        store.task_model = alt_task_model  # type: ignore[assignment]
        store._query_model = alt_task_model  # noqa: SLF001

        vstore = VersionedDatabaseTaskStore(engine=engine, create_table=False)
        vstore._db.task_model = alt_task_model  # type: ignore[assignment]  # noqa: SLF001
        vstore._db._query_model = alt_task_model  # noqa: SLF001
        vstore._event_model = alt_event_model  # type: ignore[assignment]  # noqa: SLF001
        vstore._version_model = alt_version_model  # type: ignore[assignment]  # noqa: SLF001

        stream = DatabaseTaskEventStream(
            engine=engine, create_table=False, poll_interval_s=0.02
        )
        stream._event_model = alt_event_model  # type: ignore[assignment]  # noqa: SLF001

        with caplog.at_level(logging.WARNING):
            t1 = Task(
                id='pg-schema-1',
                context_id='ctx-pg',
                status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
                generation=2,
            )
            await store.save(t1, ctx)
            got = await store.get('pg-schema-1', ctx)
            assert got is not None
            assert got.generation == 0
            assert store.tracks_generations is False

            t2 = Task(
                id='pg-schema-2',
                context_id='ctx-pg',
                status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
                generation=3,
            )
            await vstore.save(
                t2,
                event=t2,
                prev=None,
                prev_version=TaskVersion.MISSING,
                context=ctx,
            )
            got_v = await vstore.get('pg-schema-2', ctx)
            assert got_v is not None
            assert got_v.task.generation == 0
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
@pytest.mark.timeout(20)
@pytest.mark.parametrize('store_kind', ['plain', 'versioned'])
async def test_long_poll_get_task_returns_immediately_without_generation_column(
    db_dsn: str, store_kind: str
) -> None:
    """GetTask with current_generation returns immediately without holding."""
    engine = create_async_engine(db_dsn)
    try:
        await _drop_generation_column(engine, 'tasks')
        await _drop_generation_column(engine, 'task_events')

        store: TaskStore | VersionedTaskStore
        stream: DatabaseTaskEventStream | None = None
        if store_kind == 'plain':
            store = DatabaseTaskStore(engine=engine, create_table=False)
        else:
            store = VersionedDatabaseTaskStore(
                engine=engine, create_table=False
            )
            stream = DatabaseTaskEventStream(
                engine=engine, create_table=False, poll_interval_s=0.02
            )

        agent = _TwoTurnGatedAgent()
        handler = DefaultRequestHandlerV2(
            agent_executor=agent,
            task_store=store,
            agent_card=_agent_card(),
            event_stream=stream,
            long_poll_timeout=10.0,
        )
        ctx = ServerCallContext()
        try:
            task = await handler.on_message_send(
                SendMessageRequest(message=_message('lp-1')), ctx
            )
            assert isinstance(task, Task)
            assert task.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
            assert task.generation == 0

            # Non-terminal task: both current_generation=0 and >0 return at once
            # instead of waiting for long_poll_timeout (10s).
            for current_gen in (0, 5):
                fetched = await asyncio.wait_for(
                    handler.on_get_task(
                        GetTaskRequest(
                            id=task.id, current_generation=current_gen
                        ),
                        ctx,
                    ),
                    timeout=2.0,
                )
                assert fetched is not None
                assert fetched.id == task.id
                assert fetched.generation == 0
        finally:
            await handler.aclose()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.timeout(20)
async def test_long_poll_tolerates_stream_watch_errors_and_logs_unexpected(
    tmp_path, caplog: pytest.LogCaptureFixture
) -> None:
    """Long-poll ignores NotImplementedError from a proxy stream and logs unexpected errors."""

    class _ProxyStream(TaskEventStream):
        def __init__(self, wrapped: TaskEventStream) -> None:
            self._wrapped = wrapped

        @property
        def tracks_generations(self) -> bool:
            return self._wrapped.tracks_generations

        async def publish(
            self,
            task_id: str,
            event: VersionedEvent,
            context: ServerCallContext | None = None,
        ) -> None:
            await self._wrapped.publish(task_id, event)

        def subscribe(
            self,
            task_id: str,
            *,
            after: TaskVersion,
            context: ServerCallContext | None = None,
        ) -> AsyncGenerator[VersionedEvent, None]:
            return self._wrapped.subscribe(task_id, after=after)

        def subscribe_after_generation(
            self,
            task_id: str,
            *,
            after_generation: int,
            context: ServerCallContext | None = None,
        ) -> AsyncGenerator[VersionedEvent, None]:
            return self._wrapped.subscribe_after_generation(
                task_id, after_generation=after_generation, context=context
            )

        async def destroy(
            self, task_id: str, context: ServerCallContext | None = None
        ) -> None:
            await self._wrapped.destroy(task_id)

    class _FailingStream(TaskEventStream):
        @property
        def tracks_generations(self) -> bool:
            return True

        async def publish(
            self,
            task_id: str,
            event: VersionedEvent,
            context: ServerCallContext | None = None,
        ) -> None:
            del task_id, event, context

        async def subscribe(  # type: ignore[override]
            self,
            task_id: str,
            *,
            after: TaskVersion,
            context: ServerCallContext | None = None,
        ) -> AsyncGenerator[VersionedEvent, None]:
            del task_id, after, context
            if False:
                yield VersionedEvent(Task(), TaskVersion.MISSING)

        async def subscribe_after_generation(  # type: ignore[override]
            self,
            task_id: str,
            *,
            after_generation: int,
            context: ServerCallContext | None = None,
        ) -> AsyncGenerator[VersionedEvent, None]:
            del task_id, after_generation, context
            raise RuntimeError('stream watch exploded')
            yield  # pragma: no cover

        async def destroy(
            self, task_id: str, context: ServerCallContext | None = None
        ) -> None:
            del task_id, context

    dsn = f'sqlite+aiosqlite:///{tmp_path / "watch_err.db"}'
    engine = create_async_engine(dsn)
    ctx = ServerCallContext()
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        await _drop_generation_column(engine, 'task_events')

        # 1. Proxy wrapping uninitialized DatabaseTaskEventStream on un-migrated
        # task_events raises NotImplementedError inside _watch(); long-poll holds
        # and times out cleanly without raising.
        raw_stream = DatabaseTaskEventStream(
            engine=engine, create_table=False, poll_interval_s=0.02
        )
        handler1 = DefaultRequestHandlerV2(
            agent_executor=_TwoTurnGatedAgent(),
            task_store=InMemoryTaskStore(),
            agent_card=_agent_card(),
            event_stream=_ProxyStream(raw_stream),
            long_poll_timeout=0.15,
        )
        try:
            task1 = await handler1.on_message_send(
                SendMessageRequest(message=_message('we-1')), ctx
            )
            assert isinstance(task1, Task)
            res1 = await handler1.on_get_task(
                GetTaskRequest(
                    id=task1.id, current_generation=task1.generation
                ),
                ctx,
            )
            assert res1 is not None
            assert res1.id == task1.id
            assert raw_stream.tracks_generations is False
        finally:
            await handler1.aclose()

        # 2. Unexpected exception from subscribe_after_generation does not break
        # long-poll and is logged at WARNING level with the task id.
        handler2 = DefaultRequestHandlerV2(
            agent_executor=_TwoTurnGatedAgent(),
            task_store=InMemoryTaskStore(),
            agent_card=_agent_card(),
            event_stream=_FailingStream(),
            long_poll_timeout=0.15,
        )
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            try:
                task2 = await handler2.on_message_send(
                    SendMessageRequest(message=_message('we-2')), ctx
                )
                assert isinstance(task2, Task)
                res2 = await handler2.on_get_task(
                    GetTaskRequest(
                        id=task2.id, current_generation=task2.generation
                    ),
                    ctx,
                )
                assert res2 is not None
                assert res2.id == task2.id
            finally:
                await handler2.aclose()

        watch_warnings = [
            rec
            for rec in caplog.records
            if rec.levelno == logging.WARNING and task2.id in rec.getMessage()
        ]
        assert len(watch_warnings) == 1
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.timeout(20)
@pytest.mark.parametrize('store_kind', ['plain', 'versioned'])
async def test_if_generation_match_without_generation_column(
    db_dsn: str, store_kind: str
) -> None:
    """ifGenerationMatch is ignored on new tasks and rejected on follow-ups."""
    from a2a.types.a2a_pb2 import SendMessageConfiguration
    from a2a.utils.errors import UnsupportedOperationError

    engine = create_async_engine(db_dsn)
    try:
        await _drop_generation_column(engine, 'tasks')
        await _drop_generation_column(engine, 'task_events')

        store: TaskStore | VersionedTaskStore
        stream: DatabaseTaskEventStream | None = None
        if store_kind == 'plain':
            store = DatabaseTaskStore(engine=engine, create_table=False)
        else:
            store = VersionedDatabaseTaskStore(
                engine=engine, create_table=False
            )
            stream = DatabaseTaskEventStream(
                engine=engine, create_table=False, poll_interval_s=0.02
            )

        agent = _TwoTurnGatedAgent()
        handler = DefaultRequestHandlerV2(
            agent_executor=agent,
            task_store=store,
            agent_card=_agent_card(),
            event_stream=stream,
        )
        ctx = ServerCallContext()
        try:
            # New task: if_generation_match is ignored per spec.
            task = await handler.on_message_send(
                SendMessageRequest(
                    message=_message('igm-new'),
                    configuration=SendMessageConfiguration(
                        if_generation_match=99
                    ),
                ),
                ctx,
            )
            assert isinstance(task, Task)
            assert task.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
            assert task.generation == 0
            history_before = [m.message_id for m in task.history]

            # Follow-up (unary and streaming) with if_generation_match is
            # rejected with UnsupportedOperationError; nothing is saved and the
            # task is not failed.
            for expected_gen in (0, 1):
                with pytest.raises(
                    UnsupportedOperationError,
                    match='generation is not tracked.*migration',
                ):
                    await handler.on_message_send(
                        SendMessageRequest(
                            message=_message(f'igm-rej-{expected_gen}', task),
                            configuration=SendMessageConfiguration(
                                if_generation_match=expected_gen
                            ),
                        ),
                        ctx,
                    )

            with pytest.raises(
                UnsupportedOperationError,
                match='generation is not tracked.*migration',
            ):
                async for _ in handler.on_message_send_stream(
                    SendMessageRequest(
                        message=_message('igm-stream-rej', task),
                        configuration=SendMessageConfiguration(
                            if_generation_match=0
                        ),
                    ),
                    ctx,
                ):
                    pass

            still = await handler.on_get_task(GetTaskRequest(id=task.id), ctx)
            assert still is not None
            assert still.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
            assert still.generation == 0
            assert [m.message_id for m in still.history] == history_before

            # A follow-up without if_generation_match still succeeds cleanly.
            agent.release.set()
            done = await handler.on_message_send(
                SendMessageRequest(message=_message('igm-ok', task)), ctx
            )
            assert isinstance(done, Task)
            assert done.status.state == TaskState.TASK_STATE_COMPLETED
            assert done.generation == 0
        finally:
            await handler.aclose()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_subscribe_with_last_seen_generation_opens_with_snapshot_without_column(
    db_dsn: str,
) -> None:
    """SubscribeToTask with last_seen_generation opens with a Task snapshot."""
    engine_a = create_async_engine(db_dsn)
    engine_b = create_async_engine(db_dsn)
    try:
        await _drop_generation_column(engine_a, 'tasks')
        await _drop_generation_column(engine_a, 'task_events')

        store_a = VersionedDatabaseTaskStore(
            engine=engine_a, create_table=False
        )
        stream_a = DatabaseTaskEventStream(
            engine=engine_a, create_table=False, poll_interval_s=0.02
        )
        store_b = VersionedDatabaseTaskStore(
            engine=engine_b, create_table=False
        )
        stream_b = DatabaseTaskEventStream(
            engine=engine_b, create_table=False, poll_interval_s=0.02
        )
        agent_a = _TwoTurnGatedAgent()
        replica_a = DefaultRequestHandlerV2(
            agent_executor=agent_a,
            task_store=store_a,
            agent_card=_agent_card(),
            event_stream=stream_a,
        )
        replica_b = DefaultRequestHandlerV2(
            agent_executor=_TwoTurnGatedAgent(),
            task_store=store_b,
            agent_card=_agent_card(),
            event_stream=stream_b,
        )
        ctx = ServerCallContext()
        try:
            task = await replica_a.on_message_send(
                SendMessageRequest(message=_message('sub-1')), ctx
            )
            assert isinstance(task, Task)
            assert task.generation == 0

            # Start turn 2 on replica A, gated in WORKING.
            follow_up = asyncio.create_task(
                replica_a.on_message_send(
                    SendMessageRequest(message=_message('sub-2', task)), ctx
                )
            )
            await asyncio.wait_for(agent_a.working.wait(), timeout=5)
            await _wait_for_state(
                store_a, task.id, TaskState.TASK_STATE_WORKING, ctx
            )

            # Subscribe on replica B with last_seen_generation set: must open
            # with a Task snapshot (same as unset) and stream remaining events
            # with generation 0.
            gen_nonzero = replica_b.on_subscribe_to_task(
                SubscribeToTaskRequest(id=task.id, last_seen_generation=1), ctx
            )
            gen_zero = replica_b.on_subscribe_to_task(
                SubscribeToTaskRequest(id=task.id, last_seen_generation=0), ctx
            )
            async with (
                contextlib.aclosing(gen_nonzero),
                contextlib.aclosing(gen_zero),
            ):
                first_nonzero = await asyncio.wait_for(
                    gen_nonzero.__anext__(), timeout=5
                )
                first_zero = await asyncio.wait_for(
                    gen_zero.__anext__(), timeout=5
                )
                agent_a.release.set()

                await asyncio.wait_for(follow_up, timeout=10)
                rest_nonzero = await asyncio.wait_for(
                    _collect(gen_nonzero), timeout=10
                )
                rest_zero = await asyncio.wait_for(
                    _collect(gen_zero), timeout=10
                )

            events_nonzero = [first_nonzero, *rest_nonzero]
            events_zero = [first_zero, *rest_zero]

            for events in (events_nonzero, events_zero):
                assert events
                assert isinstance(events[0], Task)
                assert all(_event_generation(ev) == 0 for ev in events)
        finally:
            await replica_a.aclose()
            await replica_b.aclose()
    finally:
        await engine_a.dispose()
        await engine_b.dispose()


@pytest.mark.asyncio
@pytest.mark.timeout(20)
async def test_proxy_event_stream_subscribe_with_last_seen_generation_falls_back_to_snapshot(
    tmp_path,
) -> None:
    """Proxy stream wrapping DatabaseTaskEventStream on an un-migrated DB opens with a snapshot."""

    class _ProxyStream(TaskEventStream):
        def __init__(self, wrapped: TaskEventStream) -> None:
            self._wrapped = wrapped

        @property
        def tracks_generations(self) -> bool:
            return self._wrapped.tracks_generations

        async def publish(
            self,
            task_id: str,
            event: VersionedEvent,
            context: ServerCallContext | None = None,
        ) -> None:
            await self._wrapped.publish(task_id, event)

        def subscribe(
            self,
            task_id: str,
            *,
            after: TaskVersion,
            context: ServerCallContext | None = None,
        ) -> AsyncGenerator[VersionedEvent, None]:
            return self._wrapped.subscribe(task_id, after=after)

        def subscribe_after_generation(
            self,
            task_id: str,
            *,
            after_generation: int,
            context: ServerCallContext | None = None,
        ) -> AsyncGenerator[VersionedEvent, None]:
            return self._wrapped.subscribe_after_generation(
                task_id, after_generation=after_generation, context=context
            )

        async def destroy(
            self, task_id: str, context: ServerCallContext | None = None
        ) -> None:
            await self._wrapped.destroy(task_id)

    dsn = f'sqlite+aiosqlite:///{tmp_path / "proxy_stream.db"}'
    engine = create_async_engine(dsn)
    ctx = ServerCallContext()
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        await _drop_generation_column(engine, 'task_events')

        # Tasks table has generation (or an in-memory store is used), while
        # task_events lacks it and the stream is wrapped in a proxy that has
        # not been initialized yet.
        store = DatabaseTaskStore(engine=engine, create_table=False)
        raw_stream = DatabaseTaskEventStream(
            engine=engine, create_table=False, poll_interval_s=0.02
        )
        proxy_stream = _ProxyStream(raw_stream)
        handler = DefaultRequestHandlerV2(
            agent_executor=_TwoTurnGatedAgent(),
            task_store=store,
            agent_card=_agent_card(),
            event_stream=proxy_stream,
        )
        try:
            task = await handler.on_message_send(
                SendMessageRequest(message=_message('ps-1')), ctx
            )
            assert isinstance(task, Task)
            assert task.generation == 2

            # subscribe_after_generation raises NotImplementedError inside the
            # wrapped DatabaseTaskEventStream; handler falls back cleanly to
            # opening with a Task snapshot.
            sub = handler.on_subscribe_to_task(
                SubscribeToTaskRequest(id=task.id, last_seen_generation=1), ctx
            )
            async with contextlib.aclosing(sub):
                first = await asyncio.wait_for(sub.__anext__(), timeout=5)
            assert isinstance(first, Task)
            assert first.id == task.id
            assert first.generation == task.generation
            assert raw_stream.tracks_generations is False

            # Remote-replica branch: a handler without a local ActiveTask also
            # falls back cleanly to _subscribe_remote (snapshot + live events).
            remote_raw_stream = DatabaseTaskEventStream(
                engine=engine, create_table=False, poll_interval_s=0.02
            )
            remote_handler = DefaultRequestHandlerV2(
                agent_executor=_TwoTurnGatedAgent(),
                task_store=store,
                agent_card=_agent_card(),
                event_stream=_ProxyStream(remote_raw_stream),
            )
            try:
                remote_sub = remote_handler.on_subscribe_to_task(
                    SubscribeToTaskRequest(id=task.id, last_seen_generation=1),
                    ctx,
                )
                async with contextlib.aclosing(remote_sub):
                    remote_first = await asyncio.wait_for(
                        remote_sub.__anext__(), timeout=5
                    )
                assert isinstance(remote_first, Task)
                assert remote_first.id == task.id
                assert remote_first.generation == task.generation
                assert remote_raw_stream.tracks_generations is False
            finally:
                await remote_handler.aclose()
        finally:
            await handler.aclose()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.timeout(20)
async def test_subscribe_after_generation_propagates_not_implemented_after_first_event() -> (
    None
):
    """NotImplementedError raised after the first yielded event must propagate."""

    class _RaisesAfterFirstStream(TaskEventStream):
        @property
        def tracks_generations(self) -> bool:
            return True

        async def publish(
            self,
            task_id: str,
            event: VersionedEvent,
            context: ServerCallContext | None = None,
        ) -> None:
            del task_id, event, context

        async def subscribe(  # type: ignore[override]
            self,
            task_id: str,
            *,
            after: TaskVersion,
            context: ServerCallContext | None = None,
        ) -> AsyncGenerator[VersionedEvent, None]:
            del task_id, after, context
            if False:  # pragma: no cover
                yield

        async def subscribe_after_generation(  # type: ignore[override]
            self,
            task_id: str,
            *,
            after_generation: int,
            context: ServerCallContext | None = None,
        ) -> AsyncGenerator[VersionedEvent, None]:
            del after_generation, context
            yield VersionedEvent(
                TaskStatusUpdateEvent(
                    task_id=task_id,
                    context_id='ctx-1',
                    status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
                    generation=2,
                ),
                TaskVersion(2),
            )
            raise NotImplementedError('raised after first event')

        async def destroy(
            self, task_id: str, context: ServerCallContext | None = None
        ) -> None:
            del task_id, context

    store = InMemoryTaskStore()
    ctx = ServerCallContext()
    await store.save(
        Task(
            id='t-after-first',
            context_id='ctx-1',
            status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
            generation=2,
        ),
        ctx,
    )
    handler = DefaultRequestHandlerV2(
        agent_executor=_TwoTurnGatedAgent(),
        task_store=store,
        agent_card=_agent_card(),
        event_stream=_RaisesAfterFirstStream(),
    )
    try:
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
        assert len(received) == 1
        assert isinstance(received[0], TaskStatusUpdateEvent)
    finally:
        await handler.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_fail_task_recovery_stamps_generation_zero_without_column(
    db_dsn: str,
) -> None:
    """Recovery fail_task stamps generation 0 when the column is absent."""
    from a2a.server.cluster.recovery import fail_task

    engine = create_async_engine(db_dsn)
    try:
        await _drop_generation_column(engine, 'tasks')
        await _drop_generation_column(engine, 'task_events')

        store = VersionedDatabaseTaskStore(engine=engine, create_table=False)
        stream = DatabaseTaskEventStream(
            engine=engine, create_table=False, poll_interval_s=0.02
        )
        push_sender = _RecordingPushSender()
        plugin = _RecordingPlugin()
        agent = _TwoTurnGatedAgent()
        handler = DefaultRequestHandlerV2(
            agent_executor=agent,
            task_store=store,
            agent_card=_agent_card(),
            event_stream=stream,
            push_sender=push_sender,
            plugins=SequentialPluginManager(plugin),
        )
        ctx = ServerCallContext()
        try:
            task = await handler.on_message_send(
                SendMessageRequest(message=_message('rec-1')), ctx
            )
            assert isinstance(task, Task)
            assert task.generation == 0
            push_sender.generations.clear()
            plugin.task_generations.clear()
            plugin.event_generations.clear()

            failed = await fail_task(
                store,
                task.id,
                ctx,
                push_sender=push_sender,
                event_stream=stream,
            )
            assert failed is not None
            assert failed.task.status.state == TaskState.TASK_STATE_FAILED
            assert failed.task.generation == 0
            assert failed.event.generation == 0
            assert push_sender.generations == [0]

            stored = await store.get(task.id, ctx)
            assert stored is not None
            assert stored.task.status.state == TaskState.TASK_STATE_FAILED
            assert stored.task.generation == 0
            assert store.tracks_timeline is False
            _assert_no_timeline_fields(failed.task)
            _assert_no_timeline_fields(stored.task)
            assert failed.event.HasField('timestamp')

            # Handler._recover also honors generation 0 across plugins/push.
            task2 = await handler.on_message_send(
                SendMessageRequest(message=_message('rec-2')), ctx
            )
            assert isinstance(task2, Task)
            push_sender.generations.clear()
            plugin.task_generations.clear()
            plugin.event_generations.clear()

            await handler._recover(task2.id, ctx, 'test crash')  # noqa: SLF001
            stored2 = await store.get(task2.id, ctx)
            assert stored2 is not None
            assert stored2.task.status.state == TaskState.TASK_STATE_FAILED
            assert stored2.task.generation == 0
            assert push_sender.generations == [0]
            assert plugin.task_generations == [0]
            assert plugin.event_generations == [0]
        finally:
            await handler.aclose()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_work_queue_shutdown_recovery_stamps_generation_zero_without_column(
    db_dsn: str,
) -> None:
    """DatabaseWorkQueue shutdown recovery writes FAILED with generation 0
    when tasks and task_events lack the generation column."""
    from a2a.server.cluster import DatabaseWorkQueue
    from sqlalchemy import event as sa_event

    def _make_engine(dsn: str) -> AsyncEngine:
        eng = create_async_engine(dsn)
        if dsn.startswith('sqlite'):

            @sa_event.listens_for(eng.sync_engine, 'connect')
            def _sqlite_pragmas(dbapi_conn, _record) -> None:  # noqa: ANN001
                cursor = dbapi_conn.cursor()
                cursor.execute('PRAGMA journal_mode=WAL')
                cursor.execute('PRAGMA busy_timeout=5000')
                cursor.close()

        return eng

    def _failed(event: object) -> bool:
        status = getattr(event, 'status', None)
        return status is not None and (
            status.state == TaskState.TASK_STATE_FAILED
        )

    class _FailedPushSender(_RecordingPushSender):
        """Records the generations of FAILED pushes only."""

        async def send_notification(
            self, task_id: str, event: PushNotificationEvent
        ) -> None:
            if _failed(event):
                await super().send_notification(task_id, event)

    class _FailedPlugin(_RecordingPlugin):
        """Records the generations of transitions to FAILED only."""

        async def on_task_event(self, info: TaskEventInfo) -> None:
            if info.to_state == TaskState.TASK_STATE_FAILED:
                await super().on_task_event(info)

    engine_a = _make_engine(db_dsn)
    engine_b = _make_engine(db_dsn)
    try:
        await _drop_generation_column(engine_a, 'tasks')
        await _drop_generation_column(engine_a, 'task_events')

        store_a = VersionedDatabaseTaskStore(
            engine=engine_a, create_table=False
        )
        stream_a = DatabaseTaskEventStream(
            engine=engine_a, create_table=False, poll_interval_s=0.02
        )
        queue_a = DatabaseWorkQueue(
            engine_a,
            replica_name='no-gen-a',
            create_table=False,
            poll_interval=0.02,
        )
        store_b = VersionedDatabaseTaskStore(
            engine=engine_b, create_table=False
        )
        stream_b = DatabaseTaskEventStream(
            engine=engine_b, create_table=False, poll_interval_s=0.02
        )
        queue_b = DatabaseWorkQueue(
            engine_b,
            replica_name='no-gen-b',
            create_table=False,
            poll_interval=0.02,
        )
        push_a = _FailedPushSender()
        plugin_a = _FailedPlugin()
        agent_a = _TwoTurnGatedAgent()
        replica_a = DefaultRequestHandlerV2(
            agent_executor=agent_a,
            task_store=store_a,
            agent_card=_agent_card(),
            event_stream=stream_a,
            push_sender=push_a,
            plugins=SequentialPluginManager(plugin_a),
            work_queue=queue_a,
        )
        replica_b = DefaultRequestHandlerV2(
            agent_executor=_TwoTurnGatedAgent(),
            task_store=store_b,
            agent_card=_agent_card(),
            event_stream=stream_b,
            work_queue=queue_b,
        )
        await queue_a.start()
        await queue_b.start()
        ctx = ServerCallContext()
        try:
            task = await replica_a.on_message_send(
                SendMessageRequest(message=_message('wq-rec-1')), ctx
            )
            assert isinstance(task, Task)
            assert task.generation == 0

            # Start turn 2 on replica A, gated in WORKING.
            follow_up = asyncio.create_task(
                replica_a.on_message_send(
                    SendMessageRequest(message=_message('wq-rec-2', task)), ctx
                )
            )
            await asyncio.wait_for(agent_a.working.wait(), timeout=5)
            await _wait_for_state(
                store_a, task.id, TaskState.TASK_STATE_WORKING, ctx
            )

            # Subscribe on replica B to observe the recovered FAILED event.
            sub_b = replica_b.on_subscribe_to_task(
                SubscribeToTaskRequest(id=task.id), ctx
            )
            # The snapshot arrives once B's subscription is open, so B
            # cannot miss the FAILED event written on shutdown.
            received: list = [await asyncio.wait_for(anext(sub_b), timeout=5)]
            assert isinstance(received[0], Task)
            assert received[0].status.state == TaskState.TASK_STATE_WORKING

            async def _drain_b() -> None:
                async with contextlib.aclosing(sub_b):
                    async for ev in sub_b:
                        received.append(ev)

            sub_task = asyncio.create_task(_drain_b())

            # Graceful shutdown of A recovers its in-flight turn to FAILED.
            await replica_a.aclose()
            await asyncio.wait_for(sub_task, timeout=10)

            failed = await replica_b.on_get_task(
                GetTaskRequest(id=task.id), ctx
            )
            assert failed is not None
            assert failed.status.state == TaskState.TASK_STATE_FAILED
            assert failed.generation == 0
            assert push_a.generations == [0]
            assert plugin_a.task_generations == [0]
            assert plugin_a.event_generations == [0]
            assert received
            assert all(_event_generation(ev) == 0 for ev in received)
            assert isinstance(received[-1], TaskStatusUpdateEvent)
            assert received[-1].status.state == TaskState.TASK_STATE_FAILED

            agent_a.release.set()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(follow_up, timeout=5)
        finally:
            await replica_a.aclose()
            await replica_b.aclose()
    finally:
        await engine_a.dispose()
        await engine_b.dispose()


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
    text: str, message_id: str, task_id: str = ''
) -> SendMessageRequest:
    msg = Message(
        role=Role.ROLE_USER,
        message_id=message_id,
        parts=[Part(text=text)],
    )
    if task_id:
        msg.task_id = task_id
    return SendMessageRequest(message=msg)


class _LiveDriver:
    """Drives `DefaultRequestHandlerV2.on_send_live_message` with an async uplink."""

    def __init__(
        self,
        handler: DefaultRequestHandlerV2,
        first: object,
        context: ServerCallContext,
    ) -> None:
        from a2a.types.a2a_pb2 import StreamRequest

        self.events: list = []
        self._requests: asyncio.Queue[StreamRequest | None] = asyncio.Queue()
        self._requests.put_nowait(first)  # type: ignore[arg-type]
        self._changed = asyncio.Event()
        self._task = asyncio.create_task(
            self._read(handler.on_send_live_message(self._uplink(), context))
        )

    async def _uplink(self) -> AsyncIterator:
        while (req := await self._requests.get()) is not None:
            yield req

    async def _read(self, stream: AsyncIterator) -> None:
        try:
            async for event in stream:
                self.events.append(event)
                self._changed.set()
        finally:
            self._changed.set()

    def send(self, req: SendMessageRequest) -> None:
        from a2a.types.a2a_pb2 import StreamRequest

        self._requests.put_nowait(StreamRequest(request=req))

    async def until(self, predicate, timeout: float = 15.0):  # noqa: ANN001, ANN202
        async def _wait():  # noqa: ANN202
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

    async def end(self, timeout: float = 15.0) -> list:
        await asyncio.wait_for(self._task, timeout=timeout)
        return self.events

    async def close(self) -> None:
        self._task.cancel()
        await asyncio.gather(self._task, return_exceptions=True)


def _make_wal_engine(dsn: str) -> AsyncEngine:
    from sqlalchemy import event as sa_event

    eng = create_async_engine(dsn)
    if dsn.startswith('sqlite'):

        @sa_event.listens_for(eng.sync_engine, 'connect')
        def _sqlite_pragmas(dbapi_conn, _record) -> None:  # noqa: ANN001
            cursor = dbapi_conn.cursor()
            cursor.execute('PRAGMA journal_mode=WAL')
            cursor.execute('PRAGMA busy_timeout=5000')
            cursor.close()

    return eng


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_live_stream_stamps_generation_zero_without_column(
    db_dsn: str,
) -> None:
    """Live streams produce and forward generation 0 for all events when the generation column is absent."""
    from a2a.server.cluster import DatabaseWorkQueue
    from a2a.types.a2a_pb2 import StreamRequest

    engine_a = _make_wal_engine(db_dsn)
    engine_b = _make_wal_engine(db_dsn)
    try:
        await _drop_generation_column(engine_a, 'tasks')
        await _drop_generation_column(engine_a, 'task_events')

        store_a = VersionedDatabaseTaskStore(
            engine=engine_a, create_table=False
        )
        stream_a = DatabaseTaskEventStream(
            engine=engine_a, create_table=False, poll_interval_s=0.02
        )
        queue_a = DatabaseWorkQueue(
            engine_a,
            replica_name='live-no-gen-a',
            create_table=False,
            poll_interval=0.02,
        )
        store_b = VersionedDatabaseTaskStore(
            engine=engine_b, create_table=False
        )
        stream_b = DatabaseTaskEventStream(
            engine=engine_b, create_table=False, poll_interval_s=0.02
        )
        queue_b = DatabaseWorkQueue(
            engine_b,
            replica_name='live-no-gen-b',
            create_table=False,
            poll_interval=0.02,
        )
        agent_a = _LiveReadingAgent()
        replica_a = DefaultRequestHandlerV2(
            agent_executor=agent_a,
            task_store=store_a,
            agent_card=_agent_card(),
            event_stream=stream_a,
            work_queue=queue_a,
        )
        replica_b = DefaultRequestHandlerV2(
            agent_executor=_LiveReadingAgent(),
            task_store=store_b,
            agent_card=_agent_card(),
            event_stream=stream_b,
            work_queue=queue_b,
        )
        await queue_a.start()
        await queue_b.start()
        ctx = ServerCallContext()
        owner = None
        remote = None
        try:
            owner = _LiveDriver(
                replica_a,
                StreamRequest(request=_live_msg('read', 'm-1')),
                ctx,
            )
            snapshot = await owner.until(lambda e: isinstance(e, Task))
            assert snapshot.generation == 0
            task_id = snapshot.id
            await asyncio.wait_for(agent_a.reading.wait(), timeout=10)

            remote = _LiveDriver(
                replica_b,
                StreamRequest(subscribe=SubscribeToTaskRequest(id=task_id)),
                ctx,
            )
            remote_snap = await remote.until(lambda e: isinstance(e, Task))
            assert remote_snap.generation == 0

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
                    and e.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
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
        finally:
            if remote is not None:
                await remote.close()
            if owner is not None:
                await owner.close()
            await replica_a.aclose()
            await replica_b.aclose()
    finally:
        await engine_a.dispose()
        await engine_b.dispose()


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_live_subscribe_with_last_seen_generation_opens_with_snapshot_without_column(
    db_dsn: str,
) -> None:
    """Live subscribe with last_seen_generation opens with a snapshot when generation tracking is off."""
    from a2a.types.a2a_pb2 import StreamRequest

    for drop_tasks in (True, False):
        engine = create_async_engine(db_dsn)
        try:
            # Ensure fresh schema for each sub-case.
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.drop_all)
                await conn.run_sync(Base.metadata.create_all)
            if drop_tasks:
                await _drop_generation_column(engine, 'tasks')
            await _drop_generation_column(engine, 'task_events')

            store = VersionedDatabaseTaskStore(
                engine=engine, create_table=False
            )
            stream = DatabaseTaskEventStream(
                engine=engine, create_table=False, poll_interval_s=0.02
            )
            agent = _LiveReadingAgent()
            handler = DefaultRequestHandlerV2(
                agent_executor=agent,
                task_store=store,
                agent_card=_agent_card(),
                event_stream=stream,
            )
            ctx = ServerCallContext()
            driver = None
            try:
                task = await handler.on_message_send(
                    _live_msg('init', 'm-init'), ctx
                )
                assert isinstance(task, Task)
                if drop_tasks:
                    assert task.generation == 0

                driver = _LiveDriver(
                    handler,
                    StreamRequest(
                        subscribe=SubscribeToTaskRequest(
                            id=task.id, last_seen_generation=1
                        )
                    ),
                    ctx,
                )
                first = await driver.until(lambda _e: True)
                assert isinstance(first, Task)
                assert first.id == task.id
                if drop_tasks:
                    assert first.generation == 0

                driver.send(_live_msg('finish', 'm-fin'))
                events = await driver.end()
                assert isinstance(events[0], Task)
                assert isinstance(events[-1], TaskStatusUpdateEvent)
                assert events[-1].status.state == TaskState.TASK_STATE_COMPLETED
                if drop_tasks:
                    assert all(_event_generation(e) == 0 for e in events)
            finally:
                if driver is not None:
                    await driver.close()
                await handler.aclose()
        finally:
            await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_live_if_generation_match_rejected_without_column(
    db_dsn: str,
) -> None:
    """if_generation_match on a live stream without the generation column fails with UnsupportedOperationError."""
    from a2a.types.a2a_pb2 import (
        SendMessageConfiguration,
        StreamError,
        StreamRequest,
    )
    from a2a.utils.errors import UnsupportedOperationError

    grpc = pytest.importorskip('grpc')
    from a2a.client.transports.grpc import _map_grpc_error
    from a2a.server.request_handlers import GrpcHandler
    from a2a.types import a2a_pb2_grpc

    engine = create_async_engine(db_dsn)
    try:
        await _drop_generation_column(engine, 'tasks')
        await _drop_generation_column(engine, 'task_events')

        store = VersionedDatabaseTaskStore(engine=engine, create_table=False)
        stream = DatabaseTaskEventStream(
            engine=engine, create_table=False, poll_interval_s=0.02
        )
        handler = DefaultRequestHandlerV2(
            agent_executor=_LiveReadingAgent(),
            task_store=store,
            agent_card=_agent_card(),
            event_stream=stream,
        )
        server = grpc.aio.server()
        port = server.add_insecure_port('[::]:0')
        a2a_pb2_grpc.add_A2AServiceServicer_to_server(
            GrpcHandler(handler), server
        )
        await server.start()
        ctx = ServerCallContext()
        driver = None
        try:
            task = await handler.on_message_send(
                _live_msg('init', 'm-init'), ctx
            )
            assert isinstance(task, Task)
            assert task.generation == 0

            # 1) Opening live request with if_generation_match fails as RPC error.
            opening_req = _live_msg('bad-open', 'm-bad-open', task_id=task.id)
            opening_req.configuration.CopyFrom(
                SendMessageConfiguration(if_generation_match=0)
            )
            channel = grpc.aio.insecure_channel(f'localhost:{port}')
            try:
                stub = a2a_pb2_grpc.A2AServiceStub(channel)
                call = stub.SendLiveMessage(metadata=[('a2a-version', '1.1')])
                await call.write(StreamRequest(request=opening_req))
                await call.done_writing()
                with pytest.raises(grpc.aio.AioRpcError) as rpc_exc:
                    await call.read()
                with pytest.raises(
                    UnsupportedOperationError, match='ifGenerationMatch'
                ):
                    _map_grpc_error(rpc_exc.value)
            finally:
                await channel.close()

            stored_after_open = await store.get(task.id, ctx)
            assert stored_after_open is not None
            assert [m.message_id for m in stored_after_open.task.history] == [
                'm-init'
            ]

            # 2) Later uplink with if_generation_match yields an in-band StreamError
            #    and saves nothing; subsequent uplink without it succeeds.
            driver = _LiveDriver(
                handler,
                StreamRequest(subscribe=SubscribeToTaskRequest(id=task.id)),
                ctx,
            )
            snap = await driver.until(lambda e: isinstance(e, Task))
            assert snap.generation == 0

            bad_uplink = _live_msg('bad-up', 'm-bad-up', task_id=task.id)
            bad_uplink.configuration.CopyFrom(
                SendMessageConfiguration(if_generation_match=0)
            )
            driver.send(bad_uplink)
            err = await driver.until(lambda e: isinstance(e, StreamError))
            assert err.code == 'FAILED_PRECONDITION'
            assert 'ifGenerationMatch' in err.message
            assert err.reference_id == 'm-bad-up'

            stored_after_uplink = await store.get(task.id, ctx)
            assert stored_after_uplink is not None
            assert [m.message_id for m in stored_after_uplink.task.history] == [
                'm-init'
            ]

            driver.send(_live_msg('finish', 'm-finish'))
            events = await driver.end()
            assert any(
                isinstance(e, TaskStatusUpdateEvent)
                and e.status.state == TaskState.TASK_STATE_COMPLETED
                for e in events
            )
            non_errors = [e for e in events if not isinstance(e, StreamError)]
            assert all(_event_generation(e) == 0 for e in non_errors)
        finally:
            if driver is not None:
                await driver.close()
            await server.stop(0)
            await handler.aclose()
    finally:
        await engine.dispose()


async def _stored_artifact_dicts(engine: AsyncEngine) -> list[dict]:
    import json

    async with engine.connect() as conn:
        rows = (await conn.execute(text('SELECT artifacts FROM tasks'))).all()
    dicts: list[dict] = []
    for (raw,) in rows:
        value = json.loads(raw) if isinstance(raw, str) else raw
        dicts.extend(value or [])
    return dicts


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


def _assert_payload_without_f1_fields(payload: object) -> None:
    if isinstance(payload, Task):
        _assert_no_f1_fields(payload)
    elif isinstance(payload, TaskArtifactUpdateEvent):
        assert payload.artifact.start_generation == 0
        assert payload.artifact.end_generation == 0
        assert not payload.artifact.HasField('updated_at')
        assert payload.artifact.role == Role.ROLE_UNSPECIFIED


@pytest.mark.timeout(30)
@pytest.mark.parametrize('revision', ['b5e3d1c8a2f7', 'c4f2a91e7d30'])
def test_untracked_timeline_stores_only_fields_older_releases_read(
    tmp_path, revision: str
) -> None:
    """Without the timeline columns the artifacts JSON has only older keys.

    `b5e3d1c8a2f7` is the newest table shape of release 1.4.0 (no
    `generation`); `c4f2a91e7d30` has `generation` but no timeline columns.
    """
    pytest.importorskip('alembic', reason='Alembic required for migration test')
    db_path = tmp_path / 'f1.db'
    async_url = f'sqlite+aiosqlite:///{db_path}'
    _create_pre_migration_tables(db_path)
    _upgrade(async_url, revision)

    async def _run() -> list[Task]:
        engine = create_async_engine(async_url)
        store = VersionedDatabaseTaskStore(engine=engine, create_table=False)
        ctx = ServerCallContext()
        try:
            tm = TaskManager(
                task_store=store,
                context=ctx,
                task_id=None,
                context_id=None,
                initial_message=_message('f1-m1'),
            )
            created = Task(
                id='f1',
                context_id='ctx',
                status=TaskStatus(state=TaskState.TASK_STATE_SUBMITTED),
                artifacts=[Artifact(artifact_id='a-0', parts=[Part(text='0')])],
            )
            await tm.save_task_event(created)
            await tm.save_task_event(
                TaskStatusUpdateEvent(
                    task_id='f1',
                    context_id='ctx',
                    status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
                )
            )
            await tm.save_task_event(
                TaskArtifactUpdateEvent(
                    task_id='f1',
                    context_id='ctx',
                    artifact=Artifact(
                        artifact_id='a-1', parts=[Part(text='x')]
                    ),
                )
            )
            returned = await tm.save_task_event(
                TaskArtifactUpdateEvent(
                    task_id='f1',
                    context_id='ctx',
                    append=True,
                    artifact=Artifact(
                        artifact_id='a-1', parts=[Part(text='y')]
                    ),
                )
            )
            assert returned is not None
            replacement = Task()
            replacement.CopyFrom(returned)
            replacement.artifacts.add(artifact_id='a-2', parts=[Part(text='z')])
            await tm.save_task_event(replacement)
            stored = await store.get('f1', ctx)
            assert stored is not None
            dicts = await _stored_artifact_dicts(engine)
            assert len(dicts) == 3
            for artifact in dicts:
                assert set(artifact) <= _F1_ARTIFACT_KEYS
            for payload in await _logged_payloads(engine):
                _assert_payload_without_f1_fields(payload)
            return [created, returned, replacement, stored.task]
        finally:
            await engine.dispose()

    for task in asyncio.run(_run()):
        _assert_no_f1_fields(task)


@pytest.mark.asyncio
@pytest.mark.timeout(20)
async def test_tracked_timeline_stores_agent_role_on_artifacts(
    tmp_path,
) -> None:
    """With the timeline columns every agent artifact has `ROLE_AGENT`.

    Covers artifacts of the initial Task, a new artifact, an appended chunk
    and a replacement Task, in the artifacts JSON, the event log and reads.
    """
    dsn = f'sqlite+aiosqlite:///{tmp_path / "role.db"}'
    engine = create_async_engine(dsn)
    ctx = ServerCallContext()
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        store = VersionedDatabaseTaskStore(engine=engine, create_table=False)
        tm = TaskManager(
            task_store=store,
            context=ctx,
            task_id=None,
            context_id=None,
            initial_message=_message('role-m1'),
        )
        created = Task(
            id='role',
            context_id='ctx',
            status=TaskStatus(state=TaskState.TASK_STATE_SUBMITTED),
            artifacts=[Artifact(artifact_id='a-0', parts=[Part(text='0')])],
        )
        await tm.save_task_event(created)
        new = TaskArtifactUpdateEvent(
            task_id='role',
            context_id='ctx',
            artifact=Artifact(artifact_id='a-1', parts=[Part(text='x')]),
        )
        await tm.save_task_event(new)
        chunk = TaskArtifactUpdateEvent(
            task_id='role',
            context_id='ctx',
            append=True,
            artifact=Artifact(artifact_id='a-1', parts=[Part(text='y')]),
        )
        returned = await tm.save_task_event(chunk)
        assert returned is not None
        replacement = Task()
        replacement.CopyFrom(returned)
        replacement.artifacts.add(artifact_id='a-2', parts=[Part(text='z')])
        await tm.save_task_event(replacement)

        assert store.tracks_timeline is True
        for artifact in (new.artifact, chunk.artifact):
            assert artifact.role == Role.ROLE_AGENT
        stored = await store.get('role', ctx)
        assert stored is not None
        for task in (created, returned, replacement, stored.task):
            assert task.artifacts
            for artifact in task.artifacts:
                assert artifact.role == Role.ROLE_AGENT
        dicts = await _stored_artifact_dicts(engine)
        assert len(dicts) == 3
        for artifact in dicts:
            assert artifact['role'] == 'ROLE_AGENT'
        payloads = await _logged_payloads(engine)
        assert payloads
        for payload in payloads:
            if isinstance(payload, Task):
                assert all(a.role == Role.ROLE_AGENT for a in payload.artifacts)
            elif isinstance(payload, TaskArtifactUpdateEvent):
                assert payload.artifact.role == Role.ROLE_AGENT
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.timeout(20)
async def test_lazy_first_save_on_pre_timeline_table(tmp_path) -> None:
    """A first write with no prior read stores none of the timeline fields."""
    dsn = f'sqlite+aiosqlite:///{tmp_path / "lazy.db"}'
    engine = create_async_engine(dsn)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        await _drop_timeline_columns(engine, 'tasks', _TIMELINE_COLUMNS)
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
            assert saved.generation == 1
            assert store.tracks_timeline is False
            _assert_no_f1_fields(saved)
        for artifact in await _stored_artifact_dicts(engine):
            assert set(artifact) <= _F1_ARTIFACT_KEYS
        payloads = await _logged_payloads(engine)
        assert payloads
        for payload in payloads:
            _assert_payload_without_f1_fields(payload)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.timeout(20)
@pytest.mark.parametrize(
    'missing',
    [('timeline',), ('created_at',), ('timeline', 'updated_at')],
)
async def test_partial_timeline_columns_count_as_untracked(
    tmp_path, missing: tuple[str, ...], caplog: pytest.LogCaptureFixture
) -> None:
    dsn = f'sqlite+aiosqlite:///{tmp_path / "partial_tl.db"}'
    engine = create_async_engine(dsn)
    ctx = ServerCallContext()
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        await _drop_timeline_columns(engine, 'tasks', missing)
        store = DatabaseTaskStore(engine=engine, create_table=False)
        with caplog.at_level(logging.WARNING):
            await store.save(_timeline_task('partial'), ctx)
            got = await store.get('partial', ctx)
        assert store.tracks_generations is True
        assert store.tracks_timeline is False
        assert got is not None
        assert got.generation == 3
        _assert_no_f1_fields(got)
        assert len(_timeline_warnings(caplog.records)) == 1
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_late_pre_timeline_table_with_create_table_false(
    tmp_path, caplog: pytest.LogCaptureFixture
) -> None:
    """A table created later at c4f2a91e7d30 is detected on first use."""
    dsn = f'sqlite+aiosqlite:///{tmp_path / "late_tl.db"}'
    engine = create_async_engine(dsn)
    ctx = ServerCallContext()
    try:
        plain = DatabaseTaskStore(engine=engine, create_table=False)
        versioned = VersionedDatabaseTaskStore(
            engine=engine, create_table=False
        )
        with caplog.at_level(logging.WARNING):
            await plain.initialize()
            await versioned.initialize()
            assert _timeline_warnings(caplog.records) == []

            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            await _drop_timeline_columns(engine, 'tasks', _TIMELINE_COLUMNS)

            await plain.save(_timeline_task('late-1'), ctx)
            got = await plain.get('late-1', ctx)
            task2 = _timeline_task('late-2')
            await versioned.save(
                task2,
                event=task2,
                prev=None,
                prev_version=TaskVersion.MISSING,
                context=ctx,
            )
            got2 = await versioned.get('late-2', ctx)
        assert plain.tracks_timeline is False
        assert versioned.tracks_generations is True
        assert versioned.tracks_timeline is False
        assert got is not None
        assert got2 is not None
        _assert_no_f1_fields(got)
        _assert_no_f1_fields(got2.task)
        assert got2.task.generation == 3
        for payload in await _logged_payloads(engine):
            _assert_payload_without_f1_fields(payload)
        assert len(_timeline_warnings(caplog.records)) == 2
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.timeout(20)
async def test_table_has_columns(tmp_path) -> None:
    """All names must be present; SQLite matches case-insensitively."""
    from types import SimpleNamespace

    dsn = f'sqlite+aiosqlite:///{tmp_path / "has_cols.db"}'
    engine = create_async_engine(dsn)
    try:
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    'CREATE TABLE t (id INTEGER, TIMELINE TEXT, Created_At TEXT)'
                )
            )
            assert await conn.run_sync(
                _table_has_columns, 't', ('timeline', 'created_at')
            )
            assert not await conn.run_sync(
                _table_has_columns, 't', ('timeline', 'updated_at')
            )
            assert (
                await conn.run_sync(_table_has_columns, 'absent', ('timeline',))
                is None
            )
    finally:
        await engine.dispose()

    fake_conn = SimpleNamespace(dialect=SimpleNamespace(name='postgresql'))
    fake_inspector = SimpleNamespace(
        has_table=lambda _t, schema=None: True,
        get_columns=lambda _t, schema=None: [
            {'name': 'TIMELINE'},
            {'name': 'created_at'},
        ],
    )
    with patch('a2a.server.models.inspect', return_value=fake_inspector):
        assert not _table_has_columns(fake_conn, 't', ('timeline',))  # type: ignore[arg-type]
        assert _table_has_columns(fake_conn, 't', ('TIMELINE', 'created_at'))  # type: ignore[arg-type]


async def _seed_logged_timeline_events(
    engine: AsyncEngine, task_id: str, ctx: ServerCallContext
) -> None:
    """Writes a task and log rows carrying every field of the timeline."""
    seed = VersionedDatabaseTaskStore(engine=engine, create_table=False)
    task = _timeline_task(task_id)
    task.generation = 1
    await seed.save(
        task,
        event=task,
        prev=None,
        prev_version=TaskVersion.MISSING,
        context=ctx,
    )
    artifact = TaskArtifactUpdateEvent(
        task_id=task_id,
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
    done = TaskStatusUpdateEvent(
        task_id=task_id,
        context_id='ctx',
        generation=3,
        status=TaskStatus(state=TaskState.TASK_STATE_COMPLETED),
        timestamp={'seconds': 4_000},
    )
    owner = resolve_user_scope(ctx)
    async with engine.begin() as conn:
        await conn.execute(
            insert(TaskEventModel).values(
                [
                    {
                        'task_id': task_id,
                        'owner': owner,
                        'task_version': version,
                        'generation': event.generation,
                        'event_data': to_stream_response(
                            event
                        ).SerializeToString(),
                    }
                    for version, event in ((2, artifact), (3, done))
                ]
            )
        )


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_logged_events_are_cleaned_like_written_events(
    tmp_path,
) -> None:
    """Log rows written with timeline fields reach readers without them."""
    from a2a.server.cluster.database_event_stream import _logged_event

    dsn = f'sqlite+aiosqlite:///{tmp_path / "logged.db"}'
    engine = create_async_engine(dsn)
    ctx = ServerCallContext()
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        await _seed_logged_timeline_events(engine, 'logged', ctx)
        await _drop_timeline_columns(engine, 'tasks', _TIMELINE_COLUMNS)

        store = VersionedDatabaseTaskStore(engine=engine, create_table=False)
        stream = DatabaseTaskEventStream(
            engine=engine, create_table=False, poll_interval_s=0.02
        )
        await store.initialize()
        assert store.tracks_generations is True
        assert store.tracks_timeline is False

        # The handler's subscription path (_tail_events).
        handler = DefaultRequestHandlerV2(
            agent_executor=_TwoTurnGatedAgent(),
            task_store=store,
            agent_card=_agent_card(),
            event_stream=stream,
        )
        try:
            sub_events = await asyncio.wait_for(
                _collect(
                    handler.on_subscribe_to_task(
                        SubscribeToTaskRequest(id='logged'),
                        ctx,
                    )
                ),
                timeout=10,
            )
        finally:
            await handler.aclose()
        assert [type(ev).__name__ for ev in sub_events][-2:] == [
            'TaskArtifactUpdateEvent',
            'TaskStatusUpdateEvent',
        ]
        for event in sub_events:
            _assert_payload_without_f1_fields(event)
        assert sub_events[-1].timestamp.seconds == 4_000

        # TaskStreams.tail_remote_live, anchored before the log rows.
        streams = handler._task_streams  # noqa: SLF001
        live = await asyncio.wait_for(
            _collect(streams.tail_remote_live('logged', ctx)), timeout=10
        )
        assert [type(ev).__name__ for ev in live] == [
            'Task',
            'TaskArtifactUpdateEvent',
            'TaskStatusUpdateEvent',
        ]
        for event in live:
            _assert_payload_without_f1_fields(event)

        # TaskStreams.resume_live_from_generation (SendLiveMessage resume).
        assert await streams.can_resume_from_generation()
        resumed = await asyncio.wait_for(
            _collect(streams.resume_live_from_generation('logged', 1, ctx)),
            timeout=10,
        )
        assert [type(ev).__name__ for ev in resumed] == [
            'TaskArtifactUpdateEvent',
            'TaskStatusUpdateEvent',
        ]
        for event in resumed:
            _assert_payload_without_f1_fields(event)
        assert resumed[0].generation == 2

        # The log reader itself, without generation tracking.
        raw = to_stream_response(_timeline_task('raw')).SerializeToString()
        parsed = _logged_event(raw, 5, clear_generation=True)
        assert isinstance(parsed, Task)
        assert parsed.generation == 0
        _assert_no_f1_fields(parsed)
        kept = _logged_event(raw, 5)
        assert isinstance(kept, Task)
        assert kept.timeline
    finally:
        await engine.dispose()


class _FanOutStream(TaskEventStream):
    """Hands the same event objects to every subscriber, like an in-process broker."""

    def __init__(self, events: list[VersionedEvent]) -> None:
        self.events = events

    @property
    def tracks_generations(self) -> bool:
        return True

    async def publish(self, task_id: str, event: VersionedEvent) -> None:
        raise NotImplementedError

    async def subscribe(  # type: ignore[override]
        self,
        task_id: str,
        *,
        after: TaskVersion,
        context: ServerCallContext | None = None,
    ) -> AsyncGenerator[VersionedEvent, None]:
        for versioned in self.events:
            if versioned.version.is_after(after):
                yield versioned

    async def subscribe_after_generation(  # type: ignore[override]
        self,
        task_id: str,
        *,
        after_generation: int,
        context: ServerCallContext | None = None,
    ) -> AsyncGenerator[VersionedEvent, None]:
        for versioned in self.events:
            if versioned.event.generation > after_generation:
                yield versioned

    async def destroy(self, task_id: str) -> None:
        pass


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_cleaning_for_one_subscriber_leaves_shared_events_unchanged() -> (
    None
):
    """Read-side cleaning copies an event instead of changing it in place.

    Every read-side site reads the same event objects from one fan-out
    stream for a store without timeline columns; the objects, which other
    subscribers of the stream also receive, keep every field.
    """

    class _PreTimelineStore(InMemoryTaskStore):
        @property
        def tracks_timeline(self) -> bool:
            return False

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
    shared_done = TaskStatusUpdateEvent(
        task_id='shared',
        context_id='ctx',
        generation=3,
        status=TaskStatus(state=TaskState.TASK_STATE_COMPLETED),
        timestamp={'seconds': 4_000},
    )
    shared = [shared_task, shared_artifact, shared_done]
    originals = [type(e).FromString(e.SerializeToString()) for e in shared]
    stream = _FanOutStream(
        [
            VersionedEvent(event=e, version=TaskVersion(n))
            for n, e in enumerate(shared, start=1)
        ]
    )
    store = _PreTimelineStore()
    ctx = ServerCallContext()
    seed = _timeline_task('shared')
    seed.status.state = TaskState.TASK_STATE_WORKING
    await store.save(seed, ctx)
    handler = DefaultRequestHandlerV2(
        agent_executor=_TwoTurnGatedAgent(),
        task_store=store,
        agent_card=_agent_card(),
        event_stream=stream,
    )
    streams = handler._task_streams  # noqa: SLF001
    params = SendMessageRequest(
        message=Message(message_id='m', task_id='shared')
    )

    async def _fake_turn_events(
        subscription, admission, *, live=False, context=None
    ):  # noqa: ANN001, ARG001
        async for versioned in subscription:
            yield versioned.event

    results: dict[str, list[object]] = {}
    try:
        results['tail_events'] = await _collect(
            handler._tail_events(  # noqa: SLF001
                stream.subscribe('shared', after=TaskVersion.MISSING),
                current_generation=0,
                context=ServerCallContext(),
                after=TaskVersion.MISSING,
            )
        )
        # tail_remote_live replays after the stored snapshot's version; the
        # in-memory store reports none, so every log event is newer.
        results['tail_remote_live'] = (
            await _collect(streams.tail_remote_live('shared', ctx))
        )[1:]
        results['resume_live'] = await _collect(
            streams.resume_live_from_generation('shared', 0, ctx)
        )
        with patch(
            'a2a.server.request_handlers.default_request_handler_v2._turn_events',
            _fake_turn_events,
        ):
            results['forwarded'] = await _collect(
                handler._forwarded_events(  # noqa: SLF001
                    'shared', TaskVersion.MISSING, None, params, ctx
                )
            )
            results['forwarded_live'] = await _collect(
                handler.forwarded_live_new_task_events(
                    'shared', None, params, ctx
                )
            )
    finally:
        await handler.aclose()

    for site, events in results.items():
        assert events, site
        for event in events:
            _assert_payload_without_f1_fields(event)
        # Nothing to clear on the status event, so it is passed on as is;
        # the others are cleaned copies.
        assert events[-1] is shared_done, site
        assert all(e is not shared_artifact for e in events), site
        assert all(e is not shared_task for e in events), site
    # The objects every other subscriber of the stream receives.
    assert shared == originals


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_cleaning_without_generations_copies_shared_events() -> None:
    """Without generation tracking, shared events with a generation are copied.

    Two subscribers read the same status and message update objects from one
    fan-out stream; each gets a copy with `generation` 0, and the shared
    objects keep their generation.
    """

    class _NoGenerationStore(InMemoryTaskStore):
        @property
        def tracks_generations(self) -> bool:
            return False

    shared_message = TaskMessageUpdateEvent(
        task_id='nogen',
        context_id='ctx',
        generation=2,
        message=Message(message_id='m-2', role=Role.ROLE_USER),
    )
    shared_done = TaskStatusUpdateEvent(
        task_id='nogen',
        context_id='ctx',
        generation=3,
        status=TaskStatus(state=TaskState.TASK_STATE_COMPLETED),
    )
    shared = [shared_message, shared_done]
    originals = [type(e).FromString(e.SerializeToString()) for e in shared]
    stream = _FanOutStream(
        [
            VersionedEvent(event=e, version=TaskVersion(n))
            for n, e in enumerate(shared, start=1)
        ]
    )
    store = _NoGenerationStore()
    ctx = ServerCallContext()
    seed = Task(
        id='nogen',
        context_id='ctx',
        status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
    )
    await store.save(seed, ctx)
    handler = DefaultRequestHandlerV2(
        agent_executor=_TwoTurnGatedAgent(),
        task_store=store,
        agent_card=_agent_card(),
        event_stream=stream,
    )
    streams = handler._task_streams  # noqa: SLF001
    try:
        first, second = await asyncio.gather(
            _collect(streams.tail_remote_live('nogen', ctx)),
            _collect(streams.tail_remote_live('nogen', ctx)),
        )
        tailed = await _collect(
            handler._tail_events(  # noqa: SLF001
                stream.subscribe('nogen', after=TaskVersion.MISSING),
                current_generation=0,
                context=ServerCallContext(),
                after=TaskVersion.MISSING,
            )
        )
    finally:
        await handler.aclose()

    for events in (first[1:], second[1:]):
        assert [type(e) for e in events] == [
            TaskMessageUpdateEvent,
            TaskStatusUpdateEvent,
        ]
        for event, original in zip(events, shared, strict=True):
            assert event is not original
            assert event.generation == 0
    assert first[1] is not second[1]
    [done] = tailed
    assert done is not shared_done
    assert done.generation == 0
    assert shared == originals


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize('live', [False, True])
@pytest.mark.parametrize('kind', ['plain', 'copying', 'versioned', 'foreign'])
async def test_forwarded_new_task_stream_on_an_untouched_store(
    tmp_path, live: bool, kind: str
) -> None:
    """A forwarded new task is cleaned although nothing read the store yet.

    The handler initializes the SDK's lazy database stores (also when
    wrapped) before reading their flags, and calls nothing on other stores.
    """
    from a2a.server.tasks.copying_task_store import CopyingTaskStoreAdapter

    dsn = f'sqlite+aiosqlite:///{tmp_path / "fwd_new.db"}'
    engine = create_async_engine(dsn)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        await _drop_timeline_columns(engine, 'tasks', _TIMELINE_COLUMNS)

        class _ForeignStore(InMemoryTaskStore):
            calls = 0

            async def initialize(self, config) -> None:  # noqa: ANN001
                type(self).calls += 1

        db = DatabaseTaskStore(engine=engine, create_table=False)
        store: TaskStore | VersionedTaskStore = {
            'plain': lambda: db,
            'copying': lambda: CopyingTaskStoreAdapter(db),
            'versioned': lambda: VersionedDatabaseTaskStore(
                engine=engine, create_table=False
            ),
            'foreign': _ForeignStore,
        }[kind]()
        logged = _timeline_task('fwd-new')
        logged.generation = 1
        logged.status.state = TaskState.TASK_STATE_COMPLETED

        async def _fake_turn_events(
            subscription, admission, *, live=False, context=None
        ):  # noqa: ANN001, ARG001
            yield logged

        stream = _FanOutStream([])
        with warnings.catch_warnings():
            warnings.simplefilter('ignore')
            handler = DefaultRequestHandlerV2(
                agent_executor=_TwoTurnGatedAgent(),
                task_store=store,
                agent_card=_agent_card(),
                event_stream=stream,
            )
        params = SendMessageRequest(
            message=Message(message_id='m', task_id='fwd-new')
        )
        ctx = ServerCallContext()
        try:
            with patch(
                'a2a.server.request_handlers.default_request_handler_v2._turn_events',
                _fake_turn_events,
            ):
                if live:
                    events = await _collect(
                        handler.forwarded_live_new_task_events(
                            'fwd-new', None, params, ctx
                        )
                    )
                else:
                    events = await _collect(
                        handler._forwarded_events(  # noqa: SLF001
                            'fwd-new', TaskVersion.MISSING, None, params, ctx
                        )
                    )
        finally:
            await handler.aclose()

        [event] = events
        assert isinstance(event, Task)
        if kind == 'foreign':
            # Reports tracking; nothing is called on it.
            assert _ForeignStore.calls == 0
            assert event.timeline
        else:
            assert store.tracks_timeline is False
            _assert_no_f1_fields(event)
            assert event.generation == 1
        # The logged object itself is not changed.
        assert logged.timeline
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_initialize_builtin_store_leaves_a_third_party_store_alone() -> (
    None
):
    """A store that is not one of the SDK's stores is not called."""
    from unittest.mock import AsyncMock

    class _ThirdPartyStore(TaskStore):
        def __init__(self) -> None:
            self.initialize = AsyncMock()

        async def save(self, task, context):  # noqa: ANN001
            raise NotImplementedError

        async def get(self, task_id, context):  # noqa: ANN001
            raise NotImplementedError

        async def list(self, params, context):  # noqa: ANN001
            raise NotImplementedError

        async def delete(self, task_id, context):  # noqa: ANN001
            raise NotImplementedError

    store = _ThirdPartyStore()
    handler = DefaultRequestHandlerV2(
        agent_executor=_TwoTurnGatedAgent(),
        task_store=store,
        agent_card=_agent_card(),
    )
    try:
        await handler._initialize_builtin_store()  # noqa: SLF001
    finally:
        await handler.aclose()
    store.initialize.assert_not_called()


@pytest.mark.asyncio
async def test_initialize_builtin_store_without_the_database_modules(
    tmp_path,
) -> None:
    """Without the database extra the store is left as it is, without error."""
    import sys

    engine = create_async_engine(
        f'sqlite+aiosqlite:///{tmp_path / "no_extra.db"}'
    )
    try:
        db = DatabaseTaskStore(engine=engine, create_table=False)
        handler = DefaultRequestHandlerV2(
            agent_executor=_TwoTurnGatedAgent(),
            task_store=db,
            agent_card=_agent_card(),
        )
        blocked = {
            'a2a.server.cluster.database_task_store': None,
            'a2a.server.tasks.database_task_store': None,
        }
        try:
            with patch.dict(sys.modules, blocked):
                await handler._initialize_builtin_store()  # noqa: SLF001
        finally:
            await handler.aclose()
        assert db._initialized is False  # noqa: SLF001
    finally:
        await engine.dispose()
