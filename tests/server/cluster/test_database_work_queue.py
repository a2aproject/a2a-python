"""Multi-replica tests for `DatabaseWorkQueue` over a shared database."""

import asyncio
import contextlib
import os

from collections.abc import AsyncGenerator

import pytest
import pytest_asyncio

from _pytest.mark.structures import ParameterSet


pytest.importorskip('sqlalchemy', reason='Database tests require SQLAlchemy')

from a2a.auth.user import User
from a2a.helpers.proto_helpers import new_task_from_user_message
from a2a.server.agent_execution.agent_executor import AgentExecutor
from a2a.server.cluster import DatabaseWorkQueue
from a2a.server.cluster.database_event_stream import DatabaseTaskEventStream
from a2a.server.cluster.recovery import ABANDONED_TASK_REASON, SHUTDOWN_REASON
from a2a.server.cluster.work_queue import (
    Admission,
    ClaimLostError,
    Outcome,
    WorkItem,
)
from a2a.server.context import ServerCallContext
from a2a.server.models import (
    Base,
    ReplicaModel,
    TaskClaimModel,
    WorkItemModel,
)
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.tasks import DatabaseTaskStore, TaskVersion
from a2a.server.tasks.task_updater import TaskUpdater
from a2a.types.a2a_pb2 import (
    AgentCapabilities,
    AgentCard,
    AgentInterface,
    AgentSkill,
    CancelTaskRequest,
    Message,
    Part,
    Role,
    SendMessageConfiguration,
    SendMessageRequest,
    Task,
    TaskState,
)
from a2a.utils.errors import (
    InternalError,
    TaskNotFoundError,
    UnsupportedOperationError,
)
from sqlalchemy import delete, event, select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine


POSTGRES_TEST_DSN = os.environ.get('POSTGRES_TEST_DSN')
MYSQL_TEST_DSN = os.environ.get('MYSQL_TEST_DSN')

DB_CONFIGS: list[ParameterSet] = [
    pytest.param('sqlite+aiosqlite:///{tmp}/queue.db', id='sqlite'),
    pytest.param(
        POSTGRES_TEST_DSN,
        id='postgresql',
        marks=pytest.mark.skipif(
            not POSTGRES_TEST_DSN, reason='POSTGRES_TEST_DSN not set'
        ),
    ),
    pytest.param(
        MYSQL_TEST_DSN,
        id='mysql',
        marks=pytest.mark.skipif(
            not MYSQL_TEST_DSN, reason='MYSQL_TEST_DSN not set'
        ),
    ),
]


class _User(User):
    def __init__(self, name: str) -> None:
        self._name = name

    @property
    def is_authenticated(self) -> bool:
        return True

    @property
    def user_name(self) -> str:
        return self._name


def _ctx(user: str = 'alice', tenant: str = '') -> ServerCallContext:
    return ServerCallContext(user=_User(user), tenant=tenant)


def _send(
    text: str, task: Task | None = None, message_id: str | None = None
) -> SendMessageRequest:
    message = Message(
        role=Role.ROLE_USER,
        message_id=message_id or text,
        parts=[Part(text=text)],
    )
    if task is not None:
        message.task_id = task.id
        message.context_id = task.context_id
    return SendMessageRequest(message=message)


class TurnAgent(AgentExecutor):
    """Asks for input on every turn; a turn waits while `gate` is closed.

    Records which replica ran each turn, how many turns overlap, and how
    often `cancel` was called.
    """

    def __init__(self, name: str, state: dict) -> None:
        self.name = name
        self.state = state

    async def execute(self, context, event_queue) -> None:  # noqa: ANN001
        if context.current_task is None:
            await event_queue.enqueue_event(
                new_task_from_user_message(context.message)
            )
        updater = TaskUpdater(
            event_queue, str(context.task_id), str(context.context_id)
        )
        self.state['running'] += 1
        self.state['max_running'] = max(
            self.state['max_running'], self.state['running']
        )
        self.state['turns'].append((self.name, context.message.message_id))
        self.state['started'].set()
        try:
            await updater.start_work()
            await self.state['gate'].wait()
            await updater.requires_input(
                message=updater.new_agent_message(
                    [Part(text=f'{self.name}:{context.message.message_id}')]
                )
            )
        finally:
            self.state['running'] -= 1

    async def cancel(self, context, event_queue) -> None:  # noqa: ANN001
        self.state['cancels'].append(self.name)


def _agent_state() -> dict:
    gate = asyncio.Event()
    gate.set()
    return {
        'running': 0,
        'max_running': 0,
        'turns': [],
        'cancels': [],
        'gate': gate,
        'started': asyncio.Event(),
    }


class _DeadSession:
    async def __aenter__(self):  # noqa: ANN204
        raise ConnectionError('replica is dead')

    async def execute(self, *args, **kwargs) -> None:  # noqa: ANN002, ANN003
        raise ConnectionError('replica is dead')

    async def __aexit__(self, *exc) -> None:  # noqa: ANN002
        return None


def _dead_sessions(*args, **kwargs) -> _DeadSession:  # noqa: ANN002, ANN003
    return _DeadSession()


_dead_sessions.begin = _dead_sessions  # type: ignore[attr-defined]


def _create_engine(dsn: str) -> AsyncEngine:
    engine = create_async_engine(dsn)
    if dsn.startswith('sqlite'):

        @event.listens_for(engine.sync_engine, 'connect')
        def _set_sqlite_pragmas(dbapi_conn, _record) -> None:  # noqa: ANN001
            cursor = dbapi_conn.cursor()
            cursor.execute('PRAGMA journal_mode=WAL')
            cursor.execute('PRAGMA busy_timeout=5000')
            cursor.close()

    return engine


def _wq_agent_card(*, push_notifications: bool = False) -> AgentCard:
    return AgentCard(
        name='WorkQueue Replica Agent',
        description='Agent for DatabaseWorkQueue tests.',
        version='1.0.0',
        supported_interfaces=[
            AgentInterface(
                url='http://localhost:8000',
                protocol_binding='JSONRPC',
                protocol_version='1.0',
            )
        ],
        capabilities=AgentCapabilities(
            streaming=True, push_notifications=push_notifications
        ),
        default_input_modes=['text/plain'],
        default_output_modes=['text/plain'],
        skills=[
            AgentSkill(
                id='wq-replica',
                name='WQ Replica',
                description='Work queue test skill.',
                tags=['test'],
            )
        ],
    )


class Replica:
    def __init__(self, dsn: str, name: str, agent_state: dict, **queue_kwargs):  # noqa: ANN003
        self.name = name
        self.engine = _create_engine(dsn)
        self.store = DatabaseTaskStore(engine=self.engine, create_table=False)
        defaults: dict = {
            'poll_interval': 0.02,
            'heartbeat_interval': 0.1,
            # Short, but long enough that a busy test machine does not get a
            # healthy replica declared dead.
            'liveness_timeout': 2.0,
            'admission_timeout': 3.0,
            'create_table': False,
        }
        defaults.update(queue_kwargs)
        self.queue = DatabaseWorkQueue(
            self.engine,
            replica_name=name,
            **defaults,
        )
        self.handler = DefaultRequestHandler(
            agent_executor=TurnAgent(name, agent_state),
            task_store=self.store,
            agent_card=_wq_agent_card(),
            event_stream=DatabaseTaskEventStream(
                engine=self.engine, create_table=False, poll_interval_s=0.02
            ),
            work_queue=self.queue,
        )

    async def start(self) -> 'Replica':
        await self.queue.start()
        return self

    async def kill(self) -> None:
        """Stops the replica the way a crash would: its rows stay behind."""
        queue = self.queue
        queue._closed = True  # noqa: SLF001
        for loop in queue._loops:  # noqa: SLF001
            loop.cancel()
        await asyncio.gather(*queue._loops, return_exceptions=True)  # noqa: SLF001
        # A dead process writes nothing more: every later write fails.
        queue._sessions = _dead_sessions  # noqa: SLF001
        self.store.async_session_maker = _dead_sessions  # noqa: SLF001
        registry = self.handler._active_task_registry  # noqa: SLF001
        for active_task in list(registry._active_tasks.values()):  # noqa: SLF001
            for task in (
                active_task._producer_task,
                active_task._consumer_task,
            ):  # noqa: SLF001
                if task is not None:
                    task.cancel()

    async def aclose(self) -> None:
        if not self.queue._closed:  # noqa: SLF001
            with contextlib.suppress(Exception):
                await self.handler.aclose()
        await self.engine.dispose()


@pytest_asyncio.fixture(params=DB_CONFIGS)
async def dsn(request, tmp_path) -> AsyncGenerator[str, None]:  # noqa: ANN001
    url = request.param.format(tmp=tmp_path)
    engine = _create_engine(url)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    try:
        yield url
    finally:
        with contextlib.suppress(Exception):
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.drop_all)
        await engine.dispose()


@pytest_asyncio.fixture
async def cluster(dsn: str) -> AsyncGenerator[tuple[Replica, Replica, dict]]:
    state = _agent_state()
    a = await Replica(dsn, 'replica-a', state).start()
    b = await Replica(dsn, 'replica-b', state).start()
    try:
        yield a, b, state
    finally:
        await a.aclose()
        await b.aclose()


async def _wait_for(predicate, timeout: float = 5.0) -> None:  # noqa: ANN001
    deadline = asyncio.get_running_loop().time() + timeout
    while not await predicate():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError('condition not met in time')
        await asyncio.sleep(0.02)


async def _state(replica: Replica, task_id: str) -> TaskState | None:
    stored = await replica.store.get(task_id, _ctx())
    return stored.task.status.state if stored else None


async def _running_task(replica: Replica) -> Task:
    """The task whose turn runs on `replica`, once it is stored as WORKING."""
    registry = replica.handler._active_task_registry  # noqa: SLF001

    async def started() -> bool:
        return bool(registry._active_tasks)  # noqa: SLF001

    await _wait_for(started)
    task_id = next(iter(registry._active_tasks))  # noqa: SLF001
    await _wait_for(
        lambda: _is_state(replica, task_id, TaskState.TASK_STATE_WORKING)
    )
    stored = await replica.store.get(task_id, _ctx())
    return stored.task


async def _claim_holder(replica: Replica, task_id: str) -> str | None:
    async with replica.queue._sessions() as session:  # noqa: SLF001
        return (
            await session.execute(
                select(TaskClaimModel.replica_id).where(
                    TaskClaimModel.task_id == task_id
                )
            )
        ).scalar_one_or_none()


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_follow_up_on_another_replica_runs_on_the_owner(cluster) -> None:  # noqa: ANN001
    a, b, state = cluster
    state['gate'].clear()
    first = asyncio.create_task(a.handler.on_message_send(_send('m1'), _ctx()))
    task_id = (await _running_task(a)).id

    task = (await a.store.get(task_id, _ctx())).task
    follow_up = asyncio.create_task(
        b.handler.on_message_send(_send('m2', task), _ctx())
    )
    await _wait_for(lambda: _item_count(b, 1))
    state['gate'].set()
    r1, r2 = await asyncio.wait_for(asyncio.gather(first, follow_up), 10)

    assert state['turns'] == [('replica-a', 'm1'), ('replica-a', 'm2')]
    assert state['max_running'] == 1
    assert r1.status.message.parts[0].text == 'replica-a:m1'
    assert r2.status.message.parts[0].text == 'replica-a:m2'
    stored = await a.store.get(task_id, _ctx())
    assert [
        m.message_id for m in stored.task.history if m.role == Role.ROLE_USER
    ] == ['m1', 'm2']


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_follow_ups_to_an_idle_task_run_where_they_land(cluster) -> None:  # noqa: ANN001
    a, b, state = cluster
    r1 = await a.handler.on_message_send(_send('m1'), _ctx())
    await _wait_for(lambda: _released(a, r1.id))

    r2 = await b.handler.on_message_send(_send('m2', r1), _ctx())

    assert r2.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
    assert state['turns'] == [('replica-a', 'm1'), ('replica-b', 'm2')]


async def _released(replica: Replica, task_id: str) -> bool:
    return await _claim_holder(replica, task_id) is None


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_concurrent_follow_ups_from_both_replicas_run_one_at_a_time(
    cluster,  # noqa: ANN001
) -> None:
    a, b, state = cluster
    r1 = await a.handler.on_message_send(_send('m1'), _ctx())
    state['gate'].clear()

    sends = [
        asyncio.create_task(
            replica.handler.on_message_send(_send(mid, r1), _ctx())
        )
        for replica, mid in ((a, 'ma'), (b, 'mb'), (a, 'mc'), (b, 'md'))
    ]
    # All four are in: one turn runs and B's two wait in the mailbox.
    await _wait_for(lambda: _turns(state, 2))
    await _wait_for(lambda: _item_count(b, 2))
    state['gate'].set()
    results = await asyncio.wait_for(asyncio.gather(*sends), 15)

    assert state['max_running'] == 1
    assert all(
        r.status.state == TaskState.TASK_STATE_INPUT_REQUIRED for r in results
    )
    for result, mid in zip(results, ('ma', 'mb', 'mc', 'md'), strict=True):
        assert result.status.message.parts[0].text.endswith(f':{mid}')
    stored = await a.store.get(r1.id, _ctx())
    user_ids = [
        m.message_id for m in stored.task.history if m.role == Role.ROLE_USER
    ]
    assert sorted(user_ids) == ['m1', 'ma', 'mb', 'mc', 'md']


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_streaming_follow_up_on_another_replica_streams_its_turn(
    cluster,  # noqa: ANN001
) -> None:
    a, b, state = cluster
    r1 = await a.handler.on_message_send(_send('m1'), _ctx())
    state['gate'].clear()
    running = asyncio.create_task(
        a.handler.on_message_send(_send('m2', r1), _ctx())
    )
    await _wait_for(lambda: _turns(state, 2))

    async def stream() -> list:
        return [
            e
            async for e in b.handler.on_message_send_stream(
                _send('m3', r1), _ctx()
            )
        ]

    streamed = asyncio.create_task(stream())
    await _wait_for(lambda: _item_count(b, 1))
    state['gate'].set()
    await running
    events = await asyncio.wait_for(streamed, 10)

    texts = [
        e.status.message.parts[0].text
        for e in events
        if e.HasField('status') and e.status.HasField('message')
    ]
    assert texts == ['replica-a:m3']
    assert events[-1].status.state == TaskState.TASK_STATE_INPUT_REQUIRED


async def _turns(state: dict, count: int) -> bool:
    return len(state['turns']) >= count


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_cancel_on_another_replica_cancels_the_agent_on_the_owner(
    cluster,  # noqa: ANN001
) -> None:
    a, b, state = cluster
    state['gate'].clear()
    running = asyncio.create_task(
        a.handler.on_message_send(_send('m1'), _ctx())
    )
    task_id = (await _running_task(a)).id

    result = await b.handler.on_cancel_task(
        CancelTaskRequest(id=task_id), _ctx()
    )

    assert result.status.state == TaskState.TASK_STATE_CANCELED
    assert state['cancels'] == ['replica-a']
    with contextlib.suppress(Exception):
        await asyncio.wait_for(running, 5)
    assert await _state(a, task_id) == TaskState.TASK_STATE_CANCELED


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_other_users_cannot_reach_a_task_through_any_replica(
    cluster,  # noqa: ANN001
) -> None:
    a, b, _ = cluster
    r1 = await a.handler.on_message_send(_send('m1'), _ctx('alice'))

    for replica in (a, b):
        with pytest.raises(TaskNotFoundError):
            await replica.handler.on_message_send(
                _send('x', r1), _ctx('mallory')
            )
        with pytest.raises(TaskNotFoundError):
            await replica.handler.on_cancel_task(
                CancelTaskRequest(id=r1.id), _ctx('mallory')
            )


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_forwarded_turn_sees_the_caller_but_not_its_state(
    dsn: str,
) -> None:
    seen: list[ServerCallContext] = []

    class Recording(TurnAgent):
        async def execute(self, context, event_queue) -> None:  # noqa: ANN001
            seen.append(context.call_context)
            await super().execute(context, event_queue)

    state = _agent_state()
    a = await Replica(dsn, 'replica-a', state).start()
    b = await Replica(dsn, 'replica-b', state).start()
    a.handler._active_task_registry._agent_executor = Recording(
        'replica-a', state
    )  # noqa: SLF001
    try:
        r1 = await a.handler.on_message_send(_send('m1'), _ctx())
        state['gate'].clear()
        running = asyncio.create_task(
            a.handler.on_message_send(_send('m2', r1), _ctx())
        )
        await _wait_for(lambda: _turns(state, 2))
        caller = _ctx('alice', tenant='acme')
        caller.requested_extensions = {'ext-1'}
        caller.state['headers'] = {'authorization': 'secret'}
        forwarded = asyncio.create_task(
            b.handler.on_message_send(_send('m3', r1), caller)
        )
        await _wait_for(lambda: _item_count(b, 1))
        state['gate'].set()
        await asyncio.gather(running, forwarded)

        ctx = seen[-1]
        assert ctx.user.user_name == 'alice'
        assert ctx.user.is_authenticated
        assert ctx.tenant == 'acme'
        assert ctx.requested_extensions == {'ext-1'}
        assert 'headers' not in ctx.state
    finally:
        await a.aclose()
        await b.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_task_of_a_crashed_replica_is_failed_after_takeover(
    cluster,  # noqa: ANN001
) -> None:
    a, b, state = cluster
    state['gate'].clear()
    asyncio.create_task(a.handler.on_message_send(_send('m1'), _ctx()))
    task_id = (await _running_task(a)).id

    await a.kill()

    await _wait_for(
        lambda: _is_state(b, task_id, TaskState.TASK_STATE_FAILED), 10
    )
    stored = await b.store.get(task_id, _ctx())
    assert stored.task.status.message.parts[0].text == ABANDONED_TASK_REASON


async def _is_state(replica: Replica, task_id: str, state: TaskState) -> bool:
    return await _state(replica, task_id) == state


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_crash_after_a_turn_ended_does_not_fail_the_task(
    cluster,  # noqa: ANN001
) -> None:
    a, b, state = cluster
    state['gate'].clear()
    first = asyncio.create_task(a.handler.on_message_send(_send('m1'), _ctx()))
    task = await _running_task(a)
    # A subscriber keeps the task, and its claim, on A after the turn ends.
    subscription = a.handler.on_subscribe_to_task(_subscribe(task.id), _ctx())
    await anext(subscription)
    state['gate'].set()
    await first
    a_id = a.queue.replica_id

    async def _turn_ended() -> bool:
        row = await _claim_row(a.queue, task.id)
        return (
            row is not None and row.replica_id == a_id and not row.turn_running
        )

    await _wait_for(_turn_ended)

    await a.kill()
    # Past the liveness timeout: nothing needs recovering, and the claim of
    # the idle task is dropped with the dead replica.
    await _wait_for(lambda: _gone(b, task.id, a_id))

    assert await _state(b, task.id) == TaskState.TASK_STATE_INPUT_REQUIRED
    # The follow-up runs where it lands.
    r2 = await b.handler.on_message_send(_send('m2', task), _ctx())
    assert r2.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
    assert state['turns'][-1] == ('replica-b', 'm2')


async def _gone(replica: Replica, task_id: str, dead: str) -> bool:
    """Whether the task is unclaimed and the dead replica's row is deleted."""
    async with replica.queue._sessions() as session:  # noqa: SLF001
        rows = (
            await session.execute(
                select(ReplicaModel.replica_id).where(
                    ReplicaModel.replica_id == dead
                )
            )
        ).all()
    return not rows and await _claim_holder(replica, task_id) is None


def _subscribe(task_id: str):  # noqa: ANN202
    from a2a.types.a2a_pb2 import SubscribeToTaskRequest

    return SubscribeToTaskRequest(id=task_id)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_follow_up_to_a_task_of_a_crashed_replica_recovers_it_first(
    dsn: str,
) -> None:
    state = _agent_state()
    a = await Replica(dsn, 'replica-a', state).start()
    # B declares dead but does not adopt on its own, so the follow-up does it.
    b = await Replica(dsn, 'replica-b', state).start()
    b.queue._claim_mgr.adopt_orphans = _no_adoption  # noqa: SLF001
    try:
        r1 = await a.handler.on_message_send(_send('m1'), _ctx())
        state['gate'].clear()
        asyncio.create_task(a.handler.on_message_send(_send('m2', r1), _ctx()))
        await _wait_for(lambda: _turns(state, 2))
        await _wait_for(
            lambda: _is_state(a, r1.id, TaskState.TASK_STATE_WORKING)
        )
        await a.kill()
        # Past B's liveness timeout, so B has declared A dead.
        await asyncio.sleep(3.0)
        assert await _state(b, r1.id) == TaskState.TASK_STATE_WORKING

        with pytest.raises(UnsupportedOperationError, match='terminal state'):
            await b.handler.on_message_send(_send('m3', r1), _ctx())

        assert await _state(b, r1.id) == TaskState.TASK_STATE_FAILED
    finally:
        await a.aclose()
        await b.aclose()


async def _no_adoption() -> None:
    pass


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_replica_declared_dead_stops_its_agent_and_rejoins(
    cluster,  # noqa: ANN001
) -> None:
    a, b, state = cluster
    state['gate'].clear()
    running = asyncio.create_task(
        a.handler.on_message_send(_send('m1'), _ctx())
    )
    task_id = (await _running_task(a)).id

    # As if A was cut off from the database for longer than the timeout.
    a_id = a.queue.replica_id
    async with b.queue._sessions.begin() as session:  # noqa: SLF001
        await session.execute(
            update(ReplicaModel)
            .where(ReplicaModel.replica_id == a_id)
            .values(dead=True)
        )

    await _wait_for(
        lambda: _is_state(b, task_id, TaskState.TASK_STATE_FAILED), 10
    )
    with contextlib.suppress(Exception):
        await asyncio.wait_for(running, 5)
    assert state['running'] == 0

    async def rejoined() -> bool:
        return a.queue.replica_id != a_id

    # A finds out at its next heartbeat, which may come after B failed the task.
    await _wait_for(rejoined)
    state['gate'].set()


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_clean_shutdown_fails_running_turns_and_frees_idle_tasks(
    cluster,  # noqa: ANN001
) -> None:
    a, b, state = cluster
    idle = await a.handler.on_message_send(_send('idle'), _ctx())
    await _wait_for(lambda: _released(a, idle.id))
    state['gate'].clear()
    asyncio.create_task(a.handler.on_message_send(_send('busy'), _ctx()))
    busy_id = (await _running_task(a)).id

    await a.handler.aclose()

    stored = await b.store.get(busy_id, _ctx())
    assert stored.task.status.state == TaskState.TASK_STATE_FAILED
    assert stored.task.status.message.parts[0].text == SHUTDOWN_REASON
    state['gate'].set()
    r2 = await b.handler.on_message_send(_send('again', idle), _ctx())
    assert r2.status.state == TaskState.TASK_STATE_INPUT_REQUIRED


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_unanswered_forwarded_item_is_withdrawn(dsn: str) -> None:
    state = _agent_state()
    a = await Replica(dsn, 'replica-a', state).start()
    b = await Replica(
        dsn,
        'replica-b',
        state,
    ).start()
    b.queue._admission_timeout = 0.3  # noqa: SLF001
    try:
        r1 = await a.handler.on_message_send(_send('m1'), _ctx())
        state['gate'].clear()
        asyncio.create_task(a.handler.on_message_send(_send('m2', r1), _ctx()))
        await _wait_for(lambda: _turns(state, 2))
        # A stops taking forwarded items but stays alive.
        a.queue._loops[0].cancel()  # noqa: SLF001

        with pytest.raises(Exception, match='did not answer'):
            await b.handler.on_message_send(_send('m3', r1), _ctx())

        async with b.queue._sessions() as session:  # noqa: SLF001
            states = (
                (await session.execute(select(WorkItemModel.state)))
                .scalars()
                .all()
            )
        assert set(states) <= {'expired'}
        state['gate'].set()
    finally:
        await a.aclose()
        await b.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_forwarded_return_immediately_returns_when_its_turn_starts(
    cluster,  # noqa: ANN001
) -> None:
    a, b, state = cluster
    r1 = await a.handler.on_message_send(_send('m1'), _ctx())
    state['gate'].clear()
    request = _send('m2', r1)
    request.configuration.CopyFrom(
        SendMessageConfiguration(return_immediately=True)
    )

    result = await asyncio.wait_for(
        b.handler.on_message_send(request, _ctx()), 5
    )

    assert result.id == r1.id
    assert result.status.state == TaskState.TASK_STATE_WORKING
    state['gate'].set()


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_caller_of_an_item_admitted_by_a_crashed_owner_gets_an_error(
    cluster,  # noqa: ANN001
) -> None:
    a, b, state = cluster
    r1 = await a.handler.on_message_send(_send('m1'), _ctx())
    state['gate'].clear()
    asyncio.create_task(a.handler.on_message_send(_send('m2', r1), _ctx()))
    await _wait_for(lambda: _turns(state, 2))
    forwarded = asyncio.create_task(
        b.handler.on_message_send(_send('m3', r1), _ctx())
    )
    await _wait_for(lambda: _item_states(b, {'accepted'}))
    # A saves m3 right after accepting it. A kill in the middle of that save
    # cancels the transaction in-process, and SQLite then keeps its write lock
    # on the closed connection, which a real crash would release.
    await _wait_for(lambda: _in_history(b, r1.id, 'm3'))

    await a.kill()

    with pytest.raises(Exception, match='stopped responding'):
        await asyncio.wait_for(forwarded, 10)
    await _wait_for(lambda: _released(b, r1.id), 10)


async def _item_count(replica: Replica, count: int) -> bool:
    async with replica.queue._sessions() as session:  # noqa: SLF001
        rows = (await session.execute(select(WorkItemModel.id))).all()
    return len(rows) >= count


async def _item_states(replica: Replica, wanted: set[str]) -> bool:
    async with replica.queue._sessions() as session:  # noqa: SLF001
        states = set(
            (await session.execute(select(WorkItemModel.state))).scalars().all()
        )
    return bool(states) and states <= wanted


async def _in_history(replica: Replica, task_id: str, message_id: str) -> bool:
    """Whether the stored task's history holds the message."""
    stored = await replica.store.get(task_id, _ctx())
    return stored is not None and any(
        message.message_id == message_id for message in stored.task.history
    )


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_disconnected_caller_leaves_no_item_behind(cluster) -> None:  # noqa: ANN001
    a, b, state = cluster
    r1 = await a.handler.on_message_send(_send('m1'), _ctx())
    state['gate'].clear()
    running = asyncio.create_task(
        a.handler.on_message_send(_send('m2', r1), _ctx())
    )
    await _wait_for(lambda: _turns(state, 2))
    forwarded = asyncio.create_task(
        b.handler.on_message_send(_send('m3', r1), _ctx())
    )
    await _wait_for(lambda: _item_states(b, {'accepted'}))

    forwarded.cancel()
    state['gate'].set()
    await running
    await _wait_for(lambda: _turns(state, 3))

    rows: list = []

    async def no_items() -> bool:
        nonlocal rows
        async with b.queue._sessions() as session:  # noqa: SLF001
            rows = (
                await session.execute(
                    select(
                        WorkItemModel.state,
                        WorkItemModel.submitter,
                        WorkItemModel.result,
                    )
                )
            ).all()
        return not rows

    try:
        await _wait_for(no_items, 10)
    except AssertionError:
        raise AssertionError(f'items left: {rows}') from None


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_cancel_reaches_a_stream_on_another_replica(cluster) -> None:  # noqa: ANN001
    a, b, state = cluster
    r1 = await a.handler.on_message_send(_send('m1'), _ctx())
    state['gate'].clear()

    async def stream() -> list:
        return [
            e
            async for e in b.handler.on_message_send_stream(
                _send('m2', r1), _ctx()
            )
        ]

    streamed = asyncio.create_task(stream())
    await _wait_for(lambda: _turns(state, 2))
    await a.handler.on_cancel_task(CancelTaskRequest(id=r1.id), _ctx())
    events = await asyncio.wait_for(streamed, 10)

    assert events[-1].status.state == TaskState.TASK_STATE_CANCELED
    state['gate'].set()


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_stream_queued_behind_a_turn_that_ends_the_task(cluster) -> None:  # noqa: ANN001
    """The queued turn never runs; its caller sees none of the other turn."""
    a, b, state = cluster
    r1 = await a.handler.on_message_send(_send('m1'), _ctx())
    state['gate'].clear()
    running = asyncio.create_task(
        a.handler.on_message_send(_send('m2', r1), _ctx())
    )
    await _wait_for(lambda: _turns(state, 2))

    async def stream() -> list:
        return [
            e
            async for e in b.handler.on_message_send_stream(
                _send('m3', r1), _ctx()
            )
        ]

    streamed = asyncio.create_task(stream())
    await _wait_for(lambda: _item_count(b, 1))
    await a.handler.on_cancel_task(CancelTaskRequest(id=r1.id), _ctx())
    with contextlib.suppress(Exception):
        await running

    # Which message depends on how far the turn got when the task ended;
    # either way the caller sees an error and no foreign events.
    with pytest.raises(
        UnsupportedOperationError,
        match='ended before|already completed|terminal state',
    ):
        await asyncio.wait_for(streamed, 10)
    state['gate'].set()


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_recovery_reads_the_task_as_its_owner_with_a_custom_scope(
    dsn: str,
) -> None:
    """Tasks scoped by tenant and user are recovered under that scope."""

    def tenant_scope(context: ServerCallContext) -> str:
        return f'{context.tenant}:{context.user.user_name}'

    state = _agent_state()
    a = Replica(dsn, 'replica-a', state)
    b = Replica(dsn, 'replica-b', state)
    for replica in (a, b):
        replica.store = DatabaseTaskStore(
            engine=replica.engine,
            create_table=False,
            owner_resolver=tenant_scope,
        )
        replica.handler.task_store = replica.store
        replica.handler._active_task_registry._task_store = replica.store  # noqa: SLF001
    await a.start()
    await b.start()
    caller = _ctx('alice', tenant='acme')
    try:
        state['gate'].clear()
        asyncio.create_task(a.handler.on_message_send(_send('m1'), caller))
        await _wait_for(lambda: _turns(state, 1))
        registry = a.handler._active_task_registry  # noqa: SLF001
        task_id = next(iter(registry._active_tasks))  # noqa: SLF001

        async def working() -> bool:
            stored = await a.store.get(task_id, caller)
            return (
                stored is not None
                and stored.task.status.state == TaskState.TASK_STATE_WORKING
            )

        await _wait_for(working)
        await a.kill()

        async def failed() -> bool:
            stored = await b.store.get(task_id, caller)
            return stored.task.status.state == TaskState.TASK_STATE_FAILED

        await _wait_for(failed, 10)
    finally:
        await a.aclose()
        await b.aclose()


def test_queue_rejects_non_positive_intervals() -> None:
    engine = create_async_engine('sqlite+aiosqlite://')
    with pytest.raises(ValueError, match='positive'):
        DatabaseWorkQueue(engine, poll_interval=0)
    with pytest.raises(ValueError, match='greater than'):
        DatabaseWorkQueue(engine, heartbeat_interval=5, liveness_timeout=10)
    with pytest.raises(ValueError, match='finite'):
        DatabaseWorkQueue(engine, poll_interval=float('nan'))
    with pytest.raises(ValueError, match='at most 246'):
        DatabaseWorkQueue(engine, replica_name='x' * 247)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_every_process_gets_its_own_replica_id(dsn: str) -> None:
    name = 'a2a-agent-deployment-7c9f6d8b5d-x2k4p-' + 'x' * 30
    state = _agent_state()
    first = await Replica(dsn, name, state).start()
    second = await Replica(dsn, name, state).start()
    try:
        assert second.queue.replica_id.startswith(name)
        assert second.queue.replica_id != first.queue.replica_id
    finally:
        await first.aclose()
        await second.aclose()


# --- Queue-level races, with a worker that only records what it is asked --


class RecordingWorker:
    """Holds each claim it is handed, like an ActiveTask, until released."""

    def __init__(self) -> None:
        self.handled: list[str] = []
        self.recovered: list[str] = []
        self.recover_gate = asyncio.Event()
        self.recover_gate.set()
        self.held: dict[str, tuple] = {}

    async def handle(self, item, claim):  # noqa: ANN001, ANN201
        self.handled.append(item.task_id)

        def on_lost() -> None:
            pass

        claim.hold(on_lost)
        self.held[item.task_id] = (claim, on_lost)
        done = asyncio.get_running_loop().create_future()
        done.set_result(Outcome())
        return Admission(outcome=done)

    async def recover(self, task_id, context, reason) -> None:  # noqa: ANN001
        self.recovered.append(task_id)
        await self.recover_gate.wait()

    async def let_go(self, task_id: str) -> None:
        claim, on_lost = self.held.pop(task_id)
        await claim.release(on_lost)


async def _queue(
    dsn: str, name: str
) -> tuple[DatabaseWorkQueue, RecordingWorker]:
    engine = _create_engine(dsn)
    queue = DatabaseWorkQueue(
        engine,
        replica_name=name,
        poll_interval=0.02,
        heartbeat_interval=0.1,
        liveness_timeout=0.5,
        create_table=False,
    )
    worker = RecordingWorker()
    queue.register(worker)
    await queue.start()
    return queue, worker


async def _stop_queue(queue: DatabaseWorkQueue) -> None:
    with contextlib.suppress(Exception):
        await queue.aclose()
    await queue._engine.dispose()  # noqa: SLF001


def _item(task_id: str) -> WorkItem:
    return WorkItem(
        task_id=task_id, request=_send(task_id), call_context=_ctx()
    )


async def _claim_row(queue: DatabaseWorkQueue, task_id: str):  # noqa: ANN202
    async with queue._sessions() as session:  # noqa: SLF001
        return (
            await session.execute(
                select(
                    TaskClaimModel.replica_id,
                    TaskClaimModel.epoch,
                    TaskClaimModel.turn_running,
                ).where(TaskClaimModel.task_id == task_id)
            )
        ).one_or_none()


async def _declare(queue: DatabaseWorkQueue, replica_id: str) -> None:
    """Declares `replica_id` dead the way `queue`'s liveness pass would."""
    for _ in range(10):
        async with queue._sessions() as session:  # noqa: SLF001
            beat, dead = (
                await session.execute(
                    select(ReplicaModel.beat, ReplicaModel.dead).where(
                        ReplicaModel.replica_id == replica_id
                    )
                )
            ).one()
        if dead:
            return
        await queue._membership.declare_dead(replica_id, beat)  # noqa: SLF001
    raise AssertionError(f'Failed to declare replica {replica_id} dead')


async def _stop_liveness(queue: DatabaseWorkQueue) -> None:
    """Stops the heartbeat, liveness, and maintenance loops, as a long pause would."""
    for loop in queue._loops[1:]:  # noqa: SLF001
        loop.cancel()
    await asyncio.gather(*queue._loops[1:], return_exceptions=True)  # noqa: SLF001


async def _stop_watching(queue: DatabaseWorkQueue) -> None:
    """Stops peer watch and maintenance passes; the replica keeps its heartbeat."""
    for loop in queue._loops[2:]:  # noqa: SLF001
        loop.cancel()
    await asyncio.gather(*queue._loops[2:], return_exceptions=True)  # noqa: SLF001


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_replica_declared_dead_cannot_act_as_owner(dsn: str) -> None:
    a, _ = await _queue(dsn, 'replica-a')
    b, _ = await _queue(dsn, 'replica-b')
    try:
        await a.submit(_item('t1'))
        claim = a._claims['t1']  # noqa: SLF001
        await _stop_liveness(a)
        await _wait_for(lambda: _row_dead(b, a.replica_id), timeout=5)

        # Its claim was fenced, and it may not claim anything new.
        with pytest.raises(ClaimLostError):
            await claim.turn_started()
        with pytest.raises(InternalError, match='rejoining'):
            await a.submit(_item('t2'))
        assert await _claim_row(a, 't2') is None
    finally:
        await _stop_queue(a)
        await _stop_queue(b)


async def _row_dead(queue: DatabaseWorkQueue, replica_id: str) -> bool:
    async with queue._sessions() as session:  # noqa: SLF001
        dead = (
            await session.execute(
                select(ReplicaModel.dead).where(
                    ReplicaModel.replica_id == replica_id
                )
            )
        ).scalar_one_or_none()
    # None means the dead replica row was already garbage-collected by clean_up.
    return dead is None or bool(dead)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_takeover_leaves_a_claim_of_a_live_replica_alone(
    dsn: str,
) -> None:
    a, _ = await _queue(dsn, 'replica-a')
    b, _ = await _queue(dsn, 'replica-b')
    try:
        await a.submit(_item('t1'))
        first = await _claim_row(a, 't1')

        assert await b._claim_mgr._take_over('t1') is None  # noqa: SLF001
        assert await _claim_row(a, 't1') == first
    finally:
        await _stop_queue(a)
        await _stop_queue(b)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_every_claim_of_a_task_gets_a_new_epoch(dsn: str) -> None:
    a, worker = await _queue(dsn, 'replica-a')
    try:
        epochs = set()
        for _ in range(3):
            await a.submit(_item('t1'))
            epochs.add((await _claim_row(a, 't1')).epoch)
            await worker.let_go('t1')
            assert await _claim_row(a, 't1') is None
        assert len(epochs) == 3
    finally:
        await _stop_queue(a)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_work_waits_for_the_recovery_of_a_taken_over_task(
    dsn: str,
) -> None:
    a, stale = await _queue(dsn, 'replica-a')
    b, worker = await _queue(dsn, 'replica-b')
    try:
        await _stop_watching(b)
        await a.submit(_item('t1'))
        await a._claims['t1'].turn_started()  # noqa: SLF001
        await _stop_liveness(a)
        await _declare(b, a.replica_id)
        worker.recover_gate.clear()

        first = asyncio.create_task(b.submit(_item('t1')))
        await _wait_for(lambda: asyncio.sleep(0, result=bool(worker.recovered)))
        second = asyncio.create_task(b.submit(_item('t1')))
        await asyncio.sleep(0.2)
        assert worker.handled == []
        worker.recover_gate.set()
        await asyncio.wait_for(asyncio.gather(first, second), 5)

        assert worker.recovered == ['t1']
        assert worker.handled == ['t1', 't1']
        assert not (await _claim_row(b, 't1')).turn_running
        # The old owner leaves the task to its new owner when it stops.
        await a.aclose()
        assert stale.recovered == []
    finally:
        await _stop_queue(a)
        await _stop_queue(b)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_claim_is_kept_while_a_request_still_uses_it(dsn: str) -> None:
    a, worker = await _queue(dsn, 'replica-a')
    try:
        await a.submit(_item('t1'))
        # A second request got the claim but holds nothing yet.
        claim = await a._claim_mgr.claim('t1', {})  # noqa: SLF001
        await worker.let_go('t1')
        assert await _claim_row(a, 't1') is not None

        await claim.unreserve()
        assert await _claim_row(a, 't1') is None
    finally:
        await _stop_queue(a)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_failed_handle_gives_the_claim_back(dsn: str) -> None:
    a, worker = await _queue(dsn, 'replica-a')

    async def broken(item, claim):  # noqa: ANN001, ANN202
        raise RuntimeError('boom')

    worker.handle = broken
    try:
        with pytest.raises(RuntimeError):
            await a.submit(_item('t1'))
        assert await _claim_row(a, 't1') is None
    finally:
        await _stop_queue(a)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_shutdown_gives_idle_claims_up(dsn: str) -> None:
    a, _ = await _queue(dsn, 'replica-a')
    b, _ = await _queue(dsn, 'replica-b')
    try:
        await a.submit(_item('idle'))
        await a.submit(_item('busy'))
        await a._claims['busy'].turn_started()  # noqa: SLF001

        await a.aclose()

        assert await _claim_row(b, 'idle') is None
        assert await _claim_row(b, 'busy') is None
    finally:
        await _stop_queue(a)
        await _stop_queue(b)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_answer_lands_after_a_failed_write(dsn: str) -> None:
    a, _ = await _queue(dsn, 'replica-a')
    try:
        item_id = await a._mailbox.insert_item(_item('t1'), {})  # noqa: SLF001
        async with a._sessions.begin() as session:  # noqa: SLF001
            await session.execute(
                update(WorkItemModel)
                .where(WorkItemModel.id == item_id)
                .values(state='accepted')
            )
        real = a._sessions  # noqa: SLF001
        a._sessions = _FlakySessions(real)  # noqa: SLF001
        await asyncio.wait_for(
            a._mailbox.answer(item_id, {'task': {}}),  # noqa: SLF001
            5,
        )
        a._sessions = real  # noqa: SLF001
        async with real() as session:
            state = (
                await session.execute(
                    select(WorkItemModel.state).where(
                        WorkItemModel.id == item_id
                    )
                )
            ).scalar_one()
        assert state == 'done'
    finally:
        await _stop_queue(a)


class _FailingTransaction:
    async def __aenter__(self) -> None:
        raise OperationalError('UPDATE', {}, Exception('connection reset'))

    async def __aexit__(self, *exc) -> None:  # noqa: ANN002
        return None


class _FlakySessions:
    """Fails the first transaction, then behaves like `real`."""

    def __init__(self, real) -> None:  # noqa: ANN001
        self._real = real
        self._failures = 1

    def __call__(self, *args, **kwargs):  # noqa: ANN002, ANN003, ANN204
        return self._real(*args, **kwargs)

    def begin(self):  # noqa: ANN201
        if self._failures:
            self._failures -= 1
            return _FailingTransaction()
        return self._real.begin()


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_caller_cancelled_during_recovery_gives_the_claim_back(
    dsn: str,
) -> None:
    a, _ = await _queue(dsn, 'replica-a')
    b, worker = await _queue(dsn, 'replica-b')
    try:
        await _stop_watching(b)
        await a.submit(_item('t1'))
        await a._claims['t1'].turn_started()  # noqa: SLF001
        await _stop_liveness(a)
        await _declare(b, a.replica_id)
        worker.recover_gate.clear()

        caller = asyncio.create_task(b._claim_mgr.claim('t1', {}))  # noqa: SLF001
        await _wait_for(
            lambda: asyncio.sleep(
                0, result=bool(worker.recovered) or caller.done()
            )
        )
        if caller.done():
            caller.result()  # Raises what went wrong.
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller
        worker.recover_gate.set()
        await _wait_for(lambda: _released_claim(b, 't1'))
    finally:
        await _stop_queue(a)
        await _stop_queue(b)


async def _released_claim(queue: DatabaseWorkQueue, task_id: str) -> bool:
    return await _claim_row(queue, task_id) is None


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_stuck_recovery_does_not_hold_up_shutdown(dsn: str) -> None:
    a, _ = await _queue(dsn, 'replica-a')
    b, worker = await _queue(dsn, 'replica-b')
    try:
        await a.submit(_item('t1'))
        await a._claims['t1'].turn_started()  # noqa: SLF001
        await _stop_liveness(a)
        worker.recover_gate.clear()  # Never released.
        await _wait_for(lambda: asyncio.sleep(0, result=bool(worker.recovered)))

        await asyncio.wait_for(b.aclose(), 5)
    finally:
        worker.recover_gate.set()
        await _stop_queue(a)
        await _stop_queue(b)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_request_past_its_claim_cannot_start_a_turn_after_shutdown(
    dsn: str,
) -> None:
    a, _ = await _queue(dsn, 'replica-a')
    try:
        claim = await a._claim_mgr.claim('t1', {})  # noqa: SLF001
        assert claim is not None
        await a.aclose()

        with pytest.raises(ClaimLostError):
            await claim.turn_started()
        with pytest.raises(InternalError):
            await a._claim_mgr.claim('t2', {})  # noqa: SLF001
    finally:
        await _stop_queue(a)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_shutdown_keeps_a_claim_whose_turn_it_could_not_fail(
    dsn: str,
) -> None:
    a, worker = await _queue(dsn, 'replica-a')

    async def broken(task_id, context, reason) -> None:  # noqa: ANN001
        raise RuntimeError('store down')

    worker.recover = broken
    try:
        await a.submit(_item('t1'))
        await a._claims['t1'].turn_started()  # noqa: SLF001
        await a.aclose()

        row = await _claim_row(a, 't1')
        assert row is not None and row.turn_running
    finally:
        await _stop_queue(a)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_work_item_ids_are_never_reused(dsn: str) -> None:
    a, _ = await _queue(dsn, 'replica-a')
    try:
        first = await a._mailbox.insert_item(_item('t1'), {})  # noqa: SLF001
        async with a._sessions.begin() as session:  # noqa: SLF001
            await session.execute(
                delete(WorkItemModel).where(WorkItemModel.id == first)
            )
        second = await a._mailbox.insert_item(_item('t2'), {})  # noqa: SLF001

        assert second > first
    finally:
        await _stop_queue(a)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_failed_orphan_recovery_keeps_claim_and_retries(dsn: str) -> None:
    """Transient failure during orphan recovery must not delete TaskClaimModel."""
    a, _ = await _queue(dsn, 'replica-a')
    b, worker = await _queue(dsn, 'replica-b')
    try:
        await _stop_watching(b)
        await a.submit(_item('t1'))
        await a._claims['t1'].turn_started()  # noqa: SLF001
        await _stop_liveness(a)
        await _declare(b, a.replica_id)

        attempts = 0
        original_recover = worker.recover

        async def flaky_recover(task_id, context, reason):  # noqa: ANN001
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise RuntimeError('transient recovery failure')
            await original_recover(task_id, context, reason)

        worker.recover = flaky_recover  # type: ignore[method-assign]

        # First adoption pass fails recover(); claim must stay with turn_running=True.
        await b._claim_mgr.adopt_orphans()  # noqa: SLF001
        row = await _claim_row(b, 't1')
        assert row is not None
        assert row.replica_id == b.replica_id
        assert row.turn_running is True

        # Second pass retries recovery, clears turn_running, and releases the idle claim.
        await b._claim_mgr.adopt_orphans()  # noqa: SLF001
        await _wait_for(lambda: _released_claim(b, 't1'))
        assert attempts == 2
        assert worker.recovered == ['t1']
    finally:
        await _stop_queue(a)
        await _stop_queue(b)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_cancel_idle_task_holds_claim_during_cancel(dsn: str) -> None:
    """Cancel on an idle INPUT_REQUIRED task must own its DB claim while cancel runs."""
    state = _agent_state()
    in_cancel = asyncio.Event()
    release_cancel = asyncio.Event()
    claim_during_cancel: list[str | None] = []

    class InspectingAgent(TurnAgent):
        async def cancel(self, context, event_queue) -> None:  # noqa: ANN001
            in_cancel.set()
            await release_cancel.wait()
            await super().cancel(context, event_queue)

    a = Replica(dsn, 'replica-a', state)
    a.handler.agent_executor = InspectingAgent('replica-a', state)
    a.handler._active_task_registry._agent_executor = a.handler.agent_executor  # noqa: SLF001
    await a.start()
    try:
        r1 = await a.handler.on_message_send(_send('m1'), _ctx())
        assert r1.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
        # Wait until idle claim is released.
        await _wait_for(lambda: _released_claim(a.queue, r1.id))

        cancel_task = asyncio.create_task(
            a.handler.on_cancel_task(CancelTaskRequest(id=r1.id), _ctx())
        )
        await asyncio.wait_for(in_cancel.wait(), 5)
        claim_during_cancel.append(await _claim_holder(a, r1.id))
        release_cancel.set()
        canceled = await asyncio.wait_for(cancel_task, 5)

        assert claim_during_cancel == [a.queue.replica_id]
        assert canceled.status.state == TaskState.TASK_STATE_CANCELED
    finally:
        await a.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_lazy_auto_start_and_idempotent_start(dsn: str) -> None:
    """submit() lazily auto-starts DatabaseWorkQueue and start() is idempotent."""
    engine = _create_engine(dsn)
    queue = DatabaseWorkQueue(
        engine,
        replica_name='lazy',
        poll_interval=0.02,
        heartbeat_interval=0.1,
        liveness_timeout=0.5,
        create_table=False,
    )
    worker = RecordingWorker()
    queue.register(worker)
    try:
        admission = await queue.submit(_item('t-lazy'))
        await admission.outcome
        assert worker.handled == ['t-lazy']
        first_id = queue.replica_id
        # Repeated start() must be a no-op keeping the same replica_id.
        await queue.start()
        assert queue.replica_id == first_id
    finally:
        await _stop_queue(queue)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_forwarded_large_payload_over_64kb(dsn: str) -> None:
    """Forwarded work items exceeding MySQL's 64 KB BLOB limit round-trip."""
    state = _agent_state()
    a = await Replica(dsn, 'replica-a', state).start()
    b = await Replica(dsn, 'replica-b', state).start()
    try:
        state['gate'].clear()
        first = asyncio.create_task(
            a.handler.on_message_send(_send('m1'), _ctx())
        )
        task = await _running_task(a)

        large_text = 'A' * 80_000
        follow_up = asyncio.create_task(
            b.handler.on_message_send(
                _send(large_text, task, message_id='m-large'), _ctx()
            )
        )
        await _wait_for(lambda: _item_count(b, 1))
        state['gate'].set()
        _, r2 = await asyncio.wait_for(asyncio.gather(first, follow_up), 10)
        assert r2.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
        assert any(
            m.message_id == 'm-large' and m.parts[0].text == large_text
            for m in r2.history
        )
    finally:
        await a.aclose()
        await b.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_custom_table_names_work_end_to_end(tmp_path) -> None:  # noqa: ANN001
    """DatabaseWorkQueue supports custom table names via cached model factories."""
    url = f'sqlite+aiosqlite:///{tmp_path}/custom_wq.db'
    engine = _create_engine(url)
    queue = DatabaseWorkQueue(
        engine,
        replica_name='custom',
        poll_interval=0.02,
        heartbeat_interval=0.1,
        liveness_timeout=0.5,
        create_table=True,
        replica_table_name='custom_replicas',
        claim_table_name='custom_claims',
        work_item_table_name='custom_items',
    )
    worker = RecordingWorker()
    queue.register(worker)
    try:
        await queue.start()
        admission = await queue.submit(_item('t-custom'))
        await admission.outcome
        assert worker.handled == ['t-custom']
    finally:
        await _stop_queue(queue)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_forwarded_streaming_direct_message_and_silent_agent(
    dsn: str,
) -> None:
    """Forwarded streaming handles direct Message replies and silent agents without hanging."""
    from a2a.utils.errors import InvalidAgentResponseError

    class DirectMessageOrSilentAgent(AgentExecutor):
        def __init__(self, mode: str) -> None:
            self._mode = mode

        async def execute(self, context, event_queue) -> None:  # noqa: ANN001
            if self._mode == 'message':
                await event_queue.enqueue_event(
                    Message(
                        role=Role.ROLE_AGENT,
                        message_id='direct-1',
                        parts=[Part(text='direct reply')],
                    )
                )
            elif self._mode == 'silent':
                return

        async def cancel(self, context, event_queue) -> None:  # noqa: ANN001
            pass

    state = _agent_state()
    a = await Replica(dsn, 'replica-a', state).start()
    b = await Replica(dsn, 'replica-b', state).start()
    try:
        # Hold task claim on A with a DirectMessage agent.
        a.handler.agent_executor = DirectMessageOrSilentAgent('message')
        a.handler._active_task_registry._agent_executor = (  # noqa: SLF001
            a.handler.agent_executor
        )
        # Pre-claim a fresh task id on A so B forwards the streaming send.
        msg_task_id = 'direct-stream-task'
        claim = await a.queue._claim_mgr.claim(  # noqa: SLF001
            msg_task_id,
            a.queue._codec.encode(_ctx()),  # noqa: SLF001
        )
        assert claim is not None
        try:
            req = SendMessageRequest(
                message=Message(
                    role=Role.ROLE_USER,
                    message_id='m-direct',
                    parts=[Part(text='hi')],
                )
            )
            item = WorkItem(
                task_id=msg_task_id,
                request=req,
                call_context=_ctx(),
                streaming=True,
            )
            admission = await b.queue.submit(item)
            events = [
                e
                async for e in b.handler._forwarded_events(  # noqa: SLF001
                    msg_task_id,
                    TaskVersion.MISSING,
                    admission,
                    req,
                    _ctx(),
                )
            ]
            assert len(events) == 1
            assert isinstance(events[0], Message)
            assert events[0].parts[0].text == 'direct reply'
        finally:
            await claim.unreserve()

        # Now verify silent executor raises InvalidAgentResponseError instead of hanging.
        a.handler.agent_executor = DirectMessageOrSilentAgent('silent')
        a.handler._active_task_registry._agent_executor = (  # noqa: SLF001
            a.handler.agent_executor
        )
        silent_task_id = 'silent-stream-task'
        claim2 = await a.queue._claim_mgr.claim(  # noqa: SLF001
            silent_task_id,
            a.queue._codec.encode(_ctx()),  # noqa: SLF001
        )
        assert claim2 is not None
        try:
            req2 = SendMessageRequest(
                message=Message(
                    role=Role.ROLE_USER,
                    message_id='m-silent',
                    parts=[Part(text='hi')],
                )
            )
            item2 = WorkItem(
                task_id=silent_task_id,
                request=req2,
                call_context=_ctx(),
                streaming=True,
            )
            admission2 = await b.queue.submit(item2)
            with pytest.raises(InvalidAgentResponseError):
                async for _ in b.handler._forwarded_events(  # noqa: SLF001
                    silent_task_id,
                    TaskVersion.MISSING,
                    admission2,
                    req2,
                    _ctx(),
                ):
                    pass
        finally:
            await claim2.unreserve()
    finally:
        await a.aclose()
        await b.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_recover_for_shutdown_recovers_local_turn_after_prior_orphan_recovery(
    dsn: str,
) -> None:
    """A claim that recovered an orphan and later ran a new local turn is recovered on shutdown."""
    a, _ = await _queue(dsn, 'replica-a')
    b, worker = await _queue(dsn, 'replica-b')
    try:
        await _stop_watching(b)
        await a.submit(_item('t1'))
        await a._claims['t1'].turn_started()  # noqa: SLF001
        await _stop_liveness(a)
        await _declare(b, a.replica_id)

        # B takes over, recovers A's turn, then starts a brand-new local turn.
        claim = await b._claim_mgr.claim('t1', {})  # noqa: SLF001
        assert claim is not None
        assert worker.recovered == ['t1']
        await claim.turn_started()
        assert claim.turn_running is True
        assert claim.needs_recovery is False

        await b.aclose()
        assert worker.recovered == ['t1', 't1']
    finally:
        await _stop_queue(a)
        await _stop_queue(b)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_claim_is_released_after_forwarded_work_finishes(
    dsn: str,
) -> None:
    """After forwarded work is answered (ACCEPTED -> DONE), the owner releases its idle claim and locks."""
    state = _agent_state()
    a = await Replica(dsn, 'replica-a', state).start()
    b = await Replica(dsn, 'replica-b', state).start()
    try:
        state['gate'].clear()
        first = asyncio.create_task(
            a.handler.on_message_send(_send('m1'), _ctx())
        )
        task = await _running_task(a)

        follow = asyncio.create_task(
            b.handler.on_message_send(_send('m2', task), _ctx())
        )
        await _wait_for(lambda: _item_count(b, 1))
        state['gate'].set()
        await asyncio.wait_for(asyncio.gather(first, follow), 10)

        # Claim row, in-memory claims dict, and per-task lock dict must all empty.
        await _wait_for(lambda: _released_claim(a.queue, task.id))
        assert task.id not in a.queue._claims  # noqa: SLF001
        assert task.id not in a.queue._claim_mgr._task_locks  # noqa: SLF001
    finally:
        await a.aclose()
        await b.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_lease_lapse_mid_turn_preserves_turn_running_for_recovery(
    dsn: str,
) -> None:
    """If a turn aborts on claim loss / lease lapse, turn_running stays True so recovery still runs."""
    state = _agent_state()
    a = await Replica(
        dsn, 'replica-a', state, heartbeat_interval=0.05, liveness_timeout=0.3
    ).start()
    try:
        state['gate'].clear()
        turn = asyncio.create_task(
            a.handler.on_message_send(_send('m1'), _ctx())
        )
        task = await _running_task(a)

        # Simulate a lease lapse without peer takeover (heartbeat paused & expired).
        await _stop_liveness(a.queue)
        a.queue._membership._lease_until = 0.0  # noqa: SLF001
        state['gate'].set()

        with pytest.raises(InternalError):
            await asyncio.wait_for(turn, 5)

        # Task stayed WORKING, and turn_running MUST remain True so recovery can fail it.
        row = await _claim_row(a.queue, task.id)
        assert row is not None
        assert row.turn_running is True
    finally:
        await a.aclose()


def test_distributed_work_queue_requires_event_stream() -> None:
    engine = create_async_engine('sqlite+aiosqlite://')
    queue = DatabaseWorkQueue(engine, create_table=False)
    with pytest.raises(ValueError, match='event_stream'):
        DefaultRequestHandler(
            agent_executor=TurnAgent('a', _agent_state()),
            task_store=DatabaseTaskStore(engine=engine, create_table=False),
            agent_card=_wq_agent_card(),
            event_stream=None,
            work_queue=queue,
        )


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_crash_during_followup_before_working_fails_input_required_task(
    dsn: str,
) -> None:
    """PR 1 B1: crashing after follow-up message save before WORKING must fail the task."""
    in_followup = asyncio.Event()
    never_finish = asyncio.Event()

    class SlowFollowupAgent(AgentExecutor):
        async def execute(self, context, event_queue) -> None:  # noqa: ANN001
            task = context.current_task
            if task is None:
                task = new_task_from_user_message(context.message)
                await event_queue.enqueue_event(task)
                await TaskUpdater(
                    event_queue, task.id, task.context_id
                ).requires_input()
                return
            # Follow-up turn pauses BEFORE writing WORKING (task stays INPUT_REQUIRED).
            in_followup.set()
            await never_finish.wait()

        async def cancel(self, context, event_queue) -> None:  # noqa: ANN001
            pass

    state = _agent_state()
    a = Replica(dsn, 'replica-a', state)
    b = Replica(dsn, 'replica-b', state)
    a.handler.agent_executor = SlowFollowupAgent()
    a.handler._active_task_registry._agent_executor = a.handler.agent_executor  # noqa: SLF001
    await a.start()
    await b.start()
    try:
        r1 = await a.handler.on_message_send(_send('turn1'), _ctx())
        assert r1.status.state == TaskState.TASK_STATE_INPUT_REQUIRED

        followup = asyncio.create_task(
            a.handler.on_message_send(_send('turn2', r1), _ctx())
        )
        await asyncio.wait_for(in_followup.wait(), 5)
        # Task is still INPUT_REQUIRED with turn_running=True on replica-a.
        assert await _state(b, r1.id) == TaskState.TASK_STATE_INPUT_REQUIRED
        gen_before_crash = (await b.store.get(r1.id, _ctx())).task.generation

        await a.kill()
        await _wait_for(
            lambda: _is_state(b, r1.id, TaskState.TASK_STATE_FAILED)
        )
        failed = await b.store.get(r1.id, _ctx())
        assert failed is not None
        assert failed.task.status.state == TaskState.TASK_STATE_FAILED
        assert failed.task.generation == gen_before_crash + 1

        followup.cancel()
        with contextlib.suppress(BaseException):
            await followup
    finally:
        never_finish.set()
        await a.aclose()
        await b.aclose()


@pytest.mark.asyncio
async def test_rejected_if_generation_match_does_not_mutate_push_config() -> (
    None
):
    """PR 1 S2: a follow-up rejected by if_generation_match must not overwrite push config."""
    from a2a.server.tasks.inmemory_push_notification_config_store import (
        InMemoryPushNotificationConfigStore,
    )
    from a2a.server.tasks.inmemory_task_store import InMemoryTaskStore
    from a2a.types.a2a_pb2 import TaskPushNotificationConfig
    from a2a.utils.errors import TaskGenerationMismatchError

    push_store = InMemoryPushNotificationConfigStore()
    handler = DefaultRequestHandler(
        agent_executor=TurnAgent('a', _agent_state()),
        task_store=InMemoryTaskStore(),
        agent_card=_wq_agent_card(push_notifications=True),
        push_config_store=push_store,
        push_url_validator=None,
    )
    ctx = _ctx()
    try:
        r1 = await handler.on_message_send(_send('m1'), ctx)
        assert isinstance(r1, Task)
        orig = TaskPushNotificationConfig(
            id='cfg-1', url='https://example.com/orig'
        )
        await push_store.set_info(r1.id, orig, ctx)

        bad = _send('m2', r1)
        bad.configuration.if_generation_match = r1.generation + 99
        bad.configuration.task_push_notification_config.CopyFrom(
            TaskPushNotificationConfig(
                id='cfg-1', url='https://example.com/evil'
            )
        )
        with pytest.raises(TaskGenerationMismatchError):
            await handler.on_message_send(bad, ctx)

        saved = await push_store.get_info(r1.id, ctx)
        assert [c.url for c in saved] == ['https://example.com/orig']
    finally:
        await handler.aclose()
