import asyncio
import contextlib
import os

from collections.abc import AsyncGenerator, Callable

import pytest
import pytest_asyncio

from _pytest.mark.structures import ParameterSet


pytest.importorskip('sqlalchemy', reason='Database tests require SQLAlchemy')

from a2a.auth.user import User
from a2a.helpers.proto_helpers import new_task_from_user_message
from a2a.server.agent_execution.agent_executor import AgentExecutor
from a2a.server.agent_execution.context import RequestContext
from a2a.server.cluster import DatabaseWorkQueue
from a2a.server.cluster.database_event_stream import DatabaseTaskEventStream
from a2a.server.cluster.database_task_store import VersionedDatabaseTaskStore
from a2a.server.context import ServerCallContext
from a2a.server.events import EventQueue
from a2a.server.models import Base
from a2a.server.request_handlers.default_request_handler_v2 import (
    DefaultRequestHandlerV2,
)
from a2a.server.tasks.task_updater import TaskUpdater
from a2a.types.a2a_pb2 import (
    AgentCapabilities,
    AgentCard,
    CancelTaskRequest,
    GetTaskRequest,
    Message,
    Part,
    Role,
    SendMessageRequest,
    StreamRequest,
    StreamResponse,
    SubscribeToTaskRequest,
    TaskMessageUpdateEvent,
    TaskState,
)
from a2a.utils.errors import (
    A2AError,
    TaskNotCancelableError,
    TaskNotFoundError,
    UnsupportedOperationError,
)
from a2a.utils.proto_utils import to_stream_response
from sqlalchemy.ext.asyncio import create_async_engine


# --- DSN parametrization -----------------------------------------------------

POSTGRES_TEST_DSN = os.environ.get('POSTGRES_TEST_DSN')
MYSQL_TEST_DSN = os.environ.get('MYSQL_TEST_DSN')


DB_CONFIGS: list[ParameterSet | tuple[str | None, str]] = []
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


# --- Helpers and test agents definitions ------------------------------------


class SampleUser(User):
    """Minimal authenticated user for tests."""

    def __init__(self, user_name: str = 'test_user') -> None:
        self._user_name = user_name

    @property
    def is_authenticated(self) -> bool:
        return True

    @property
    def user_name(self) -> str:
        return self._user_name


def make_context(user: str = 'test_user') -> ServerCallContext:
    return ServerCallContext(user=SampleUser(user))


def streaming_agent_card() -> AgentCard:
    return AgentCard(capabilities=AgentCapabilities(streaming=True))


def build_send_request(
    text: str,
    task_id: str = '',
    context_id: str = '',
    message_id: str = 'm',
) -> SendMessageRequest:
    msg = Message(
        role=Role.ROLE_USER, message_id=message_id, parts=[Part(text=text)]
    )
    if task_id:
        msg.task_id = task_id
    if context_id:
        msg.context_id = context_id
    return SendMessageRequest(message=msg)


async def wait_for_state(
    store: VersionedDatabaseTaskStore,
    task_id: str,
    state: TaskState,
    context: ServerCallContext,
    *,
    tries: int = 200,
    delay: float = 0.02,
) -> None:
    for _ in range(tries):
        stored = await store.get(task_id, context)
        if stored is not None and stored.task.status.state == state:
            return
        await asyncio.sleep(delay)
    raise AssertionError(f'Task {task_id} did not reach {state} in time')


class CompletingAgent(AgentExecutor):
    """Creates the task if needed, goes WORKING, then completes."""

    async def execute(self, context, event_queue) -> None:  # noqa: ANN001
        if context.current_task is None:
            await event_queue.enqueue_event(
                new_task_from_user_message(context.message)
            )
        updater = TaskUpdater(
            event_queue,
            str(context.task_id or ''),
            str(context.context_id or ''),
        )
        await updater.start_work()
        await updater.complete()

    async def cancel(self, context, event_queue) -> None:  # noqa: ANN001
        pass


class ControlledAgent(AgentExecutor):
    """Goes WORKING, then completes only when released."""

    def __init__(self) -> None:
        self.working = asyncio.Event()
        self.release = asyncio.Event()

    async def execute(self, context, event_queue) -> None:  # noqa: ANN001
        if context.current_task is None:
            await event_queue.enqueue_event(
                new_task_from_user_message(context.message)
            )
        updater = TaskUpdater(
            event_queue,
            str(context.task_id or ''),
            str(context.context_id or ''),
        )
        await updater.start_work()
        self.working.set()
        await self.release.wait()
        await updater.add_artifact([Part(text='result')])
        await updater.complete()

    async def cancel(self, context, event_queue) -> None:  # noqa: ANN001
        pass


class LongRunningAgent(AgentExecutor):
    """Goes WORKING then saves periodically until aborted by a CAS conflict."""

    def __init__(self) -> None:
        self.working = asyncio.Event()
        self.aborted = asyncio.Event()

    async def execute(self, context, event_queue) -> None:  # noqa: ANN001
        if context.current_task is None:
            await event_queue.enqueue_event(
                new_task_from_user_message(context.message)
            )
        updater = TaskUpdater(
            event_queue,
            str(context.task_id or ''),
            str(context.context_id or ''),
        )
        await updater.start_work()
        self.working.set()
        try:
            for _ in range(200):
                await asyncio.sleep(0.05)
                await updater.update_status(
                    TaskState.TASK_STATE_WORKING,
                    message=updater.new_agent_message([Part(text='tick')]),
                )
        except asyncio.CancelledError:
            self.aborted.set()
            raise

    async def cancel(self, context, event_queue) -> None:  # noqa: ANN001
        pass


class InputRequiredThenCompleteAgent(AgentExecutor):
    """Asks for input on the first two turns, then completes.

    Turn is derived purely from durable task history, so it behaves correctly
    regardless of which replica runs each turn. A follow-up is saved before
    its turn runs, so the history already holds the current message.
    """

    async def execute(self, context, event_queue) -> None:  # noqa: ANN001
        task = context.current_task
        if task is None:
            await event_queue.enqueue_event(
                new_task_from_user_message(context.message)
            )
        updater = TaskUpdater(
            event_queue,
            str(context.task_id or ''),
            str(context.context_id or ''),
        )
        user_msgs = 0
        if task is not None:
            user_msgs = sum(1 for m in task.history if m.role == Role.ROLE_USER)

        if task is None or user_msgs <= 2:
            await updater.requires_input(
                message=updater.new_agent_message([Part(text='need input')])
            )
        else:
            await updater.complete()

    async def cancel(self, context, event_queue) -> None:  # noqa: ANN001
        pass


# --- simulate multi-replica deployment with 2 DefaultRequestHandlerV2 instances over shared DB


class _LiveInputExecutor(AgentExecutor):
    """Wraps an executor to declare `supports_live_input = True`."""

    def __init__(self, inner: AgentExecutor) -> None:
        self._inner = inner

    @property
    def supports_live_input(self) -> bool:
        return True

    async def execute(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        await self._inner.execute(context, event_queue)

    async def cancel(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        await self._inner.cancel(context, event_queue)


class Cluster:
    """A pair of replicas over one shared database."""

    def __init__(
        self,
        dsn: str,
        agent_a: AgentExecutor,
        agent_b: AgentExecutor,
        *,
        use_work_queue: bool = True,
        live_input: bool = False,
    ) -> None:
        self._dsn = dsn
        self._use_work_queue = use_work_queue
        self._live_input = live_input
        self._engines = []
        self._queues: list[DatabaseWorkQueue] = []
        self.replica_a = self._make_replica(agent_a)
        self.replica_b = self._make_replica(agent_b)

    def _make_replica(self, agent: AgentExecutor) -> DefaultRequestHandlerV2:
        engine = create_async_engine(self._dsn)
        self._engines.append(engine)
        store = VersionedDatabaseTaskStore(engine=engine, create_table=False)
        stream = DatabaseTaskEventStream(
            engine=engine, create_table=False, poll_interval_s=0.05
        )
        queue: DatabaseWorkQueue | None = None
        if self._use_work_queue:
            queue = DatabaseWorkQueue(
                engine, poll_interval=0.02, create_table=False
            )
            self._queues.append(queue)
        executor = _LiveInputExecutor(agent) if self._live_input else agent
        return DefaultRequestHandlerV2(
            agent_executor=executor,
            task_store=store,
            agent_card=streaming_agent_card(),
            event_stream=stream,
            work_queue=queue,
        )

    async def start(self) -> 'Cluster':
        for queue in self._queues:
            await queue.start()
        return self

    async def aclose(self) -> None:
        with contextlib.suppress(Exception):
            await self.replica_a.aclose()
        with contextlib.suppress(Exception):
            await self.replica_b.aclose()
        for engine in self._engines:
            await engine.dispose()


@pytest.fixture(
    params=[
        pytest.param(False, id='no_work_queue'),
        pytest.param(True, id='database_work_queue'),
    ]
)
def use_work_queue(request) -> bool:
    return bool(request.param)


@pytest_asyncio.fixture(params=DB_CONFIGS)
async def dsn(request) -> AsyncGenerator[str, None]:
    param, dialect = request.param
    if param is None:
        pytest.skip(f'DSN for {dialect} not set.')
    url = param

    engine = create_async_engine(url)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        yield url
    finally:
        with contextlib.suppress(Exception):
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.drop_all)
        await engine.dispose()


# --- Scenarios --------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_concurrent_followups_no_lost_update(
    dsn: str, use_work_queue: bool
) -> None:
    """Racing follow-up sends from both replicas never lose an accepted write.

    A replica that keeps losing the compare-and-swap rejects its follow-up
    with an A2AError instead of retrying forever; only a follow-up that
    returned successfully must be persisted.
    """
    cluster = Cluster(
        dsn,
        InputRequiredThenCompleteAgent(),
        InputRequiredThenCompleteAgent(),
        use_work_queue=use_work_queue,
    )
    await cluster.start()
    ctx = make_context()
    try:
        r1 = await cluster.replica_a.on_message_send(
            build_send_request('q1', message_id='m1'), ctx
        )
        assert r1.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
        task_id = r1.id
        context_id = r1.context_id

        # Two concurrent follow-ups for the same task, one per replica.
        results = await asyncio.gather(
            cluster.replica_a.on_message_send(
                build_send_request(
                    'a', task_id=task_id, context_id=context_id, message_id='ma'
                ),
                ctx,
            ),
            cluster.replica_b.on_message_send(
                build_send_request(
                    'b', task_id=task_id, context_id=context_id, message_id='mb'
                ),
                ctx,
            ),
            return_exceptions=True,
        )
        # Conflicts are handled internally; only an A2AError may surface.
        for r in results:
            if isinstance(r, BaseException):
                assert isinstance(r, A2AError), r

        # Durable task intact: q1 and every accepted follow-up survived.
        final = await cluster.replica_a.task_store.get(task_id, ctx)
        assert final is not None
        assert not final.version.is_missing
        user_turns = {
            m.message_id for m in final.task.history if m.role == Role.ROLE_USER
        }
        accepted = {
            message_id
            for message_id, r in zip(('ma', 'mb'), results, strict=True)
            if not isinstance(r, BaseException)
        }
        assert accepted, results
        assert {'m1', *accepted} <= user_turns, [
            m.message_id for m in final.task.history
        ]
    finally:
        await cluster.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_multiturn_input_required_across_replicas(
    dsn: str, use_work_queue: bool
) -> None:
    """turn 1 -> A, turn 2 -> B, turn 3 -> A; no stale-snapshot clobber."""
    cluster = Cluster(
        dsn,
        InputRequiredThenCompleteAgent(),
        InputRequiredThenCompleteAgent(),
        use_work_queue=use_work_queue,
    )
    await cluster.start()
    ctx = make_context()
    try:
        r1 = await cluster.replica_a.on_message_send(
            build_send_request('q1', message_id='m1'), ctx
        )
        assert r1.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
        task_id = r1.id
        context_id = r1.context_id

        r2 = await cluster.replica_b.on_message_send(
            build_send_request(
                'a1', task_id=task_id, context_id=context_id, message_id='m2'
            ),
            ctx,
        )
        assert r2.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
        stored = await cluster.replica_a.task_store.get(task_id, ctx)
        assert stored is not None
        assert (
            sum(1 for m in stored.task.history if m.role == Role.ROLE_USER) == 2
        )

        r3 = await cluster.replica_a.on_message_send(
            build_send_request(
                'a2', task_id=task_id, context_id=context_id, message_id='m3'
            ),
            ctx,
        )
        assert r3.status.state == TaskState.TASK_STATE_COMPLETED
    finally:
        await cluster.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_resubscribe_on_non_owning_replica_streams_events(
    dsn: str, use_work_queue: bool
) -> None:
    """Replica A runs the agent; replica B resubscribes and streams via the DB."""
    agent = ControlledAgent()
    cluster = Cluster(
        dsn, agent, ControlledAgent(), use_work_queue=use_work_queue
    )
    await cluster.start()
    ctx = make_context()
    try:
        # Task id comes from the first streamed event; the rest is consumed in
        # the background so the agent runs on and the stream is seen to end.
        stream = cluster.replica_a.on_message_send_stream(
            build_send_request('go', message_id='m1'), ctx
        )
        first = await asyncio.wait_for(anext(stream), timeout=10)
        task_id = first.id

        async def finish_a_stream() -> None:
            async for _ in stream:
                pass

        a_task = asyncio.create_task(finish_a_stream())
        await asyncio.wait_for(agent.working.wait(), timeout=10)
        await wait_for_state(
            cluster.replica_b.task_store,
            task_id,
            TaskState.TASK_STATE_WORKING,
            ctx,
        )

        states: list = []

        async def observe() -> None:
            async for ev in cluster.replica_b.on_subscribe_to_task(
                SubscribeToTaskRequest(id=task_id), ctx
            ):
                if getattr(ev, 'status', None):
                    states.append(ev.status.state)
                    if ev.status.state == TaskState.TASK_STATE_COMPLETED:
                        return

        observer = asyncio.create_task(observe())
        await asyncio.sleep(0.2)  # let B read snapshot + start tailing the log
        agent.release.set()

        await asyncio.wait_for(observer, timeout=30)
        await asyncio.wait_for(a_task, timeout=30)

        assert states[0] == TaskState.TASK_STATE_WORKING
        assert states[-1] == TaskState.TASK_STATE_COMPLETED
    finally:
        await cluster.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_resubscribe_terminal_task_rejected(
    dsn: str, use_work_queue: bool
) -> None:
    """Resubscribe to a finished task is rejected (no hang), from any replica."""
    agent = ControlledAgent()
    agent.release.set()  # completes immediately
    cluster = Cluster(
        dsn, agent, ControlledAgent(), use_work_queue=use_work_queue
    )
    await cluster.start()
    ctx = make_context()
    try:
        result = await cluster.replica_a.on_message_send(
            build_send_request('go', message_id='m1'), ctx
        )
        assert result.status.state == TaskState.TASK_STATE_COMPLETED

        # A terminal task is rejected by the non-owning replica, not hung.
        with pytest.raises(UnsupportedOperationError, match='terminal state'):
            async for _ in cluster.replica_b.on_subscribe_to_task(
                SubscribeToTaskRequest(id=result.id), ctx
            ):
                pass
    finally:
        await cluster.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_cancel_from_non_owning_replica_stops_remote_agent(
    dsn: str, use_work_queue: bool
) -> None:
    """Cancel on replica B stops the agent running on replica A."""
    agent = LongRunningAgent()
    cluster = Cluster(
        dsn, agent, LongRunningAgent(), use_work_queue=use_work_queue
    )
    await cluster.start()
    ctx = make_context()
    try:
        # Task id from the first streamed event; the rest is consumed in the
        # background so the agent keeps ticking and the stream is seen to end.
        stream = cluster.replica_a.on_message_send_stream(
            build_send_request('go', message_id='m1'), ctx
        )
        first = await asyncio.wait_for(anext(stream), timeout=10)
        task_id = first.id

        async def finish_a_stream() -> None:
            async for _ in stream:
                pass

        a_task = asyncio.create_task(finish_a_stream())
        await asyncio.wait_for(agent.working.wait(), timeout=10)
        await wait_for_state(
            cluster.replica_b.task_store,
            task_id,
            TaskState.TASK_STATE_WORKING,
            ctx,
        )

        result = await cluster.replica_b.on_cancel_task(
            CancelTaskRequest(id=task_id), ctx
        )
        assert result.status.state == TaskState.TASK_STATE_CANCELED

        await asyncio.wait_for(agent.aborted.wait(), timeout=30)
        await asyncio.wait_for(a_task, timeout=30)

        final = await cluster.replica_b.task_store.get(task_id, ctx)
        assert final is not None
        assert final.task.status.state == TaskState.TASK_STATE_CANCELED
    finally:
        await cluster.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_cancel_of_parked_input_required_task_from_other_replica(
    dsn: str, use_work_queue: bool
) -> None:
    """Cancelling a task parked in INPUT_REQUIRED from the non-running replica
    succeeds both without a work queue and with DatabaseWorkQueue."""
    cluster = Cluster(
        dsn,
        InputRequiredThenCompleteAgent(),
        InputRequiredThenCompleteAgent(),
        use_work_queue=use_work_queue,
    )
    await cluster.start()
    ctx = make_context()
    try:
        r1 = await cluster.replica_a.on_message_send(
            build_send_request('q1', message_id='m1'), ctx
        )
        assert r1.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
        for _ in range(100):
            if await cluster.replica_a._active_task_registry.get(r1.id) is None:  # noqa: SLF001
                break
            await asyncio.sleep(0.02)
        assert await cluster.replica_a._active_task_registry.get(r1.id) is None  # noqa: SLF001

        cancelled = await cluster.replica_b.on_cancel_task(
            CancelTaskRequest(id=r1.id), ctx
        )
        assert cancelled.status.state == TaskState.TASK_STATE_CANCELED
        final = await cluster.replica_a.task_store.get(r1.id, ctx)
        assert final is not None
        assert final.task.status.state == TaskState.TASK_STATE_CANCELED
    finally:
        await cluster.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_cancel_of_completed_task_is_not_cancelable(
    dsn: str, use_work_queue: bool
) -> None:
    """Cancelling a completed task from another replica is not cancelable."""
    cluster = Cluster(
        dsn, CompletingAgent(), CompletingAgent(), use_work_queue=use_work_queue
    )
    await cluster.start()
    ctx = make_context()
    try:
        result = await cluster.replica_a.on_message_send(
            build_send_request('go', message_id='m1'), ctx
        )
        assert result.status.state == TaskState.TASK_STATE_COMPLETED
        # Completed -> not cancelable, from the other replica.
        with pytest.raises(TaskNotCancelableError):
            await cluster.replica_b.on_cancel_task(
                CancelTaskRequest(id=result.id), ctx
            )
    finally:
        await cluster.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_absent_and_non_owner_rejected(
    dsn: str, use_work_queue: bool
) -> None:
    """Absent task -> NotFound; a non-owner cannot see another user's task."""
    cluster = Cluster(
        dsn, CompletingAgent(), CompletingAgent(), use_work_queue=use_work_queue
    )
    await cluster.start()
    try:
        # Absent task on either replica.
        with pytest.raises(TaskNotFoundError):
            await cluster.replica_b.on_get_task(
                GetTaskRequest(id='does-not-exist'), make_context()
            )

        # Owner-scoping: bob cannot get/subscribe/cancel alice's task.
        result = await cluster.replica_a.on_message_send(
            build_send_request('go', message_id='m1'), make_context('alice')
        )
        bob = make_context('bob')
        with pytest.raises(TaskNotFoundError):
            await cluster.replica_b.on_get_task(
                GetTaskRequest(id=result.id), bob
            )
        with pytest.raises(TaskNotFoundError):
            async for _ in cluster.replica_b.on_subscribe_to_task(
                SubscribeToTaskRequest(id=result.id), bob
            ):
                pass
        with pytest.raises(TaskNotFoundError):
            await cluster.replica_b.on_cancel_task(
                CancelTaskRequest(id=result.id), bob
            )
    finally:
        await cluster.aclose()


# --- Live streams -------------------------------------------------------
# The cross-replica live stream tests below require `DatabaseWorkQueue`
# (`use_work_queue=True`, the default of `Cluster`) so live inputs arriving on
# non-owner replicas are routed to the single replica running the task.
# Ordinary streaming tests (including the one below) remain parametrized across
# both `no_work_queue` and `database_work_queue`.


class ReadingAgent(AgentExecutor):
    """Reads live input until `done`, then asks for input again."""

    def __init__(self) -> None:
        self.seen: list[str] = []
        self.reading = asyncio.Event()
        self.release = asyncio.Event()

    async def execute(self, context, event_queue) -> None:  # noqa: ANN001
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
                self.seen.append(item.message.parts[0].text)
                if item.message.parts[0].text == 'done':
                    break
        if text == 'hold':
            self.reading.set()
            await self.release.wait()
        if text == 'finish':
            await updater.complete()
            return
        await updater.requires_input()

    async def cancel(self, context, event_queue) -> None:  # noqa: ANN001
        pass


class LiveCall:
    """Drives `on_send_live_message` the way a gRPC stream does."""

    def __init__(
        self,
        handler: DefaultRequestHandlerV2,
        first: StreamRequest,
        context: ServerCallContext,
    ) -> None:
        self.events: list[StreamResponse] = []
        # Requests the handler has read; it then waits for the next one.
        self.requests_taken = 0
        self._requests: asyncio.Queue[StreamRequest | None] = asyncio.Queue()
        self._requests.put_nowait(first)
        self._changed = asyncio.Event()
        self._task = asyncio.create_task(
            self._read(handler.on_send_live_message(self._uplink(), context))
        )

    async def _uplink(self) -> AsyncGenerator[StreamRequest, None]:
        while (request := await self._requests.get()) is not None:
            yield request
            self.requests_taken += 1

    async def _read(self, events) -> None:  # noqa: ANN001
        try:
            async for event in events:
                self.events.append(to_stream_response(event))
                self._changed.set()
        finally:
            self._changed.set()

    def send(self, request: SendMessageRequest) -> None:
        self._requests.put_nowait(StreamRequest(request=request))

    async def until(
        self, check: Callable[[StreamResponse], bool], timeout: float = 15
    ) -> StreamResponse:
        async def wait() -> StreamResponse:
            while True:
                for event in self.events:
                    if check(event):
                        return event
                if self._task.done():
                    self._task.result()
                    raise AssertionError('The stream ended')
                self._changed.clear()
                await self._changed.wait()

        return await asyncio.wait_for(wait(), timeout)

    async def end(self, timeout: float = 15) -> list[StreamResponse]:
        await asyncio.wait_for(self._task, timeout)
        return self.events

    async def close(self) -> None:
        self._task.cancel()
        await asyncio.gather(self._task, return_exceptions=True)


async def _events(stream) -> list:  # noqa: ANN001
    return [event async for event in stream]


def _status(state: TaskState) -> Callable[[StreamResponse], bool]:
    return lambda e: (
        (e.HasField('status_update') and e.status_update.status.state == state)
        or (e.HasField('task') and e.task.status.state == state)
    )


def _update(text: str) -> Callable[[StreamResponse], bool]:
    return lambda e: (
        e.HasField('message_update')
        and (e.message_update.message.parts[0].text == text)
    )


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_live_stream_on_owner_sees_a_follow_up_sent_to_another_replica(
    dsn: str,
) -> None:
    """The live stream keeps the task on A; B forwards its follow-up there."""
    agent_a, agent_b = ReadingAgent(), ReadingAgent()
    cluster = Cluster(dsn, agent_a, agent_b, live_input=True)
    await cluster.start()
    ctx = make_context()
    call = LiveCall(
        cluster.replica_a,
        StreamRequest(request=build_send_request('start', message_id='m1')),
        ctx,
    )
    try:
        first = await call.until(lambda e: True)
        task_id = first.task.id
        await call.until(_status(TaskState.TASK_STATE_INPUT_REQUIRED))

        result = await cluster.replica_b.on_message_send(
            build_send_request('again', task_id=task_id, message_id='m2'), ctx
        )

        assert result.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
        assert agent_a.seen == ['start', 'again']
        assert agent_b.seen == []
        events_after = call.events[call.events.index(first) + 1 :]
        assert (
            sum(
                _status(TaskState.TASK_STATE_INPUT_REQUIRED)(e)
                for e in events_after
            )
            >= 1
        )
    finally:
        await call.close()
        await cluster.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_live_input_on_another_replica_reaches_the_running_turn(
    dsn: str,
) -> None:
    """A stream on B follows A's turn from the log; its input reaches A."""
    agent_a, agent_b = ReadingAgent(), ReadingAgent()
    cluster = Cluster(dsn, agent_a, agent_b, live_input=True)
    await cluster.start()
    ctx = make_context()
    owner = LiveCall(
        cluster.replica_a,
        StreamRequest(request=build_send_request('read', message_id='m1')),
        ctx,
    )
    remote = None
    try:
        task_id = (await owner.until(lambda e: True)).task.id
        await asyncio.wait_for(agent_a.reading.wait(), 15)
        remote = LiveCall(
            cluster.replica_b,
            StreamRequest(subscribe=SubscribeToTaskRequest(id=task_id)),
            ctx,
        )
        assert (await remote.until(lambda e: True)).HasField('task')
        await remote.until(_status(TaskState.TASK_STATE_WORKING))
        # A 1.0 client: TaskMessageUpdateEvent is not sent to it.
        plain = asyncio.create_task(
            _events(
                cluster.replica_b.on_subscribe_to_task(
                    SubscribeToTaskRequest(id=task_id),
                    ServerCallContext(
                        user=SampleUser('test_user'), protocol_version='1.0'
                    ),
                )
            )
        )

        remote.send(build_send_request('x', message_id='mx'))
        await remote.until(_update('x'))
        remote.send(SendMessageRequest())
        await remote.until(lambda e: e.HasField('error'))
        remote.send(build_send_request('done', message_id='md'))
        await remote.until(_status(TaskState.TASK_STATE_INPUT_REQUIRED))
        await owner.until(_update('done'))

        assert agent_a.seen == ['read', 'x', 'done']
        assert agent_b.seen == []
        assert not any(e.HasField('error') for e in owner.events)
        plain_events = await asyncio.wait_for(plain, 15)
        assert plain_events
        assert not any(
            isinstance(e, TaskMessageUpdateEvent) for e in plain_events
        )
        errors = [e.error for e in remote.events if e.HasField('error')]
        assert [e.code for e in errors] == ['INVALID_ARGUMENT']
    finally:
        await owner.close()
        if remote is not None:
            await remote.close()
        await cluster.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_live_input_to_a_busy_owner_is_declined_on_the_sender(
    dsn: str,
) -> None:
    """Without live input, a remote input during A's turn gets UNAVAILABLE."""
    agent_a, agent_b = ReadingAgent(), ReadingAgent()
    cluster = Cluster(dsn, agent_a, agent_b)
    await cluster.start()
    ctx = make_context()
    owner = LiveCall(
        cluster.replica_a,
        StreamRequest(request=build_send_request('hold', message_id='m1')),
        ctx,
    )
    remote = None
    try:
        task_id = (await owner.until(lambda e: True)).task.id
        await asyncio.wait_for(agent_a.reading.wait(), 15)
        remote = LiveCall(
            cluster.replica_b,
            StreamRequest(subscribe=SubscribeToTaskRequest(id=task_id)),
            ctx,
        )
        await remote.until(lambda e: True)
        remote.send(build_send_request('busy', message_id='mb'))
        error = (await remote.until(lambda e: e.HasField('error'))).error
        agent_a.release.set()
        await owner.until(_status(TaskState.TASK_STATE_INPUT_REQUIRED))
        stored = await cluster.replica_a.task_store.get(task_id, ctx)

        assert error.code == 'UNAVAILABLE'
        assert error.reference_id == 'mb'
        assert not any(e.HasField('error') for e in owner.events)
        assert stored is not None
        assert [m.message_id for m in stored.task.history] == ['m1']
    finally:
        await owner.close()
        if remote is not None:
            await remote.close()
        await cluster.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_live_stream_on_another_replica_ends_when_the_owner_stops(
    dsn: str,
) -> None:
    """The owner shuts down mid-turn: B's stream receives FAILED."""
    agent_a, agent_b = ReadingAgent(), ReadingAgent()
    cluster = Cluster(dsn, agent_a, agent_b, live_input=True)
    await cluster.start()
    ctx = make_context()
    owner = LiveCall(
        cluster.replica_a,
        StreamRequest(request=build_send_request('hold', message_id='m1')),
        ctx,
    )
    remote = None
    try:
        task_id = (await owner.until(lambda e: True)).task.id
        await asyncio.wait_for(agent_a.reading.wait(), 15)
        remote = LiveCall(
            cluster.replica_b,
            StreamRequest(subscribe=SubscribeToTaskRequest(id=task_id)),
            ctx,
        )
        await remote.until(lambda e: True)
        await cluster.replica_a.aclose()

        await remote.until(_status(TaskState.TASK_STATE_FAILED))
        await remote.end()
    finally:
        await owner.close()
        if remote is not None:
            await remote.close()
        await cluster.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_live_stream_opened_elsewhere_with_a_message_for_a_busy_owner(
    dsn: str,
) -> None:
    """B opens with a message while A runs a turn: A takes it, B tails it."""
    agent_a, agent_b = ReadingAgent(), ReadingAgent()
    cluster = Cluster(dsn, agent_a, agent_b, live_input=True)
    await cluster.start()
    ctx = make_context()
    owner = LiveCall(
        cluster.replica_a,
        StreamRequest(request=build_send_request('read', message_id='m1')),
        ctx,
    )
    remote = None
    try:
        task_id = (await owner.until(lambda e: True)).task.id
        await asyncio.wait_for(agent_a.reading.wait(), 15)
        remote = LiveCall(
            cluster.replica_b,
            StreamRequest(
                request=build_send_request(
                    'done', task_id=task_id, message_id='md'
                )
            ),
            ctx,
        )
        snapshot = (await remote.until(lambda e: True)).task
        await remote.until(_status(TaskState.TASK_STATE_INPUT_REQUIRED))

        assert 'md' in [m.message_id for m in snapshot.history]
        assert agent_a.seen == ['read', 'done']
        assert not any(e.HasField('error') for e in remote.events)
    finally:
        await owner.close()
        if remote is not None:
            await remote.close()
        await cluster.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_live_stream_opened_elsewhere_with_a_declined_message(
    dsn: str,
) -> None:
    """Without live input, B still opens with a snapshot, then the error."""
    agent_a, agent_b = ReadingAgent(), ReadingAgent()
    cluster = Cluster(dsn, agent_a, agent_b)
    await cluster.start()
    ctx = make_context()
    owner = LiveCall(
        cluster.replica_a,
        StreamRequest(request=build_send_request('hold', message_id='m1')),
        ctx,
    )
    remote = None
    try:
        task_id = (await owner.until(lambda e: True)).task.id
        await asyncio.wait_for(agent_a.reading.wait(), 15)
        remote = LiveCall(
            cluster.replica_b,
            StreamRequest(
                request=build_send_request(
                    'busy', task_id=task_id, message_id='mb'
                )
            ),
            ctx,
        )
        error = (await remote.until(lambda e: e.HasField('error'))).error
        agent_a.release.set()
        await remote.until(_status(TaskState.TASK_STATE_INPUT_REQUIRED))

        assert remote.events[0].HasField('task')
        assert error.code == 'UNAVAILABLE'
        assert error.reference_id == 'mb'
        assert agent_a.seen == ['hold']
    finally:
        await owner.close()
        if remote is not None:
            await remote.close()
        await cluster.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_live_input_to_an_idle_task_on_its_last_replica_runs(
    dsn: str,
) -> None:
    """The idle task is released and recreated; the input must still run."""
    agent_a, agent_b = ReadingAgent(), ReadingAgent()
    cluster = Cluster(dsn, agent_a, agent_b, live_input=True)
    await cluster.start()
    ctx = make_context()
    try:
        task = await cluster.replica_a.on_message_send(
            build_send_request('start', message_id='m1'), ctx
        )
        registry = cluster.replica_a._active_task_registry  # noqa: SLF001
        deadline = asyncio.get_running_loop().time() + 15
        while await registry.get(task.id) is not None:
            assert asyncio.get_running_loop().time() < deadline
            await asyncio.sleep(0.02)
        call = LiveCall(
            cluster.replica_a,
            StreamRequest(subscribe=SubscribeToTaskRequest(id=task.id)),
            ctx,
        )
        try:
            await call.until(lambda e: True)
            call.send(build_send_request('again', message_id='m2'))
            await call.until(_update('again'))
            await call.until(
                lambda e: (
                    sum(
                        map(
                            _status(TaskState.TASK_STATE_INPUT_REQUIRED),
                            call.events,
                        )
                    )
                    >= 2
                )
            )
        finally:
            await call.close()
        assert agent_a.seen == ['start', 'again']
    finally:
        await cluster.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_forwarded_new_task_live_stream_continuous_across_turns(
    dsn: str,
) -> None:
    """Forwarded new-task live stream yields exactly one Task snapshot across multiple turns."""
    agent_a, agent_b = ReadingAgent(), ReadingAgent()
    cluster = Cluster(dsn, agent_a, agent_b, live_input=True)
    await cluster.start()
    ctx = make_context()
    # Pre-claim a fresh task id on replica A so replica B forwards the opening
    # new-task live request to A while streaming from the shared event log.
    task_id = 'forwarded-live-new-task'
    claim = await cluster._queues[0]._claim_mgr.claim(  # noqa: SLF001
        task_id,
        cluster._queues[0]._codec.encode(ctx),  # noqa: SLF001
    )
    assert claim is not None
    call = None
    try:
        req = build_send_request('turn1', message_id='m1')
        # Force Replica B's live validation to assign our pre-claimed ID.
        orig_validate = cluster.replica_b._validate_send_request  # noqa: SLF001

        async def fixed_validate(params, call_context, **kwargs):  # noqa: ANN001, ANN003
            if not params.message.task_id:
                return task_id, None
            return await orig_validate(params, call_context, **kwargs)

        cluster.replica_b._validate_send_request = fixed_validate  # type: ignore[method-assign]  # noqa: SLF001
        call = LiveCall(
            cluster.replica_b,
            StreamRequest(request=req),
            ctx,
        )
        first = await call.until(lambda e: True)
        assert first.HasField('task')
        await call.until(_status(TaskState.TASK_STATE_INPUT_REQUIRED))

        # Send Turn 2 on the same live stream and complete it.
        call.send(build_send_request('finish', message_id='m2'))
        events = await call.end()

        # Exactly one Task snapshot (at the start); zero duplicate mid-stream Task snapshots.
        task_snapshots = [e for e in events if e.HasField('task')]
        assert len(task_snapshots) == 1
        assert any(_update('finish')(e) for e in events)
        assert (
            events[-1].status_update.status.state
            == TaskState.TASK_STATE_COMPLETED
        )
    finally:
        await claim.unreserve()
        if call is not None:
            await call.close()
        await cluster.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_saved_forwarded_live_input_settles_without_error_on_owner_shutdown(
    dsn: str,
) -> None:
    """Spec §3.1.12: a forwarded live input already saved (`turn_start IS NOT NULL`) settles without StreamError on shutdown."""
    from a2a.server.cluster.work_queue import WorkItem

    agent_a, agent_b = ReadingAgent(), ReadingAgent()
    cluster = Cluster(dsn, agent_a, agent_b, live_input=True)
    await cluster.start()
    ctx = make_context()
    owner = None
    try:
        agent_a.release.clear()
        owner = LiveCall(
            cluster.replica_a,
            StreamRequest(
                request=build_send_request('hold', message_id='m-hold')
            ),
            ctx,
        )
        task_id = (await owner.until(lambda e: True)).task.id
        await asyncio.wait_for(agent_a.reading.wait(), 15)

        # Submit a forwarded live input from replica B while A's turn holds.
        admission = await cluster.replica_b.submit_work(
            WorkItem(
                task_id=task_id,
                request=build_send_request(
                    'saved-before-shutdown',
                    task_id=task_id,
                    message_id='m-saved',
                ),
                call_context=ctx,
                live=True,
            )
        )
        # Wait until A persists the message and writes `turn_start`.
        saved_ver = await asyncio.wait_for(admission.turn_start, 15)  # type: ignore[arg-type]
        assert saved_ver is not None

        # Shut down replica A before the turn reads the message.
        await cluster.replica_a.aclose()
        outcome = await asyncio.wait_for(admission.outcome, 15)  # type: ignore[arg-type]
        # Must settle cleanly (no StreamError) because the message is in history.
        assert outcome.stream_error is None
    finally:
        agent_a.release.set()
        if owner is not None:
            await owner.close()
        await cluster.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_remote_live_attach_does_not_duplicate_append_artifacts(
    dsn: str,
) -> None:
    """Remote live attach anchors to stored.version and never duplicates append chunks."""
    from a2a.types.a2a_pb2 import Part

    class ChunkAgent(AgentExecutor):
        async def execute(self, context, event_queue) -> None:  # noqa: ANN001
            task = context.current_task
            if task is None:
                assert context.message is not None
                task = new_task_from_user_message(context.message)
                await event_queue.enqueue_event(task)
                updater = TaskUpdater(event_queue, task.id, task.context_id)
                await updater.requires_input()
                return
            updater = TaskUpdater(event_queue, task.id, task.context_id)
            await updater.start_work()
            await updater.add_artifact(
                [Part(text='chunk1-')],
                artifact_id='art-1',
                append=False,
                last_chunk=False,
            )
            await updater.add_artifact(
                [Part(text='chunk2')],
                artifact_id='art-1',
                append=True,
                last_chunk=True,
            )
            await updater.complete()

        async def cancel(self, context, event_queue) -> None:  # noqa: ANN001
            pass

    cluster = Cluster(dsn, ChunkAgent(), ChunkAgent(), live_input=True)
    await cluster.start()
    ctx = make_context()
    owner = None
    remote = None
    try:
        # Hold ownership on replica A via an open live stream.
        owner = LiveCall(
            cluster.replica_a,
            StreamRequest(request=build_send_request('init', message_id='m0')),
            ctx,
        )
        task_id = (await owner.until(lambda e: True)).task.id
        await owner.until(_status(TaskState.TASK_STATE_INPUT_REQUIRED))

        # Open a live stream on non-owner replica B with an opening follow-up
        # that triggers immediate append=True artifact chunks on replica A.
        remote = LiveCall(
            cluster.replica_b,
            StreamRequest(
                request=build_send_request(
                    'go', task_id=task_id, message_id='m1'
                )
            ),
            ctx,
        )
        events = await remote.end()
        assert events[0].HasField('task')
        # Reconstruct the artifact text as a client would from snapshot + updates.
        parts = [
            p.text
            for a in events[0].task.artifacts
            if a.artifact_id == 'art-1'
            for p in a.parts
        ]
        for ev in events[1:]:
            if (
                ev.HasField('artifact_update')
                and ev.artifact_update.artifact.artifact_id == 'art-1'
            ):
                parts.extend(p.text for p in ev.artifact_update.artifact.parts)
        assert ''.join(parts) == 'chunk1-chunk2'
    finally:
        if remote is not None:
            await remote.close()
        if owner is not None:
            await owner.close()
        await cluster.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_live_subscribe_resumes_from_last_seen_generation_and_handles_current_gen_without_deadlock(
    dsn: str,
) -> None:
    """Spec §3.1.12: live subscribe replays from last_seen_generation without snapshot, including TaskMessageUpdateEvent, and never deadlocks when resuming at current generation."""
    agent_a, agent_b = ReadingAgent(), ReadingAgent()
    cluster = Cluster(dsn, agent_a, agent_b, live_input=True)
    await cluster.start()
    ctx = make_context()
    owner = None
    resumed_missed = None
    resumed_current = None
    try:
        owner = LiveCall(
            cluster.replica_a,
            StreamRequest(request=build_send_request('turn1', message_id='m1')),
            ctx,
        )
        first = await owner.until(lambda e: True)
        task_id = first.task.id
        gen_1 = first.task.generation
        await owner.until(_status(TaskState.TASK_STATE_INPUT_REQUIRED))

        # Send a second turn so there is a TaskMessageUpdateEvent in the log.
        owner.send(build_send_request('turn2', message_id='m2'))
        await owner.until(_update('turn2'))
        await owner.until(
            lambda e: (
                sum(
                    map(
                        _status(TaskState.TASK_STATE_INPUT_REQUIRED),
                        owner.events,
                    )
                )
                >= 2
            )
        )
        current_gen = owner.events[-1].status_update.generation

        # 1) Resume from gen_1 on non-owner B: must replay without initial Task
        # snapshot and include turn2's TaskMessageUpdateEvent with generation > gen_1.
        resumed_missed = LiveCall(
            cluster.replica_b,
            StreamRequest(
                subscribe=SubscribeToTaskRequest(
                    id=task_id, last_seen_generation=gen_1
                )
            ),
            ctx,
        )
        await resumed_missed.until(_update('turn2'))
        assert not resumed_missed.events[0].HasField('task')
        msg_ev = next(
            e.message_update
            for e in resumed_missed.events
            if e.HasField('message_update')
        )
        assert msg_ev.generation > gen_1

        # 2) Resume at current_gen (no newer events exist yet) and immediately
        # send 'finish' on the uplink: verifies _serve does not deadlock waiting
        # for an opening frame before starting uplink!
        resumed_current = LiveCall(
            cluster.replica_b,
            StreamRequest(
                subscribe=SubscribeToTaskRequest(
                    id=task_id, last_seen_generation=current_gen
                )
            ),
            ctx,
        )
        # Wait until the handler reads the uplink while no event is due.
        deadline = asyncio.get_running_loop().time() + 15
        while resumed_current.requests_taken < 1:
            assert asyncio.get_running_loop().time() < deadline
            await asyncio.sleep(0.01)
        assert not resumed_current.events
        resumed_current.send(build_send_request('finish', message_id='m3'))
        events = await resumed_current.end()
        assert not events[0].HasField('task')
        assert any(_update('finish')(e) for e in events)
        assert (
            events[-1].status_update.status.state
            == TaskState.TASK_STATE_COMPLETED
        )
        assert events[-1].status_update.generation > current_gen
    finally:
        for call in (resumed_current, resumed_missed, owner):
            if call is not None:
                await call.close()
        await cluster.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_live_if_generation_match_across_replicas(dsn: str) -> None:
    """Cross-replica live follow-up with mismatched ifGenerationMatch returns ABORTED StreamError with metadata and does not mutate task."""
    from a2a.types.a2a_pb2 import SendMessageConfiguration
    from google.protobuf.json_format import MessageToDict

    agent_a, agent_b = ReadingAgent(), ReadingAgent()
    cluster = Cluster(dsn, agent_a, agent_b, live_input=True)
    await cluster.start()
    ctx = make_context()
    owner = None
    remote = None
    try:
        owner = LiveCall(
            cluster.replica_a,
            StreamRequest(request=build_send_request('init', message_id='m1')),
            ctx,
        )
        task_id = (await owner.until(lambda e: True)).task.id
        ir = await owner.until(_status(TaskState.TASK_STATE_INPUT_REQUIRED))
        current_gen = ir.status_update.generation

        remote = LiveCall(
            cluster.replica_b,
            StreamRequest(subscribe=SubscribeToTaskRequest(id=task_id)),
            ctx,
        )
        await remote.until(lambda e: True)

        stale = build_send_request('stale', task_id=task_id, message_id='m-bad')
        stale.configuration.CopyFrom(
            SendMessageConfiguration(if_generation_match=current_gen + 5)
        )
        remote.send(stale)
        err = (await remote.until(lambda e: e.HasField('error'))).error
        assert err.code == 'ABORTED'
        assert err.reference_id == 'm-bad'
        meta = MessageToDict(err.metadata)
        assert meta['reason'] == 'TASK_GENERATION_MISMATCH'
        assert meta['currentGeneration'] == str(current_gen)
        # Only sender B saw the StreamError, not owner A.
        assert not any(e.HasField('error') for e in owner.events)

        good = build_send_request(
            'finish', task_id=task_id, message_id='m-good'
        )
        good.configuration.CopyFrom(
            SendMessageConfiguration(if_generation_match=current_gen)
        )
        remote.send(good)
        events = await remote.end()
        assert (
            events[-1].status_update.status.state
            == TaskState.TASK_STATE_COMPLETED
        )
    finally:
        for call in (remote, owner):
            if call is not None:
                await call.close()
        await cluster.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(60)
@pytest.mark.parametrize('protocol_version', ['1.0', '1.1'])
async def test_ordinary_streams_never_deliver_message_update_or_error_across_replicas(
    dsn: str, use_work_queue: bool, protocol_version: str
) -> None:
    """SendStreamingMessage and SubscribeToTask never emit StreamError on
    owner or remote replicas, with or without a shared work queue, and emit
    messageUpdate only to 1.1 clients. 1.0 streams end at INPUT_REQUIRED;
    1.1 streams stay open there and end when the task completes."""
    from a2a.types.a2a_pb2 import StreamError, Task

    agent_a, agent_b = ReadingAgent(), ReadingAgent()
    cluster = Cluster(
        dsn,
        agent_a,
        agent_b,
        use_work_queue=use_work_queue,
        live_input=True,
    )
    await cluster.start()
    ctx = make_context()
    ctx.protocol_version = protocol_version
    owner_live = None
    try:
        send_stream_a: list = []
        send_started = asyncio.Event()
        send_a_input_required = asyncio.Event()
        sub_b_input_required = asyncio.Event()

        async def _consume_send_a() -> None:
            async for ev in cluster.replica_a.on_message_send_stream(
                build_send_request('read', message_id='m1'), ctx
            ):
                send_stream_a.append(ev)
                send_started.set()
                if (
                    getattr(ev, 'status', None) is not None
                    and ev.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
                ):
                    send_a_input_required.set()

        send_task_a = asyncio.create_task(_consume_send_a())
        await asyncio.wait_for(send_started.wait(), 15)
        await asyncio.wait_for(agent_a.reading.wait(), 15)
        assert isinstance(send_stream_a[0], Task)
        task_id = send_stream_a[0].id

        sub_a_events: list = []
        sub_a_ready = asyncio.Event()
        sub_a_input_required = asyncio.Event()
        sub_b_events: list = []
        sub_b_ready = asyncio.Event()

        async def _consume_sub(
            handler,  # noqa: ANN001
            dest: list,
            ready: asyncio.Event,
            on_input_required: asyncio.Event | None = None,
        ) -> None:
            async for ev in handler.on_subscribe_to_task(
                SubscribeToTaskRequest(id=task_id), ctx
            ):
                dest.append(ev)
                ready.set()
                if (
                    on_input_required is not None
                    and getattr(ev, 'status', None) is not None
                    and ev.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
                ):
                    on_input_required.set()

        sub_task_a = asyncio.create_task(
            _consume_sub(
                cluster.replica_a,
                sub_a_events,
                sub_a_ready,
                sub_a_input_required,
            )
        )
        sub_task_b = asyncio.create_task(
            _consume_sub(
                cluster.replica_b,
                sub_b_events,
                sub_b_ready,
                sub_b_input_required,
            )
        )
        await asyncio.wait_for(sub_a_ready.wait(), 15)
        await asyncio.wait_for(sub_b_ready.wait(), 15)

        owner_live = LiveCall(
            cluster.replica_a,
            StreamRequest(subscribe=SubscribeToTaskRequest(id=task_id)),
            ctx,
        )
        await owner_live.until(lambda _e: True)
        owner_live.send(SendMessageRequest())
        await owner_live.until(lambda e: e.HasField('error'))
        owner_live.send(build_send_request('note', message_id='m-note'))
        await owner_live.until(_update('note'))
        owner_live.send(build_send_request('done', message_id='m-done'))
        await owner_live.until(_status(TaskState.TASK_STATE_INPUT_REQUIRED))

        await asyncio.wait_for(
            asyncio.gather(
                send_a_input_required.wait(),
                sub_b_input_required.wait(),
                sub_a_input_required.wait(),
            ),
            15,
        )
        if protocol_version == '1.0':
            await asyncio.wait_for(asyncio.gather(send_task_a, sub_task_b), 15)
        else:
            await asyncio.wait({send_task_a, sub_task_b}, timeout=0.2)
            assert not send_task_a.done()
            assert not sub_task_b.done()

        # Follow-up SendStreamingMessage on replica B (forwarded to A when
        # use_work_queue=True because owner_live holds ownership on A).
        if not use_work_queue:
            # Without a shared work queue, B runs the next turn itself and
            # local streams on A do not see it.
            sub_task_a.cancel()
            await asyncio.gather(sub_task_a, return_exceptions=True)
            await owner_live.close()
            owner_live = None
            if protocol_version == '1.1':
                send_task_a.cancel()
                await asyncio.gather(send_task_a, return_exceptions=True)
        send_stream_b = await asyncio.wait_for(
            _events(
                cluster.replica_b.on_message_send_stream(
                    build_send_request(
                        'finish', task_id=task_id, message_id='m-fin'
                    ),
                    ctx,
                )
            ),
            15,
        )
        if use_work_queue:
            await asyncio.wait_for(sub_task_a, 15)
        if protocol_version == '1.1':
            open_streams = [
                sub_task_b,
                *([send_task_a] if use_work_queue else []),
            ]
            await asyncio.wait_for(asyncio.gather(*open_streams), 15)
            for stream_events in (
                sub_b_events,
                *([send_stream_a] if use_work_queue else []),
            ):
                assert stream_events[-1].status.state == (
                    TaskState.TASK_STATE_COMPLETED
                )

        for stream_events in (
            send_stream_a,
            sub_a_events,
            sub_b_events,
            send_stream_b,
        ):
            assert stream_events
            assert not any(isinstance(e, StreamError) for e in stream_events)
            updates = [
                e.message.parts[0].text
                for e in stream_events
                if isinstance(e, TaskMessageUpdateEvent)
            ]
            if protocol_version == '1.0':
                assert updates == []
            elif stream_events is not send_stream_b:
                # The live inputs are saved during the watched turn.
                assert {'note', 'done'} <= set(updates)
        assert send_stream_b[-1].status.state == TaskState.TASK_STATE_COMPLETED
    finally:
        if owner_live is not None:
            await owner_live.close()
        await cluster.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_input_saved_for_the_next_turn_is_recovered_on_owner_shutdown(
    dsn: str,
) -> None:
    """The owner stops after a turn that left a saved input for the next one."""
    from a2a.server.cluster.work_queue import WorkItem

    agent_a, agent_b = ReadingAgent(), ReadingAgent()
    cluster = Cluster(dsn, agent_a, agent_b, live_input=True)
    await cluster.start()
    ctx = make_context()
    owner = LiveCall(
        cluster.replica_a,
        StreamRequest(request=build_send_request('hold', message_id='m1')),
        ctx,
    )
    remote = None
    try:
        task_id = (await owner.until(lambda e: True)).task.id
        await asyncio.wait_for(agent_a.reading.wait(), 15)
        remote = LiveCall(
            cluster.replica_b,
            StreamRequest(subscribe=SubscribeToTaskRequest(id=task_id)),
            ctx,
        )
        await remote.until(lambda e: True)
        # The first turn does not read live input, so the input is saved and
        # waits for the next turn.
        admission = await cluster.replica_b.submit_work(
            WorkItem(
                task_id=task_id,
                request=build_send_request(
                    'next', task_id=task_id, message_id='m2'
                ),
                call_context=ctx,
                live=True,
            )
        )
        await asyncio.wait_for(admission.turn_start, 15)  # type: ignore[arg-type]

        # Hold the next turn before it records its start.
        active = await cluster.replica_a._active_task_registry.get(task_id)  # noqa: SLF001
        assert active is not None
        next_turn_starting = asyncio.Event()
        never = asyncio.Event()

        async def held_turn_started() -> None:
            next_turn_starting.set()
            await never.wait()

        active._claim.turn_started = held_turn_started  # type: ignore[method-assign]  # noqa: SLF001
        agent_a.release.set()
        await asyncio.wait_for(next_turn_starting.wait(), 15)

        await cluster.replica_a.aclose()

        await remote.until(_status(TaskState.TASK_STATE_FAILED))
        stored = await cluster.replica_b.task_store.get(task_id, ctx)
        assert stored is not None
        assert stored.task.status.state == TaskState.TASK_STATE_FAILED
        assert [m.message_id for m in stored.task.history][:2] == ['m1', 'm2']
        assert agent_a.seen == ['hold']
    finally:
        agent_a.release.set()
        await owner.close()
        if remote is not None:
            await remote.close()
        await cluster.aclose()
