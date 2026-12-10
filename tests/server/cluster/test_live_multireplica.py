"""SendLiveMessage across two replicas sharing a database."""

import asyncio
import contextlib
import warnings

from collections.abc import AsyncGenerator, AsyncIterator, Callable
from pathlib import Path
from typing import Literal, cast

import pytest

from a2a.helpers.proto_helpers import new_task_from_user_message
from a2a.server.agent_execution import (
    AgentExecutor,
    RequestContext,
    SimpleRequestContextBuilder,
)
from a2a.server.cluster import (
    DatabaseTaskEventStream,
    DatabaseWorkQueue,
    TaskEventStream,
    TaskVersion,
    VersionedDatabaseTaskStore,
    VersionedEvent,
)
from a2a.server.cluster.work_queue import InMemoryWorkQueue, WorkQueue
from a2a.server.context import ServerCallContext
from a2a.server.events import EventQueue
from a2a.server.id_generator import IDGenerator, IDGeneratorContext
from a2a.server.models import Base
from a2a.server.request_handlers import DefaultRequestHandlerV2
from a2a.server.routes.rest_routes import create_rest_routes
from a2a.server.tasks import InMemoryTaskStore, TaskUpdater
from a2a.types.a2a_pb2 import (
    AgentCapabilities,
    AgentCard,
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
    TaskState,
    TaskStatusUpdateEvent,
)
from a2a.utils import constants
from a2a.utils._httpx_compat import httpx_lib
from a2a.utils.errors import UnsupportedOperationError
from google.protobuf.json_format import MessageToDict, ParseDict
from sqlalchemy import event as sa_event, text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from starlette.applications import Starlette


TIMEOUT = 15


def _agent_card() -> AgentCard:
    return AgentCard(
        name='live-multireplica',
        capabilities=AgentCapabilities(streaming=True),
    )


def _make_engine(dsn: str) -> AsyncEngine:
    engine = create_async_engine(dsn)

    @sa_event.listens_for(engine.sync_engine, 'connect')
    def _sqlite_pragmas(dbapi_conn, _record) -> None:  # noqa: ANN001
        cursor = dbapi_conn.cursor()
        cursor.execute('PRAGMA journal_mode=WAL')
        cursor.execute('PRAGMA busy_timeout=5000')
        cursor.close()

    return engine


def _send(text_: str, task_id: str = '') -> SendMessageRequest:
    return SendMessageRequest(
        message=Message(
            role=Role.ROLE_USER,
            message_id=f'm-{text_}',
            task_id=task_id,
            parts=[Part(text=text_)],
        )
    )


class _FixedTaskId(IDGenerator):
    def __init__(self, task_id: str) -> None:
        self.task_id = task_id

    def generate(self, context: IDGeneratorContext) -> str:
        return self.task_id


class _GenerationStampingStream(DatabaseTaskEventStream):
    """Reads events with a non-zero generation, as a tracking log would."""

    async def subscribe(  # type: ignore[override]
        self,
        task_id: str,
        *,
        after: TaskVersion,
        context: ServerCallContext | None = None,
    ) -> AsyncGenerator[VersionedEvent, None]:
        async for versioned in super().subscribe(
            task_id, after=after, context=context
        ):
            if not isinstance(versioned.event, Message):
                versioned.event.generation = 7
            yield versioned


class _AskThenFinishAgent(AgentExecutor):
    """Asks for input, and completes the task on 'finish'."""

    @property
    def supports_live_input(self) -> bool:
        return True

    def __init__(self) -> None:
        self.seen: list[str] = []

    async def execute(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        assert context.message is not None
        task = context.current_task
        if task is None:
            task = new_task_from_user_message(context.message)
            await event_queue.enqueue_event(task)
        text_ = context.get_user_input()
        self.seen.append(text_)
        updater = TaskUpdater(event_queue, task.id, task.context_id)
        if text_ == 'finish':
            await updater.complete()
        else:
            await updater.requires_input()

    async def cancel(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        del context, event_queue


async def _queued(
    queue: 'asyncio.Queue[StreamRequest | None]',
) -> AsyncIterator[StreamRequest]:
    while (request := await queue.get()) is not None:
        yield request


async def _queued_list(
    *requests: StreamRequest,
) -> AsyncIterator[StreamRequest]:
    for request in requests:
        yield request


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_forwarded_live_new_task_clears_generation_when_untracked(
    tmp_path: Path,
) -> None:
    """A forwarded live new task reports generation 0 without the column."""
    dsn = f'sqlite+aiosqlite:///{tmp_path / "live.db"}'
    task_id = 'forwarded-live-untracked'
    engine_a = _make_engine(dsn)
    engine_b = _make_engine(dsn)
    try:
        async with engine_a.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(text('ALTER TABLE tasks DROP COLUMN generation'))
        store_a = VersionedDatabaseTaskStore(
            engine=engine_a, create_table=False
        )
        store_b = VersionedDatabaseTaskStore(
            engine=engine_b, create_table=False
        )
        queue_a = DatabaseWorkQueue(
            engine_a,
            replica_name='live-untracked-a',
            create_table=False,
            poll_interval=0.02,
        )
        queue_b = DatabaseWorkQueue(
            engine_b,
            replica_name='live-untracked-b',
            create_table=False,
            poll_interval=0.02,
        )
        agent_a, agent_b = _AskThenFinishAgent(), _AskThenFinishAgent()
        replica_a = DefaultRequestHandlerV2(
            agent_executor=agent_a,
            task_store=store_a,
            agent_card=_agent_card(),
            event_stream=DatabaseTaskEventStream(
                engine=engine_a, create_table=False, poll_interval_s=0.02
            ),
            work_queue=queue_a,
        )
        replica_b = DefaultRequestHandlerV2(
            agent_executor=agent_b,
            task_store=store_b,
            agent_card=_agent_card(),
            event_stream=_GenerationStampingStream(
                engine=engine_b, create_table=False, poll_interval_s=0.02
            ),
            work_queue=queue_b,
            request_context_builder=SimpleRequestContextBuilder(
                task_id_generator=_FixedTaskId(task_id)
            ),
        )
        # Detects the missing column, as a server does at startup.
        await store_b.initialize()
        assert not store_b.tracks_generations
        await queue_a.start()
        await queue_b.start()
        context = ServerCallContext()
        # Replica A owns the new task, so replica B forwards the opening.
        claim = await queue_a._claim_mgr.claim(  # noqa: SLF001
            task_id,
            queue_a._codec.encode(context),  # noqa: SLF001
        )
        assert claim is not None
        requests: asyncio.Queue[StreamRequest | None] = asyncio.Queue()
        requests.put_nowait(StreamRequest(request=_send('start')))
        events: list[object] = []

        async def run() -> None:
            async for event in replica_b.on_send_live_message(
                _queued(requests), context
            ):
                events.append(event)
                if (
                    isinstance(event, TaskStatusUpdateEvent)
                    and event.status.state
                    == TaskState.TASK_STATE_INPUT_REQUIRED
                ):
                    requests.put_nowait(StreamRequest(request=_send('finish')))
            requests.put_nowait(None)

        try:
            await asyncio.wait_for(run(), TIMEOUT)
        finally:
            with contextlib.suppress(Exception):
                await claim.unreserve()
            await replica_b.aclose()
            await replica_a.aclose()

        assert agent_a.seen == ['start', 'finish']
        assert agent_b.seen == []
        assert isinstance(events[0], Task)
        assert events[0].id == task_id
        assert (
            events[-1].status.state  # type: ignore[attr-defined]
            == TaskState.TASK_STATE_COMPLETED
        )
        assert [e.generation for e in events] == [0] * len(events)  # type: ignore[attr-defined]
    finally:
        await engine_a.dispose()
        await engine_b.dispose()


class _HoldingAgent(AgentExecutor):
    """Works until `gate` opens, then completes the task."""

    @property
    def supports_live_input(self) -> bool:
        return True

    def __init__(self) -> None:
        self.seen: list[str] = []
        self.holding = asyncio.Event()
        self.gate = asyncio.Event()

    async def execute(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        assert context.message is not None
        self.seen.append(context.get_user_input())
        task = context.current_task
        if task is None:
            task = new_task_from_user_message(context.message)
            await event_queue.enqueue_event(task)
        updater = TaskUpdater(event_queue, task.id, task.context_id)
        await updater.start_work()
        self.holding.set()
        await self.gate.wait()
        await updater.complete()

    async def cancel(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        del context, event_queue


@contextlib.asynccontextmanager
async def _replicas(
    tmp_path: Path,
    agent_a: AgentExecutor,
    agent_b: AgentExecutor,
    *,
    work_queue: Literal['database', 'memory'] | None,
    event_stream: bool = True,
) -> AsyncIterator[tuple[DefaultRequestHandlerV2, DefaultRequestHandlerV2]]:
    """Two live replicas sharing a SQLite database.

    `work_queue` is a shared `DatabaseWorkQueue`, an `InMemoryWorkQueue`
    passed by the caller, or None for the handler's own default queue.
    """
    dsn = f'sqlite+aiosqlite:///{tmp_path / "replicas.db"}'
    engines = [_make_engine(dsn), _make_engine(dsn)]
    replicas: list[DefaultRequestHandlerV2] = []
    try:
        async with engines[0].begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        for name, engine, agent in zip(
            'ab', engines, (agent_a, agent_b), strict=True
        ):
            queue: WorkQueue | None = None
            if work_queue == 'database':
                queue = DatabaseWorkQueue(
                    engine,
                    replica_name=f'live-{name}',
                    create_table=False,
                    poll_interval=0.02,
                )
            elif work_queue == 'memory':
                queue = InMemoryWorkQueue()
            with warnings.catch_warnings():
                # Warns about a missing shared work queue or event stream.
                warnings.simplefilter('ignore', UserWarning)
                replica = DefaultRequestHandlerV2(
                    agent_executor=agent,
                    task_store=VersionedDatabaseTaskStore(
                        engine=engine, create_table=False
                    ),
                    agent_card=_agent_card(),
                    event_stream=(
                        DatabaseTaskEventStream(
                            engine=engine,
                            create_table=False,
                            poll_interval_s=0.02,
                        )
                        if event_stream
                        else None
                    ),
                    work_queue=queue,
                )
            replicas.append(replica)
            if isinstance(queue, DatabaseWorkQueue):
                await queue.start()
        yield replicas[0], replicas[1]
    finally:
        for replica in reversed(replicas):
            await replica.aclose()
        for engine in engines:
            await engine.dispose()


class _LiveCall:
    """One live stream, read in the background."""

    def __init__(
        self,
        handler: DefaultRequestHandlerV2,
        first: StreamRequest,
        context: ServerCallContext,
    ) -> None:
        self.events: list[object] = []
        self.requests: asyncio.Queue[StreamRequest | None] = asyncio.Queue()
        self.requests.put_nowait(first)
        self._changed = asyncio.Event()
        self.task = asyncio.create_task(self._read(handler, context))

    async def _read(
        self, handler: DefaultRequestHandlerV2, context: ServerCallContext
    ) -> None:
        try:
            async for event in handler.on_send_live_message(
                _queued(self.requests), context
            ):
                self.events.append(event)
                self._changed.set()
        finally:
            self._changed.set()

    async def until(self, check: Callable[[object], bool]) -> object:
        async def wait() -> object:
            seen = 0
            while True:
                for event in self.events[seen:]:
                    if check(event):
                        return event
                seen = len(self.events)
                if self.task.done():
                    await self.task
                    raise AssertionError(f'stream ended: {self.events}')
                self._changed.clear()
                await self._changed.wait()

        return await asyncio.wait_for(wait(), TIMEOUT)

    async def close(self) -> None:
        self.requests.put_nowait(None)
        if not self.task.done():
            self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)


def _is_task(event: object) -> bool:
    return isinstance(event, Task)


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_forwarded_live_opening_declined_by_a_task_ending_fails_the_call(
    tmp_path: Path,
) -> None:
    """A forwarded opening message the task ended before taking fails the call."""
    agent_a, agent_b = _HoldingAgent(), _HoldingAgent()
    async with _replicas(tmp_path, agent_a, agent_b, work_queue='database') as (
        replica_a,
        replica_b,
    ):
        context = ServerCallContext()
        owner = _LiveCall(
            replica_a, StreamRequest(request=_send('start')), context
        )
        late: asyncio.Task[None] | None = None
        try:
            task_id = cast('Task', await owner.until(_is_task)).id
            await asyncio.wait_for(agent_a.holding.wait(), TIMEOUT)
            active = await replica_a._active_task_registry.get(task_id)  # noqa: SLF001
            assert active is not None
            admit_input = active.admit_input
            admitting = asyncio.Event()
            admit_gate = asyncio.Event()

            async def gated_admit_input(queued):  # noqa: ANN001, ANN202
                if queued.input.message.message_id == 'm-late':
                    admitting.set()
                    await admit_gate.wait()
                return await admit_input(queued)

            active.admit_input = gated_admit_input  # type: ignore[method-assign]

            async def open_late() -> None:
                async for _ in replica_b.on_send_live_message(
                    _queued_list(StreamRequest(request=_send('late', task_id))),
                    context,
                ):
                    pass

            late = asyncio.create_task(open_late())
            await asyncio.wait_for(admitting.wait(), TIMEOUT)
            # The task completes after replica B validated the opening.
            agent_a.gate.set()
            await asyncio.wait_for(owner.task, TIMEOUT)
            await asyncio.wait_for(active._is_finished.wait(), TIMEOUT)  # noqa: SLF001
            admit_gate.set()

            with pytest.raises(UnsupportedOperationError):
                await asyncio.wait_for(late, TIMEOUT)
            assert agent_a.seen == ['start']
            assert agent_b.seen == []
        finally:
            agent_a.gate.set()
            await owner.close()
            if late is not None:
                late.cancel()
                await asyncio.gather(late, return_exceptions=True)


class _ReadingAgent(AgentExecutor):
    """'ask' asks for input, 'finish' completes, 'read' reads until 'done'."""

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
        text_ = context.get_user_input()
        self.seen.append(text_)
        task = context.current_task
        if task is None:
            task = new_task_from_user_message(context.message)
            await event_queue.enqueue_event(task)
        updater = TaskUpdater(event_queue, task.id, task.context_id)
        if text_ == 'ask':
            await updater.requires_input()
            return
        await updater.start_work()
        if text_ == 'read':
            self.reading.set()
            async for item in context.inputs:
                got = item.message.parts[0].text
                self.seen.append(got)
                if got == 'done':
                    break
        await updater.complete()

    async def cancel(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        del context, event_queue


def _has_state(state: TaskState.ValueType) -> Callable[[object], bool]:
    def check(event: object) -> bool:
        return (
            isinstance(event, TaskStatusUpdateEvent)
            and event.status.state == state
        ) or (isinstance(event, Task) and event.status.state == state)

    return check


async def _working_on_a(
    replica_a: DefaultRequestHandlerV2,
    agent_a: _ReadingAgent,
    context: ServerCallContext,
) -> tuple[_LiveCall, str]:
    """Starts a task that keeps working on replica A until it reads 'done'."""
    owner = _LiveCall(replica_a, StreamRequest(request=_send('read')), context)
    task_id = cast('Task', await owner.until(_is_task)).id
    await asyncio.wait_for(agent_a.reading.wait(), TIMEOUT)
    return owner, task_id


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_live_opening_for_a_task_working_on_another_replica_fails(
    tmp_path: Path,
) -> None:
    """Without a shared work queue, a live opening cannot reach the owner."""
    agent_a, agent_b = _ReadingAgent(), _ReadingAgent()
    async with _replicas(tmp_path, agent_a, agent_b, work_queue=None) as (
        replica_a,
        replica_b,
    ):
        context = ServerCallContext()
        owner, task_id = await _working_on_a(replica_a, agent_a, context)
        try:
            with pytest.raises(
                UnsupportedOperationError, match='DatabaseWorkQueue'
            ):
                async for _ in replica_b.on_send_live_message(
                    _queued_list(StreamRequest(request=_send('done', task_id))),
                    context,
                ):
                    pass
            assert agent_b.seen == []
            assert await replica_b._active_task_registry.get(task_id) is None  # noqa: SLF001

            owner.requests.put_nowait(StreamRequest(request=_send('done')))
            await owner.until(_has_state(TaskState.TASK_STATE_COMPLETED))
            assert agent_a.seen == ['read', 'done']
            assert agent_b.seen == []
        finally:
            await owner.close()


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_live_followup_for_a_task_working_on_another_replica_fails(
    tmp_path: Path,
) -> None:
    """The follow-up gets a StreamError and the stream keeps the task's events."""
    agent_a, agent_b = _ReadingAgent(), _ReadingAgent()
    async with _replicas(tmp_path, agent_a, agent_b, work_queue=None) as (
        replica_a,
        replica_b,
    ):
        context = ServerCallContext()
        owner, task_id = await _working_on_a(replica_a, agent_a, context)
        watcher = _LiveCall(
            replica_b,
            StreamRequest(subscribe=SubscribeToTaskRequest(id=task_id)),
            context,
        )
        plain: list[object] = []

        async def subscribe_plainly() -> None:
            async for event in replica_b.on_subscribe_to_task(
                SubscribeToTaskRequest(id=task_id), context
            ):
                plain.append(event)

        plain_task: asyncio.Task[None] | None = None
        try:
            await watcher.until(_is_task)
            plain_task = asyncio.create_task(subscribe_plainly())
            watcher.requests.put_nowait(
                StreamRequest(request=_send('done', task_id))
            )
            error = cast(
                'StreamError',
                await watcher.until(lambda e: isinstance(e, StreamError)),
            )
            assert error.code == 'FAILED_PRECONDITION'
            assert error.reference_id == 'm-done'
            assert 'DatabaseWorkQueue' in error.message
            assert agent_b.seen == []

            owner.requests.put_nowait(StreamRequest(request=_send('done')))
            await watcher.until(_has_state(TaskState.TASK_STATE_COMPLETED))
            await asyncio.wait_for(watcher.task, TIMEOUT)
            await asyncio.wait_for(plain_task, TIMEOUT)
            assert _has_state(TaskState.TASK_STATE_COMPLETED)(plain[-1])
            assert agent_a.seen == ['read', 'done']
            assert agent_b.seen == []
        finally:
            await watcher.close()
            await owner.close()
            if plain_task is not None and not plain_task.done():
                plain_task.cancel()
                await asyncio.gather(plain_task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_live_opening_resumes_a_parked_task_without_a_shared_queue(
    tmp_path: Path,
) -> None:
    """A task waiting for input runs its next turn on the replica asked."""
    agent_a, agent_b = _ReadingAgent(), _ReadingAgent()
    async with _replicas(tmp_path, agent_a, agent_b, work_queue=None) as (
        replica_a,
        replica_b,
    ):
        context = ServerCallContext()
        task = await replica_a.on_message_send(_send('ask'), context)
        assert isinstance(task, Task)
        assert task.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
        call = _LiveCall(
            replica_b, StreamRequest(request=_send('finish', task.id)), context
        )
        try:
            await call.until(_has_state(TaskState.TASK_STATE_COMPLETED))
            await asyncio.wait_for(call.task, TIMEOUT)
            assert agent_a.seen == ['ask']
            assert agent_b.seen == ['finish']
        finally:
            await call.close()


@pytest.mark.asyncio
@pytest.mark.timeout(60)
@pytest.mark.parametrize(
    ('work_queue', 'event_stream'),
    [
        pytest.param('memory', True, id='caller_work_queue'),
        pytest.param(None, False, id='no_event_stream'),
    ],
)
async def test_live_opening_for_a_working_task_is_taken_locally(
    tmp_path: Path,
    work_queue: Literal['memory'] | None,
    event_stream: bool,
) -> None:
    """With a caller's work queue or no event stream, nothing is rejected."""
    agent_a, agent_b = _ReadingAgent(), _ReadingAgent()
    async with _replicas(
        tmp_path,
        agent_a,
        agent_b,
        work_queue=work_queue,
        event_stream=event_stream,
    ) as (replica_a, replica_b):
        context = ServerCallContext()
        owner, task_id = await _working_on_a(replica_a, agent_a, context)
        call = _LiveCall(
            replica_b, StreamRequest(request=_send('finish', task_id)), context
        )
        try:
            await call.until(_has_state(TaskState.TASK_STATE_COMPLETED))
            assert agent_b.seen == ['finish']
        finally:
            await call.close()
            owner.requests.put_nowait(StreamRequest(request=_send('done')))
            await owner.close()


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_single_process_attach_live_cleans_up_active_task() -> None:
    """Attaching a live stream to an idle task in single-process mode cleans up."""
    handler = DefaultRequestHandlerV2(
        agent_executor=_AskThenFinishAgent(),
        task_store=InMemoryTaskStore(),
        agent_card=_agent_card(),
    )
    context = ServerCallContext()
    try:
        task = cast(
            'Task', await handler.on_message_send(_send('ask'), context)
        )
        deadline = asyncio.get_running_loop().time() + TIMEOUT
        while await handler._active_task_registry.get(task.id) is not None:  # noqa: SLF001
            assert asyncio.get_running_loop().time() < deadline
            await asyncio.sleep(0.01)

        requests: asyncio.Queue[StreamRequest | None] = asyncio.Queue()
        requests.put_nowait(
            StreamRequest(subscribe=SubscribeToTaskRequest(id=task.id))
        )
        pending_users_after_attach: int | None = None
        async for ev in handler.on_send_live_message(
            _queued(requests), context
        ):
            if isinstance(ev, Task):
                active = await handler._active_task_registry.get(task.id)  # noqa: SLF001
                assert active is not None
                pending_users_after_attach = active._pending_users  # noqa: SLF001
                requests.put_nowait(
                    StreamRequest(request=_send('finish', task.id))
                )
        requests.put_nowait(None)

        assert pending_users_after_attach == 0
        deadline = asyncio.get_running_loop().time() + 1.0
        while await handler._active_task_registry.get(task.id) is not None:  # noqa: SLF001
            if asyncio.get_running_loop().time() >= deadline:
                break
            await asyncio.sleep(0.01)
        assert await handler._active_task_registry.get(task.id) is None  # noqa: SLF001
    finally:
        await handler.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_single_process_attach_live_releases_when_idle_after_disconnect() -> (
    None
):
    """Disconnecting a single-process live subscribe releases the idle task."""
    handler = DefaultRequestHandlerV2(
        agent_executor=_AskThenFinishAgent(),
        task_store=InMemoryTaskStore(),
        agent_card=_agent_card(),
    )
    context = ServerCallContext()
    try:
        task = cast(
            'Task', await handler.on_message_send(_send('ask'), context)
        )
        deadline = asyncio.get_running_loop().time() + TIMEOUT
        while await handler._active_task_registry.get(task.id) is not None:  # noqa: SLF001
            assert asyncio.get_running_loop().time() < deadline
            await asyncio.sleep(0.01)

        requests: asyncio.Queue[StreamRequest | None] = asyncio.Queue()
        requests.put_nowait(
            StreamRequest(subscribe=SubscribeToTaskRequest(id=task.id))
        )
        stream = handler.on_send_live_message(_queued(requests), context)
        first = await anext(stream)
        assert isinstance(first, Task)
        await stream.aclose()
        requests.put_nowait(None)

        deadline = asyncio.get_running_loop().time() + 1.0
        while await handler._active_task_registry.get(task.id) is not None:  # noqa: SLF001
            if asyncio.get_running_loop().time() >= deadline:
                break
            await asyncio.sleep(0.01)
        assert await handler._active_task_registry.get(task.id) is None  # noqa: SLF001
    finally:
        await handler.aclose()


class _PublishingEventStream(TaskEventStream):
    """In-memory TaskEventStream implementing publish(), as non-DB backends do."""

    def __init__(self) -> None:
        self._events: dict[str, list[VersionedEvent]] = {}
        self._queues: dict[str, list[asyncio.Queue[VersionedEvent]]] = {}

    async def publish(
        self,
        task_id: str,
        event: VersionedEvent,
        context: ServerCallContext | None = None,
    ) -> None:
        del context
        self._events.setdefault(task_id, []).append(event)
        for q in list(self._queues.get(task_id, [])):
            await q.put(event)

    async def subscribe(  # type: ignore[override]
        self,
        task_id: str,
        *,
        after: TaskVersion,
        context: ServerCallContext | None = None,
    ) -> AsyncGenerator[VersionedEvent, None]:
        del context
        q: asyncio.Queue[VersionedEvent] = asyncio.Queue()
        self._queues.setdefault(task_id, []).append(q)
        try:
            for ev in list(self._events.get(task_id, [])):
                if after.is_missing or ev.version.is_after(after):
                    yield ev
            while True:
                ev = await q.get()
                if after.is_missing or ev.version.is_after(after):
                    yield ev
        finally:
            self._queues.get(task_id, []).remove(q)

    async def destroy(self, task_id: str) -> None:
        self._events.pop(task_id, None)


class _TwoTurnTaskEmittingAgent(AgentExecutor):
    """Turn 1 creates a Task and pauses for input; Turn 2 re-emits it and completes."""

    @property
    def supports_live_input(self) -> bool:
        return True

    async def execute(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        assert context.message is not None
        updater = TaskUpdater(
            event_queue,
            cast('str', context.task_id),
            cast('str', context.context_id),
        )
        if context.current_task is None:
            await event_queue.enqueue_event(
                new_task_from_user_message(context.message)
            )
            await updater.requires_input()
        else:
            await event_queue.enqueue_event(context.current_task)
            await updater.complete()

    async def cancel(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        del context, event_queue


async def _run_two_turn_history_zero_live(
    handler: DefaultRequestHandlerV2,
) -> list[Task]:
    requests: asyncio.Queue[StreamRequest | None] = asyncio.Queue()
    opening = _send('turn-1')
    opening.configuration.CopyFrom(SendMessageConfiguration(history_length=0))
    requests.put_nowait(StreamRequest(request=opening))

    tasks_seen: list[Task] = []
    sent_followup = False
    async for ev in handler.on_send_live_message(
        _queued(requests), ServerCallContext()
    ):
        if isinstance(ev, Task):
            tasks_seen.append(ev)
        if (
            not sent_followup
            and isinstance(ev, TaskStatusUpdateEvent)
            and ev.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
        ):
            sent_followup = True
            requests.put_nowait(
                StreamRequest(request=_send('turn-2', tasks_seen[0].id))
            )
    requests.put_nowait(None)
    return tasks_seen


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_forwarded_live_new_task_shapes_only_opening_task(
    tmp_path: Path,
) -> None:
    """Opening history_length shapes only the opening Task on forwarded live streams."""
    dsn = f'sqlite+aiosqlite:///{tmp_path / "fwd_opening_shape.db"}'
    engine_a = _make_engine(dsn)
    engine_b = _make_engine(dsn)
    try:
        async with engine_a.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        stream = _PublishingEventStream()
        card = _agent_card()
        store_a = VersionedDatabaseTaskStore(engine_a, create_table=False)
        store_b = VersionedDatabaseTaskStore(engine_b, create_table=False)
        wq_a = DatabaseWorkQueue(
            engine_a,
            replica_name='shape-a',
            create_table=False,
            poll_interval=0.02,
        )
        wq_b = DatabaseWorkQueue(
            engine_b,
            replica_name='shape-b',
            create_table=False,
            poll_interval=0.02,
        )
        fwd_task_id = 'fwd-shape-task'
        handler_a = DefaultRequestHandlerV2(
            agent_executor=_TwoTurnTaskEmittingAgent(),
            task_store=store_a,
            agent_card=card,
            event_stream=stream,
            work_queue=wq_a,
        )
        handler_b = DefaultRequestHandlerV2(
            agent_executor=_TwoTurnTaskEmittingAgent(),
            task_store=store_b,
            agent_card=card,
            event_stream=stream,
            work_queue=wq_b,
            request_context_builder=SimpleRequestContextBuilder(
                task_id_generator=_FixedTaskId(fwd_task_id)
            ),
        )
        await wq_a.start()
        await wq_b.start()
        claim = None
        try:
            local_tasks = await asyncio.wait_for(
                _run_two_turn_history_zero_live(handler_a), TIMEOUT
            )
            ctx = ServerCallContext()
            claim = await wq_a._claim_mgr.claim(  # noqa: SLF001
                fwd_task_id,
                wq_a._codec.encode(ctx),  # noqa: SLF001
            )
            assert claim is not None
            forwarded_tasks = await asyncio.wait_for(
                _run_two_turn_history_zero_live(handler_b), TIMEOUT
            )
        finally:
            if claim is not None:
                with contextlib.suppress(Exception):
                    await claim.unreserve()
            await handler_b.aclose()
            await handler_a.aclose()

        assert len(local_tasks) == 2
        assert len(forwarded_tasks) == 2
        assert list(local_tasks[0].history) == []
        assert list(forwarded_tasks[0].history) == []
        assert len(local_tasks[1].history) == 2
        assert len(forwarded_tasks[1].history) == 2
    finally:
        await engine_a.dispose()
        await engine_b.dispose()


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_http_input_through_another_replica_reaches_the_running_agent(
    tmp_path: Path,
) -> None:
    """A follow-up call to replica B is delivered to the agent running on A."""
    agent_a, agent_b = _ReadingAgent(), _ReadingAgent()
    async with _replicas(tmp_path, agent_a, agent_b, work_queue='database') as (
        replica_a,
        replica_b,
    ):
        context = ServerCallContext()
        owner, task_id = await _working_on_a(replica_a, agent_a, context)
        app = Starlette(routes=create_rest_routes(request_handler=replica_b))
        try:
            async with httpx_lib.AsyncClient(
                transport=httpx_lib.ASGITransport(app=app),
                base_url='http://replica-b',
                headers={
                    constants.VERSION_HEADER: (
                        constants.PROTOCOL_VERSION_CURRENT
                    )
                },
                timeout=TIMEOUT,
            ) as http:

                async def send(text_: str) -> StreamResponse:
                    response = await http.post(
                        '/message:live',
                        json=MessageToDict(
                            StreamRequest(request=_send(text_, task_id))
                        ),
                    )
                    assert response.status_code == 200, response.text
                    return ParseDict(response.json(), StreamResponse())

                hello = await send('hello')
                assert hello.task.id == task_id
                assert 'm-hello' in [m.message_id for m in hello.task.history]
                done = await send('done')
                assert done.task.id == task_id
            await owner.until(_has_state(TaskState.TASK_STATE_COMPLETED))
            assert agent_a.seen == ['read', 'hello', 'done']
            assert agent_b.seen == []
        finally:
            await owner.close()
