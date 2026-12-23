"""Tests for the history serialization cache in `DatabaseTaskStore`."""

import pytest


pytest.importorskip('sqlalchemy', reason='Database tests require SQLAlchemy')
pytest.importorskip(
    'aiosqlite', reason='SQLite async driver required for these tests'
)

from a2a.server.context import ServerCallContext
from a2a.server.tasks import database_task_store
from a2a.server.tasks.database_task_store import (
    _HISTORY_CACHE_TASKS,
    DatabaseTaskStore,
)
from a2a.types.a2a_pb2 import (
    Message,
    Part,
    Role,
    Task,
    TaskState,
    TaskStatus,
)
from google.protobuf.json_format import MessageToDict
from sqlalchemy.ext.asyncio import create_async_engine


def _store() -> DatabaseTaskStore:
    return DatabaseTaskStore(engine=create_async_engine('sqlite+aiosqlite://'))


def _message(i: int, text: str | None = None) -> Message:
    return Message(
        message_id=f'm{i}',
        role=Role.ROLE_AGENT,
        parts=[Part(text=text if text is not None else f'chunk {i}')],
    )


def _task(task_id: str, n: int) -> Task:
    return Task(
        id=task_id,
        context_id='ctx',
        status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
        history=[_message(i) for i in range(n)],
    )


def _expected(task: Task) -> list[dict]:
    return [MessageToDict(m) for m in task.history]


def test_growing_history_matches_full_conversion() -> None:
    store = _store()
    task = _task('t1', 3)
    assert store._history_to_dicts(task) == _expected(task)

    task.history.append(_message(3))
    task.history.append(_message(4))
    assert store._history_to_dicts(task) == _expected(task)


def test_only_new_messages_are_converted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _store()
    task = _task('t1', 5)
    store._history_to_dicts(task)

    converted = []

    def counting(message):
        converted.append(message.message_id)
        return MessageToDict(message)

    monkeypatch.setattr(database_task_store, 'MessageToDict', counting)
    task.history.append(_message(5))
    store._history_to_dicts(task)

    assert converted == ['m5']


def test_changed_message_is_converted_again() -> None:
    store = _store()
    task = _task('t1', 4)
    store._history_to_dicts(task)

    task.history[1].parts[0].text = 'edited'

    assert store._history_to_dicts(task) == _expected(task)


def test_shorter_history_drops_stale_entries() -> None:
    store = _store()
    task = _task('t1', 4)
    store._history_to_dicts(task)

    del task.history[2:]

    assert store._history_to_dicts(task) == _expected(task)


def test_tasks_do_not_share_cached_history() -> None:
    store = _store()
    first = _task('t1', 3)
    second = Task(id='t2', context_id='ctx', history=[_message(9, 'other')])
    store._history_to_dicts(first)

    assert store._history_to_dicts(second) == _expected(second)
    assert store._history_to_dicts(first) == _expected(first)


def test_cache_is_bounded() -> None:
    store = _store()
    for i in range(_HISTORY_CACHE_TASKS + 10):
        store._history_to_dicts(_task(f't{i}', 1))

    assert len(store._history_cache) == _HISTORY_CACHE_TASKS


def test_terminal_task_is_not_cached() -> None:
    store = _store()
    task = _task('t1', 3)
    store._history_to_dicts(task)

    task.history.append(_message(3))
    task.status.state = TaskState.TASK_STATE_COMPLETED

    assert store._history_to_dicts(task) == _expected(task)
    assert 't1' not in store._history_cache


def test_finished_tasks_do_not_evict_a_streaming_task(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _store()
    long_task = _task('long', 8)
    store._history_to_dicts(long_task)
    for i in range(_HISTORY_CACHE_TASKS):
        short = _task(f's{i}', 1)
        store._history_to_dicts(short)
        short.history.append(_message(1))
        short.status.state = TaskState.TASK_STATE_COMPLETED
        store._history_to_dicts(short)

    converted = []

    def counting(message):
        converted.append(message.message_id)
        return MessageToDict(message)

    monkeypatch.setattr(database_task_store, 'MessageToDict', counting)
    long_task.history.append(_message(8))
    store._history_to_dicts(long_task)

    assert converted == ['m8']


@pytest.mark.asyncio
async def test_save_and_get_round_trip_with_growing_history() -> None:
    store = _store()
    context = ServerCallContext()
    task = _task('t1', 1)
    for i in range(1, 6):
        task.history.append(_message(i))
        await store.save(task, context)

    saved = await store.get('t1', context)

    assert saved is not None
    assert [m.message_id for m in saved.history] == [f'm{i}' for i in range(6)]
    assert saved.history[3].parts[0].text == 'chunk 3'


@pytest.mark.asyncio
async def test_delete_drops_cached_history() -> None:
    store = _store()
    context = ServerCallContext()
    await store.save(_task('t1', 2), context)
    assert 't1' in store._history_cache

    await store.delete('t1', context)

    assert 't1' not in store._history_cache
