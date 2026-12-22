"""Task generation across replicas sharing one database.

Runs on file-backed SQLite always, and on PostgreSQL / MySQL when their DSNs
are set.
"""

import asyncio
import contextlib
import os

from collections.abc import AsyncGenerator, AsyncIterator
from typing import Any, cast

import pytest
import pytest_asyncio


pytest.importorskip('sqlalchemy', reason='Database tests require SQLAlchemy')

from a2a.helpers.proto_helpers import new_task_from_user_message
from a2a.plugins.base import TaskObserverPlugin
from a2a.plugins.manager import PluginManager, SequentialPluginManager
from a2a.plugins.types import TaskEventInfo
from a2a.server._feature_rules import MESSAGE_UPDATE, server_feature_guard
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.cluster import DatabaseTaskEventStream, DatabaseWorkQueue
from a2a.server.cluster.database_task_store import VersionedDatabaseTaskStore
from a2a.server.context import ServerCallContext
from a2a.server.events import EventQueue
from a2a.server.models import Base, TaskClaimModel
from a2a.server.request_handlers import DefaultRequestHandlerV2
from a2a.server.tasks import PushNotificationSender, TaskUpdater
from a2a.types.a2a_pb2 import (
    AgentCapabilities,
    AgentCard,
    CancelTaskRequest,
    GetTaskRequest,
    Message,
    Part,
    Role,
    SendMessageConfiguration,
    SendMessageRequest,
    SubscribeToTaskRequest,
    Task,
    TaskArtifactUpdateEvent,
    TaskMessageUpdateEvent,
    TaskState,
    TaskStatusUpdateEvent,
)
from a2a.utils.errors import TaskGenerationMismatchError
from sqlalchemy import event as sa_event, select
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine


def _create_engine(dsn: str) -> AsyncEngine:
    engine = create_async_engine(dsn)
    if dsn.startswith('sqlite'):

        @sa_event.listens_for(engine.sync_engine, 'connect')
        def _sqlite_pragmas(dbapi_conn, _record) -> None:  # noqa: ANN001
            cursor = dbapi_conn.cursor()
            cursor.execute('PRAGMA journal_mode=WAL')
            cursor.execute('PRAGMA busy_timeout=5000')
            cursor.close()

    return engine


_DSNS = [
    pytest.param(dsn, id=name)
    for name, dsn in (
        ('postgresql', os.environ.get('POSTGRES_TEST_DSN')),
        ('mysql', os.environ.get('MYSQL_TEST_DSN')),
    )
    if dsn
]


class _GatedAgent(AgentExecutor):
    """Turn 1 asks for input; later turns wait on `release`, then complete."""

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
        await updater.add_artifact([Part(text='result')])
        await updater.complete()

    async def cancel(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        pass


class _Cluster:
    def __init__(
        self,
        dsn: str,
        *,
        use_work_queue: bool,
        agent_factory: type[AgentExecutor] = _GatedAgent,
        plugins: PluginManager | None = None,
        push_sender: PushNotificationSender | None = None,
    ) -> None:
        self.use_work_queue = use_work_queue
        self.agent_a = agent_factory()
        self.agent_b = agent_factory()
        self._engines: list[AsyncEngine] = []
        self._queues: list[DatabaseWorkQueue] = []
        self.a = self._replica(
            dsn, self.agent_a, 'a', plugins=plugins, push_sender=push_sender
        )
        self.b = self._replica(
            dsn, self.agent_b, 'b', plugins=plugins, push_sender=push_sender
        )

    def _replica(
        self,
        dsn: str,
        agent: AgentExecutor,
        name: str,
        *,
        plugins: PluginManager | None = None,
        push_sender: PushNotificationSender | None = None,
    ) -> DefaultRequestHandlerV2:
        engine = _create_engine(dsn)
        self._engines.append(engine)
        queue: DatabaseWorkQueue | None = None
        if self.use_work_queue:
            queue = DatabaseWorkQueue(
                engine=engine,
                replica_name=name,
                create_table=False,
                poll_interval=0.02,
            )
            self._queues.append(queue)
        return DefaultRequestHandlerV2(
            agent_executor=agent,
            task_store=VersionedDatabaseTaskStore(
                engine=engine, create_table=False
            ),
            agent_card=AgentCard(
                capabilities=AgentCapabilities(streaming=True)
            ),
            event_stream=DatabaseTaskEventStream(
                engine=engine, create_table=False, poll_interval_s=0.02
            ),
            work_queue=queue,
            plugins=plugins,
            push_sender=push_sender,
            long_poll_timeout=5,
        )

    async def start(self) -> None:
        for queue in self._queues:
            await queue.start()

    async def aclose(self) -> None:
        for replica in (self.a, self.b):
            with contextlib.suppress(Exception):
                await replica.aclose()
        for engine in self._engines:
            await engine.dispose()


@pytest_asyncio.fixture(params=['sqlite', *_DSNS])
async def db_dsn(request, tmp_path) -> AsyncGenerator[str, None]:
    dsn = (
        f'sqlite+aiosqlite:///{tmp_path / "cluster.db"}'
        if request.param == 'sqlite'
        else request.param
    )
    engine = _create_engine(dsn)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    try:
        yield dsn
    finally:
        with contextlib.suppress(Exception):
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.drop_all)
        await engine.dispose()


@pytest_asyncio.fixture(
    params=[
        pytest.param(False, id='no_work_queue'),
        pytest.param(True, id='database_work_queue'),
    ]
)
async def cluster(request, db_dsn: str) -> AsyncGenerator[_Cluster, None]:
    c = _Cluster(db_dsn, use_work_queue=request.param)
    await c.start()
    try:
        yield c
    finally:
        await c.aclose()


@pytest_asyncio.fixture
async def no_wq_cluster(db_dsn: str) -> AsyncGenerator[_Cluster, None]:
    """Cluster without a work queue for paths that never touch work_queue."""
    c = _Cluster(db_dsn, use_work_queue=False)
    await c.start()
    try:
        yield c
    finally:
        await c.aclose()


@pytest_asyncio.fixture
async def wq_cluster(db_dsn: str) -> AsyncGenerator[_Cluster, None]:
    """Cluster with a shared DatabaseWorkQueue for work-queue-only tests."""
    c = _Cluster(db_dsn, use_work_queue=True)
    await c.start()
    try:
        yield c
    finally:
        await c.aclose()


def _message(message_id: str, task: Task | None = None) -> Message:
    message = Message(
        message_id=message_id, role=Role.ROLE_USER, parts=[Part(text='hi')]
    )
    if task is not None:
        message.task_id = task.id
        message.context_id = task.context_id
    return message


async def _start(c: _Cluster) -> Task:
    task = await c.a.on_message_send(
        SendMessageRequest(message=_message('m-1')), ServerCallContext()
    )
    assert isinstance(task, Task)
    return task


def _generation(event: object) -> int:
    assert isinstance(
        event, Task | TaskStatusUpdateEvent | TaskArtifactUpdateEvent
    )
    return event.generation


async def _read_into(stream: AsyncIterator[Any], events: list[Any]) -> None:
    async for event in stream:
        events.append(event)


async def _wait_until(fetch, ready, timeout: float = 10.0):  # noqa: ANN001, ANN202
    """Polls `await fetch()` until `ready(value)` holds; returns the value."""
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        value = await fetch()
        if ready(value):
            return value
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError(f'condition not met in time: {value!r}')
        await asyncio.sleep(0.02)


async def _claim_holder(c: _Cluster, task_id: str) -> str | None:
    """The replica ID holding the work-queue claim on `task_id`, if any."""
    async with c._queues[0]._sessions() as session:  # noqa: SLF001
        return (
            await session.execute(
                select(TaskClaimModel.replica_id).where(
                    TaskClaimModel.task_id == task_id
                )
            )
        ).scalar_one_or_none()


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize(
    ('last_seen', 'expected_gens', 'wait_count'),
    [
        pytest.param(1, [2, 4, 5, 6], 2, id='1.0_skips_message_update'),
        pytest.param(3, [4, 5, 6], 1, id='1.0_from_hidden_update_gen'),
    ],
)
async def test_resume_on_other_replica_replays_without_snapshot(
    no_wq_cluster: _Cluster,
    last_seen: int,
    expected_gens: list[int],
    wait_count: int,
) -> None:
    cluster = no_wq_cluster
    agent = cast('_GatedAgent', cluster.agent_a)
    task = await _start(cluster)
    follow_up = asyncio.create_task(
        cluster.a.on_message_send(
            SendMessageRequest(message=_message('m-2', task)),
            ServerCallContext(),
        )
    )
    await asyncio.wait_for(agent.working.wait(), timeout=10)

    events = cluster.b.on_subscribe_to_task(
        SubscribeToTaskRequest(id=task.id, last_seen_generation=last_seen),
        ServerCallContext(protocol_version='1.0'),
    )
    received: list[Any] = []
    replayed = asyncio.Event()

    async def consume() -> None:
        async for event in events:
            received.append(event)
            if len(received) >= wait_count:
                replayed.set()

    consumer = asyncio.create_task(consume())
    await asyncio.wait_for(replayed.wait(), timeout=5)
    agent.release.set()
    await asyncio.wait_for(consumer, timeout=10)
    await follow_up

    # No snapshot first; generation 3 (the client message) is hidden from 1.0.
    assert not isinstance(received[0], Task)
    assert [_generation(e) for e in received] == expected_gens
    assert received[-1].status.state == TaskState.TASK_STATE_COMPLETED


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_resume_on_other_replica_sends_message_update_to_1_1(
    cluster: _Cluster,
) -> None:
    task = await _start(cluster)
    follow_up = asyncio.create_task(
        cluster.a.on_message_send(
            SendMessageRequest(message=_message('m-2', task)),
            ServerCallContext(),
        )
    )
    await asyncio.wait_for(cluster.agent_a.working.wait(), timeout=10)

    events = cluster.b.on_subscribe_to_task(
        SubscribeToTaskRequest(id=task.id, last_seen_generation=1),
        ServerCallContext(protocol_version='1.1'),
    )
    received: list = []
    replayed = asyncio.Event()

    async def consume() -> None:
        async for event in events:
            received.append(event)
            if not isinstance(event, Message) and event.generation >= 4:
                replayed.set()

    consumer = asyncio.create_task(consume())
    try:
        await asyncio.wait_for(replayed.wait(), timeout=10)
    finally:
        cluster.agent_a.release.set()
    await asyncio.wait_for(consumer, timeout=10)
    await follow_up

    # The client message is generation 3, so a 1.1 subscriber sees no gap.
    assert [e.generation for e in received] == [2, 3, 4, 5, 6]
    update = received[1]
    assert isinstance(update, TaskMessageUpdateEvent)
    assert update.message.message_id == 'm-2'
    assert update.HasField('timestamp')


class _TurnGatedAgent(AgentExecutor):
    """Turn 1 asks for input; each later turn waits for its own release."""

    def __init__(self) -> None:
        self.started: dict[str, asyncio.Event] = {}
        self.release: dict[str, asyncio.Event] = {}

    def gate(self, message_id: str) -> tuple[asyncio.Event, asyncio.Event]:
        return (
            self.started.setdefault(message_id, asyncio.Event()),
            self.release.setdefault(message_id, asyncio.Event()),
        )

    async def execute(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        task = context.current_task
        if task is None:
            assert context.message is not None
            task = new_task_from_user_message(context.message)
            await event_queue.enqueue_event(task)
            await TaskUpdater(
                event_queue, task.id, task.context_id
            ).requires_input()
            return
        assert context.message is not None
        updater = TaskUpdater(event_queue, task.id, task.context_id)
        await updater.start_work()
        started, release = self.gate(context.message.message_id)
        started.set()
        await release.wait()
        await updater.requires_input()

    async def cancel(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        pass


class _FinishingAgent(_TurnGatedAgent):
    """Like `_TurnGatedAgent`, but a message whose ID starts with `fin`
    completes the task at once."""

    async def execute(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        task = context.current_task
        if (
            task is not None
            and context.message is not None
            and context.message.message_id.startswith('fin')
        ):
            updater = TaskUpdater(event_queue, task.id, task.context_id)
            await updater.start_work()
            await updater.complete()
            return
        await super().execute(context, event_queue)


def _receives_message_updates(context: ServerCallContext | None) -> bool:
    """Whether the server's guard for `context` passes a message update."""
    return server_feature_guard(context).allows(
        MESSAGE_UPDATE, TaskMessageUpdateEvent()
    )


async def _saved(c: _Cluster, task_id: str, message_id: str) -> None:
    """Waits until `message_id` is in the task's history."""
    await _wait_until(
        lambda: c.a.on_get_task(
            GetTaskRequest(id=task_id), ServerCallContext()
        ),
        lambda t: message_id in [m.message_id for m in t.history],
    )


def _states(events: list[Any]) -> list[TaskState.ValueType]:
    return [
        e.status.state for e in events if isinstance(e, TaskStatusUpdateEvent)
    ]


def _updates(events: list[Any]) -> list[str]:
    return [
        e.message.message_id
        for e in events
        if isinstance(e, TaskMessageUpdateEvent)
    ]


async def _open_after_input_required(
    task: asyncio.Task[Any], events: list[Any], *, count: int = 1
) -> None:
    """Waits until `events` has `count` INPUT_REQUIRED statuses, then checks
    that the stream is still open a short while later."""
    await _wait_until(
        lambda: asyncio.sleep(0, events),
        lambda r: (
            _states(r).count(TaskState.TASK_STATE_INPUT_REQUIRED) >= count
        ),
    )
    await asyncio.wait({task}, timeout=0.2)
    assert not task.done()


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize(
    ('make_context', 'sees_update'),
    [
        pytest.param(ServerCallContext, False, id='undeclared'),
        pytest.param(
            lambda: ServerCallContext(protocol_version='1.1'), True, id='1.1'
        ),
    ],
)
async def test_forwarded_streaming_send_sends_message_update_only_to_1_1(
    db_dsn: str, make_context: Any, sees_update: bool
) -> None:
    """A SendStreamingMessage forwarded to the owner follows the rule, and
    the owner decides from the same declared (or undeclared) version. A 1.1
    stream stays open past INPUT_REQUIRED and carries later turns to COMPLETED."""
    cluster = _Cluster(
        db_dsn, use_work_queue=True, agent_factory=_FinishingAgent
    )
    await cluster.start()
    owner_contexts: list[ServerCallContext] = []
    original = cluster.a._handle  # noqa: SLF001

    async def spy(item: Any, claim: Any) -> Any:
        if item.forwarded:
            owner_contexts.append(item.call_context)
        return await original(item, claim)

    cluster.a._handle = spy  # type: ignore[method-assign]  # noqa: SLF001
    try:
        agent = cast('_FinishingAgent', cluster.agent_a)
        task = await _start(cluster)
        started_2, release_2 = agent.gate('m-2')
        turn_2 = asyncio.create_task(
            cluster.a.on_message_send(
                SendMessageRequest(message=_message('m-2', task)),
                ServerCallContext(),
            )
        )
        await asyncio.wait_for(started_2.wait(), timeout=10)
        assert await _claim_holder(cluster, task.id) is not None

        context = make_context()
        received: list[Any] = []
        # A holds the claim, so B forwards m-3; it queues behind m-2.
        consumer = asyncio.create_task(
            _read_into(
                cluster.b.on_message_send_stream(
                    SendMessageRequest(message=_message('m-3', task)), context
                ),
                received,
            )
        )
        await _saved(cluster, task.id, 'm-3')
        started_3, release_3 = agent.gate('m-3')
        release_2.set()
        await asyncio.wait_for(started_3.wait(), timeout=10)
        # Saved while m-3's turn runs: a TaskMessageUpdateEvent in it.
        turn_4 = asyncio.create_task(
            cluster.a.on_message_send(
                SendMessageRequest(message=_message('m-4', task)),
                ServerCallContext(),
            )
        )
        await _saved(cluster, task.id, 'm-4')
        release_3.set()
        if sees_update:
            # A 1.1 stream stays open across m-3 and m-4's INPUT_REQUIRED
            # (including after ActiveTask releases idle) and follows fin-5 to COMPLETED.
            agent.gate('m-4')[1].set()
            await asyncio.wait_for(asyncio.gather(turn_2, turn_4), timeout=10)
            await _open_after_input_required(consumer, received, count=2)
            finished = await cluster.a.on_message_send(
                SendMessageRequest(message=_message('fin-5', task)),
                ServerCallContext(),
            )
            assert isinstance(finished, Task)
            assert finished.status.state == TaskState.TASK_STATE_COMPLETED
            await asyncio.wait_for(consumer, timeout=10)
        else:
            await asyncio.wait_for(consumer, timeout=10)
            agent.gate('m-4')[1].set()
            await asyncio.wait_for(asyncio.gather(turn_2, turn_4), timeout=10)
    finally:
        await cluster.aclose()

    [owner_context] = owner_contexts
    assert _receives_message_updates(owner_context) is sees_update
    assert ('protocol_version' in owner_context.model_fields_set) is (
        'protocol_version' in context.model_fields_set
    )
    assert _updates(received) == (['m-4', 'fin-5'] if sees_update else [])
    turn = [TaskState.TASK_STATE_WORKING, TaskState.TASK_STATE_INPUT_REQUIRED]
    assert _states(received) == (
        [
            *turn,
            *turn,
            TaskState.TASK_STATE_WORKING,
            TaskState.TASK_STATE_COMPLETED,
        ]
        if sees_update
        else turn
    )


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize('resume', [False, True], ids=['snapshot', 'resume'])
@pytest.mark.parametrize(
    ('version', 'open_stream'),
    [
        pytest.param('1.0', False, id='1.0'),
        pytest.param('1.1', True, id='1.1'),
    ],
)
async def test_event_log_subscription_ends_at_a_terminal_state_for_1_1(
    db_dsn: str, version: str, open_stream: bool, resume: bool
) -> None:
    """A SubscribeToTask served from the event log stays open past
    INPUT_REQUIRED for a 1.1 caller and ends at COMPLETED; for a 1.0 caller
    it ends at the next INPUT_REQUIRED."""
    cluster = _Cluster(
        db_dsn, use_work_queue=False, agent_factory=_FinishingAgent
    )
    await cluster.start()
    try:
        agent = cast('_FinishingAgent', cluster.agent_a)
        task = await _start(cluster)
        request = SubscribeToTaskRequest(id=task.id)
        if resume:
            request.last_seen_generation = task.generation
        received: list[Any] = []
        reader = asyncio.create_task(
            _read_into(
                cluster.b.on_subscribe_to_task(
                    request, ServerCallContext(protocol_version=version)
                ),
                received,
            )
        )
        if not resume:
            await _wait_until(
                lambda: asyncio.sleep(0, received), lambda r: bool(r)
            )
        agent.gate('m-2')[1].set()
        await cluster.a.on_message_send(
            SendMessageRequest(message=_message('m-2', task)),
            ServerCallContext(),
        )
        if open_stream:
            await _open_after_input_required(reader, received)
            await cluster.a.on_message_send(
                SendMessageRequest(message=_message('fin-3', task)),
                ServerCallContext(),
            )
        await asyncio.wait_for(reader, timeout=10)
    finally:
        await cluster.aclose()

    turn = [TaskState.TASK_STATE_WORKING, TaskState.TASK_STATE_INPUT_REQUIRED]
    if open_stream:
        assert _states(received) == [
            *turn,
            TaskState.TASK_STATE_WORKING,
            TaskState.TASK_STATE_COMPLETED,
        ]
        assert _updates(received) == ['m-2', 'fin-3']
    else:
        assert _states(received) == turn
        assert _updates(received) == []


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_resume_from_unknown_generation_falls_back_to_snapshot(
    no_wq_cluster: _Cluster,
) -> None:
    task = await _start(no_wq_cluster)
    events = no_wq_cluster.b.on_subscribe_to_task(
        SubscribeToTaskRequest(
            id=task.id, last_seen_generation=task.generation + 5
        ),
        ServerCallContext(),
    )
    first = await asyncio.wait_for(anext(events), timeout=5)
    await events.aclose()
    assert isinstance(first, Task)
    assert first.generation == task.generation


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_long_poll_on_one_replica_wakes_on_write_from_the_other(
    no_wq_cluster: _Cluster,
) -> None:
    cluster = no_wq_cluster
    agent = cast('_GatedAgent', cluster.agent_a)
    task = await _start(cluster)
    poll = asyncio.create_task(
        cluster.b.on_get_task(
            GetTaskRequest(id=task.id, current_generation=task.generation),
            ServerCallContext(protocol_version='1.1'),
        )
    )
    deadline = asyncio.get_running_loop().time() + 5
    while task.id not in cluster.b._change_notifier._waiters:  # noqa: SLF001
        assert asyncio.get_running_loop().time() < deadline
        await asyncio.sleep(0.01)
    assert not poll.done()

    send = asyncio.create_task(
        cluster.a.on_message_send(
            SendMessageRequest(message=_message('m-2', task)),
            ServerCallContext(),
        )
    )
    result = await asyncio.wait_for(poll, timeout=5)
    assert result.generation > task.generation

    agent.release.set()
    await send


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_long_poll_ahead_current_generation_wakes_on_remote_terminal(
    no_wq_cluster: _Cluster,
) -> None:
    cluster = no_wq_cluster
    task = await _start(cluster)
    ahead_generation = task.generation + 10
    poll = asyncio.create_task(
        cluster.b.on_get_task(
            GetTaskRequest(id=task.id, current_generation=ahead_generation),
            ServerCallContext(protocol_version='1.1'),
        )
    )
    deadline = asyncio.get_running_loop().time() + 5
    while task.id not in cluster.b._change_notifier._waiters:  # noqa: SLF001
        assert asyncio.get_running_loop().time() < deadline
        await asyncio.sleep(0.01)
    assert not poll.done()

    cancelled = await cluster.a.on_cancel_task(
        CancelTaskRequest(id=task.id), ServerCallContext()
    )
    assert cancelled.status.state == TaskState.TASK_STATE_CANCELED
    assert cancelled.generation <= ahead_generation

    result = await asyncio.wait_for(poll, timeout=2)
    assert result is not None
    assert result.status.state == TaskState.TASK_STATE_CANCELED
    assert result.generation == cancelled.generation


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_conditional_send_on_other_replica_sees_the_change(
    no_wq_cluster: _Cluster,
) -> None:
    cluster = no_wq_cluster
    agent = cast('_GatedAgent', cluster.agent_a)
    task = await _start(cluster)
    follow_up = asyncio.create_task(
        cluster.a.on_message_send(
            SendMessageRequest(message=_message('m-2', task)),
            ServerCallContext(),
        )
    )
    await asyncio.wait_for(agent.working.wait(), timeout=10)
    try:
        with pytest.raises(TaskGenerationMismatchError) as exc_info:
            await cluster.b.on_message_send(
                SendMessageRequest(
                    message=_message('m-3', task),
                    configuration=SendMessageConfiguration(
                        if_generation_match=task.generation
                    ),
                ),
                ServerCallContext(),
            )
        assert exc_info.value.data is not None
        assert exc_info.value.data['expectedGeneration'] == str(task.generation)
    finally:
        agent.release.set()
        await follow_up


class _BusyAgent(AgentExecutor):
    """Writes a status update every few milliseconds until cancelled."""

    def __init__(self) -> None:
        self.working = asyncio.Event()

    async def execute(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        task = new_task_from_user_message(context.message)
        await event_queue.enqueue_event(task)
        updater = TaskUpdater(event_queue, task.id, task.context_id)
        await updater.start_work()
        self.working.set()
        while True:
            await updater.update_status(
                TaskState.TASK_STATE_WORKING,
                message=updater.new_agent_message([Part(text='tick')]),
            )
            await asyncio.sleep(0.002)

    async def cancel(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        pass


class _RecPlugin(TaskObserverPlugin):
    name = 'rec'

    def __init__(self) -> None:
        self.infos: list[TaskEventInfo] = []

    async def on_task_event(self, info: TaskEventInfo) -> None:
        self.infos.append(info)


class _RecPush(PushNotificationSender):
    def __init__(self) -> None:
        self.events: list[tuple[str, TaskStatusUpdateEvent]] = []

    async def send_notification(self, task_id: str, event: Any) -> None:
        if isinstance(event, TaskStatusUpdateEvent):
            self.events.append((task_id, event))


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_slow_subscriber_does_not_block_writes_after_remote_finish(
    no_wq_cluster: _Cluster,
) -> None:
    """When another replica finishes the task, the local consumer waits for
    its subscribers to drain without holding the task's write lock."""
    cluster = no_wq_cluster
    agent = cast('_GatedAgent', cluster.agent_a)
    task = await _start(cluster)
    follow_up = asyncio.create_task(
        cluster.a.on_message_send(
            SendMessageRequest(message=_message('m-2', task)),
            ServerCallContext(),
        )
    )
    await asyncio.wait_for(agent.working.wait(), timeout=10)

    # A subscriber on A that reads one event and then stalls.
    slow = cluster.a.on_subscribe_to_task(
        SubscribeToTaskRequest(id=task.id), ServerCallContext()
    )
    await asyncio.wait_for(anext(slow), timeout=5)

    active = await cluster.a._active_task_registry.get(task.id)  # noqa: SLF001
    assert active is not None
    await cluster.b.on_cancel_task(
        CancelTaskRequest(id=task.id), ServerCallContext()
    )
    agent.release.set()  # A's next save conflicts with the cancel
    await asyncio.wait_for(active._is_finished.wait(), timeout=5)  # noqa: SLF001

    await asyncio.wait_for(active._write_lock.acquire(), timeout=2)  # noqa: SLF001
    active._write_lock.release()  # noqa: SLF001

    await slow.aclose()
    with contextlib.suppress(Exception):
        await asyncio.wait_for(follow_up, timeout=10)


@pytest.mark.asyncio
@pytest.mark.timeout(60)
@pytest.mark.parametrize(
    'use_work_queue',
    [
        pytest.param(False, id='no_work_queue'),
        pytest.param(True, id='database_work_queue'),
    ],
)
async def test_remote_cancel_notifies_all_channels(
    db_dsn: str, use_work_queue: bool
) -> None:
    """A cancel on a non-running replica against a busy writer succeeds with
    all expected notifications (log, subscriber, long-poll, push, plugin) both
    without a shared work queue and with DatabaseWorkQueue."""
    plugin = _RecPlugin()
    push = _RecPush()
    cluster = _Cluster(
        db_dsn,
        use_work_queue=use_work_queue,
        agent_factory=_BusyAgent,
        plugins=SequentialPluginManager(plugin),
        push_sender=push,
    )
    await cluster.start()
    try:
        agent = cast('_BusyAgent', cluster.agent_a)
        stream = cluster.a.on_message_send_stream(
            SendMessageRequest(message=_message('m-1')), ServerCallContext()
        )
        first = await asyncio.wait_for(anext(stream), timeout=10)

        async def drain() -> None:
            with contextlib.suppress(Exception):
                async for _ in stream:
                    pass

        drained = asyncio.create_task(drain())
        await asyncio.wait_for(agent.working.wait(), timeout=10)
        # Let the agent store a few ticks so the cancel races ongoing writes.
        await _wait_until(
            lambda: cluster.b.on_get_task(
                GetTaskRequest(id=first.id), ServerCallContext()
            ),
            lambda t: t is not None and t.generation >= 4,
        )

        # Local subscriber on B (tails event_stream) and long-poll waiter on B.
        sub_b = cluster.b.on_subscribe_to_task(
            SubscribeToTaskRequest(id=first.id), ServerCallContext()
        )
        snap_b = await asyncio.wait_for(anext(sub_b), timeout=10)
        assert isinstance(snap_b, Task)

        sub_b_events: list[Any] = []
        sub_b_task = asyncio.create_task(_read_into(sub_b, sub_b_events))
        long_poll_b = asyncio.create_task(
            cluster.b.on_get_task(
                GetTaskRequest(
                    id=first.id, current_generation=snap_b.generation
                ),
                ServerCallContext(protocol_version='1.1'),
            )
        )

        cancelled = await cluster.b.on_cancel_task(
            CancelTaskRequest(id=first.id), ServerCallContext()
        )
        assert cancelled.status.state == TaskState.TASK_STATE_CANCELED
        await asyncio.wait_for(drained, timeout=20)
        await asyncio.wait_for(sub_b_task, timeout=10)
        polled = await asyncio.wait_for(long_poll_b, timeout=10)
        assert polled is not None
        assert polled.generation > snap_b.generation

        stored = await cluster.a.on_get_task(
            GetTaskRequest(id=first.id), ServerCallContext()
        )
        assert stored.status.state == TaskState.TASK_STATE_CANCELED
        assert stored.generation == cancelled.generation

        # Exactly one CANCELED status event in the log, with generation advanced by 1.
        events_iter = cluster.b._event_stream.subscribe_after_generation(  # type: ignore[union-attr]  # noqa: SLF001
            first.id, after_generation=0
        )
        logged: list[Any] = []
        async with contextlib.aclosing(events_iter):
            async for ve in events_iter:
                logged.append(ve.event)
                if ve.event.generation == cancelled.generation:  # type: ignore[union-attr]
                    break
        canceled_logged = [
            e
            for e in logged
            if isinstance(e, TaskStatusUpdateEvent)
            and e.status.state == TaskState.TASK_STATE_CANCELED
        ]
        assert len(canceled_logged) == 1
        assert canceled_logged[0].generation == cancelled.generation
        assert [e.generation for e in logged] == list(
            range(1, cancelled.generation + 1)
        )

        # Local subscriber on B received the CANCELED status event.
        assert any(
            isinstance(e, TaskStatusUpdateEvent)
            and e.status.state == TaskState.TASK_STATE_CANCELED
            for e in sub_b_events
        )
        # Exactly one CANCELED push notification and plugin hook ran (on B
        # without a shared work queue, or on owner A with DatabaseWorkQueue).
        canceled_pushes = [
            (tid, ev)
            for tid, ev in push.events
            if ev.status.state == TaskState.TASK_STATE_CANCELED
        ]
        assert len(canceled_pushes) == 1
        assert canceled_pushes[0][0] == first.id
        assert canceled_pushes[0][1].generation == cancelled.generation
        canceled_plugins = [
            info
            for info in plugin.infos
            if info.to_state == TaskState.TASK_STATE_CANCELED
        ]
        assert len(canceled_plugins) == 1
        assert canceled_plugins[0].task.generation == cancelled.generation
    finally:
        await cluster.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_remote_cancel_of_parked_input_required_task(
    cluster: _Cluster,
) -> None:
    """Cancelling a task parked in INPUT_REQUIRED through the non-running
    replica transitions it to CANCELED and advances generation by 1."""
    task = await _start(cluster)
    assert task.status.state == TaskState.TASK_STATE_INPUT_REQUIRED

    # Wait until A releases the idle ActiveTask so neither replica holds it.
    await _wait_until(
        lambda: cluster.a._active_task_registry.get(task.id),
        lambda active: active is None,
    )

    cancelled = await cluster.b.on_cancel_task(
        CancelTaskRequest(id=task.id), ServerCallContext()
    )
    assert cancelled.status.state == TaskState.TASK_STATE_CANCELED
    assert cancelled.generation == task.generation + 1

    stored = await cluster.a.on_get_task(
        GetTaskRequest(id=task.id), ServerCallContext()
    )
    assert stored is not None
    assert stored.status.state == TaskState.TASK_STATE_CANCELED
    assert stored.generation == task.generation + 1


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_forwarded_if_generation_match_mismatch_does_not_pin_claim(
    wq_cluster: _Cluster,
) -> None:
    """A forwarded ifGenerationMatch mismatch fails on the owner and leaves its claim releasable."""
    cluster = wq_cluster
    queue_a = cluster._queues[0]  # noqa: SLF001
    handled: list[tuple[str, bool]] = []
    for name, replica in (('a', cluster.a), ('b', cluster.b)):
        original = replica._handle  # noqa: SLF001

        async def spy(item, claim, _name=name, _original=original):  # noqa: ANN001, ANN202
            handled.append((_name, item.forwarded))
            return await _original(item, claim)

        replica._handle = spy  # type: ignore[method-assign]  # noqa: SLF001

    task = await _start(cluster)
    # A running turn keeps A owning the task, so B must forward to A.
    follow_up = asyncio.create_task(
        cluster.a.on_message_send(
            SendMessageRequest(message=_message('m-2', task)),
            ServerCallContext(),
        )
    )
    await asyncio.wait_for(cluster.agent_a.working.wait(), timeout=10)
    working = await _wait_until(
        lambda: cluster.b.on_get_task(
            GetTaskRequest(id=task.id), ServerCallContext()
        ),
        lambda t: (
            t is not None and t.status.state == TaskState.TASK_STATE_WORKING
        ),
    )
    assert await _claim_holder(cluster, task.id) == queue_a.replica_id

    handled.clear()
    with pytest.raises(TaskGenerationMismatchError) as exc_info:
        await cluster.b.on_message_send(
            SendMessageRequest(
                message=_message('m-stale', task),
                configuration=SendMessageConfiguration(
                    if_generation_match=task.generation + 10
                ),
            ),
            ServerCallContext(),
        )
    assert handled == [('a', True)]
    assert exc_info.value.data is not None
    assert exc_info.value.data['currentGeneration'] == str(working.generation)

    # Once the running turn ends, the owner releases its claim: the mismatch
    # left no reservation behind.
    cluster.agent_a.release.set()
    done = await asyncio.wait_for(follow_up, timeout=10)
    assert isinstance(done, Task)
    assert done.status.state == TaskState.TASK_STATE_COMPLETED
    await _wait_until(
        lambda: _claim_holder(cluster, task.id), lambda holder: holder is None
    )

    # The queue drops its own claim after the row delete commits.
    async def held() -> bool:
        return task.id in queue_a._claims  # noqa: SLF001

    await _wait_until(held, lambda value: not value)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_shutdown_recovery_bumps_generation_and_wakes_long_poll_and_resume(
    wq_cluster: _Cluster,
) -> None:
    """Recovering a running turn bumps generation so remote GetTask long-poll and SubscribeToTask resume wake.

    Only meaningful with a shared DatabaseWorkQueue: InMemoryWorkQueue does not
    track cross-replica claims or fail running turns on aclose().
    """
    cluster = wq_cluster
    agent = cast('_GatedAgent', cluster.agent_a)
    stream_b = cluster.b._event_stream  # noqa: SLF001
    assert stream_b is not None
    subscribe_b = stream_b.subscribe_after_generation
    subscriptions_b: list[str] = []

    def record_subscription(task_id: str, **kwargs):  # noqa: ANN003, ANN202
        subscriptions_b.append(task_id)
        return subscribe_b(task_id, **kwargs)

    stream_b.subscribe_after_generation = record_subscription  # type: ignore[method-assign]

    task = await _start(cluster)
    follow_up = asyncio.create_task(
        cluster.a.on_message_send(
            SendMessageRequest(message=_message('m-2', task)),
            ServerCallContext(),
        )
    )
    await asyncio.wait_for(agent.working.wait(), timeout=10)
    # Wait until the consumer persists WORKING (agent sets working.set() right
    # after enqueueing WORKING, before the DB save finishes).
    working = await _wait_until(
        lambda: cluster.b.on_get_task(
            GetTaskRequest(id=task.id), ServerCallContext()
        ),
        lambda t: (
            t is not None and t.status.state == TaskState.TASK_STATE_WORKING
        ),
    )
    working_gen = working.generation

    long_poll = asyncio.create_task(
        cluster.b.on_get_task(
            GetTaskRequest(id=task.id, current_generation=working_gen),
            ServerCallContext(protocol_version='1.1'),
        )
    )
    resumed_events: list[Any] = []
    resume_task = asyncio.create_task(
        _read_into(
            cluster.b.on_subscribe_to_task(
                SubscribeToTaskRequest(
                    id=task.id, last_seen_generation=working_gen
                ),
                ServerCallContext(),
            ),
            resumed_events,
        )
    )
    # Both wait on B before A writes FAILED: the long-poll watches local
    # changes and tails the event stream, and the resume tails the stream.
    await _wait_until(
        lambda: asyncio.sleep(
            0,
            result=(
                task.id in cluster.b._change_notifier._waiters  # noqa: SLF001
                and subscriptions_b.count(task.id) >= 2
            ),
        ),
        bool,
    )

    # Graceful shutdown of A recovers the running turn to FAILED.
    await cluster.a.aclose()

    failed = await asyncio.wait_for(long_poll, timeout=10)
    assert failed is not None
    assert failed.status.state == TaskState.TASK_STATE_FAILED
    assert failed.generation == working_gen + 1

    await asyncio.wait_for(resume_task, timeout=10)
    assert resumed_events
    assert isinstance(resumed_events[-1], TaskStatusUpdateEvent)
    assert resumed_events[-1].status.state == TaskState.TASK_STATE_FAILED
    assert resumed_events[-1].generation == working_gen + 1

    agent.release.set()
    with contextlib.suppress(Exception):
        await asyncio.wait_for(follow_up, timeout=5)
