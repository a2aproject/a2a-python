"""TaskManager assigns `generation`: 1 at creation, +1 on every write."""

import asyncio
import contextlib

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
from a2a.server.tasks.task_manager import (
    _current_write,
    _record_status_change,
)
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
from a2a.utils.errors import InvalidParamsError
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
    assert task.artifacts[0].role == Role.ROLE_AGENT


@pytest.mark.asyncio
async def test_duplicate_client_message_adds_no_entry() -> None:
    # A repeated message_id is skipped only with deduplicate=True.
    tm = _manager()
    await tm.save_task_event(_status(TaskState.TASK_STATE_INPUT_REQUIRED))
    await tm.append_client_message(_user_message('m-2'), deduplicate=True)
    task = await tm.append_client_message(
        _user_message('m-2'), deduplicate=True
    )

    assert task.generation == 2
    assert len(task.timeline) == 2


@pytest.mark.asyncio
async def test_repeated_client_message_adds_an_entry_by_default() -> None:
    tm = _manager()
    await tm.save_task_event(_status(TaskState.TASK_STATE_INPUT_REQUIRED))
    await tm.append_client_message(_user_message('m-2'))
    task = await tm.append_client_message(_user_message('m-2'))

    assert task.generation == 3
    assert [(e.generation, e.WhichOneof('entry')) for e in task.timeline] == [
        (1, 'status'),
        (2, 'message'),
        (3, 'message'),
    ]
    assert [m.message_id for m in task.history][-2:] == ['m-2', 'm-2']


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
    assert [e.artifact.role for e in (created, chunk, overwrite)] == [
        Role.ROLE_AGENT
    ] * 3
    assert task is not None
    stored = task.artifacts[0]
    assert (stored.start_generation, stored.end_generation) == (2, 4)
    assert stored.role == Role.ROLE_AGENT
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
    assert task.artifacts[0].role == chunk.artifact.role == Role.ROLE_AGENT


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
    # The agent's earlier status time is raised: the times the server
    # records do not go back, and `status.timestamp` equals them.
    assert early.status.timestamp == early.timestamp
    assert task.status.timestamp == early.timestamp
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


class _UntrackedTimelineStore(_RecordingVersionedStore):
    """Tracks generations but not timelines, like a table before 9d1e6b2f4a85."""

    def __init__(self, *, tracks_generations: bool = True) -> None:
        super().__init__()
        self._tracks_generations = tracks_generations

    @property
    def tracks_generations(self) -> bool:
        return self._tracks_generations

    @property
    def tracks_timeline(self) -> bool:
        return False


@pytest.mark.asyncio
async def test_untracked_timeline_leaves_timeline_fields_unset() -> None:
    store = _UntrackedTimelineStore()
    tm = TaskManager(
        task_store=store,
        context=ServerCallContext(),
        task_id='t-1',
        context_id='c-1',
        initial_message=_user_message('m-1'),
    )
    await tm.save_task_event(_status(TaskState.TASK_STATE_INPUT_REQUIRED))
    message_task = await tm.append_client_message(_user_message('m-2'))
    artifact_event = _artifact()
    task = await tm.save_task_event(artifact_event)

    assert task is not None
    for t in (message_task, task, store.task, await tm.get_task()):
        assert t is not None
        assert not t.timeline
        assert not t.HasField('created_at')
        assert not t.HasField('updated_at')
    assert task.generation == 3
    for artifact in (task.artifacts[0], artifact_event.artifact):
        assert (artifact.start_generation, artifact.end_generation) == (0, 0)
        assert not artifact.HasField('updated_at')
        assert artifact.role == Role.ROLE_UNSPECIFIED
    assert store.events[0].HasField('timestamp')
    assert store.events[1].HasField('timestamp')


@pytest.mark.asyncio
async def test_untracked_generations_zero_artifact_bounds() -> None:
    store = _UntrackedTimelineStore(tracks_generations=False)
    tm = _manager(store)
    await tm.save_task_event(_status(TaskState.TASK_STATE_WORKING))
    artifact_event = _artifact()
    task = await tm.save_task_event(artifact_event)

    assert task is not None
    assert task.generation == 0
    assert not task.timeline
    stored = store.task
    assert stored is not None
    for artifact in (
        task.artifacts[0],
        stored.artifacts[0],
        artifact_event.artifact,
    ):
        assert (artifact.start_generation, artifact.end_generation) == (0, 0)
        assert not artifact.HasField('updated_at')
        assert artifact.role == Role.ROLE_UNSPECIFIED


@pytest.mark.asyncio
async def test_fail_task_untracked_timeline_records_generation_only() -> None:
    store = _UntrackedTimelineStore()
    store.task = Task(
        id='t-1',
        context_id='c-1',
        status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
        generation=3,
    )
    store.version = TaskVersion(3)

    failed = await fail_task(store, 't-1', ServerCallContext())

    assert failed is not None
    assert failed.task.generation == failed.event.generation == 4
    assert not failed.task.timeline
    assert not failed.task.HasField('updated_at')
    assert failed.event.HasField('timestamp')
    assert failed.event.status.timestamp == failed.event.timestamp


def _assert_no_timeline_fields(task: Task) -> None:
    assert not task.timeline
    assert not task.HasField('created_at')
    assert not task.HasField('updated_at')
    for artifact in task.artifacts:
        assert artifact.start_generation == artifact.end_generation == 0
        assert not artifact.HasField('updated_at')
        assert artifact.role == Role.ROLE_UNSPECIFIED


@pytest.mark.asyncio
async def test_untracked_timeline_keeps_first_event_agent_timestamps() -> None:
    # Without timelines nothing is clamped, so the first event of a new task
    # is treated like every later one.
    store = _UntrackedTimelineStore()
    tm = _manager(store)
    first = _status(TaskState.TASK_STATE_WORKING)
    first.status.timestamp.CopyFrom(_ts(1_000))
    await tm.save_task_event(first)
    second = _status(TaskState.TASK_STATE_INPUT_REQUIRED)
    second.status.timestamp.CopyFrom(_ts(2_000))
    task = await tm.save_task_event(second)

    assert task is not None
    assert first.status.timestamp == first.timestamp == _ts(1_000)
    assert second.status.timestamp == second.timestamp == _ts(2_000)
    assert store.task is not None
    assert store.task.status.timestamp == _ts(2_000)
    _assert_no_timeline_fields(task)


@pytest.mark.asyncio
async def test_status_timestamp_is_the_event_timestamp() -> None:
    tm = _manager()
    unset = _status(TaskState.TASK_STATE_WORKING)
    task = await tm.save_task_event(unset)
    assert task is not None
    assert unset.status.HasField('timestamp')
    assert unset.status.timestamp == unset.timestamp == task.updated_at

    supplied = _status(TaskState.TASK_STATE_COMPLETED)
    supplied.status.timestamp.CopyFrom(_ts(1_000))
    task = await tm.save_task_event(supplied)
    assert task is not None
    assert supplied.timestamp.seconds > 1_000
    assert supplied.timestamp == task.updated_at
    assert supplied.status.timestamp == supplied.timestamp
    assert task.status.timestamp == supplied.timestamp
    assert task.timeline[-1].timestamp == supplied.timestamp
    assert task.timeline[-1].status.timestamp == supplied.timestamp


@pytest.mark.asyncio
async def test_replacement_task_status_timestamp_is_the_write_time() -> None:
    tm = _manager()
    await tm.save_task_event(_status(TaskState.TASK_STATE_WORKING))
    current = await tm.get_task()
    assert current is not None

    replacement = Task()
    replacement.CopyFrom(current)
    replacement.status.CopyFrom(
        TaskStatus(state=TaskState.TASK_STATE_COMPLETED, timestamp=_ts(1_000))
    )
    await tm.save_task_event(replacement)

    assert replacement.updated_at.seconds > 1_000
    assert replacement.status.timestamp == replacement.updated_at
    assert replacement.timeline[-1].timestamp == replacement.updated_at
    stored = await tm.task_store.get('t-1', ServerCallContext())
    assert stored is not None
    assert stored.status.timestamp == replacement.updated_at


@pytest.mark.asyncio
async def test_record_status_change_sets_status_timestamp_to_write_time() -> (
    None
):
    task = Task(
        id='t-1',
        status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
        generation=2,
        updated_at=_ts(FUTURE),
    )
    status = TaskStatus(state=TaskState.TASK_STATE_FAILED, timestamp=_ts(5))

    generation, ts = _record_status_change(
        task, status, tracks_generations=True, tracks_timeline=True
    )

    assert generation == 3
    assert ts == task.updated_at == _ts(FUTURE)
    assert status.timestamp == task.status.timestamp == ts
    assert task.timeline[-1].timestamp == ts
    assert task.timeline[-1].status.timestamp == ts


@pytest.mark.asyncio
async def test_second_task_event_keeps_created_at_timeline_and_starts() -> None:
    tm = _manager_with_request()
    first = Task(
        id='t-1',
        context_id='c-1',
        status=TaskStatus(state=TaskState.TASK_STATE_SUBMITTED),
        artifacts=[Artifact(artifact_id='a-1')],
    )
    await tm.save_task_event(first)
    created = Timestamp()
    created.CopyFrom(first.created_at)
    await tm.save_task_event(_status(TaskState.TASK_STATE_WORKING))

    replacement = Task(
        id='t-1',
        context_id='c-1',
        status=TaskStatus(state=TaskState.TASK_STATE_COMPLETED),
        artifacts=[Artifact(artifact_id='a-1'), Artifact(artifact_id='a-2')],
        timeline=[TimelineEntry(generation=42)],
    )
    task = await tm.save_task_event(replacement)

    assert task is not None
    assert task.generation == 3
    assert task.created_at == created
    assert [(e.generation, e.WhichOneof('entry')) for e in task.timeline] == [
        (1, 'message'),
        (2, 'status'),
        (3, 'status'),
    ]
    assert task.timeline[-1].status.state == TaskState.TASK_STATE_COMPLETED
    assert task.timeline[-1].timestamp == task.updated_at
    assert [
        (a.artifact_id, a.start_generation, a.end_generation)
        for a in task.artifacts
    ] == [('a-1', 1, 3), ('a-2', 3, 3)]
    assert [a.role for a in task.artifacts] == [Role.ROLE_AGENT] * 2


@pytest.mark.asyncio
async def test_failed_save_leaves_no_server_stamp_on_the_event() -> None:
    store = _RecordingVersionedStore()
    tm = _manager(store)
    await tm.save_task_event(_status(TaskState.TASK_STATE_WORKING))
    await tm.save_task_event(_artifact())

    status = _status(TaskState.TASK_STATE_COMPLETED)
    store.reject_next_save = True
    with pytest.raises(ConcurrentTaskModificationError):
        await tm.save_task_event(status)
    assert not status.status.HasField('timestamp')
    assert not status.HasField('timestamp')
    # As before the timeline, the event keeps the generation it was given.
    assert status.generation == 3

    artifact = _artifact()
    artifact.artifact.metadata['k'] = 'v'
    store.reject_next_save = True
    with pytest.raises(ConcurrentTaskModificationError):
        await tm.save_task_event(artifact)
    assert not artifact.artifact.HasField('updated_at')
    assert artifact.artifact.start_generation == 0
    assert artifact.artifact.end_generation == 0
    assert artifact.artifact.role == Role.ROLE_UNSPECIFIED
    assert artifact.artifact.metadata['k'] == 'v'
    assert artifact.generation == 3

    task = Task(
        id='t-1',
        context_id='c-1',
        status=TaskStatus(state=TaskState.TASK_STATE_COMPLETED),
        artifacts=[Artifact(artifact_id='a-1')],
    )
    store.reject_next_save = True
    with pytest.raises(ConcurrentTaskModificationError):
        await tm.save_task_event(task)
    assert not task.status.HasField('timestamp')
    assert not task.timeline
    assert not task.HasField('created_at')
    assert not task.HasField('updated_at')
    assert not task.artifacts[0].HasField('updated_at')
    assert task.artifacts[0].start_generation == 0
    assert task.artifacts[0].role == Role.ROLE_UNSPECIFIED
    assert task.generation == 3

    saved = await tm.save_task_event(status)
    assert saved is not None
    assert status.status.timestamp == status.timestamp == saved.updated_at


@pytest.mark.asyncio
async def test_event_is_restored_on_any_exception_from_the_write() -> None:
    class _Boom(BaseException):
        pass

    class _CancelledSaveStore(_RecordingVersionedStore):
        async def save(self, task, *, event, prev, prev_version, context):
            raise _Boom

    tm = _manager(_CancelledSaveStore())
    event = _status(TaskState.TASK_STATE_WORKING)
    with pytest.raises(_Boom):
        await tm.save_task_event(event)
    assert not event.status.HasField('timestamp')
    assert not event.HasField('timestamp')
    assert event.generation == 1


@pytest.mark.asyncio
async def test_failed_client_message_leaves_no_timestamp_on_its_event() -> None:
    store = _RecordingVersionedStore()
    tm = _manager(store)
    await tm.save_task_event(_status(TaskState.TASK_STATE_INPUT_REQUIRED))
    event = TaskMessageUpdateEvent(
        task_id='t-1', context_id='c-1', message=_user_message('m-2')
    )
    store.reject_next_save = True
    with pytest.raises(ConcurrentTaskModificationError):
        await tm.append_client_message(_user_message('m-2'), event=event)
    assert not event.HasField('timestamp')
    assert event.generation == 2

    task = await tm.append_client_message(_user_message('m-2'), event=event)
    assert event.timestamp == task.updated_at


@pytest.mark.asyncio
async def test_failed_save_without_timeline_does_not_copy_the_event() -> None:
    from unittest.mock import patch

    store = _RecordingVersionedStore()
    tm = _manager(store, record_timeline=False)
    await tm.save_task_event(_status(TaskState.TASK_STATE_WORKING))
    event = _status(TaskState.TASK_STATE_COMPLETED)
    store.reject_next_save = True
    with (
        patch.object(TaskManager, '_restore_event') as restore,
        pytest.raises(ConcurrentTaskModificationError),
    ):
        await tm.save_task_event(event)
    restore.assert_not_called()
    assert event.generation == 2
    assert not event.status.HasField('timestamp')


class _HookPlugins:
    """Plugin manager whose task hook runs `hook` with each event."""

    has_task_hooks = True

    def __init__(self, hook=None) -> None:
        self.hook = hook

    async def on_task_event(self, info) -> None:
        if self.hook is not None:
            hook, self.hook = self.hook, None
            await hook(info)


class _RaisingNotifier:
    def __init__(self) -> None:
        self.armed = False

    def notify(self, task_id: str) -> None:
        if self.armed:
            self.armed = False
            raise RuntimeError('notifier failed')


async def _hook_cancelled(tm: TaskManager, info) -> None:
    raise asyncio.CancelledError


async def _hook_reenters_then_cancelled(tm: TaskManager, info) -> None:
    await tm.save_task_event(_status(TaskState.TASK_STATE_WORKING))
    raise asyncio.CancelledError


def _save_status(tm: TaskManager):
    event = _status(TaskState.TASK_STATE_INPUT_REQUIRED)
    return event, tm.save_task_event(event)


def _append_message(tm: TaskManager):
    event = TaskMessageUpdateEvent(
        task_id='t-1', context_id='c-1', message=_user_message('m-2')
    )
    return event, tm.append_client_message(_user_message('m-2'), event=event)


@pytest.mark.asyncio
@pytest.mark.parametrize('write', [_save_status, _append_message])
@pytest.mark.parametrize(
    'failure', ['notifier', 'hook_cancelled', 'hook_reenters_then_cancelled']
)
async def test_failure_after_the_store_accepted_the_write_keeps_the_stamps(
    write, failure: str
) -> None:
    store = _RecordingVersionedStore()
    notifier = _RaisingNotifier()
    plugins = _HookPlugins()
    tm = _manager(store, plugins=plugins, change_notifier=notifier)
    await tm.save_task_event(_status(TaskState.TASK_STATE_SUBMITTED))

    if failure == 'notifier':
        notifier.armed = True
        expected: type[BaseException] = RuntimeError
    else:
        hook = (
            _hook_cancelled
            if failure == 'hook_cancelled'
            else _hook_reenters_then_cancelled
        )

        async def run_hook(info) -> None:
            await hook(tm, info)

        plugins.hook = run_hook
        expected = asyncio.CancelledError

    event, call = write(tm)
    with pytest.raises(expected):
        await call
    assert store.events[1] is event
    assert event.HasField('timestamp')
    assert event.generation == 2
    if isinstance(event, TaskStatusUpdateEvent):
        assert event.status.HasField('timestamp')
    assert store.task is not None
    stored = [e for e in store.task.timeline if e.generation == 2]
    assert stored[0].timestamp == event.timestamp


@pytest.mark.asyncio
async def test_concurrent_save_does_not_restore_an_accepted_event() -> None:
    store = _RecordingVersionedStore()
    plugins = _HookPlugins()
    tm = _manager(store, plugins=plugins)
    await tm.save_task_event(_status(TaskState.TASK_STATE_SUBMITTED))

    in_hook = asyncio.Event()
    release = asyncio.Event()

    async def first_hook(info) -> None:
        in_hook.set()
        await release.wait()
        raise RuntimeError('hook failed')

    plugins.hook = first_hook
    first = _status(TaskState.TASK_STATE_WORKING)
    second = _status(TaskState.TASK_STATE_INPUT_REQUIRED)
    first_save = asyncio.create_task(tm.save_task_event(first))
    await in_hook.wait()
    await tm.save_task_event(second)
    release.set()
    with pytest.raises(RuntimeError):
        await first_save

    assert first.HasField('timestamp')
    assert first.status.HasField('timestamp')
    assert first.generation == 2
    assert second.HasField('timestamp')
    assert second.generation == 3


@pytest.mark.asyncio
async def test_save_without_timeline_neither_copies_nor_keeps_the_event() -> (
    None
):
    store = _RecordingVersionedStore()
    tm = _manager(store, record_timeline=False)
    await tm.save_task_event(_status(TaskState.TASK_STATE_WORKING))
    saved = _status(TaskState.TASK_STATE_INPUT_REQUIRED)
    failed = _status(TaskState.TASK_STATE_COMPLETED)

    copied_from: list = []
    copy_from = TaskStatusUpdateEvent.CopyFrom

    def spy(self, other) -> None:
        copied_from.append(other)
        copy_from(self, other)

    TaskStatusUpdateEvent.CopyFrom = spy
    try:
        await tm.save_task_event(saved)
        store.reject_next_save = True
        with pytest.raises(ConcurrentTaskModificationError):
            await tm.save_task_event(failed)
    finally:
        TaskStatusUpdateEvent.CopyFrom = copy_from

    assert not any(e is saved or e is failed for e in copied_from)
    held = [
        name
        for name, value in vars(tm).items()
        if value is saved or value is failed
    ]
    assert held == []


@pytest.mark.asyncio
@pytest.mark.parametrize('write', [_save_status, _append_message])
async def test_task_started_in_a_hook_keeps_no_manager_or_event(write) -> None:
    store = _RecordingVersionedStore()
    plugins = _HookPlugins()
    tm = _manager(store, plugins=plugins)
    await tm.save_task_event(_status(TaskState.TASK_STATE_SUBMITTED))

    release = asyncio.Event()
    workers: list[asyncio.Task] = []

    async def worker():  # noqa: ANN202
        # Runs in a copy of the context of the call that started it.
        await release.wait()
        return _current_write.get()

    async def hook(info) -> None:
        workers.append(asyncio.create_task(worker()))

    plugins.hook = hook
    _, call = write(tm)
    await call
    release.set()
    marker = await workers[0]

    assert marker is not None
    assert marker.manager is None
    assert marker.event is None


@pytest.mark.asyncio
async def test_saving_the_cached_task_back_keeps_its_timeline() -> None:
    tm = _manager_with_request()
    await tm.save_task_event(
        Task(
            id='t-1',
            context_id='c-1',
            status=TaskStatus(state=TaskState.TASK_STATE_SUBMITTED),
            artifacts=[Artifact(artifact_id='a-1')],
        )
    )
    await tm.save_task_event(_status(TaskState.TASK_STATE_WORKING))
    cur = await tm.get_task()
    assert cur is not None
    created = Timestamp()
    created.CopyFrom(cur.created_at)
    before = list(cur.timeline)
    cur.status.state = TaskState.TASK_STATE_COMPLETED
    cur.status.ClearField('timestamp')
    cur.artifacts.add(artifact_id='a-2')

    task = await tm.save_task_event(cur)

    assert task is cur
    assert task.created_at == created
    assert list(task.timeline[:-1]) == before
    assert [(e.generation, e.WhichOneof('entry')) for e in task.timeline] == [
        (1, 'message'),
        (2, 'status'),
        (3, 'status'),
    ]
    assert task.timeline[-1].status.state == TaskState.TASK_STATE_COMPLETED
    assert task.timeline[-1].timestamp == task.updated_at
    assert [
        (a.artifact_id, a.start_generation, a.end_generation)
        for a in task.artifacts
    ] == [('a-1', 1, 3), ('a-2', 3, 3)]
    assert [a.role for a in task.artifacts] == [Role.ROLE_AGENT] * 2


class _SpyVersionedStore(_RecordingVersionedStore):
    """Records every store call by name."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[str] = []

    async def save(self, task, *, event, prev, prev_version, context):
        self.calls.append('save')
        self.prev_versions = [*getattr(self, 'prev_versions', []), prev_version]
        return await super().save(
            task,
            event=event,
            prev=prev,
            prev_version=prev_version,
            context=context,
        )

    async def get(self, task_id, context):
        self.calls.append('get')
        return await super().get(task_id, context)


@pytest.mark.asyncio
async def test_task_event_on_a_fresh_manager_does_not_read_the_store() -> None:
    # A manager that does not hold the task stamps a Task event as a new
    # task and keeps the create-only version check of a versioned store.
    store = _SpyVersionedStore()
    store.task = Task(
        id='t-1',
        context_id='c-1',
        status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
        generation=4,
        created_at=_ts(1_000),
        timeline=[TimelineEntry(generation=1)],
    )
    store.version = TaskVersion(4)
    tm = _manager(store)
    task = await tm.save_task_event(
        Task(
            id='t-1',
            context_id='c-1',
            status=TaskStatus(state=TaskState.TASK_STATE_CANCELED),
        )
    )

    assert store.calls == ['save']
    assert store.prev_versions == [TaskVersion.MISSING]
    assert task is not None
    assert task.generation == 1
    assert task.created_at != _ts(1_000)
    assert not task.timeline


@pytest.mark.asyncio
async def test_task_event_on_a_mock_store_works_without_a_read() -> None:
    from unittest.mock import AsyncMock

    from a2a.server.tasks.task_store import TaskStore

    store = AsyncMock(spec=TaskStore)
    store.tracks_generations = True
    store.tracks_timeline = True
    task = Task(
        id='t-1',
        context_id='c-1',
        status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
    )
    await _manager(store).save_task_event(task)

    store.get.assert_not_awaited()
    store.save.assert_awaited_once()
    assert task.generation == 1


@pytest.mark.asyncio
async def test_task_event_without_stored_task_creates_it() -> None:
    store = _RecordingVersionedStore()
    tm = _manager_with_request(store)
    task = Task(
        id='t-1',
        context_id='c-1',
        status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
        artifacts=[Artifact(artifact_id='a-1', start_generation=7)],
    )
    await tm.save_task_event(task)

    assert task.generation == 1
    assert task.HasField('created_at')
    assert [(e.generation, e.WhichOneof('entry')) for e in task.timeline] == [
        (1, 'message')
    ]
    assert (
        task.artifacts[0].start_generation,
        task.artifacts[0].end_generation,
    ) == (1, 1)
    assert task.artifacts[0].role == Role.ROLE_AGENT
    assert store.task is not None
    assert store.task.artifacts[0].role == Role.ROLE_AGENT


class _LearnsFlagsInSaveStore(_RecordingVersionedStore):
    """Reports tracking until its first `save()`, like a lazy database store.

    The table has no timeline columns: the stored copy drops what is
    untracked, as `DatabaseTaskStore._to_orm` does.
    """

    def __init__(self) -> None:
        super().__init__()
        self.saves = 0
        self.gets = 0

    @property
    def tracks_timeline(self) -> bool:
        return self.saves == 0

    async def save(self, task, *, event, prev, prev_version, context):
        self.saves += 1
        version = await super().save(
            task,
            event=event,
            prev=prev,
            prev_version=prev_version,
            context=context,
        )
        assert self.task is not None
        self.task.ClearField('timeline')
        self.task.ClearField('created_at')
        self.task.ClearField('updated_at')
        for artifact in self.task.artifacts:
            artifact.ClearField('start_generation')
            artifact.ClearField('end_generation')
            artifact.ClearField('updated_at')
            artifact.ClearField('role')
        return version

    async def get(self, task_id, context):
        self.gets += 1
        return await super().get(task_id, context)


@pytest.mark.asyncio
async def test_task_event_on_a_lazy_store_without_a_prior_read() -> None:
    store = _LearnsFlagsInSaveStore()
    tm = TaskManager(
        task_store=store,
        context=ServerCallContext(),
        task_id=None,
        context_id=None,
        initial_message=_user_message('m-1'),
    )
    task = Task(
        id='t-1',
        context_id='c-1',
        status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
        artifacts=[Artifact(artifact_id='a-1')],
    )
    returned = await tm.save_task_event(task)

    assert store.gets == 0
    assert store.saves == 1
    # The pending event is the Task itself; it reaches the store and the
    # subscribers, and is what the manager caches.
    assert returned is task
    assert store.events == [task]
    assert store.task is not None
    for t in (returned, store.task, await tm.get_task()):
        assert t is not None
        _assert_no_timeline_fields(t)
    assert task.status.HasField('timestamp')


@pytest.mark.asyncio
async def test_ensure_task_id_on_a_lazy_store_without_a_prior_read() -> None:
    store = _LearnsFlagsInSaveStore()
    tm = TaskManager(
        task_store=store,
        context=ServerCallContext(),
        task_id=None,
        context_id=None,
        initial_message=_user_message('m-1'),
    )
    returned = await tm.ensure_task_id('t-1', 'c-1')

    assert store.gets == 0
    assert store.saves == 1
    assert store.task is not None
    for t in (returned, store.task, await tm.get_task()):
        assert t is not None
        _assert_no_timeline_fields(t)
    assert returned.status.HasField('timestamp')


@pytest.mark.asyncio
async def test_task_manager_never_calls_initialize_on_a_store() -> None:
    class _StartupHookStore(InMemoryTaskStore):
        calls = 0

        async def initialize(self, config) -> None:  # noqa: ANN001
            type(self).calls += 1

    store = _StartupHookStore()
    tm = _manager_with_request(store)
    await tm.save_task_event(
        Task(
            id='t-1',
            context_id='c-1',
            status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
        )
    )
    await tm.save_task_event(_status(TaskState.TASK_STATE_INPUT_REQUIRED))
    await tm.append_client_message(_user_message('m-2'))
    await tm.save_task_event(_artifact())
    other = TaskManager(
        task_store=store,
        context=ServerCallContext(),
        task_id=None,
        context_id=None,
        initial_message=None,
    )
    await other.ensure_task_id('t-2', 'c-2')

    assert _StartupHookStore.calls == 0


@pytest.mark.asyncio
async def test_replacement_task_uses_its_status_timestamp_as_write_time() -> (
    None
):
    tm = _manager_with_request()
    await tm.save_task_event(
        Task(
            id='t-1',
            context_id='c-1',
            status=TaskStatus(state=TaskState.TASK_STATE_SUBMITTED),
        )
    )
    replacement = Task(
        id='t-1',
        context_id='c-1',
        status=TaskStatus(
            state=TaskState.TASK_STATE_COMPLETED, timestamp=_ts(FUTURE)
        ),
    )
    task = await tm.save_task_event(replacement)

    assert task is not None
    assert task.status.timestamp == _ts(FUTURE)
    assert task.updated_at == _ts(FUTURE)
    assert task.timeline[-1].timestamp == _ts(FUTURE)


def test_base_tracks_timeline_follows_tracks_generations() -> None:
    from a2a.server.tasks.task_store import TaskStore

    class _Plain(TaskStore):
        tracks_generations = False

        async def save(self, task, context):  # noqa: ANN001
            raise NotImplementedError

        async def get(self, task_id, context):  # noqa: ANN001
            raise NotImplementedError

        async def list(self, params, context):  # noqa: ANN001
            raise NotImplementedError

        async def delete(self, task_id, context):  # noqa: ANN001
            raise NotImplementedError

    class _Versioned(_RecordingVersionedStore):
        tracks_generations = False

    assert _Plain().tracks_timeline is False
    assert _Versioned().tracks_timeline is False
    assert _RecordingVersionedStore().tracks_timeline is True


@pytest.mark.asyncio
async def test_record_timeline_false_adds_nothing_of_the_timeline() -> None:
    store = _RecordingVersionedStore()
    tm = TaskManager(
        task_store=store,
        context=ServerCallContext(),
        task_id=None,
        context_id=None,
        initial_message=_user_message('m-1'),
        record_timeline=False,
    )
    first = Task(
        id='t-1',
        context_id='c-1',
        status=TaskStatus(state=TaskState.TASK_STATE_SUBMITTED),
        artifacts=[Artifact(artifact_id='a-1')],
    )
    await tm.save_task_event(first)
    status = _status(TaskState.TASK_STATE_WORKING)
    await tm.save_task_event(status)
    artifact = _artifact()
    await tm.save_task_event(artifact)
    chunk = _artifact()
    chunk.append = True
    await tm.save_task_event(chunk)
    message = await tm.append_client_message(_user_message('m-2'))
    again = Task(
        id='t-1',
        context_id='c-1',
        status=TaskStatus(state=TaskState.TASK_STATE_COMPLETED),
        artifacts=[Artifact(artifact_id='a-1')],
    )
    await tm.save_task_event(again)

    for task in (first, message, again, store.task):
        assert task is not None
        _assert_no_timeline_fields(task)
        assert not task.status.HasField('timestamp')
    for event in store.events:
        if not isinstance(event, Task | TaskArtifactUpdateEvent):
            assert not event.HasField('timestamp')
    assert not status.status.HasField('timestamp')
    assert not artifact.artifact.HasField('updated_at')
    assert artifact.artifact.role == Role.ROLE_UNSPECIFIED
    assert chunk.artifact.role == Role.ROLE_UNSPECIFIED
    assert artifact.generation == 3


class _CallRecordingStore(InMemoryTaskStore):
    """Records the store calls `TaskManager` makes."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[str] = []

    async def save(self, task, context=None) -> None:  # noqa: ANN001
        self.calls.append('save')
        await super().save(task, context)

    async def get(self, task_id, context=None):  # noqa: ANN001, ANN201
        self.calls.append('get')
        return await super().get(task_id, context)

    async def initialize(self) -> None:
        self.calls.append('initialize')


# Store calls per entry point, as made by TaskManager before the timeline:
# (entry, task already stored, expected calls).
_STORE_CALLS = [
    ('task', False, ['save']),
    ('task', True, ['save']),
    ('task_no_id', False, ['save']),
    ('status', False, ['get', 'save']),
    ('status', True, ['get', 'save']),
    ('artifact', False, ['get', 'save']),
    ('artifact', True, ['get', 'save']),
    ('message', False, ['get']),
    ('message', True, ['get', 'save']),
    ('ensure_no_id', False, ['save']),
    ('ensure', False, ['get', 'save']),
    ('ensure', True, ['get']),
    ('process', False, ['get', 'save']),
]


@pytest.mark.asyncio
@pytest.mark.parametrize('record_timeline', [True, False])
@pytest.mark.parametrize(('entry', 'stored', 'expected'), _STORE_CALLS)
async def test_timeline_adds_no_store_call(
    record_timeline: bool, entry: str, stored: bool, expected: list[str]
) -> None:
    store = _CallRecordingStore()
    ctx = ServerCallContext()
    if stored:
        await InMemoryTaskStore.save(
            store,
            Task(
                id='t-1',
                context_id='c-1',
                status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
            ),
            ctx,
        )
    no_id = entry in ('task_no_id', 'ensure_no_id')
    tm = TaskManager(
        task_store=store,
        context=ctx,
        task_id=None if no_id else 't-1',
        context_id=None if no_id else 'c-1',
        initial_message=_user_message('m-1'),
        record_timeline=record_timeline,
    )
    task = Task(
        id='t-1',
        context_id='c-1',
        status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
    )
    calls = {
        'task': lambda: tm.save_task_event(task),
        'task_no_id': lambda: tm.save_task_event(task),
        'status': lambda: tm.save_task_event(
            _status(TaskState.TASK_STATE_WORKING)
        ),
        'artifact': lambda: tm.save_task_event(_artifact()),
        'message': lambda: tm.append_client_message(_user_message('m-2')),
        'ensure_no_id': lambda: tm.ensure_task_id('t-1', 'c-1'),
        'ensure': lambda: tm.ensure_task_id('t-1', 'c-1'),
        'process': lambda: tm.process(_status(TaskState.TASK_STATE_WORKING)),
    }
    with contextlib.suppress(InvalidParamsError):
        await calls[entry]()

    assert store.calls == expected
