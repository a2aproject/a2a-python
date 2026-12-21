import os

from base64 import urlsafe_b64encode
from collections.abc import AsyncGenerator, Callable
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import MagicMock

import pytest
import pytest_asyncio

from _pytest.mark.structures import ParameterSet
from a2a.compat.v0_3 import types as types_v03
from a2a.types.a2a_pb2 import ListTasksRequest
from sqlalchemy import event, insert
from sqlalchemy.engine import Connection, ExecutionContext


# Skip entire test module if SQLAlchemy is not installed
pytest.importorskip('sqlalchemy', reason='Database tests require SQLAlchemy')

# Now safe to import SQLAlchemy-dependent modules
from a2a.auth.user import User
from a2a.compat.v0_3.model_conversions import (
    compat_task_model_to_core,
    core_to_compat_task_model,
)
from a2a.server.context import ServerCallContext
from a2a.server.models import Base, TaskModel  # Important: To get Base.metadata
from a2a.server.tasks.database_task_store import DatabaseTaskStore
from a2a.types.a2a_pb2 import (
    Artifact,
    Message,
    Part,
    Role,
    Task,
    TaskState,
    TaskStatus,
    TimelineEntry,
)
from a2a.utils.constants import DEFAULT_LIST_TASKS_PAGE_SIZE
from a2a.utils.errors import InvalidParamsError
from a2a.utils.task import (
    ListTasksCursor,
    decode_list_tasks_cursor,
    encode_list_tasks_cursor,
)
from google.protobuf.json_format import MessageToDict
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.inspection import inspect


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


def _decoded_cursor(page_token: str) -> tuple[datetime | None, str] | None:
    """The (timestamp, task ID) a page token resumes after; None on the last page."""
    if not page_token:
        return None
    cursor = decode_list_tasks_cursor(page_token)
    assert cursor is not None, 'expected a cursor token, not a legacy one'
    timestamp = (
        datetime(1970, 1, 1, tzinfo=timezone.utc)
        + timedelta(microseconds=cursor.timestamp_ns // 1_000)
        if cursor.timestamp_ns is not None
        else None
    )
    return (timestamp, cursor.task_id)


# DSNs for different databases
SQLITE_TEST_DSN = (
    'sqlite+aiosqlite:///file:testdb?mode=memory&cache=shared&uri=true'
)
POSTGRES_TEST_DSN = os.environ.get(
    'POSTGRES_TEST_DSN'
)  # e.g., "postgresql+asyncpg://user:pass@host:port/dbname"
MYSQL_TEST_DSN = os.environ.get(
    'MYSQL_TEST_DSN'
)  # e.g., "mysql+aiomysql://user:pass@host:port/dbname"

# Parameterization for the db_store fixture
DB_CONFIGS: list[ParameterSet | tuple[str | None, str]] = [
    pytest.param((SQLITE_TEST_DSN, 'sqlite'), id='sqlite')
]

if POSTGRES_TEST_DSN:
    DB_CONFIGS.append(
        pytest.param((POSTGRES_TEST_DSN, 'postgresql'), id='postgresql')
    )
else:
    DB_CONFIGS.append(
        pytest.param(
            (None, 'postgresql'),
            marks=pytest.mark.skip(reason='POSTGRES_TEST_DSN not set'),
            id='postgresql_skipped',
        )
    )

if MYSQL_TEST_DSN:
    DB_CONFIGS.append(pytest.param((MYSQL_TEST_DSN, 'mysql'), id='mysql'))
else:
    DB_CONFIGS.append(
        pytest.param(
            (None, 'mysql'),
            marks=pytest.mark.skip(reason='MYSQL_TEST_DSN not set'),
            id='mysql_skipped',
        )
    )


# Minimal Task object for testing - remains the same
task_status_submitted = TaskStatus(state=TaskState.TASK_STATE_SUBMITTED)
MINIMAL_TASK_OBJ = Task(
    id='task-abc',
    context_id='session-xyz',
    status=task_status_submitted,
)


@pytest_asyncio.fixture(params=DB_CONFIGS)
async def db_store_parameterized(
    request,
) -> AsyncGenerator[DatabaseTaskStore, None]:
    """
    Fixture that provides a DatabaseTaskStore connected to different databases
    based on parameterization (SQLite, PostgreSQL, MySQL).
    """
    db_url, dialect_name = request.param

    if db_url is None:
        pytest.skip(f'DSN for {dialect_name} not set in environment variables.')

    engine = create_async_engine(db_url)
    store = None  # Initialize store to None for the finally block

    try:
        # Create tables
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        # create_table=False as we've explicitly created tables above.
        store = DatabaseTaskStore(engine=engine, create_table=False)
        # Initialize the store (connects, etc.). Safe to call even if tables exist.
        await store.initialize()

        yield store

    finally:
        if engine:  # If engine was created for setup/teardown
            # Drop tables using the fixture's engine
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.drop_all)
            await engine.dispose()  # Dispose the engine created in the fixture


@pytest.mark.asyncio
async def test_initialize_creates_table(
    db_store_parameterized: DatabaseTaskStore,
) -> None:
    """Test that tables are created (implicitly by fixture setup)."""
    # Ensure store is initialized (already done by fixture, but good for clarity)
    await db_store_parameterized._ensure_initialized()

    # Use the store's engine for inspection
    async with db_store_parameterized.engine.connect() as conn:

        def has_table_sync(sync_conn):
            inspector = inspect(sync_conn)
            return inspector.has_table(TaskModel.__tablename__)

        assert await conn.run_sync(has_table_sync)


@pytest.mark.asyncio
async def test_save_task(db_store_parameterized: DatabaseTaskStore) -> None:
    """Test saving a task to the DatabaseTaskStore."""
    # Create a copy of the minimal task with a unique ID
    task_to_save = Task()
    task_to_save.CopyFrom(MINIMAL_TASK_OBJ)
    # Ensure unique ID for parameterized tests if needed, or rely on table isolation
    task_to_save.id = (
        f'save-task-{db_store_parameterized.engine.url.drivername}'
    )
    await db_store_parameterized.save(task_to_save, TEST_CONTEXT)

    retrieved_task = await db_store_parameterized.get(
        task_to_save.id, TEST_CONTEXT
    )
    assert retrieved_task is not None
    assert retrieved_task.id == task_to_save.id
    assert MessageToDict(retrieved_task) == MessageToDict(task_to_save)
    await db_store_parameterized.delete(
        task_to_save.id, TEST_CONTEXT
    )  # Cleanup


@pytest.mark.asyncio
async def test_get_task(db_store_parameterized: DatabaseTaskStore) -> None:
    """Test retrieving a task from the DatabaseTaskStore."""
    task_id = f'get-test-task-{db_store_parameterized.engine.url.drivername}'
    task_to_save = Task()
    task_to_save.CopyFrom(MINIMAL_TASK_OBJ)
    task_to_save.id = task_id
    await db_store_parameterized.save(task_to_save, TEST_CONTEXT)

    retrieved_task = await db_store_parameterized.get(
        task_to_save.id, TEST_CONTEXT
    )
    assert retrieved_task is not None
    assert retrieved_task.id == task_to_save.id
    assert retrieved_task.context_id == task_to_save.context_id
    assert retrieved_task.status.state == TaskState.TASK_STATE_SUBMITTED
    await db_store_parameterized.delete(
        task_to_save.id, TEST_CONTEXT
    )  # Cleanup


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'params, expected_ids, total_count, next_cursor',
    [
        # No parameters, should return all tasks
        (
            ListTasksRequest(),
            ['task-2', 'task-1', 'task-0', 'task-4', 'task-3'],
            5,
            None,
        ),
        # Unknown context
        (
            ListTasksRequest(context_id='nonexistent'),
            [],
            0,
            None,
        ),
        # Pagination (first page)
        (
            ListTasksRequest(page_size=2),
            ['task-2', 'task-1'],
            5,
            (datetime(2025, 1, 1, tzinfo=timezone.utc), 'task-1'),
        ),
        # Pagination (same timestamp)
        (
            ListTasksRequest(
                page_size=2,
                page_token='dGFzay0x',  # base64 for 'task-1'
            ),
            ['task-1', 'task-0'],
            5,
            (datetime(2025, 1, 1, tzinfo=timezone.utc), 'task-0'),
        ),
        # Pagination (final page)
        (
            ListTasksRequest(
                page_size=2,
                page_token='dGFzay0z',  # base64 for 'task-3'
            ),
            ['task-3'],
            5,
            None,
        ),
        # Filtering by context_id
        (
            ListTasksRequest(context_id='context-1'),
            ['task-1', 'task-3'],
            2,
            None,
        ),
        # Filtering by status
        (
            ListTasksRequest(status=TaskState.TASK_STATE_WORKING),
            ['task-1', 'task-3'],
            2,
            None,
        ),
        # Combined filtering (context_id and status)
        (
            ListTasksRequest(
                context_id='context-0', status=TaskState.TASK_STATE_SUBMITTED
            ),
            ['task-2', 'task-0'],
            2,
            None,
        ),
        # Combined filtering and pagination
        (
            ListTasksRequest(
                context_id='context-0',
                page_size=1,
            ),
            ['task-2'],
            3,
            (datetime(2025, 1, 2, tzinfo=timezone.utc), 'task-2'),
        ),
    ],
)
async def test_list_tasks(
    db_store_parameterized: DatabaseTaskStore,
    params: ListTasksRequest,
    expected_ids: list[str],
    total_count: int,
    next_cursor: tuple[datetime, str] | None,
) -> None:
    """Test listing tasks with various filters and pagination."""
    tasks_to_create = [
        Task(
            id='task-0',
            context_id='context-0',
            status=TaskStatus(
                state=TaskState.TASK_STATE_SUBMITTED,
                timestamp=datetime(2025, 1, 1, tzinfo=timezone.utc),
            ),
        ),
        Task(
            id='task-1',
            context_id='context-1',
            status=TaskStatus(
                state=TaskState.TASK_STATE_WORKING,
                timestamp=datetime(2025, 1, 1, tzinfo=timezone.utc),
            ),
        ),
        Task(
            id='task-2',
            context_id='context-0',
            status=TaskStatus(
                state=TaskState.TASK_STATE_SUBMITTED,
                timestamp=datetime(2025, 1, 2, tzinfo=timezone.utc),
            ),
        ),
        Task(
            id='task-3',
            context_id='context-1',
            status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
        ),
        Task(
            id='task-4',
            context_id='context-0',
            status=TaskStatus(state=TaskState.TASK_STATE_COMPLETED),
        ),
    ]
    for task in tasks_to_create:
        await db_store_parameterized.save(task, TEST_CONTEXT)

    page = await db_store_parameterized.list(params, TEST_CONTEXT)

    retrieved_ids = [task.id for task in page.tasks]
    assert retrieved_ids == expected_ids
    assert page.total_size == total_count
    assert _decoded_cursor(page.next_page_token) == next_cursor
    assert page.page_size == (params.page_size or DEFAULT_LIST_TASKS_PAGE_SIZE)

    # Cleanup
    for task in tasks_to_create:
        await db_store_parameterized.delete(task.id, TEST_CONTEXT)


@pytest.mark.asyncio
async def test_list_tasks_does_not_bind_out_of_range_datetimes(
    db_store_parameterized: DatabaseTaskStore,
) -> None:
    """Test list ordering without out-of-range datetime sentinels."""
    bound_datetimes: list[datetime] = []
    compiled_execution_count = 0

    def capture_bound_datetimes(
        _conn: Connection,
        _cursor: Any,
        _statement: str,
        _parameters: Any,
        context: ExecutionContext,
        _executemany: bool,
    ) -> None:
        nonlocal compiled_execution_count
        if context.compiled is None:
            return
        compiled_execution_count += 1
        bound_datetimes.extend(
            value
            for value in context.compiled.params.values()
            if isinstance(value, datetime)
        )

    event.listen(
        db_store_parameterized.engine.sync_engine,
        'before_cursor_execute',
        capture_bound_datetimes,
    )
    try:
        await db_store_parameterized.list(ListTasksRequest(), TEST_CONTEXT)
    finally:
        event.remove(
            db_store_parameterized.engine.sync_engine,
            'before_cursor_execute',
            capture_bound_datetimes,
        )

    assert compiled_execution_count > 0
    assert all(value.year >= 1000 for value in bound_datetimes)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'state, legacy_state',
    [
        (TaskState.TASK_STATE_SUBMITTED, 'submitted'),
        (TaskState.TASK_STATE_WORKING, 'working'),
        (TaskState.TASK_STATE_COMPLETED, 'completed'),
        (TaskState.TASK_STATE_FAILED, 'failed'),
        (TaskState.TASK_STATE_CANCELED, 'canceled'),
        (TaskState.TASK_STATE_INPUT_REQUIRED, 'input-required'),
        (TaskState.TASK_STATE_REJECTED, 'rejected'),
        (TaskState.TASK_STATE_AUTH_REQUIRED, 'auth-required'),
    ],
)
async def test_list_tasks_filters_mixed_protocol_states(
    db_store_parameterized: DatabaseTaskStore,
    state: TaskState.ValueType,
    legacy_state: str,
) -> None:
    store = db_store_parameterized
    other_context = ServerCallContext(user=SampleUser('other_user'))
    for owner_context in (TEST_CONTEXT, other_context):
        owner = store.owner_resolver(owner_context)
        for prefix, core_state, stored_state in (
            ('match', state, legacy_state),
            ('nonmatch', TaskState.TASK_STATE_UNSPECIFIED, 'unknown'),
        ):
            await store.save(
                Task(
                    id=f'{owner}-{prefix}-modern',
                    context_id='mixed-context',
                    status=TaskStatus(state=core_state),
                ),
                owner_context,
            )
            async with store.async_session_maker.begin() as session:
                for version in (None, '0.3'):
                    await session.execute(
                        insert(store.task_model).values(
                            id=f'{owner}-{prefix}-legacy-{version}',
                            context_id='mixed-context',
                            owner=owner,
                            status={'state': stored_state},
                            protocol_version=version,
                        )
                    )

    owner = store.owner_resolver(TEST_CONTEXT)
    expected_ids = [
        f'{owner}-match-modern',
        f'{owner}-match-legacy-None',
        f'{owner}-match-legacy-0.3',
    ]
    for params in (
        ListTasksRequest(),
        ListTasksRequest(status=TaskState.TASK_STATE_UNSPECIFIED),
    ):
        unfiltered = await store.list(params, TEST_CONTEXT)
        assert unfiltered.total_size == 6
        assert {task.id for task in unfiltered.tasks} == {
            task_id.replace('-match-', f'-{prefix}-')
            for task_id in expected_ids
            for prefix in ('match', 'nonmatch')
        }

    params = ListTasksRequest(status=state, page_size=1)
    for index, expected_id in enumerate(expected_ids):
        page = await store.list(params, TEST_CONTEXT)
        assert page.total_size == 3
        assert [task.id for task in page.tasks] == [expected_id]
        assert page.tasks[0].status.state == state
        assert page.page_size == 1
        assert bool(page.next_page_token) == (index < len(expected_ids) - 1)
        params.page_token = page.next_page_token


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'params, expected_error_message',
    [
        (
            ListTasksRequest(
                page_size=2,
                page_token='invalid',
            ),
            'Token is not a valid base64-encoded cursor.',
        ),
        (
            ListTasksRequest(
                page_size=2,
                page_token='dGFzay0xMDA=',  # base64 for 'task-100'
            ),
            'Invalid page token: dGFzay0xMDA=',
        ),
        (
            ListTasksRequest(
                page_size=2,
                page_token=urlsafe_b64encode(
                    b'[' * 2000 + b'0' + b']' * 2000
                ).decode('ascii'),
            ),
            'Invalid page token:',
        ),
    ],
)
async def test_list_tasks_fails(
    db_store_parameterized: DatabaseTaskStore,
    params: ListTasksRequest,
    expected_error_message: str,
) -> None:
    """Test listing tasks with invalid parameters that should fail."""
    tasks_to_create = [
        Task(
            id='task-0',
            context_id='context-0',
            status=TaskStatus(
                state=TaskState.TASK_STATE_SUBMITTED,
                timestamp=datetime(2025, 1, 1, tzinfo=timezone.utc),
            ),
        ),
        Task(
            id='task-1',
            context_id='context-1',
            status=TaskStatus(
                state=TaskState.TASK_STATE_WORKING,
                timestamp=datetime(2025, 1, 1, tzinfo=timezone.utc),
            ),
        ),
    ]
    for task in tasks_to_create:
        await db_store_parameterized.save(task, TEST_CONTEXT)

    with pytest.raises(InvalidParamsError) as excinfo:
        await db_store_parameterized.list(params, TEST_CONTEXT)

    assert expected_error_message in str(excinfo.value)

    # Cleanup
    for task in tasks_to_create:
        await db_store_parameterized.delete(task.id, TEST_CONTEXT)


@pytest.mark.asyncio
async def test_get_nonexistent_task(
    db_store_parameterized: DatabaseTaskStore,
) -> None:
    """Test retrieving a nonexistent task."""
    retrieved_task = await db_store_parameterized.get(
        'nonexistent-task-id', TEST_CONTEXT
    )
    assert retrieved_task is None


@pytest.mark.asyncio
async def test_delete_task(db_store_parameterized: DatabaseTaskStore) -> None:
    """Test deleting a task from the DatabaseTaskStore."""
    task_id = f'delete-test-task-{db_store_parameterized.engine.url.drivername}'
    task_to_save_and_delete = Task()
    task_to_save_and_delete.CopyFrom(MINIMAL_TASK_OBJ)
    task_to_save_and_delete.id = task_id
    await db_store_parameterized.save(task_to_save_and_delete, TEST_CONTEXT)

    assert (
        await db_store_parameterized.get(
            task_to_save_and_delete.id, TEST_CONTEXT
        )
        is not None
    )
    await db_store_parameterized.delete(
        task_to_save_and_delete.id, TEST_CONTEXT
    )
    assert (
        await db_store_parameterized.get(
            task_to_save_and_delete.id, TEST_CONTEXT
        )
        is None
    )


@pytest.mark.asyncio
async def test_delete_nonexistent_task(
    db_store_parameterized: DatabaseTaskStore,
) -> None:
    """Test deleting a nonexistent task. Should not error."""
    await db_store_parameterized.delete(
        'nonexistent-delete-task-id', TEST_CONTEXT
    )


@pytest.mark.asyncio
async def test_save_and_get_detailed_task(
    db_store_parameterized: DatabaseTaskStore,
) -> None:
    """Test saving and retrieving a task with more fields populated."""
    task_id = f'detailed-task-{db_store_parameterized.engine.url.drivername}'
    test_timestamp = datetime(2023, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    test_task = Task(
        id=task_id,
        context_id='test-session-1',
        status=TaskStatus(
            state=TaskState.TASK_STATE_WORKING, timestamp=test_timestamp
        ),
        metadata={'key1': 'value1', 'key2': 123},
        artifacts=[
            Artifact(
                artifact_id='artifact-1',
                parts=[Part(text='hello')],
                start_generation=1,
                end_generation=2,
                updated_at=test_timestamp,
            )
        ],
        history=[
            Message(
                message_id='msg-1',
                role=Role.ROLE_USER,
                parts=[Part(text='user input')],
            )
        ],
        timeline=[
            TimelineEntry(
                generation=1,
                timestamp=test_timestamp,
                message=Message(
                    message_id='msg-1',
                    role=Role.ROLE_USER,
                    parts=[Part(text='user input')],
                ),
            ),
            TimelineEntry(
                generation=2,
                timestamp=test_timestamp,
                status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
            ),
        ],
        created_at=test_timestamp,
        updated_at=test_timestamp,
    )

    await db_store_parameterized.save(test_task, TEST_CONTEXT)
    retrieved_task = await db_store_parameterized.get(
        test_task.id, TEST_CONTEXT
    )

    assert retrieved_task is not None
    assert retrieved_task.id == test_task.id
    assert retrieved_task.context_id == test_task.context_id
    assert retrieved_task.status.state == TaskState.TASK_STATE_WORKING
    # Compare timestamps - proto Timestamp has ToDatetime() method
    assert (
        retrieved_task.status.timestamp.ToDatetime()
        == test_timestamp.replace(tzinfo=None)
    )
    assert dict(retrieved_task.metadata) == {'key1': 'value1', 'key2': 123}

    # Use MessageToDict for proto serialization comparisons
    assert (
        MessageToDict(retrieved_task)['artifacts']
        == MessageToDict(test_task)['artifacts']
    )
    assert (
        MessageToDict(retrieved_task)['history']
        == MessageToDict(test_task)['history']
    )
    assert list(retrieved_task.timeline) == list(test_task.timeline)
    assert retrieved_task.created_at == test_task.created_at
    assert retrieved_task.updated_at == test_task.updated_at

    await db_store_parameterized.delete(test_task.id, TEST_CONTEXT)
    assert await db_store_parameterized.get(test_task.id, TEST_CONTEXT) is None


@pytest.mark.asyncio
async def test_update_task(db_store_parameterized: DatabaseTaskStore) -> None:
    """Test updating an existing task."""
    task_id = f'update-test-task-{db_store_parameterized.engine.url.drivername}'
    original_timestamp = datetime(2023, 1, 2, 10, 0, 0, tzinfo=timezone.utc)
    original_task = Task(
        id=task_id,
        context_id='session-update',
        status=TaskStatus(
            state=TaskState.TASK_STATE_SUBMITTED, timestamp=original_timestamp
        ),
        # Proto metadata is a Struct, can't be None - leave empty
        artifacts=[],
        history=[],
    )
    await db_store_parameterized.save(original_task, TEST_CONTEXT)

    retrieved_before_update = await db_store_parameterized.get(
        task_id, TEST_CONTEXT
    )
    assert retrieved_before_update is not None
    assert (
        retrieved_before_update.status.state == TaskState.TASK_STATE_SUBMITTED
    )
    assert (
        len(retrieved_before_update.metadata) == 0
    )  # Proto map is empty, not None

    updated_timestamp = datetime(2023, 1, 2, 11, 0, 0, tzinfo=timezone.utc)
    updated_task = Task()
    updated_task.CopyFrom(original_task)
    updated_task.status.state = TaskState.TASK_STATE_COMPLETED
    updated_task.status.timestamp.FromDatetime(updated_timestamp)
    updated_task.metadata['update_key'] = 'update_value'

    await db_store_parameterized.save(updated_task, TEST_CONTEXT)

    retrieved_after_update = await db_store_parameterized.get(
        task_id, TEST_CONTEXT
    )
    assert retrieved_after_update is not None
    assert retrieved_after_update.status.state == TaskState.TASK_STATE_COMPLETED
    assert dict(retrieved_after_update.metadata) == {
        'update_key': 'update_value'
    }

    await db_store_parameterized.delete(task_id, TEST_CONTEXT)


@pytest.mark.asyncio
async def test_metadata_field_mapping(
    db_store_parameterized: DatabaseTaskStore,
) -> None:
    """Test that metadata field is correctly mapped between Proto and SQLAlchemy.

    This test verifies:
    1. Metadata can be empty (proto Struct can't be None)
    2. Metadata can be a simple dict
    3. Metadata can contain nested structures
    4. Metadata is correctly saved and retrieved
    5. The mapping between task.metadata and task_metadata column works
    """
    # Test 1: Task with no metadata (empty Struct in proto)
    task_no_metadata = Task(
        id='task-metadata-test-1',
        context_id='session-meta-1',
        status=TaskStatus(state=TaskState.TASK_STATE_SUBMITTED),
    )
    await db_store_parameterized.save(task_no_metadata, TEST_CONTEXT)
    retrieved_no_metadata = await db_store_parameterized.get(
        'task-metadata-test-1', TEST_CONTEXT
    )
    assert retrieved_no_metadata is not None
    # Proto Struct is empty, not None
    assert len(retrieved_no_metadata.metadata) == 0

    # Test 2: Task with simple metadata
    simple_metadata = {'key': 'value', 'number': 42, 'boolean': True}
    task_simple_metadata = Task(
        id='task-metadata-test-2',
        context_id='session-meta-2',
        status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
        metadata=simple_metadata,
    )
    await db_store_parameterized.save(task_simple_metadata, TEST_CONTEXT)
    retrieved_simple = await db_store_parameterized.get(
        'task-metadata-test-2', TEST_CONTEXT
    )
    assert retrieved_simple is not None
    assert dict(retrieved_simple.metadata) == simple_metadata

    # Test 3: Task with complex nested metadata
    complex_metadata = {
        'level1': {
            'level2': {
                'level3': ['a', 'b', 'c'],
                'numeric': 3.14159,
            },
            'array': [1, 2, {'nested': 'value'}],
        },
        'special_chars': 'Hello\nWorld\t!',
        'unicode': '🚀 Unicode test 你好',
    }
    task_complex_metadata = Task(
        id='task-metadata-test-3',
        context_id='session-meta-3',
        status=TaskStatus(state=TaskState.TASK_STATE_COMPLETED),
        metadata=complex_metadata,
    )
    await db_store_parameterized.save(task_complex_metadata, TEST_CONTEXT)
    retrieved_complex = await db_store_parameterized.get(
        'task-metadata-test-3', TEST_CONTEXT
    )
    assert retrieved_complex is not None
    # Convert proto Struct to dict for comparison
    retrieved_meta = MessageToDict(retrieved_complex.metadata)
    assert retrieved_meta == complex_metadata

    # Test 4: Update metadata from empty to dict
    task_update_metadata = Task(
        id='task-metadata-test-4',
        context_id='session-meta-4',
        status=TaskStatus(state=TaskState.TASK_STATE_SUBMITTED),
    )
    await db_store_parameterized.save(task_update_metadata, TEST_CONTEXT)

    # Update metadata
    task_update_metadata.metadata['updated'] = True
    task_update_metadata.metadata['timestamp'] = '2024-01-01'
    await db_store_parameterized.save(task_update_metadata, TEST_CONTEXT)

    retrieved_updated = await db_store_parameterized.get(
        'task-metadata-test-4', TEST_CONTEXT
    )
    assert retrieved_updated is not None
    assert dict(retrieved_updated.metadata) == {
        'updated': True,
        'timestamp': '2024-01-01',
    }

    # Test 5: Clear metadata (set to empty)
    task_update_metadata.metadata.Clear()
    await db_store_parameterized.save(task_update_metadata, TEST_CONTEXT)

    retrieved_none = await db_store_parameterized.get(
        'task-metadata-test-4', TEST_CONTEXT
    )
    assert retrieved_none is not None
    assert len(retrieved_none.metadata) == 0

    # Cleanup
    await db_store_parameterized.delete('task-metadata-test-1', TEST_CONTEXT)
    await db_store_parameterized.delete('task-metadata-test-2', TEST_CONTEXT)
    await db_store_parameterized.delete('task-metadata-test-3', TEST_CONTEXT)
    await db_store_parameterized.delete('task-metadata-test-4', TEST_CONTEXT)


@pytest.mark.asyncio
async def test_owner_resource_scoping(
    db_store_parameterized: DatabaseTaskStore,
) -> None:
    """Test that operations are scoped to the correct owner."""
    task_store = db_store_parameterized

    context_user1 = ServerCallContext(user=SampleUser(user_name='user1'))
    context_user2 = ServerCallContext(user=SampleUser(user_name='user2'))
    context_user3 = ServerCallContext(
        user=SampleUser(user_name='user3')
    )  # user with no tasks

    # Create tasks for different owners
    task1_user1, task2_user1, task1_user2 = Task(), Task(), Task()
    task1_user1.CopyFrom(MINIMAL_TASK_OBJ)
    task1_user1.id = 'u1-task1'
    task2_user1.CopyFrom(MINIMAL_TASK_OBJ)
    task2_user1.id = 'u1-task2'
    task1_user2.CopyFrom(MINIMAL_TASK_OBJ)
    task1_user2.id = 'u2-task1'

    await task_store.save(task1_user1, context_user1)
    await task_store.save(task2_user1, context_user1)
    await task_store.save(task1_user2, context_user2)

    # Test GET
    assert await task_store.get('u1-task1', context_user1) is not None
    assert await task_store.get('u1-task1', context_user2) is None
    assert await task_store.get('u2-task1', context_user1) is None
    assert await task_store.get('u2-task1', context_user2) is not None

    # Test LIST
    params = ListTasksRequest()
    page_user1 = await task_store.list(params, context_user1)
    assert len(page_user1.tasks) == 2
    assert {t.id for t in page_user1.tasks} == {'u1-task1', 'u1-task2'}
    assert page_user1.total_size == 2

    page_user2 = await task_store.list(params, context_user2)
    assert len(page_user2.tasks) == 1
    assert {t.id for t in page_user2.tasks} == {'u2-task1'}
    assert page_user2.total_size == 1

    page_user3 = await task_store.list(params, context_user3)
    assert len(page_user3.tasks) == 0
    assert page_user3.total_size == 0

    # Test DELETE
    await task_store.delete('u1-task1', context_user2)  # Should not delete
    assert await task_store.get('u1-task1', context_user1) is not None

    await task_store.delete('u1-task1', context_user1)  # Should delete
    assert await task_store.get('u1-task1', context_user1) is None

    # Cleanup remaining tasks
    await task_store.delete('u1-task2', context_user1)
    await task_store.delete('u2-task1', context_user2)


@pytest.mark.asyncio
async def test_get_0_3_task_detailed(
    db_store_parameterized: DatabaseTaskStore,
) -> None:
    """Test retrieving a detailed legacy v0.3 task from the database.

    This test simulates a database that already contains legacy v0.3 JSON data
    (string-based enums, different field names) and verifies that the store
    correctly converts it to the modern Protobuf-based Task model.
    """

    task_id = 'legacy-detailed-1'
    owner = 'legacy_user'
    context_user = ServerCallContext(user=SampleUser(user_name=owner))

    # 1. Create a detailed legacy Task using v0.3 models
    legacy_task = types_v03.Task(
        id=task_id,
        context_id='legacy-ctx-1',
        status=types_v03.TaskStatus(
            state=types_v03.TaskState.working,
            message=types_v03.Message(
                message_id='msg-status',
                role=types_v03.Role.agent,
                parts=[
                    types_v03.Part(
                        root=types_v03.TextPart(text='Legacy status message')
                    )
                ],
            ),
            timestamp='2023-10-27T10:00:00Z',
        ),
        history=[
            types_v03.Message(
                message_id='msg-1',
                role=types_v03.Role.user,
                parts=[
                    types_v03.Part(root=types_v03.TextPart(text='Hello legacy'))
                ],
            ),
            types_v03.Message(
                message_id='msg-2',
                role=types_v03.Role.agent,
                parts=[
                    types_v03.Part(
                        root=types_v03.DataPart(data={'legacy_key': 'value'})
                    )
                ],
            ),
        ],
        artifacts=[
            types_v03.Artifact(
                artifact_id='art-1',
                name='Legacy Artifact',
                parts=[
                    types_v03.Part(
                        root=types_v03.FilePart(
                            file=types_v03.FileWithUri(
                                uri='https://example.com/legacy.txt',
                                mime_type='text/plain',
                            )
                        )
                    )
                ],
            )
        ],
        metadata={'meta_key': 'meta_val'},
    )

    # 2. Manually insert the legacy data into the database
    # We must bypass the store's save() method because it expects Protobuf objects.
    async with db_store_parameterized.async_session_maker.begin() as session:
        # Pydantic model_dump(mode='json') produces exactly what would be in the legacy DB
        legacy_data = legacy_task.model_dump(mode='json')

        stmt = insert(db_store_parameterized.task_model).values(
            id=task_id,
            context_id=legacy_task.context_id,
            owner=owner,
            status=legacy_data['status'],
            history=legacy_data['history'],
            artifacts=legacy_data['artifacts'],
            task_metadata=legacy_data['metadata'],
            kind='task',
            last_updated=None,
        )
        await session.execute(stmt)

    # 3. Retrieve the task using the standard store.get()
    # This will trigger conversion from legacy to 1.0 format in the _from_orm method
    retrieved_task = await db_store_parameterized.get(task_id, context_user)

    # 4. Verify the conversion to modern Protobuf
    assert retrieved_task is not None
    assert retrieved_task.id == task_id
    assert retrieved_task.context_id == 'legacy-ctx-1'

    # Check Status & State (The most critical part: string 'working' -> enum TASK_STATE_WORKING)
    assert retrieved_task.status.state == TaskState.TASK_STATE_WORKING
    assert retrieved_task.status.message.message_id == 'msg-status'
    assert retrieved_task.status.message.role == Role.ROLE_AGENT
    assert (
        retrieved_task.status.message.parts[0].text == 'Legacy status message'
    )

    # Check History
    assert len(retrieved_task.history) == 2
    assert retrieved_task.history[0].message_id == 'msg-1'
    assert retrieved_task.history[0].role == Role.ROLE_USER
    assert retrieved_task.history[0].parts[0].text == 'Hello legacy'

    assert retrieved_task.history[1].message_id == 'msg-2'
    assert retrieved_task.history[1].role == Role.ROLE_AGENT
    assert (
        MessageToDict(retrieved_task.history[1].parts[0].data)['legacy_key']
        == 'value'
    )

    # Check Artifacts
    assert len(retrieved_task.artifacts) == 1
    assert retrieved_task.artifacts[0].artifact_id == 'art-1'
    assert retrieved_task.artifacts[0].name == 'Legacy Artifact'
    assert (
        retrieved_task.artifacts[0].parts[0].url
        == 'https://example.com/legacy.txt'
    )

    # Check Metadata
    assert dict(retrieved_task.metadata) == {'meta_key': 'meta_val'}

    retrieved_tasks = await db_store_parameterized.list(
        ListTasksRequest(), context_user
    )
    assert retrieved_tasks is not None
    assert retrieved_tasks.tasks == [retrieved_task]

    await db_store_parameterized.delete(task_id, context_user)


@pytest.mark.asyncio
async def test_get_0_3_task_keeps_generation(
    db_store_parameterized: DatabaseTaskStore,
) -> None:
    """A legacy row keeps the generation the migration backfilled."""
    task_id = 'legacy-generation-1'
    context_user = ServerCallContext(user=SampleUser(user_name='legacy_user'))
    legacy_task = types_v03.Task(
        id=task_id,
        context_id='legacy-ctx-1',
        status=types_v03.TaskStatus(state=types_v03.TaskState.input_required),
    )
    async with db_store_parameterized.async_session_maker.begin() as session:
        await session.execute(
            insert(db_store_parameterized.task_model).values(
                id=task_id,
                context_id=legacy_task.context_id,
                owner='legacy_user',
                status=legacy_task.model_dump(mode='json')['status'],
                kind='task',
                generation=7,
            )
        )

    retrieved_task = await db_store_parameterized.get(task_id, context_user)

    assert retrieved_task is not None
    assert retrieved_task.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
    assert retrieved_task.generation == 7

    await db_store_parameterized.delete(task_id, context_user)


@pytest.mark.asyncio
async def test_custom_conversion():
    engine = MagicMock()
    # Custom callables
    mock_to_orm = MagicMock(
        return_value=TaskModel(id='custom_id', protocol_version='custom')
    )
    mock_from_orm = MagicMock(return_value=Task(id='custom_id'))
    store = DatabaseTaskStore(
        engine=engine,
        core_to_model_conversion=mock_to_orm,
        model_to_core_conversion=mock_from_orm,
    )

    task = Task(id='123')
    model = store._to_orm(task, 'owner')
    assert model.id == 'custom_id'
    mock_to_orm.assert_called_once_with(task, 'owner')
    model_instance = TaskModel(id='dummy')
    loaded_task = store._from_orm(model_instance)
    assert loaded_task.id == 'custom_id'
    mock_from_orm.assert_called_once_with(model_instance)


@pytest.mark.asyncio
async def test_core_to_0_3_model_conversion(
    db_store_parameterized: DatabaseTaskStore,
) -> None:
    """Test storing and retrieving tasks in v0.3 format using conversion utilities.

    Tests both class-level and instance-level assignment of the conversion function.
    Setting the model_to_core_conversion class variables to compat_task_model_to_core would be redundant
    as it is always called when retrieving 0.3 tasks.
    """
    store = db_store_parameterized

    # Set the v0.3 persistence utilities
    store.core_to_model_conversion = core_to_compat_task_model
    task_id = 'v03-persistence-task'
    original_task = Task(
        id=task_id,
        context_id='v03-context',
        status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
        metadata={'key': 'value'},
    )

    # 1. Save the task (will use core_to_compat_task_model)
    await store.save(original_task, TEST_CONTEXT)

    # 2. Verify it's stored in v0.3 format directly in DB
    async with store.async_session_maker() as session:
        db_task = await session.get(TaskModel, task_id)
        assert db_task is not None
        assert db_task.protocol_version == '0.3'
        # v0.3 status JSON uses string for state
        assert isinstance(db_task.status, dict)
        assert db_task.status['state'] == 'working'

    # 3. Retrieve the task (will use compat_task_model_to_core)
    retrieved_task = await store.get(task_id, context=TEST_CONTEXT)
    assert retrieved_task is not None
    assert retrieved_task.id == original_task.id
    assert retrieved_task.status.state == TaskState.TASK_STATE_WORKING
    assert dict(retrieved_task.metadata) == {'key': 'value'}
    # Reset conversion attributes
    store.core_to_model_conversion = None
    await store.delete('v03-persistence-task', TEST_CONTEXT)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'model_to_core',
    [
        pytest.param(None, id='default-to-core'),
        pytest.param(compat_task_model_to_core, id='explicit-to-core'),
    ],
)
async def test_0_3_model_conversion_roundtrips_generation(
    db_store_parameterized: DatabaseTaskStore,
    model_to_core: Callable[[TaskModel], Task] | None,
) -> None:
    """v0.3 conversion preserves task generation on save and get."""
    store = DatabaseTaskStore(
        engine=db_store_parameterized.engine,
        create_table=False,
        core_to_model_conversion=core_to_compat_task_model,
        model_to_core_conversion=model_to_core,
    )
    task_id = 'v03-generation-roundtrip'
    original_task = Task(
        id=task_id,
        context_id='v03-context',
        status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
        generation=5,
    )
    try:
        await store.save(original_task, TEST_CONTEXT)

        async with store.async_session_maker() as session:
            db_task = await session.get(TaskModel, task_id)
            assert db_task is not None
            assert db_task.protocol_version == '0.3'
            assert db_task.generation == 5

        retrieved_task = await store.get(task_id, context=TEST_CONTEXT)
        assert retrieved_task is not None
        assert retrieved_task.generation == 5
    finally:
        await store.delete(task_id, TEST_CONTEXT)


@pytest.mark.asyncio
async def test_0_3_model_conversions_store_and_return_no_artifact_role(
    db_store_parameterized: DatabaseTaskStore,
) -> None:
    """With conversion hooks the store does not track timelines: no `role`."""
    converted: list[Task] = []

    def to_model(task: Task, owner: str) -> TaskModel:
        converted.append(task)
        return core_to_compat_task_model(task, owner)

    def to_core(model: TaskModel) -> Task:
        task = compat_task_model_to_core(model)
        for artifact in task.artifacts:
            artifact.role = Role.ROLE_USER
        return task

    store = DatabaseTaskStore(
        engine=db_store_parameterized.engine,
        create_table=False,
        core_to_model_conversion=to_model,
        model_to_core_conversion=to_core,
    )
    task_id = 'v03-hooks-no-role'
    original_task = Task(
        id=task_id,
        context_id='v03-context',
        status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
        artifacts=[
            Artifact(
                artifact_id='a-1',
                parts=[Part(text='x')],
                role=Role.ROLE_AGENT,
            )
        ],
    )
    try:
        await store.save(original_task, TEST_CONTEXT)
        retrieved_task = await store.get(task_id, context=TEST_CONTEXT)
    finally:
        await store.delete(task_id, TEST_CONTEXT)

    assert not store.tracks_timeline
    assert [[a.role for a in t.artifacts] for t in converted] == [
        [Role.ROLE_UNSPECIFIED]
    ]
    assert original_task.artifacts[0].role == Role.ROLE_AGENT
    assert retrieved_task is not None
    assert [a.artifact_id for a in retrieved_task.artifacts] == ['a-1']
    assert [a.role for a in retrieved_task.artifacts] == [Role.ROLE_UNSPECIFIED]


def test_compat_task_model_to_core_roundtrips_generation() -> None:
    """Direct v0.3 conversion round-trip keeps generation and tolerates missing attribute."""
    from types import SimpleNamespace

    original = Task(
        id='v03-direct-gen',
        context_id='v03-ctx',
        status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
        generation=5,
    )
    model = core_to_compat_task_model(original, 'owner-1')
    roundtripped = compat_task_model_to_core(model)
    assert roundtripped.generation == 5

    # Pre-migration / custom rows without a generation column read as 0.
    legacy_row = SimpleNamespace(
        id=model.id,
        context_id=model.context_id,
        status=model.status,
        artifacts=model.artifacts,
        history=model.history,
        task_metadata=model.task_metadata,
    )
    assert compat_task_model_to_core(legacy_row).generation == 0  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_core_to_0_3_model_conversion_with_custom_table_name(
    db_store_parameterized: DatabaseTaskStore,
) -> None:
    """The v0.3 conversion writes to the store's table, not to `tasks`.

    `core_to_compat_task_model` returns the default `TaskModel`, which maps
    to the `tasks` table.
    """
    engine = db_store_parameterized.engine
    store = DatabaseTaskStore(
        engine=engine,
        table_name='v03_custom_tasks',
        core_to_model_conversion=core_to_compat_task_model,
    )
    task = Task(
        id='v03-custom-table-task',
        context_id='v03-context',
        status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
    )
    try:
        await store.save(task, TEST_CONTEXT)

        retrieved = await store.get(task.id, TEST_CONTEXT)
        assert retrieved is not None
        assert retrieved.status.state == TaskState.TASK_STATE_WORKING

        async with store.async_session_maker() as session:
            db_task = await session.get(store.task_model, task.id)
            assert db_task is not None
            assert db_task.protocol_version == '0.3'
            assert db_task.kind == 'task'
            assert await session.get(TaskModel, task.id) is None
    finally:
        table = store.task_model.__table__  # type: ignore[attr-defined]
        async with engine.begin() as conn:
            await conn.run_sync(table.drop, checkfirst=True)
        Base.metadata.remove(table)


def _task(task_id: str, seconds: int | None) -> Task:
    task = Task(
        id=task_id,
        context_id='ctx',
        status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
    )
    if seconds is not None:
        task.status.timestamp.FromSeconds(seconds)
    return task


async def _list_all(store: DatabaseTaskStore, page_size: int) -> list[str]:
    seen: list[str] = []
    params = ListTasksRequest(page_size=page_size)
    while True:
        page = await store.list(params, TEST_CONTEXT)
        seen.extend(task.id for task in page.tasks)
        if not page.next_page_token:
            return seen
        params.page_token = page.next_page_token


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'change, task_id, expected_second_page',
    [
        # The last task returned moves to the top: the listing continues.
        ('update', 't4', ['t3', 't2']),
        # The next task moves above the cursor: skipped this pass, no repeats.
        ('update', 't3', ['t2', 't1']),
        # Deleting either task does not invalidate the token.
        ('delete', 't4', ['t3', 't2']),
        ('delete', 't3', ['t2', 't1']),
    ],
)
async def test_list_tasks_page_token_survives_task_changes(
    db_store_parameterized: DatabaseTaskStore,
    change: str,
    task_id: str,
    expected_second_page: list[str],
) -> None:
    """Regression test for #1280: the token is a position, not a task lookup."""
    store = db_store_parameterized
    for i in range(1, 6):
        await store.save(_task(f't{i}', 1_700_000_000 + i), TEST_CONTEXT)
    first = await store.list(ListTasksRequest(page_size=2), TEST_CONTEXT)
    assert [task.id for task in first.tasks] == ['t5', 't4']

    if change == 'update':
        await store.save(_task(task_id, 1_800_000_000), TEST_CONTEXT)
    else:
        await store.delete(task_id, TEST_CONTEXT)
    second = await store.list(
        ListTasksRequest(page_size=2, page_token=first.next_page_token),
        TEST_CONTEXT,
    )

    assert [task.id for task in second.tasks] == expected_second_page


@pytest.mark.asyncio
@pytest.mark.parametrize('page_size', [1, 2, 20])
async def test_list_tasks_pages_through_ties_and_missing_timestamps(
    db_store_parameterized: DatabaseTaskStore, page_size: int
) -> None:
    """Equal timestamps (as on second-precision backends) and missing ones."""
    store = db_store_parameterized
    for task in (
        _task('a', 1_700_000_000),
        _task('b', 1_700_000_000),
        _task('c', 1_700_000_000),
        _task('newest', 1_700_000_100),
        _task('undated-a', None),
        _task('undated-b', None),
    ):
        await store.save(task, TEST_CONTEXT)

    assert await _list_all(store, page_size) == [
        'newest',
        'c',
        'b',
        'a',
        'undated-b',
        'undated-a',
    ]


@pytest.mark.asyncio
async def test_list_tasks_rejects_malformed_cursor_token(
    db_store_parameterized: DatabaseTaskStore,
) -> None:
    token = urlsafe_b64encode(b'{"ts":"soon","id":"t1"}').decode().rstrip('=')

    with pytest.raises(InvalidParamsError):
        await db_store_parameterized.list(
            ListTasksRequest(page_size=2, page_token=token), TEST_CONTEXT
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'timestamp_ns',
    [
        pytest.param(-62_135_596_800_000_000_001, id='before-min-timestamp'),
        pytest.param(253_402_300_800_000_000_000, id='after-max-timestamp'),
        pytest.param(-(10**100), id='huge-negative'),
        pytest.param(10**100, id='huge-positive'),
    ],
)
async def test_list_tasks_rejects_out_of_range_cursor_timestamp(
    db_store_parameterized: DatabaseTaskStore, timestamp_ns: int
) -> None:
    token = encode_list_tasks_cursor(
        ListTasksCursor(timestamp_ns=timestamp_ns, task_id='t1')
    )

    with pytest.raises(InvalidParamsError, match='Invalid page token'):
        await db_store_parameterized.list(
            ListTasksRequest(page_size=2, page_token=token), TEST_CONTEXT
        )


# Ensure aiosqlite, asyncpg, and aiomysql are installed in the test environment (added to pyproject.toml).
