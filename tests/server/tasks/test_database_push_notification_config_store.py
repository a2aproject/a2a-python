import os

from collections.abc import AsyncGenerator
from unittest.mock import MagicMock

import pytest

from a2a.auth.user import User
from a2a.compat.v0_3 import types as types_v03
from a2a.server.context import ServerCallContext
from sqlalchemy import insert


# Skip entire test module if SQLAlchemy is not installed
pytest.importorskip('sqlalchemy', reason='Database tests require SQLAlchemy')
pytest.importorskip(
    'cryptography',
    reason='Database tests require Cryptography. Install extra encryption',
)

import pytest_asyncio

from _pytest.mark.structures import ParameterSet
from a2a.compat.v0_3.model_conversions import (
    core_to_compat_push_notification_config_model,
)
from a2a.server.models import (
    Base,
    PushNotificationConfigModel,
)  # Important: To get Base.metadata
from a2a.server.tasks import DatabasePushNotificationConfigStore
from a2a.types.a2a_pb2 import (
    Task,
    TaskPushNotificationConfig,
    TaskState,
    TaskStatus,
)
from a2a.utils.errors import VersionNotSupportedError

# Now safe to import SQLAlchemy-dependent modules
from cryptography.fernet import Fernet
from google.protobuf.json_format import MessageToJson
from google.protobuf.timestamp_pb2 import Timestamp
from sqlalchemy import select
from sqlalchemy.ext.asyncio import (
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.inspection import inspect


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


# Create a proper Timestamp for TaskStatus
def _create_timestamp() -> Timestamp:
    """Create a Timestamp from ISO format string."""
    ts = Timestamp()
    ts.FromJsonString('2023-01-01T00:00:00Z')
    return ts


# Minimal Task object for testing - remains the same
task_status_submitted = TaskStatus(
    state=TaskState.TASK_STATE_SUBMITTED, timestamp=_create_timestamp()
)
MINIMAL_TASK_OBJ = Task(
    id='task-abc',
    context_id='session-xyz',
    status=task_status_submitted,
    metadata={'test_key': 'test_value'},
)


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


MINIMAL_CALL_CONTEXT = ServerCallContext(user=SampleUser(user_name='user'))


@pytest_asyncio.fixture(params=DB_CONFIGS)
async def db_store_parameterized(
    request,
) -> AsyncGenerator[DatabasePushNotificationConfigStore, None]:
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
        store = DatabasePushNotificationConfigStore(
            engine=engine,
            create_table=False,
            encryption_key=Fernet.generate_key(),
        )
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
    db_store_parameterized: DatabasePushNotificationConfigStore,
) -> None:
    """Test that tables are created (implicitly by fixture setup)."""
    # Ensure store is initialized (already done by fixture, but good for clarity)
    await db_store_parameterized._ensure_initialized()

    # Use the store's engine for inspection
    async with db_store_parameterized.engine.connect() as conn:

        def has_table_sync(sync_conn):
            inspector = inspect(sync_conn)
            return inspector.has_table(
                PushNotificationConfigModel.__tablename__
            )

        assert await conn.run_sync(has_table_sync)


@pytest.mark.asyncio
async def test_initialize_is_idempotent(
    db_store_parameterized: DatabasePushNotificationConfigStore,
) -> None:
    """Test that tables are created (implicitly by fixture setup)."""
    # Ensure store is initialized (already done by fixture, but good for clarity)
    await db_store_parameterized.initialize()
    # Call initialize again to check idempotency
    await db_store_parameterized.initialize()


@pytest.mark.asyncio
async def test_set_and_get_info_single_config(
    db_store_parameterized: DatabasePushNotificationConfigStore,
):
    """Test setting and retrieving a single configuration."""
    task_id = 'task-1'
    config = TaskPushNotificationConfig(
        task_id=task_id,
        id='config-1',
        url='http://example.com',
        protocol_version='1.1',
    )

    await db_store_parameterized.set_info(task_id, config, MINIMAL_CALL_CONTEXT)
    retrieved_configs = await db_store_parameterized.get_info(
        task_id, MINIMAL_CALL_CONTEXT
    )

    assert len(retrieved_configs) == 1
    assert retrieved_configs[0] == config


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('header_version', 'config_version', 'expected'),
    [
        pytest.param('1.0', '', '1.0', id='header-1.0'),
        pytest.param('1.1', '', '1.1', id='header-1.1'),
        pytest.param('1.1', '1.0', '1.0', id='config-wins'),
        pytest.param('1.0', '1.1', '1.1', id='config-newer-than-header'),
        pytest.param('1.1', '1.0.5', '1.0', id='config-patch-dropped'),
    ],
)
async def test_set_info_returns_the_stored_config_without_mutating_input(
    db_store_parameterized: DatabasePushNotificationConfigStore,
    header_version: str,
    config_version: str,
    expected: str,
):
    """set_info returns what it stored and leaves the caller's config alone."""
    task_id = 'task-normalize'
    config = TaskPushNotificationConfig(
        url='http://example.com', protocol_version=config_version
    )
    context = ServerCallContext(
        user=SampleUser(user_name='user'), protocol_version=header_version
    )

    stored = await db_store_parameterized.set_info(task_id, config, context)

    assert (stored.task_id, stored.id) == (task_id, task_id)
    assert stored.protocol_version == expected
    assert (config.task_id, config.id) == ('', '')
    retrieved_configs = await db_store_parameterized.get_info(task_id, context)
    assert retrieved_configs == [stored]


@pytest.mark.asyncio
@pytest.mark.parametrize('config_version', ['1.2', '2.0', '0.3', 'abc'])
async def test_set_info_rejects_unsupported_protocol_version(
    db_store_parameterized: DatabasePushNotificationConfigStore,
    config_version: str,
):
    config = TaskPushNotificationConfig(
        url='http://example.com', protocol_version=config_version
    )

    with pytest.raises(VersionNotSupportedError):
        await db_store_parameterized.set_info(
            'task-reject', config, MINIMAL_CALL_CONTEXT
        )


@pytest.mark.asyncio
async def test_set_and_get_info_multiple_configs(
    db_store_parameterized: DatabasePushNotificationConfigStore,
):
    """Test setting and retrieving multiple configurations for a single task."""

    task_id = 'task-1'
    config1 = TaskPushNotificationConfig(
        id='config-1',
        task_id=task_id,
        url='http://example.com/1',
        protocol_version='1.1',
    )
    config2 = TaskPushNotificationConfig(
        id='config-2',
        task_id=task_id,
        url='http://example.com/2',
        protocol_version='1.1',
    )

    await db_store_parameterized.set_info(
        task_id, config1, MINIMAL_CALL_CONTEXT
    )
    await db_store_parameterized.set_info(
        task_id, config2, MINIMAL_CALL_CONTEXT
    )
    retrieved_configs = await db_store_parameterized.get_info(
        task_id, MINIMAL_CALL_CONTEXT
    )

    assert len(retrieved_configs) == 2
    assert config1 in retrieved_configs
    assert config2 in retrieved_configs


@pytest.mark.asyncio
async def test_set_info_updates_existing_config(
    db_store_parameterized: DatabasePushNotificationConfigStore,
):
    """Test that setting an existing config ID updates the record."""
    task_id = 'task-1'
    config_id = 'config-1'
    initial_config = TaskPushNotificationConfig(
        id=config_id, url='http://initial.url'
    )
    updated_config = TaskPushNotificationConfig(
        id=config_id, url='http://updated.url'
    )

    await db_store_parameterized.set_info(
        task_id, initial_config, MINIMAL_CALL_CONTEXT
    )
    await db_store_parameterized.set_info(
        task_id, updated_config, MINIMAL_CALL_CONTEXT
    )
    retrieved_configs = await db_store_parameterized.get_info(
        task_id, MINIMAL_CALL_CONTEXT
    )

    assert len(retrieved_configs) == 1
    assert retrieved_configs[0].url == 'http://updated.url'


@pytest.mark.asyncio
async def test_set_info_defaults_config_id_to_task_id(
    db_store_parameterized: DatabasePushNotificationConfigStore,
):
    """Test that config.id defaults to task_id if not provided."""
    task_id = 'task-1'
    config = TaskPushNotificationConfig(url='http://example.com')  # id is None

    await db_store_parameterized.set_info(task_id, config, MINIMAL_CALL_CONTEXT)
    retrieved_configs = await db_store_parameterized.get_info(
        task_id, MINIMAL_CALL_CONTEXT
    )

    assert len(retrieved_configs) == 1
    assert retrieved_configs[0].id == task_id


@pytest.mark.asyncio
async def test_get_info_not_found(
    db_store_parameterized: DatabasePushNotificationConfigStore,
):
    """Test getting info for a task with no configs returns an empty list."""
    retrieved_configs = await db_store_parameterized.get_info(
        'non-existent-task', MINIMAL_CALL_CONTEXT
    )
    assert retrieved_configs == []


@pytest.mark.asyncio
async def test_delete_info_specific_config(
    db_store_parameterized: DatabasePushNotificationConfigStore,
):
    """Test deleting a single, specific configuration."""
    task_id = 'task-1'
    config1 = TaskPushNotificationConfig(
        task_id=task_id, id='config-1', url='http://a.com'
    )
    config2 = TaskPushNotificationConfig(
        task_id=task_id,
        id='config-2',
        url='http://b.com',
        protocol_version='1.1',
    )

    await db_store_parameterized.set_info(
        task_id, config1, MINIMAL_CALL_CONTEXT
    )
    await db_store_parameterized.set_info(
        task_id, config2, MINIMAL_CALL_CONTEXT
    )

    await db_store_parameterized.delete_info(
        task_id, MINIMAL_CALL_CONTEXT, 'config-1'
    )
    retrieved_configs = await db_store_parameterized.get_info(
        task_id, MINIMAL_CALL_CONTEXT
    )

    assert len(retrieved_configs) == 1
    assert retrieved_configs[0] == config2


@pytest.mark.asyncio
async def test_delete_info_all_for_task(
    db_store_parameterized: DatabasePushNotificationConfigStore,
):
    """Test deleting all configurations for a task when config_id is None."""

    task_id = 'task-1'
    config1 = TaskPushNotificationConfig(id='config-1', url='http://a.com')
    config2 = TaskPushNotificationConfig(id='config-2', url='http://b.com')

    await db_store_parameterized.set_info(
        task_id, config1, MINIMAL_CALL_CONTEXT
    )
    await db_store_parameterized.set_info(
        task_id, config2, MINIMAL_CALL_CONTEXT
    )

    await db_store_parameterized.delete_info(
        task_id, MINIMAL_CALL_CONTEXT, None
    )
    retrieved_configs = await db_store_parameterized.get_info(
        task_id, MINIMAL_CALL_CONTEXT
    )

    assert retrieved_configs == []


@pytest.mark.asyncio
async def test_delete_info_not_found(
    db_store_parameterized: DatabasePushNotificationConfigStore,
):
    """Test that deleting a non-existent config does not raise an error."""
    # Should not raise
    await db_store_parameterized.delete_info(
        'task-1', MINIMAL_CALL_CONTEXT, 'non-existent-config'
    )


@pytest.mark.asyncio
async def test_data_is_encrypted_in_db(
    db_store_parameterized: DatabasePushNotificationConfigStore,
):
    """Verify that the data stored in the database is actually encrypted."""
    task_id = 'encrypted-task'
    config = TaskPushNotificationConfig(
        task_id=task_id,
        id='config-1',
        url='http://secret.url',
        token='secret-token',
        protocol_version='1.1',
    )
    plain_json = MessageToJson(config)

    await db_store_parameterized.set_info(task_id, config, MINIMAL_CALL_CONTEXT)

    # Directly query the database to inspect the raw data
    async_session = async_sessionmaker(
        db_store_parameterized.engine, expire_on_commit=False
    )
    async with async_session() as session:
        stmt = select(PushNotificationConfigModel).where(
            PushNotificationConfigModel.task_id == task_id
        )
        result = await session.execute(stmt)
        db_model = result.scalar_one()

    assert db_model.config_data != plain_json.encode('utf-8')

    fernet = db_store_parameterized._fernet

    decrypted_data = fernet.decrypt(db_model.config_data)  # type: ignore
    assert decrypted_data.decode('utf-8') == plain_json


@pytest.mark.asyncio
async def test_decryption_error_with_wrong_key(
    db_store_parameterized: DatabasePushNotificationConfigStore,
):
    """Test that using the wrong key to decrypt raises a ValueError."""
    # 1. Store with one key

    task_id = 'wrong-key-task'
    config = TaskPushNotificationConfig(id='config-1', url='http://secret.url')
    await db_store_parameterized.set_info(task_id, config, MINIMAL_CALL_CONTEXT)

    # 2. Try to read with a different key
    # Directly query the database to inspect the raw data
    wrong_key = Fernet.generate_key()
    store2 = DatabasePushNotificationConfigStore(
        db_store_parameterized.engine, encryption_key=wrong_key
    )

    retrieved_configs = await store2.get_info(task_id, MINIMAL_CALL_CONTEXT)
    assert retrieved_configs == []

    # _from_orm should raise a ValueError
    async_session = async_sessionmaker(
        db_store_parameterized.engine, expire_on_commit=False
    )
    async with async_session() as session:
        db_model = await session.get(
            PushNotificationConfigModel, (task_id, 'config-1')
        )

        with pytest.raises(ValueError):
            store2._from_orm(db_model)  # type: ignore


@pytest.mark.asyncio
async def test_decryption_error_with_no_key(
    db_store_parameterized: DatabasePushNotificationConfigStore,
):
    """Test that using the wrong key to decrypt raises a ValueError."""
    # 1. Store with one key

    task_id = 'wrong-key-task'
    config = TaskPushNotificationConfig(id='config-1', url='http://secret.url')
    await db_store_parameterized.set_info(task_id, config, MINIMAL_CALL_CONTEXT)

    # 2. Try to read with no key set
    # Directly query the database to inspect the raw data
    store2 = DatabasePushNotificationConfigStore(db_store_parameterized.engine)

    retrieved_configs = await store2.get_info(task_id, MINIMAL_CALL_CONTEXT)
    assert retrieved_configs == []

    # _from_orm should raise a ValueError
    async_session = async_sessionmaker(
        db_store_parameterized.engine, expire_on_commit=False
    )
    async with async_session() as session:
        db_model = await session.get(
            PushNotificationConfigModel, (task_id, 'config-1')
        )

        with pytest.raises(ValueError):
            store2._from_orm(db_model)  # type: ignore


@pytest.mark.asyncio
async def test_custom_table_name(
    db_store_parameterized: DatabasePushNotificationConfigStore,
):
    """Test that the store works correctly with a custom table name."""
    table_name = 'my_custom_push_configs'
    engine = db_store_parameterized.engine
    custom_store = None
    try:
        # Use a new store with a custom table name
        custom_store = DatabasePushNotificationConfigStore(
            engine=engine,
            create_table=True,
            table_name=table_name,
            encryption_key=Fernet.generate_key(),
        )

        task_id = 'custom-table-task'
        config = TaskPushNotificationConfig(
            task_id=task_id,
            id='config-1',
            url='http://custom.url',
            protocol_version='1.1',
        )

        # This will create the table on first use
        await custom_store.set_info(task_id, config, MINIMAL_CALL_CONTEXT)
        retrieved_configs = await custom_store.get_info(
            task_id, MINIMAL_CALL_CONTEXT
        )

        assert len(retrieved_configs) == 1
        assert retrieved_configs[0] == config

        # Verify the custom table exists and has data
        async with custom_store.engine.connect() as conn:

            def has_table_sync(sync_conn):
                inspector = inspect(sync_conn)
                return inspector.has_table(table_name)

            assert await conn.run_sync(has_table_sync)

            result = await conn.execute(
                select(custom_store.config_model).where(
                    custom_store.config_model.task_id == task_id
                )
            )
            assert result.scalar_one_or_none() is not None
    finally:
        if custom_store:
            # Clean up the dynamically created table from the metadata
            # to prevent errors in subsequent parameterized test runs.
            Base.metadata.remove(custom_store.config_model.__table__)  # type: ignore


@pytest.mark.asyncio
async def test_set_and_get_info_multiple_configs_no_key(
    db_store_parameterized: DatabasePushNotificationConfigStore,
):
    """Test setting and retrieving multiple configurations for a single task."""

    store = DatabasePushNotificationConfigStore(
        engine=db_store_parameterized.engine,
        create_table=False,
        encryption_key=None,  # No encryption key
    )
    await store.initialize()

    task_id = 'task-1'
    config1 = TaskPushNotificationConfig(
        task_id=task_id,
        id='config-1',
        url='http://example.com/1',
        protocol_version='1.1',
    )
    config2 = TaskPushNotificationConfig(
        task_id=task_id,
        id='config-2',
        url='http://example.com/2',
        protocol_version='1.1',
    )

    await store.set_info(task_id, config1, MINIMAL_CALL_CONTEXT)
    await store.set_info(task_id, config2, MINIMAL_CALL_CONTEXT)
    retrieved_configs = await store.get_info(task_id, MINIMAL_CALL_CONTEXT)

    assert len(retrieved_configs) == 2
    assert config1 in retrieved_configs
    assert config2 in retrieved_configs


@pytest.mark.asyncio
async def test_data_is_not_encrypted_in_db_if_no_key_is_set(
    db_store_parameterized: DatabasePushNotificationConfigStore,
):
    """Test data is not encrypted when no encryption key is set."""

    store = DatabasePushNotificationConfigStore(
        engine=db_store_parameterized.engine,
        create_table=False,
        encryption_key=None,  # No encryption key
    )
    await store.initialize()

    task_id = 'task-1'
    config = TaskPushNotificationConfig(
        task_id=task_id,
        id='config-1',
        url='http://example.com/1',
        protocol_version='1.1',
    )
    plain_json = MessageToJson(config)

    await store.set_info(task_id, config, MINIMAL_CALL_CONTEXT)

    # Directly query the database to inspect the raw data
    async_session = async_sessionmaker(
        db_store_parameterized.engine, expire_on_commit=False
    )
    async with async_session() as session:
        stmt = select(PushNotificationConfigModel).where(
            PushNotificationConfigModel.task_id == task_id
        )
        result = await session.execute(stmt)
        db_model = result.scalar_one()

    assert db_model.config_data == plain_json.encode('utf-8')


@pytest.mark.asyncio
async def test_decryption_fallback_for_unencrypted_data(
    db_store_parameterized: DatabasePushNotificationConfigStore,
):
    """Test reading unencrypted data with an encryption-enabled store."""
    # 1. Store unencrypted data using a new store instance without a key
    unencrypted_store = DatabasePushNotificationConfigStore(
        engine=db_store_parameterized.engine,
        create_table=False,  # Table already exists from fixture
        encryption_key=None,
    )
    await unencrypted_store.initialize()

    task_id = 'mixed-encryption-task'
    config = TaskPushNotificationConfig(
        task_id=task_id,
        id='config-1',
        url='http://plain.url',
        protocol_version='1.1',
    )
    await unencrypted_store.set_info(task_id, config, MINIMAL_CALL_CONTEXT)

    # 2. Try to read with the encryption-enabled store from the fixture
    retrieved_configs = await db_store_parameterized.get_info(
        task_id, MINIMAL_CALL_CONTEXT
    )

    # Should fall back to parsing as plain JSON and not fail
    assert len(retrieved_configs) == 1
    assert retrieved_configs[0] == config


@pytest.mark.asyncio
async def test_parsing_error_after_successful_decryption(
    db_store_parameterized: DatabasePushNotificationConfigStore,
):
    """Test that a parsing error after successful decryption is handled."""

    task_id = 'corrupted-data-task'
    config_id = 'config-1'

    # 1. Encrypt data that is NOT valid JSON
    fernet = Fernet(Fernet.generate_key())
    corrupted_payload = b'this is not valid json'
    encrypted_data = fernet.encrypt(corrupted_payload)

    # 2. Manually insert this corrupted data into the DB
    async_session = async_sessionmaker(
        db_store_parameterized.engine, expire_on_commit=False
    )
    async with async_session() as session:
        db_model = PushNotificationConfigModel(
            task_id=task_id,
            config_id=config_id,
            config_data=encrypted_data,
            owner='user',
        )
        session.add(db_model)
        await session.commit()

    # 3. get_info should log an error and return an empty list
    retrieved_configs = await db_store_parameterized.get_info(
        task_id, MINIMAL_CALL_CONTEXT
    )
    assert retrieved_configs == []

    # 4. _from_orm should raise a ValueError
    async with async_session() as session:
        db_model_retrieved = await session.get(
            PushNotificationConfigModel, (task_id, config_id)
        )

        with pytest.raises(ValueError):
            db_store_parameterized._from_orm(db_model_retrieved)  # type: ignore


@pytest.mark.asyncio
async def test_owner_resource_scoping(
    db_store_parameterized: DatabasePushNotificationConfigStore,
) -> None:
    """Test that operations are scoped to the correct owner."""
    config_store = db_store_parameterized

    context_user1 = ServerCallContext(user=SampleUser(user_name='user1'))
    context_user2 = ServerCallContext(user=SampleUser(user_name='user2'))

    # Create configs for different owners
    task1_u1_config1 = TaskPushNotificationConfig(
        id='t1-u1-c1', url='http://u1.com/1'
    )
    task1_u1_config2 = TaskPushNotificationConfig(
        id='t1-u1-c2', url='http://u1.com/2'
    )
    task1_u2_config1 = TaskPushNotificationConfig(
        id='t1-u2-c1', url='http://u2.com/1'
    )
    task2_u1_config1 = TaskPushNotificationConfig(
        id='t2-u1-c1', url='http://u1.com/3'
    )

    await config_store.set_info('task1', task1_u1_config1, context_user1)
    await config_store.set_info('task1', task1_u1_config2, context_user1)
    await config_store.set_info('task1', task1_u2_config1, context_user2)
    await config_store.set_info('task2', task2_u1_config1, context_user1)

    # Test GET_INFO
    # User 1 should get only their configs for task1
    u1_task1_configs = await config_store.get_info('task1', context_user1)
    assert len(u1_task1_configs) == 2
    assert {c.id for c in u1_task1_configs} == {'t1-u1-c1', 't1-u1-c2'}

    # User 2 should get only their configs for task1
    u2_task1_configs = await config_store.get_info('task1', context_user2)
    assert len(u2_task1_configs) == 1
    assert u2_task1_configs[0].id == 't1-u2-c1'

    # User 2 should get no configs for task2
    u2_task2_configs = await config_store.get_info('task2', context_user2)
    assert len(u2_task2_configs) == 0

    # User 1 should get their config for task2
    u1_task2_configs = await config_store.get_info('task2', context_user1)
    assert len(u1_task2_configs) == 1
    assert u1_task2_configs[0].id == 't2-u1-c1'

    # Test DELETE_INFO
    # User 2 deleting User 1's config should not work
    await config_store.delete_info('task1', context_user2, 't1-u1-c1')
    u1_task1_configs = await config_store.get_info('task1', context_user1)
    assert len(u1_task1_configs) == 2

    # User 1 deleting their own config
    await config_store.delete_info(
        'task1',
        context_user1,
        't1-u1-c1',
    )
    u1_task1_configs = await config_store.get_info('task1', context_user1)
    assert len(u1_task1_configs) == 1
    assert u1_task1_configs[0].id == 't1-u1-c2'

    # User 1 deleting all configs for task2
    await config_store.delete_info('task2', context=context_user1)
    u1_task2_configs = await config_store.get_info('task2', context_user1)
    assert len(u1_task2_configs) == 0

    # Cleanup remaining
    await config_store.delete_info('task1', context=context_user1)
    await config_store.delete_info('task1', context=context_user2)


@pytest.mark.asyncio
async def test_get_info_for_dispatch_returns_all_owners(
    db_store_parameterized: DatabasePushNotificationConfigStore,
) -> None:
    """get_info_for_dispatch MUST return configs across all owners.

    The dispatch path has no caller identity (the originating request
    has completed by the time notifications fire). Authorization
    happened at registration time. The DB query must therefore filter
    on task_id only, with no owner predicate.
    """
    config_store = db_store_parameterized

    alice_ctx = ServerCallContext(user=SampleUser(user_name='alice'))
    bob_ctx = ServerCallContext(user=SampleUser(user_name='bob'))

    alice_cfg = TaskPushNotificationConfig(
        id='alice-cfg', url='http://alice.example.com/cb'
    )
    bob_cfg = TaskPushNotificationConfig(
        id='bob-cfg', url='http://bob.example.com/cb'
    )
    other_task_cfg = TaskPushNotificationConfig(
        id='alice-other', url='http://alice.example.com/other'
    )

    await config_store.set_info('shared-task', alice_cfg, alice_ctx)
    await config_store.set_info('shared-task', bob_cfg, bob_ctx)
    # An unrelated config on a different task -- must NOT leak through.
    await config_store.set_info('other-task', other_task_cfg, alice_ctx)

    dispatched = await config_store.get_info_for_dispatch('shared-task')

    assert {c.id for c in dispatched} == {'alice-cfg', 'bob-cfg'}
    assert {c.url for c in dispatched} == {
        'http://alice.example.com/cb',
        'http://bob.example.com/cb',
    }

    # Sanity: user-callable get_info remains owner-scoped on the same data.
    alice_view = await config_store.get_info('shared-task', alice_ctx)
    assert {c.id for c in alice_view} == {'alice-cfg'}
    bob_view = await config_store.get_info('shared-task', bob_ctx)
    assert {c.id for c in bob_view} == {'bob-cfg'}

    # Cleanup
    await config_store.delete_info('shared-task', context=alice_ctx)
    await config_store.delete_info('shared-task', context=bob_ctx)
    await config_store.delete_info('other-task', context=alice_ctx)


@pytest.mark.asyncio
async def test_get_0_3_push_notification_config_detailed(
    db_store_parameterized: DatabasePushNotificationConfigStore,
) -> None:
    """Test retrieving a legacy v0.3 push notification config from the database.

    This test simulates a database that already contains legacy v0.3 JSON data
    and verifies that the store correctly converts it to the modern Protobuf model.
    """
    task_id = 'legacy-push-1'
    config_id = 'config-legacy-1'
    owner = 'legacy_user'
    context_user = ServerCallContext(user=SampleUser(user_name=owner))

    # 1. Create a legacy PushNotificationConfig using v0.3 models
    legacy_config = types_v03.PushNotificationConfig(
        id=config_id,
        url='https://example.com/push',
        token='legacy-token',
        authentication=types_v03.PushNotificationAuthenticationInfo(
            schemes=['bearer'],
            credentials='legacy-creds',
        ),
    )

    # 2. Manually insert the legacy data into the database
    # For PushNotificationConfigStore, the data is stored in the config_data column.
    async with db_store_parameterized.async_session_maker.begin() as session:
        # Pydantic model_dump_json() produces the JSON that we'll store.
        # Note: DatabasePushNotificationConfigStore normally encrypts this, but here
        # we'll store it as plain JSON bytes to simulate legacy data.
        legacy_json = legacy_config.model_dump_json()

        stmt = insert(db_store_parameterized.config_model).values(
            task_id=task_id,
            config_id=config_id,
            owner=owner,
            config_data=legacy_json.encode('utf-8'),
        )
        await session.execute(stmt)

    # 3. Retrieve the config using the standard store.get_info()
    # This will trigger the DatabasePushNotificationConfigStore._from_orm legacy conversion
    retrieved_configs = await db_store_parameterized.get_info(
        task_id, context_user
    )

    # 4. Verify the conversion to modern Protobuf
    assert len(retrieved_configs) == 1
    retrieved = retrieved_configs[0]
    assert retrieved.task_id == task_id
    assert retrieved.id == config_id
    assert retrieved.url == 'https://example.com/push'
    assert retrieved.token == 'legacy-token'
    assert retrieved.authentication.scheme == 'bearer'
    assert retrieved.authentication.credentials == 'legacy-creds'


@pytest.mark.asyncio
async def test_custom_conversion():
    engine = MagicMock()

    # Custom callables
    mock_to_orm = MagicMock(
        return_value=PushNotificationConfigModel(task_id='t1', config_id='c1')
    )
    mock_from_orm = MagicMock(
        return_value=TaskPushNotificationConfig(id='custom_config')
    )
    store = DatabasePushNotificationConfigStore(
        engine=engine,
        core_to_model_conversion=mock_to_orm,
        model_to_core_conversion=mock_from_orm,
    )

    config = TaskPushNotificationConfig(id='orig')
    model = store._to_orm('t1', config, 'owner')
    assert model.config_id == 'c1'
    mock_to_orm.assert_called_once_with('t1', config, 'owner', None)

    model_instance = PushNotificationConfigModel(task_id='t1', config_id='c1')
    loaded_config = store._from_orm(model_instance)
    assert loaded_config.id == 'custom_config'
    mock_from_orm.assert_called_once_with(model_instance)


@pytest.mark.asyncio
async def test_core_to_0_3_model_conversion(
    db_store_parameterized: DatabasePushNotificationConfigStore,
) -> None:
    """Test storing and retrieving push notification configs in v0.3 format using conversion utilities.

    Tests both class-level and instance-level assignment of the conversion function.
    Setting the model_to_core_conversion to compat_push_notification_config_model_to_core would be redundant as
    it is always called when retrieving 0.3 PushNotificationConfigs.
    """
    store = db_store_parameterized

    # Set the v0.3 persistence utilities
    store.core_to_model_conversion = (
        core_to_compat_push_notification_config_model
    )

    task_id = 'v03-persistence-task'
    config_id = 'c1'
    original_config = TaskPushNotificationConfig(
        id=config_id,
        url='https://example.com/push',
        token='legacy-token',
    )
    # 1. Save the config (will use core_to_compat_push_notification_config_model)
    await store.set_info(task_id, original_config, MINIMAL_CALL_CONTEXT)

    # 2. Verify it's stored in v0.3 format directly in DB
    async with store.async_session_maker() as session:
        db_model = await session.get(store.config_model, (task_id, config_id))
        assert db_model is not None
        assert db_model.protocol_version == '0.3'
        # v0.3 JSON structure for PushNotificationConfig (unwrapped)
        import json

        raw_data = db_model.config_data
        if store._fernet:
            raw_data = store._fernet.decrypt(raw_data)
        data = json.loads(raw_data.decode('utf-8'))
        assert data['url'] == 'https://example.com/push'
        assert data['id'] == 'c1'
        assert data['token'] == 'legacy-token'
        assert 'taskId' not in data

    # 3. Retrieve the config (will use compat_push_notification_config_model_to_core)
    retrieved_configs = await store.get_info(task_id, MINIMAL_CALL_CONTEXT)
    assert len(retrieved_configs) == 1
    retrieved = retrieved_configs[0]
    assert retrieved.id == original_config.id
    assert retrieved.url == original_config.url
    assert retrieved.token == original_config.token

    # Reset conversion attributes
    store.core_to_model_conversion = None
    await store.delete_info(task_id, MINIMAL_CALL_CONTEXT)


@pytest.mark.asyncio
async def test_core_to_0_3_model_conversion_with_custom_table_name(
    db_store_parameterized: DatabasePushNotificationConfigStore,
) -> None:
    """The v0.3 conversion writes to the store's table.

    `core_to_compat_push_notification_config_model` returns the default
    `PushNotificationConfigModel`, which maps to `push_notification_configs`.
    """
    engine = db_store_parameterized.engine
    store = DatabasePushNotificationConfigStore(
        engine=engine,
        table_name='v03_custom_push_configs',
        core_to_model_conversion=core_to_compat_push_notification_config_model,
    )
    task_id = 'v03-custom-table-task'
    config = TaskPushNotificationConfig(id='c1', url='https://example.com/push')
    try:
        await store.set_info(task_id, config, MINIMAL_CALL_CONTEXT)

        retrieved = await store.get_info(task_id, MINIMAL_CALL_CONTEXT)
        assert [c.url for c in retrieved] == ['https://example.com/push']

        async with store.async_session_maker() as session:
            db_model = await session.get(store.config_model, (task_id, 'c1'))
            assert db_model is not None
            assert db_model.protocol_version == '0.3'
            assert (
                await session.get(PushNotificationConfigModel, (task_id, 'c1'))
                is None
            )
    finally:
        table = store.config_model.__table__  # type: ignore[attr-defined]
        async with engine.begin() as conn:
            await conn.run_sync(table.drop, checkfirst=True)
        Base.metadata.remove(table)
