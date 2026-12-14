"""TaskManager assigns `generation`: 1 at creation, +1 on every write."""

import asyncio

import pytest

from a2a.server.cluster import (
    ConcurrentTaskModificationError,
    StoredTask,
    TaskVersion,
    VersionedTaskStore,
)
from a2a.server.cluster.recovery import fail_task
from a2a.server.context import ServerCallContext
from a2a.server.tasks import InMemoryTaskStore, TaskManager
from a2a.server.tasks.task_change_notifier import TaskChangeNotifier
from a2a.server.tasks.task_manager import _record_status_change
from a2a.types.a2a_pb2 import (
    Artifact,
    Message,
    Part,
    Role,
    Task,
    TaskArtifactUpdateEvent,
    TaskMessageUpdateEvent,
    TaskState,
    TaskStatus,
    TaskStatusUpdateEvent,
    TimelineEntry,
)
from google.protobuf.timestamp_pb2 import Timestamp


def _manager(store=None, **kwargs) -> TaskManager:
    return TaskManager(
        task_store=store or InMemoryTaskStore(),
        context=ServerCallContext(),
        task_id='t-1',
        context_id='c-1',
        initial_message=None,
        **kwargs,
    )


def _status(state: TaskState, generation: int = 0) -> TaskStatusUpdateEvent:
    return TaskStatusUpdateEvent(
        task_id='t-1',
        context_id='c-1',
        status=TaskStatus(state=state),
        generation=generation,
    )


def _artifact() -> TaskArtifactUpdateEvent:
    return TaskArtifactUpdateEvent(
        task_id='t-1',
        context_id='c-1',
        artifact=Artifact(artifact_id='a-1', parts=[Part(text='x')]),
    )


def _user_message(message_id: str) -> Message:
    return Message(
        message_id=message_id,
        role=Role.ROLE_USER,
        task_id='t-1',
        context_id='c-1',
        parts=[Part(text='hi')],
    )


@pytest.mark.asyncio
async def test_every_write_advances_generation_by_one() -> None:
    tm = _manager()
    events = [
        _status(TaskState.TASK_STATE_WORKING),
        _artifact(),
        _status(TaskState.TASK_STATE_INPUT_REQUIRED),
    ]
    for event in events:
        await tm.save_task_event(event)
    task = await tm.append_client_message(_user_message('m-2'))
    final = _status(TaskState.TASK_STATE_COMPLETED)
    task = await tm.save_task_event(final)

    assert [e.generation for e in events] == [1, 2, 3]
    assert final.generation == 5
    assert task is not None
    assert task.generation == 5


@pytest.mark.asyncio
async def test_task_event_starts_at_one() -> None:
    tm = _manager()
    task = Task(
        id='t-1',
        context_id='c-1',
        status=TaskStatus(state=TaskState.TASK_STATE_SUBMITTED),
    )
    await tm.save_task_event(task)
    assert task.generation == 1


@pytest.mark.asyncio
async def test_agent_supplied_generation_is_overwritten() -> None:
    tm = _manager()
    await tm.save_task_event(_status(TaskState.TASK_STATE_WORKING))
    event = _status(TaskState.TASK_STATE_COMPLETED, generation=99)
    task = await tm.save_task_event(event)
    assert event.generation == 2
    assert task is not None
    assert task.generation == 2


@pytest.mark.asyncio
async def test_generation_is_persisted_and_continues_after_reload() -> None:
    store = InMemoryTaskStore()
    tm = _manager(store)
    await tm.save_task_event(_status(TaskState.TASK_STATE_WORKING))
    await tm.save_task_event(_artifact())

    reloaded = _manager(store)
    event = _status(TaskState.TASK_STATE_COMPLETED)
    await reloaded.save_task_event(event)

    stored = await store.get('t-1', ServerCallContext())
    assert stored is not None
    assert stored.generation == 3
    assert event.generation == 3


@pytest.mark.asyncio
async def test_client_message_is_one_change_with_its_own_event() -> None:
    class RecordingStore(InMemoryTaskStore):
        def __init__(self) -> None:
            super().__init__()
            self.saved: list[Task] = []

        async def save(self, task, context=None) -> None:
            self.saved.append(Task(generation=task.generation))
            await super().save(task, context)

    store = RecordingStore()
    tm = _manager(store)
    await tm.save_task_event(_status(TaskState.TASK_STATE_INPUT_REQUIRED))
    message = _user_message('m-2')

    task = await tm.append_client_message(message)

    assert [t.generation for t in store.saved] == [1, 2]
    assert task.history[-1] == message
    assert task.generation == 2


class _RecordingVersionedStore(VersionedTaskStore):
    """Keeps one task; can be told to reject the next save as stale."""

    def __init__(self) -> None:
        self.task: Task | None = None
        self.version = TaskVersion.MISSING
        self.events: list = []
        self.reject_next_save = False

    async def save(self, task, *, event, prev, prev_version, context):
        if self.reject_next_save:
            self.reject_next_save = False
            raise ConcurrentTaskModificationError(task.id)
        stored = Task()
        stored.CopyFrom(task)
        self.task = stored
        self.events.append(event)
        self.version = TaskVersion((prev_version._value or 0) + 1)  # noqa: SLF001
        return self.version

    async def get(self, task_id, context):
        if self.task is None:
            return None
        task = Task()
        task.CopyFrom(self.task)
        return StoredTask(task, self.version)

    async def list(self, params, context):
        raise NotImplementedError

    async def delete(self, task_id, context):
        raise NotImplementedError


@pytest.mark.asyncio
async def test_failed_client_message_append_leaves_cache_untouched() -> None:
    store = _RecordingVersionedStore()
    tm = _manager(store)
    await tm.save_task_event(_status(TaskState.TASK_STATE_INPUT_REQUIRED))

    store.reject_next_save = True
    with pytest.raises(ConcurrentTaskModificationError):
        await tm.append_client_message(_user_message('m-2'))

    cached = await tm.get_task()
    assert cached is not None
    assert cached.generation == 1
    assert len(cached.history) == 0


@pytest.mark.asyncio
async def test_message_update_event_carries_the_generation() -> None:
    store = _RecordingVersionedStore()
    tm = _manager(store)
    await tm.save_task_event(_status(TaskState.TASK_STATE_INPUT_REQUIRED))
    await tm.append_client_message(_user_message('m-2'))

    event = store.events[-1]
    assert isinstance(event, TaskMessageUpdateEvent)
    assert event.generation == 2
    assert event.message.message_id == 'm-2'
    assert store.task is not None
    assert store.task.generation == 2


@pytest.mark.asyncio
async def test_change_notifier_fires_after_each_write() -> None:
    notifier = TaskChangeNotifier()
    tm = _manager(change_notifier=notifier)
    with notifier.watch('t-1') as changed:
        await tm.save_task_event(_status(TaskState.TASK_STATE_WORKING))
        await asyncio.wait_for(changed.wait(), timeout=1)


@pytest.mark.asyncio
async def test_default_update_retries_until_its_change_applies() -> None:
    store = _RecordingVersionedStore()
    store.task = Task(
        id='t-1',
        context_id='c-1',
        status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
        generation=3,
    )
    store.version = TaskVersion(3)
    calls = 0

    def complete(task: Task) -> TaskStatusUpdateEvent:
        nonlocal calls
        calls += 1
        if calls == 1:
            store.reject_next_save = True
        task.status.state = TaskState.TASK_STATE_COMPLETED
        task.generation += 1
        return _status(TaskState.TASK_STATE_COMPLETED, task.generation)

    stored = await store.update('t-1', complete, context=ServerCallContext())

    assert calls == 2
    assert stored is not None
    assert stored.task.generation == 4
    assert stored.task.status.state == TaskState.TASK_STATE_COMPLETED


@pytest.mark.asyncio
async def test_default_update_skips_write_when_change_returns_none() -> None:
    store = _RecordingVersionedStore()
    assert (
        await store.update(
            't-1', lambda task: None, context=ServerCallContext()
        )
        is None
    )
    store.task = Task(id='t-1', generation=2)
    store.version = TaskVersion(2)
    stored = await store.update(
        't-1', lambda task: None, context=ServerCallContext()
    )
    assert stored is not None
    assert stored.version == TaskVersion(2)
    assert store.events == []


@pytest.mark.asyncio
async def test_read_overlapping_invalidate_still_returns_the_task() -> None:
    store = _RecordingVersionedStore()
    store.task = Task(id='t-1', context_id='c-1', generation=4)
    store.version = TaskVersion(4)
    tm = _manager(store)
    read_started = asyncio.Event()
    finish_read = asyncio.Event()
    original_get = store.get
    calls = 0

    async def slow_first_get(task_id, context):
        nonlocal calls
        calls += 1
        if calls == 1:
            read_started.set()
            await finish_read.wait()
        return await original_get(task_id, context)

    store.get = slow_first_get  # type: ignore[method-assign]
    reader = asyncio.create_task(tm.get_task())
    await read_started.wait()
    tm.invalidate()
    finish_read.set()

    task = await reader
    assert task is not None
    assert task.generation == 4
    assert calls == 2


def test_notify_ignores_a_waiter_whose_loop_closed() -> None:
    notifier = TaskChangeNotifier()
    loop = asyncio.new_event_loop()

    async def register() -> None:
        notifier.watch('t-1').__enter__()

    loop.run_until_complete(register())
    loop.close()
    notifier.notify('t-1')


@pytest.mark.asyncio
async def test_client_message_with_a_seen_id_is_saved_by_default() -> None:
    tm = _manager()
    await tm.save_task_event(
        Task(
            id='t-1',
            context_id='c-1',
            status=TaskStatus(state=TaskState.TASK_STATE_INPUT_REQUIRED),
            history=[
                _user_message('m-1'),
                Message(
                    message_id='agent-1',
                    role=Role.ROLE_AGENT,
                    parts=[Part(text='ask')],
                ),
                Message(role=Role.ROLE_USER, parts=[Part(text='no id')]),
            ],
        )
    )
    reused = _user_message('m-1')
    agent_id = _user_message('agent-1')
    no_id = Message(role=Role.ROLE_USER, parts=[Part(text='no id again')])

    for message in (reused, agent_id, no_id):
        await tm.append_client_message(message)

    task = await tm.get_task()
    assert task is not None
    assert list(task.history[-3:]) == [reused, agent_id, no_id]
    assert task.generation == 4


@pytest.mark.asyncio
async def test_deduplicate_skips_only_a_seen_id_of_the_same_role() -> None:
    tm = _manager()
    await tm.save_task_event(
        Task(
            id='t-1',
            context_id='c-1',
            status=TaskStatus(state=TaskState.TASK_STATE_INPUT_REQUIRED),
            history=[
                _user_message('m-1'),
                Message(
                    message_id='agent-1',
                    role=Role.ROLE_AGENT,
                    parts=[Part(text='ask')],
                ),
                Message(role=Role.ROLE_USER, parts=[Part(text='no id')]),
            ],
        )
    )

    skipped = await tm.append_client_message(
        _user_message('m-1'), deduplicate=True
    )
    assert skipped.generation == 1
    assert len(skipped.history) == 3

    agent_id = _user_message('agent-1')
    no_id = Message(role=Role.ROLE_USER, parts=[Part(text='no id again')])
    await tm.append_client_message(agent_id, deduplicate=True)
    task = await tm.append_client_message(no_id, deduplicate=True)

    assert list(task.history[-2:]) == [agent_id, no_id]
    assert task.generation == 3


@pytest.mark.asyncio
async def test_client_message_goes_through_update_with_message() -> None:
    seen: list[str] = []

    class TracingTaskManager(TaskManager):
        def update_with_message(self, message: Message, task: Task) -> Task:
            seen.append(message.message_id)
            return super().update_with_message(message, task)

    tm = TracingTaskManager(
        task_store=InMemoryTaskStore(),
        context=ServerCallContext(),
        task_id='t-1',
        context_id='c-1',
        initial_message=None,
    )
    await tm.save_task_event(_status(TaskState.TASK_STATE_INPUT_REQUIRED))

    task = await tm.append_client_message(_user_message('m-2'))

    assert seen == ['m-2']
    assert task.history[-1].message_id == 'm-2'
    assert task.generation == 2


def _ts(seconds: int) -> Timestamp:
    return Timestamp(seconds=seconds)


FUTURE = 2_000_000_000


def _manager_with_request(store=None) -> TaskManager:
    return TaskManager(
        task_store=store or InMemoryTaskStore(),
        context=ServerCallContext(),
        task_id='t-1',
        context_id='c-1',
        initial_message=_user_message('m-1'),
    )


@pytest.mark.asyncio
async def test_timeline_records_messages_and_statuses_by_generation() -> None:
    tm = _manager_with_request()
    await tm.save_task_event(_status(TaskState.TASK_STATE_INPUT_REQUIRED))
    await tm.save_task_event(_artifact())
    task = await tm.append_client_message(_user_message('m-2'))

    # The request message and the first status are saved in one write.
    assert [(e.generation, e.WhichOneof('entry')) for e in task.timeline] == [
        (1, 'message'),
        (1, 'status'),
        (3, 'message'),
    ]
    assert task.timeline[2].message.message_id == 'm-2'


@pytest.mark.asyncio
async def test_agent_task_timeline_and_artifact_bounds_are_reset() -> None:
    tm = _manager_with_request()
    task = Task(
        id='t-1',
        context_id='c-1',
        status=TaskStatus(state=TaskState.TASK_STATE_SUBMITTED),
        artifacts=[Artifact(artifact_id='a-1', start_generation=7)],
        timeline=[TimelineEntry(generation=42)],
    )
    await tm.save_task_event(task)

    assert [(e.generation, e.message.message_id) for e in task.timeline] == [
        (1, 'm-1')
    ]
    assert task.artifacts[0].start_generation == 1
    assert task.artifacts[0].end_generation == 1


@pytest.mark.asyncio
async def test_duplicate_client_message_adds_no_entry() -> None:
    tm = _manager()
    await tm.save_task_event(_status(TaskState.TASK_STATE_INPUT_REQUIRED))
    await tm.append_client_message(_user_message('m-2'), deduplicate=True)
    task = await tm.append_client_message(
        _user_message('m-2'), deduplicate=True
    )

    assert task.generation == 2
    assert len(task.timeline) == 2


@pytest.mark.asyncio
async def test_artifact_keeps_start_generation_on_append_and_overwrite() -> (
    None
):
    tm = _manager()
    await tm.save_task_event(_status(TaskState.TASK_STATE_WORKING))
    created = _artifact()
    await tm.save_task_event(created)
    chunk = _artifact()
    chunk.append = True
    await tm.save_task_event(chunk)
    overwrite = _artifact()
    task = await tm.save_task_event(overwrite)

    bounds = [
        (e.artifact.start_generation, e.artifact.end_generation)
        for e in (created, chunk, overwrite)
    ]
    assert bounds == [(2, 2), (2, 3), (2, 4)]
    assert task is not None
    stored = task.artifacts[0]
    assert (stored.start_generation, stored.end_generation) == (2, 4)
    assert len(stored.parts) == 1


@pytest.mark.asyncio
async def test_append_sets_start_generation_of_pre_1_1_artifact() -> None:
    store = _RecordingVersionedStore()
    store.task = Task(
        id='t-1',
        context_id='c-1',
        status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
        artifacts=[Artifact(artifact_id='a-1', parts=[Part(text='x')])],
        generation=5,
    )
    store.version = TaskVersion(5)
    chunk = _artifact()
    chunk.append = True
    task = await _manager(store).save_task_event(chunk)

    assert task is not None
    assert task.artifacts[0].start_generation == 6
    assert task.artifacts[0].end_generation == 6
    assert chunk.artifact.start_generation == 6


@pytest.mark.asyncio
async def test_status_timestamps_match_and_never_go_back() -> None:
    tm = _manager()
    late = _status(TaskState.TASK_STATE_WORKING)
    late.status.timestamp.CopyFrom(_ts(FUTURE))
    await tm.save_task_event(late)

    early = _status(TaskState.TASK_STATE_INPUT_REQUIRED)
    early.status.timestamp.CopyFrom(_ts(1_000))
    task = await tm.save_task_event(early)

    assert task is not None
    entry = task.timeline[-1]
    assert early.timestamp == _ts(FUTURE)
    assert early.status.timestamp == early.timestamp
    assert entry.timestamp == early.timestamp
    assert entry.status.timestamp == early.timestamp
    assert task.updated_at == early.timestamp


@pytest.mark.asyncio
async def test_message_and_artifact_writes_set_updated_at() -> None:
    store = _RecordingVersionedStore()
    tm = _manager(store)
    await tm.save_task_event(_status(TaskState.TASK_STATE_INPUT_REQUIRED))
    task = await tm.append_client_message(_user_message('m-2'))

    message_event = store.events[-1]
    assert message_event.HasField('timestamp')
    assert task.timeline[-1].timestamp == message_event.timestamp
    assert task.updated_at == message_event.timestamp

    artifact_event = _artifact()
    task = await tm.save_task_event(artifact_event)
    assert task is not None
    assert artifact_event.artifact.HasField('updated_at')
    assert task.artifacts[0].updated_at == artifact_event.artifact.updated_at
    assert task.updated_at == artifact_event.artifact.updated_at
    assert len(task.timeline) == 2


@pytest.mark.asyncio
async def test_created_at_is_set_once_and_agent_status_time_is_kept() -> None:
    tm = _manager_with_request()
    task = Task(
        id='t-1',
        context_id='c-1',
        status=TaskStatus(
            state=TaskState.TASK_STATE_SUBMITTED, timestamp=_ts(1_000)
        ),
    )
    await tm.save_task_event(task)
    created = Timestamp()
    created.CopyFrom(task.created_at)

    assert task.HasField('created_at')
    assert task.updated_at == created
    assert task.timeline[0].timestamp == created
    assert task.status.timestamp == _ts(1_000)

    later = await tm.save_task_event(_status(TaskState.TASK_STATE_COMPLETED))
    assert later is not None
    assert later.created_at == created


@pytest.mark.asyncio
async def test_fail_task_appends_entry_with_event_timestamp() -> None:
    store = _RecordingVersionedStore()
    store.task = Task(
        id='t-1',
        context_id='c-1',
        status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
        generation=3,
        updated_at=_ts(FUTURE),
    )
    store.version = TaskVersion(3)

    failed = await fail_task(store, 't-1', ServerCallContext())

    assert failed is not None
    entry = failed.task.timeline[-1]
    assert entry.generation == failed.event.generation == 4
    assert entry.status.state == TaskState.TASK_STATE_FAILED
    assert failed.event.timestamp == _ts(FUTURE)
    assert entry.timestamp == failed.event.timestamp
    assert failed.event.status.timestamp == failed.event.timestamp
    assert failed.task.updated_at == failed.event.timestamp


def test_record_status_change_sets_timeline_fields() -> None:
    task = Task(
        id='t-1',
        context_id='c-1',
        status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
        generation=3,
        updated_at=_ts(FUTURE),
    )
    status = TaskStatus(state=TaskState.TASK_STATE_CANCELED)

    generation, ts = _record_status_change(
        task, status, tracks_generations=True
    )

    assert generation == task.generation == 4
    assert ts == _ts(FUTURE)
    assert task.status.state == TaskState.TASK_STATE_CANCELED
    assert task.status.timestamp == ts
    assert task.updated_at == ts
    assert task.timeline[-1].generation == 4
    assert task.timeline[-1].timestamp == ts


def test_record_status_change_without_generations() -> None:
    task = Task(id='t-1', generation=5)

    generation, ts = _record_status_change(
        task,
        TaskStatus(state=TaskState.TASK_STATE_CANCELED),
        tracks_generations=False,
    )

    assert generation == task.generation == 0
    assert not task.timeline
    assert task.updated_at == ts
