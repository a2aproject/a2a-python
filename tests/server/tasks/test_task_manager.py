from typing import Any
from unittest.mock import AsyncMock

import pytest

from a2a.auth.user import User
from a2a.server.cluster import VersionedTaskStore
from a2a.server.context import ServerCallContext
from a2a.server.tasks import TaskManager
from a2a.server.tasks.task_manager import append_artifact_to_task
from a2a.types.a2a_pb2 import (
    Artifact,
    Message,
    Part,
    Role,
    Task,
    TaskArtifactUpdateEvent,
    TaskState,
    TaskStatus,
    TaskStatusUpdateEvent,
)
from a2a.utils.errors import InvalidAgentResponseError, InvalidParamsError
from google.protobuf.json_format import MessageToDict


class SampleUser(User):
    """A test implementation of the User interface."""

    def __init__(self, user_name: str):
        self._user_name = user_name

    @property
    def is_authenticated(self) -> bool:
        return True

    @property
    def user_name(self) -> str:
        return self._user_name


TEST_CONTEXT = ServerCallContext(user=SampleUser('test_user'))


# Create proto task instead of dict
def create_minimal_task(
    task_id: str = 'task-abc',
    context_id: str = 'session-xyz',
) -> Task:
    return Task(
        id=task_id,
        context_id=context_id,
        status=TaskStatus(state=TaskState.TASK_STATE_SUBMITTED),
    )


MINIMAL_TASK_ID = 'task-abc'
MINIMAL_CONTEXT_ID = 'session-xyz'


@pytest.fixture
def mock_task_store() -> AsyncMock:
    """Fixture for a mock TaskStore."""
    return AsyncMock()


@pytest.fixture
def task_manager(mock_task_store: AsyncMock) -> TaskManager:
    """Fixture for a TaskManager with a mock TaskStore."""
    return TaskManager(
        task_id=MINIMAL_TASK_ID,
        context_id=MINIMAL_CONTEXT_ID,
        task_store=mock_task_store,
        initial_message=None,
        context=TEST_CONTEXT,
    )


@pytest.mark.parametrize('invalid_task_id', ['', 123])
def test_task_manager_invalid_task_id(
    mock_task_store: AsyncMock, invalid_task_id: Any
):
    """Test that TaskManager raises ValueError for an invalid task_id."""
    with pytest.raises(ValueError, match='Task ID must be a non-empty string'):
        TaskManager(
            task_id=invalid_task_id,
            context_id='test_context',
            task_store=mock_task_store,
            initial_message=None,
            context=TEST_CONTEXT,
        )


@pytest.mark.asyncio
async def test_get_task_existing(
    task_manager: TaskManager, mock_task_store: AsyncMock
) -> None:
    """Test getting an existing task."""
    expected_task = create_minimal_task()
    mock_task_store.get.return_value = expected_task
    retrieved_task = await task_manager.get_task()
    assert retrieved_task == expected_task
    mock_task_store.get.assert_called_once_with(MINIMAL_TASK_ID, TEST_CONTEXT)


@pytest.mark.asyncio
async def test_get_task_nonexistent(
    task_manager: TaskManager, mock_task_store: AsyncMock
) -> None:
    """Test getting a nonexistent task."""
    mock_task_store.get.return_value = None
    retrieved_task = await task_manager.get_task()
    assert retrieved_task is None
    mock_task_store.get.assert_called_once_with(MINIMAL_TASK_ID, TEST_CONTEXT)


@pytest.mark.asyncio
async def test_save_task_event_new_task(
    task_manager: TaskManager, mock_task_store: AsyncMock
) -> None:
    """Test saving a new task."""
    task = create_minimal_task()
    await task_manager.save_task_event(task)
    mock_task_store.save.assert_called_once_with(task, TEST_CONTEXT)


@pytest.mark.asyncio
async def test_save_task_event_status_update(
    task_manager: TaskManager, mock_task_store: AsyncMock
) -> None:
    """Test saving a status update for an existing task."""
    initial_task = create_minimal_task()
    mock_task_store.get.return_value = initial_task
    new_status = TaskStatus(
        state=TaskState.TASK_STATE_WORKING,
        message=Message(
            role=Role.ROLE_AGENT,
            parts=[Part(text='content')],
            message_id='message-id',
        ),
    )
    event = TaskStatusUpdateEvent(
        task_id=MINIMAL_TASK_ID,
        context_id=MINIMAL_CONTEXT_ID,
        status=new_status,
    )
    await task_manager.save_task_event(event)
    # Verify save was called and the task has updated status
    call_args = mock_task_store.save.call_args
    assert call_args is not None
    saved_task = call_args[0][0]
    assert saved_task.status.state == TaskState.TASK_STATE_WORKING


@pytest.mark.asyncio
async def test_save_task_event_artifact_update(
    task_manager: TaskManager, mock_task_store: AsyncMock
) -> None:
    """Test saving an artifact update for an existing task."""
    initial_task = create_minimal_task()
    mock_task_store.get.return_value = initial_task
    new_artifact = Artifact(
        artifact_id='artifact-id',
        name='artifact1',
        parts=[Part(text='content')],
    )
    event = TaskArtifactUpdateEvent(
        task_id=MINIMAL_TASK_ID,
        context_id=MINIMAL_CONTEXT_ID,
        artifact=new_artifact,
    )
    await task_manager.save_task_event(event)
    # Verify save was called and the task has the artifact
    call_args = mock_task_store.save.call_args
    assert call_args is not None
    saved_task = call_args[0][0]
    assert len(saved_task.artifacts) == 1
    assert saved_task.artifacts[0].artifact_id == 'artifact-id'


@pytest.mark.parametrize('initial', [[], ['https://example.org/finance']])
def test_append_preserves_artifact_extensions(initial: list[str]) -> None:
    task = create_minimal_task()
    task.artifacts.add(
        artifact_id='report', parts=[Part(text='Total')], extensions=initial
    )
    citations = 'https://example.org/citations'
    incoming = [citations, *initial, citations]
    event = TaskArtifactUpdateEvent(
        task_id=task.id,
        context_id=task.context_id,
        artifact=Artifact(
            artifact_id='report',
            parts=[Part(text='Source')],
            extensions=incoming,
        ),
        append=True,
    )

    append_artifact_to_task(task, event)
    assert list(task.artifacts[0].extensions) == [*initial, citations]
    assert list(event.artifact.extensions) == incoming

    event.append = False
    event.artifact.ClearField('extensions')
    append_artifact_to_task(task, event)
    assert not task.artifacts[0].extensions


@pytest.mark.asyncio
async def test_save_task_event_metadata_update(
    task_manager: TaskManager, mock_task_store: AsyncMock
) -> None:
    """Test saving an updated metadata for an existing task."""
    initial_task = create_minimal_task()
    mock_task_store.get.return_value = initial_task
    new_metadata = {'meta_key_test': 'meta_value_test'}

    event = TaskStatusUpdateEvent(
        task_id=MINIMAL_TASK_ID,
        context_id=MINIMAL_CONTEXT_ID,
        metadata=new_metadata,
        status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
    )
    await task_manager.save_task_event(event)

    updated_task = mock_task_store.save.call_args.args[0]
    assert updated_task.metadata == new_metadata


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'event',
    [
        TaskStatusUpdateEvent(
            task_id=MINIMAL_TASK_ID,
            context_id=MINIMAL_CONTEXT_ID,
            status=TaskStatus(state=TaskState.TASK_STATE_COMPLETED),
        ),
        TaskArtifactUpdateEvent(
            task_id=MINIMAL_TASK_ID,
            context_id=MINIMAL_CONTEXT_ID,
            artifact=Artifact(
                artifact_id='artifact-id', parts=[Part(text='chunk')]
            ),
        ),
    ],
    ids=['status', 'artifact'],
)
async def test_save_task_event_failed_save_keeps_cached_task(
    task_manager: TaskManager,
    mock_task_store: AsyncMock,
    event: TaskStatusUpdateEvent | TaskArtifactUpdateEvent,
) -> None:
    """A rejected write leaves the cached task as it was last persisted."""
    mock_task_store.get.return_value = create_minimal_task()
    await task_manager.get_task()
    mock_task_store.save.side_effect = ConnectionError('connection lost')

    with pytest.raises(ConnectionError):
        await task_manager.save_task_event(event)

    task = await task_manager.get_task()
    assert task is not None
    assert task.status.state == TaskState.TASK_STATE_SUBMITTED
    assert not task.artifacts


@pytest.mark.asyncio
async def test_save_task_event_passes_previous_task_as_prev() -> None:
    """A versioned store receives the task as it was before the event."""
    store = AsyncMock(spec=VersionedTaskStore)
    task_manager = TaskManager(
        task_id=MINIMAL_TASK_ID,
        context_id=MINIMAL_CONTEXT_ID,
        task_store=store,
        initial_message=None,
        context=TEST_CONTEXT,
    )
    await task_manager.save_task_event(create_minimal_task())

    await task_manager.save_task_event(
        TaskStatusUpdateEvent(
            task_id=MINIMAL_TASK_ID,
            context_id=MINIMAL_CONTEXT_ID,
            status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
        )
    )

    call = store.save.call_args
    assert call.args[0].status.state == TaskState.TASK_STATE_WORKING
    assert call.kwargs['prev'].status.state == TaskState.TASK_STATE_SUBMITTED


@pytest.mark.asyncio
async def test_ensure_task_existing(
    task_manager: TaskManager, mock_task_store: AsyncMock
) -> None:
    """Test ensuring an existing task."""
    expected_task = create_minimal_task()
    mock_task_store.get.return_value = expected_task
    event = TaskStatusUpdateEvent(
        task_id=MINIMAL_TASK_ID,
        context_id=MINIMAL_CONTEXT_ID,
        status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
    )
    retrieved_task = await task_manager.ensure_task(event)
    assert retrieved_task == expected_task
    mock_task_store.get.assert_called_once_with(MINIMAL_TASK_ID, TEST_CONTEXT)


@pytest.mark.asyncio
async def test_ensure_task_nonexistent(
    mock_task_store: AsyncMock,
) -> None:
    """Test ensuring a nonexistent task (creates a new one)."""
    mock_task_store.get.return_value = None
    task_manager_without_id = TaskManager(
        task_id=None,
        context_id=None,
        task_store=mock_task_store,
        initial_message=None,
        context=TEST_CONTEXT,
    )
    event = TaskStatusUpdateEvent(
        task_id='new-task',
        context_id='some-context',
        status=TaskStatus(state=TaskState.TASK_STATE_SUBMITTED),
    )
    new_task = await task_manager_without_id.ensure_task(event)
    assert new_task.id == 'new-task'
    assert new_task.context_id == 'some-context'
    assert new_task.status.state == TaskState.TASK_STATE_SUBMITTED
    mock_task_store.save.assert_called_once_with(new_task, TEST_CONTEXT)
    assert task_manager_without_id.task_id == 'new-task'
    assert task_manager_without_id.context_id == 'some-context'


def test_init_task_obj(task_manager: TaskManager) -> None:
    """Test initializing a new task object."""
    new_task = task_manager._init_task_obj('new-task', 'new-context')  # type: ignore
    assert new_task.id == 'new-task'
    assert new_task.context_id == 'new-context'
    assert new_task.status.state == TaskState.TASK_STATE_SUBMITTED
    assert new_task.history == []


@pytest.mark.asyncio
async def test_save_task(
    task_manager: TaskManager, mock_task_store: AsyncMock
) -> None:
    """Test saving a task."""
    task = create_minimal_task()
    await task_manager._save_task(task)  # type: ignore
    mock_task_store.save.assert_called_once_with(task, TEST_CONTEXT)


@pytest.mark.asyncio
async def test_save_task_event_mismatched_id_raises_error(
    task_manager: TaskManager,
) -> None:
    """Test that save_task_event raises InvalidParamsError on task ID mismatch."""
    # The task_manager is initialized with 'task-abc'
    mismatched_task = Task(
        id='wrong-id',
        context_id='session-xyz',
        status=TaskStatus(state=TaskState.TASK_STATE_SUBMITTED),
    )

    with pytest.raises(InvalidParamsError) as exc_info:
        await task_manager.save_task_event(mismatched_task)
    assert exc_info.value is not None


@pytest.mark.asyncio
async def test_save_task_event_new_task_no_task_id(
    mock_task_store: AsyncMock,
) -> None:
    """Test saving a task event without task id in TaskManager."""
    task_manager_without_id = TaskManager(
        task_id=None,
        context_id=None,
        task_store=mock_task_store,
        initial_message=None,
        context=TEST_CONTEXT,
    )
    task = Task(
        id='new-task-id',
        context_id='some-context',
        status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
    )
    await task_manager_without_id.save_task_event(task)
    mock_task_store.save.assert_called_once_with(task, TEST_CONTEXT)
    assert task_manager_without_id.task_id == 'new-task-id'
    assert task_manager_without_id.context_id == 'some-context'
    # initial submit should be updated to working
    assert task.status.state == TaskState.TASK_STATE_WORKING


@pytest.mark.asyncio
async def test_get_task_no_task_id(
    mock_task_store: AsyncMock,
) -> None:
    """Test getting a task when task_id is not set in TaskManager."""
    task_manager_without_id = TaskManager(
        task_id=None,
        context_id='some-context',
        task_store=mock_task_store,
        initial_message=None,
        context=TEST_CONTEXT,
    )
    retrieved_task = await task_manager_without_id.get_task()
    assert retrieved_task is None
    mock_task_store.get.assert_not_called()


@pytest.mark.asyncio
async def test_save_task_event_no_task_existing(
    mock_task_store: AsyncMock,
) -> None:
    """Test saving an event when no task exists and task_id is not set."""
    task_manager_without_id = TaskManager(
        task_id=None,
        context_id=None,
        task_store=mock_task_store,
        initial_message=None,
        context=TEST_CONTEXT,
    )
    mock_task_store.get.return_value = None
    event = TaskStatusUpdateEvent(
        task_id='event-task-id',
        context_id='some-context',
        status=TaskStatus(state=TaskState.TASK_STATE_COMPLETED),
    )
    await task_manager_without_id.save_task_event(event)
    # Check if a new task was created and saved
    call_args = mock_task_store.save.call_args
    assert call_args is not None
    saved_task = call_args[0][0]
    assert saved_task.id == 'event-task-id'
    assert saved_task.context_id == 'some-context'
    assert saved_task.status.state == TaskState.TASK_STATE_COMPLETED
    assert task_manager_without_id.task_id == 'event-task-id'
    assert task_manager_without_id.context_id == 'some-context'


def test_append_artifact_to_task():
    # Prepare base task
    task = create_minimal_task()
    assert task.id == 'task-abc'
    assert task.context_id == 'session-xyz'
    assert task.status.state == TaskState.TASK_STATE_SUBMITTED
    assert len(task.history) == 0  # proto repeated fields are empty, not None
    assert len(task.artifacts) == 0

    # Prepare appending artifact and event
    artifact_1 = Artifact(
        artifact_id='artifact-123', parts=[Part(text='Hello')]
    )
    append_event_1 = TaskArtifactUpdateEvent(
        artifact=artifact_1, append=False, task_id='123', context_id='123'
    )

    # Test adding a new artifact (not appending)
    append_artifact_to_task(task, append_event_1)
    assert len(task.artifacts) == 1
    assert task.artifacts[0].artifact_id == 'artifact-123'
    assert task.artifacts[0].name == ''  # proto default for string
    assert len(task.artifacts[0].parts) == 1
    assert task.artifacts[0].parts[0].text == 'Hello'

    # Test replacing the artifact
    artifact_2 = Artifact(
        artifact_id='artifact-123',
        name='updated name',
        parts=[Part(text='Updated')],
        metadata={'existing_key': 'existing_value'},
    )
    append_event_2 = TaskArtifactUpdateEvent(
        artifact=artifact_2, append=False, task_id='123', context_id='123'
    )
    append_artifact_to_task(task, append_event_2)
    assert len(task.artifacts) == 1  # Should still have one artifact
    assert task.artifacts[0].artifact_id == 'artifact-123'
    assert task.artifacts[0].name == 'updated name'
    assert len(task.artifacts[0].parts) == 1
    assert task.artifacts[0].parts[0].text == 'Updated'
    assert task.artifacts[0].metadata['existing_key'] == 'existing_value'

    # Test appending parts to an existing artifact
    artifact_with_parts = Artifact(
        artifact_id='artifact-123',
        parts=[Part(text='Part 2')],
        metadata={'new_key': 'new_value'},
    )
    append_event_3 = TaskArtifactUpdateEvent(
        artifact=artifact_with_parts,
        append=True,
        task_id='123',
        context_id='123',
    )
    append_artifact_to_task(task, append_event_3)
    assert len(task.artifacts[0].parts) == 2
    assert task.artifacts[0].parts[0].text == 'Updated'
    assert task.artifacts[0].parts[1].text == 'Part 2'
    assert task.artifacts[0].metadata['existing_key'] == 'existing_value'
    assert task.artifacts[0].metadata['new_key'] == 'new_value'

    # Test adding another new artifact
    another_artifact_with_parts = Artifact(
        artifact_id='new_artifact',
        parts=[Part(text='new artifact Part 1')],
    )
    append_event_4 = TaskArtifactUpdateEvent(
        artifact=another_artifact_with_parts,
        append=False,
        task_id='123',
        context_id='123',
    )
    append_artifact_to_task(task, append_event_4)
    assert len(task.artifacts) == 2
    assert task.artifacts[0].artifact_id == 'artifact-123'
    assert task.artifacts[1].artifact_id == 'new_artifact'
    assert len(task.artifacts[0].parts) == 2
    assert len(task.artifacts[1].parts) == 1

    # Test appending part to a task that does not have a matching artifact
    # should raise InvalidAgentResponseError instead of silently dropping (#1038)
    non_existing_artifact_with_parts = Artifact(
        artifact_id='artifact-456', parts=[Part(text='Part 1')]
    )
    append_event_5 = TaskArtifactUpdateEvent(
        artifact=non_existing_artifact_with_parts,
        append=True,
        task_id='123',
        context_id='123',
    )
    with pytest.raises(
        InvalidAgentResponseError,
        match='append=True for nonexistent artifact_id',
    ):
        append_artifact_to_task(task, append_event_5)


def test_append_artifact_metadata_merge_and_presence() -> None:
    task = create_minimal_task()
    initial = Artifact(
        artifact_id='art-meta',
        parts=[Part(text='chunk-0')],
        metadata={'k1': 'v1', 'nested': {'a': 1, 'b': 2}},
    )
    append_artifact_to_task(
        task,
        TaskArtifactUpdateEvent(
            task_id=task.id,
            context_id=task.context_id,
            artifact=initial,
            append=False,
        ),
    )

    # Chunk without metadata must not alter existing metadata.
    append_artifact_to_task(
        task,
        TaskArtifactUpdateEvent(
            task_id=task.id,
            context_id=task.context_id,
            artifact=Artifact(artifact_id='art-meta', parts=[Part(text='c1')]),
            append=True,
        ),
    )
    assert task.artifacts[0].HasField('metadata')
    assert MessageToDict(task.artifacts[0].metadata) == {
        'k1': 'v1',
        'nested': {'a': 1.0, 'b': 2.0},
    }

    # Chunk with metadata merges new keys and shallow-replaces matching keys.
    append_artifact_to_task(
        task,
        TaskArtifactUpdateEvent(
            task_id=task.id,
            context_id=task.context_id,
            artifact=Artifact(
                artifact_id='art-meta',
                parts=[Part(text='c2')],
                metadata={
                    'k1': 'updated',
                    'k2': None,
                    'flag': False,
                    'nested': {'a': 99},
                },
            ),
            append=True,
        ),
    )
    assert MessageToDict(task.artifacts[0].metadata) == {
        'k1': 'updated',
        'k2': None,
        'flag': False,
        'nested': {'a': 99.0},
    }

    # Artifact that starts without metadata keeps HasField('metadata') False
    # when appended with chunks carrying no metadata or empty metadata.
    append_artifact_to_task(
        task,
        TaskArtifactUpdateEvent(
            task_id=task.id,
            context_id=task.context_id,
            artifact=Artifact(artifact_id='art-plain', parts=[Part(text='0')]),
            append=False,
        ),
    )
    append_artifact_to_task(
        task,
        TaskArtifactUpdateEvent(
            task_id=task.id,
            context_id=task.context_id,
            artifact=Artifact(artifact_id='art-plain', parts=[Part(text='1')]),
            append=True,
        ),
    )
    append_artifact_to_task(
        task,
        TaskArtifactUpdateEvent(
            task_id=task.id,
            context_id=task.context_id,
            artifact=Artifact(
                artifact_id='art-plain',
                parts=[Part(text='2')],
                metadata={},
            ),
            append=True,
        ),
    )
    assert not task.artifacts[1].HasField('metadata')
    assert [p.text for p in task.artifacts[1].parts] == ['0', '1', '2']


def test_append_artifact_large_extension_deduplication_preserves_order() -> (
    None
):
    task = create_minimal_task()
    initial_extensions = [f'https://ext.example/{i}' for i in range(25)]
    append_artifact_to_task(
        task,
        TaskArtifactUpdateEvent(
            task_id=task.id,
            context_id=task.context_id,
            artifact=Artifact(
                artifact_id='art-ext',
                parts=[Part(text='init')],
                extensions=initial_extensions,
            ),
            append=False,
        ),
    )

    batch = [
        'https://ext.example/0',
        'https://ext.example/new-a',
        'https://ext.example/24',
        'https://ext.example/new-b',
        'https://ext.example/new-a',
    ]
    append_artifact_to_task(
        task,
        TaskArtifactUpdateEvent(
            task_id=task.id,
            context_id=task.context_id,
            artifact=Artifact(
                artifact_id='art-ext',
                parts=[Part(text='more')],
                extensions=batch,
            ),
            append=True,
        ),
    )

    assert list(task.artifacts[0].extensions) == [
        *initial_extensions,
        'https://ext.example/new-a',
        'https://ext.example/new-b',
    ]


def test_append_artifact_multi_artifact_replace_and_append(
    caplog: pytest.LogCaptureFixture,
) -> None:
    task = create_minimal_task()
    for art_id in ('a0', 'a1', 'a2'):
        append_artifact_to_task(
            task,
            TaskArtifactUpdateEvent(
                task_id=task.id,
                context_id=task.context_id,
                artifact=Artifact(artifact_id=art_id, parts=[Part(text='v1')]),
                append=False,
            ),
        )

    with caplog.at_level('DEBUG', logger='a2a.server.tasks.task_manager'):
        append_artifact_to_task(
            task,
            TaskArtifactUpdateEvent(
                task_id=task.id,
                context_id=task.context_id,
                artifact=Artifact(
                    artifact_id='a1', parts=[Part(text='v2-chunk')]
                ),
                append=True,
            ),
        )
        append_artifact_to_task(
            task,
            TaskArtifactUpdateEvent(
                task_id=task.id,
                context_id=task.context_id,
                artifact=Artifact(
                    artifact_id='a0', parts=[Part(text='replaced')]
                ),
                append=False,
            ),
        )

    assert [p.text for p in task.artifacts[0].parts] == ['replaced']
    assert [p.text for p in task.artifacts[1].parts] == ['v1', 'v2-chunk']
    assert [p.text for p in task.artifacts[2].parts] == ['v1']
    assert 'Appending parts to artifact id a1' in caplog.text
    assert 'Replacing artifact at id a0' in caplog.text
