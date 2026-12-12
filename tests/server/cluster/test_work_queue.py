import asyncio

import pytest

from a2a.server._feature_rules import MESSAGE_UPDATE, server_feature_guard
from a2a.server.cluster import InMemoryWorkQueue
from a2a.server.cluster.call_context_codec import (
    DefaultCallContextCodec,
    ForwardedUser,
)
from a2a.server.cluster.work_queue import (
    LOCAL_CLAIM,
    Admission,
    Outcome,
    TaskClaim,
    WorkItem,
)
from a2a.server.context import ServerCallContext
from a2a.server.request_handlers.default_request_handler_v2 import (
    DefaultRequestHandlerV2,
)
from a2a.server.tasks import InMemoryTaskStore
from a2a.types.a2a_pb2 import (
    AgentCard,
    CancelTaskRequest,
    Message,
    Part,
    Role,
    SendMessageRequest,
    Task,
    TaskMessageUpdateEvent,
    TaskState,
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
    from a2a.server.cluster import TaskVersion, VersionedEvent
    from a2a.types.a2a_pb2 import TaskStatus
    from google.protobuf.timestamp_pb2 import Timestamp

    from .conftest import InMemoryTaskEventStream, VersionedInMemoryTaskStore

    future = Timestamp(seconds=2_000_000_000)
    store = VersionedInMemoryTaskStore()
    published: list[VersionedEvent] = []

    class _RecordingStream(InMemoryTaskEventStream):
        async def publish(self, task_id: str, event: VersionedEvent) -> None:
            published.append(event)
            await super().publish(task_id, event)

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
            agent_executor=None,  # ty: ignore[invalid-argument-type]
            task_store=store,
            agent_card=AgentCard(),
            event_stream=_RecordingStream(),
        )
    try:
        res = await handler.on_cancel_task(
            CancelTaskRequest(id='t-remote'), ctx
        )
    finally:
        await handler.aclose()

    assert res is not None
    assert res.status.state == TaskState.TASK_STATE_CANCELED
    [versioned] = published
    event = versioned.event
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
