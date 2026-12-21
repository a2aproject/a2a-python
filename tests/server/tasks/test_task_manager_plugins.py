from unittest.mock import AsyncMock

import pytest

from a2a import plugins
from a2a.plugins import TaskEventInfo, TaskObserverPlugin
from a2a.server.cluster.task_store import (
    ConcurrentTaskModificationError,
    StoredTask,
)
from a2a.server.cluster.version import TaskVersion
from a2a.server.context import ServerCallContext
from a2a.server.tasks import InMemoryTaskStore, TaskManager
from a2a.server.tasks.task_change_notifier import TaskChangeNotifier
from a2a.types.a2a_pb2 import (
    Artifact,
    Part,
    Task,
    TaskArtifactUpdateEvent,
    TaskState,
    TaskStatus,
    TaskStatusUpdateEvent,
)


class Collect(TaskObserverPlugin):
    def __init__(self) -> None:
        self.infos: list[TaskEventInfo] = []

    async def on_task_event(self, info: TaskEventInfo) -> None:
        self.infos.append(info)

    def transitions(self) -> list[tuple]:
        return [(i.from_state, i.to_state) for i in self.infos]


def status(task_id: str, state: TaskState) -> TaskStatusUpdateEvent:
    return TaskStatusUpdateEvent(
        task_id=task_id, context_id='c-1', status=TaskStatus(state=state)
    )


def manager(
    store,
    collect=None,
    task_id='t-1',
    *,
    context: ServerCallContext | None = None,
    change_notifier: TaskChangeNotifier | None = None,
) -> TaskManager:
    return TaskManager(
        task_store=store,
        context=context or ServerCallContext(),
        task_id=task_id,
        context_id='c-1',
        initial_message=None,
        plugins=plugins.sequential(collect) if collect is not None else None,
        change_notifier=change_notifier,
    )


def _canceled_stored_task() -> StoredTask:
    return StoredTask(
        task=Task(
            id='t-1',
            context_id='c-1',
            status=TaskStatus(state=TaskState.TASK_STATE_CANCELED),
            generation=2,
        ),
        version=TaskVersion(2),
    )


@pytest.mark.asyncio
async def test_transitions_from_creation_to_completion():
    collect = Collect()
    tm = manager(InMemoryTaskStore(), collect)

    await tm.save_task_event(status('t-1', TaskState.TASK_STATE_WORKING))
    await tm.save_task_event(
        TaskArtifactUpdateEvent(
            task_id='t-1',
            context_id='c-1',
            artifact=Artifact(artifact_id='a-1', parts=[Part(text='x')]),
        )
    )
    await tm.save_task_event(status('t-1', TaskState.TASK_STATE_COMPLETED))

    W, C = TaskState.TASK_STATE_WORKING, TaskState.TASK_STATE_COMPLETED
    # The first event creates the task in the same write.
    assert collect.transitions() == [(None, W), (W, W), (W, C)]
    assert isinstance(collect.infos[0].event, TaskStatusUpdateEvent)
    assert isinstance(collect.infos[1].event, TaskArtifactUpdateEvent)
    assert collect.infos[-1].task.status.state == C
    assert [i.task.generation for i in collect.infos] == [1, 2, 3]


@pytest.mark.asyncio
async def test_from_state_comes_from_existing_task_in_store():
    store = InMemoryTaskStore()
    context = ServerCallContext()
    await store.save(
        Task(
            id='t-1',
            context_id='c-1',
            status=TaskStatus(state=TaskState.TASK_STATE_INPUT_REQUIRED),
        ),
        context,
    )
    collect = Collect()
    tm = manager(store, collect)

    await tm.save_task_event(status('t-1', TaskState.TASK_STATE_WORKING))

    assert collect.transitions() == [
        (TaskState.TASK_STATE_INPUT_REQUIRED, TaskState.TASK_STATE_WORKING)
    ]


@pytest.mark.asyncio
async def test_get_task_and_invalidate_refresh_persisted_state():
    store = InMemoryTaskStore()
    context = ServerCallContext()
    collect = Collect()
    tm = manager(store, collect)
    assert await tm.get_task() is None

    await tm.save_task_event(
        Task(
            id='t-1',
            context_id='c-1',
            status=TaskStatus(state=TaskState.TASK_STATE_SUBMITTED),
        )
    )
    # Another writer advances the task behind the manager's back.
    await store.save(
        Task(
            id='t-1',
            context_id='c-1',
            status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
        ),
        context,
    )
    tm.invalidate()
    assert (await tm.get_task()).status.state == TaskState.TASK_STATE_WORKING
    await tm.save_task_event(status('t-1', TaskState.TASK_STATE_COMPLETED))

    assert collect.transitions() == [
        (None, TaskState.TASK_STATE_SUBMITTED),
        (TaskState.TASK_STATE_WORKING, TaskState.TASK_STATE_COMPLETED),
    ]


@pytest.mark.asyncio
async def test_failed_write_reports_nothing():
    collect = Collect()
    store = InMemoryTaskStore()
    tm = manager(store, collect)
    tm._versioned_store.save = AsyncMock(
        side_effect=ConcurrentTaskModificationError('stale')
    )

    with pytest.raises(ConcurrentTaskModificationError):
        await tm.save_task_event(status('t-1', TaskState.TASK_STATE_WORKING))

    assert collect.infos == []


@pytest.mark.asyncio
async def test_no_plugins_or_no_task_hooks_reports_nothing():
    class OnlyServer(plugins.ServerPlugin):
        pass

    for manager_arg in (None, plugins.sequential(OnlyServer())):
        tm = TaskManager(
            task_store=InMemoryTaskStore(),
            context=ServerCallContext(),
            task_id='t-1',
            context_id='c-1',
            initial_message=None,
            plugins=manager_arg,
        )
        assert tm._plugins is None
        await tm.save_task_event(status('t-1', TaskState.TASK_STATE_WORKING))


@pytest.mark.asyncio
async def test_adopt_external_write_updates_cache_notifier_and_plugins():
    notifier = TaskChangeNotifier()
    write_context = ServerCallContext()
    notifier_set_before_plugin: list[bool] = []
    stored = _canceled_stored_task()
    event = status('t-1', TaskState.TASK_STATE_CANCELED)

    with notifier.watch('t-1') as changed:

        class OrderCheckingCollect(Collect):
            async def on_task_event(self, info: TaskEventInfo) -> None:
                notifier_set_before_plugin.append(changed.is_set())
                await super().on_task_event(info)

        collect = OrderCheckingCollect()
        tm = manager(InMemoryTaskStore(), collect, change_notifier=notifier)
        await tm.adopt_external_write(
            stored,
            TaskState.TASK_STATE_WORKING,
            event,
            context=write_context,
        )
        assert changed.is_set()

    assert await tm.get_task() is stored.task
    assert tm.current_version == stored.version
    assert notifier_set_before_plugin == [True]
    assert len(collect.infos) == 1
    info = collect.infos[0]
    assert (info.task_id, info.from_state, info.to_state) == (
        't-1',
        TaskState.TASK_STATE_WORKING,
        TaskState.TASK_STATE_CANCELED,
    )
    assert info.event == event
    assert info.task is stored.task
    assert info.context is write_context


@pytest.mark.asyncio
async def test_adopt_external_write_defaults_context_and_allows_no_sinks():
    collect = Collect()
    manager_context = ServerCallContext()
    stored = _canceled_stored_task()
    event = status('t-1', TaskState.TASK_STATE_CANCELED)

    tm_with_plugins = manager(
        InMemoryTaskStore(), collect, context=manager_context
    )
    await tm_with_plugins.adopt_external_write(
        stored, TaskState.TASK_STATE_WORKING, event
    )
    assert len(collect.infos) == 1
    assert collect.infos[0].context is manager_context

    tm_no_sinks = manager(InMemoryTaskStore(), context=manager_context)
    await tm_no_sinks.adopt_external_write(
        stored, TaskState.TASK_STATE_WORKING, event
    )
    assert await tm_no_sinks.get_task() is stored.task
    assert tm_no_sinks.current_version == TaskVersion(2)
