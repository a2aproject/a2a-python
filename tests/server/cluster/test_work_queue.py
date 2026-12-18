import asyncio
import contextlib
import threading

from collections.abc import AsyncGenerator

import pytest

from a2a.plugins.base import TaskObserverPlugin
from a2a.plugins.manager import SequentialPluginManager
from a2a.plugins.types import TaskEventInfo
from a2a.server.agent_execution.agent_executor import AgentExecutor
from a2a.server.agent_execution.context import RequestContext
from a2a.server.cluster import InMemoryWorkQueue
from a2a.server.cluster.call_context_codec import (
    DefaultCallContextCodec,
    ForwardedUser,
)
from a2a.server.cluster.event_stream import TaskEventStream, VersionedEvent
from a2a.server.cluster.recovery import fail_task
from a2a.server.cluster.task_store import LegacyTaskStoreAdapter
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
from a2a.server.events.event_queue import EventQueue
from a2a.server.request_handlers.default_request_handler_v2 import (
    DefaultRequestHandlerV2,
)
from a2a.server.tasks import InMemoryTaskStore
from a2a.server.tasks.push_notification_sender import (
    PushNotificationEvent,
    PushNotificationSender,
)
from a2a.types.a2a_pb2 import (
    AgentCapabilities,
    AgentCard,
    CancelTaskRequest,
    Message,
    Part,
    Role,
    SendMessageRequest,
    Task,
    TaskState,
    TaskStatus,
)

from .conftest import SampleUser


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
    from unittest.mock import MagicMock

    from a2a.server.cluster.event_stream import TaskEventStream
    from a2a.server.cluster.task_store import VersionedTaskStore

    with pytest.warns(DeprecationWarning, match='interrupted_task_timeout'):
        DefaultRequestHandlerV2(
            agent_executor=None,  # ty: ignore[invalid-argument-type]
            task_store=InMemoryTaskStore(),
            agent_card=AgentCard(),
            interrupted_task_timeout=5.0,
        )

    store = MagicMock(spec=VersionedTaskStore)
    stream = MagicMock(spec=TaskEventStream)
    with pytest.warns(UserWarning, match='without a shared work_queue'):
        DefaultRequestHandlerV2(
            agent_executor=None,  # ty: ignore[invalid-argument-type]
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
    """If the task becomes terminal before locking update() runs, COMPLETED
    raises TaskNotCancelableError without overwriting and CANCELED returns
    the CANCELED task."""
    from a2a.server.cluster import StoredTask, TaskVersion
    from a2a.types.a2a_pb2 import TaskStatus
    from a2a.utils.errors import TaskNotCancelableError

    from .conftest import InMemoryTaskEventStream, VersionedInMemoryTaskStore

    class _RacingStore(VersionedInMemoryTaskStore):
        def __init__(self) -> None:
            super().__init__()
            self._raced = False

        async def get(
            self, task_id: str, context: ServerCallContext
        ) -> StoredTask | None:
            stored = await super().get(task_id, context)
            if not self._raced and stored is not None:
                # First get (in on_cancel_task) sees WORKING, then another
                # replica transitions it to `raced_state` before update() runs.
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
    stream = InMemoryTaskEventStream()
    ctx = ServerCallContext()
    initial = Task(
        id='t-race-term',
        context_id='c1',
        generation=1,
        status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
    )
    await store.save(
        initial,
        event=None,
        prev=None,
        prev_version=TaskVersion.MISSING,
        context=ctx,
    )

    with pytest.warns(UserWarning, match='without a shared work_queue'):
        handler = DefaultRequestHandlerV2(
            agent_executor=None,  # ty: ignore[invalid-argument-type]
            task_store=store,
            agent_card=AgentCard(),
            event_stream=stream,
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
    from a2a.server.cluster import (
        ConcurrentTaskModificationError,
        StoredTask,
        TaskVersion,
        VersionedTaskStore,
    )
    from a2a.server.cluster.recovery import fail_task
    from a2a.types.a2a_pb2 import ListTasksResponse, TaskStatus

    class _BusyWriterStore(VersionedTaskStore):
        """A store whose task another replica keeps writing."""

        def __init__(self, initial: Task) -> None:
            self._task = initial
            self._version = 1

        async def save(
            self, task, *, event, prev, prev_version, context
        ) -> TaskVersion:
            # The stale writer always gets in between a read and a CAS save.
            self._version += 1
            raise ConcurrentTaskModificationError(task.id)

        async def update(
            self, task_id, change, *, context
        ) -> StoredTask | None:
            copy = Task()
            copy.CopyFrom(self._task)
            if change(copy) is not None:
                self._task = copy
                self._version += 1
            return StoredTask(copy, TaskVersion(self._version))

        async def get(self, task_id, context) -> StoredTask | None:
            copy = Task()
            copy.CopyFrom(self._task)
            return StoredTask(copy, TaskVersion(self._version))

        async def list(self, params, context):
            return ListTasksResponse()

        async def delete(self, task_id, context):
            pass

    store = _BusyWriterStore(
        Task(
            id='t-busy',
            context_id='c1',
            generation=4,
            status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
        )
    )
    failed = await fail_task(store, 't-busy', ServerCallContext())

    assert failed is not None
    assert failed.previous_state == TaskState.TASK_STATE_WORKING
    assert failed.task.status.state == TaskState.TASK_STATE_FAILED
    assert failed.task.generation == 5
    assert failed.event.generation == 5
    stored = await store.get('t-busy', ServerCallContext())
    assert stored is not None
    assert stored.task.status.state == TaskState.TASK_STATE_FAILED


def _send_item(task_id: str, tag: str) -> WorkItem:
    return WorkItem(
        task_id=task_id,
        request=SendMessageRequest(
            message=Message(
                message_id=f'msg-{tag}',
                role=Role.ROLE_USER,
                task_id=task_id,
                parts=[Part(text=tag)],
            )
        ),
        call_context=ServerCallContext(),
    )


def _item_tag(item: WorkItem) -> str:
    assert isinstance(item.request, SendMessageRequest)
    return item.request.message.parts[0].text


def test_in_memory_queue_holds_no_construction_time_asyncio_primitives() -> (
    None
):
    """InMemoryWorkQueue creates no loop-bound asyncio primitives in __init__."""
    queue = InMemoryWorkQueue()
    loop_bound = (asyncio.Lock, asyncio.Event, asyncio.Queue)
    found = [
        name for name, val in vars(queue).items() if isinstance(val, loop_bound)
    ]
    assert not found


@pytest.mark.asyncio
async def test_in_memory_queue_serializes_handle_per_task_in_submit_order() -> (
    None
):
    """Per-task admission runs one at a time in submit order without blocking other tasks or turns."""
    queue = InMemoryWorkQueue()
    events_by_task: dict[str, list[str]] = {'task-1': [], 'task-2': []}
    in_flight: dict[str, int] = {'task-1': 0, 'task-2': 0}
    max_in_flight: dict[str, int] = {'task-1': 0, 'task-2': 0}
    first_entered = asyncio.Event()
    release_first = asyncio.Event()
    outcomes: dict[str, asyncio.Future[Outcome]] = {}

    class _OrderedWorker:
        async def handle(self, item: WorkItem, claim: TaskClaim) -> Admission:
            del claim
            tag = _item_tag(item)
            in_flight[item.task_id] += 1
            max_in_flight[item.task_id] = max(
                max_in_flight[item.task_id], in_flight[item.task_id]
            )
            events_by_task[item.task_id].append(f'enter:{tag}')
            try:
                if tag == 'first':
                    first_entered.set()
                    await release_first.wait()
                events_by_task[item.task_id].append(f'admit:{tag}')
                fut: asyncio.Future[Outcome] = (
                    asyncio.get_running_loop().create_future()
                )
                if tag != 'first':
                    fut.set_result(Outcome(result=Task(id=item.task_id)))
                outcomes[tag] = fut
                return Admission(outcome=fut)
            finally:
                in_flight[item.task_id] -= 1

        async def recover(
            self, task_id: str, context: ServerCallContext, reason: str
        ) -> None:
            del task_id, context, reason

    queue.register(_OrderedWorker())

    t1 = asyncio.create_task(queue.submit(_send_item('task-1', 'first')))
    await asyncio.wait_for(first_entered.wait(), timeout=5.0)
    t2 = asyncio.create_task(queue.submit(_send_item('task-1', 'second')))
    await asyncio.sleep(0)
    t3 = asyncio.create_task(queue.submit(_send_item('task-1', 'third')))
    await asyncio.sleep(0)

    # A different task is admitted immediately while task-1 is blocked in handle().
    other_adm = await asyncio.wait_for(
        queue.submit(_send_item('task-2', 'other')), timeout=5.0
    )
    assert other_adm.outcome is not None
    assert (await other_adm.outcome).result == Task(id='task-2')
    assert events_by_task['task-1'] == ['enter:first']

    # Releasing handle() for 'first' admits 'second' and 'third' in submit order
    # even though 'first' still has an unfinished turn (unresolved outcome future).
    release_first.set()
    adm1, adm2, adm3 = await asyncio.wait_for(
        asyncio.gather(t1, t2, t3), timeout=5.0
    )
    assert adm1.outcome is not None
    assert adm2.outcome is not None
    assert adm3.outcome is not None
    assert not outcomes['first'].done()
    assert (await adm2.outcome).result == Task(id='task-1')
    assert (await adm3.outcome).result == Task(id='task-1')
    outcomes['first'].set_result(Outcome(result=Task(id='task-1')))
    assert (await adm1.outcome).result == Task(id='task-1')

    assert max_in_flight['task-1'] == 1
    assert events_by_task['task-1'] == [
        'enter:first',
        'admit:first',
        'enter:second',
        'admit:second',
        'enter:third',
        'admit:third',
    ]
    assert not queue._task_locks  # noqa: SLF001


@pytest.mark.asyncio
async def test_in_memory_queue_does_not_deadlock_on_handle_error_or_cancellation() -> (
    None
):
    """Exceptions or caller cancellation release per-task serialization cleanly."""
    queue = InMemoryWorkQueue()
    events: list[str] = []
    boom_entered = asyncio.Event()
    release_boom = asyncio.Event()
    holder_entered = asyncio.Event()
    never = asyncio.Event()

    class _FaultyWorker:
        async def handle(self, item: WorkItem, claim: TaskClaim) -> Admission:
            del claim
            tag = _item_tag(item)
            events.append(f'enter:{tag}')
            if tag == 'boom':
                boom_entered.set()
                await release_boom.wait()
                raise RuntimeError('admit failed')
            if tag == 'holder':
                holder_entered.set()
                await never.wait()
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

    queue.register(_FaultyWorker())

    # 1. Error inside handle() does not block the queued follow-up.
    t_boom = asyncio.create_task(queue.submit(_send_item('t1', 'boom')))
    await asyncio.wait_for(boom_entered.wait(), timeout=5.0)
    t_after_err = asyncio.create_task(
        queue.submit(_send_item('t1', 'after-error'))
    )
    await asyncio.sleep(0)
    release_boom.set()
    with pytest.raises(RuntimeError, match='admit failed'):
        await asyncio.wait_for(t_boom, timeout=5.0)
    adm_err = await asyncio.wait_for(t_after_err, timeout=5.0)
    assert adm_err.outcome is not None
    assert (await adm_err.outcome).result == Task(id='t1')

    # 2. Cancelling both a queued waiter and the active holder unblocks the next submit.
    t_holder = asyncio.create_task(queue.submit(_send_item('t1', 'holder')))
    await asyncio.wait_for(holder_entered.wait(), timeout=5.0)
    t_waiter = asyncio.create_task(
        queue.submit(_send_item('t1', 'cancelled-waiter'))
    )
    await asyncio.sleep(0)
    t_after_cancel = asyncio.create_task(
        queue.submit(_send_item('t1', 'after-cancel'))
    )
    await asyncio.sleep(0)

    t_waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(t_waiter, timeout=5.0)

    t_holder.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(t_holder, timeout=5.0)

    adm_cancel = await asyncio.wait_for(t_after_cancel, timeout=5.0)
    assert adm_cancel.outcome is not None
    assert (await adm_cancel.outcome).result == Task(id='t1')
    assert events == [
        'enter:boom',
        'enter:after-error',
        'admit:after-error',
        'enter:holder',
        'enter:after-cancel',
        'admit:after-cancel',
    ]
    assert not queue._task_locks  # noqa: SLF001


def test_codec_round_trips_protocol_version_and_defaults_when_absent() -> None:
    """DefaultCallContextCodec preserves protocol_version and defaults old rows."""
    from a2a.utils.constants import PROTOCOL_VERSION_CURRENT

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


class _NoopRecoveryExecutor(AgentExecutor):
    async def execute(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        del context, event_queue

    async def cancel(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        del context, event_queue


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


class _EmptySubscribeStream(TaskEventStream):
    def subscribe(
        self,
        task_id: str,
        *,
        after: TaskVersion,
        context: ServerCallContext | None = None,
    ) -> AsyncGenerator[VersionedEvent, None]:
        del task_id, after, context

        async def _gen() -> AsyncGenerator[VersionedEvent, None]:
            if False:
                yield  # pragma: no cover

        return _gen()

    async def destroy(self, task_id: str) -> None:
        del task_id


class _FailingPublishStream(_EmptySubscribeStream):
    async def publish(
        self,
        task_id: str,
        event: VersionedEvent,
        context: ServerCallContext | None = None,
    ) -> None:
        del task_id, event, context
        raise RuntimeError('event_stream.publish failed')


class _RecordingPublishStream(_EmptySubscribeStream):
    def __init__(self, order: list[str] | None = None) -> None:
        self.published: list[tuple[str, VersionedEvent]] = []
        self._order = order

    async def publish(
        self,
        task_id: str,
        event: VersionedEvent,
        context: ServerCallContext | None = None,
    ) -> None:
        del context
        if self._order is not None:
            self._order.append('publish')
        self.published.append((task_id, event))


class _FailingPushSender(PushNotificationSender):
    async def send_notification(
        self, task_id: str, event: PushNotificationEvent
    ) -> None:
        del task_id, event
        raise RuntimeError('push webhook failed')


class _HangingPushSender(PushNotificationSender):
    def __init__(self, entered: asyncio.Event) -> None:
        self._entered = entered

    async def send_notification(
        self, task_id: str, event: PushNotificationEvent
    ) -> None:
        del task_id, event
        self._entered.set()
        await asyncio.Future()


class _RecordingPushSender(PushNotificationSender):
    def __init__(self, order: list[str] | None = None) -> None:
        self.sent: list[tuple[str, PushNotificationEvent]] = []
        self._order = order

    async def send_notification(
        self, task_id: str, event: PushNotificationEvent
    ) -> None:
        if self._order is not None:
            self._order.append('push')
        self.sent.append((task_id, event))


async def _seed_working_task(task_id: str) -> InMemoryTaskStore:
    store = InMemoryTaskStore()
    task = Task(
        id=task_id,
        context_id='ctx-1',
        status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
    )
    await store.save(task, ServerCallContext())
    return store


@pytest.mark.asyncio
async def test_recovery_push_exception_does_not_skip_notifier_or_plugins() -> (
    None
):
    """A raising push sender does not skip change_notifier or task plugins."""
    store = await _seed_working_task('t-push-err')
    plugin = _RecordingRecoveryPlugin()
    handler = DefaultRequestHandlerV2(
        agent_executor=_NoopRecoveryExecutor(),
        task_store=store,
        agent_card=AgentCard(capabilities=AgentCapabilities(streaming=True)),
        push_sender=_FailingPushSender(),
        plugins=SequentialPluginManager(plugin),
    )
    try:
        with handler._change_notifier.watch('t-push-err') as changed:  # noqa: SLF001
            await handler._recover('t-push-err', ServerCallContext(), 'dead')  # noqa: SLF001
            assert changed.is_set()
            assert len(plugin.events) == 1
            assert plugin.events[0].to_state == TaskState.TASK_STATE_FAILED
    finally:
        await handler.aclose()


@pytest.mark.asyncio
async def test_recovery_publish_exception_does_not_skip_notifier_or_plugins() -> (
    None
):
    """When event_stream.publish raises, recovery still notifies local waiters and plugins."""
    store = await _seed_working_task('t-pub-err')
    plugin = _RecordingRecoveryPlugin()
    handler = DefaultRequestHandlerV2(
        agent_executor=_NoopRecoveryExecutor(),
        task_store=store,
        agent_card=AgentCard(capabilities=AgentCapabilities(streaming=True)),
        event_stream=_FailingPublishStream(),
        plugins=SequentialPluginManager(plugin),
    )
    try:
        with handler._change_notifier.watch('t-pub-err') as changed:  # noqa: SLF001
            with pytest.raises(
                RuntimeError, match='event_stream.publish failed'
            ):
                await handler._recover('t-pub-err', ServerCallContext(), 'dead')  # noqa: SLF001
            stored = await store.get('t-pub-err', ServerCallContext())
            assert stored is not None
            assert stored.status.state == TaskState.TASK_STATE_FAILED
            # A retry sees terminal FAILED and returns without re-notifying.
            await handler._recover('t-pub-err', ServerCallContext(), 'dead')  # noqa: SLF001
            assert changed.is_set()
            assert len(plugin.events) == 1
            assert plugin.events[0].to_state == TaskState.TASK_STATE_FAILED
    finally:
        await handler.aclose()


@pytest.mark.asyncio
async def test_recovery_stalled_push_cancel_does_not_skip_notifier_or_plugins() -> (
    None
):
    """When recovery is cancelled during a stalled push, waiters and plugins were already notified."""
    store = await _seed_working_task('t-push-hang')
    plugin = _RecordingRecoveryPlugin()
    push_entered = asyncio.Event()
    handler = DefaultRequestHandlerV2(
        agent_executor=_NoopRecoveryExecutor(),
        task_store=store,
        agent_card=AgentCard(capabilities=AgentCapabilities(streaming=True)),
        push_sender=_HangingPushSender(push_entered),
        plugins=SequentialPluginManager(plugin),
    )
    try:
        with handler._change_notifier.watch('t-push-hang') as changed:  # noqa: SLF001
            recover_task = asyncio.create_task(
                handler._recover('t-push-hang', ServerCallContext(), 'dead')  # noqa: SLF001
            )
            await asyncio.wait_for(push_entered.wait(), timeout=5.0)
            recover_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await recover_task
            stored = await store.get('t-push-hang', ServerCallContext())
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
    stream = _RecordingPublishStream(order)
    push = _RecordingPushSender(order)
    handler = DefaultRequestHandlerV2(
        agent_executor=_NoopRecoveryExecutor(),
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
            assert len(stream.published) == 1
            assert stream.published[0][0] == 't-order'
            assert len(push.sent) == 1
    finally:
        await handler.aclose()

    # Direct fail_task callers still get FailedTask.version and optional sinks.
    direct_raw = await _seed_working_task('t-direct')
    direct_store = LegacyTaskStoreAdapter(direct_raw)
    direct_stream = _RecordingPublishStream()
    direct_push = _RecordingPushSender()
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
    assert len(direct_stream.published) == 1
    assert direct_stream.published[0][1].version == failed.version
    assert len(direct_push.sent) == 1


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
