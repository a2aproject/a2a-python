"""TaskManager assigns `generation`: 1 at creation, +1 on every write."""

import asyncio
import gc
import weakref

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
from a2a.server.tasks._timeline import cleaned_for, record_status_change
from a2a.server.tasks.task_change_notifier import TaskChangeNotifier
from a2a.server.tasks.task_manager import update_non_terminal_status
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
from a2a.utils.errors import InvalidAgentResponseError, InvalidParamsError
from google.protobuf.timestamp_pb2 import Timestamp
from tests.server.cluster.conftest import VersionedInMemoryTaskStore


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
    message = _user_message('m-2')
    task = await tm.append_client_message(message)

    assert len(store.events) == 2
    assert [e.generation for e in store.events] == [1, 2]
    event = store.events[-1]
    assert isinstance(event, TaskMessageUpdateEvent)
    assert event.generation == 2
    assert event.message.message_id == 'm-2'
    assert task.history[-1] == message
    assert task.generation == 2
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


async def _seed_versioned_task(
    store: VersionedTaskStore,
    state: TaskState = TaskState.TASK_STATE_WORKING,
    *,
    generation: int = 2,
    message: Message | None = None,
    context: ServerCallContext | None = None,
) -> TaskVersion:
    status = TaskStatus(state=state)
    if message is not None:
        status.message.CopyFrom(message)
    return await store.save(
        Task(id='t-1', context_id='c-1', status=status, generation=generation),
        event=None,
        prev=None,
        prev_version=TaskVersion.MISSING,
        context=context or ServerCallContext(),
    )


def _agent_message(message_id: str, text: str) -> Message:
    return Message(
        message_id=message_id,
        role=Role.ROLE_AGENT,
        task_id='t-1',
        context_id='c-1',
        parts=[Part(text=text)],
    )


class _UntrackedTimelineStore(_RecordingVersionedStore):
    """Tracks generations (optionally) but not timelines."""

    def __init__(self, *, tracks_generations: bool = True) -> None:
        super().__init__()
        self._tracks_generations = tracks_generations

    @property
    def tracks_generations(self) -> bool:
        return self._tracks_generations

    @property
    def tracks_timeline(self) -> bool:
        return False


class _RacingStore(VersionedInMemoryTaskStore):
    """Simulates a concurrent transition on the first non-create save."""

    def __init__(self, raced_state: TaskState) -> None:
        super().__init__()
        self._raced_state = raced_state
        self._raced = False

    async def save(
        self, task, *, event, prev, prev_version, context
    ) -> TaskVersion:
        if not self._raced and not prev_version.is_missing:
            self._raced = True
            raced = Task()
            raced.CopyFrom(prev)
            raced.status.state = self._raced_state
            raced.generation += 1
            await super().save(
                raced,
                event=None,
                prev=prev,
                prev_version=prev_version,
                context=context,
            )
        return await super().save(
            task,
            event=event,
            prev=prev,
            prev_version=prev_version,
            context=context,
        )


@pytest.mark.asyncio
async def test_update_non_terminal_status_missing_task() -> None:
    store = VersionedInMemoryTaskStore()
    stored, transition = await update_non_terminal_status(
        store,
        'missing',
        lambda _current: TaskStatus(state=TaskState.TASK_STATE_CANCELED),
        context=ServerCallContext(),
    )
    assert stored is None
    assert transition is None


@pytest.mark.asyncio
async def test_update_non_terminal_status_terminal_task_writes_nothing() -> (
    None
):
    store = VersionedInMemoryTaskStore()
    ctx = ServerCallContext()
    v1 = await _seed_versioned_task(
        store, TaskState.TASK_STATE_COMPLETED, context=ctx
    )
    called = 0

    def build_status(_current: Task) -> TaskStatus:
        nonlocal called
        called += 1
        return TaskStatus(state=TaskState.TASK_STATE_CANCELED)

    stored, transition = await update_non_terminal_status(
        store, 't-1', build_status, context=ctx
    )

    assert called == 0
    assert transition is None
    assert stored is not None
    assert stored.version == v1
    assert stored.task.status.state == TaskState.TASK_STATE_COMPLETED
    assert stored.task.generation == 2


@pytest.mark.asyncio
async def test_update_non_terminal_status_writes_status_and_archives_message() -> (
    None
):
    store = VersionedInMemoryTaskStore()
    ctx = ServerCallContext()
    prior_message = _agent_message('m-prev', 'working')
    await _seed_versioned_task(store, message=prior_message, context=ctx)
    failure_message = _agent_message('m-fail', 'stopped')

    stored, transition = await update_non_terminal_status(
        store,
        't-1',
        lambda _current: TaskStatus(
            state=TaskState.TASK_STATE_FAILED, message=failure_message
        ),
        context=ctx,
    )

    assert stored is not None
    assert transition is not None
    assert transition.stored == stored
    assert transition.from_state == TaskState.TASK_STATE_WORKING
    assert stored.version == TaskVersion(2)
    assert stored.task.status.state == TaskState.TASK_STATE_FAILED
    assert stored.task.status.message == failure_message
    assert stored.task.status.HasField('timestamp')
    assert list(stored.task.history) == [prior_message]
    assert stored.task.generation == 3
    assert transition.event.task_id == 't-1'
    assert transition.event.context_id == 'c-1'
    assert transition.event.status == stored.task.status
    assert transition.event.generation == 3


@pytest.mark.asyncio
async def test_update_non_terminal_status_stamps_zero_generation_when_untracked() -> (
    None
):
    store = _UntrackedTimelineStore(tracks_generations=False)
    ctx = ServerCallContext()
    await _seed_versioned_task(store, context=ctx)

    stored, transition = await update_non_terminal_status(
        store,
        't-1',
        lambda _current: TaskStatus(state=TaskState.TASK_STATE_CANCELED),
        context=ctx,
    )

    assert stored is not None
    assert transition is not None
    assert stored.task.generation == 0
    assert transition.event.generation == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('raced_state', 'expected_calls', 'expected_state', 'expected_gen'),
    [
        (TaskState.TASK_STATE_COMPLETED, 1, TaskState.TASK_STATE_COMPLETED, 2),
        (
            TaskState.TASK_STATE_INPUT_REQUIRED,
            2,
            TaskState.TASK_STATE_CANCELED,
            3,
        ),
    ],
    ids=['to-terminal', 'to-non-terminal'],
)
async def test_update_non_terminal_status_resets_result_on_retry(
    raced_state: TaskState,
    expected_calls: int,
    expected_state: TaskState,
    expected_gen: int,
) -> None:
    store = _RacingStore(raced_state)
    ctx = ServerCallContext()
    await _seed_versioned_task(store, generation=1, context=ctx)
    calls = 0

    def build_status(_current: Task) -> TaskStatus:
        nonlocal calls
        calls += 1
        return TaskStatus(state=TaskState.TASK_STATE_CANCELED)

    stored, transition = await update_non_terminal_status(
        store, 't-1', build_status, context=ctx
    )

    assert calls == expected_calls
    assert stored is not None
    assert stored.task.status.state == expected_state
    assert stored.task.generation == expected_gen
    if raced_state == TaskState.TASK_STATE_COMPLETED:
        assert transition is None
    else:
        assert transition is not None
        assert transition.from_state == raced_state
        assert transition.event.generation == expected_gen


@pytest.mark.asyncio
async def test_client_message_with_a_seen_id_is_saved_by_default() -> None:
    tm = _manager()
    await tm.save_task_event(_status(TaskState.TASK_STATE_INPUT_REQUIRED))
    first = _user_message('m-2')
    reused = _user_message('m-2')
    await tm.append_client_message(first)
    await tm.append_client_message(reused)

    task = await tm.get_task()
    assert task is not None
    assert list(task.history) == [first, reused]
    assert task.generation == 3
    assert [(e.generation, e.WhichOneof('entry')) for e in task.timeline] == [
        (1, 'status'),
        (2, 'message'),
        (3, 'message'),
    ]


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


def _ts(seconds: int) -> Timestamp:
    return Timestamp(seconds=seconds)


FUTURE = 2_000_000_000


def _manager_with_request(store=None, **kwargs) -> TaskManager:
    return TaskManager(
        task_store=store or InMemoryTaskStore(),
        context=ServerCallContext(),
        task_id='t-1',
        context_id='c-1',
        initial_message=_user_message('m-1'),
        **kwargs,
    )


@pytest.mark.asyncio
async def test_timeline_records_messages_and_statuses_by_generation() -> None:
    tm = _manager_with_request()
    await tm.save_task_event(
        Task(
            id='t-1',
            context_id='c-1',
            status=TaskStatus(state=TaskState.TASK_STATE_SUBMITTED),
        )
    )
    await tm.save_task_event(_status(TaskState.TASK_STATE_INPUT_REQUIRED))
    await tm.save_task_event(_artifact())
    task = await tm.append_client_message(_user_message('m-2'))

    # Generation 3 is the artifact update, which leaves a gap in the timeline.
    assert [(e.generation, e.WhichOneof('entry')) for e in task.timeline] == [
        (1, 'message'),
        (2, 'status'),
        (4, 'message'),
    ]
    assert task.timeline[0].message.message_id == 'm-1'
    assert task.timeline[1].status.state == TaskState.TASK_STATE_INPUT_REQUIRED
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


def test_record_status_change_sets_timeline_fields() -> None:
    task = Task(
        id='t-1',
        context_id='c-1',
        status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
        generation=3,
        updated_at=_ts(FUTURE),
    )
    status = TaskStatus(state=TaskState.TASK_STATE_CANCELED)

    generation, ts = record_status_change(
        task, status, tracks_generations=True, tracks_timeline=True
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

    generation, ts = record_status_change(
        task,
        TaskStatus(state=TaskState.TASK_STATE_CANCELED),
        tracks_generations=False,
        tracks_timeline=False,
    )

    assert generation == task.generation == 0
    assert not task.timeline
    assert not task.HasField('updated_at')
    assert task.status.timestamp == ts


def _role_artifact(
    artifact_id: str = 'a-1',
    role: Role = Role.ROLE_UNSPECIFIED,
    *,
    append: bool = False,
) -> TaskArtifactUpdateEvent:
    return TaskArtifactUpdateEvent(
        task_id='t-1',
        context_id='c-1',
        append=append,
        artifact=Artifact(
            artifact_id=artifact_id, parts=[Part(text='x')], role=role
        ),
    )


def _roles(task: Task | None) -> dict[str, int]:
    assert task is not None
    return {a.artifact_id: a.role for a in task.artifacts}


def _assert_no_timeline_fields(task: Task) -> None:
    assert not task.timeline
    assert not task.HasField('created_at')
    assert not task.HasField('updated_at')
    for artifact in task.artifacts:
        assert artifact.start_generation == artifact.end_generation == 0
        assert not artifact.HasField('updated_at')
        assert artifact.role == Role.ROLE_UNSPECIFIED


@pytest.mark.asyncio
@pytest.mark.parametrize('tracks_generations', [True, False])
async def test_untracked_timeline_leaves_timeline_fields_unset(
    tracks_generations: bool,
) -> None:
    store = _UntrackedTimelineStore(tracks_generations=tracks_generations)
    tm = _manager_with_request(store)
    first = Task(
        id='t-1',
        context_id='c-1',
        status=TaskStatus(state=TaskState.TASK_STATE_SUBMITTED),
        artifacts=[Artifact(artifact_id='a-0', role=Role.ROLE_USER)],
    )
    await tm.save_task_event(first)
    await tm.save_task_event(_status(TaskState.TASK_STATE_INPUT_REQUIRED))
    message_task = await tm.append_client_message(_user_message('m-2'))
    created = _role_artifact(role=Role.ROLE_USER)
    await tm.save_task_event(created)
    chunk = _role_artifact(role=Role.ROLE_AGENT, append=True)
    task = await tm.save_task_event(chunk)
    again = Task(
        id='t-1',
        context_id='c-1',
        status=TaskStatus(state=TaskState.TASK_STATE_COMPLETED),
        artifacts=[Artifact(artifact_id='a-1', role=Role.ROLE_AGENT)],
    )
    replaced = await tm.save_task_event(again)

    assert task is not None
    assert replaced is not None
    for t in (
        first,
        message_task,
        task,
        replaced,
        store.task,
        await tm.get_task(),
    ):
        assert t is not None
        _assert_no_timeline_fields(t)
    assert replaced.generation == (6 if tracks_generations else 0)
    for event in (created, chunk):
        assert (
            event.artifact.start_generation,
            event.artifact.end_generation,
        ) == (0, 0)
        assert not event.artifact.HasField('updated_at')
        assert event.artifact.role == Role.ROLE_UNSPECIFIED
    assert store.events[1].HasField('timestamp')
    assert store.events[2].HasField('timestamp')
    for event in store.events:
        if isinstance(event, Task):
            assert all(a.role == Role.ROLE_UNSPECIFIED for a in event.artifacts)
        elif isinstance(event, TaskArtifactUpdateEvent):
            assert event.artifact.role == Role.ROLE_UNSPECIFIED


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


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('supplied_ts', 'clamped'),
    [(1_000, True), (FUTURE, False)],
    ids=['earlier-clamped', 'future-kept'],
)
async def test_replacement_task_status_timestamp_is_the_write_time(
    supplied_ts: int, clamped: bool
) -> None:
    tm = _manager_with_request()
    await tm.save_task_event(_status(TaskState.TASK_STATE_WORKING))
    replacement = Task(
        id='t-1',
        context_id='c-1',
        status=TaskStatus(
            state=TaskState.TASK_STATE_COMPLETED, timestamp=_ts(supplied_ts)
        ),
    )
    task = await tm.save_task_event(replacement)

    assert task is not None
    if clamped:
        assert task.updated_at.seconds > supplied_ts
    else:
        assert task.updated_at == _ts(supplied_ts)
    assert task.status.timestamp == task.updated_at
    assert task.timeline[-1].timestamp == task.updated_at
    stored = await tm.task_store.get('t-1', ServerCallContext())
    assert stored is not None
    assert stored.status.timestamp == task.updated_at


def test_record_status_change_sets_status_timestamp_to_write_time() -> None:
    task = Task(
        id='t-1',
        status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
        generation=2,
        updated_at=_ts(FUTURE),
    )
    status = TaskStatus(state=TaskState.TASK_STATE_FAILED, timestamp=_ts(5))

    generation, ts = record_status_change(
        task, status, tracks_generations=True, tracks_timeline=True
    )

    assert generation == 3
    assert ts == task.updated_at == _ts(FUTURE)
    assert status.timestamp == task.status.timestamp == ts
    assert task.timeline[-1].timestamp == ts
    assert task.timeline[-1].status.timestamp == ts


@pytest.mark.asyncio
async def test_second_task_event_keeps_created_at_timeline_and_starts() -> None:
    store = _RecordingVersionedStore()
    tm = _manager_with_request(store)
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
    assert store.task is not None
    store.task.artifacts.add(artifact_id='client', role=Role.ROLE_USER)
    store.task.artifacts.add(artifact_id='older')
    tm = _manager(store)
    assert await tm.get_task() is not None

    replacement = Task(
        id='t-1',
        context_id='c-1',
        status=TaskStatus(state=TaskState.TASK_STATE_COMPLETED),
        artifacts=[
            Artifact(artifact_id='a-1'),
            Artifact(artifact_id='client', role=Role.ROLE_AGENT),
            Artifact(artifact_id='older', role=Role.ROLE_USER),
            Artifact(artifact_id='a-2', role=Role.ROLE_USER),
        ],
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
        if a.artifact_id in ('a-1', 'a-2')
    ] == [('a-1', 1, 3), ('a-2', 3, 3)]
    expected_roles = {
        'a-1': Role.ROLE_AGENT,
        'client': Role.ROLE_USER,
        'older': Role.ROLE_AGENT,
        'a-2': Role.ROLE_AGENT,
    }
    assert _roles(task) == expected_roles
    assert _roles(store.task) == expected_roles

    store.task.ClearField('created_at')
    tm = _manager(store)
    assert await tm.get_task() is not None
    cleared = Task(
        id='t-1',
        context_id='c-1',
        status=TaskStatus(state=TaskState.TASK_STATE_COMPLETED),
        created_at=_ts(1_000),
    )
    await tm.save_task_event(cleared)
    assert not cleared.HasField('created_at')


@pytest.mark.asyncio
async def test_failed_save_leaves_no_server_stamp_on_the_event() -> None:
    store = _RecordingVersionedStore()
    tm = _manager(store)
    await tm.save_task_event(_status(TaskState.TASK_STATE_WORKING))
    await tm.save_task_event(_artifact())
    assert store.task is not None
    store.task.artifacts.add(artifact_id='client', role=Role.ROLE_USER)
    store.task.artifacts.add(artifact_id='older')
    tm = _manager(store)
    assert await tm.get_task() is not None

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
    assert artifact.artifact.metadata['k'] == 'v'
    assert artifact.generation == 3

    task = Task(
        id='t-1',
        context_id='c-1',
        status=TaskStatus(state=TaskState.TASK_STATE_COMPLETED),
        artifacts=[
            Artifact(artifact_id='a-1'),
            Artifact(artifact_id='client'),
            Artifact(artifact_id='older'),
            Artifact(artifact_id='new'),
        ],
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
    assert task.generation == 3
    assert _roles(task) == {
        'a-1': Role.ROLE_UNSPECIFIED,
        'client': Role.ROLE_UNSPECIFIED,
        'older': Role.ROLE_UNSPECIFIED,
        'new': Role.ROLE_UNSPECIFIED,
    }

    saved_status = await tm.save_task_event(status)
    assert saved_status is not None
    assert (
        status.status.timestamp == status.timestamp == saved_status.updated_at
    )

    saved_task = await tm.save_task_event(task)
    expected_roles = {
        'a-1': Role.ROLE_AGENT,
        'client': Role.ROLE_USER,
        'older': Role.ROLE_AGENT,
        'new': Role.ROLE_AGENT,
    }
    assert _roles(saved_task) == expected_roles
    assert _roles(store.task) == expected_roles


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


class _HookPlugins:
    """Plugin manager whose task hook runs `hook` with each event."""

    has_task_hooks = True

    def __init__(self, hook=None) -> None:
        self.hook = hook

    async def on_task_event(self, info) -> None:
        if self.hook is not None:
            hook, self.hook = self.hook, None
            await hook(info)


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
    'hook', [_hook_cancelled, _hook_reenters_then_cancelled]
)
async def test_failure_after_the_store_accepted_the_write_keeps_the_stamps(
    write, hook
) -> None:
    store = _RecordingVersionedStore()
    plugins = _HookPlugins()
    tm = _manager(store, plugins=plugins)
    await tm.save_task_event(_status(TaskState.TASK_STATE_SUBMITTED))

    async def run_hook(info) -> None:
        await hook(tm, info)

    plugins.hook = run_hook
    event, call = write(tm)
    with pytest.raises(asyncio.CancelledError):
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
async def test_task_started_in_a_hook_keeps_no_manager_or_event() -> None:
    release = asyncio.Event()
    workers: list[asyncio.Task[None]] = []

    async def worker() -> None:
        await release.wait()

    async def hook(_info) -> None:
        workers.append(asyncio.create_task(worker()))

    tm = _manager(InMemoryTaskStore(), plugins=_HookPlugins(hook))
    tm_ref = weakref.ref(tm)
    await tm.save_task_event(_status(TaskState.TASK_STATE_SUBMITTED))
    del tm
    gc.collect()
    try:
        assert tm_ref() is None
    finally:
        release.set()
        await workers[0]


@pytest.mark.asyncio
async def test_saving_the_cached_task_back_keeps_its_timeline() -> None:
    store = _RecordingVersionedStore()
    tm = _manager_with_request(store)
    await tm.save_task_event(
        Task(
            id='t-1',
            context_id='c-1',
            status=TaskStatus(state=TaskState.TASK_STATE_SUBMITTED),
            artifacts=[Artifact(artifact_id='a-1')],
        )
    )
    await tm.save_task_event(_status(TaskState.TASK_STATE_WORKING))
    assert store.task is not None
    store.task.artifacts.add(artifact_id='client', role=Role.ROLE_USER)
    store.task.artifacts.add(artifact_id='older')
    tm = _manager(store)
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
        if a.artifact_id in ('a-1', 'a-2')
    ] == [('a-1', 1, 3), ('a-2', 3, 3)]
    expected_roles = {
        'a-1': Role.ROLE_AGENT,
        'client': Role.ROLE_USER,
        'older': Role.ROLE_AGENT,
        'a-2': Role.ROLE_AGENT,
    }
    assert _roles(task) == expected_roles
    assert _roles(store.task) == expected_roles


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
@pytest.mark.parametrize('entry', ['save_task_event', 'ensure_task_id'])
async def test_lazy_store_first_write_clears_untracked_timeline(
    entry: str,
) -> None:
    store = _LearnsFlagsInSaveStore()
    tm = TaskManager(
        task_store=store,
        context=ServerCallContext(),
        task_id=None,
        context_id=None,
        initial_message=_user_message('m-1'),
    )
    if entry == 'save_task_event':
        task = Task(
            id='t-1',
            context_id='c-1',
            status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
            artifacts=[Artifact(artifact_id='a-1')],
        )
        returned = await tm.save_task_event(task)
        assert returned is task
        assert store.events == [task]
    else:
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


def test_base_tracks_timeline_follows_tracks_generations() -> None:
    from a2a.server.tasks.task_store import TaskStore

    plain_cls = type('_Plain', (TaskStore,), {'tracks_generations': False})
    plain_cls.__abstractmethods__ = frozenset()

    class _Versioned(_RecordingVersionedStore):
        tracks_generations = False

    assert plain_cls().tracks_timeline is False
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


@pytest.mark.asyncio
async def test_append_client_message_missing_task_raises() -> None:
    with pytest.raises(InvalidParamsError):
        await _manager().append_client_message(_user_message('m-1'))


@pytest.mark.asyncio
async def test_ensure_task_id_loads_existing_task_from_store() -> None:
    store = _RecordingVersionedStore()
    await _seed_versioned_task(store, generation=3)
    store.events.clear()
    task = await _manager(store).ensure_task_id('t-1', 'c-1')
    assert task.generation == 3
    assert store.events == []


@pytest.mark.asyncio
async def test_untracked_timeline_skips_collaboration_check() -> None:
    store = _UntrackedTimelineStore()
    store.task = Task(
        id='t-1',
        context_id='c-1',
        status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
        artifacts=[Artifact(artifact_id='a-1', role=Role.ROLE_USER)],
        generation=1,
    )
    store.version = TaskVersion(1)
    tm = _manager(store, allow_artifact_collaboration=False)

    event = _role_artifact(append=True)
    task = await tm.save_task_event(event)
    assert task is not None
    assert event.artifact.role == Role.ROLE_UNSPECIFIED
    assert _roles(task) == {'a-1': Role.ROLE_UNSPECIFIED}
    assert _roles(store.task) == {'a-1': Role.ROLE_UNSPECIFIED}


def test_cleaned_for_untracked_timeline_drops_a_role_only_artifact() -> None:
    store = _UntrackedTimelineStore()
    task = Task(
        id='t-1',
        context_id='c-1',
        artifacts=[Artifact(artifact_id='a-1', role=Role.ROLE_USER)],
    )
    event = _role_artifact(role=Role.ROLE_USER)

    for item in (task, event):
        before = type(item)()
        before.CopyFrom(item)
        cleaned = cleaned_for(item, store)
        assert cleaned is not item
        assert item == before
        artifacts = (
            cleaned.artifacts
            if isinstance(cleaned, Task)
            else [cleaned.artifact]
        )
        assert [a.role for a in artifacts] == [Role.ROLE_UNSPECIFIED]
        assert [a.artifact_id for a in artifacts] == ['a-1']


def _client_update(
    artifact_id: str,
    text: str,
    *,
    append: bool = False,
    role: Role = Role.ROLE_UNSPECIFIED,
    generation: int = 0,
    updated_at: Timestamp | None = None,
) -> TaskArtifactUpdateEvent:
    artifact = Artifact(
        artifact_id=artifact_id,
        role=role,
        parts=[Part(text=text)],
    )
    if updated_at is not None:
        artifact.updated_at.CopyFrom(updated_at)
    return TaskArtifactUpdateEvent(
        append=append,
        generation=generation,
        artifact=artifact,
    )


@pytest.mark.asyncio
async def test_new_task_with_initial_client_artifacts_saved_in_one_write() -> (
    None
):
    store = _RecordingVersionedStore()
    spoofed_ts = Timestamp(seconds=4_000_000_000)
    updates = [
        _client_update(
            'a-1',
            'p1',
            role=Role.ROLE_AGENT,
            generation=999,
            updated_at=spoofed_ts,
        ),
        _client_update('a-1', 'p2', append=True, generation=888),
        _client_update('a-2', 'q1', role=Role.ROLE_AGENT),
    ]
    tm = _manager_with_request(
        store,
        initial_artifact_updates=updates,
    )
    initial = Task(
        id='t-1',
        context_id='c-1',
        status=TaskStatus(state=TaskState.TASK_STATE_SUBMITTED),
        history=[_user_message('m-1')],
        generation=77,
    )

    saved = await tm.save_task_event(initial)

    assert saved is not None
    assert len(store.events) == 1
    assert isinstance(store.events[0], Task)
    assert store.task is not None
    assert saved.generation == 4
    assert store.task.generation == 4
    assert store.events[0].generation == 4
    assert [e.generation for e in store.task.timeline] == [1]
    assert [a.artifact_id for a in store.task.artifacts] == ['a-1', 'a-2']
    a1, a2 = store.task.artifacts
    assert a1.role == Role.ROLE_USER
    assert [p.text for p in a1.parts] == ['p1', 'p2']
    assert (a1.start_generation, a1.end_generation) == (2, 3)
    assert a1.HasField('updated_at')
    assert a1.updated_at != spoofed_ts
    assert a2.role == Role.ROLE_USER
    assert [p.text for p in a2.parts] == ['q1']
    assert (a2.start_generation, a2.end_generation) == (4, 4)
    assert a2.HasField('updated_at')
    # Subsequent event advances from K+1 to K+2.
    next_ev = _status(TaskState.TASK_STATE_COMPLETED)
    after = await tm.save_task_event(next_ev)
    assert after is not None
    assert next_ev.generation == 5
    assert after.generation == 5


@pytest.mark.asyncio
@pytest.mark.parametrize('allow_collab', [True, False])
async def test_new_task_initial_task_colliding_artifact_id(
    allow_collab: bool,
) -> None:
    store = _RecordingVersionedStore()
    tm = _manager_with_request(
        store,
        initial_artifact_updates=[
            _client_update('shared', 'client-part'),
            _client_update('other', 'client-other'),
        ],
        allow_artifact_collaboration=allow_collab,
    )
    initial = Task(
        id='t-1',
        context_id='c-1',
        status=TaskStatus(state=TaskState.TASK_STATE_SUBMITTED),
        history=[_user_message('m-1')],
        artifacts=[
            Artifact(artifact_id='shared', parts=[Part(text='agent-part')]),
            Artifact(artifact_id='agent-only', parts=[Part(text='from-agent')]),
        ],
    )
    before = Task()
    before.CopyFrom(initial)

    if not allow_collab:
        with pytest.raises(
            InvalidAgentResponseError, match='collaboration is disabled'
        ):
            await tm.save_task_event(initial)
        assert store.task is None
        assert store.events == []
        assert initial == before
        return

    saved = await tm.save_task_event(initial)
    assert saved is not None
    assert len(store.events) == 1
    assert store.task is not None
    assert store.task.generation == 3
    by_id = {a.artifact_id: a for a in store.task.artifacts}
    assert set(by_id) == {'shared', 'other', 'agent-only'}
    shared = by_id['shared']
    assert shared.role == Role.ROLE_USER
    assert [p.text for p in shared.parts] == ['agent-part']
    assert (shared.start_generation, shared.end_generation) == (2, 3)
    assert by_id['other'].role == Role.ROLE_USER
    assert (
        by_id['other'].start_generation,
        by_id['other'].end_generation,
    ) == (3, 3)
    assert by_id['agent-only'].role == Role.ROLE_AGENT
    assert (
        by_id['agent-only'].start_generation,
        by_id['agent-only'].end_generation,
    ) == (3, 3)


@pytest.mark.asyncio
@pytest.mark.parametrize('allow_collab', [True, False])
async def test_new_task_implicit_artifact_event_applies_client_updates_first(
    allow_collab: bool,
) -> None:
    store = _RecordingVersionedStore()
    tm = _manager_with_request(
        store,
        initial_artifact_updates=[
            _client_update('client-1', 'c1'),
            _client_update('client-2', 'c2'),
        ],
        allow_artifact_collaboration=allow_collab,
    )
    if not allow_collab:
        colliding = TaskArtifactUpdateEvent(
            task_id='t-1',
            context_id='c-1',
            artifact=Artifact(
                artifact_id='client-1', parts=[Part(text='agent-overwrite')]
            ),
        )
        with pytest.raises(
            InvalidAgentResponseError, match='collaboration is disabled'
        ):
            await tm.save_task_event(colliding)
        assert store.task is None
        assert store.events == []
        return

    agent_event = TaskArtifactUpdateEvent(
        task_id='t-1',
        context_id='c-1',
        artifact=Artifact(artifact_id='agent-1', parts=[Part(text='a1')]),
    )
    saved = await tm.save_task_event(agent_event)
    assert saved is not None
    assert len(store.events) == 1
    assert store.events[0] is agent_event
    assert agent_event.generation == 4
    assert saved.generation == 4
    assert store.task is not None
    assert [a.artifact_id for a in store.task.artifacts] == [
        'client-1',
        'client-2',
        'agent-1',
    ]
    c1, c2, a1 = store.task.artifacts
    assert (c1.role, c1.start_generation, c1.end_generation) == (
        Role.ROLE_USER,
        2,
        2,
    )
    assert (c2.role, c2.start_generation, c2.end_generation) == (
        Role.ROLE_USER,
        3,
        3,
    )
    assert (a1.role, a1.start_generation, a1.end_generation) == (
        Role.ROLE_AGENT,
        4,
        4,
    )


@pytest.mark.asyncio
async def test_new_task_initial_artifacts_conflict_retries_in_one_write() -> (
    None
):
    store = _RecordingVersionedStore()
    store.reject_next_save = True
    tm = _manager_with_request(
        store,
        initial_artifact_updates=[
            _client_update('a-1', 'p1'),
            _client_update('a-1', 'p2', append=True),
        ],
    )
    initial = Task(
        id='t-1',
        context_id='c-1',
        status=TaskStatus(state=TaskState.TASK_STATE_SUBMITTED),
        history=[_user_message('m-1')],
        artifacts=[Artifact(artifact_id='agent-1', parts=[Part(text='ag')])],
    )
    with pytest.raises(ConcurrentTaskModificationError):
        await tm.save_task_event(initial)
    assert store.task is None
    assert [a.artifact_id for a in initial.artifacts] == ['agent-1']

    saved = await tm.save_task_event(initial)
    assert saved is not None
    assert len(store.events) == 1
    assert store.task is not None
    assert store.task.generation == 3
    by_id = {a.artifact_id: a for a in store.task.artifacts}
    assert [p.text for p in by_id['a-1'].parts] == ['p1', 'p2']
    assert [p.text for p in by_id['agent-1'].parts] == ['ag']


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('kind', 'tracks_gen'),
    [
        ('untracked_store', False),
        ('untracked_timeline_only', True),
        ('lazy_untracked', True),
        ('record_timeline_false', True),
    ],
)
async def test_untracked_new_task_with_initial_client_artifacts_stores_no_timeline_or_role(
    kind: str,
    tracks_gen: bool,
) -> None:
    if kind == 'untracked_store':
        store: VersionedTaskStore = _UntrackedTimelineStore(
            tracks_generations=False
        )
        record_timeline = True
    elif kind == 'untracked_timeline_only':
        store = _UntrackedTimelineStore(tracks_generations=True)
        record_timeline = True
    elif kind == 'lazy_untracked':
        store = _LearnsFlagsInSaveStore()
        record_timeline = True
    else:
        store = _RecordingVersionedStore()
        record_timeline = False

    spoofed_ts = Timestamp(seconds=4_000_000_000)
    tm = _manager_with_request(
        store,
        initial_artifact_updates=[
            _client_update(
                'shared',
                'from-client',
                role=Role.ROLE_USER,
                updated_at=spoofed_ts,
            ),
            _client_update('c-2', 'second', role=Role.ROLE_AGENT),
        ],
        allow_artifact_collaboration=(kind == 'lazy_untracked'),
        record_timeline=record_timeline,
    )
    initial = Task(
        id='t-1',
        context_id='c-1',
        status=TaskStatus(state=TaskState.TASK_STATE_SUBMITTED),
        history=[_user_message('m-1')],
        artifacts=[
            Artifact(artifact_id='shared', parts=[Part(text='from-agent')]),
        ],
    )
    saved = await tm.save_task_event(initial)
    assert saved is not None
    assert isinstance(store, _RecordingVersionedStore)
    assert len(store.events) == 1
    assert store.task is not None
    expected_gen = 3 if tracks_gen else 0
    assert saved.generation == expected_gen
    assert store.task.generation == expected_gen
    for target in (saved, store.task):
        assert list(target.timeline) == []
        assert not target.HasField('created_at')
        assert not target.HasField('updated_at')
        by_id = {a.artifact_id: a for a in target.artifacts}
        assert [p.text for p in by_id['shared'].parts] == ['from-agent']
        assert [p.text for p in by_id['c-2'].parts] == ['second']
        for art in target.artifacts:
            assert art.role == Role.ROLE_UNSPECIFIED
            assert art.start_generation == 0
            assert art.end_generation == 0
            assert not art.HasField('updated_at')
