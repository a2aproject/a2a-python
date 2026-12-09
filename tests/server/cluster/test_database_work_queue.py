"""Multi-replica tests for `DatabaseWorkQueue` over a shared database."""

import asyncio
import contextlib
import os

from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio

from _pytest.mark.structures import ParameterSet


pytest.importorskip('sqlalchemy', reason='Database tests require SQLAlchemy')

from a2a.auth.user import User
from a2a.helpers.proto_helpers import new_task_from_user_message
from a2a.server.agent_execution.agent_executor import AgentExecutor
from a2a.server.cluster import DatabaseWorkQueue
from a2a.server.cluster.database_event_stream import DatabaseTaskEventStream
from a2a.server.cluster.database_task_store import VersionedDatabaseTaskStore
from a2a.server.cluster.recovery import ABANDONED_TASK_REASON, SHUTDOWN_REASON
from a2a.server.cluster.version import TaskVersion
from a2a.server.cluster.work_queue import (
    Admission,
    ClaimLostError,
    Outcome,
    TaskClaim,
    WorkItem,
)
from a2a.server.context import ServerCallContext
from a2a.server.models import (
    Base,
    ReplicaModel,
    TaskClaimModel,
    WorkItemModel,
)
from a2a.server.request_handlers.default_request_handler_v2 import (
    DefaultRequestHandlerV2,
)
from a2a.server.tasks.task_updater import TaskUpdater
from a2a.types.a2a_pb2 import (
    AgentCapabilities,
    AgentCard,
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
from sqlalchemy.exc import IntegrityError, OperationalError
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
            reply = updater.new_agent_message(
                [Part(text=f'{self.name}:{context.message.message_id}')]
            )
            if context.message.message_id in self.state['complete']:
                await updater.complete(message=reply)
            else:
                await updater.requires_input(message=reply)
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
        # Message ids whose turn completes the task instead of asking for input.
        'complete': set(),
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


# A replica gives up its claims when one heartbeat round-trip takes longer
# than `liveness_timeout - heartbeat_interval`. On a loaded test machine a full
# garbage collection or a slow database answer takes over a second, so tests
# that do not wait for a lease to expire keep this far above that.
_LIVENESS_TIMEOUT = 10.0


class Replica:
    def __init__(self, dsn: str, name: str, agent_state: dict, **queue_kwargs):  # noqa: ANN003
        self.name = name
        self.engine = _create_engine(dsn)
        self.store = VersionedDatabaseTaskStore(
            engine=self.engine, create_table=False
        )
        defaults: dict = {
            'poll_interval': 0.02,
            'heartbeat_interval': 0.1,
            'liveness_timeout': _LIVENESS_TIMEOUT,
            'admission_timeout': 3.0,
            'create_table': False,
        }
        defaults.update(queue_kwargs)
        self.queue = DatabaseWorkQueue(
            self.engine,
            replica_name=name,
            **defaults,
        )
        self.handler = DefaultRequestHandlerV2(
            agent_executor=TurnAgent(name, agent_state),
            task_store=self.store,
            agent_card=AgentCard(
                capabilities=AgentCapabilities(streaming=True)
            ),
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
        self.store._db.async_session_maker = _dead_sessions  # noqa: SLF001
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

    await _crash(a, b)

    await _wait_for(
        lambda: _is_state(b, task_id, TaskState.TASK_STATE_FAILED), 10
    )
    stored = await b.store.get(task_id, _ctx())
    assert stored.task.status.message.parts[0].text == ABANDONED_TASK_REASON


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_crash_before_a_queued_turn_starts_fails_the_task(
    cluster,  # noqa: ANN001
) -> None:
    """A follow-up answered before its turn ran is not stranded when the
    owner dies after the turn ahead of it ended."""
    a, b, state = cluster
    r1 = await a.handler.on_message_send(_send('m1'), _ctx())
    state['gate'].clear()
    running = asyncio.create_task(
        a.handler.on_message_send(_send('m2', r1), _ctx())
    )
    await _wait_for(lambda: _turns(state, 2))
    await _wait_for(lambda: _is_state(a, r1.id, TaskState.TASK_STATE_WORKING))
    claim = a.queue._claims[r1.id]  # noqa: SLF001
    turn_started = claim.turn_started
    next_turn_starting = asyncio.Event()

    async def hold_next_turn() -> None:
        next_turn_starting.set()
        await asyncio.Event().wait()
        await turn_started()

    request = _send('m3', r1)
    request.configuration.CopyFrom(
        SendMessageConfiguration(return_immediately=True)
    )
    result = await asyncio.wait_for(
        a.handler.on_message_send(request, _ctx()), 5
    )
    assert result.history[-1].message_id == 'm3'
    claim.turn_started = hold_next_turn
    state['gate'].set()
    await running
    await asyncio.wait_for(next_turn_starting.wait(), 5)

    await _crash(a, b)

    await _wait_for(
        lambda: _is_state(b, r1.id, TaskState.TASK_STATE_FAILED), 10
    )
    stored = await b.store.get(r1.id, _ctx())
    assert stored.task.status.message.parts[0].text == ABANDONED_TASK_REASON


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_crash_when_return_immediately_queues_during_turn_ended_does_not_strand(
    cluster,  # noqa: ANN001
) -> None:
    """A returnImmediately follow-up entering _attach while turn_ended() is in
    flight is neither answered before turn_running is restored nor stranded on
    a crash before its turn starts."""
    a, b, state = cluster
    r1 = await a.handler.on_message_send(_send('m1'), _ctx())
    state['gate'].clear()
    running = asyncio.create_task(
        a.handler.on_message_send(_send('m2', r1), _ctx())
    )
    await _wait_for(lambda: _turns(state, 2))
    await _wait_for(lambda: _is_state(a, r1.id, TaskState.TASK_STATE_WORKING))
    active = await a.handler._active_task_registry.get(r1.id)  # noqa: SLF001
    assert active is not None
    claim = a.queue._claims[r1.id]  # noqa: SLF001

    m3_saved = asyncio.Event()
    m3_enter_attach = asyncio.Event()
    real_attach = active.attach

    async def _gated_attach(*args, **kwargs):  # noqa: ANN002, ANN003
        m3_saved.set()
        await m3_enter_attach.wait()
        return await real_attach(*args, **kwargs)

    active.attach = _gated_attach  # type: ignore[method-assign]
    request = _send('m3', r1)
    request.configuration.CopyFrom(
        SendMessageConfiguration(return_immediately=True)
    )
    m3_task = asyncio.create_task(a.handler.on_message_send(request, _ctx()))
    await asyncio.wait_for(m3_saved.wait(), 5)

    in_turn_ended = asyncio.Event()
    finish_turn_ended = asyncio.Event()
    real_turn_ended = claim.turn_ended

    async def _gated_turn_ended() -> None:
        in_turn_ended.set()
        await finish_turn_ended.wait()
        await real_turn_ended()

    next_turn_starting = asyncio.Event()
    real_turn_started = claim.turn_started

    async def _gated_turn_started() -> None:
        if not active._write_lock.locked():  # noqa: SLF001
            next_turn_starting.set()
            await asyncio.Event().wait()
        await real_turn_started()

    claim.turn_ended = _gated_turn_ended  # type: ignore[method-assign]
    claim.turn_started = _gated_turn_started  # type: ignore[method-assign]

    try:
        state['gate'].set()
        await asyncio.wait_for(in_turn_ended.wait(), 5)

        # Let m3 enter _attach while Turn 2's turn_ended() is still in flight.
        m3_enter_attach.set()

        async def _m3_queued() -> bool:
            return active._unfinished_turns >= 2  # noqa: SLF001

        await _wait_for(_m3_queued, 5)
        assert not m3_task.done()

        finish_turn_ended.set()
        await asyncio.wait_for(running, 5)
        await asyncio.wait_for(next_turn_starting.wait(), 5)

        row = await _claim_row(a.queue, r1.id)
        assert row is not None and row.turn_running

        await _crash(a, b)
    finally:
        state['gate'].set()
        m3_enter_attach.set()
        finish_turn_ended.set()
        m3_task.cancel()
        await asyncio.gather(m3_task, running, return_exceptions=True)

    await _wait_for(
        lambda: _is_state(b, r1.id, TaskState.TASK_STATE_FAILED), 10
    )
    stored = await b.store.get(r1.id, _ctx())
    assert stored.task.status.message.parts[0].text == ABANDONED_TASK_REASON


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_finish_stale_after_turn_handoff_releases_claim(
    cluster,  # noqa: ANN001
) -> None:
    """When hand_off kept turn_running=True and a follow-up observes a
    terminal state written elsewhere (_finish_stale), the consumer still ends
    the turn so the claim is released."""
    a, b, state = cluster
    r1 = await a.handler.on_message_send(_send('m1'), _ctx())
    state['gate'].clear()
    running = asyncio.create_task(
        a.handler.on_message_send(_send('m2', r1), _ctx())
    )
    await _wait_for(lambda: _turns(state, 2))
    await _wait_for(lambda: _is_state(a, r1.id, TaskState.TASK_STATE_WORKING))
    active = await a.handler._active_task_registry.get(r1.id)  # noqa: SLF001
    assert active is not None
    claim = a.queue._claims[r1.id]  # noqa: SLF001

    # Queue Turn 3 behind Turn 2 so Turn 2's _RequestCompleted takes hand_off
    # and keeps claim.turn_running=True across the handoff.
    m3_req = _send('m3', r1)
    m3_req.configuration.CopyFrom(
        SendMessageConfiguration(return_immediately=True)
    )
    await asyncio.wait_for(a.handler.on_message_send(m3_req, _ctx()), 5)

    # Pause the producer right after it acquires _request_lock for Turn 3,
    # before it checks _is_finished.
    handed_off = asyncio.Event()
    resume_producer = asyncio.Event()
    real_acquire = active._request_lock.acquire  # noqa: SLF001

    async def _gated_acquire() -> bool:
        acquired = await real_acquire()
        handed_off.set()
        await resume_producer.wait()
        return acquired

    active._request_lock.acquire = _gated_acquire  # type: ignore[method-assign]  # noqa: SLF001

    m4_in_activate = asyncio.Event()
    m4_run_append = asyncio.Event()
    real_append = active.append_client_message

    async def _gated_append(*args, **kwargs):  # noqa: ANN002, ANN003
        m4_in_activate.set()
        await m4_run_append.wait()
        return await real_append(*args, **kwargs)

    active.append_client_message = _gated_append  # type: ignore[method-assign]

    try:
        state['gate'].set()
        await asyncio.wait_for(running, 5)
        await asyncio.wait_for(handed_off.wait(), 5)
        assert claim.turn_running is True

        # m4 passes _validate_send while the task is still non-terminal, then
        # another writer marks it terminal before append_client_message runs,
        # so append_client_message hits _finish_stale().
        m4_task = asyncio.create_task(
            a.handler.on_message_send(_send('m4', r1), _ctx())
        )
        await asyncio.wait_for(m4_in_activate.wait(), 5)

        stored = await b.store.get(r1.id, _ctx())
        assert stored is not None
        terminal = Task()
        terminal.CopyFrom(stored.task)
        terminal.status.state = TaskState.TASK_STATE_CANCELED
        await b.store.save(
            terminal, prev_version=stored.version, context=_ctx()
        )

        m4_run_append.set()
        with pytest.raises(UnsupportedOperationError, match='terminal state'):
            await asyncio.wait_for(m4_task, 5)
        assert active.is_finished
    finally:
        state['gate'].set()
        m4_run_append.set()
        resume_producer.set()

    assert active._consumer_task is not None  # noqa: SLF001
    await asyncio.wait_for(asyncio.shield(active._consumer_task), 5)  # noqa: SLF001
    assert claim.turn_running is False
    assert await _claim_row(a.queue, r1.id) is None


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

    await _crash(a, b)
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
        a_id = a.queue.replica_id
        await _crash(a, b)

        async def a_declared_dead() -> bool:
            async with b.queue._sessions() as session:  # noqa: SLF001
                return bool(
                    (
                        await session.execute(
                            select(ReplicaModel.dead).where(
                                ReplicaModel.replica_id == a_id
                            )
                        )
                    ).scalar_one_or_none()
                )

        await _wait_for(a_declared_dead, 10)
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
async def test_forwarded_return_immediately_behind_a_running_turn_returns_at_once(
    cluster,  # noqa: ANN001
) -> None:
    """The follow-up gets the task with its message while the turn ahead of
    it still runs; its own turn runs afterwards on the owner."""
    a, b, state = cluster
    r1 = await a.handler.on_message_send(_send('m1'), _ctx())
    state['gate'].clear()
    running = asyncio.create_task(
        a.handler.on_message_send(_send('m2', r1), _ctx())
    )
    await _wait_for(lambda: _turns(state, 2))
    await _wait_for(lambda: _is_state(a, r1.id, TaskState.TASK_STATE_WORKING))
    before = await a.store.get(r1.id, _ctx())
    request = _send('m3', r1)
    request.configuration.CopyFrom(
        SendMessageConfiguration(return_immediately=True)
    )

    result = await asyncio.wait_for(
        b.handler.on_message_send(request, _ctx()), 5
    )

    assert not running.done()
    assert result.status.state == TaskState.TASK_STATE_WORKING
    assert result.generation == before.task.generation + 1
    assert result.history[-1].message_id == 'm3'
    state['gate'].set()
    await running
    await _wait_for(lambda: _turns(state, 3))
    assert state['turns'][-1] == ('replica-a', 'm3')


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

    await _crash(a, b)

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


async def _queued_turns(replica: Replica, task_id: str, count: int) -> bool:
    active_task = await replica.handler._active_task_registry.get(task_id)  # noqa: SLF001
    return active_task is not None and active_task._unfinished_turns >= count  # noqa: SLF001


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_send_queued_behind_a_turn_that_completes_the_task(
    cluster,  # noqa: ANN001
) -> None:
    """The queued turn never runs, its caller gets the completed task, and a
    subscriber on the owner ends cleanly at the completion."""
    a, b, state = cluster
    r1 = await a.handler.on_message_send(_send('m1'), _ctx())
    state['gate'].clear()
    state['complete'].add('m2')
    running = asyncio.create_task(
        a.handler.on_message_send(_send('m2', r1), _ctx())
    )
    await _wait_for(lambda: _turns(state, 2))
    await _wait_for(lambda: _is_state(a, r1.id, TaskState.TASK_STATE_WORKING))
    subscription = a.handler.on_subscribe_to_task(_subscribe(r1.id), _ctx())
    first = await anext(subscription)
    assert first.status.state == TaskState.TASK_STATE_WORKING

    async def rest() -> list:
        return [event async for event in subscription]

    subscribed = asyncio.create_task(rest())
    # Sent to the other replica, so it is forwarded to A and queued there.
    queued = asyncio.create_task(
        b.handler.on_message_send(_send('m3', r1), _ctx())
    )
    await _wait_for(lambda: _queued_turns(a, r1.id, 2))
    state['gate'].set()

    assert (await running).status.state == TaskState.TASK_STATE_COMPLETED
    result = await asyncio.wait_for(queued, 10)
    events = await asyncio.wait_for(subscribed, 10)

    assert result.status.state == TaskState.TASK_STATE_COMPLETED
    assert 'm3' in [message.message_id for message in result.history]
    assert events[-1].status.state == TaskState.TASK_STATE_COMPLETED
    assert [turn for _, turn in state['turns']] == ['m1', 'm2']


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
        replica.store = VersionedDatabaseTaskStore(
            engine=replica.engine,
            create_table=False,
            owner_resolver=tenant_scope,
        )
        replica.handler._versioned_store = replica.store  # noqa: SLF001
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
        await _crash(a, b)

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
        liveness_timeout=_LIVENESS_TIMEOUT,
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


async def _crash(replica: Replica, seen_by: Replica) -> None:
    """Kills `replica`; `seen_by` then declares it dead, as after the timeout."""
    replica_id = replica.queue.replica_id
    await replica.kill()
    await _declare(seen_by.queue, replica_id)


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

        # B's liveness pass finds A's counter stopped for longer than the
        # timeout: move the time B last saw it change into the past.
        async def found_dead() -> bool:
            seen_beats = b._membership._seen_beats  # noqa: SLF001
            seen = seen_beats.get(a.replica_id)
            if seen is not None:
                seen_beats[a.replica_id] = (
                    seen[0],
                    seen[1] - 2 * _LIVENESS_TIMEOUT,
                )
            return await _row_dead(b, a.replica_id)

        await _wait_for(found_dead, timeout=5)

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
async def test_claiming_a_claimed_task_raises_no_database_error(
    dsn: str,
) -> None:
    a, _ = await _queue(dsn, 'replica-a')
    b, _ = await _queue(dsn, 'replica-b')
    errors: list[BaseException] = []

    def _record(context) -> None:  # noqa: ANN001
        errors.append(context.original_exception)

    event.listen(b._engine.sync_engine, 'handle_error', _record)  # noqa: SLF001
    try:
        await a.submit(_item('t1'))
        first = await _claim_row(a, 't1')

        assert await b._claim_mgr._insert_claim('t1', {}) is None  # noqa: SLF001
        assert await _claim_row(a, 't1') == first
        if dsn.startswith('sqlite'):
            assert errors == []
    finally:
        event.remove(b._engine.sync_engine, 'handle_error', _record)  # noqa: SLF001
        await _stop_queue(a)
        await _stop_queue(b)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_concurrent_claims_of_different_tasks_raise_no_database_error(
    dsn: str,
) -> None:
    a, _ = await _queue(dsn, 'replica-a')
    errors: list[BaseException] = []

    def _record(context) -> None:  # noqa: ANN001
        errors.append(context.original_exception)

    event.listen(a._engine.sync_engine, 'handle_error', _record)  # noqa: SLF001
    try:
        for batch in range(5):
            claims = await asyncio.gather(
                *(
                    a._claim_mgr._insert_claim(f't{batch}-{i}', {})  # noqa: SLF001
                    for i in range(10)
                )
            )
            assert all(claim is not None for claim in claims)
        assert errors == []
    finally:
        event.remove(a._engine.sync_engine, 'handle_error', _record)  # noqa: SLF001
        await _stop_queue(a)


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
        # A real wait: nothing may be handled while recovery is blocked, and
        # there is no event for something that must not happen.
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
        await _declare(b, a.replica_id)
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
        liveness_timeout=_LIVENESS_TIMEOUT,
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
        liveness_timeout=_LIVENESS_TIMEOUT,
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

        # The claim row, the claim the queue holds and the per-task lock must
        # all go. The queue drops its own claim after the row delete commits.
        await _wait_for(lambda: _released_claim(a.queue, task.id))

        async def forgotten() -> bool:
            return (
                task.id not in a.queue._claims  # noqa: SLF001
                and task.id not in a.queue._claim_mgr._task_locks  # noqa: SLF001
            )

        await _wait_for(forgotten)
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
    a = await Replica(dsn, 'replica-a', state).start()
    state['gate'].clear()
    turn = asyncio.create_task(a.handler.on_message_send(_send('m1'), _ctx()))
    try:
        task = await _running_task(a)

        # Simulate a lease lapse without peer takeover (heartbeat paused & expired).
        await _stop_liveness(a.queue)
        # A turn waits one liveness timeout for a renewal before it gives up.
        a.queue._liveness_timeout = 0.3  # noqa: SLF001
        a.queue._membership._lease_until = 0.0  # noqa: SLF001
        state['gate'].set()

        with pytest.raises(InternalError):
            await asyncio.wait_for(turn, 5)

        # Task stayed WORKING, and turn_running MUST remain True so recovery can fail it.
        row = await _claim_row(a.queue, task.id)
        assert row is not None
        assert row.turn_running is True
    finally:
        turn.cancel()
        await asyncio.gather(turn, return_exceptions=True)
        await a.aclose()


def test_distributed_work_queue_requires_event_stream() -> None:
    engine = create_async_engine('sqlite+aiosqlite://')
    queue = DatabaseWorkQueue(engine, create_table=False)
    with pytest.raises(ValueError, match='event_stream'):
        DefaultRequestHandlerV2(
            agent_executor=TurnAgent('a', _agent_state()),
            task_store=VersionedDatabaseTaskStore(
                engine=engine, create_table=False
            ),
            agent_card=AgentCard(
                capabilities=AgentCapabilities(streaming=True)
            ),
            event_stream=None,
            work_queue=queue,
        )


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_crash_during_followup_before_working_fails_input_required_task(
    dsn: str,
) -> None:
    """Crashing after follow-up message save before WORKING must fail the task."""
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

        await _crash(a, b)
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
    """A follow-up rejected by if_generation_match must not overwrite push config."""
    from a2a.server.tasks.inmemory_push_notification_config_store import (
        InMemoryPushNotificationConfigStore,
    )
    from a2a.server.tasks.inmemory_task_store import InMemoryTaskStore
    from a2a.types.a2a_pb2 import TaskPushNotificationConfig
    from a2a.utils.errors import TaskGenerationMismatchError

    push_store = InMemoryPushNotificationConfigStore()
    handler = DefaultRequestHandlerV2(
        agent_executor=TurnAgent('a', _agent_state()),
        task_store=InMemoryTaskStore(),
        push_config_store=push_store,
        agent_card=AgentCard(
            capabilities=AgentCapabilities(
                streaming=True, push_notifications=True
            )
        ),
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


@pytest.mark.asyncio
@pytest.mark.timeout(20)
async def test_start_fails_clearly_when_tables_do_not_exist(tmp_path) -> None:  # noqa: ANN001
    """DatabaseWorkQueue.start() raises a clear error if tables are missing
    when create_table=False, and can still start once the tables are created."""
    dsn = f'sqlite+aiosqlite:///{tmp_path / "missing_wq.db"}'
    engine = create_async_engine(dsn)
    queue = DatabaseWorkQueue(
        engine,
        replica_name='missing-tables',
        create_table=False,
        poll_interval=0.05,
        heartbeat_interval=0.2,
        liveness_timeout=_LIVENESS_TIMEOUT,
    )
    try:
        with pytest.raises(
            RuntimeError,
            match=r'a2a_replicas.*a2a_task_claims.*a2a_work_items.*4e8b1f6a2c9d',
        ):
            await queue.start()

        # Creating the tables afterwards allows a retry of start() to succeed.
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        await queue.start()
    finally:
        await queue.aclose()
        await engine.dispose()


def _sqlite_engine_with_timeout(
    path: Path, busy_timeout_ms: int = 5000
) -> AsyncEngine:
    engine = create_async_engine(f'sqlite+aiosqlite:///{path}')

    @event.listens_for(engine.sync_engine, 'connect')
    def _set_sqlite_pragmas(dbapi_conn: Any, _record: Any) -> None:
        cursor = dbapi_conn.cursor()
        cursor.execute('PRAGMA journal_mode=WAL')
        cursor.execute(f'PRAGMA busy_timeout={busy_timeout_ms}')
        cursor.close()

    return engine


def _work_item_send(task_id: str, message_id: str) -> WorkItem:
    return WorkItem(
        task_id=task_id,
        request=SendMessageRequest(
            message=Message(
                message_id=message_id,
                role=Role.ROLE_USER,
                task_id=task_id,
                parts=[Part(text=message_id)],
            )
        ),
        call_context=ServerCallContext(),
    )


class _SimpleWorker:
    async def handle(self, item: WorkItem, claim: TaskClaim) -> Admission:  # noqa: ARG002
        fut: asyncio.Future[Outcome] = (
            asyncio.get_running_loop().create_future()
        )
        fut.set_result(Outcome(result=Task(id=item.task_id)))
        return Admission(outcome=fut)

    async def recover(
        self, task_id: str, context: ServerCallContext, reason: str
    ) -> None:
        return None


@pytest.mark.asyncio
@pytest.mark.timeout(20)
async def test_aclose_does_not_hang_when_deliver_loop_spawns_answer_during_shutdown(
    tmp_path: Path,
) -> None:
    """aclose() cancels helper tasks spawned by delivery loops during shutdown."""
    db_path = tmp_path / 'aclose_hang.db'
    eng_a = _sqlite_engine_with_timeout(db_path)
    eng_b = _sqlite_engine_with_timeout(db_path)
    async with eng_a.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    in_handle = asyncio.Event()
    finish_handle = asyncio.Event()
    never_done = asyncio.Event()

    class _SlowAdmitWorker:
        async def handle(self, item: WorkItem, claim: TaskClaim) -> Admission:
            if not item.forwarded:
                claim.hold(lambda: None)
                fut: asyncio.Future[Outcome] = (
                    asyncio.get_running_loop().create_future()
                )
                fut.set_result(Outcome(result=Task(id=item.task_id)))
                return Admission(outcome=fut)
            in_handle.set()
            await finish_handle.wait()

            async def slow_turn() -> Outcome:
                await never_done.wait()
                return Outcome(result=Task(id=item.task_id))

            return Admission(outcome=asyncio.create_task(slow_turn()))

        async def recover(
            self, task_id: str, context: ServerCallContext, reason: str
        ) -> None:
            return None

    q_a = DatabaseWorkQueue(
        eng_a, replica_name='a', create_table=False, poll_interval=0.02
    )
    q_b = DatabaseWorkQueue(
        eng_b, replica_name='b', create_table=False, poll_interval=0.02
    )
    assert not isinstance(
        getattr(q_a, '_transactions_idle', None), asyncio.Event
    )
    q_a.register(_SlowAdmitWorker())
    q_b.register(_SimpleWorker())
    await q_a.start()
    await q_b.start()
    try:
        adm_a = await q_a.submit(_work_item_send('t1', 'local'))
        assert adm_a.outcome is not None
        await adm_a.outcome

        adm_b = await q_b.submit(_work_item_send('t1', 'remote'))
        assert adm_b.outcome is not None
        await asyncio.wait_for(in_handle.wait(), timeout=5.0)

        close_task = asyncio.create_task(q_a.aclose())
        await asyncio.wait_for(q_a._stop_event.wait(), timeout=2.0)  # noqa: SLF001
        await asyncio.sleep(0)
        finish_handle.set()

        await asyncio.wait_for(close_task, timeout=2.0)

        with pytest.raises(InternalError, match=SHUTDOWN_REASON):
            await asyncio.wait_for(adm_b.outcome, timeout=5.0)

        async with eng_b.connect() as conn:
            dead = (
                await conn.execute(
                    select(ReplicaModel.dead).where(
                        ReplicaModel.replica_id == q_a.replica_id
                    )
                )
            ).scalar_one()
        assert dead is True
    finally:
        never_done.set()
        finish_handle.set()
        await q_a.aclose()
        await q_b.aclose()
        await eng_a.dispose()
        await eng_b.dispose()


@pytest.mark.asyncio
@pytest.mark.timeout(20)
async def test_aclose_drains_cancelled_loop_before_stopping_running_tasks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancelled loops unwind and their spawned tasks finish/cancel before shutdown writes."""
    from a2a.server.cluster import database_work_queue as dwq_module

    monkeypatch.setattr(
        dwq_module, '_SHUTDOWN_WAIT_TIMEOUT', 0.25, raising=False
    )

    db_path = tmp_path / 'aclose_drain_loops.db'
    eng_a = _sqlite_engine_with_timeout(db_path)
    eng_b = _sqlite_engine_with_timeout(db_path)
    async with eng_a.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    in_handle = asyncio.Event()
    cleanup_in_txn = asyncio.Event()
    allow_cleanup_commit = asyncio.Event()
    cleanup_committed = asyncio.Event()
    never_done = asyncio.Event()
    spawned_stuck: list[asyncio.Task[None]] = []

    q_a = DatabaseWorkQueue(
        eng_a, replica_name='a', create_table=False, poll_interval=0.02
    )
    q_b = DatabaseWorkQueue(
        eng_b, replica_name='b', create_table=False, poll_interval=0.02
    )

    class _BlockingWorker:
        async def handle(self, item: WorkItem, claim: TaskClaim) -> Admission:
            if not item.forwarded:
                claim.hold(lambda: None)
                fut: asyncio.Future[Outcome] = (
                    asyncio.get_running_loop().create_future()
                )
                fut.set_result(Outcome(result=Task(id=item.task_id)))
                return Admission(outcome=fut)
            in_handle.set()
            try:
                await never_done.wait()
            except asyncio.CancelledError:

                async def _cleanup_write() -> None:
                    async with q_a._transaction() as session:  # noqa: SLF001
                        session.add(
                            ReplicaModel(
                                replica_id='cleanup-sentinel',
                                beat=0,
                                dead=True,
                            )
                        )
                        cleanup_in_txn.set()
                        await allow_cleanup_commit.wait()
                    cleanup_committed.set()

                async def _stuck_helper() -> None:
                    await never_done.wait()

                q_a._spawn(_cleanup_write())  # noqa: SLF001
                spawned_stuck.append(q_a._spawn(_stuck_helper()))  # noqa: SLF001
                raise
            raise AssertionError('unreachable')

        async def recover(
            self, task_id: str, context: ServerCallContext, reason: str
        ) -> None:
            return None

    q_a.register(_BlockingWorker())
    q_b.register(_SimpleWorker())
    await q_a.start()
    await q_b.start()
    try:
        adm_a = await q_a.submit(_work_item_send('t1', 'local'))
        assert adm_a.outcome is not None
        await adm_a.outcome

        adm_b = await q_b.submit(_work_item_send('t1', 'remote'))
        assert adm_b.outcome is not None
        await asyncio.wait_for(in_handle.wait(), timeout=5.0)

        cleanup_done_before_fail = False
        stuck_cancelled_before_fail = False
        orig_fail = q_a._mailbox.fail_accepted_items  # noqa: SLF001

        async def _check_before_fail(replica_id: str, reason: str) -> None:
            nonlocal cleanup_done_before_fail, stuck_cancelled_before_fail
            cleanup_done_before_fail = cleanup_committed.is_set()
            stuck_cancelled_before_fail = bool(spawned_stuck) and (
                spawned_stuck[0].cancelled()
            )
            await orig_fail(replica_id, reason)

        monkeypatch.setattr(
            q_a._mailbox,
            'fail_accepted_items',
            _check_before_fail,  # noqa: SLF001
        )

        close_task = asyncio.create_task(q_a.aclose())
        await asyncio.wait_for(cleanup_in_txn.wait(), timeout=5.0)
        await _wait_for(
            lambda: asyncio.sleep(0, result=all(t.done() for t in q_a._loops)),  # noqa: SLF001
            timeout=2.0,
        )
        allow_cleanup_commit.set()

        await asyncio.wait_for(close_task, timeout=2.0)

        assert cleanup_done_before_fail is True
        assert stuck_cancelled_before_fail is True

        with pytest.raises(InternalError, match=SHUTDOWN_REASON):
            await asyncio.wait_for(adm_b.outcome, timeout=5.0)

        async with eng_b.connect() as conn:
            sentinel = (
                await conn.execute(
                    select(ReplicaModel.replica_id).where(
                        ReplicaModel.replica_id == 'cleanup-sentinel'
                    )
                )
            ).scalar_one_or_none()
            dead = (
                await conn.execute(
                    select(ReplicaModel.dead).where(
                        ReplicaModel.replica_id == q_a.replica_id
                    )
                )
            ).scalar_one()
        assert sentinel == 'cleanup-sentinel'
        assert dead is True
    finally:
        never_done.set()
        allow_cleanup_commit.set()
        await q_a.aclose()
        await q_b.aclose()
        await eng_a.dispose()
        await eng_b.dispose()


@pytest.mark.asyncio
@pytest.mark.timeout(20)
async def test_aclose_waits_for_inflight_transaction_and_bounds_shutdown_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """aclose() lets in-flight DB transactions commit, and bounds stuck waits."""
    from a2a.server.cluster import database_work_queue as dwq_module

    # Part 1: an in-flight write transaction in `_running` commits cleanly.
    db_path = tmp_path / 'aclose_inflight.db'
    eng = _sqlite_engine_with_timeout(db_path)
    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    q = DatabaseWorkQueue(
        eng, replica_name='a', create_table=False, poll_interval=0.02
    )
    q.register(_SimpleWorker())
    await q.start()

    in_txn = asyncio.Event()
    release_txn = asyncio.Event()

    async def _short_writer() -> None:
        async with q._transaction() as session:  # noqa: SLF001
            session.add(
                ReplicaModel(replica_id='inflight-sentinel', beat=0, dead=True)
            )
            in_txn.set()
            await release_txn.wait()

    try:
        writer = q._spawn(_short_writer())  # noqa: SLF001
        await asyncio.wait_for(in_txn.wait(), timeout=5.0)

        close_task = asyncio.create_task(q.aclose())
        await _wait_for(
            lambda: asyncio.sleep(0, result=all(t.done() for t in q._loops)),  # noqa: SLF001
            timeout=2.0,
        )
        assert not writer.done()
        release_txn.set()

        await asyncio.wait_for(close_task, timeout=2.0)
        assert not writer.cancelled()

        async with eng.connect() as conn:
            sentinel = (
                await conn.execute(
                    select(ReplicaModel.replica_id).where(
                        ReplicaModel.replica_id == 'inflight-sentinel'
                    )
                )
            ).scalar_one_or_none()
        assert sentinel == 'inflight-sentinel'
    finally:
        release_txn.set()
        await q.aclose()
        await eng.dispose()

    # Part 2: a stuck transaction does not hang aclose() beyond the timeout.
    monkeypatch.setattr(
        dwq_module, '_SHUTDOWN_WAIT_TIMEOUT', 0.1, raising=False
    )
    db_path2 = tmp_path / 'aclose_bounded.db'
    eng2 = _sqlite_engine_with_timeout(db_path2)
    async with eng2.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    q2 = DatabaseWorkQueue(
        eng2, replica_name='b', create_table=False, poll_interval=0.02
    )
    q2.register(_SimpleWorker())
    await q2.start()

    in_stuck_txn = asyncio.Event()
    never_done = asyncio.Event()

    async def _stuck_writer() -> None:
        async with q2._transaction():  # noqa: SLF001
            in_stuck_txn.set()
            await never_done.wait()

    try:
        stuck = q2._spawn(_stuck_writer())  # noqa: SLF001
        await asyncio.wait_for(in_stuck_txn.wait(), timeout=5.0)

        await asyncio.wait_for(q2.aclose(), timeout=2.0)
        assert stuck.cancelled()

        async with eng2.connect() as conn:
            dead = (
                await conn.execute(
                    select(ReplicaModel.dead).where(
                        ReplicaModel.replica_id == q2.replica_id
                    )
                )
            ).scalar_one()
        assert dead is True
    finally:
        never_done.set()
        await q2.aclose()
        await eng2.dispose()


@pytest.mark.asyncio
@pytest.mark.timeout(20)
async def test_aclose_retries_shutdown_writes_on_lock_contention(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Shutdown writes retry transient SQLite contention instead of failing."""
    # Part 1: real SQLite peer write lock held past busy_timeout.
    db_path = tmp_path / 'aclose_lock_peer.db'
    eng = _sqlite_engine_with_timeout(db_path, busy_timeout_ms=100)
    eng_peer = _sqlite_engine_with_timeout(db_path, busy_timeout_ms=100)
    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    q = DatabaseWorkQueue(
        eng, replica_name='a', create_table=False, poll_interval=0.02
    )
    q.register(_SimpleWorker())
    await q.start()

    peer_locked = asyncio.Event()
    lock_hit = asyncio.Event()
    loop = asyncio.get_running_loop()

    def _on_error(context: Any) -> None:
        if not isinstance(context.sqlalchemy_exception, OperationalError):
            return
        if q._closed and all(t.done() for t in q._loops):  # noqa: SLF001
            loop.call_soon_threadsafe(lock_hit.set)

    event.listen(eng.sync_engine, 'handle_error', _on_error)

    async def _peer_holds_lock() -> None:
        async with eng_peer.begin() as conn:
            await conn.execute(
                ReplicaModel.__table__.insert().values(
                    replica_id='peer-1', beat=0, dead=False
                )
            )
            peer_locked.set()
            # Hold the SQLite write lock until aclose() hits contention.
            await asyncio.wait_for(lock_hit.wait(), timeout=5.0)

    peer_task = asyncio.create_task(_peer_holds_lock())
    try:
        await asyncio.wait_for(peer_locked.wait(), timeout=5.0)
        await asyncio.wait_for(q.aclose(), timeout=5.0)
        assert lock_hit.is_set()
        await peer_task

        async with eng_peer.connect() as conn:
            dead = (
                await conn.execute(
                    select(ReplicaModel.dead).where(
                        ReplicaModel.replica_id == q.replica_id
                    )
                )
            ).scalar_one()
        assert dead is True
    finally:
        event.remove(eng.sync_engine, 'handle_error', _on_error)
        lock_hit.set()
        if not peer_task.done():
            peer_task.cancel()
            with contextlib.suppress(BaseException):
                await peer_task
        await q.aclose()
        await eng.dispose()
        await eng_peer.dispose()

    # Part 2: each shutdown write retries independently on transient contention.
    db_path2 = tmp_path / 'aclose_lock_each.db'
    eng2 = _sqlite_engine_with_timeout(db_path2)
    async with eng2.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    q2 = DatabaseWorkQueue(
        eng2, replica_name='b', create_table=False, poll_interval=0.02
    )
    q2.register(_SimpleWorker())
    await q2.start()
    try:
        async with q2._transaction() as session:  # noqa: SLF001
            session.add(
                TaskClaimModel(
                    task_id='t-idle',
                    replica_id=q2.replica_id,
                    epoch=1,
                    context={},
                    turn_running=False,
                )
            )
            session.add(
                TaskClaimModel(
                    task_id='t-accepted',
                    replica_id=q2.replica_id,
                    epoch=2,
                    context={},
                    turn_running=False,
                )
            )
            session.add(
                WorkItemModel(
                    task_id='t-accepted',
                    state='accepted',
                    submitter='other',
                    kind='send',
                    streaming=False,
                    request=b'',
                    context={},
                )
            )

        fail_next = False
        injected = 0
        orig_transaction = q2._transaction  # noqa: SLF001

        @contextlib.asynccontextmanager
        async def _flaky_transaction() -> AsyncGenerator[Any, None]:
            nonlocal fail_next, injected
            if fail_next:
                fail_next = False
                injected += 1
                raise OperationalError(
                    'WRITE', {}, Exception('database is locked')
                )
            async with orig_transaction() as session:
                yield session

        monkeypatch.setattr(q2, '_transaction', _flaky_transaction)

        orig_fail = q2._mailbox.fail_accepted_items  # noqa: SLF001
        orig_give_up = q2._claim_mgr.give_up_idle_claims  # noqa: SLF001
        orig_mark_dead = q2._membership.mark_dead  # noqa: SLF001

        async def _wrapped_fail(replica_id: str, reason: str) -> None:
            nonlocal fail_next
            fail_next = True
            await orig_fail(replica_id, reason)

        async def _wrapped_give_up() -> None:
            nonlocal fail_next
            fail_next = True
            await orig_give_up()

        async def _wrapped_mark_dead() -> None:
            nonlocal fail_next
            fail_next = True
            await orig_mark_dead()

        monkeypatch.setattr(
            q2._mailbox,
            'fail_accepted_items',
            _wrapped_fail,  # noqa: SLF001
        )
        monkeypatch.setattr(
            q2._claim_mgr,
            'give_up_idle_claims',
            _wrapped_give_up,  # noqa: SLF001
        )
        monkeypatch.setattr(
            q2._membership,
            'mark_dead',
            _wrapped_mark_dead,  # noqa: SLF001
        )

        await q2.aclose()

        assert injected == 3
        async with eng2.connect() as conn:
            item_row = (
                await conn.execute(
                    select(WorkItemModel.state, WorkItemModel.result).where(
                        WorkItemModel.task_id == 't-accepted'
                    )
                )
            ).one()
            claims = (
                (
                    await conn.execute(
                        select(TaskClaimModel.task_id).where(
                            TaskClaimModel.replica_id == q2.replica_id
                        )
                    )
                )
                .scalars()
                .all()
            )
            dead = (
                await conn.execute(
                    select(ReplicaModel.dead).where(
                        ReplicaModel.replica_id == q2.replica_id
                    )
                )
            ).scalar_one()
        assert item_row.state == 'done'
        assert SHUTDOWN_REASON in str(item_row.result)
        assert claims == []
        assert dead is True
    finally:
        await q2.aclose()
        await eng2.dispose()


@pytest.mark.asyncio
@pytest.mark.timeout(20)
@pytest.mark.parametrize(
    'failing_step', ['fail_accepted_items', 'give_up_idle_claims']
)
async def test_aclose_marks_replica_dead_when_earlier_shutdown_step_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failing_step: str,
) -> None:
    """mark_dead() still runs when an earlier shutdown write fails."""
    db_path = tmp_path / f'aclose_fail_{failing_step}.db'
    eng = _sqlite_engine_with_timeout(db_path)
    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    q = DatabaseWorkQueue(
        eng, replica_name='a', create_table=False, poll_interval=0.02
    )
    q.register(_SimpleWorker())
    await q.start()
    try:

        async def _boom(*_args: Any, **_kwargs: Any) -> None:
            raise RuntimeError('shutdown step failed')

        if failing_step == 'fail_accepted_items':
            monkeypatch.setattr(q._mailbox, 'fail_accepted_items', _boom)  # noqa: SLF001
        else:
            monkeypatch.setattr(q._claim_mgr, 'give_up_idle_claims', _boom)  # noqa: SLF001

        with pytest.raises(RuntimeError, match='shutdown step failed'):
            await q.aclose()

        async with eng.connect() as conn:
            dead = (
                await conn.execute(
                    select(ReplicaModel.dead).where(
                        ReplicaModel.replica_id == q.replica_id
                    )
                )
            ).scalar_one()
        assert dead is True
    finally:
        await eng.dispose()


_CANCEL_POOL_ERROR_FRAGMENTS = (
    'Exception terminating connection',
    'Error closing cursor',
    'Garbage collector is trying to clean up non-checked-in connection',
    'Task exception was never retrieved',
    'Future exception was never retrieved',
)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_cancel_scope_during_submit_and_claim_release_keeps_pool_and_claims_clean(
    dsn: str,
) -> None:
    """Level-triggered anyio cancel scopes do not poison the pool or leak claims."""
    import gc
    import logging

    import anyio

    from sqlalchemy import text

    class _PoolCapture(logging.Handler):
        def __init__(self) -> None:
            super().__init__()
            self.bad: list[str] = []

        def emit(self, record: logging.LogRecord) -> None:
            msg = record.getMessage()
            if any(frag in msg for frag in _CANCEL_POOL_ERROR_FRAGMENTS):
                self.bad.append(f'{record.name}:{record.levelname}:{msg}')

    cap = _PoolCapture()
    loop_errors: list[str] = []
    loop = asyncio.get_running_loop()
    orig_handler = loop.get_exception_handler()

    def _capture_loop_exc(
        _loop: asyncio.AbstractEventLoop, context: dict[str, object]
    ) -> None:
        msg = str(context.get('message', ''))
        if any(frag in msg for frag in _CANCEL_POOL_ERROR_FRAGMENTS):
            loop_errors.append(msg)
        if orig_handler is not None:
            orig_handler(_loop, context)

    # Free what earlier tests left behind first: a task of theirs that ended
    # with an error nobody read is reported when it is collected.
    gc.collect()
    for logger_name in ('sqlalchemy.pool', 'asyncio'):
        logging.getLogger(logger_name).addHandler(cap)
    loop.set_exception_handler(_capture_loop_exc)

    engine = (
        _create_engine(dsn)
        if dsn.startswith('sqlite')
        else create_async_engine(dsn, pool_size=1, max_overflow=0)
    )
    q = DatabaseWorkQueue(
        engine,
        replica_name='sse-cancel',
        create_table=False,
        poll_interval=0.05,
    )
    try:

        class _StreamingWorker:
            async def handle(
                self, item: WorkItem, claim: TaskClaim
            ) -> Admission:
                def on_lost() -> None:
                    return None

                claim.hold(on_lost)

                async def _gen() -> AsyncGenerator[Any, None]:
                    try:
                        yield Task(id=item.task_id)
                        # Stays open until the consumer closes it.
                        await asyncio.Event().wait()
                    finally:
                        await claim.release(on_lost)

                return Admission(events=_gen())

            async def recover(
                self, task_id: str, context: ServerCallContext, reason: str
            ) -> None:
                del task_id, context, reason

        q.register(_StreamingWorker())

        # Case 1: Cancel inside lazy start() and submit() during DB round-trips.
        cancel_scope_box: list[anyio.CancelScope | None] = [None]

        def _on_before_execute(*_args: object) -> None:
            scope = cancel_scope_box[0]
            if scope is not None:
                cancel_scope_box[0] = None
                loop.call_soon(scope.cancel)

        event.listen(
            engine.sync_engine, 'before_cursor_execute', _on_before_execute
        )
        try:
            for i in range(6):
                task_id = f't-cancel-submit-{i}'

                async def _sse_gen(
                    tid: str = task_id,
                ) -> AsyncGenerator[Any, None]:
                    item = WorkItem(
                        task_id=tid,
                        request=_send('hi'),
                        call_context=_ctx(),
                        streaming=True,
                    )
                    adm = await q.submit(item)
                    assert adm.events is not None
                    async for ev in adm.events:
                        yield ev

                gen = _sse_gen()
                try:
                    with anyio.CancelScope() as scope:
                        cancel_scope_box[0] = scope
                        await anext(gen)
                except BaseException:
                    pass
                finally:
                    cancel_scope_box[0] = None
                    with contextlib.suppress(BaseException):
                        await gen.aclose()

                async with engine.begin() as conn:
                    assert (
                        await conn.execute(text('SELECT 1'))
                    ).scalar_one() == 1
        finally:
            event.remove(
                engine.sync_engine, 'before_cursor_execute', _on_before_execute
            )

        if not q._started:  # noqa: SLF001
            await q.start()

        # Case 2: DatabaseClaim.release() inside an already-cancelled cancel scope.
        claim = await q._claim_mgr.claim(  # noqa: SLF001
            't-cancel-release',
            {
                'tenant': '',
                'extensions': [],
                'user': '',
                'authenticated': False,
            },
        )
        assert claim is not None

        def on_lost() -> None:
            return None

        claim.hold(on_lost)
        await claim.unreserve()

        with anyio.CancelScope() as scope:
            scope.cancel()
            with pytest.raises(asyncio.CancelledError):
                await claim.release(on_lost)

        async def _claim_released() -> bool:
            if 't-cancel-release' in q._claims:  # noqa: SLF001
                return False
            async with engine.connect() as conn:
                count = (
                    await conn.execute(
                        select(TaskClaimModel.task_id).where(
                            TaskClaimModel.task_id == 't-cancel-release'
                        )
                    )
                ).all()
            return len(count) == 0

        await _wait_for(_claim_released)

        # Case 3: Cancellation while awaiting claim.recovery still unreserves
        # and releases the claim once recovery completes.
        recovery_started = asyncio.Event()
        recovery_done = asyncio.Event()

        async def _slow_recover(
            task_id: str, context: ServerCallContext, reason: str
        ) -> None:
            del task_id, context, reason
            recovery_started.set()
            await recovery_done.wait()

        assert q._worker is not None  # noqa: SLF001
        q._worker.recover = _slow_recover  # type: ignore[method-assign]  # noqa: SLF001

        async with engine.begin() as conn:
            await conn.execute(
                ReplicaModel.__table__.insert().values(
                    replica_id='dead-peer', beat=0, dead=True
                )
            )
            await conn.execute(
                TaskClaimModel.__table__.insert().values(
                    task_id='t-cancel-recovery',
                    replica_id='dead-peer',
                    epoch=1,
                    context={
                        'tenant': '',
                        'extensions': [],
                        'user': '',
                        'authenticated': False,
                    },
                    turn_running=True,
                )
            )

        with anyio.CancelScope() as scope:

            async def _cancel_once_waiting() -> None:
                await recovery_started.wait()
                scope.cancel()

            cancel_task = asyncio.create_task(_cancel_once_waiting())
            try:
                with pytest.raises(asyncio.CancelledError):
                    await q._claim_mgr.claim('t-cancel-recovery', None)  # noqa: SLF001
            finally:
                await cancel_task

        recovery_done.set()

        async def _recovery_claim_released() -> bool:
            if 't-cancel-recovery' in q._claims:  # noqa: SLF001
                return False
            async with engine.connect() as conn:
                rows = (
                    await conn.execute(
                        select(TaskClaimModel.task_id).where(
                            TaskClaimModel.task_id == 't-cancel-recovery'
                        )
                    )
                ).all()
            return len(rows) == 0

        await _wait_for(_recovery_claim_released)

        async with engine.begin() as conn:
            assert (await conn.execute(text('SELECT 1'))).scalar_one() == 1

        gc.collect()
        await asyncio.sleep(0)
        assert not cap.bad, f'Unexpected pool/asyncio logs: {cap.bad}'
        assert not loop_errors, f'Unexpected loop exceptions: {loop_errors}'
    finally:
        await q.aclose()
        loop.set_exception_handler(orig_handler)
        for logger_name in ('sqlalchemy.pool', 'asyncio'):
            logging.getLogger(logger_name).removeHandler(cap)
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.timeout(20)
async def test_abandoned_submit_write_cleans_up_and_retrieves_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Abandoned claim/item writes clean up their rows and never leak task exceptions."""
    import gc

    import anyio

    loop = asyncio.get_running_loop()
    loop_errors: list[str] = []
    orig_handler = loop.get_exception_handler()

    def _capture_loop_exc(
        _loop: asyncio.AbstractEventLoop, context: dict[str, object]
    ) -> None:
        msg = str(context.get('message', ''))
        if any(frag in msg for frag in _CANCEL_POOL_ERROR_FRAGMENTS):
            loop_errors.append(msg)
        if orig_handler is not None:
            orig_handler(_loop, context)

    loop.set_exception_handler(_capture_loop_exc)
    db_path = tmp_path / 'abandoned_submit.db'
    eng = _sqlite_engine_with_timeout(db_path)
    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    q = DatabaseWorkQueue(
        eng, replica_name='abandon', create_table=False, poll_interval=0.05
    )
    q.register(_SimpleWorker())
    await q.start()
    try:
        # 1. Caller cancelled while _insert_claim is paused -> claim is still
        #    unreserved and deleted once the write finishes.
        insert_entered = asyncio.Event()
        release_insert = asyncio.Event()
        orig_insert_claim = q._claim_mgr._insert_claim  # noqa: SLF001

        async def _paused_insert_claim(
            task_id: str, context: dict[str, Any]
        ) -> Any:
            insert_entered.set()
            await release_insert.wait()
            return await orig_insert_claim(task_id, context)

        monkeypatch.setattr(
            q._claim_mgr,
            '_insert_claim',
            _paused_insert_claim,  # noqa: SLF001
        )

        with anyio.CancelScope() as scope:

            async def _trigger_cancel() -> None:
                await insert_entered.wait()
                scope.cancel()

            trigger = asyncio.create_task(_trigger_cancel())
            try:
                with pytest.raises(asyncio.CancelledError):
                    await q.submit(_work_item_send('t-abandon-claim', 'm1'))
            finally:
                await trigger

        release_insert.set()
        monkeypatch.setattr(
            q._claim_mgr,
            '_insert_claim',
            orig_insert_claim,  # noqa: SLF001
        )

        async def _abandoned_claim_gone() -> bool:
            if 't-abandon-claim' in q._claims:  # noqa: SLF001
                return False
            async with eng.connect() as conn:
                rows = (
                    await conn.execute(
                        select(TaskClaimModel.task_id).where(
                            TaskClaimModel.task_id == 't-abandon-claim'
                        )
                    )
                ).all()
            return len(rows) == 0

        await _wait_for(_abandoned_claim_gone)

        # 2. Caller cancelled while _insert_item is paused -> inserted mailbox
        #    row is forgotten once the write finishes.
        async with eng.begin() as conn:
            await conn.execute(
                ReplicaModel.__table__.insert().values(
                    replica_id='other-alive', beat=1, dead=False
                )
            )
            await conn.execute(
                TaskClaimModel.__table__.insert().values(
                    task_id='t-abandon-item',
                    replica_id='other-alive',
                    epoch=1,
                    context={},
                    turn_running=False,
                )
            )

        item_entered = asyncio.Event()
        release_item = asyncio.Event()
        orig_insert_item = q._mailbox._insert_item  # noqa: SLF001

        async def _paused_insert_item(
            item: WorkItem, encoded_context: dict[str, Any]
        ) -> int:
            item_entered.set()
            await release_item.wait()
            return await orig_insert_item(item, encoded_context)

        monkeypatch.setattr(
            q._mailbox,
            '_insert_item',
            _paused_insert_item,  # noqa: SLF001
        )

        with anyio.CancelScope() as scope:

            async def _trigger_item_cancel() -> None:
                await item_entered.wait()
                scope.cancel()

            trigger = asyncio.create_task(_trigger_item_cancel())
            try:
                with pytest.raises(asyncio.CancelledError):
                    await q.submit(_work_item_send('t-abandon-item', 'm2'))
            finally:
                await trigger

        release_item.set()
        monkeypatch.setattr(
            q._mailbox,
            '_insert_item',
            orig_insert_item,  # noqa: SLF001
        )

        async def _abandoned_item_gone() -> bool:
            async with eng.connect() as conn:
                rows = (
                    await conn.execute(
                        select(WorkItemModel.id).where(
                            WorkItemModel.task_id == 't-abandon-item'
                        )
                    )
                ).all()
            return len(rows) == 0

        await _wait_for(_abandoned_item_gone)

        # 3. An abandoned in-flight DB operation that raises logs no unretrieved
        #    task or future exception.
        err_entered = asyncio.Event()
        release_err = asyncio.Event()

        async def _failing_has_pending(
            task_id: str, *, before_id: int | None = None
        ) -> bool:
            del task_id, before_id
            err_entered.set()
            await release_err.wait()
            raise RuntimeError('transient failure')

        monkeypatch.setattr(
            q._mailbox,
            '_has_pending',
            _failing_has_pending,  # noqa: SLF001
        )
        with anyio.CancelScope() as scope:

            async def _trigger_err_cancel() -> None:
                await err_entered.wait()
                scope.cancel()

            trigger = asyncio.create_task(_trigger_err_cancel())
            try:
                with pytest.raises(asyncio.CancelledError):
                    await q._mailbox.has_pending('t-err')  # noqa: SLF001
            finally:
                await trigger

        release_err.set()
        await _wait_for(lambda: asyncio.sleep(0, result=not q._running))  # noqa: SLF001

        gc.collect()
        await asyncio.sleep(0)
        assert not loop_errors, f'Unexpected loop exceptions: {loop_errors}'
    finally:
        await q.aclose()
        loop.set_exception_handler(orig_handler)
        await eng.dispose()


@pytest.mark.asyncio
@pytest.mark.timeout(20)
async def test_missing_tables_check_passes_model_schema(tmp_path: Path) -> None:
    """start(create_table=False) checks each model's configured table schema."""
    from a2a.server.cluster._wq._common import WorkQueueModels
    from a2a.server.models import (
        create_replica_model,
        create_task_claim_model,
        create_work_item_model,
    )
    from sqlalchemy import MetaData, text
    from sqlalchemy.orm import DeclarativeBase

    main_db = tmp_path / 'main.db'
    schema_db = tmp_path / 'schema.db'

    class _SchemaBase(DeclarativeBase):
        metadata = MetaData(schema='wq_schema')

    replica_model = create_replica_model('a2a_replicas', _SchemaBase)
    claim_model = create_task_claim_model('a2a_task_claims', _SchemaBase)
    item_model = create_work_item_model('a2a_work_items', _SchemaBase)

    engine = create_async_engine(f'sqlite+aiosqlite:///{main_db}')

    @event.listens_for(engine.sync_engine, 'connect')
    def _attach_schema(dbapi_conn: Any, _record: Any) -> None:
        cursor = dbapi_conn.cursor()
        cursor.execute(f"ATTACH DATABASE '{schema_db}' AS wq_schema")
        cursor.close()

    try:
        async with engine.begin() as conn:
            await conn.run_sync(_SchemaBase.metadata.create_all)

        q_ok = DatabaseWorkQueue(engine, replica_name='ok', create_table=False)
        q_ok._models = WorkQueueModels(  # noqa: SLF001
            replica=replica_model, claim=claim_model, item=item_model
        )
        await q_ok.start()
        await q_ok.aclose()

        # Drop one table from wq_schema and create a decoy with the same name
        # in the default main schema; start() must still detect it as missing.
        async with engine.begin() as conn:
            await conn.execute(text('DROP TABLE wq_schema.a2a_work_items'))
            await conn.execute(
                text(
                    'CREATE TABLE main.a2a_work_items (id INTEGER PRIMARY KEY)'
                )
            )

        q_missing = DatabaseWorkQueue(
            engine, replica_name='missing', create_table=False
        )
        q_missing._models = WorkQueueModels(  # noqa: SLF001
            replica=replica_model, claim=claim_model, item=item_model
        )
        with pytest.raises(
            RuntimeError,
            match="DatabaseWorkQueue tables do not exist: 'a2a_work_items'",
        ):
            await q_missing.start()
    finally:
        await engine.dispose()


def test_work_queue_model_cache_is_thread_safe_and_releases_custom_base() -> (
    None
):
    """Work-queue model factories are thread-safe, reuse cached classes, and do not leak custom bases."""
    import gc
    import threading
    import weakref

    from a2a.server.models import (
        create_replica_model,
        create_task_claim_model,
        create_work_item_model,
    )
    from sqlalchemy.orm import DeclarativeBase

    def _run_concurrent_creation() -> tuple[weakref.ref[Any], weakref.ref[Any]]:
        class _CustomBase(DeclarativeBase):
            pass

        barrier = threading.Barrier(8)
        results: list[tuple[type, type, type]] = []
        errors: list[BaseException] = []
        results_lock = threading.Lock()

        def _worker() -> None:
            try:
                barrier.wait(timeout=5.0)
                triple = (
                    create_replica_model('custom_replicas', _CustomBase),
                    create_task_claim_model('custom_claims', _CustomBase),
                    create_work_item_model('custom_items', _CustomBase),
                )
                with results_lock:
                    results.append(triple)
            except BaseException as exc:  # noqa: BLE001
                with results_lock:
                    errors.append(exc)

        threads = [threading.Thread(target=_worker) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10.0)

        assert not errors
        assert len(results) == 8
        first = results[0]
        assert all(triple == first for triple in results)

        item_table = first[2].__table__
        assert any(
            idx.name == 'ix_custom_items_state_task_id'
            for idx in item_table.indexes
        )
        assert item_table.dialect_options['sqlite']['autoincrement'] is True

        # While _CustomBase stays alive, dropping model refs and collecting still
        # reuses the cached models without duplicate-table MetaData errors.
        first_ids = tuple(id(cls) for cls in first)
        model_ref = weakref.ref(first[0])
        results.clear()
        del first, item_table
        gc.collect()

        reused = (
            create_replica_model('custom_replicas', _CustomBase),
            create_task_claim_model('custom_claims', _CustomBase),
            create_work_item_model('custom_items', _CustomBase),
        )
        assert tuple(id(cls) for cls in reused) == first_ids
        return weakref.ref(_CustomBase), model_ref

    base_ref, model_ref = _run_concurrent_creation()
    gc.collect()
    assert base_ref() is None
    assert model_ref() is None


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_takeover_retries_when_turn_running_changes_before_update(
    dsn: str,
) -> None:
    """Takeover must re-read when turn_running flips between SELECT and UPDATE."""
    a, _ = await _queue(dsn, 'replica-a')
    b, worker = await _queue(dsn, 'replica-b')
    try:
        await _stop_watching(b)
        await a.submit(_item('t-race'))
        await _stop_liveness(a)
        await _declare(b, a.replica_id)

        injected = False
        orig_transaction = b._transaction  # noqa: SLF001

        @contextlib.asynccontextmanager
        async def _injecting_transaction():  # noqa: ANN202
            async with orig_transaction() as session:
                orig_execute = session.execute

                async def _wrapped_execute(stmt, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
                    nonlocal injected
                    result = await orig_execute(stmt, *args, **kwargs)
                    if not injected and getattr(stmt, 'is_select', False):
                        injected = True
                        await orig_execute(
                            update(TaskClaimModel)
                            .where(TaskClaimModel.task_id == 't-race')
                            .values(turn_running=True)
                        )
                    return result

                session.execute = _wrapped_execute  # type: ignore[method-assign]
                yield session

        b._transaction = _injecting_transaction  # type: ignore[method-assign]  # noqa: SLF001
        try:
            claim = await b._claim_mgr.claim('t-race', None)  # noqa: SLF001
        finally:
            b._transaction = orig_transaction  # type: ignore[method-assign]  # noqa: SLF001

        assert injected
        assert claim is not None
        assert worker.recovered == ['t-race']
        row = await _claim_row(b, 't-race')
        assert row is not None
        assert row.replica_id == b.replica_id
        assert row.turn_running is False
        await claim.unreserve()
    finally:
        await _stop_queue(a)
        await _stop_queue(b)


@pytest.mark.skipif(not POSTGRES_TEST_DSN, reason='POSTGRES_TEST_DSN not set')
@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_takeover_sees_concurrent_set_turn_on_postgresql() -> None:
    """Under PostgreSQL read-committed isolation, takeover must not drop concurrent set_turn(True)."""
    from sqlalchemy import text

    assert POSTGRES_TEST_DSN is not None
    engine_a = create_async_engine(POSTGRES_TEST_DSN)
    engine_b = create_async_engine(POSTGRES_TEST_DSN)
    queue_b: DatabaseWorkQueue | None = None
    try:
        async with engine_a.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
            await conn.run_sync(Base.metadata.create_all)

        queue_b = DatabaseWorkQueue(
            engine_b,
            replica_name='replica-b',
            create_table=False,
            poll_interval=0.02,
            heartbeat_interval=2.0,
            liveness_timeout=10.0,
        )
        worker = RecordingWorker()
        queue_b.register(worker)
        await queue_b.start()
        await _stop_watching(queue_b)

        async with engine_a.begin() as conn:
            await conn.execute(
                text(
                    'INSERT INTO a2a_replicas (replica_id, beat, dead) '
                    "VALUES ('replica-a-1', 1, false)"
                )
            )
            await conn.execute(
                text(
                    'INSERT INTO a2a_task_claims '
                    '(task_id, replica_id, epoch, context, turn_running) '
                    "VALUES ('task-race', 'replica-a-1', 100, :ctx, false)"
                ),
                {
                    'ctx': (
                        '{"tenant": "", "extensions": [], '
                        '"user": "alice", "authenticated": true}'
                    )
                },
            )

        # Replica A starts set_turn(True) while still alive and holds the row lock.
        conn_a = await engine_a.connect()
        tx_a = await conn_a.begin()
        try:
            res_a = await conn_a.execute(
                text(
                    'UPDATE a2a_task_claims SET turn_running = true '
                    "WHERE task_id = 'task-race' AND replica_id = 'replica-a-1' "
                    'AND epoch = 100 AND EXISTS ('
                    'SELECT 1 FROM a2a_replicas '
                    "WHERE replica_id = 'replica-a-1' AND dead = false)"
                )
            )
            assert res_a.rowcount == 1

            # Peer declares replica-a-1 dead and commits.
            async with engine_b.begin() as conn_b:
                await conn_b.execute(
                    text(
                        'UPDATE a2a_replicas SET dead = true '
                        "WHERE replica_id = 'replica-a-1'"
                    )
                )

            # Replica B takes over; its UPDATE blocks on Replica A's row lock.
            claim_task = asyncio.create_task(
                queue_b._claim_mgr.claim('task-race', None)  # noqa: SLF001
            )

            async def _takeover_blocked() -> bool:
                async with engine_b.connect() as check_conn:
                    waiting = (
                        await check_conn.execute(
                            text(
                                'SELECT 1 FROM pg_locks '
                                'WHERE NOT granted LIMIT 1'
                            )
                        )
                    ).first()
                    return waiting is not None

            await _wait_for(_takeover_blocked, timeout=5.0)
            assert not claim_task.done()

            # Commit Replica A's set_turn(True).
            await tx_a.commit()
        finally:
            await conn_a.close()

        claim = await asyncio.wait_for(claim_task, timeout=5.0)
        assert claim is not None
        assert worker.recovered == ['task-race']
        row = await _claim_row(queue_b, 'task-race')
        assert row is not None
        assert row.replica_id == queue_b.replica_id
        assert row.turn_running is False
        await claim.unreserve()
    finally:
        if queue_b is not None:
            with contextlib.suppress(Exception):
                await queue_b.aclose()
        with contextlib.suppress(Exception):
            async with engine_a.begin() as conn:
                await conn.run_sync(Base.metadata.drop_all)
        await engine_a.dispose()
        await engine_b.dispose()


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_failed_recovery_blocks_claim_and_reserve_and_retries_later(
    dsn: str,
) -> None:
    """Failed recovery must not hand out the claim via claim() or reserve(), and later attempts retry."""
    a, _ = await _queue(dsn, 'replica-a')
    b, worker = await _queue(dsn, 'replica-b')
    try:
        await _stop_watching(b)
        await a.submit(_item('task-unrecovered'))
        await a._claims['task-unrecovered'].turn_started()  # noqa: SLF001
        await _stop_liveness(a)
        await _declare(b, a.replica_id)

        fail_recovery = True
        recover_attempts = 0
        orig_recover = worker.recover

        async def flaky_recover(task_id, context, reason) -> None:  # noqa: ANN001
            nonlocal recover_attempts
            recover_attempts += 1
            if fail_recovery:
                raise RuntimeError('transient recovery failure')
            await orig_recover(task_id, context, reason)

        worker.recover = flaky_recover  # type: ignore[method-assign]

        # First submit takes over and attempts recovery; failure must raise and unreserve.
        with pytest.raises(InternalError):
            await b.submit(_item('task-unrecovered'))

        assert recover_attempts == 1
        assert worker.handled == []
        claim = b._claims['task-unrecovered']  # noqa: SLF001
        assert claim.needs_recovery is True
        assert claim.turn_running is True
        assert claim.users == 0
        row = await _claim_row(b, 'task-unrecovered')
        assert row is not None
        assert row.replica_id == b.replica_id
        assert row.turn_running is True

        # reserve() and mailbox delivery must refuse the unrecovered claim.
        assert await b._claim_mgr.reserve('task-unrecovered') is None  # noqa: SLF001
        encoded_ctx = b._codec.encode(_ctx())  # noqa: SLF001
        pending_id = await b._mailbox.insert_item(  # noqa: SLF001
            _item('task-unrecovered'), encoded_ctx
        )
        await b._mailbox.deliver_pending()  # noqa: SLF001
        assert worker.handled == []
        await b._mailbox.forget_quietly(pending_id)  # noqa: SLF001

        # Another claim() attempt while recovery still fails retries and unreserves.
        with pytest.raises(InternalError):
            await b._claim_mgr.claim('task-unrecovered', None)  # noqa: SLF001
        assert recover_attempts == 2
        assert claim.needs_recovery is True
        assert claim.users == 0

        # Once recovery succeeds, a later submit retries recovery and admits work.
        fail_recovery = False
        admission = await b.submit(_item('task-unrecovered'))
        await admission.outcome
        assert recover_attempts == 3
        assert worker.recovered == ['task-unrecovered']
        assert worker.handled == ['task-unrecovered']
        assert claim.needs_recovery is False
        assert claim.turn_running is False
        reserved = await b._claim_mgr.reserve('task-unrecovered')  # noqa: SLF001
        assert reserved is claim
        await reserved.unreserve()
    finally:
        await _stop_queue(a)
        await _stop_queue(b)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_heartbeat_failure_past_lease_drops_claims_and_rejoins_cleanly(
    dsn: str,
) -> None:
    """When heartbeats fail past the lease, running turns stop and recovery runs after rejoin."""
    state = _agent_state()
    a = await Replica(dsn, 'replica-a', state).start()
    try:
        state['gate'].clear()
        turn = asyncio.create_task(
            a.handler.on_message_send(_send('m1'), _ctx())
        )
        task = await _running_task(a)
        old_id = a.queue.replica_id
        claim = a.queue._claims[task.id]  # noqa: SLF001
        lost = asyncio.Event()
        claim.hold(lost.set)

        orig_heartbeat = a.queue._membership.heartbeat  # noqa: SLF001

        async def failing_heartbeat(_on_declared_dead) -> float:  # noqa: ANN001
            raise OperationalError(
                'SELECT 1', {}, Exception('connection refused')
            )

        # From here on the lease is short, so the failing heartbeat lets it
        # run out soon. A heartbeat still in flight renews it by as little.
        a.queue._liveness_timeout = 0.5  # noqa: SLF001
        a.queue._membership.heartbeat = failing_heartbeat  # type: ignore[method-assign]  # noqa: SLF001
        a.queue._membership._lease_until = a.queue._now() + 0.4  # noqa: SLF001
        try:
            await asyncio.wait_for(lost.wait(), timeout=5.0)

            async def _agent_stopped() -> bool:
                return state['running'] == 0

            await _wait_for(_agent_stopped, timeout=2.0)
            assert not a.queue._membership.lease_valid()  # noqa: SLF001
            assert not claim.active
            with pytest.raises(InternalError):
                await asyncio.wait_for(turn, timeout=5.0)
            row = await _claim_row(a.queue, task.id)
            assert row is not None
            assert row.replica_id == old_id
            assert row.turn_running is True
        finally:
            a.queue._liveness_timeout = _LIVENESS_TIMEOUT  # noqa: SLF001
            a.queue._membership.heartbeat = orig_heartbeat  # type: ignore[method-assign]  # noqa: SLF001

        # Once DB connectivity returns, the replica marks its old ID dead,
        # rejoins under a fresh ID, and adopts/recovers the interrupted task.
        async def _rejoined() -> bool:
            return a.queue.replica_id != old_id

        await _wait_for(_rejoined, timeout=5.0)
        assert a.queue._membership.lease_valid()  # noqa: SLF001
        await _wait_for(
            lambda: _is_state(a, task.id, TaskState.TASK_STATE_FAILED),
            timeout=5.0,
        )
    finally:
        state['gate'].set()
        await a.aclose()
        with contextlib.suppress(Exception):
            await turn


@pytest.mark.asyncio
@pytest.mark.timeout(20)
async def test_database_work_queue_serializes_local_handle_in_submit_order(
    tmp_path: Path,
) -> None:
    """Concurrent local submits for one task serialize handle() in submit order."""
    db_path = tmp_path / 'local_order.db'
    eng = _sqlite_engine_with_timeout(db_path)
    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    order: list[str] = []
    in_flight = 0
    max_in_flight = 0
    first_entered = asyncio.Event()
    release_first = asyncio.Event()
    outcomes: dict[str, asyncio.Future[Outcome]] = {}

    class _OrderedWorker:
        async def handle(self, item: WorkItem, claim: TaskClaim) -> Admission:
            nonlocal in_flight, max_in_flight
            assert isinstance(item.request, SendMessageRequest)
            tag = item.request.message.parts[0].text
            if item.task_id == 't-order':
                in_flight += 1
                max_in_flight = max(max_in_flight, in_flight)
                order.append(f'enter:{tag}:fwd={item.forwarded}')
            try:
                if tag == 'local1':
                    first_entered.set()
                    await release_first.wait()
                claim.hold(lambda: None)
                if item.task_id == 't-order':
                    order.append(f'admit:{tag}:fwd={item.forwarded}')
                fut: asyncio.Future[Outcome] = (
                    asyncio.get_running_loop().create_future()
                )
                if tag != 'local1':
                    fut.set_result(Outcome(result=Task(id=item.task_id)))
                outcomes[tag] = fut
                return Admission(outcome=fut)
            finally:
                if item.task_id == 't-order':
                    in_flight -= 1

        async def recover(
            self, task_id: str, context: ServerCallContext, reason: str
        ) -> None:
            del task_id, context, reason

    q = DatabaseWorkQueue(
        eng, replica_name='a', create_table=False, poll_interval=0.02
    )
    q.register(_OrderedWorker())
    await q.start()
    try:
        t1 = asyncio.create_task(q.submit(_work_item_send('t-order', 'local1')))
        await asyncio.wait_for(first_entered.wait(), timeout=5.0)

        t2 = asyncio.create_task(q.submit(_work_item_send('t-order', 'local2')))
        await _wait_for(
            lambda: asyncio.sleep(
                0,
                result=q._admission_locks.ref_count('t-order') == 2,  # noqa: SLF001
            )
        )
        t3 = asyncio.create_task(q.submit(_work_item_send('t-order', 'local3')))
        await _wait_for(
            lambda: asyncio.sleep(
                0,
                result=q._admission_locks.ref_count('t-order') == 3,  # noqa: SLF001
            )
        )

        # A different task is admitted concurrently while t-order is inside handle().
        adm_other = await asyncio.wait_for(
            q.submit(_work_item_send('t-other', 'other')), timeout=5.0
        )
        assert adm_other.outcome is not None
        assert (await adm_other.outcome).result == Task(id='t-other')
        assert order == ['enter:local1:fwd=False']

        # Releasing local1's handle() admits local2 and local3 in submit order
        # even while local1's turn outcome future is still unresolved.
        release_first.set()
        adm1, adm2, adm3 = await asyncio.wait_for(
            asyncio.gather(t1, t2, t3), timeout=5.0
        )
        assert adm1.outcome is not None
        assert adm2.outcome is not None
        assert adm3.outcome is not None
        assert not outcomes['local1'].done()
        assert (await adm2.outcome).result == Task(id='t-order')
        assert (await adm3.outcome).result == Task(id='t-order')
        outcomes['local1'].set_result(Outcome(result=Task(id='t-order')))
        assert (await adm1.outcome).result == Task(id='t-order')

        assert max_in_flight == 1
        assert order == [
            'enter:local1:fwd=False',
            'admit:local1:fwd=False',
            'enter:local2:fwd=False',
            'admit:local2:fwd=False',
            'enter:local3:fwd=False',
            'admit:local3:fwd=False',
        ]
        assert not q._admission_locks  # noqa: SLF001
    finally:
        release_first.set()
        await q.aclose()
        await eng.dispose()


@pytest.mark.asyncio
@pytest.mark.timeout(20)
async def test_database_work_queue_serializes_forwarded_and_local_and_counts_admitting(
    tmp_path: Path,
) -> None:
    """Local submits do not overtake accepted-but-unadmitted or queued forwarded items."""
    db_path = tmp_path / 'fwd_local_fifo.db'
    eng_a = _sqlite_engine_with_timeout(db_path)
    eng_b = _sqlite_engine_with_timeout(db_path)
    async with eng_a.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    order: list[str] = []
    in_flight = 0
    max_in_flight = 0
    entered: dict[str, asyncio.Event] = {
        'fwd-1': asyncio.Event(),
        'fwd-a': asyncio.Event(),
    }
    gates: dict[str, asyncio.Event] = {
        'fwd-1': asyncio.Event(),
        'fwd-a': asyncio.Event(),
    }
    fwd1_outcome: asyncio.Future[Outcome] | None = None

    class _TrackingWorker:
        async def handle(self, item: WorkItem, claim: TaskClaim) -> Admission:
            nonlocal in_flight, max_in_flight, fwd1_outcome
            assert isinstance(item.request, SendMessageRequest)
            tag = item.request.message.parts[0].text
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
            order.append(f'enter:{tag}:fwd={item.forwarded}')
            try:
                if tag in entered:
                    entered[tag].set()
                    await gates[tag].wait()
                claim.hold(lambda: None)
                order.append(f'admit:{tag}:fwd={item.forwarded}')
                fut: asyncio.Future[Outcome] = (
                    asyncio.get_running_loop().create_future()
                )
                if tag == 'fwd-1':
                    fwd1_outcome = fut
                else:
                    fut.set_result(Outcome(result=Task(id=item.task_id)))
                return Admission(outcome=fut)
            finally:
                in_flight -= 1

        async def recover(
            self, task_id: str, context: ServerCallContext, reason: str
        ) -> None:
            del task_id, context, reason

    qa = DatabaseWorkQueue(
        eng_a, replica_name='a', create_table=False, poll_interval=0.02
    )
    qb = DatabaseWorkQueue(
        eng_b, replica_name='b', create_table=False, poll_interval=0.02
    )
    qa.register(_TrackingWorker())
    qb.register(_TrackingWorker())
    await qa.start()
    await qb.start()
    try:
        # Establish ownership of 't-fifo' on replica A.
        adm_init = await qa.submit(_work_item_send('t-fifo', 'init'))
        assert adm_init.outcome is not None
        await adm_init.outcome
        order.clear()
        max_in_flight = 0

        # Part 1: fwd-1 is ACCEPTED and paused inside handle(); has_pending()
        # counts it and a concurrent local submit waits behind it, while once
        # fwd-1 is admitted (turn still running, DB row still ACCEPTED),
        # has_pending() is False and local admission proceeds immediately.
        adm_fwd1 = await qb.submit(_work_item_send('t-fifo', 'fwd-1'))
        await asyncio.wait_for(entered['fwd-1'].wait(), timeout=5.0)

        admitting_ids = qa._mailbox._admitting.get('t-fifo', set())  # noqa: SLF001
        assert len(admitting_ids) == 1
        fwd1_id = next(iter(admitting_ids))
        assert await qa._mailbox.has_pending('t-fifo') is True  # noqa: SLF001
        assert (
            await qa._mailbox.has_pending('t-fifo', before_id=fwd1_id + 1)  # noqa: SLF001
            is True
        )
        assert (
            await qa._mailbox.has_pending('t-fifo', before_id=fwd1_id)  # noqa: SLF001
            is False
        )

        t_loc = asyncio.create_task(
            qa.submit(_work_item_send('t-fifo', 'local-after-1'))
        )
        await _wait_for(
            lambda: asyncio.sleep(
                0,
                result=qa._admission_locks.ref_count('t-fifo') == 2,  # noqa: SLF001
            )
        )
        assert order == ['enter:fwd-1:fwd=True']

        gates['fwd-1'].set()
        adm_loc = await asyncio.wait_for(t_loc, timeout=5.0)
        assert adm_loc.outcome is not None
        assert (await adm_loc.outcome).result == Task(id='t-fifo')
        assert fwd1_outcome is not None
        assert not fwd1_outcome.done()
        # Running turn of fwd-1 stays ACCEPTED in DB, but is already admitted.
        assert await qa._mailbox.has_pending('t-fifo') is False  # noqa: SLF001
        assert max_in_flight == 1
        assert order == [
            'enter:fwd-1:fwd=True',
            'admit:fwd-1:fwd=True',
            'enter:local-after-1:fwd=False',
            'admit:local-after-1:fwd=False',
        ]
        fwd1_outcome.set_result(Outcome(result=Task(id='t-fifo')))
        assert adm_fwd1.outcome is not None
        assert (
            await asyncio.wait_for(adm_fwd1.outcome, timeout=5.0)
        ).result == (Task(id='t-fifo'))

        # Part 2: fwd-a is paused in handle() while fwd-b is PENDING in DB;
        # a local submit arriving on owner A must queue behind fwd-b.
        order.clear()
        max_in_flight = 0
        adm_fwda = await qb.submit(_work_item_send('t-fifo', 'fwd-a'))
        await asyncio.wait_for(entered['fwd-a'].wait(), timeout=5.0)
        adm_fwdb = await qb.submit(_work_item_send('t-fifo', 'fwd-b'))
        t_loc_c = asyncio.create_task(
            qa.submit(_work_item_send('t-fifo', 'local-c'))
        )
        await _wait_for(
            lambda: asyncio.sleep(
                0,
                result=qa._admission_locks.ref_count('t-fifo') == 2,  # noqa: SLF001
            )
        )
        gates['fwd-a'].set()
        adm_loc_c = await asyncio.wait_for(t_loc_c, timeout=5.0)
        assert adm_fwda.outcome is not None
        assert adm_fwdb.outcome is not None
        assert adm_loc_c.outcome is not None
        await asyncio.wait_for(
            asyncio.gather(
                adm_fwda.outcome, adm_fwdb.outcome, adm_loc_c.outcome
            ),
            timeout=5.0,
        )
        assert max_in_flight == 1
        assert order == [
            'enter:fwd-a:fwd=True',
            'admit:fwd-a:fwd=True',
            'enter:fwd-b:fwd=True',
            'admit:fwd-b:fwd=True',
            'enter:local-c:fwd=True',
            'admit:local-c:fwd=True',
        ]
        assert not qa._admission_locks  # noqa: SLF001
        assert not qa._mailbox._admitting  # noqa: SLF001
    finally:
        for ev in gates.values():
            ev.set()
        if fwd1_outcome is not None and not fwd1_outcome.done():
            fwd1_outcome.set_result(Outcome(result=Task(id='t-fifo')))
        await qa.aclose()
        await qb.aclose()
        await eng_a.dispose()
        await eng_b.dispose()


@pytest.mark.asyncio
@pytest.mark.timeout(20)
async def test_database_work_queue_admission_does_not_deadlock_on_error_or_cancellation(
    tmp_path: Path,
) -> None:
    """Errors in handle() or caller cancellations release per-task admission locks."""
    db_path = tmp_path / 'admit_errors.db'
    eng_a = _sqlite_engine_with_timeout(db_path)
    eng_b = _sqlite_engine_with_timeout(db_path)
    async with eng_a.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    events: list[str] = []
    entered: dict[str, asyncio.Event] = {
        'local-boom': asyncio.Event(),
        'fwd-boom': asyncio.Event(),
        'holder': asyncio.Event(),
    }
    gates: dict[str, asyncio.Event] = {
        'local-boom': asyncio.Event(),
        'fwd-boom': asyncio.Event(),
    }
    never = asyncio.Event()

    class _FaultyWorker:
        async def handle(self, item: WorkItem, claim: TaskClaim) -> Admission:
            assert isinstance(item.request, SendMessageRequest)
            tag = item.request.message.parts[0].text
            events.append(f'enter:{tag}')
            if tag in ('local-boom', 'fwd-boom'):
                entered[tag].set()
                await gates[tag].wait()
                raise RuntimeError(f'{tag} failed')
            if tag == 'holder':
                entered['holder'].set()
                await never.wait()
            claim.hold(lambda: None)
            events.append(f'admit:{tag}')
            fut: asyncio.Future[Outcome] = (
                asyncio.get_running_loop().create_future()
            )
            fut.set_result(Outcome(result=Task(id=item.task_id)))
            return Admission(outcome=fut)

        async def recover(
            self, task_id: str, context: ServerCallContext, reason: str
        ) -> None:
            del task_id, context, reason

    qa = DatabaseWorkQueue(
        eng_a, replica_name='a', create_table=False, poll_interval=0.02
    )
    qb = DatabaseWorkQueue(
        eng_b, replica_name='b', create_table=False, poll_interval=0.02
    )
    qa.register(_FaultyWorker())
    qb.register(_FaultyWorker())
    await qa.start()
    await qb.start()
    try:
        # Establish claim on replica A.
        adm_init = await qa.submit(_work_item_send('t-err', 'init'))
        assert adm_init.outcome is not None
        await adm_init.outcome
        events.clear()

        # 1. Local handle() error unblocks the queued local submit.
        t_local_boom = asyncio.create_task(
            qa.submit(_work_item_send('t-err', 'local-boom'))
        )
        await asyncio.wait_for(entered['local-boom'].wait(), timeout=5.0)
        t_after_local = asyncio.create_task(
            qa.submit(_work_item_send('t-err', 'after-local-boom'))
        )
        await _wait_for(
            lambda: asyncio.sleep(
                0,
                result=qa._admission_locks.ref_count('t-err') == 2,  # noqa: SLF001
            )
        )
        gates['local-boom'].set()
        with pytest.raises(RuntimeError, match='local-boom failed'):
            await asyncio.wait_for(t_local_boom, timeout=5.0)
        adm_after_local = await asyncio.wait_for(t_after_local, timeout=5.0)
        assert adm_after_local.outcome is not None
        assert (await adm_after_local.outcome).result == Task(id='t-err')

        # 2. Forwarded handle() error answers the caller and unblocks local submit.
        adm_fwd_boom = await qb.submit(_work_item_send('t-err', 'fwd-boom'))
        await asyncio.wait_for(entered['fwd-boom'].wait(), timeout=5.0)
        t_after_fwd = asyncio.create_task(
            qa.submit(_work_item_send('t-err', 'after-fwd-boom'))
        )
        await _wait_for(
            lambda: asyncio.sleep(
                0,
                result=qa._admission_locks.ref_count('t-err') == 2,  # noqa: SLF001
            )
        )
        gates['fwd-boom'].set()
        assert adm_fwd_boom.outcome is not None
        with pytest.raises(InternalError):
            await asyncio.wait_for(adm_fwd_boom.outcome, timeout=5.0)
        adm_after_fwd = await asyncio.wait_for(t_after_fwd, timeout=5.0)
        assert adm_after_fwd.outcome is not None
        assert (await adm_after_fwd.outcome).result == Task(id='t-err')

        # 3. Cancelling a waiting submit and an active holder unblocks the next submit.
        t_holder = asyncio.create_task(
            qa.submit(_work_item_send('t-err', 'holder'))
        )
        await asyncio.wait_for(entered['holder'].wait(), timeout=5.0)
        t_waiter = asyncio.create_task(
            qa.submit(_work_item_send('t-err', 'cancelled-waiter'))
        )
        await _wait_for(
            lambda: asyncio.sleep(
                0,
                result=qa._admission_locks.ref_count('t-err') == 2,  # noqa: SLF001
            )
        )
        t_after_cancel = asyncio.create_task(
            qa.submit(_work_item_send('t-err', 'after-cancel'))
        )
        await _wait_for(
            lambda: asyncio.sleep(
                0,
                result=qa._admission_locks.ref_count('t-err') == 3,  # noqa: SLF001
            )
        )
        t_waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(t_waiter, timeout=5.0)
        t_holder.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(t_holder, timeout=5.0)

        adm_after_cancel = await asyncio.wait_for(t_after_cancel, timeout=5.0)
        assert adm_after_cancel.outcome is not None
        assert (await adm_after_cancel.outcome).result == Task(id='t-err')

        assert events == [
            'enter:local-boom',
            'enter:after-local-boom',
            'admit:after-local-boom',
            'enter:fwd-boom',
            'enter:after-fwd-boom',
            'admit:after-fwd-boom',
            'enter:holder',
            'enter:after-cancel',
            'admit:after-cancel',
        ]
        assert not qa._admission_locks  # noqa: SLF001
        assert not qa._mailbox._admitting  # noqa: SLF001
    finally:
        for ev in gates.values():
            ev.set()
        never.set()
        await qa.aclose()
        await qb.aclose()
        await eng_a.dispose()
        await eng_b.dispose()


@pytest.mark.skipif(not MYSQL_TEST_DSN, reason='MYSQL_TEST_DSN not set')
@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_mysql_transaction_restores_lock_wait_timeout_on_pooled_connection() -> (
    None
):
    """MySQL transactions must restore innodb_lock_wait_timeout before returning connections to the pool."""
    from sqlalchemy import text

    assert MYSQL_TEST_DSN is not None
    engine = create_async_engine(MYSQL_TEST_DSN, pool_size=1, max_overflow=0)
    queue: DatabaseWorkQueue | None = None
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
            await conn.run_sync(Base.metadata.create_all)

        async with engine.connect() as conn:
            before = int(
                (
                    await conn.execute(
                        text('SELECT @@SESSION.innodb_lock_wait_timeout')
                    )
                ).scalar_one()
            )

        queue = DatabaseWorkQueue(
            engine,
            replica_name='mysql-pool',
            create_table=False,
            heartbeat_interval=0.5,
            liveness_timeout=_LIVENESS_TIMEOUT,
        )
        queue.register(RecordingWorker())
        await queue.start()

        # Inside _transaction(), timeout is lowered to ceil(2 * 0.5) = 1s.
        async with queue._transaction() as session:  # noqa: SLF001
            during = int(
                (
                    await session.execute(
                        text('SELECT @@SESSION.innodb_lock_wait_timeout')
                    )
                ).scalar_one()
            )
        assert during == 1

        # Failing transaction must also restore the timeout before returning to pool.
        with pytest.raises(RuntimeError, match='boom'):
            async with queue._transaction() as session:  # noqa: SLF001
                inside_err = int(
                    (
                        await session.execute(
                            text('SELECT @@SESSION.innodb_lock_wait_timeout')
                        )
                    ).scalar_one()
                )
                assert inside_err == 1
                raise RuntimeError('boom')

        await queue.aclose()
        queue = None

        async with engine.connect() as conn:
            after = int(
                (
                    await conn.execute(
                        text('SELECT @@SESSION.innodb_lock_wait_timeout')
                    )
                ).scalar_one()
            )
        assert after == before

        # A custom per-connection timeout is also preserved, not reset to server default.
        custom = 17 if before != 17 else 23
        async with engine.connect() as conn:
            await conn.execute(
                text(f'SET SESSION innodb_lock_wait_timeout = {custom}')
            )
            await conn.rollback()

        queue = DatabaseWorkQueue(
            engine,
            replica_name='mysql-pool-custom',
            create_table=False,
            heartbeat_interval=0.5,
            liveness_timeout=_LIVENESS_TIMEOUT,
        )
        async with queue._transaction() as session:  # noqa: SLF001
            during_custom = int(
                (
                    await session.execute(
                        text('SELECT @@SESSION.innodb_lock_wait_timeout')
                    )
                ).scalar_one()
            )
        assert during_custom == 1

        async with engine.connect() as conn:
            after_custom = int(
                (
                    await conn.execute(
                        text('SELECT @@SESSION.innodb_lock_wait_timeout')
                    )
                ).scalar_one()
            )
            await conn.execute(
                text(f'SET SESSION innodb_lock_wait_timeout = {before}')
            )
            await conn.rollback()
        assert after_custom == custom
    finally:
        if queue is not None:
            with contextlib.suppress(Exception):
                await queue.aclose()
        with contextlib.suppress(Exception):
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.drop_all)
        await engine.dispose()


@pytest.mark.asyncio
async def test_mysql_transaction_timeout_save_restore_and_invalidation() -> (
    None
):
    """MySQL transaction wrapper restores session timeout and invalidates connection if restore fails."""

    class _ScalarResult:
        def __init__(self, value: int) -> None:
            self._value = value

        def scalar_one(self) -> int:
            return self._value

    class _FakeConn:
        def __init__(
            self,
            *,
            initial_timeout: int = 50,
            fail_restore: BaseException | None = None,
        ) -> None:
            self.timeout = initial_timeout
            self.fail_restore = fail_restore
            self.invalidated = False
            self.closed = False
            self._in_tx = False
            self.statements: list[str] = []

        def in_transaction(self) -> bool:
            return self._in_tx

        async def execute(self, stmt: Any) -> _ScalarResult:
            sql = str(stmt)
            self.statements.append(sql)
            self._in_tx = True
            if sql.startswith('SELECT @@SESSION.innodb_lock_wait_timeout'):
                return _ScalarResult(self.timeout)
            if sql.startswith('SET SESSION innodb_lock_wait_timeout = '):
                target = int(sql.rsplit('=', 1)[1].strip())
                if self.fail_restore is not None and target != 1:
                    raise self.fail_restore
                self.timeout = target
                return _ScalarResult(target)
            raise AssertionError(f'Unexpected SQL: {sql}')

        async def rollback(self) -> None:
            self._in_tx = False

        async def invalidate(self) -> None:
            self.invalidated = True

    class _FakeSession:
        def __init__(self, conn: _FakeConn) -> None:
            self._conn = conn

        async def __aenter__(self) -> '_FakeSession':
            return self

        async def __aexit__(self, *args: object) -> None:
            pass

        @contextlib.asynccontextmanager
        async def begin(self) -> AsyncGenerator[None, None]:
            self._conn._in_tx = True  # noqa: SLF001
            try:
                yield
            finally:
                self._conn._in_tx = False  # noqa: SLF001

        async def execute(self, stmt: Any) -> _ScalarResult:
            return await self._conn.execute(stmt)

    class _FakeEngine:
        def __init__(self, conn: _FakeConn) -> None:
            self.dialect = type('_Dialect', (), {'name': 'mysql'})()
            self._conn = conn

        @contextlib.asynccontextmanager
        async def connect(self) -> AsyncGenerator[_FakeConn, None]:
            yield self._conn

    def _make_queue(conn: _FakeConn) -> DatabaseWorkQueue:
        engine = _FakeEngine(conn)
        queue = DatabaseWorkQueue(
            engine,  # type: ignore[arg-type]
            replica_name='fake-mysql',
            create_table=False,
            heartbeat_interval=0.5,
            liveness_timeout=_LIVENESS_TIMEOUT,
        )
        queue._sessions = lambda *, bind: _FakeSession(bind)  # type: ignore[assignment]  # noqa: SLF001
        return queue

    # 1. Normal transaction lowers timeout to 1 and restores to 50.
    conn_ok = _FakeConn(initial_timeout=50)
    queue_ok = _make_queue(conn_ok)
    async with queue_ok._transaction():  # noqa: SLF001
        assert conn_ok.timeout == 1
    assert conn_ok.timeout == 50
    assert not conn_ok.invalidated
    assert not conn_ok.in_transaction()

    # 2. Failed body rolls back and still restores timeout.
    conn_err = _FakeConn(initial_timeout=30)
    queue_err = _make_queue(conn_err)
    with pytest.raises(RuntimeError, match='body failed'):
        async with queue_err._transaction():  # noqa: SLF001
            assert conn_err.timeout == 1
            raise RuntimeError('body failed')
    assert conn_err.timeout == 30
    assert not conn_err.invalidated

    # 3. Restore failure invalidates the connection so a lowered timeout never returns to the pool.
    conn_fail = _FakeConn(
        initial_timeout=50, fail_restore=RuntimeError('lost connection')
    )
    queue_fail = _make_queue(conn_fail)
    async with queue_fail._transaction():  # noqa: SLF001
        assert conn_fail.timeout == 1
    assert conn_fail.invalidated

    # 4. Cancellation during restore invalidates the connection and propagates CancelledError.
    conn_cancel = _FakeConn(
        initial_timeout=50, fail_restore=asyncio.CancelledError()
    )
    queue_cancel = _make_queue(conn_cancel)
    with pytest.raises(asyncio.CancelledError):
        async with queue_cancel._transaction():  # noqa: SLF001
            assert conn_cancel.timeout == 1
    assert conn_cancel.invalidated


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_clean_up_batches_stale_item_deletes(tmp_path: Path) -> None:
    """clean_up() deletes large stale work-item backlogs in bounded batches."""
    from a2a.server.cluster._wq._claims import _CLEANUP_DELETE_BATCH_SIZE
    from sqlalchemy import text

    total_stale = 33_001
    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "batch.db"}')
    delete_param_counts: list[int] = []

    @event.listens_for(engine.sync_engine, 'before_cursor_execute')
    def _record_deletes(
        conn: Any,
        cursor: Any,
        statement: str,
        parameters: Any,
        context: Any,
        executemany: bool,
    ) -> None:
        del conn, cursor, context, executemany
        if statement.lstrip().upper().startswith('DELETE FROM A2A_WORK_ITEMS'):
            delete_param_counts.append(len(parameters))

    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(
                text(
                    'WITH RECURSIVE cnt(x) AS ('
                    '  SELECT 1 UNION ALL SELECT x + 1 FROM cnt WHERE x < :n'
                    ') '
                    'INSERT INTO a2a_work_items '
                    '(task_id, kind, streaming, request, context, submitter, state) '
                    "SELECT 't-' || x, 'send', 0, X'00', '{}', 'dead-sub', 'expired' "
                    'FROM cnt'
                ),
                {'n': total_stale},
            )
            await conn.execute(
                text(
                    'INSERT INTO a2a_work_items '
                    '(task_id, kind, streaming, request, context, submitter, state) '
                    "VALUES ('t-live', 'send', 0, X'00', '{}', 'dead-sub', 'accepted')"
                )
            )

        queue = DatabaseWorkQueue(engine, replica_name='a', create_table=False)
        await queue._claim_mgr.clean_up()  # noqa: SLF001

        expected_batches = (
            total_stale + _CLEANUP_DELETE_BATCH_SIZE - 1
        ) // _CLEANUP_DELETE_BATCH_SIZE
        assert len(delete_param_counts) == expected_batches
        # Each batch binds at most _CLEANUP_DELETE_BATCH_SIZE IDs plus the state filter.
        assert max(delete_param_counts) <= _CLEANUP_DELETE_BATCH_SIZE + 1

        async with engine.connect() as conn:
            remaining = (
                await conn.execute(
                    select(WorkItemModel.task_id, WorkItemModel.state)
                )
            ).all()
        assert remaining == [('t-live', 'accepted')]
    finally:
        await engine.dispose()


class _ForwardedOutcomeWorker(RecordingWorker):
    """Holds local claims; leaves the outcome of forwarded items to the test."""

    def __init__(self) -> None:
        super().__init__()
        self.forwarded: asyncio.Future[Outcome] | None = None
        self.got_forwarded = asyncio.Event()

    async def handle(self, item, claim):  # noqa: ANN001, ANN201
        if not item.forwarded:
            return await super().handle(item, claim)
        self.forwarded = asyncio.get_running_loop().create_future()
        self.got_forwarded.set()
        return Admission(outcome=self.forwarded)


async def _owner_queue(dsn: str, worker: RecordingWorker) -> DatabaseWorkQueue:
    queue = DatabaseWorkQueue(
        _create_engine(dsn),
        replica_name='replica-a',
        poll_interval=0.02,
        heartbeat_interval=0.1,
        liveness_timeout=_LIVENESS_TIMEOUT,
        create_table=False,
    )
    queue.register(worker)
    await queue.start()
    return queue


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_forwarded_item_whose_outcome_is_cancelled_fails_the_submitter(
    dsn: str,
) -> None:
    worker = _ForwardedOutcomeWorker()
    a = await _owner_queue(dsn, worker)
    b, _ = await _queue(dsn, 'replica-b')
    try:
        await a.submit(_item('t1'))
        admission = await b.submit(_item('t1'))
        assert admission.outcome is not None
        await asyncio.wait_for(worker.got_forwarded.wait(), 5)
        assert worker.forwarded is not None
        worker.forwarded.cancel()

        with pytest.raises(InternalError):
            await asyncio.wait_for(admission.outcome, 5)
    finally:
        await _stop_queue(b)
        await _stop_queue(a)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_forwarded_item_whose_answer_cannot_be_stored_fails_the_submitter(
    dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    a, _ = await _queue(dsn, 'replica-a')
    b, _ = await _queue(dsn, 'replica-b')
    try:
        await a.submit(_item('t1'))
        orig_transaction = a._transaction  # noqa: SLF001
        rejected = 0

        @contextlib.asynccontextmanager
        async def _rejecting_answers() -> AsyncGenerator[Any, None]:
            async with orig_transaction() as session:
                execute = session.execute

                async def _execute(stmt, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
                    nonlocal rejected
                    sql = str(stmt)
                    if sql.startswith('UPDATE a2a_work_items') and (
                        'result=' in sql
                    ):
                        rejected += 1
                        raise IntegrityError(sql, {}, Exception('rejected'))
                    return await execute(stmt, *args, **kwargs)

                session.execute = _execute
                yield session

        monkeypatch.setattr(a, '_transaction', _rejecting_answers)
        admission = await b.submit(_item('t1'))
        assert admission.outcome is not None

        with pytest.raises(InternalError):
            await asyncio.wait_for(admission.outcome, 5)
        # The answer and its fallback were both rejected.
        assert rejected == 2
    finally:
        await _stop_queue(b)
        await _stop_queue(a)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_watch_others_retries_contention_and_checks_every_peer(
    dsn: str,
) -> None:
    watcher, _ = await _queue(dsn, 'watcher')
    try:
        await _stop_watching(watcher)
        async with watcher._sessions.begin() as session:  # noqa: SLF001
            for peer in ('peer-1', 'peer-2'):
                await session.execute(
                    ReplicaModel.__table__.insert().values(
                        replica_id=peer, beat=0, dead=False
                    )
                )
        membership = watcher._membership  # noqa: SLF001
        await membership.watch_others()
        # Both peers' counters stopped long ago.
        for peer in ('peer-1', 'peer-2'):
            beat, _ = membership._seen_beats[peer]  # noqa: SLF001
            membership._seen_beats[peer] = (beat, watcher._now() - 60)  # noqa: SLF001

        declare_dead = membership.declare_dead
        attempts: dict[str, int] = {'peer-1': 0, 'peer-2': 0}

        async def _contended(replica_id: str, beat: int) -> None:
            attempts[replica_id] += 1
            # peer-1 stays locked; peer-2 is locked only on the first try.
            if replica_id == 'peer-1' or attempts[replica_id] == 1:
                raise OperationalError(
                    'UPDATE', {}, Exception('database is locked')
                )
            await declare_dead(replica_id, beat)

        membership.declare_dead = _contended  # type: ignore[method-assign]
        await membership.watch_others()

        async with watcher._sessions() as session:  # noqa: SLF001
            dead = dict(
                (
                    await session.execute(
                        select(ReplicaModel.replica_id, ReplicaModel.dead)
                    )
                ).all()
            )
        assert dead['peer-1'] is False
        assert dead['peer-2'] is True
        assert attempts['peer-1'] > 1
        assert attempts['peer-2'] == 2
    finally:
        await _stop_queue(watcher)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_start_after_start_and_aclose_raises_closed_error(
    dsn: str,
) -> None:
    """start() after aclose() raises RuntimeError even if start() already ran."""
    q_unstarted = DatabaseWorkQueue(
        _create_engine(dsn),
        replica_name='u',
        create_table=False,
        poll_interval=0.02,
        heartbeat_interval=0.1,
        liveness_timeout=_LIVENESS_TIMEOUT,
    )
    q_started = DatabaseWorkQueue(
        _create_engine(dsn),
        replica_name='s',
        create_table=False,
        poll_interval=0.02,
        heartbeat_interval=0.1,
        liveness_timeout=_LIVENESS_TIMEOUT,
    )
    q_concurrent = DatabaseWorkQueue(
        _create_engine(dsn),
        replica_name='c',
        create_table=False,
        poll_interval=0.02,
        heartbeat_interval=0.1,
        liveness_timeout=_LIVENESS_TIMEOUT,
    )
    try:
        await q_unstarted.aclose()
        with pytest.raises(RuntimeError, match='DatabaseWorkQueue is closed'):
            await q_unstarted.start()

        await q_started.start()
        await q_started.aclose()
        with pytest.raises(RuntimeError, match='DatabaseWorkQueue is closed'):
            await q_started.start()

        # Concurrent start() waiting behind aclose() on _start_lock must also
        # see the closed state inside _start_impl() instead of returning.
        in_join = asyncio.Event()
        release_join = asyncio.Event()
        orig_join = q_concurrent._membership.join  # noqa: SLF001

        async def _gated_join() -> None:
            in_join.set()
            await release_join.wait()
            await orig_join()

        q_concurrent._membership.join = _gated_join  # type: ignore[method-assign]  # noqa: SLF001
        start_first = asyncio.create_task(q_concurrent.start())
        await asyncio.wait_for(in_join.wait(), timeout=5.0)

        start_lock = q_concurrent._start_lock  # noqa: SLF001
        assert start_lock is not None
        orig_acquire = start_lock.acquire
        waiter_events = [asyncio.Event(), asyncio.Event()]
        waiter_index = 0

        async def _tracking_acquire() -> bool:
            nonlocal waiter_index
            idx = waiter_index
            waiter_index += 1
            if idx < len(waiter_events):
                waiter_events[idx].set()
            return await orig_acquire()

        start_lock.acquire = _tracking_acquire  # type: ignore[method-assign]
        try:
            close_task = asyncio.create_task(q_concurrent.aclose())
            await asyncio.wait_for(waiter_events[0].wait(), timeout=5.0)
            start_second = asyncio.create_task(q_concurrent.start())
            await asyncio.wait_for(waiter_events[1].wait(), timeout=5.0)
            release_join.set()
            await asyncio.wait_for(start_first, timeout=5.0)
            await asyncio.wait_for(close_task, timeout=5.0)
            with pytest.raises(
                RuntimeError, match='DatabaseWorkQueue is closed'
            ):
                await asyncio.wait_for(start_second, timeout=5.0)
        finally:
            release_join.set()
            start_lock.acquire = orig_acquire  # type: ignore[method-assign]
    finally:
        await _stop_queue(q_unstarted)
        await _stop_queue(q_started)
        await _stop_queue(q_concurrent)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_submit_after_start_and_aclose_raises_closed_error(
    dsn: str,
) -> None:
    """submit() on a closed queue raises RuntimeError, not a rejoining error."""
    q_unstarted = DatabaseWorkQueue(
        _create_engine(dsn),
        replica_name='su',
        create_table=False,
        poll_interval=0.02,
        heartbeat_interval=0.1,
        liveness_timeout=_LIVENESS_TIMEOUT,
    )
    q_unstarted.register(RecordingWorker())
    q_started = DatabaseWorkQueue(
        _create_engine(dsn),
        replica_name='ss',
        create_table=False,
        poll_interval=0.02,
        heartbeat_interval=0.1,
        liveness_timeout=_LIVENESS_TIMEOUT,
    )
    q_started.register(RecordingWorker())
    try:
        await q_unstarted.aclose()
        with pytest.raises(RuntimeError, match='DatabaseWorkQueue is closed'):
            await q_unstarted.submit(_item('t-closed-unstarted'))

        await q_started.start()
        await q_started.aclose()
        with pytest.raises(RuntimeError, match='DatabaseWorkQueue is closed'):
            await q_started.submit(_item('t-closed-started'))
    finally:
        await _stop_queue(q_unstarted)
        await _stop_queue(q_started)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_acquire_claim_rejects_takeover_when_fenced_during_db_roundtrip(
    dsn: str,
) -> None:
    """A replica fenced during _take_over must not install a claim or recover it."""
    q, worker = await _queue(dsn, 'rep-b')
    try:
        for task in q._loops:  # noqa: SLF001
            task.cancel()
        await asyncio.gather(*q._loops, return_exceptions=True)  # noqa: SLF001
        q._loops.clear()  # noqa: SLF001

        async with q._sessions.begin() as session:  # noqa: SLF001
            await session.execute(
                ReplicaModel.__table__.insert().values(
                    replica_id='dead-peer-1', beat=1, dead=True
                )
            )
            await session.execute(
                TaskClaimModel.__table__.insert().values(
                    task_id='t-orphan',
                    replica_id='dead-peer-1',
                    epoch=42,
                    context={
                        'tenant': '',
                        'extensions': [],
                        'user': '',
                        'authenticated': False,
                    },
                    turn_running=True,
                )
            )

        orig_take_over = q._claim_mgr._take_over  # noqa: SLF001
        take_over_done = asyncio.Event()
        fence_done = asyncio.Event()
        taken: list[Any] = []

        async def _gated_take_over(task_id: str) -> Any:
            claim = await orig_take_over(task_id)
            if task_id == 't-orphan':
                taken.append(claim)
                take_over_done.set()
                await fence_done.wait()
            return claim

        q._claim_mgr._take_over = _gated_take_over  # type: ignore[method-assign]  # noqa: SLF001
        claim_task = asyncio.create_task(
            q._claim_mgr.claim('t-orphan', None)  # noqa: SLF001
        )
        try:
            await asyncio.wait_for(take_over_done.wait(), timeout=5.0)
            q._membership._lease_until = 0.0  # noqa: SLF001
            await q._fence_expired_lease()  # noqa: SLF001
            fence_done.set()

            with pytest.raises(InternalError, match='rejoining'):
                await asyncio.wait_for(claim_task, timeout=5.0)
        finally:
            fence_done.set()
            if not claim_task.done():
                claim_task.cancel()
                with contextlib.suppress(BaseException):
                    await claim_task

        assert q._membership.fenced  # noqa: SLF001
        assert not q._membership.lease_valid()  # noqa: SLF001
        assert 't-orphan' not in q._claim_mgr.claims  # noqa: SLF001
        assert worker.recovered == []
        assert len(taken) == 1
        assert not taken[0].active
    finally:
        await _stop_queue(q)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_acquire_claim_rejects_claim_when_replica_rejoined_during_db_roundtrip(
    dsn: str,
) -> None:
    """A claim taken under a previous replica_id is rejected after a rejoin."""
    q, _ = await _queue(dsn, 'rep-rejoin')
    try:
        for task in q._loops:  # noqa: SLF001
            task.cancel()
        await asyncio.gather(*q._loops, return_exceptions=True)  # noqa: SLF001
        q._loops.clear()  # noqa: SLF001

        initial_id = q.replica_id
        orig_insert_claim = q._claim_mgr._insert_claim  # noqa: SLF001
        insert_done = asyncio.Event()
        rejoin_done = asyncio.Event()
        inserted: list[Any] = []

        async def _gated_insert_claim(
            task_id: str, context: dict[str, Any]
        ) -> Any:
            claim = await orig_insert_claim(task_id, context)
            if task_id == 't-rejoin':
                inserted.append(claim)
                insert_done.set()
                await rejoin_done.wait()
            return claim

        q._claim_mgr._insert_claim = _gated_insert_claim  # type: ignore[method-assign]  # noqa: SLF001
        claim_task = asyncio.create_task(
            q._claim_mgr.claim('t-rejoin', {})  # noqa: SLF001
        )
        try:
            await asyncio.wait_for(insert_done.wait(), timeout=5.0)
            q._membership.mark_fenced()  # noqa: SLF001
            await q._membership.heartbeat(q._claim_mgr.lose_all)  # noqa: SLF001
            assert q.replica_id != initial_id
            assert q._membership.lease_valid()  # noqa: SLF001
            rejoin_done.set()

            with pytest.raises(InternalError, match='rejoining'):
                await asyncio.wait_for(claim_task, timeout=5.0)
        finally:
            rejoin_done.set()
            if not claim_task.done():
                claim_task.cancel()
                with contextlib.suppress(BaseException):
                    await claim_task

        assert 't-rejoin' not in q._claim_mgr.claims  # noqa: SLF001
        assert len(inserted) == 1
        assert not inserted[0].active
    finally:
        await _stop_queue(q)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_join_retries_transient_contention_and_integrity_collisions(
    dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MembershipManager.join() retries transient contention and ID collisions."""
    q = DatabaseWorkQueue(
        _create_engine(dsn),
        replica_name='rep-join',
        create_table=False,
        poll_interval=0.02,
        heartbeat_interval=0.1,
        liveness_timeout=_LIVENESS_TIMEOUT,
    )
    orig_tx = q._transaction  # noqa: SLF001
    seen_ids: list[str] = []

    @contextlib.asynccontextmanager
    async def _flaky_tx() -> AsyncGenerator[Any, None]:
        async with orig_tx() as session:
            execute = session.execute

            async def _execute(stmt, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
                sql = str(stmt)
                if sql.startswith('INSERT INTO a2a_replicas'):
                    seen_ids.append(stmt.compile().params['replica_id'])
                    if len(seen_ids) == 1:
                        raise OperationalError(
                            sql, {}, Exception('database is locked')
                        )
                    if len(seen_ids) == 2:
                        raise IntegrityError(
                            sql, {}, Exception('duplicate replica_id')
                        )
                return await execute(stmt, *args, **kwargs)

            session.execute = _execute
            yield session

    monkeypatch.setattr(q, '_transaction', _flaky_tx)
    try:
        await q._membership.join()  # noqa: SLF001
        assert len(seen_ids) == 3
        # Retry after transient contention keeps the same candidate ID.
        assert seen_ids[1] == seen_ids[0]
        # IntegrityError generates a fresh candidate ID.
        assert seen_ids[2] != seen_ids[1]
        assert q.replica_id == seen_ids[2]
        assert q.replica_id.startswith('rep-join-')
    finally:
        monkeypatch.setattr(q, '_transaction', orig_tx)
        await _stop_queue(q)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_start_retries_real_sqlite_write_lock_contention(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """start() survives a real SQLite write lock during join()."""
    db_path = tmp_path / 'join_lock_contention.db'
    eng = _sqlite_engine_with_timeout(db_path, busy_timeout_ms=0)
    eng_peer = _sqlite_engine_with_timeout(db_path, busy_timeout_ms=0)
    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    peer_locked = asyncio.Event()
    release_peer = asyncio.Event()
    peer_released = asyncio.Event()

    async def _hold_write_lock() -> None:
        try:
            async with eng_peer.begin() as conn:
                await conn.execute(
                    ReplicaModel.__table__.insert().values(
                        replica_id='peer-blocker', beat=0, dead=False
                    )
                )
                peer_locked.set()
                await release_peer.wait()
        finally:
            peer_released.set()

    q = DatabaseWorkQueue(
        eng,
        replica_name='rep-real',
        create_table=False,
        poll_interval=0.02,
        heartbeat_interval=0.1,
        liveness_timeout=_LIVENESS_TIMEOUT,
    )
    orig_tx = q._transaction  # noqa: SLF001
    contention_errors = 0

    @contextlib.asynccontextmanager
    async def _release_on_join_lock() -> AsyncGenerator[Any, None]:
        async with orig_tx() as session:
            execute = session.execute

            async def _execute(stmt, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
                nonlocal contention_errors
                is_join_insert = str(stmt).startswith(
                    'INSERT INTO a2a_replicas'
                )
                try:
                    return await execute(stmt, *args, **kwargs)
                except OperationalError:
                    if is_join_insert:
                        contention_errors += 1
                        release_peer.set()
                        await asyncio.wait_for(
                            peer_released.wait(), timeout=5.0
                        )
                    raise

            session.execute = _execute
            yield session

    monkeypatch.setattr(q, '_transaction', _release_on_join_lock)
    peer_task = asyncio.create_task(_hold_write_lock())
    try:
        await asyncio.wait_for(peer_locked.wait(), timeout=5.0)
        await asyncio.wait_for(q.start(), timeout=5.0)
        assert contention_errors == 1
        assert q.replica_id.startswith('rep-real-')
    finally:
        release_peer.set()
        if not peer_task.done():
            await asyncio.wait_for(peer_task, timeout=5.0)
        monkeypatch.setattr(q, '_transaction', orig_tx)
        await q.aclose()
        await eng.dispose()
        await eng_peer.dispose()


class _TurnStartWorker(RecordingWorker):
    """Holds local claims; the test starts the turn of a forwarded item."""

    def __init__(self) -> None:
        super().__init__()
        self.outcome: asyncio.Future[Outcome] | None = None
        self.turn_start: asyncio.Future[TaskVersion] | None = None
        self.got_forwarded = asyncio.Event()

    async def handle(self, item, claim):  # noqa: ANN001, ANN201
        if not item.forwarded:
            return await super().handle(item, claim)
        loop = asyncio.get_running_loop()
        self.outcome = loop.create_future()
        self.turn_start = loop.create_future()
        self.got_forwarded.set()
        return Admission(outcome=self.outcome, turn_start=self.turn_start)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize('live', [False, True], ids=['streaming', 'live'])
async def test_shutdown_flushes_only_a_live_turn_start_being_written(
    dsn: str, live: bool
) -> None:
    worker = _TurnStartWorker()
    a = await _owner_queue(dsn, worker)
    b, _ = await _queue(dsn, 'replica-b')
    writing = asyncio.Event()
    write_gate = asyncio.Event()
    retry = a._retry  # noqa: SLF001

    async def gated_retry(operation):  # noqa: ANN001, ANN202
        if '_report_turn_start' in getattr(operation, '__qualname__', ''):
            writing.set()
            await write_gate.wait()
        return await retry(operation)

    a._retry = gated_retry  # type: ignore[method-assign]  # noqa: SLF001
    try:
        await a.submit(_item('t1'))
        await b.submit(
            WorkItem(
                task_id='t1',
                request=_send('next'),
                call_context=_ctx(),
                streaming=not live,
                live=live,
            )
        )
        await asyncio.wait_for(worker.got_forwarded.wait(), 5)
        assert worker.turn_start is not None
        assert worker.outcome is not None

        # The forwarded turn waits behind a running one: nothing to flush.
        assert not a._mailbox._turn_start_tasks  # noqa: SLF001

        worker.turn_start.set_result(TaskVersion(1))
        await asyncio.wait_for(writing.wait(), 5)
        tracked = len(a._mailbox._turn_start_tasks)  # noqa: SLF001
        write_gate.set()
        worker.outcome.set_result(Outcome())

        assert tracked == (1 if live else 0)
    finally:
        write_gate.set()
        await _stop_queue(b)
        await _stop_queue(a)
