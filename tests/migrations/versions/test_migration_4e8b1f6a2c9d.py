import asyncio
import importlib
import os
import sqlite3
import tempfile

from collections.abc import Generator
from importlib.resources import files
from unittest.mock import patch

import pytest

from a2a.a2a_db_cli import run_migrations
from alembic import command
from alembic.config import Config


try:
    importlib.import_module(
        'a2a.migrations.versions.4e8b1f6a2c9d_add_a2a_1_1_schema'
    )
except (ImportError, AttributeError):
    pass


REVISION = '4e8b1f6a2c9d'
PREV_REVISION = 'b5e3d1c8a2f7'
TIMELINE_COLUMNS = {'timeline', 'created_at', 'updated_at'}
WORK_QUEUE_TABLES = {'a2a_replicas', 'a2a_task_claims', 'a2a_work_items'}
_CUSTOM_WORK_QUEUE_FLAGS = [
    '--replicas-table',
    'my_replicas',
    '--task-claims-table',
    'my_claims',
    '--work-items-table',
    'my_items',
]


@pytest.fixture(autouse=True)
def mock_logging_config() -> Generator[None, None, None]:
    """Prevent tests from mutating global logging state."""
    with patch('logging.basicConfig'), patch('logging.config.fileConfig'):
        yield


@pytest.fixture
def temp_db() -> Generator[str, None, None]:
    """Create a temporary SQLite database for testing."""
    fd, path = tempfile.mkstemp(suffix='.db')
    os.close(fd)
    yield path
    if os.path.exists(path):
        os.remove(path)


def _run(db_url: str, *args: str) -> None:
    with patch('sys.argv', ['a2a-db', '--database-url', db_url, *args]):
        run_migrations()


def _setup_previous_head(
    db_path: str, db_url: str, *, seed_rows: bool = False
) -> None:
    """Create the base tables, upgrade to PREV_REVISION, and optionally seed rows."""
    conn = sqlite3.connect(db_path)
    conn.execute("""
        CREATE TABLE tasks (
            id VARCHAR(36) PRIMARY KEY,
            context_id VARCHAR(36) NOT NULL,
            kind VARCHAR(16) NOT NULL,
            status TEXT,
            artifacts TEXT,
            history TEXT,
            metadata TEXT
        )
    """)
    conn.execute("""
        CREATE TABLE push_notification_configs (
            task_id VARCHAR(36),
            config_id VARCHAR(255),
            config_data BLOB NOT NULL,
            PRIMARY KEY (task_id, config_id)
        )
    """)
    conn.commit()
    conn.close()
    _run(db_url, 'upgrade', PREV_REVISION)

    if seed_rows:
        conn = sqlite3.connect(db_path)
        conn.executemany(
            'INSERT INTO tasks (id, context_id, kind, owner) VALUES (?, ?, ?, ?)',
            [
                ('t-versioned', 'c', 'task', 'alice'),
                ('t-plain', 'c', 'task', None),
            ],
        )
        conn.execute(
            'INSERT INTO task_versions (task_id, owner, version) VALUES (?, ?, ?)',
            ('t-versioned', 'alice', 7),
        )
        conn.executemany(
            'INSERT INTO task_events (task_id, owner, task_version, event_data) '
            'VALUES (?, ?, ?, ?)',
            [
                ('t-versioned', 'alice', 6, b''),
                ('t-versioned', 'alice', 7, b''),
            ],
        )
        conn.commit()
        conn.close()


def _tables(db_path: str) -> set[str]:
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute("SELECT name FROM sqlite_schema WHERE type='table'")
        return {row[0] for row in rows}
    finally:
        conn.close()


def _columns(db_path: str, table: str) -> set[str]:
    conn = sqlite3.connect(db_path)
    try:
        return {row[1] for row in conn.execute(f'PRAGMA table_info({table})')}
    finally:
        conn.close()


def _indexes(db_path: str, table: str) -> set[str]:
    conn = sqlite3.connect(db_path)
    try:
        return {row[1] for row in conn.execute(f'PRAGMA index_list({table})')}
    finally:
        conn.close()


def test_migration_4e8b1f6a2c9d_backfills_and_downgrades(temp_db: str) -> None:
    """Upgrade adds and backfills generation columns; downgrade drops them."""
    db_url = f'sqlite+aiosqlite:///{temp_db}'
    _setup_previous_head(temp_db, db_url, seed_rows=True)

    _run(db_url, 'upgrade', REVISION)

    conn = sqlite3.connect(temp_db)
    try:
        assert dict(conn.execute('SELECT id, generation FROM tasks')) == {
            't-versioned': 7,
            't-plain': 1,
        }
        assert [
            row[0]
            for row in conn.execute(
                'SELECT generation FROM task_events ORDER BY seq'
            )
        ] == [6, 7]
    finally:
        conn.close()

    _run(db_url, 'downgrade', PREV_REVISION)

    assert 'generation' not in _columns(temp_db, 'tasks')
    assert 'generation' not in _columns(temp_db, 'task_events')


def test_migration_4e8b1f6a2c9d_backfills_from_custom_versions_table(
    temp_db: str,
) -> None:
    """Custom --task-versions-table is used to backfill tasks.generation."""
    db_url = f'sqlite+aiosqlite:///{temp_db}'
    _setup_previous_head(temp_db, db_url)

    conn = sqlite3.connect(temp_db)
    conn.execute('ALTER TABLE task_versions RENAME TO custom_versions')
    conn.execute(
        'INSERT INTO tasks (id, context_id, kind, owner) '
        "VALUES ('t-versioned', 'c', 'task', 'alice')"
    )
    conn.execute(
        'INSERT INTO custom_versions (task_id, owner, version) '
        "VALUES ('t-versioned', 'alice', 9)"
    )
    conn.commit()
    conn.close()

    _run(
        db_url,
        '--task-versions-table',
        'custom_versions',
        'upgrade',
        REVISION,
    )

    conn = sqlite3.connect(temp_db)
    try:
        assert dict(conn.execute('SELECT id, generation FROM tasks')) == {
            't-versioned': 9,
        }
    finally:
        conn.close()


def test_migration_4e8b1f6a2c9d_work_queue_full_cycle(temp_db: str) -> None:
    """Upgrade creates the work queue tables and indexes; downgrade drops them."""
    db_url = f'sqlite+aiosqlite:///{temp_db}'
    _setup_previous_head(temp_db, db_url)

    _run(db_url, 'upgrade', REVISION)

    assert _columns(temp_db, 'a2a_replicas') == {'replica_id', 'beat', 'dead'}
    assert _columns(temp_db, 'a2a_task_claims') == {
        'task_id',
        'replica_id',
        'epoch',
        'context',
        'turn_running',
    }
    assert _columns(temp_db, 'a2a_work_items') == {
        'id',
        'task_id',
        'state',
        'submitter',
        'kind',
        'streaming',
        'request',
        'context',
        'turn_start',
        'result',
    }
    assert 'ix_a2a_task_claims_replica_id' in _indexes(
        temp_db, 'a2a_task_claims'
    )
    assert {
        'ix_a2a_work_items_task_id',
        'ix_a2a_work_items_state_task_id',
    } <= _indexes(temp_db, 'a2a_work_items')
    assert 'tasks' in _tables(temp_db)

    _run(db_url, 'downgrade', PREV_REVISION)

    tables = _tables(temp_db)
    assert not WORK_QUEUE_TABLES & tables
    assert {'task_versions', 'task_events'} <= tables


def test_migration_4e8b1f6a2c9d_timeline_full_cycle(temp_db: str) -> None:
    """Upgrade adds timeline and timestamp columns; downgrade drops them."""
    db_url = f'sqlite+aiosqlite:///{temp_db}'
    _setup_previous_head(temp_db, db_url)

    _run(db_url, 'upgrade', REVISION)
    assert TIMELINE_COLUMNS <= _columns(temp_db, 'tasks')

    _run(db_url, 'downgrade', PREV_REVISION)
    assert not TIMELINE_COLUMNS & _columns(temp_db, 'tasks')


def test_migration_4e8b1f6a2c9d_second_upgrade_is_a_no_op(
    temp_db: str,
) -> None:
    """Running the upgrade twice or re-executing its body is safe and preserves data."""
    db_url = f'sqlite+aiosqlite:///{temp_db}'
    _setup_previous_head(temp_db, db_url, seed_rows=True)
    _run(db_url, 'upgrade', REVISION)
    _run(db_url, 'upgrade', REVISION)

    conn = sqlite3.connect(temp_db)
    conn.execute(
        'INSERT INTO tasks (id, context_id, kind, generation, timeline) '
        "VALUES ('t1', 'c1', 'task', 42, '[]')"
    )
    # Run the revision body again, as when two deployments upgrade at once.
    conn.execute(
        'UPDATE a2a_alembic_version SET version_num = ?', (PREV_REVISION,)
    )
    conn.commit()
    conn.close()
    before_columns = _columns(temp_db, 'tasks')

    _run(db_url, 'upgrade', REVISION)

    assert _columns(temp_db, 'tasks') == before_columns
    assert 'generation' in _columns(temp_db, 'task_events')
    assert WORK_QUEUE_TABLES <= _tables(temp_db)
    conn = sqlite3.connect(temp_db)
    try:
        assert conn.execute(
            "SELECT generation, timeline FROM tasks WHERE id = 't1'"
        ).fetchall() == [(42, '[]')]
    finally:
        conn.close()


def test_migration_4e8b1f6a2c9d_offline(
    temp_db: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """Offline (--sql) mode emits upgrade and downgrade DDL without touching the DB."""
    db_url = f'sqlite+aiosqlite:///{temp_db}'
    _setup_previous_head(temp_db, db_url)

    _run(db_url, '--sql', 'upgrade', f'{PREV_REVISION}:{REVISION}')
    upgrade_sql = capsys.readouterr().out
    assert 'ALTER TABLE tasks ADD COLUMN generation' in upgrade_sql
    assert 'ALTER TABLE task_events ADD COLUMN generation' in upgrade_sql
    for table in ('a2a_replicas', 'a2a_task_claims', 'a2a_work_items'):
        assert f'CREATE TABLE {table}' in upgrade_sql
    for col in ('timeline', 'created_at', 'updated_at'):
        assert f'ALTER TABLE tasks ADD COLUMN {col}' in upgrade_sql
    assert 'generation' not in _columns(temp_db, 'tasks')
    assert not WORK_QUEUE_TABLES & _tables(temp_db)
    assert not TIMELINE_COLUMNS & _columns(temp_db, 'tasks')

    _run(db_url, '--sql', 'downgrade', f'{REVISION}:{PREV_REVISION}')
    downgrade_sql = capsys.readouterr().out
    for col in ('timeline', 'created_at', 'updated_at', 'generation'):
        assert f'ALTER TABLE tasks DROP COLUMN {col}' in downgrade_sql
    assert 'ALTER TABLE task_events DROP COLUMN generation' in downgrade_sql
    for table in ('a2a_replicas', 'a2a_task_claims', 'a2a_work_items'):
        assert f'DROP TABLE {table}' in downgrade_sql


@pytest.mark.parametrize(
    ('configured_table', 'expected_table'),
    [
        (None, 'task_events'),
        ('custom_task_events', 'custom_task_events'),
    ],
)
def test_migration_4e8b1f6a2c9d_mysql_events_table_offline(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    configured_table: str | None,
    expected_table: str,
) -> None:
    """MySQL offline upgrade widens event_data; downgrade does not narrow it."""
    monkeypatch.setenv('DATABASE_URL', 'mysql+aiomysql://u:p@localhost/unused')
    cfg = Config()
    cfg.set_main_option(
        'script_location', str(files('a2a').joinpath('migrations'))
    )
    if configured_table is not None:
        cfg.set_main_option('task_events_table', configured_table)

    command.upgrade(cfg, f'{PREV_REVISION}:{REVISION}', sql=True)
    upgrade_sql = capsys.readouterr().out
    assert f'ALTER TABLE {expected_table}' in upgrade_sql
    assert 'LONGBLOB' in upgrade_sql
    if configured_table is not None:
        assert 'ALTER TABLE task_events' not in upgrade_sql

    command.downgrade(cfg, f'{REVISION}:{PREV_REVISION}', sql=True)
    downgrade_sql = capsys.readouterr().out
    assert 'BLOB' not in downgrade_sql


def _custom_queue(db_url: str):
    from a2a.server.cluster import DatabaseWorkQueue
    from sqlalchemy.ext.asyncio import create_async_engine

    engine = create_async_engine(db_url)
    queue = DatabaseWorkQueue(
        engine,
        replica_name='migration-check',
        create_table=False,
        replica_table_name='my_replicas',
        claim_table_name='my_claims',
        work_item_table_name='my_items',
    )
    return engine, queue


async def _start_and_close_custom_queue(db_url: str) -> None:
    engine, queue = _custom_queue(db_url)
    try:
        await queue.start()
        await queue.aclose()
    finally:
        await engine.dispose()


def test_migration_4e8b1f6a2c9d_custom_table_names(temp_db: str) -> None:
    """Custom work queue table names are created, used and dropped."""
    db_url = f'sqlite+aiosqlite:///{temp_db}'
    _setup_previous_head(temp_db, db_url)

    _run(db_url, 'upgrade', REVISION, *_CUSTOM_WORK_QUEUE_FLAGS)

    tables = _tables(temp_db)
    assert {'my_replicas', 'my_claims', 'my_items'} <= tables
    assert not WORK_QUEUE_TABLES & tables
    assert 'ix_my_claims_replica_id' in _indexes(temp_db, 'my_claims')
    assert {'ix_my_items_task_id', 'ix_my_items_state_task_id'} <= _indexes(
        temp_db, 'my_items'
    )

    asyncio.run(_start_and_close_custom_queue(db_url))

    _run(db_url, 'downgrade', PREV_REVISION, *_CUSTOM_WORK_QUEUE_FLAGS)

    tables = _tables(temp_db)
    assert not {'my_replicas', 'my_claims', 'my_items'} & tables
    assert {'task_versions', 'task_events'} <= tables


def test_migration_4e8b1f6a2c9d_custom_table_names_offline(
    temp_db: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """Offline upgrade and downgrade emit DDL for custom table names."""
    db_url = f'sqlite+aiosqlite:///{temp_db}'

    _run(
        db_url,
        '--sql',
        *_CUSTOM_WORK_QUEUE_FLAGS,
        'upgrade',
        f'{PREV_REVISION}:{REVISION}',
    )
    upgrade_sql = capsys.readouterr().out

    _run(
        db_url,
        '--sql',
        *_CUSTOM_WORK_QUEUE_FLAGS,
        'downgrade',
        f'{REVISION}:{PREV_REVISION}',
    )
    downgrade_sql = capsys.readouterr().out

    for table in ('my_replicas', 'my_claims', 'my_items'):
        assert f'CREATE TABLE {table}' in upgrade_sql
        assert f'DROP TABLE {table}' in downgrade_sql
    assert 'CREATE INDEX ix_my_items_state_task_id' in upgrade_sql
    assert 'DROP INDEX ix_my_items_state_task_id' in downgrade_sql
    for table in WORK_QUEUE_TABLES:
        assert table not in upgrade_sql
        assert table not in downgrade_sql


def test_migration_4e8b1f6a2c9d_work_queue_matches_the_models(
    temp_db: str,
) -> None:
    """The migration creates the same columns as the ORM models."""
    from a2a.server.models import ReplicaModel, TaskClaimModel, WorkItemModel

    db_url = f'sqlite+aiosqlite:///{temp_db}'
    _setup_previous_head(temp_db, db_url)
    _run(db_url, 'upgrade', REVISION)
    for model in (ReplicaModel, TaskClaimModel, WorkItemModel):
        table = model.__table__
        assert _columns(temp_db, table.name) == set(table.columns.keys())


def test_start_without_custom_tables_names_the_migration_flags(
    temp_db: str,
) -> None:
    """The missing-table error tells how to migrate the custom table names."""
    db_url = f'sqlite+aiosqlite:///{temp_db}'
    with pytest.raises(RuntimeError) as exc_info:
        asyncio.run(_start_and_close_custom_queue(db_url))

    message = str(exc_info.value)
    assert "'my_replicas', 'my_claims', 'my_items'" in message
    assert (
        'a2a-db upgrade --replicas-table my_replicas '
        '--task-claims-table my_claims --work-items-table my_items'
    ) in message


def test_migration_4e8b1f6a2c9d_custom_tasks_table(temp_db: str) -> None:
    """Custom tasks table receives generation and timeline columns and drops them."""
    db_url = f'sqlite+aiosqlite:///{temp_db}'
    _setup_previous_head(temp_db, db_url)
    conn = sqlite3.connect(temp_db)
    conn.execute(
        'CREATE TABLE custom_tasks ('
        'id VARCHAR(36) PRIMARY KEY, kind VARCHAR(16), owner VARCHAR(255))'
    )
    conn.commit()
    conn.close()

    _run(db_url, '--tasks-table', 'custom_tasks', 'upgrade', REVISION)

    expected = TIMELINE_COLUMNS | {'generation'}
    assert expected <= _columns(temp_db, 'custom_tasks')
    assert not expected & _columns(temp_db, 'tasks')

    _run(db_url, '--tasks-table', 'custom_tasks', 'downgrade', PREV_REVISION)

    assert not expected & _columns(temp_db, 'custom_tasks')
