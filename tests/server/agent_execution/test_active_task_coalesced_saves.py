"""WORKING status and artifact updates are written behind subscriber delivery."""

import asyncio
import uuid

from collections.abc import Awaitable, Callable
from typing import Any
from unittest.mock import Mock

import pytest

from a2a import plugins
from a2a.auth.user import User
from a2a.plugins import TaskEventInfo, TaskObserverPlugin
from a2a.server.agent_execution.active_task import ActiveTask, EventConsumer
from a2a.server.agent_execution.agent_executor import AgentExecutor
from a2a.server.agent_execution.context import RequestContext
from a2a.server.cluster.event_stream import TaskEventStream
from a2a.server.cluster.task_store import (
    ConcurrentTaskModificationError,
    LegacyTaskStoreAdapter,
    StoredTask,
    VersionedTaskStore,
)
from a2a.server.cluster.version import TaskVersion
from a2a.server.context import ServerCallContext
from a2a.server.events import EventQueue
from a2a.server.request_handlers import DefaultRequestHandlerV2
from a2a.server.tasks.inmemory_task_store import InMemoryTaskStore
from a2a.server.tasks.push_notification_sender import (
    PushNotificationEvent,
    PushNotificationSender,
)
from a2a.server.tasks.task_manager import TaskManager
from a2a.types.a2a_pb2 import (
    AgentCapabilities,
    AgentCard,
    CancelTaskRequest,
    GetTaskRequest,
    ListTasksRequest,
    ListTasksResponse,
    Message,
    Part,
    Role,
    SendMessageRequest,
    Task,
    TaskState,
    TaskStatus,
    TaskStatusUpdateEvent,
)


TIMEOUT = 5.0


class HeldStore(InMemoryTaskStore):
    """Holds the first save of a WORKING task until `release` is set."""

    def __init__(self) -> None:
        super().__init__()
        self.saves: list[Task] = []
        self.held = asyncio.Event()
        self.release = asyncio.Event()
        self.on_release: (
            Callable[[Task, ServerCallContext], Awaitable[None]] | None
        ) = None
        self.writers: list[tuple[str, str]] = []
        self.down = False
        self._armed = True

    async def save(self, task: Task, context: ServerCallContext) -> None:
        self.saves.append(Task(id=task.id, status=task.status))
        self.writers.append(
            (task.status.message.parts[0].text, context.user.user_name)
            if task.status.message.parts
            else ('', context.user.user_name)
        )
        if self.down:
            raise RuntimeError('store down')
        if self._armed and task.status.state == TaskState.TASK_STATE_WORKING:
            self._armed = False
            self.held.set()
            await self.release.wait()
            if self.on_release is not None:
                await self.on_release(task, context)
                return
        await super().save(task, context)


def _working(context: RequestContext, text: str) -> TaskStatusUpdateEvent:
    return TaskStatusUpdateEvent(
        task_id=context.task_id,
        context_id=context.context_id,
        status=TaskStatus(
            state=TaskState.TASK_STATE_WORKING,
            message=Message(
                message_id=str(uuid.uuid4()),
                role=Role.ROLE_AGENT,
                parts=[Part(text=text)],
            ),
        ),
    )


class StepExecutor(AgentExecutor):
    """Creates the task, sends `updates` WORKING updates, then waits."""

    def __init__(self, updates: int, final: TaskState | None) -> None:
        self.updates = updates
        self.final = final
        self.go_on = asyncio.Event()
        self.more: list[str] = []
        self.error: Exception | None = None

    async def execute(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        await event_queue.enqueue_event(
            Task(
                id=context.task_id,
                context_id=context.context_id,
                status=TaskStatus(state=TaskState.TASK_STATE_SUBMITTED),
                history=[context.message],
            )
        )
        for i in range(self.updates):
            await event_queue.enqueue_event(_working(context, f'w{i}'))
        await self.go_on.wait()
        for text in self.more:
            await event_queue.enqueue_event(_working(context, text))
        if self.error is not None:
            raise self.error
        if self.final is not None:
            await event_queue.enqueue_event(
                TaskStatusUpdateEvent(
                    task_id=context.task_id,
                    context_id=context.context_id,
                    status=TaskStatus(state=self.final),
                )
            )

    async def cancel(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        return None


def _handler(
    executor: AgentExecutor,
    store: HeldStore,
    push_sender: PushNotificationSender | None = None,
) -> DefaultRequestHandlerV2:
    return DefaultRequestHandlerV2(
        agent_executor=executor,
        task_store=store,
        push_sender=push_sender,
        agent_card=AgentCard(
            name='coalesce', capabilities=AgentCapabilities(streaming=True)
        ),
    )


def _request() -> SendMessageRequest:
    return SendMessageRequest(
        message=Message(
            message_id=str(uuid.uuid4()),
            role=Role.ROLE_USER,
            parts=[Part(text='go')],
        )
    )


class Run:
    """Streams one request; on exit, unblocks everything and tears down."""

    def __init__(
        self,
        executor: StepExecutor,
        store: HeldStore,
        push_sender: PushNotificationSender | None = None,
    ) -> None:
        self.executor = executor
        self.store = store
        self.handler = _handler(executor, store, push_sender)
        self.received: asyncio.Queue = asyncio.Queue()

    async def __aenter__(self) -> 'Run':
        self.pump = asyncio.create_task(self._pump())
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        self.store.release.set()
        self.executor.go_on.set()
        self.pump.cancel()
        await asyncio.gather(self.pump, return_exceptions=True)
        await self.handler.aclose()

    async def _pump(self) -> BaseException | None:
        try:
            async for event in self.handler.on_message_send_stream(
                _request(), ServerCallContext()
            ):
                await self.received.put(event)
        except Exception as e:  # noqa: BLE001
            return e
        return None

    async def take(self, count: int) -> list:
        return [
            await asyncio.wait_for(self.received.get(), TIMEOUT)
            for _ in range(count)
        ]

    async def outcome(self) -> BaseException | None:
        return await asyncio.wait_for(asyncio.shield(self.pump), TIMEOUT)


def _is_working_update(event: object) -> bool:
    return (
        isinstance(event, TaskStatusUpdateEvent)
        and event.status.state == TaskState.TASK_STATE_WORKING
    )


@pytest.mark.asyncio
async def test_working_updates_are_delivered_before_their_save_and_coalesced() -> (
    None
):
    store = HeldStore()
    executor = StepExecutor(updates=5, final=TaskState.TASK_STATE_COMPLETED)
    async with Run(executor, store) as run:
        events = await run.take(6)
        assert isinstance(events[0], Task)
        assert all(_is_working_update(e) for e in events[1:])
        # All five arrived while the first WORKING save was still held.
        assert store.held.is_set()
        assert not store.release.is_set()

        store.release.set()
        executor.go_on.set()
        (final,) = await run.take(1)
        assert final.status.state == TaskState.TASK_STATE_COMPLETED
        # The terminal state is stored before it is delivered.
        stored = await store.get(final.task_id, ServerCallContext())
        assert stored is not None
        assert stored.status.state == TaskState.TASK_STATE_COMPLETED
        assert [m.parts[0].text for m in stored.history] == [
            'go',
            'w0',
            'w1',
            'w2',
            'w3',
            'w4',
        ]
        assert await run.outcome() is None
        # Create, the held save, one save for the four updates behind it,
        # terminal: fewer than one save per event.
        assert len(store.saves) < 7


@pytest.mark.asyncio
async def test_request_end_waits_for_pending_save() -> None:
    store = HeldStore()
    executor = StepExecutor(updates=2, final=None)
    executor.go_on.set()
    async with Run(executor, store) as run:
        events = await run.take(3)
        assert all(_is_working_update(e) for e in events[1:])
        assert not store.release.is_set()
        # The request has finished, but its stream stays open until the
        # write lands: the next request reloads the task from the store.
        await asyncio.sleep(0.1)
        assert not run.pump.done()

        store.release.set()
        assert await run.outcome() is None
        stored = await store.get(events[0].id, ServerCallContext())
        assert stored is not None
        assert stored.status.state == TaskState.TASK_STATE_WORKING
        assert [m.parts[0].text for m in stored.history] == ['go', 'w0']
        assert stored.status.message.parts[0].text == 'w1'


@pytest.mark.asyncio
async def test_conflict_in_save_behind_reloads_terminal_task() -> None:
    store = HeldStore()
    executor = StepExecutor(updates=1, final=TaskState.TASK_STATE_COMPLETED)
    executor.more = ['after-cancel']

    async def cancelled_elsewhere(
        task: Task, context: ServerCallContext
    ) -> None:
        # Another writer cancels the task while this save is in flight.
        cancelled = Task()
        cancelled.CopyFrom(task)
        cancelled.status.CopyFrom(
            TaskStatus(state=TaskState.TASK_STATE_CANCELED)
        )
        await InMemoryTaskStore.save(store, cancelled, context)
        raise ConcurrentTaskModificationError(task.id)

    store.on_release = cancelled_elsewhere
    async with Run(executor, store) as run:
        events = await run.take(2)
        assert _is_working_update(events[1])
        assert not store.release.is_set()

        store.release.set()
        executor.go_on.set()
        (last,) = await run.take(1)
        assert isinstance(last, Task)
        assert last.status.state == TaskState.TASK_STATE_CANCELED
        assert await run.outcome() is None
        stored = await store.get(last.id, ServerCallContext())
        assert stored is not None
        assert stored.status.state == TaskState.TASK_STATE_CANCELED


@pytest.mark.asyncio
async def test_failed_save_behind_fails_the_task() -> None:
    store = HeldStore()
    executor = StepExecutor(updates=1, final=TaskState.TASK_STATE_COMPLETED)
    executor.more = ['next']

    async def broken(task: Task, context: ServerCallContext) -> None:
        raise RuntimeError('store down')

    store.on_release = broken
    async with Run(executor, store) as run:
        events = await run.take(2)
        assert _is_working_update(events[1])
        assert not store.release.is_set()

        store.release.set()
        executor.go_on.set()
        error = await run.outcome()
        assert isinstance(error, RuntimeError)
        assert str(error) == 'store down'
        stored = await store.get(events[0].id, ServerCallContext())
        assert stored is not None
        assert stored.status.state == TaskState.TASK_STATE_FAILED


@pytest.mark.asyncio
async def test_agent_failure_is_written_after_pending_save() -> None:
    store = HeldStore()
    executor = StepExecutor(updates=1, final=None)
    executor.error = RuntimeError('agent broke')
    executor.go_on.set()
    async with Run(executor, store) as run:
        events = await run.take(2)
        assert _is_working_update(events[1])
        # FAILED waits for the held write, so it cannot land under it.
        await asyncio.sleep(0.1)
        assert not run.pump.done()

        store.release.set()
        error = await run.outcome()
        assert isinstance(error, RuntimeError)
        assert str(error) == 'agent broke'
        stored = await store.get(events[0].id, ServerCallContext())
        assert stored is not None
        assert stored.status.state == TaskState.TASK_STATE_FAILED
        assert [m.parts[0].text for m in stored.history] == ['go', 'w0']


async def _cancel_with_save_held(store: HeldStore) -> tuple[Task, Task]:
    executor = StepExecutor(updates=1, final=None)
    async with Run(executor, store) as run:
        events = await run.take(2)
        assert _is_working_update(events[1])
        task_id = events[0].id
        active = await run.handler._active_task_registry.get(task_id)
        assert active is not None
        cancel = asyncio.create_task(
            run.handler.on_cancel_task(
                CancelTaskRequest(id=task_id), ServerCallContext()
            )
        )
        await asyncio.sleep(0.1)
        assert not cancel.done()

        store.release.set()
        result = await asyncio.wait_for(cancel, TIMEOUT)
        assert result is not None
        stored = await store.get(task_id, ServerCallContext())
        assert stored is not None
        consumer = active._consumer_task
        assert consumer is not None
        await asyncio.wait([consumer], timeout=TIMEOUT)
        assert consumer.done()
        assert consumer.exception() is None
        return result, stored


@pytest.mark.asyncio
async def test_cancel_is_written_after_pending_save() -> None:
    result, stored = await _cancel_with_save_held(HeldStore())
    assert result.status.state == TaskState.TASK_STATE_CANCELED
    assert stored.status.state == TaskState.TASK_STATE_CANCELED
    assert [m.parts[0].text for m in stored.history] == ['go']
    assert stored.status.message.parts[0].text == 'w0'


@pytest.mark.asyncio
async def test_cancel_after_failed_pending_save_fails_the_task() -> None:
    store = HeldStore()

    async def broken(task: Task, context: ServerCallContext) -> None:
        raise RuntimeError('store down')

    store.on_release = broken
    result, stored = await _cancel_with_save_held(store)
    assert result.status.state == TaskState.TASK_STATE_FAILED
    assert stored.status.state == TaskState.TASK_STATE_FAILED


class _Observer(TaskObserverPlugin):
    async def on_task_event(self, info: TaskEventInfo) -> None:
        return None


class _VersionedStore(VersionedTaskStore):
    def __init__(self) -> None:
        self._inner = LegacyTaskStoreAdapter(InMemoryTaskStore())

    async def save(self, task: Task, **kwargs: Any) -> TaskVersion:
        return await self._inner.save(task, **kwargs)

    async def get(
        self, task_id: str, context: ServerCallContext
    ) -> StoredTask | None:
        return await self._inner.get(task_id, context)

    async def list(
        self, params: ListTasksRequest, context: ServerCallContext
    ) -> ListTasksResponse:
        return await self._inner.list(params, context)

    async def delete(self, task_id: str, context: ServerCallContext) -> None:
        await self._inner.delete(task_id, context)


@pytest.mark.parametrize(
    ('store', 'event_stream', 'observer', 'expected'),
    [
        (InMemoryTaskStore(), False, False, True),
        # Each save of a versioned store also feeds the cross-replica log.
        (_VersionedStore(), False, False, False),
        (InMemoryTaskStore(), True, False, False),
        # Task observers are promised one call per write.
        (InMemoryTaskStore(), False, True, False),
    ],
)
@pytest.mark.asyncio
async def test_saves_are_coalesced_only_for_plain_stores(
    store: InMemoryTaskStore | VersionedTaskStore,
    event_stream: bool,
    observer: bool,
    expected: bool,
) -> None:
    task_manager = TaskManager(
        task_store=store,
        context=ServerCallContext(),
        task_id='t-1',
        context_id='c-1',
        initial_message=None,
        plugins=plugins.sequential(_Observer()) if observer else None,
    )
    active_task = ActiveTask(
        agent_executor=Mock(spec=AgentExecutor),
        task_id='t-1',
        task_manager=task_manager,
        event_stream=Mock(spec=TaskEventStream) if event_stream else None,
    )
    assert EventConsumer(active_task)._coalesce_saves is expected


class _Named(User):
    def __init__(self, name: str) -> None:
        self._name = name

    @property
    def is_authenticated(self) -> bool:
        return True

    @property
    def user_name(self) -> str:
        return self._name


@pytest.mark.asyncio
async def test_failure_record_with_store_still_down_does_not_crash_consumer() -> (
    None
):
    store = HeldStore()

    async def broken(task: Task, context: ServerCallContext) -> None:
        store.down = True
        raise RuntimeError('store down')

    store.on_release = broken
    executor = StepExecutor(updates=1, final=None)
    async with Run(executor, store) as run:
        events = await run.take(2)
        active = await run.handler._active_task_registry.get(events[0].id)
        assert active is not None
        cancel = asyncio.create_task(
            run.handler.on_cancel_task(
                CancelTaskRequest(id=events[0].id), ServerCallContext()
            )
        )
        await asyncio.sleep(0.1)
        store.release.set()
        await asyncio.wait([cancel], timeout=TIMEOUT)
        assert cancel.done()
        consumer = active._consumer_task
        assert consumer is not None
        await asyncio.wait([consumer], timeout=TIMEOUT)
        assert consumer.done()
        assert consumer.exception() is None


@pytest.mark.asyncio
async def test_aclose_lets_the_pending_save_land() -> None:
    store = HeldStore()
    executor = StepExecutor(updates=2, final=None)
    async with Run(executor, store) as run:
        events = await run.take(3)
        assert all(_is_working_update(e) for e in events[1:])
        closing = asyncio.create_task(run.handler.aclose())
        await asyncio.sleep(0.1)
        store.release.set()
        await asyncio.wait_for(closing, TIMEOUT)
        stored = await store.get(events[0].id, ServerCallContext())
        assert stored is not None
        assert [m.parts[0].text for m in stored.history] == ['go', 'w0']
        assert stored.status.message.parts[0].text == 'w1'


@pytest.mark.asyncio
async def test_pending_save_keeps_the_owner_that_applied_it() -> None:
    store = HeldStore()
    executor = StepExecutor(updates=2, final=None)
    handler = _handler(executor, store)
    alice = ServerCallContext(user=_Named('alice'))
    received: list = []

    async def stream() -> None:
        async for event in handler.on_message_send_stream(_request(), alice):
            received.append(event)

    pump = asyncio.create_task(stream())
    try:
        await asyncio.wait_for(store.held.wait(), TIMEOUT)
        await _until(lambda: len(received) >= 3)
        active = await handler._active_task_registry.get(received[0].id)
        assert active is not None
        # Another request's context replaces the manager's before the
        # pending write runs.
        active._task_manager._call_context = ServerCallContext(
            user=_Named('bob')
        )
        store.release.set()
        await asyncio.sleep(0.1)
        assert ('w1', 'alice') in store.writers
        assert ('w1', 'bob') not in store.writers
    finally:
        store.release.set()
        executor.go_on.set()
        pump.cancel()
        await asyncio.gather(pump, return_exceptions=True)
        await handler.aclose()


@pytest.mark.asyncio
async def test_failed_save_behind_does_not_overwrite_another_writers_cancel() -> (
    None
):
    store = HeldStore()
    executor = StepExecutor(updates=1, final=TaskState.TASK_STATE_COMPLETED)
    executor.more = ['next']

    async def cancelled_then_broken(
        task: Task, context: ServerCallContext
    ) -> None:
        cancelled = Task()
        cancelled.CopyFrom(task)
        cancelled.status.CopyFrom(
            TaskStatus(state=TaskState.TASK_STATE_CANCELED)
        )
        await InMemoryTaskStore.save(store, cancelled, context)
        raise RuntimeError('store down')

    store.on_release = cancelled_then_broken
    async with Run(executor, store) as run:
        events = await run.take(2)
        assert _is_working_update(events[1])
        store.release.set()
        executor.go_on.set()
        error = await run.outcome()
        assert isinstance(error, RuntimeError)
        stored = await store.get(events[0].id, ServerCallContext())
        assert stored is not None
        assert stored.status.state == TaskState.TASK_STATE_CANCELED


class _StoreReadingSender(PushNotificationSender):
    """Reads the task back from the store, as a push receiver would."""

    def __init__(self, store: HeldStore) -> None:
        self.store = store
        self.seen: list[tuple[str, str]] = []

    async def send_notification(
        self, task_id: str, event: PushNotificationEvent
    ) -> None:
        stored = await self.store.get(task_id, ServerCallContext())
        assert stored is not None
        message = stored.status.message
        self.seen.append(
            (
                event.status.message.parts[0].text
                if isinstance(event, TaskStatusUpdateEvent)
                and event.status.message.parts
                else '',
                message.parts[0].text if message.parts else '',
            )
        )


async def _until(condition: Callable[[], bool]) -> None:
    async def poll() -> None:
        while not condition():
            await asyncio.sleep(0.01)

    await asyncio.wait_for(poll(), TIMEOUT)


class _StoreWaitingForPush(HeldStore):
    """Holds the save of `w1` until the push for `w0` has been received."""

    sender: _StoreReadingSender

    async def save(self, task: Task, context: ServerCallContext) -> None:
        parts = task.status.message.parts
        if parts and parts[0].text == 'w1':
            await _until(lambda: len(self.sender.seen) == 2)
        await super().save(task, context)


@pytest.mark.asyncio
async def test_push_for_saved_behind_update_follows_its_save() -> None:
    store = _StoreWaitingForPush()
    sender = _StoreReadingSender(store)
    store.sender = sender
    executor = StepExecutor(updates=2, final=None)
    async with Run(executor, store, sender) as run:
        await run.take(3)
        await asyncio.sleep(0.1)
        # Only the task, saved inline, is pushed while the save covering
        # the updates is held.
        assert sender.seen == [('', '')]

        store.release.set()
        executor.go_on.set()
        assert await run.outcome() is None
        await _until(lambda: len(sender.seen) == 3)
        # Each receiver finds at least the state it was told about, in order.
        assert sender.seen == [('', ''), ('w0', 'w0'), ('w1', 'w1')]


class _GatedSender(PushNotificationSender):
    """Stands in for a webhook that does not answer until `gate` is set."""

    def __init__(self) -> None:
        self.gate = asyncio.Event()
        self.texts: list[str] = []

    async def send_notification(
        self, task_id: str, event: PushNotificationEvent
    ) -> None:
        await self.gate.wait()
        if _is_working_update(event):
            self.texts.append(event.status.message.parts[0].text)


@pytest.mark.asyncio
async def test_stuck_webhook_bounds_the_pushes_saved_behind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        'a2a.server.agent_execution.active_task.DEFAULT_MAX_QUEUE_SIZE', 1
    )
    store = HeldStore()
    store.release.set()
    sender = _GatedSender()
    executor = StepExecutor(updates=20, final=TaskState.TASK_STATE_COMPLETED)
    executor.go_on.set()
    async with Run(executor, store, sender) as run:
        await asyncio.sleep(0.2)
        # The updates wait for the webhook instead of piling up behind it.
        assert run.received.qsize() < 10

        sender.gate.set()
        assert await run.outcome() is None
        assert run.received.qsize() == 22
        await _until(lambda: len(sender.texts) == 20)
        assert sender.texts == [f'w{i}' for i in range(20)]


class _SlowStore(HeldStore):
    async def save(self, task: Task, context: ServerCallContext) -> None:
        await asyncio.sleep(0.02)
        await super().save(task, context)


@pytest.mark.asyncio
async def test_stuck_webhook_does_not_hold_back_saves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        'a2a.server.agent_execution.active_task.DEFAULT_MAX_QUEUE_SIZE', 4
    )
    store = _SlowStore()
    store.release.set()
    executor = StepExecutor(updates=20, final=None)
    async with Run(executor, store, _GatedSender()) as run:
        await asyncio.sleep(0.5)
        events = await run.take(run.received.qsize())
        assert 1 < len(events) < 21
        last = events[-1].status.message.parts[0].text
        stored = await store.get(events[0].id, ServerCallContext())
        assert stored is not None
        assert stored.status.message.parts[0].text == last
        # Nothing is left to save, so closing does not wait for the webhook.
        await asyncio.wait_for(run.handler.aclose(), 2)


class _FeedExecutor(StepExecutor):
    """Creates the task, then sends each text put into `feed`."""

    def __init__(self) -> None:
        super().__init__(updates=0, final=None)
        self.feed: asyncio.Queue[str] = asyncio.Queue()

    async def execute(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        self.go_on.set()
        await super().execute(context, event_queue)
        while True:
            await event_queue.enqueue_event(
                _working(context, await self.feed.get())
            )


class _StepStore(HeldStore):
    """Holds the saves of `w1` and `w3`, and fails the save of `w4`."""

    def __init__(self) -> None:
        super().__init__()
        self.release.set()
        self.gates = {'w1': asyncio.Event(), 'w3': asyncio.Event()}

    async def save(self, task: Task, context: ServerCallContext) -> None:
        parts = task.status.message.parts
        text = parts[0].text if parts else ''
        await super().save(task, context)
        if text in self.gates:
            await self.gates[text].wait()
        if text == 'w4':
            raise RuntimeError('store down')

    def started(self, text: str) -> bool:
        return any(written == text for written, _ in self.writers)


@pytest.mark.asyncio
async def test_failed_save_behind_keeps_the_pushes_already_covered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        'a2a.server.agent_execution.active_task.DEFAULT_MAX_QUEUE_SIZE', 3
    )
    store = _StepStore()
    sender = _GatedSender()
    executor = _FeedExecutor()

    async with Run(executor, store, sender) as run:

        async def send(*texts: str) -> None:
            for text in texts:
                executor.feed.put_nowait(text)
            await run.take(len(texts))

        await run.take(1)
        await send('w0')
        await _until(lambda: store.started('w0'))
        await send('w1')
        await _until(lambda: store.started('w1'))
        await send('w2', 'w3')
        store.gates['w1'].set()
        await _until(lambda: store.started('w3'))
        await send('w4')
        # The push for w2 fills the queue, so the one for w3 still waits when
        # the save of w4 fails.
        store.gates['w3'].set()
        await _until(lambda: store.started('w4'))
        executor.feed.put_nowait('w5')
        sender.gate.set()
        assert isinstance(await run.outcome(), RuntimeError)
        await _until(lambda: len(sender.texts) >= 4)
        assert sender.texts == ['w0', 'w1', 'w2', 'w3']


@pytest.mark.asyncio
async def test_cancel_during_aclose_is_written_after_pending_save() -> None:
    store = HeldStore()
    executor = StepExecutor(updates=1, final=None)
    async with Run(executor, store) as run:
        events = await run.take(2)
        cancel = asyncio.create_task(
            run.handler.on_cancel_task(
                CancelTaskRequest(id=events[0].id), ServerCallContext()
            )
        )
        await asyncio.sleep(0.1)
        closing = asyncio.create_task(run.handler.aclose())
        await asyncio.sleep(0.1)
        store.release.set()
        await asyncio.wait_for(closing, TIMEOUT)
        result = await asyncio.wait_for(cancel, TIMEOUT)
        assert result is not None
        assert result.status.state == TaskState.TASK_STATE_CANCELED
        stored = await store.get(events[0].id, ServerCallContext())
        assert stored is not None
        assert stored.status.state == TaskState.TASK_STATE_CANCELED


@pytest.mark.asyncio
async def test_cancel_ends_the_stream_only_after_pending_save() -> None:
    store = HeldStore()
    executor = StepExecutor(updates=1, final=None)
    async with Run(executor, store) as run:
        events = await run.take(2)
        task_id = events[0].id
        cancel = asyncio.create_task(
            run.handler.on_cancel_task(
                CancelTaskRequest(id=task_id), ServerCallContext()
            )
        )
        await asyncio.sleep(0.3)
        # The stream must not end while what it delivered is unstored.
        assert not run.pump.done()

        store.release.set()
        await asyncio.wait_for(cancel, TIMEOUT)
        assert await run.outcome() is None
        got = await run.handler.on_get_task(
            GetTaskRequest(id=task_id), ServerCallContext()
        )
        assert got is not None
        assert got.status.state == TaskState.TASK_STATE_CANCELED
        assert got.status.message.parts[0].text == 'w0'
