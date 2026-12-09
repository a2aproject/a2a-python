"""Regression tests: in-memory server singletons are safe across event loops."""

import asyncio
import threading

from unittest.mock import MagicMock

import pytest

from a2a.server.agent_execution.active_task_registry import ActiveTaskRegistry
from a2a.server.events.in_memory_queue_manager import InMemoryQueueManager
from a2a.server.request_handlers.default_request_handler import (
    LegacyRequestHandler,
)
from a2a.server.tasks.inmemory_push_notification_config_store import (
    InMemoryPushNotificationConfigStore,
)
from a2a.server.tasks.inmemory_task_store import _InMemoryTaskStoreImpl


_RLOCK_TYPE = type(threading.RLock())


class _PersistentLoop:
    """An asyncio event loop running forever on its own daemon thread."""

    def __init__(self) -> None:
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._loop.run_forever()

    def run(self, coro, timeout: float = 10):
        """Runs coro to completion on this loop and returns its result."""
        return asyncio.run_coroutine_threadsafe(coro, self._loop).result(
            timeout=timeout
        )

    def close(self) -> None:
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(timeout=10)


@pytest.fixture
def two_loops():
    loop_a = _PersistentLoop()
    loop_b = _PersistentLoop()
    try:
        yield loop_a, loop_b
    finally:
        loop_a.close()
        loop_b.close()


# --- deterministic invariant: the guard is a threading lock, not asyncio ---


def test_queue_manager_lock_is_threading_lock() -> None:
    manager = InMemoryQueueManager()
    assert not isinstance(manager._lock, asyncio.Lock)
    assert isinstance(manager._lock, _RLOCK_TYPE)


def test_active_task_registry_lock_is_threading_lock() -> None:
    registry = ActiveTaskRegistry(
        agent_executor=MagicMock(), task_store=MagicMock()
    )
    assert not isinstance(registry._lock, asyncio.Lock)
    assert isinstance(registry._lock, _RLOCK_TYPE)


def test_inmemory_task_store_lock_is_threading_lock() -> None:
    store = _InMemoryTaskStoreImpl()
    assert not isinstance(store.lock, asyncio.Lock)
    assert isinstance(store.lock, _RLOCK_TYPE)


def test_push_config_store_lock_is_threading_lock() -> None:
    store = InMemoryPushNotificationConfigStore()
    assert not isinstance(store.lock, asyncio.Lock)
    assert isinstance(store.lock, _RLOCK_TYPE)


def test_request_handler_running_agents_lock_is_threading_lock() -> None:
    handler = LegacyRequestHandler(MagicMock(), MagicMock(), MagicMock())
    assert not isinstance(handler._running_agents_lock, asyncio.Lock)
    assert isinstance(handler._running_agents_lock, _RLOCK_TYPE)


# --- functional: the real objects work when driven from two event loops ---


def test_queue_manager_across_event_loops(two_loops) -> None:
    loop_a, loop_b = two_loops
    manager = InMemoryQueueManager()

    # Task 1 is created on loop A (the first loop to touch the manager's guard).
    loop_a.run(manager.create_or_tap('task-1'))

    # Task 2 is created on loop B, and task 1 is tapped/closed from loop B --
    # exercising the shared guard from a different loop than created it.
    assert loop_b.run(manager.create_or_tap('task-2')) is not None
    assert loop_b.run(manager.tap('task-1')) is not None
    assert loop_a.run(manager.get('task-2')) is not None
    loop_b.run(manager.close('task-1'))
    assert loop_a.run(manager.get('task-1')) is None


def test_push_config_store_across_event_loops(two_loops) -> None:
    loop_a, loop_b = two_loops
    store = InMemoryPushNotificationConfigStore()

    # get_info_for_dispatch takes no ServerCallContext, so it exercises the
    # guard directly from each loop.
    assert loop_a.run(store.get_info_for_dispatch('task-1')) == []
    assert loop_b.run(store.get_info_for_dispatch('task-1')) == []


def test_queue_manager_interleaved_across_loops(two_loops) -> None:
    loop_a, loop_b = two_loops
    manager = InMemoryQueueManager()
    for i in range(10):
        loop = loop_a if i % 2 == 0 else loop_b
        loop.run(manager.create_or_tap(f'task-{i}'))
    for i in range(10):
        # Read each task from the opposite loop that created it.
        loop = loop_b if i % 2 == 0 else loop_a
        assert loop.run(manager.get(f'task-{i}')) is not None


# --- contended acquisition across loops (deterministic; the discriminator) ---


def _contended_acquire(lock, two_loops) -> None:
    """Holds ``lock`` on loop A while loop B acquires it (a genuinely contended
    cross-loop acquisition). With an ``asyncio.Lock`` this raises
    ``RuntimeError: bound to a different event loop`` (or deadlocks); with a
    ``threading.RLock`` it serializes and completes."""
    loop_a, loop_b = two_loops
    a_holds = threading.Event()
    b_queued = threading.Event()

    async def holder() -> None:
        lock.acquire()
        try:
            a_holds.set()
            b_queued.wait(3)
        finally:
            lock.release()

    async def contender() -> None:
        a_holds.wait(3)
        b_queued.set()
        # Acquire on loop B's thread without freezing the loop.
        await asyncio.get_event_loop().run_in_executor(
            None, _acquire_release, lock
        )

    fut_a = asyncio.run_coroutine_threadsafe(holder(), loop_a._loop)
    fut_b = asyncio.run_coroutine_threadsafe(contender(), loop_b._loop)
    fut_b.result(timeout=5)
    fut_a.result(timeout=5)


def _acquire_release(lock) -> None:
    lock.acquire()
    lock.release()


def test_queue_manager_lock_contended_across_loops(two_loops) -> None:
    _contended_acquire(InMemoryQueueManager()._lock, two_loops)


def test_task_store_lock_contended_across_loops(two_loops) -> None:
    _contended_acquire(_InMemoryTaskStoreImpl().lock, two_loops)


def test_active_task_registry_lock_contended_across_loops(two_loops) -> None:
    registry = ActiveTaskRegistry(
        agent_executor=MagicMock(), task_store=MagicMock()
    )
    _contended_acquire(registry._lock, two_loops)


# --- end-to-end: on_message_send driven from two loops through v2 handler ---


def test_on_message_send_across_event_loops(two_loops) -> None:
    """Drive the real request handler's ``on_message_send`` for two task ids
    concurrently on two event loops sharing one handler + one task store."""
    import uuid

    from a2a.auth.user import UnauthenticatedUser
    from a2a.helpers.proto_helpers import new_task_from_user_message
    from a2a.server.agent_execution import AgentExecutor
    from a2a.server.context import ServerCallContext
    from a2a.server.request_handlers.default_request_handler_v2 import (
        DefaultRequestHandlerV2,
    )
    from a2a.server.tasks import InMemoryTaskStore, TaskUpdater
    from a2a.types import (
        AgentCapabilities,
        AgentCard,
        Message,
        Part,
        Role,
        SendMessageRequest,
        TaskState,
    )

    class _CompletingAgent(AgentExecutor):
        async def execute(self, context, event_queue) -> None:
            if context.message:
                await event_queue.enqueue_event(
                    new_task_from_user_message(context.message)
                )
            updater = TaskUpdater(
                event_queue,
                task_id=context.task_id or str(uuid.uuid4()),
                context_id=context.context_id or str(uuid.uuid4()),
            )
            await updater.update_status(TaskState.TASK_STATE_WORKING)
            await updater.complete()

        async def cancel(self, context, event_queue) -> None:
            raise NotImplementedError

    loop_a, loop_b = two_loops
    handler = DefaultRequestHandlerV2(
        _CompletingAgent(),
        InMemoryTaskStore(),
        AgentCard(
            name='test_agent',
            version='1.0',
            capabilities=AgentCapabilities(streaming=True),
        ),
    )
    ctx = ServerCallContext(user=UnauthenticatedUser())

    def req(mid: str) -> SendMessageRequest:
        return SendMessageRequest(
            message=Message(
                role=Role.ROLE_USER, message_id=mid, parts=[Part(text='hi')]
            )
        )

    # Two requests genuinely in-flight on two loops against the same handler.
    fut_a = asyncio.run_coroutine_threadsafe(
        handler.on_message_send(req('a1'), ctx), loop_a._loop
    )
    fut_b = asyncio.run_coroutine_threadsafe(
        handler.on_message_send(req('b1'), ctx), loop_b._loop
    )
    task_a = fut_a.result(timeout=15)
    task_b = fut_b.result(timeout=15)
    assert task_a.status.state == TaskState.TASK_STATE_COMPLETED
    assert task_b.status.state == TaskState.TASK_STATE_COMPLETED


def test_database_stores_and_stream_hold_no_asyncio_lock(tmp_path) -> None:
    """Database stores and event stream must not hold an asyncio.Lock attribute."""
    pytest.importorskip(
        'sqlalchemy', reason='Database tests require SQLAlchemy'
    )
    from a2a.server.cluster.database_event_stream import (
        DatabaseTaskEventStream,
    )
    from a2a.server.cluster.database_task_store import (
        VersionedDatabaseTaskStore,
    )
    from a2a.server.tasks.database_task_store import DatabaseTaskStore
    from sqlalchemy.ext.asyncio import create_async_engine

    async def _check() -> None:
        engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "l.db"}')
        try:
            store = DatabaseTaskStore(engine=engine, create_table=True)
            vstore = VersionedDatabaseTaskStore(
                engine=engine, create_table=True
            )
            stream = DatabaseTaskEventStream(engine=engine, create_table=True)
            for obj in (store, vstore, stream):
                assert not any(
                    isinstance(v, asyncio.Lock) for v in vars(obj).values()
                )
            await store.initialize()
            await vstore.initialize()
            await stream.initialize()
            for obj in (store, vstore, stream):
                assert not any(
                    isinstance(v, asyncio.Lock) for v in vars(obj).values()
                )
        finally:
            await engine.dispose()

    asyncio.run(_check())


def test_database_store_and_stream_initialize_across_event_loops(
    two_loops, tmp_path, caplog: pytest.LogCaptureFixture
) -> None:
    """Concurrent initialize() from two event loops completes with one warning each."""
    pytest.importorskip(
        'sqlalchemy', reason='Database tests require SQLAlchemy'
    )
    import logging

    from a2a.server.cluster.database_event_stream import (
        DatabaseTaskEventStream,
    )
    from a2a.server.cluster.database_task_store import (
        VersionedDatabaseTaskStore,
    )
    from a2a.server.models import Base
    from a2a.server.tasks.database_task_store import DatabaseTaskStore
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.pool import NullPool

    dsn = f'sqlite+aiosqlite:///{tmp_path / "cross_loop.db"}'

    async def _setup() -> None:
        setup_engine = create_async_engine(dsn, poolclass=NullPool)
        try:
            async with setup_engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
                await conn.execute(
                    text('ALTER TABLE tasks DROP COLUMN generation')
                )
                await conn.execute(
                    text('ALTER TABLE task_events DROP COLUMN generation')
                )
        finally:
            await setup_engine.dispose()

    asyncio.run(_setup())

    engine = create_async_engine(dsn, poolclass=NullPool)

    async def _warm_dialect() -> None:
        # Run SQLAlchemy's one-time dialect check before racing across loops.
        async with engine.connect() as conn:
            await conn.execute(text('SELECT 1'))

    asyncio.run(_warm_dialect())

    store = DatabaseTaskStore(engine=engine, create_table=False)
    vstore = VersionedDatabaseTaskStore(engine=engine, create_table=False)
    stream = DatabaseTaskEventStream(engine=engine, create_table=False)

    loop_a, loop_b = two_loops
    barrier = threading.Barrier(2)

    async def _init_all() -> None:
        await asyncio.get_running_loop().run_in_executor(
            None, barrier.wait, 5.0
        )
        await asyncio.gather(
            store.initialize(),
            vstore.initialize(),
            stream.initialize(),
        )

    try:
        with caplog.at_level(logging.WARNING):
            fut_a = asyncio.run_coroutine_threadsafe(_init_all(), loop_a._loop)
            fut_b = asyncio.run_coroutine_threadsafe(_init_all(), loop_b._loop)
            fut_a.result(timeout=10)
            fut_b.result(timeout=10)

        assert store.tracks_generations is False
        assert vstore.tracks_generations is False
        assert stream.tracks_generations is False

        migration_warnings = [
            rec
            for rec in caplog.records
            if rec.levelno == logging.WARNING
            and '7c2f4e91b0d3' in rec.getMessage()
        ]
        assert len(migration_warnings) == 3
    finally:
        loop_a.run(engine.dispose())


def test_database_work_queue_holds_no_construction_time_asyncio_primitives(
    tmp_path,
) -> None:
    """DatabaseWorkQueue creates no loop-bound asyncio primitives in __init__."""
    pytest.importorskip(
        'sqlalchemy', reason='Database tests require SQLAlchemy'
    )
    from a2a.server.cluster import DatabaseWorkQueue
    from a2a.server.cluster.work_queue import (
        Admission,
        Outcome,
        TaskClaim,
        WorkItem,
    )
    from a2a.server.context import ServerCallContext
    from a2a.types.a2a_pb2 import Message, Part, Role, SendMessageRequest, Task
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.pool import NullPool

    engine = create_async_engine(
        f'sqlite+aiosqlite:///{tmp_path / "wq_init.db"}', poolclass=NullPool
    )
    queue = DatabaseWorkQueue(engine=engine, create_table=True)

    loop_bound = (asyncio.Lock, asyncio.Event, asyncio.Queue)
    for obj in (
        queue,
        queue._membership,  # noqa: SLF001
        queue._claim_mgr,  # noqa: SLF001
        queue._mailbox,  # noqa: SLF001
    ):
        found = [
            name
            for name, val in vars(obj).items()
            if isinstance(val, loop_bound)
        ]
        assert not found, f'{type(obj).__name__} created {found} in __init__'

    class _EchoWorker:
        async def handle(self, item: WorkItem, claim: TaskClaim) -> Admission:
            del claim
            fut: asyncio.Future[Outcome] = (
                asyncio.get_running_loop().create_future()
            )
            fut.set_result(Outcome(result=Task(id=item.task_id)))
            return Admission(outcome=fut)

        async def recover(
            self, task_id: str, context: ServerCallContext, reason: str
        ) -> None:
            del task_id, context, reason

    queue.register(_EchoWorker())

    async def _exercise() -> None:
        try:
            await queue.start()
            adm = await queue.submit(
                WorkItem(
                    task_id='t-init',
                    request=SendMessageRequest(
                        message=Message(
                            message_id='m-init',
                            role=Role.ROLE_USER,
                            task_id='t-init',
                            parts=[Part(text='hi')],
                        )
                    ),
                    call_context=ServerCallContext(),
                )
            )
            assert adm.outcome is not None
            outcome = await adm.outcome
            assert isinstance(outcome.result, Task)
            assert outcome.result.id == 't-init'
        finally:
            await queue.aclose()
            await engine.dispose()

    asyncio.run(_exercise())


def test_database_work_queue_across_event_loops(two_loops, tmp_path) -> None:
    """Failed start() can retry on another loop; active queue rejects cross-loop use."""
    pytest.importorskip(
        'sqlalchemy', reason='Database tests require SQLAlchemy'
    )
    from a2a.server.cluster import DatabaseWorkQueue
    from a2a.server.cluster.work_queue import (
        Admission,
        Outcome,
        TaskClaim,
        WorkItem,
    )
    from a2a.server.context import ServerCallContext
    from a2a.server.models import Base
    from a2a.types.a2a_pb2 import Message, Part, Role, SendMessageRequest, Task
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.pool import NullPool

    dsn = f'sqlite+aiosqlite:///{tmp_path / "wq_cross_loop.db"}'
    engine = create_async_engine(dsn, poolclass=NullPool)
    loop_a, loop_b = two_loops

    async def _warm_dialect() -> None:
        async with engine.connect() as conn:
            await conn.execute(text('SELECT 1'))

    loop_a.run(_warm_dialect())

    class _EchoWorker:
        async def handle(self, item: WorkItem, claim: TaskClaim) -> Admission:
            del claim
            fut: asyncio.Future[Outcome] = (
                asyncio.get_running_loop().create_future()
            )
            fut.set_result(Outcome(result=Task(id=item.task_id)))
            return Admission(outcome=fut)

        async def recover(
            self, task_id: str, context: ServerCallContext, reason: str
        ) -> None:
            del task_id, context, reason

    queue = DatabaseWorkQueue(engine=engine, create_table=False)
    queue.register(_EchoWorker())
    try:
        # 1. Failing start() on loop A releases loop affinity so loop B can start.
        with pytest.raises(RuntimeError, match='tables do not exist'):
            loop_a.run(queue.start())

        async def _create_tables() -> None:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)

        loop_b.run(_create_tables())

        # 2. Contended start() from loop A while loop B starts fails fast instead
        #    of deadlocking on a cross-loop asyncio.Lock.
        in_join = threading.Event()
        release_join = threading.Event()
        orig_join = queue._membership.join  # noqa: SLF001

        async def _paused_join() -> None:
            in_join.set()
            await asyncio.get_running_loop().run_in_executor(
                None, release_join.wait, 5.0
            )
            await orig_join()

        queue._membership.join = _paused_join  # type: ignore[method-assign]  # noqa: SLF001
        fut_b = asyncio.run_coroutine_threadsafe(queue.start(), loop_b._loop)
        assert in_join.wait(timeout=5.0)
        try:
            with pytest.raises(RuntimeError, match='different event loop'):
                loop_a.run(queue.start())
        finally:
            release_join.set()
        fut_b.result(timeout=10)

        # 3. Normal submit() works on owning loop B, while loop A is rejected.
        item = WorkItem(
            task_id='t-loop-b',
            request=SendMessageRequest(
                message=Message(
                    message_id='m-loop-b',
                    role=Role.ROLE_USER,
                    task_id='t-loop-b',
                    parts=[Part(text='hi')],
                )
            ),
            call_context=ServerCallContext(),
        )

        async def _submit_and_get_outcome() -> Outcome:
            adm = await queue.submit(item)
            assert adm.outcome is not None
            return await adm.outcome

        outcome = loop_b.run(_submit_and_get_outcome())
        assert isinstance(outcome.result, Task)
        assert outcome.result.id == 't-loop-b'

        with pytest.raises(RuntimeError, match='different event loop'):
            loop_a.run(queue.aclose())

        loop_b.run(queue.aclose())
    finally:
        loop_b.run(engine.dispose())
