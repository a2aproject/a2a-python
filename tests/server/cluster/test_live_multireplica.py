"""SendLiveMessage across two replicas sharing a database."""

import asyncio
import contextlib
import warnings

from collections.abc import AsyncGenerator, AsyncIterator, Callable
from pathlib import Path
from typing import Any, Literal, cast

import pytest

from a2a.helpers.proto_helpers import new_task_from_user_message
from a2a.server.agent_execution import (
    AgentExecutor,
    RequestContext,
    SimpleRequestContextBuilder,
)
from a2a.server.cluster import (
    ConcurrentTaskModificationError,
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
from a2a.server.tasks import InMemoryTaskStore, TaskUpdater
from a2a.types.a2a_pb2 import (
    AgentCapabilities,
    AgentCard,
    Artifact,
    Message,
    Part,
    Role,
    SendMessageConfiguration,
    SendMessageRequest,
    StreamError,
    StreamRequest,
    SubscribeToTaskRequest,
    Task,
    TaskArtifactUpdateEvent,
    TaskMessageUpdateEvent,
    TaskState,
    TaskStatusUpdateEvent,
    TaskView,
)
from a2a.utils.errors import (
    TaskGenerationMismatchError,
    UnavailableError,
    UnsupportedOperationError,
)
from sqlalchemy import event as sa_event, text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine


TIMEOUT = 15


def _agent_card(*, user_artifacts: bool = False) -> AgentCard:
    return AgentCard(
        name='live-multireplica',
        capabilities=AgentCapabilities(
            streaming=True, user_artifacts=user_artifacts
        ),
    )


def _artifact_update(
    artifact_id: str,
    text_: str,
    *,
    task_id: str = '',
    append: bool = False,
) -> TaskArtifactUpdateEvent:
    return TaskArtifactUpdateEvent(
        task_id=task_id,
        append=append,
        artifact=Artifact(artifact_id=artifact_id, parts=[Part(text=text_)]),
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
            event = versioned.event
            if not isinstance(event, Message):
                event.generation = 7
            if isinstance(event, Task):
                event.created_at.FromSeconds(1_000)
                event.timeline.add(generation=7)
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
    task_id = 'forwarded-live-untracked'
    agent_a, agent_b = _AskThenFinishAgent(), _AskThenFinishAgent()
    async with _replicas(
        tmp_path,
        agent_a,
        agent_b,
        work_queue='database',
        task_id_b=task_id,
        drop_generation=True,
        event_stream_b=lambda engine: _GenerationStampingStream(
            engine=engine, create_table=False, poll_interval_s=0.02
        ),
        claim_on_a=task_id,
    ) as (_, replica_b):
        assert not cast(
            'VersionedDatabaseTaskStore', replica_b.task_store
        ).tracks_generations
        requests: asyncio.Queue[StreamRequest | None] = asyncio.Queue()
        requests.put_nowait(StreamRequest(request=_send('start')))
        events: list[object] = []

        async def run() -> None:
            async for event in replica_b.on_send_live_message(
                _queued(requests), ServerCallContext()
            ):
                events.append(event)
                if (
                    isinstance(event, TaskStatusUpdateEvent)
                    and event.status.state
                    == TaskState.TASK_STATE_INPUT_REQUIRED
                ):
                    requests.put_nowait(StreamRequest(request=_send('finish')))
            requests.put_nowait(None)

        await asyncio.wait_for(run(), TIMEOUT)

        assert agent_a.seen == ['start', 'finish']
        assert agent_b.seen == []
        assert isinstance(events[0], Task)
        assert events[0].id == task_id
        assert (
            events[-1].status.state  # type: ignore[attr-defined]
            == TaskState.TASK_STATE_COMPLETED
        )
        assert [e.generation for e in events] == [0] * len(events)  # type: ignore[attr-defined]
        for event in events:
            if isinstance(event, Task):
                assert not event.timeline
                assert not event.HasField('created_at')


class _HoldingAgent(AgentExecutor):
    """Works until `gate` opens, then completes the task."""

    def __init__(self, *, live_input: bool = True) -> None:
        self._live_input = live_input
        self.seen: list[str] = []
        self.holding = asyncio.Event()
        self.gate = asyncio.Event()

    @property
    def supports_live_input(self) -> bool:
        return self._live_input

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
    work_queue: Literal['database', 'memory'] | None = 'database',
    event_stream: bool | TaskEventStream = True,
    user_artifacts: bool = False,
    task_id_b: str | None = None,
    drop_generation: bool = False,
    event_stream_b: Callable[[AsyncEngine], TaskEventStream] | None = None,
    claim_on_a: str | None = None,
    fail_artifacts_a: set[str] | None = None,
) -> AsyncIterator[tuple[DefaultRequestHandlerV2, DefaultRequestHandlerV2]]:
    """Two live replicas sharing a SQLite database.

    `work_queue` is a shared `DatabaseWorkQueue`, an `InMemoryWorkQueue`
    passed by the caller, or None for the handler's own default queue.
    """
    dsn = f'sqlite+aiosqlite:///{tmp_path / "replicas.db"}'
    engines = [_make_engine(dsn), _make_engine(dsn)]
    replicas: list[DefaultRequestHandlerV2] = []
    queue_a: DatabaseWorkQueue | None = None
    claim = None
    try:
        async with engines[0].begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            if drop_generation:
                await conn.execute(
                    text('ALTER TABLE tasks DROP COLUMN generation')
                )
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
                if name == 'a':
                    queue_a = queue
            elif work_queue == 'memory':
                queue = InMemoryWorkQueue()
            store = VersionedDatabaseTaskStore(
                engine=engine, create_table=False
            )
            if drop_generation and name == 'b':
                await store.initialize()
            if name == 'a' and fail_artifacts_a is not None:
                orig_save = store.save

                async def _flaky_save(
                    task: Task,
                    *,
                    event: Any,
                    prev: Task | None,
                    prev_version: Any,
                    context: ServerCallContext,
                    _orig: Any = orig_save,
                    _fail: set[str] = fail_artifacts_a,
                ) -> Any:
                    if (
                        isinstance(event, TaskArtifactUpdateEvent)
                        and event.artifact.artifact_id in _fail
                    ):
                        raise ConcurrentTaskModificationError('injected')
                    return await _orig(
                        task,
                        event=event,
                        prev=prev,
                        prev_version=prev_version,
                        context=context,
                    )

                store.save = _flaky_save
            stream: TaskEventStream | None = None
            if name == 'b' and event_stream_b is not None:
                stream = event_stream_b(engine)
            elif isinstance(event_stream, TaskEventStream):
                stream = event_stream
            elif event_stream:
                stream = DatabaseTaskEventStream(
                    engine=engine,
                    create_table=False,
                    poll_interval_s=0.02,
                )
            builder = (
                SimpleRequestContextBuilder(
                    task_id_generator=_FixedTaskId(task_id_b)
                )
                if name == 'b' and task_id_b is not None
                else None
            )
            with warnings.catch_warnings():
                # Warns about a missing shared work queue or event stream.
                warnings.simplefilter('ignore', UserWarning)
                replica = DefaultRequestHandlerV2(
                    agent_executor=agent,
                    task_store=store,
                    agent_card=_agent_card(user_artifacts=user_artifacts),
                    event_stream=stream,
                    work_queue=queue,
                    request_context_builder=builder,
                )
            replicas.append(replica)
            if isinstance(queue, DatabaseWorkQueue):
                await queue.start()
        if claim_on_a is not None:
            assert queue_a is not None
            claim = await queue_a._claim_mgr.claim(
                claim_on_a,
                queue_a._codec.encode(ServerCallContext()),
            )
            assert claim is not None
        yield replicas[0], replicas[1]
    finally:
        if claim is not None:
            with contextlib.suppress(Exception):
                await claim.unreserve()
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
        self.seen_artifacts: list[list[str]] = []
        self.reading = asyncio.Event()

    async def execute(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        task = context.current_task
        if task is None:
            assert context.message is not None
            task = new_task_from_user_message(context.message)
            await event_queue.enqueue_event(task)
        text_ = context.get_user_input()
        self.seen.append(text_)
        updater = TaskUpdater(event_queue, task.id, task.context_id)
        if text_ == 'ask':
            await updater.requires_input()
            return
        await updater.start_work()
        if text_ == 'read':
            self.reading.set()
            async for item in context.inputs:
                got = item.message.parts[0].text if item.message else ''
                self.seen.append(got)
                self.seen_artifacts.append(
                    [u.artifact.artifact_id for u in item.artifact_updates]
                )
                if got == 'pause':
                    await updater.requires_input()
                    return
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
        try:
            await watcher.until(_is_task)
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
            assert agent_a.seen == ['read', 'done']
            assert agent_b.seen == []
        finally:
            await watcher.close()
            await owner.close()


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


async def _wait_evicted(
    handler: DefaultRequestHandlerV2, task_id: str, timeout: float = TIMEOUT
) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while await handler._active_task_registry.get(task_id) is not None:
        if asyncio.get_running_loop().time() >= deadline:
            break
        await asyncio.sleep(0.01)
    assert await handler._active_task_registry.get(task_id) is None


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize('action', ['finish', 'disconnect'])
async def test_single_process_attach_live_cleans_up_active_task(
    action: Literal['finish', 'disconnect'],
) -> None:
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
        await _wait_evicted(handler, task.id)

        requests: asyncio.Queue[StreamRequest | None] = asyncio.Queue()
        requests.put_nowait(
            StreamRequest(subscribe=SubscribeToTaskRequest(id=task.id))
        )
        stream = handler.on_send_live_message(_queued(requests), context)
        if action == 'finish':
            async for ev in stream:
                if isinstance(ev, Task):
                    assert (
                        await handler._active_task_registry.get(task.id)
                        is not None
                    )
                    requests.put_nowait(
                        StreamRequest(request=_send('finish', task.id))
                    )
        else:
            first = await anext(stream)
            assert isinstance(first, Task)
            await stream.aclose()
        requests.put_nowait(None)

        await _wait_evicted(handler, task.id, timeout=1.0)
    finally:
        await handler.aclose()


class _PublishingEventStream(TaskEventStream):
    """In-memory TaskEventStream implementing publish() with replay."""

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
    fwd_task_id = 'fwd-shape-task'
    async with _replicas(
        tmp_path,
        _TwoTurnTaskEmittingAgent(),
        _TwoTurnTaskEmittingAgent(),
        work_queue='database',
        event_stream=_PublishingEventStream(),
        task_id_b=fwd_task_id,
        claim_on_a=fwd_task_id,
    ) as (_, handler_b):
        forwarded_tasks = await asyncio.wait_for(
            _run_two_turn_history_zero_live(handler_b), TIMEOUT
        )
    assert len(forwarded_tasks) == 2
    assert list(forwarded_tasks[0].history) == []
    assert len(forwarded_tasks[1].history) == 2


async def _collect_rest(
    stream: AsyncGenerator[object, None],
) -> list[object]:
    async with contextlib.aclosing(stream):
        return [event async for event in stream]


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_http_opening_for_existing_task_through_another_replica_opens_stream(
    tmp_path: Path,
) -> None:
    """A forwarded single-request live opening on replica B opens a stream until completion."""
    agent_a, agent_b = _ReadingAgent(), _ReadingAgent()
    async with _replicas(tmp_path, agent_a, agent_b, work_queue='database') as (
        replica_a,
        replica_b,
    ):
        context = ServerCallContext()
        owner, task_id = await _working_on_a(replica_a, agent_a, context)
        try:
            events: list[object] = []
            sent_done = False

            async def consume() -> None:
                nonlocal sent_done
                stream = replica_b.on_open_live_stream(
                    StreamRequest(request=_send('hello', task_id)), context
                )
                async with contextlib.aclosing(stream):
                    async for event in stream:
                        events.append(event)
                        if not sent_done and isinstance(event, Task):
                            sent_done = True
                            done_req = _send('done', task_id)
                            done_req.configuration.return_immediately = True
                            await replica_b.on_message_send(done_req, context)

            await asyncio.wait_for(consume(), TIMEOUT)

            assert isinstance(events[0], Task)
            assert events[0].id == task_id
            assert 'm-hello' in [m.message_id for m in events[0].history]
            assert not any(isinstance(e, StreamError) for e in events)
            assert isinstance(events[-1], TaskStatusUpdateEvent)
            assert events[-1].status.state == TaskState.TASK_STATE_COMPLETED
            await owner.until(_has_state(TaskState.TASK_STATE_COMPLETED))
            assert agent_a.seen == ['read', 'hello', 'done']
            assert agent_b.seen == []
        finally:
            await owner.close()


@pytest.mark.asyncio
@pytest.mark.timeout(60)
@pytest.mark.parametrize(
    ('live_input', 'stale_gen', 'exc_type'),
    [
        pytest.param(True, True, TaskGenerationMismatchError, id='stale_gen'),
        pytest.param(False, False, UnavailableError, id='busy_non_live'),
    ],
)
async def test_http_declined_opening_through_another_replica_raises_error(
    tmp_path: Path,
    live_input: bool,
    stale_gen: bool,
    exc_type: type[Exception],
) -> None:
    """Declined forwarded live openings through replica B raise the ordinary error without a stream."""
    agent_a = _HoldingAgent(live_input=live_input)
    agent_b = _HoldingAgent(live_input=live_input)
    async with _replicas(tmp_path, agent_a, agent_b, work_queue='database') as (
        replica_a,
        replica_b,
    ):
        context = ServerCallContext()
        owner = _LiveCall(
            replica_a, StreamRequest(request=_send('start')), context
        )
        try:
            task_id = cast('Task', await owner.until(_is_task)).id
            await asyncio.wait_for(agent_a.holding.wait(), TIMEOUT)
            await owner.until(_has_state(TaskState.TASK_STATE_WORKING))
            req = _send('declined', task_id)
            expected_data: dict[str, str] | None = None
            if stale_gen:
                stored = await replica_a._versioned_store.get(task_id, context)
                assert stored is not None
                bad_gen = stored.task.generation + 10
                req.configuration.if_generation_match = bad_gen
                expected_data = {
                    'taskId': task_id,
                    'expectedGeneration': str(bad_gen),
                    'currentGeneration': str(stored.task.generation),
                }

            received: list[object] = []
            stream = replica_b.on_open_live_stream(
                StreamRequest(request=req), context
            )
            async with contextlib.aclosing(stream):
                with pytest.raises(exc_type) as exc_info:
                    async for event in stream:
                        received.append(event)
            assert received == []
            if expected_data is not None:
                assert (
                    cast('TaskGenerationMismatchError', exc_info.value).data
                    == expected_data
                )

            agent_a.gate.set()
            await owner.until(_has_state(TaskState.TASK_STATE_COMPLETED))
            after = await replica_a._versioned_store.get(task_id, context)
            assert after is not None
            assert 'm-declined' not in [
                m.message_id for m in after.task.history
            ]
            assert agent_a.seen == ['start']
            assert agent_b.seen == []
        finally:
            agent_a.gate.set()
            await owner.close()


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_forwarded_joined_send_unary_return_immediately_and_blocking(
    tmp_path: Path,
) -> None:
    """Forwarded unary SendMessage (returnImmediately and blocking) joins the running turn on A."""
    agent_a, agent_b = _ReadingAgent(), _ReadingAgent()
    async with _replicas(tmp_path, agent_a, agent_b, work_queue='database') as (
        replica_a,
        replica_b,
    ):
        context = ServerCallContext()
        owner, task_id = await _working_on_a(replica_a, agent_a, context)
        try:
            # 1. Forwarded unary returnImmediately returns while turn on A still runs.
            imm_req = _send('hello', task_id)
            imm_req.configuration.return_immediately = True
            imm_res = await asyncio.wait_for(
                replica_b.on_message_send(imm_req, context), TIMEOUT
            )
            assert isinstance(imm_res, Task)
            assert imm_res.id == task_id
            assert imm_res.status.state == TaskState.TASK_STATE_WORKING
            assert 'm-hello' in [m.message_id for m in imm_res.history]

            # 2. Forwarded unary blocking waits until the turn that took 'done' completes.
            done_res = await asyncio.wait_for(
                replica_b.on_message_send(_send('done', task_id), context),
                TIMEOUT,
            )
            assert isinstance(done_res, Task)
            assert done_res.status.state == TaskState.TASK_STATE_COMPLETED
            assert [m.parts[0].text for m in done_res.history] == [
                'read',
                'hello',
                'done',
            ]

            await owner.until(_has_state(TaskState.TASK_STATE_COMPLETED))
            assert agent_a.seen == ['read', 'hello', 'done']
            assert agent_b.seen == []
        finally:
            await owner.close()


@pytest.mark.asyncio
@pytest.mark.timeout(60)
@pytest.mark.parametrize(
    ('version', 'is_1_1'),
    [
        pytest.param('1.0', False, id='1.0'),
        pytest.param('1.1', True, id='1.1'),
    ],
)
async def test_forwarded_joined_send_streaming_and_decline(
    tmp_path: Path, version: str, is_1_1: bool
) -> None:
    """Forwarded streaming joined send filters message updates and stream end (including duplicates) by caller version; declines raise errors."""
    agent_a, agent_b = _ReadingAgent(), _ReadingAgent()
    async with _replicas(tmp_path, agent_a, agent_b, work_queue='database') as (
        replica_a,
        replica_b,
    ):
        context = ServerCallContext()
        caller_context = ServerCallContext(protocol_version=version)
        owner, task_id = await _working_on_a(replica_a, agent_a, context)
        bg_tasks: list[asyncio.Task[list[object]]] = []
        try:
            await owner.until(_has_state(TaskState.TASK_STATE_WORKING))
            if not is_1_1:
                stored = await replica_a._versioned_store.get(task_id, context)
                assert stored is not None
                stale_gen = stored.task.generation + 10
                expected_data = {
                    'taskId': task_id,
                    'expectedGeneration': str(stale_gen),
                    'currentGeneration': str(stored.task.generation),
                }

                # Decline on forwarded unary and streaming calls: nothing saved.
                bad_unary = _send('bad-unary', task_id)
                bad_unary.configuration.if_generation_match = stale_gen
                with pytest.raises(TaskGenerationMismatchError) as unary_exc:
                    await asyncio.wait_for(
                        replica_b.on_message_send(bad_unary, caller_context),
                        TIMEOUT,
                    )
                assert unary_exc.value.data == expected_data

                bad_stream_req = _send('bad-stream', task_id)
                bad_stream_req.configuration.if_generation_match = stale_gen
                bad_stream = replica_b.on_message_send_stream(
                    bad_stream_req, caller_context
                )
                async with contextlib.aclosing(bad_stream):
                    with pytest.raises(
                        TaskGenerationMismatchError
                    ) as stream_exc:
                        await asyncio.wait_for(anext(bad_stream), TIMEOUT)
                assert stream_exc.value.data == expected_data

                after_declines = await replica_a._versioned_store.get(
                    task_id, context
                )
                assert after_declines is not None
                assert [
                    m.parts[0].text for m in after_declines.task.history
                ] == ['read']

            # Duplicate message_id on forwarded streaming: ends right after
            # opening Task on 1.0; stays open until terminal on 1.1.
            dup_stream = replica_b.on_message_send_stream(
                _send('read', task_id), caller_context
            )
            dup_first = await asyncio.wait_for(anext(dup_stream), TIMEOUT)
            assert isinstance(dup_first, Task)
            assert [m.message_id for m in dup_first.history] == ['m-read']

            dup_tail_task = asyncio.create_task(_collect_rest(dup_stream))
            bg_tasks.append(dup_tail_task)
            if not is_1_1:
                assert await asyncio.wait_for(dup_tail_task, TIMEOUT) == []
            else:
                await asyncio.wait({dup_tail_task}, timeout=0.2)
                assert not dup_tail_task.done()

            # Forwarded streaming joined send: opening Task (shaped) then shared log events.
            stream_req = _send('stream-mid', task_id)
            stream_req.configuration.history_length = 1
            stream = replica_b.on_message_send_stream(
                stream_req, caller_context
            )
            first = await asyncio.wait_for(anext(stream), TIMEOUT)
            assert isinstance(first, Task)
            assert first.id == task_id
            assert [m.parts[0].text for m in first.history] == ['stream-mid']

            tail_task = asyncio.create_task(_collect_rest(stream))
            bg_tasks.append(tail_task)

            # Pause turn 1 at INPUT_REQUIRED with a second forwarded send.
            pause_req = _send('pause', task_id)
            pause_req.configuration.return_immediately = True
            await asyncio.wait_for(
                replica_b.on_message_send(pause_req, context), TIMEOUT
            )
            await owner.until(_has_state(TaskState.TASK_STATE_INPUT_REQUIRED))

            if not is_1_1:
                tail = await asyncio.wait_for(tail_task, TIMEOUT)
                assert tail
                assert not any(
                    isinstance(e, TaskMessageUpdateEvent) for e in tail
                )
                assert isinstance(tail[-1], TaskStatusUpdateEvent)
                assert (
                    tail[-1].status.state == TaskState.TASK_STATE_INPUT_REQUIRED
                )
                await asyncio.wait_for(
                    replica_b.on_message_send(
                        _send('finish', task_id), context
                    ),
                    TIMEOUT,
                )
            else:
                # 1.1 streams (both joined and duplicate) stay open at INPUT_REQUIRED.
                await asyncio.wait({tail_task, dup_tail_task}, timeout=0.2)
                assert not tail_task.done()
                assert not dup_tail_task.done()

                await asyncio.wait_for(
                    replica_b.on_message_send(
                        _send('finish', task_id), context
                    ),
                    TIMEOUT,
                )
                tail = await asyncio.wait_for(tail_task, TIMEOUT)
                dup_tail = await asyncio.wait_for(dup_tail_task, TIMEOUT)

                updates = [
                    e for e in tail if isinstance(e, TaskMessageUpdateEvent)
                ]
                assert [u.message.parts[0].text for u in updates] == [
                    'pause',
                    'finish',
                ]
                assert updates[0].generation > first.generation
                assert updates[0].HasField('timestamp')
                assert isinstance(tail[-1], TaskStatusUpdateEvent)
                assert tail[-1].status.state == TaskState.TASK_STATE_COMPLETED

                dup_updates = [
                    e for e in dup_tail if isinstance(e, TaskMessageUpdateEvent)
                ]
                assert [u.message.parts[0].text for u in dup_updates] == [
                    'stream-mid',
                    'pause',
                    'finish',
                ]
                assert isinstance(dup_tail[-1], TaskStatusUpdateEvent)
                assert (
                    dup_tail[-1].status.state == TaskState.TASK_STATE_COMPLETED
                )

            await owner.until(_has_state(TaskState.TASK_STATE_COMPLETED))
            assert agent_a.seen == ['read', 'stream-mid', 'pause', 'finish']
            assert agent_b.seen == []
        finally:
            for t in bg_tasks:
                if not t.done():
                    t.cancel()
                    await asyncio.gather(t, return_exceptions=True)
            await owner.close()


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_forwarded_new_task_opening_snapshot_includes_client_artifacts(
    tmp_path: Path,
) -> None:
    """A forwarded streaming new task opens with a Task containing client artifacts."""
    task_id = 'forwarded-new-art'
    agent_a, agent_b = _AskThenFinishAgent(), _AskThenFinishAgent()
    async with _replicas(
        tmp_path,
        agent_a,
        agent_b,
        work_queue='database',
        user_artifacts=True,
        task_id_b=task_id,
        claim_on_a=task_id,
    ) as (_, replica_b):
        context = ServerCallContext(protocol_version='1.1')
        opening_req = _send('finish')
        opening_req.artifact_updates.extend(
            [
                _artifact_update('init-1', 'one'),
                _artifact_update('init-1', 'two', append=True),
            ]
        )
        events = await asyncio.wait_for(
            _collect_rest(
                replica_b.on_message_send_stream(opening_req, context)
            ),
            TIMEOUT,
        )

    assert agent_b.seen == []
    assert events
    assert isinstance(events[0], Task)
    opening = events[0]
    assert opening.generation == 3
    assert [a.artifact_id for a in opening.artifacts] == ['init-1']
    assert opening.artifacts[0].role == Role.ROLE_USER
    assert [p.text for p in opening.artifacts[0].parts] == ['one', 'two']
    assert (
        opening.artifacts[0].start_generation,
        opening.artifacts[0].end_generation,
    ) == (2, 3)
    assert not any(isinstance(ev, TaskArtifactUpdateEvent) for ev in events)


@pytest.mark.asyncio
@pytest.mark.timeout(60)
@pytest.mark.parametrize(
    ('version', 'is_1_1'),
    [
        pytest.param('1.0', False, id='1.0'),
        pytest.param('1.1', True, id='1.1'),
    ],
)
async def test_forwarded_joined_send_artifacts_only_and_partial_save(
    tmp_path: Path, version: str, is_1_1: bool
) -> None:
    """Forwarded artifacts-only joined stream and forwarded partial-save joined stream match local rules for 1.0 and 1.1."""
    fail_art_id: set[str] = set()
    agent_a, agent_b = _ReadingAgent(), _ReadingAgent()
    async with _replicas(
        tmp_path,
        agent_a,
        agent_b,
        work_queue='database',
        user_artifacts=True,
        fail_artifacts_a=fail_art_id,
    ) as (replica_a, replica_b):
        context = ServerCallContext(protocol_version='1.1')
        caller_context = ServerCallContext(protocol_version=version)
        owner, task_id = await _working_on_a(replica_a, agent_a, context)
        tail_task: asyncio.Task[list[object]] | None = None
        try:
            await owner.until(_has_state(TaskState.TASK_STATE_WORKING))

            # 1. Forwarded partial save ends right after the partially saved Task on both 1.0 and 1.1.
            fail_art_id.add('fail-art')
            partial_req = _send('partial-msg', task_id)
            partial_req.configuration.history_length = 1
            partial_req.artifact_updates.append(
                _artifact_update('fail-art', 'lost', task_id=task_id)
            )
            p_events = await asyncio.wait_for(
                _collect_rest(
                    replica_b.on_message_send_stream(
                        partial_req, caller_context
                    )
                ),
                TIMEOUT,
            )
            assert len(p_events) == 1
            assert isinstance(p_events[0], Task)
            assert [m.parts[0].text for m in p_events[0].history] == [
                'partial-msg'
            ]
            assert p_events[0].artifacts == []
            fail_art_id.clear()

            # 2. Forwarded artifacts-only joined streaming send (no message).
            art_req = SendMessageRequest(
                artifact_updates=[
                    _artifact_update('fwd-art', 'v1', task_id=task_id)
                ]
            )
            stream = replica_b.on_message_send_stream(art_req, caller_context)
            first = await asyncio.wait_for(anext(stream), TIMEOUT)
            assert isinstance(first, Task)
            assert first.id == task_id
            assert [(a.artifact_id, a.role) for a in first.artifacts] == [
                ('fwd-art', Role.ROLE_USER)
            ]

            tail_task = asyncio.create_task(_collect_rest(stream))

            # Peer artifacts-only input reaches both 1.0 and 1.1.
            peer_art = SendMessageRequest(
                artifact_updates=[
                    _artifact_update('peer-art', 'v2', task_id=task_id)
                ],
                configuration=SendMessageConfiguration(return_immediately=True),
            )
            await asyncio.wait_for(
                replica_b.on_message_send(peer_art, context), TIMEOUT
            )
            pause_req = _send('pause', task_id)
            pause_req.configuration.return_immediately = True
            await asyncio.wait_for(
                replica_b.on_message_send(pause_req, context), TIMEOUT
            )
            await owner.until(_has_state(TaskState.TASK_STATE_INPUT_REQUIRED))

            if not is_1_1:
                tail = await asyncio.wait_for(tail_task, TIMEOUT)
                assert not any(
                    isinstance(e, TaskMessageUpdateEvent) for e in tail
                )
                expected_end = TaskState.TASK_STATE_INPUT_REQUIRED
                await asyncio.wait_for(
                    replica_b.on_message_send(
                        _send('finish', task_id), context
                    ),
                    TIMEOUT,
                )
            else:
                await asyncio.wait({tail_task}, timeout=0.2)
                assert not tail_task.done()
                await asyncio.wait_for(
                    replica_b.on_message_send(
                        _send('finish', task_id), context
                    ),
                    TIMEOUT,
                )
                tail = await asyncio.wait_for(tail_task, TIMEOUT)
                assert [
                    e.message.parts[0].text
                    for e in tail
                    if isinstance(e, TaskMessageUpdateEvent)
                ] == ['pause', 'finish']
                expected_end = TaskState.TASK_STATE_COMPLETED

            assert [
                e.artifact.artifact_id
                for e in tail
                if isinstance(e, TaskArtifactUpdateEvent)
            ] == ['peer-art']
            assert isinstance(tail[-1], TaskStatusUpdateEvent)
            assert tail[-1].status.state == expected_end

            await owner.until(_has_state(TaskState.TASK_STATE_COMPLETED))
            assert agent_a.seen == ['read', '', '', 'pause', 'finish']
            assert agent_a.seen_artifacts == [['fwd-art'], ['peer-art'], []]
            assert agent_b.seen == []
        finally:
            if tail_task is not None and not tail_task.done():
                tail_task.cancel()
                await asyncio.gather(tail_task, return_exceptions=True)
            await owner.close()


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_forwarded_joined_send_applies_task_view_summary(
    tmp_path: Path,
) -> None:
    """Forwarded joined sends (unary, stream, duplicate, partial save) apply `TASK_VIEW_SUMMARY`."""
    fail_art_id: set[str] = set()
    agent_a, agent_b = _ReadingAgent(), _ReadingAgent()
    async with _replicas(
        tmp_path,
        agent_a,
        agent_b,
        work_queue='database',
        user_artifacts=True,
        fail_artifacts_a=fail_art_id,
    ) as (replica_a, replica_b):
        ctx = ServerCallContext(protocol_version='1.1')
        owner, task_id = await _working_on_a(replica_a, agent_a, ctx)
        try:
            await owner.until(_has_state(TaskState.TASK_STATE_WORKING))
            seed_art = SendMessageRequest(
                artifact_updates=[
                    _artifact_update('seed-art', 'seed', task_id=task_id)
                ],
                configuration=SendMessageConfiguration(return_immediately=True),
            )
            await asyncio.wait_for(
                replica_b.on_message_send(seed_art, ctx), TIMEOUT
            )

            def _summary(
                text_: str, *, return_immediately: bool = False
            ) -> SendMessageRequest:
                req = _send(text_, task_id)
                req.configuration.task_view = TaskView.TASK_VIEW_SUMMARY
                if return_immediately:
                    req.configuration.return_immediately = True
                return req

            def _assert_summary(t: object) -> None:
                assert isinstance(t, Task)
                assert t.id == task_id
                assert not t.history
                assert not t.artifacts
                assert not t.timeline

            # 1. Forwarded unary returnImmediately.
            _assert_summary(
                await asyncio.wait_for(
                    replica_b.on_message_send(
                        _summary('imm', return_immediately=True), ctx
                    ),
                    TIMEOUT,
                )
            )

            # 2. Forwarded duplicate unary & streaming.
            dup_u = _summary('read')
            _assert_summary(
                await asyncio.wait_for(
                    replica_b.on_message_send(dup_u, ctx), TIMEOUT
                )
            )
            dup_s = replica_b.on_message_send_stream(dup_u, ctx)
            async with contextlib.aclosing(dup_s):
                _assert_summary(await asyncio.wait_for(anext(dup_s), TIMEOUT))

            # 3. Forwarded partial save unary & streaming.
            fail_art_id.add('lost-art')
            for idx, is_stream in enumerate((False, True)):
                p_req = _summary(f'partial-{idx}')
                p_req.artifact_updates.append(
                    _artifact_update('lost-art', 'lost', task_id=task_id)
                )
                if not is_stream:
                    _assert_summary(
                        await asyncio.wait_for(
                            replica_b.on_message_send(p_req, ctx), TIMEOUT
                        )
                    )
                else:
                    p_events = await asyncio.wait_for(
                        _collect_rest(
                            replica_b.on_message_send_stream(p_req, ctx)
                        ),
                        TIMEOUT,
                    )
                    assert len(p_events) == 1
                    _assert_summary(p_events[0])
            fail_art_id.clear()

            # 4 & 5. Forwarded streaming joined send + blocking unary completion.
            s_stream = replica_b.on_message_send_stream(
                _summary('stream-mid'), ctx
            )
            _assert_summary(await asyncio.wait_for(anext(s_stream), TIMEOUT))
            _assert_summary(
                await asyncio.wait_for(
                    replica_b.on_message_send(_summary('done'), ctx), TIMEOUT
                )
            )
            tail = await asyncio.wait_for(_collect_rest(s_stream), TIMEOUT)
            assert isinstance(tail[-1], TaskStatusUpdateEvent)
            assert tail[-1].status.state == TaskState.TASK_STATE_COMPLETED

            stored = await replica_a._versioned_store.get(task_id, ctx)
            assert stored is not None
            assert stored.task.history
            assert [a.artifact_id for a in stored.task.artifacts] == [
                'seed-art'
            ]
            assert stored.task.timeline
        finally:
            await owner.close()
