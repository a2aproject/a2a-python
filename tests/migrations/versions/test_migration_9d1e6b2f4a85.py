import os
import sqlite3
import tempfile

from collections.abc import Generator
from unittest.mock import patch

import pytest

from a2a.a2a_db_cli import run_migrations


REVISION = '9d1e6b2f4a85'
PREV_REVISION = 'c4f2a91e7d30'
NEW_COLUMNS = {'timeline', 'created_at', 'updated_at'}


@pytest.fixture(autouse=True)
def mock_logging_config():
    """Prevent tests from mutating global logging state."""
    with patch('logging.basicConfig'), patch('logging.config.fileConfig'):
        yield


@pytest.fixture
def temp_db() -> Generator[str, None, None]:
    fd, path = tempfile.mkstemp(suffix='.db')
    os.close(fd)
    yield path
    if os.path.exists(path):
        os.remove(path)


def _run(db_url: str, *args: str) -> None:
    with patch('sys.argv', ['a2a-db', '--database-url', db_url, *args]):
        run_migrations()


def _setup_previous_head(db_path: str, db_url: str) -> None:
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


def _columns(db_path: str, table: str) -> set[str]:
    conn = sqlite3.connect(db_path)
    try:
        return {row[1] for row in conn.execute(f'PRAGMA table_info({table})')}
    finally:
        conn.close()


def test_migration_9d1e6b2f4a85_full_cycle(temp_db: str) -> None:
    db_url = f'sqlite+aiosqlite:///{temp_db}'
    _setup_previous_head(temp_db, db_url)

    _run(db_url, 'upgrade', REVISION)
    assert NEW_COLUMNS <= _columns(temp_db, 'tasks')

    _run(db_url, 'downgrade', PREV_REVISION)
    assert not NEW_COLUMNS & _columns(temp_db, 'tasks')


def test_migration_9d1e6b2f4a85_matches_the_models(temp_db: str) -> None:
    from a2a.server.models import TaskModel

    db_url = f'sqlite+aiosqlite:///{temp_db}'
    _setup_previous_head(temp_db, db_url)
    _run(db_url, 'upgrade', REVISION)
    assert _columns(temp_db, 'tasks') == set(TaskModel.__table__.columns.keys())


def test_migration_9d1e6b2f4a85_second_upgrade_is_a_no_op(
    temp_db: str,
) -> None:
    db_url = f'sqlite+aiosqlite:///{temp_db}'
    _setup_previous_head(temp_db, db_url)
    _run(db_url, 'upgrade', REVISION)
    conn = sqlite3.connect(temp_db)
    conn.execute(
        'INSERT INTO tasks (id, context_id, kind, timeline) '
        "VALUES ('t1', 'c1', 'task', '[]')"
    )
    # Run the revision body again, as when two deployments upgrade at once.
    conn.execute(
        'UPDATE a2a_alembic_version SET version_num = ?', (PREV_REVISION,)
    )
    conn.commit()
    conn.close()
    before = _columns(temp_db, 'tasks')

    _run(db_url, 'upgrade', REVISION)

    assert _columns(temp_db, 'tasks') == before
    conn = sqlite3.connect(temp_db)
    try:
        assert conn.execute('SELECT timeline FROM tasks').fetchall() == [
            ('[]',)
        ]
    finally:
        conn.close()


def test_migration_9d1e6b2f4a85_custom_tasks_table(temp_db: str) -> None:
    db_url = f'sqlite+aiosqlite:///{temp_db}'
    _setup_previous_head(temp_db, db_url)
    conn = sqlite3.connect(temp_db)
    conn.execute(
        'CREATE TABLE custom_tasks (id VARCHAR(36) PRIMARY KEY, kind VARCHAR(16))'
    )
    conn.commit()
    conn.close()

    with patch(
        'sys.argv',
        [
            'a2a-db',
            '--database-url',
            db_url,
            '--tasks-table',
            'custom_tasks',
            'upgrade',
            REVISION,
        ],
    ):
        run_migrations()

    assert NEW_COLUMNS <= _columns(temp_db, 'custom_tasks')
    assert not NEW_COLUMNS & _columns(temp_db, 'tasks')
