"""Task generation across replicas sharing one database.

Runs on file-backed SQLite always, and on PostgreSQL / MySQL when their DSNs
are set.
"""

import asyncio
import contextlib
import os

from collections.abc import AsyncGenerator

import pytest
import pytest_asyncio


pytest.importorskip('sqlalchemy', reason='Database tests require SQLAlchemy')

from a2a.helpers.proto_helpers import new_task_from_user_message
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.cluster import DatabaseTaskEventStream, DatabaseWorkQueue
from a2a.server.context import ServerCallContext
from a2a.server.events import EventQueue
from a2a.server.models import Base
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.tasks import DatabaseTaskStore, TaskUpdater
from a2a.types.a2a_pb2 import (
    AgentCapabilities,
    AgentCard,
    AgentInterface,
    AgentSkill,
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
from sqlalchemy.ext.asyncio import create_async_engine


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
    def __init__(self, dsn: str) -> None:
        self.agent_a = _GatedAgent()
        self.agent_b = _GatedAgent()
        self._engines = []
        self._queues: list[DatabaseWorkQueue] = []
        self.a = self._replica(dsn, self.agent_a, 'a')
        self.b = self._replica(dsn, self.agent_b, 'b')

    def _replica(
        self, dsn: str, agent: AgentExecutor, name: str
    ) -> DefaultRequestHandler:
        engine = create_async_engine(dsn)
        self._engines.append(engine)
        queue = DatabaseWorkQueue(
            engine=engine,
            replica_name=name,
            create_table=False,
            poll_interval=0.02,
            heartbeat_interval=0.2,
            liveness_timeout=1.0,
        )
        self._queues.append(queue)
        return DefaultRequestHandler(
            agent_executor=agent,
            task_store=DatabaseTaskStore(engine=engine, create_table=False),
            agent_card=AgentCard(
                name='Generation Multireplica Agent',
                description='Agent for multireplica generation tests.',
                version='1.0.0',
                supported_interfaces=[
                    AgentInterface(
                        url='http://localhost:8000',
                        protocol_binding='JSONRPC',
                        protocol_version='1.0',
                    )
                ],
                capabilities=AgentCapabilities(streaming=True),
                default_input_modes=['text/plain'],
                default_output_modes=['text/plain'],
                skills=[
                    AgentSkill(
                        id='gen-multi',
                        name='Gen Multi',
                        description='Multireplica generation test skill.',
                        tags=['test'],
                    )
                ],
            ),
            event_stream=DatabaseTaskEventStream(
                engine=engine, create_table=False, poll_interval_s=0.02
            ),
            work_queue=queue,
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
async def cluster(request, tmp_path) -> AsyncGenerator[_Cluster, None]:
    dsn = (
        f'sqlite+aiosqlite:///{tmp_path / "cluster.db"}'
        if request.param == 'sqlite'
        else request.param
    )
    engine = create_async_engine(dsn)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    c = _Cluster(dsn)
    await c.start()
    try:
        yield c
    finally:
        await c.aclose()
        with contextlib.suppress(Exception):
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.drop_all)
        await engine.dispose()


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


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_resume_on_other_replica_replays_without_snapshot(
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

    # The client saw everything up to the first status of turn 1.
    events = cluster.b.on_subscribe_to_task(
        SubscribeToTaskRequest(id=task.id, last_seen_generation=1),
        ServerCallContext(protocol_version='1.0'),
    )
    received: list = []

    async def consume() -> None:
        async for event in events:
            received.append(event)

    consumer = asyncio.create_task(consume())
    await asyncio.sleep(0.3)
    cluster.agent_a.release.set()
    await asyncio.wait_for(consumer, timeout=10)
    await follow_up

    # No snapshot first; the client message (generation 3) is not sent to
    # this 1.0 subscriber, which sees a one-step gap.
    assert not isinstance(received[0], Task)
    assert [_generation(e) for e in received] == [2, 4, 5, 6]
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

    async def consume() -> None:
        async for event in events:
            received.append(event)

    consumer = asyncio.create_task(consume())
    await asyncio.sleep(0.3)
    cluster.agent_a.release.set()
    await asyncio.wait_for(consumer, timeout=10)
    await follow_up

    # The client message is generation 3, so a 1.1 subscriber sees no gap.
    assert [e.generation for e in received] == [2, 3, 4, 5, 6]
    update = received[1]
    assert isinstance(update, TaskMessageUpdateEvent)
    assert update.message.message_id == 'm-2'
    assert update.HasField('timestamp')


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_resume_from_unknown_generation_falls_back_to_snapshot(
    cluster: _Cluster,
) -> None:
    task = await _start(cluster)
    events = cluster.b.on_subscribe_to_task(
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
    cluster: _Cluster,
) -> None:
    task = await _start(cluster)
    poll = asyncio.create_task(
        cluster.b.on_get_task(
            GetTaskRequest(id=task.id, current_generation=task.generation),
            ServerCallContext(),
        )
    )
    await asyncio.sleep(0.2)
    assert not poll.done()

    send = asyncio.create_task(
        cluster.a.on_message_send(
            SendMessageRequest(message=_message('m-2', task)),
            ServerCallContext(),
        )
    )
    result = await asyncio.wait_for(poll, timeout=5)
    assert result.generation > task.generation

    cluster.agent_a.release.set()
    await send


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_conditional_send_on_other_replica_sees_the_change(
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
        cluster.agent_a.release.set()
        await follow_up


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_remote_cancel_never_reuses_a_generation(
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

    # B read the task before A's WORKING write: its cancel is stale and must
    # re-read instead of overwriting.
    cancelled = await cluster.b.on_cancel_task(
        CancelTaskRequest(id=task.id), ServerCallContext()
    )
    cluster.agent_a.release.set()
    with contextlib.suppress(Exception):
        await asyncio.wait_for(follow_up, timeout=10)

    assert cancelled.status.state == TaskState.TASK_STATE_CANCELED
    stored = await cluster.a.on_get_task(
        GetTaskRequest(id=task.id), ServerCallContext()
    )
    assert stored.status.state == TaskState.TASK_STATE_CANCELED
    assert stored.generation == cancelled.generation

    events = cluster.b._event_stream.subscribe_after_generation(  # type: ignore[union-attr]  # noqa: SLF001
        task.id, after_generation=0, context=ServerCallContext()
    )
    generations: list[int] = []
    async with contextlib.aclosing(events):
        async for versioned in events:
            generations.append(versioned.event.generation)  # type: ignore[union-attr]
            if versioned.event.generation == stored.generation:  # type: ignore[union-attr]
                break
    assert generations == list(range(1, stored.generation + 1))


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


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_remote_cancel_wins_against_a_busy_writer(
    cluster: _Cluster,
) -> None:
    agent = _BusyAgent()
    cluster.a._active_task_registry._agent_executor = agent  # noqa: SLF001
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
    await asyncio.sleep(0.2)

    cancelled = await cluster.b.on_cancel_task(
        CancelTaskRequest(id=first.id), ServerCallContext()
    )
    assert cancelled.status.state == TaskState.TASK_STATE_CANCELED
    await asyncio.wait_for(drained, timeout=20)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_slow_subscriber_does_not_block_writes_after_remote_finish(
    cluster: _Cluster,
) -> None:
    """When another replica finishes the task, the local consumer waits for
    its subscribers to drain without holding the task's write lock."""
    task = await _start(cluster)
    follow_up = asyncio.create_task(
        cluster.a.on_message_send(
            SendMessageRequest(message=_message('m-2', task)),
            ServerCallContext(),
        )
    )
    await asyncio.wait_for(cluster.agent_a.working.wait(), timeout=10)

    # A subscriber on A that reads one event and then stalls.
    slow = cluster.a.on_subscribe_to_task(
        SubscribeToTaskRequest(id=task.id), ServerCallContext()
    )
    await asyncio.wait_for(anext(slow), timeout=5)

    # Simulate an out-of-band terminal write directly in the shared store so
    # A's consumer hits ConcurrentTaskModificationError while a slow subscriber
    # holds its queue.
    def mark_canceled(current: Task) -> TaskStatusUpdateEvent | None:
        current.status.state = TaskState.TASK_STATE_CANCELED
        current.generation += 1
        return TaskStatusUpdateEvent(
            task_id=task.id,
            context_id=current.context_id,
            status=current.status,
            generation=current.generation,
        )

    await cluster.b.task_store.update(
        task.id, mark_canceled, context=ServerCallContext()
    )
    cluster.agent_a.release.set()  # A's next save conflicts with the cancel
    await asyncio.sleep(0.5)

    active = await cluster.a._active_task_registry.get(task.id)  # noqa: SLF001
    if active is not None:
        await asyncio.wait_for(active._write_lock.acquire(), timeout=2)  # noqa: SLF001
        active._write_lock.release()  # noqa: SLF001

    await slow.aclose()
    with contextlib.suppress(Exception):
        await asyncio.wait_for(follow_up, timeout=10)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_forwarded_if_generation_match_mismatch_does_not_pin_claim(
    cluster: _Cluster,
) -> None:
    """Forwarded ifGenerationMatch fails with TaskGenerationMismatchError and releases the claim."""
    task = await _start(cluster)
    # Keep ownership on A via a subscribe stream so B forwards the send to A.
    sub = cluster.a.on_subscribe_to_task(
        SubscribeToTaskRequest(id=task.id), ServerCallContext()
    )
    await asyncio.wait_for(anext(sub), timeout=5)
    try:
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
        assert exc_info.value.data is not None
        assert exc_info.value.data['currentGeneration'] == str(task.generation)
    finally:
        await sub.aclose()

    # Once the subscriber detaches, the task is idle and a matching follow-up
    # succeeds (proving try_use() was not leaked on mismatch).
    cluster.agent_a.release.set()
    cluster.agent_b.release.set()
    done = await cluster.b.on_message_send(
        SendMessageRequest(
            message=_message('m-match', task),
            configuration=SendMessageConfiguration(
                if_generation_match=task.generation
            ),
        ),
        ServerCallContext(),
    )
    assert isinstance(done, Task)
    assert done.status.state == TaskState.TASK_STATE_COMPLETED


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_shutdown_recovery_bumps_generation_and_wakes_long_poll_and_resume(
    cluster: _Cluster,
) -> None:
    """Recovering a running turn bumps generation so remote GetTask long-poll and SubscribeToTask resume wake."""
    task = await _start(cluster)
    follow_up = asyncio.create_task(
        cluster.a.on_message_send(
            SendMessageRequest(message=_message('m-2', task)),
            ServerCallContext(),
        )
    )
    await asyncio.wait_for(cluster.agent_a.working.wait(), timeout=10)
    # Wait until the consumer persists WORKING (agent sets working.set() right
    # after enqueueing WORKING, before the DB save finishes).
    working = None
    for _ in range(100):
        working = await cluster.b.on_get_task(
            GetTaskRequest(id=task.id), ServerCallContext()
        )
        if (
            working is not None
            and working.status.state == TaskState.TASK_STATE_WORKING
        ):
            break
        await asyncio.sleep(0.02)
    assert working is not None
    assert working.status.state == TaskState.TASK_STATE_WORKING
    working_gen = working.generation

    long_poll = asyncio.create_task(
        cluster.b.on_get_task(
            GetTaskRequest(id=task.id, current_generation=working_gen),
            ServerCallContext(),
        )
    )
    resumed_events: list = []

    async def resume() -> None:
        async for ev in cluster.b.on_subscribe_to_task(
            SubscribeToTaskRequest(
                id=task.id, last_seen_generation=working_gen
            ),
            ServerCallContext(),
        ):
            resumed_events.append(ev)

    resume_task = asyncio.create_task(resume())
    await asyncio.sleep(0.15)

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

    cluster.agent_a.release.set()
    with contextlib.suppress(Exception):
        await asyncio.wait_for(follow_up, timeout=5)
