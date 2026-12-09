import importlib
import os
import sqlite3
import tempfile

from typing import Generator
from unittest.mock import patch

import pytest

from a2a.a2a_db_cli import run_migrations


# Explicitly import the migration module so it is tracked when Alembic loads it
# dynamically. Revision id starts with a letter, so this import is valid.
try:
    importlib.import_module(
        'a2a.migrations.versions.c4f2a91e7d30_add_work_queue_tables'
    )
except (ImportError, AttributeError):
    pass


REVISION = 'c4f2a91e7d30'
PREV_REVISION = '7c2f4e91b0d3'


@pytest.fixture(autouse=True)
def mock_logging_config():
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


def _setup_initial_schema(db_path: str) -> None:
    """Create the base tasks/push tables the earlier migrations expect."""
    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()
    cursor.execute("""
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
    cursor.execute("""
        CREATE TABLE push_notification_configs (
            task_id VARCHAR(36),
            config_id VARCHAR(255),
            config_data BLOB NOT NULL,
            PRIMARY KEY (task_id, config_id)
        )
    """)
    conn.commit()
    conn.close()


def _upgrade(db_url: str, revision: str = REVISION) -> None:
    with patch(
        'sys.argv',
        ['a2a-db', '--database-url', db_url, 'upgrade', revision],
    ):
        run_migrations()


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


def test_migration_c4f2a91e7d30_full_cycle(temp_db: str) -> None:
    """Upgrade creates the work queue tables and indexes; downgrade drops them."""
    db_url = f'sqlite+aiosqlite:///{temp_db}'
    _setup_initial_schema(temp_db)

    _upgrade(db_url)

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

    with patch(
        'sys.argv',
        ['a2a-db', '--database-url', db_url, 'downgrade', PREV_REVISION],
    ):
        run_migrations()

    tables = _tables(temp_db)
    assert not {'a2a_replicas', 'a2a_task_claims', 'a2a_work_items'} & tables
    assert {'task_versions', 'task_events'} <= tables


def test_migration_c4f2a91e7d30_idempotency(temp_db: str) -> None:
    """Running the upgrade twice must not fail."""
    db_url = f'sqlite+aiosqlite:///{temp_db}'
    _setup_initial_schema(temp_db)
    _upgrade(db_url)
    _upgrade(db_url)

    assert {'a2a_replicas', 'a2a_task_claims', 'a2a_work_items'} <= _tables(
        temp_db
    )


def test_migration_c4f2a91e7d30_matches_the_models() -> None:
    """The migration creates the same columns as the ORM models."""
    from a2a.server.models import ReplicaModel, TaskClaimModel, WorkItemModel

    fd, path = tempfile.mkstemp(suffix='.db')
    os.close(fd)
    try:
        _setup_initial_schema(path)
        _upgrade(f'sqlite+aiosqlite:///{path}')
        for model in (ReplicaModel, TaskClaimModel, WorkItemModel):
            table = model.__table__
            assert _columns(path, table.name) == set(table.columns.keys())
    finally:
        os.remove(path)


def test_migration_c4f2a91e7d30_offline(
    temp_db: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """Offline (--sql) mode emits the DDL without touching the database."""
    db_url = f'sqlite+aiosqlite:///{temp_db}'
    _setup_initial_schema(temp_db)

    with patch(
        'sys.argv',
        ['a2a-db', '--database-url', db_url, '--sql', 'upgrade', REVISION],
    ):
        run_migrations()

    out = capsys.readouterr().out
    for table in ('a2a_replicas', 'a2a_task_claims', 'a2a_work_items'):
        assert f'CREATE TABLE {table}' in out
    assert 'a2a_work_items' not in _tables(temp_db)


def test_migration_c4f2a91e7d30_mysql_custom_events_table_offline(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MySQL offline upgrade widens the configured custom task_events_table."""
    from importlib.resources import files

    from alembic import command
    from alembic.config import Config

    monkeypatch.setenv('DATABASE_URL', 'mysql+aiomysql://u:p@localhost/unused')
    cfg = Config()
    cfg.set_main_option(
        'script_location', str(files('a2a').joinpath('migrations'))
    )
    cfg.set_main_option('task_events_table', 'custom_task_events')

    command.upgrade(cfg, f'{PREV_REVISION}:{REVISION}', sql=True)

    out = capsys.readouterr().out
    assert 'ALTER TABLE custom_task_events' in out
    assert 'LONGBLOB' in out
    assert 'ALTER TABLE task_events' not in out
