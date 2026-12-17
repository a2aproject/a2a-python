import asyncio
import contextlib
import threading

from collections.abc import AsyncGenerator, Callable
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from a2a.plugins.base import TaskObserverPlugin
from a2a.plugins.manager import SequentialPluginManager
from a2a.plugins.types import TaskEventInfo
from a2a.server._feature_rules import MESSAGE_UPDATE, server_feature_guard
from a2a.server.agent_execution.agent_executor import AgentExecutor
from a2a.server.cluster import (
    ConcurrentTaskModificationError,
    InMemoryWorkQueue,
    StoredTask,
)
from a2a.server.cluster.call_context_codec import (
    DefaultCallContextCodec,
    ForwardedUser,
)
from a2a.server.cluster.event_stream import TaskEventStream, VersionedEvent
from a2a.server.cluster.recovery import fail_task
from a2a.server.cluster.task_store import (
    LegacyTaskStoreAdapter,
    VersionedTaskStore,
)
from a2a.server.cluster.version import TaskVersion
from a2a.server.cluster.work_queue import (
    LOCAL_CLAIM,
    Admission,
    Outcome,
    TaskClaim,
    WorkItem,
    _KeyedAsyncLocks,
)
from a2a.server.context import ServerCallContext
from a2a.server.request_handlers.default_request_handler_v2 import (
    DefaultRequestHandlerV2,
)
from a2a.server.tasks import InMemoryTaskStore
from a2a.server.tasks.push_notification_sender import PushNotificationSender
from a2a.types.a2a_pb2 import (
    AgentCapabilities,
    AgentCard,
    CancelTaskRequest,
    Message,
    Part,
    Role,
    Task,
    TaskMessageUpdateEvent,
    TaskState,
    TaskStatus,
)
from a2a.utils.constants import PROTOCOL_VERSION_CURRENT
from a2a.utils.errors import TaskNotCancelableError

from .conftest import (
    InMemoryTaskEventStream,
    SampleUser,
    VersionedInMemoryTaskStore,
)


class RecordingWorker:
    def __init__(self) -> None:
        self.items: list[tuple[WorkItem, object]] = []

    async def handle(self, item, claim) -> Admission:  # noqa: ANN001
        self.items.append((item, claim))
        future = asyncio.get_running_loop().create_future()
        future.set_result(Outcome(result=Task(id=item.task_id)))
        return Admission(outcome=future)

    async def recover(self, task_id, context, reason) -> None:  # noqa: ANN001
        pass


@pytest.mark.asyncio
async def test_in_memory_queue_runs_items_locally_with_the_live_context() -> (
    None
):
    queue = InMemoryWorkQueue()
    worker = RecordingWorker()
    queue.register(worker)
    context = ServerCallContext(user=SampleUser('alice'))
    context.state['headers'] = {'x': '1'}
    item = WorkItem('t1', CancelTaskRequest(id='t1'), context)

    admission = await queue.submit(item)

    assert (await admission.outcome).result.id == 't1'
    [(seen, claim)] = worker.items
    assert seen is item
    assert seen.call_context.state['headers'] == {'x': '1'}
    assert claim is LOCAL_CLAIM


@pytest.mark.asyncio
async def test_in_memory_queue_needs_a_worker() -> None:
    queue = InMemoryWorkQueue()
    with pytest.raises(RuntimeError, match='No TaskWorker'):
        await queue.submit(
            WorkItem('t1', CancelTaskRequest(), ServerCallContext())
        )


def test_a_queue_serves_one_handler() -> None:
    queue = InMemoryWorkQueue()

    def handler() -> DefaultRequestHandlerV2:
        return DefaultRequestHandlerV2(
            agent_executor=None,  # ty: ignore[invalid-argument-type]
            task_store=InMemoryTaskStore(),
            agent_card=AgentCard(),
            work_queue=queue,
        )

    handler()
    with pytest.raises(RuntimeError, match='one request handler'):
        handler()


def test_codec_round_trips_identity_and_drops_state() -> None:
    codec = DefaultCallContextCodec()
    context = ServerCallContext(
        user=SampleUser('alice'),
        tenant='acme',
        requested_extensions={'b', 'a'},
    )
    context.state['headers'] = {'authorization': 'secret'}

    decoded = codec.decode(codec.encode(context))

    assert isinstance(decoded.user, ForwardedUser)
    assert decoded.user.user_name == 'alice'
    assert decoded.user.is_authenticated
    assert decoded.tenant == 'acme'
    assert decoded.requested_extensions == {'a', 'b'}
    assert decoded.state == {}


def test_codec_keeps_an_unauthenticated_caller_unauthenticated() -> None:
    codec = DefaultCallContextCodec()
    decoded = codec.decode(codec.encode(ServerCallContext()))
    assert not decoded.user.is_authenticated
    assert decoded.user.user_name == ''


def test_codec_state_keys_allow_list() -> None:
    codec = DefaultCallContextCodec(state_keys={'trace_id', 'org'})
    context = ServerCallContext(user=SampleUser('alice'), tenant='t')
    context.state['trace_id'] = 'abc-123'
    context.state['headers'] = {'authorization': 'Bearer secret'}

    encoded = codec.encode(context)
    assert encoded['state'] == {'trace_id': 'abc-123'}
    decoded = codec.decode(encoded)
    assert decoded.state == {'trace_id': 'abc-123'}
    assert 'headers' not in decoded.state


def test_cluster_all_hides_internal_handshake_types() -> None:
    import a2a.server.cluster as cluster

    exported = set(cluster.__all__)
    assert {
        'WorkQueue',
        'InMemoryWorkQueue',
        'DatabaseWorkQueue',
        'CallContextCodec',
        'DefaultCallContextCodec',
        'ForwardedUser',
        'ClaimLostError',
    } <= exported
    assert not (
        {'WorkItem', 'Admission', 'Outcome', 'TaskClaim', 'TaskWorker'}
        & exported
    )


def test_handler_warns_on_interrupted_task_timeout_and_missing_work_queue() -> (
    None
):
    store = MagicMock(spec=VersionedTaskStore)
    stream = MagicMock(spec=TaskEventStream)
    with pytest.warns(UserWarning, match='without a shared work_queue'):
        DefaultRequestHandlerV2(
            agent_executor=MagicMock(spec=AgentExecutor),
            task_store=store,
            agent_card=AgentCard(),
            event_stream=stream,
        )


@pytest.mark.asyncio
async def test_handler_aclose_drains_registry_when_work_queue_aclose_fails() -> (
    None
):
    from unittest.mock import AsyncMock

    class FailingCloseQueue(InMemoryWorkQueue):
        async def aclose(self) -> None:
            raise RuntimeError('db down')

    handler = DefaultRequestHandlerV2(
        agent_executor=None,  # ty: ignore[invalid-argument-type]
        task_store=InMemoryTaskStore(),
        agent_card=AgentCard(),
        work_queue=FailingCloseQueue(),
    )
    handler._active_task_registry.aclose = AsyncMock()  # noqa: SLF001

    with pytest.raises(RuntimeError, match='db down'):
        await handler.aclose()

    handler._active_task_registry.aclose.assert_awaited_once()  # noqa: SLF001


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'raced_state',
    [TaskState.TASK_STATE_COMPLETED, TaskState.TASK_STATE_CANCELED],
)
async def test_cancel_remote_respects_terminal_state_on_race(
    raced_state: TaskState,
) -> None:
    """When a task turns terminal before locking update(), COMPLETED raises and CANCELED returns."""

    class _RacingStore(VersionedInMemoryTaskStore):
        def __init__(self) -> None:
            super().__init__()
            self._raced = False

        async def get(
            self, task_id: str, context: ServerCallContext
        ) -> StoredTask | None:
            stored = await super().get(task_id, context)
            if not self._raced and stored is not None:
                # First get sees WORKING; another replica finishes it before update().
                self._raced = True
                terminal = Task()
                terminal.CopyFrom(stored.task)
                terminal.status.state = raced_state
                terminal.generation = stored.task.generation + 1
                await super().save(
                    terminal,
                    event=None,
                    prev=stored.task,
                    prev_version=stored.version,
                    context=context,
                )
            return stored

    store = _RacingStore()
    ctx = ServerCallContext()
    await store.save(
        Task(
            id='t-race-term',
            context_id='c1',
            generation=1,
            status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
        ),
        event=None,
        prev=None,
        prev_version=TaskVersion.MISSING,
        context=ctx,
    )
    with pytest.warns(UserWarning, match='without a shared work_queue'):
        handler = DefaultRequestHandlerV2(
            agent_executor=MagicMock(spec=AgentExecutor),
            task_store=store,
            agent_card=AgentCard(),
            event_stream=InMemoryTaskEventStream(),
        )
    try:
        if raced_state == TaskState.TASK_STATE_COMPLETED:
            with pytest.raises(TaskNotCancelableError):
                await handler.on_cancel_task(
                    CancelTaskRequest(id='t-race-term'), ctx
                )
            after = await store.get('t-race-term', ctx)
            assert after is not None
            assert after.task.status.state == TaskState.TASK_STATE_COMPLETED
            assert after.task.generation == 2
        else:
            res = await handler.on_cancel_task(
                CancelTaskRequest(id='t-race-term'), ctx
            )
            assert res is not None
            assert res.status.state == TaskState.TASK_STATE_CANCELED
            assert res.generation == 2
    finally:
        await handler.aclose()


@pytest.mark.asyncio
async def test_fail_task_wins_against_busy_writer_through_update() -> None:
    """Recovery writes FAILED through the store's locking update()."""

    class _BusyWriterStore(VersionedInMemoryTaskStore):
        async def save(
            self,
            task: Task,
            *,
            event: Any,
            prev: Task | None,
            prev_version: TaskVersion,
            context: ServerCallContext,
        ) -> TaskVersion:
            del event, prev, prev_version, context
            raise ConcurrentTaskModificationError(task.id)

        async def update(
            self,
            task_id: str,
            change: Callable[[Task], Any],
            *,
            context: ServerCallContext,
        ) -> StoredTask | None:
            stored = await self.get(task_id, context)
            if stored is None:
                return None
            event = change(stored.task)
            if event is None:
                return stored
            ver = await super().save(
                stored.task,
                event=event,
                prev=None,
                prev_version=stored.version,
                context=context,
            )
            return StoredTask(stored.task, ver)

    ctx = ServerCallContext()
    store = _BusyWriterStore()
    await VersionedInMemoryTaskStore.save(
        store,
        Task(
            id='t-busy',
            context_id='c1',
            generation=4,
            status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
        ),
        event=None,
        prev=None,
        prev_version=TaskVersion.MISSING,
        context=ctx,
    )
    failed = await fail_task(store, 't-busy', ctx)

    assert failed is not None
    assert failed.previous_state == TaskState.TASK_STATE_WORKING
    assert failed.task.status.state == TaskState.TASK_STATE_FAILED
    assert failed.task.generation == 5
    assert failed.event.generation == 5
    stored = await store.get('t-busy', ctx)
    assert stored is not None
    assert stored.task.status.state == TaskState.TASK_STATE_FAILED


@pytest.mark.asyncio
async def test_in_memory_queue_serializes_handle_per_task_in_submit_order() -> (
    None
):
    """InMemoryWorkQueue delegates per-task admission serialization to its keyed locks."""
    queue = InMemoryWorkQueue()
    order: list[str] = []
    first_entered = asyncio.Event()
    release_first = asyncio.Event()

    class _Worker:
        async def handle(self, item: WorkItem, claim: TaskClaim) -> Admission:
            del claim
            order.append(f'enter:{item.task_id}')
            if item.task_id == 'task-1' and not first_entered.is_set():
                first_entered.set()
                await release_first.wait()
            order.append(f'exit:{item.task_id}')
            fut: asyncio.Future[Outcome] = (
                asyncio.get_running_loop().create_future()
            )
            fut.set_result(Outcome(result=Task(id=item.task_id)))
            return Admission(outcome=fut)

        async def recover(
            self, task_id: str, context: ServerCallContext, reason: str
        ) -> None:
            del task_id, context, reason

    queue.register(_Worker())
    ctx = ServerCallContext()
    t1 = asyncio.create_task(
        queue.submit(WorkItem('task-1', CancelTaskRequest(id='task-1'), ctx))
    )
    await asyncio.wait_for(first_entered.wait(), timeout=5.0)
    t2 = asyncio.create_task(
        queue.submit(WorkItem('task-1', CancelTaskRequest(id='task-1'), ctx))
    )
    await asyncio.sleep(0)

    other = await asyncio.wait_for(
        queue.submit(WorkItem('task-2', CancelTaskRequest(id='task-2'), ctx)),
        timeout=5.0,
    )
    assert other.outcome is not None
    assert (await other.outcome).result == Task(id='task-2')
    assert order == ['enter:task-1', 'enter:task-2', 'exit:task-2']

    release_first.set()
    await asyncio.wait_for(asyncio.gather(t1, t2), timeout=5.0)
    assert order == [
        'enter:task-1',
        'enter:task-2',
        'exit:task-2',
        'exit:task-1',
        'enter:task-1',
        'exit:task-1',
    ]


def test_codec_round_trips_protocol_version_and_defaults_when_absent() -> None:
    """DefaultCallContextCodec preserves protocol_version and defaults old rows."""
    codec = DefaultCallContextCodec()

    for version in ('0.3', '1.0', PROTOCOL_VERSION_CURRENT):
        encoded = codec.encode(
            ServerCallContext(tenant='t1', protocol_version=version)
        )
        assert encoded['protocol_version'] == version
        decoded = codec.decode(encoded)
        assert decoded.protocol_version == version

    legacy_row = {
        'tenant': 't1',
        'extensions': ['ext-1'],
        'user': 'alice',
        'authenticated': True,
    }
    decoded_legacy = codec.decode(legacy_row)
    assert decoded_legacy.protocol_version == PROTOCOL_VERSION_CURRENT
    assert decoded_legacy.tenant == 't1'
    assert decoded_legacy.requested_extensions == {'ext-1'}
    assert decoded_legacy.user.user_name == 'alice'
    assert decoded_legacy.user.is_authenticated

    decoded_null = codec.decode({**legacy_row, 'protocol_version': None})
    assert decoded_null.protocol_version == PROTOCOL_VERSION_CURRENT


class _RecordingRecoveryPlugin(TaskObserverPlugin):
    name = 'rec'

    def __init__(
        self,
        *,
        order: list[str] | None = None,
        changed: asyncio.Event | None = None,
    ) -> None:
        self.events: list[TaskEventInfo] = []
        self.notifier_set_on_entry: list[bool] = []
        self._order = order
        self._changed = changed

    async def on_task_event(self, info: TaskEventInfo) -> None:
        if self._changed is not None:
            self.notifier_set_on_entry.append(self._changed.is_set())
        if self._order is not None:
            self._order.append('plugin')
        self.events.append(info)


async def _seed_working_task(task_id: str) -> InMemoryTaskStore:
    store = InMemoryTaskStore()
    task = Task(
        id=task_id,
        context_id='ctx-1',
        status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
    )
    await store.save(task, ServerCallContext())
    return store


class _HookedStream(InMemoryTaskEventStream):
    def __init__(self, on_publish: AsyncMock) -> None:
        super().__init__()
        self.on_publish = on_publish

    async def publish(
        self,
        task_id: str,
        event: VersionedEvent,
        context: ServerCallContext | None = None,
    ) -> None:
        del context
        await self.on_publish(task_id, event)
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


@pytest.mark.asyncio
@pytest.mark.parametrize('failing_sink', ['push', 'publish', 'push_cancel'])
async def test_recovery_publish_exception_does_not_skip_notifier_or_plugins(
    failing_sink: str,
) -> None:
    """Sink failures or push cancellation during recovery still notify waiters and plugins."""
    task_id = f't-{failing_sink}'
    store = await _seed_working_task(task_id)
    plugin = _RecordingRecoveryPlugin()
    stream: TaskEventStream | None = None
    push: PushNotificationSender | None = None
    push_entered = asyncio.Event()

    if failing_sink == 'publish':
        stream = _HookedStream(
            AsyncMock(side_effect=RuntimeError('event_stream.publish failed'))
        )
    elif failing_sink == 'push':
        push = MagicMock(spec=PushNotificationSender)
        push.send_notification = AsyncMock(
            side_effect=RuntimeError('push webhook failed')
        )
    else:

        async def _hang(*_args: object) -> None:
            push_entered.set()
            await asyncio.Future()

        push = MagicMock(spec=PushNotificationSender)
        push.send_notification = AsyncMock(side_effect=_hang)

    handler = DefaultRequestHandlerV2(
        agent_executor=MagicMock(spec=AgentExecutor),
        task_store=store,
        agent_card=AgentCard(capabilities=AgentCapabilities(streaming=True)),
        event_stream=stream,
        push_sender=push,
        plugins=SequentialPluginManager(plugin),
    )
    try:
        with handler._change_notifier.watch(task_id) as changed:
            if failing_sink == 'push':
                await handler._recover(task_id, ServerCallContext(), 'dead')
            elif failing_sink == 'publish':
                with pytest.raises(
                    RuntimeError, match='event_stream.publish failed'
                ):
                    await handler._recover(task_id, ServerCallContext(), 'dead')
                # Retry sees terminal FAILED and returns without re-notifying.
                await handler._recover(task_id, ServerCallContext(), 'dead')
            else:
                recover_task = asyncio.create_task(
                    handler._recover(task_id, ServerCallContext(), 'dead')
                )
                await asyncio.wait_for(push_entered.wait(), timeout=5.0)
                recover_task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await recover_task

            stored = await store.get(task_id, ServerCallContext())
            assert stored is not None
            assert stored.status.state == TaskState.TASK_STATE_FAILED
            assert changed.is_set()
            assert len(plugin.events) == 1
            assert plugin.events[0].to_state == TaskState.TASK_STATE_FAILED
    finally:
        await handler.aclose()


@pytest.mark.asyncio
async def test_recovery_notifies_waiters_and_plugins_before_stream_and_push() -> (
    None
):
    """Recovery notifies in order (waiters, plugins, event stream, push) and fail_task keeps optional sinks."""
    order: list[str] = []
    store = await _seed_working_task('t-order')
    stream = _HookedStream(
        AsyncMock(side_effect=lambda *_a: order.append('publish'))
    )
    push = MagicMock(spec=PushNotificationSender)
    push.send_notification = AsyncMock(
        side_effect=lambda *_a: order.append('push')
    )
    handler = DefaultRequestHandlerV2(
        agent_executor=MagicMock(spec=AgentExecutor),
        task_store=store,
        agent_card=AgentCard(capabilities=AgentCapabilities(streaming=True)),
        event_stream=stream,
        push_sender=push,
    )
    try:
        with handler._change_notifier.watch('t-order') as changed:  # noqa: SLF001
            plugin = _RecordingRecoveryPlugin(order=order, changed=changed)
            handler._plugins = SequentialPluginManager(plugin)  # noqa: SLF001
            await handler._recover('t-order', ServerCallContext(), 'dead')  # noqa: SLF001
            assert order == ['plugin', 'publish', 'push']
            assert plugin.notifier_set_on_entry == [True]
            stream.on_publish.assert_awaited_once()
            assert stream.on_publish.await_args.args[0] == 't-order'
            push.send_notification.assert_awaited_once()
    finally:
        await handler.aclose()

    # Direct fail_task callers still get FailedTask.version and optional sinks.
    direct_store = LegacyTaskStoreAdapter(await _seed_working_task('t-direct'))
    direct_stream = _HookedStream(AsyncMock())
    direct_push = MagicMock(spec=PushNotificationSender)
    direct_push.send_notification = AsyncMock()
    failed = await fail_task(
        direct_store,
        't-direct',
        ServerCallContext(),
        event_stream=direct_stream,
        push_sender=direct_push,
    )
    assert failed is not None
    stored_direct = await direct_store.get('t-direct', ServerCallContext())
    assert stored_direct is not None
    assert failed.version == stored_direct.version
    direct_stream.on_publish.assert_awaited_once()
    assert direct_stream.on_publish.await_args.args[1].version == failed.version
    direct_push.send_notification.assert_awaited_once()


@pytest.mark.asyncio
async def test_keyed_async_locks_serializes_same_key_and_allows_independent_keys() -> (
    None
):
    """Serializes one key in FIFO order, allows other keys, and evicts on exit."""
    locks = _KeyedAsyncLocks(loop_error='cross-loop')
    assert not locks
    assert 'k1' not in locks
    assert locks.ref_count('k1') == 0

    first_entered = asyncio.Event()
    release_first = asyncio.Event()
    events: list[str] = []
    in_flight = 0
    max_in_flight = 0

    async def _run(tag: str) -> None:
        nonlocal in_flight, max_in_flight
        async with locks.acquire('k1'):
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
            events.append(f'enter:{tag}')
            try:
                if tag == 'first':
                    first_entered.set()
                    await release_first.wait()
                events.append(f'exit:{tag}')
            finally:
                in_flight -= 1

    t1 = asyncio.create_task(_run('first'))
    await asyncio.wait_for(first_entered.wait(), timeout=5.0)
    assert bool(locks)
    assert 'k1' in locks
    assert locks.ref_count('k1') == 1

    t2 = asyncio.create_task(_run('second'))
    await asyncio.sleep(0)
    t3 = asyncio.create_task(_run('third'))
    await asyncio.sleep(0)
    assert locks.ref_count('k1') == 3
    assert events == ['enter:first']

    # An independent key is not blocked by k1 and is evicted when it leaves.
    async with locks.acquire('k2'):
        assert 'k2' in locks
        assert locks.ref_count('k2') == 1
    assert 'k2' not in locks
    assert locks.ref_count('k2') == 0

    release_first.set()
    await asyncio.wait_for(asyncio.gather(t1, t2, t3), timeout=5.0)

    assert max_in_flight == 1
    assert events == [
        'enter:first',
        'exit:first',
        'enter:second',
        'exit:second',
        'enter:third',
        'exit:third',
    ]
    assert 'k1' not in locks
    assert locks.ref_count('k1') == 0
    assert not locks


@pytest.mark.asyncio
async def test_keyed_async_locks_evicts_on_exception_and_cancellation() -> None:
    """Removes the key when the last holder raises or is cancelled."""
    locks = _KeyedAsyncLocks(loop_error='cross-loop')

    with pytest.raises(RuntimeError, match='body failed'):
        async with locks.acquire('k-err'):
            assert locks.ref_count('k-err') == 1
            raise RuntimeError('body failed')
    assert 'k-err' not in locks
    assert locks.ref_count('k-err') == 0
    assert not locks

    holder_entered = asyncio.Event()
    never = asyncio.Event()
    ran: list[str] = []

    async def _hold() -> None:
        async with locks.acquire('k-cancel'):
            holder_entered.set()
            await never.wait()

    async def _wait(tag: str) -> None:
        async with locks.acquire('k-cancel'):
            ran.append(tag)

    t_holder = asyncio.create_task(_hold())
    await asyncio.wait_for(holder_entered.wait(), timeout=5.0)
    t_waiter = asyncio.create_task(_wait('cancelled-waiter'))
    await asyncio.sleep(0)
    t_next = asyncio.create_task(_wait('next'))
    await asyncio.sleep(0)
    assert locks.ref_count('k-cancel') == 3

    t_waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(t_waiter, timeout=5.0)
    assert locks.ref_count('k-cancel') == 2

    t_holder.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(t_holder, timeout=5.0)

    await asyncio.wait_for(t_next, timeout=5.0)
    assert ran == ['next']
    assert 'k-cancel' not in locks
    assert locks.ref_count('k-cancel') == 0
    assert not locks


@pytest.mark.asyncio
async def test_keyed_async_locks_rejects_other_event_loop() -> None:
    """Acquiring an active key from another event loop raises the given error."""
    locks = _KeyedAsyncLocks(loop_error='custom cross-loop error')
    held = threading.Event()
    other_loop: list[asyncio.AbstractEventLoop] = []
    release_other: list[asyncio.Event] = []
    thread_errors: list[BaseException] = []

    def _run_other() -> None:
        async def _hold() -> None:
            ev = asyncio.Event()
            other_loop.append(asyncio.get_running_loop())
            release_other.append(ev)
            async with locks.acquire('k1'):
                held.set()
                await ev.wait()

        try:
            asyncio.run(_hold())
        except BaseException as exc:  # noqa: BLE001
            thread_errors.append(exc)

    thread = threading.Thread(target=_run_other)
    thread.start()
    try:
        assert held.wait(timeout=5.0)
        with pytest.raises(RuntimeError, match='custom cross-loop error'):
            async with locks.acquire('k1'):
                pass
        assert locks.ref_count('k1') == 1
        # Independent keys may still be held on another event loop.
        async with locks.acquire('k2'):
            assert locks.ref_count('k2') == 1
        assert 'k2' not in locks
    finally:
        if other_loop and release_other:
            with contextlib.suppress(RuntimeError):
                other_loop[0].call_soon_threadsafe(release_other[0].set)
        thread.join(timeout=5.0)

    assert not thread.is_alive()
    assert not thread_errors
    assert 'k1' not in locks
    assert not locks


def _receives_message_updates(context: ServerCallContext | None) -> bool:
    """Whether the server's guard for `context` passes a message update."""
    return server_feature_guard(context).allows(
        MESSAGE_UPDATE, TaskMessageUpdateEvent()
    )


def test_codec_keeps_an_undeclared_protocol_version_undeclared() -> None:
    """A context that did not set protocol_version is rebuilt without one."""
    codec = DefaultCallContextCodec()

    encoded = codec.encode(ServerCallContext(tenant='t1'))
    assert 'protocol_version' not in encoded
    decoded = codec.decode(encoded)
    assert 'protocol_version' not in decoded.model_fields_set
    assert not _receives_message_updates(decoded)

    declared = ServerCallContext(tenant='t1')
    declared.protocol_version = '1.1'
    decoded_declared = codec.decode(codec.encode(declared))
    assert 'protocol_version' in decoded_declared.model_fields_set
    assert _receives_message_updates(decoded_declared)

    # A row written by a replica that always sends the key is read as
    # declared, as before.
    older_row = {
        'tenant': 't1',
        'extensions': [],
        'user': '',
        'authenticated': False,
        'protocol_version': '1.1',
    }
    assert _receives_message_updates(codec.decode(older_row))
    assert not _receives_message_updates(
        codec.decode({**older_row, 'protocol_version': '1.0'})
    )


@pytest.mark.asyncio
async def test_cancel_remote_records_timeline_and_timestamp() -> None:
    """The remote cancel write records what TaskManager writes record."""
    from google.protobuf.timestamp_pb2 import Timestamp

    future = Timestamp(seconds=2_000_000_000)
    store = VersionedInMemoryTaskStore()
    stream = _HookedStream(AsyncMock())
    ctx = ServerCallContext()
    await store.save(
        Task(
            id='t-remote',
            context_id='c1',
            generation=2,
            status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
            updated_at=future,
        ),
        event=None,
        prev=None,
        prev_version=TaskVersion.MISSING,
        context=ctx,
    )
    with pytest.warns(UserWarning, match='without a shared work_queue'):
        handler = DefaultRequestHandlerV2(
            agent_executor=MagicMock(spec=AgentExecutor),
            task_store=store,
            agent_card=AgentCard(),
            event_stream=stream,
        )
    try:
        res = await handler.on_cancel_task(
            CancelTaskRequest(id='t-remote'), ctx
        )
    finally:
        await handler.aclose()

    assert res is not None
    assert res.status.state == TaskState.TASK_STATE_CANCELED
    stream.on_publish.assert_awaited_once()
    event = stream.on_publish.await_args.args[1].event
    assert event.generation == res.generation == 3
    assert event.timestamp == future
    assert event.status.timestamp == event.timestamp
    assert res.updated_at == event.timestamp
    entry = res.timeline[-1]
    assert entry.generation == 3
    assert entry.timestamp == event.timestamp
    assert entry.status.state == TaskState.TASK_STATE_CANCELED
    stored = await store.get('t-remote', ctx)
    assert stored is not None
    assert stored.task == res


def test_wq_codec_round_trips_unavailable_error() -> None:
    from a2a.server.cluster._wq._codec import decode_outcome, encode_error
    from a2a.utils.errors import UnavailableError

    encoded = encode_error(
        UnavailableError(message='Not accepting input', data={'retry': '1'})
    )
    assert encoded == {
        'error': {
            'reason': 'UNAVAILABLE',
            'message': 'Not accepting input',
            'data': {'retry': '1'},
        }
    }

    with pytest.raises(UnavailableError) as exc_info:
        decode_outcome(encoded)

    assert exc_info.value.message == 'Not accepting input'
    assert exc_info.value.data == {'retry': '1'}


def test_wq_codec_round_trips_outcome_opening() -> None:
    from a2a.server.cluster._wq._codec import decode_outcome, encode_outcome

    opening = Task(
        id='task-opening',
        context_id='ctx-opening',
        status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
        generation=4,
        history=[
            Message(
                message_id='m-1',
                role=Role.ROLE_USER,
                task_id='task-opening',
                context_id='ctx-opening',
                parts=[Part(text='hello')],
            )
        ],
    )
    encoded = encode_outcome(
        Outcome(opening=opening, start_version=TaskVersion(7))
    )
    assert 'opening' in encoded
    assert 'task' not in encoded
    assert encoded['start_version'] == 7

    decoded = decode_outcome(encoded)
    assert decoded.opening == opening
    assert decoded.start_version == TaskVersion(7)
    assert decoded.end_version is None
    assert decoded.result is None

    plain = encode_outcome(Outcome(start_version=TaskVersion(2)))
    assert 'opening' not in plain
    assert decode_outcome(plain).opening is None
