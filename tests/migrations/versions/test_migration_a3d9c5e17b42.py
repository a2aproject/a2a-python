import importlib

from pathlib import Path
from typing import Generator
from unittest.mock import patch

import pytest
import sqlalchemy as sa

from a2a.a2a_db_cli import run_migrations


# Explicitly import the migration module so it is tracked when Alembic loads it
# dynamically. Revision id starts with a letter, so this import is valid.
try:
    importlib.import_module(
        'a2a.migrations.versions.a3d9c5e17b42_widen_context_id'
    )
except (ImportError, AttributeError):
    pass


REVISION = 'a3d9c5e17b42'
PREV_REVISION = 'b5e3d1c8a2f7'


@pytest.fixture(autouse=True)
def mock_logging_config() -> Generator[None, None, None]:
    """Prevent tests from mutating global logging state."""
    with patch('logging.basicConfig'), patch('logging.config.fileConfig'):
        yield


def _run(*args: str) -> None:
    with patch('sys.argv', ['a2a-db', *args]):
        run_migrations()


@pytest.mark.parametrize(
    ('db_url', 'expected'),
    [
        (
            'postgresql+asyncpg://user@localhost/db',
            'ALTER TABLE my_tasks ALTER COLUMN context_id TYPE VARCHAR(255)',
        ),
        (
            'mysql+aiomysql://user@localhost/db',
            'ALTER TABLE my_tasks MODIFY context_id VARCHAR(255) NOT NULL',
        ),
    ],
    ids=['postgresql', 'mysql'],
)
def test_upgrade_widens_context_id(
    db_url: str, expected: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """Upgrade widens the column on the configured tasks table."""
    _run(
        '--database-url',
        db_url,
        '--tasks-table',
        'my_tasks',
        '--sql',
        'upgrade',
        f'{PREV_REVISION}:{REVISION}',
    )

    assert expected in capsys.readouterr().out


def test_downgrade_keeps_the_wider_column(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Narrowing would fail on, or truncate, longer context IDs."""
    _run(
        '--database-url',
        'postgresql+asyncpg://user@localhost/db',
        '--sql',
        'downgrade',
        f'{REVISION}:{PREV_REVISION}',
    )

    assert 'ALTER TABLE' not in capsys.readouterr().out


@pytest.mark.parametrize('with_table', [True, False])
def test_sqlite_full_cycle(tmp_path: Path, with_table: bool) -> None:
    """SQLite ignores VARCHAR lengths and cannot alter a type, so it is skipped."""
    path = (tmp_path / 'test.db').as_posix()
    if with_table:
        engine = sa.create_engine(f'sqlite:///{path}')
        with engine.begin() as conn:
            conn.execute(
                sa.text(
                    'CREATE TABLE tasks (id VARCHAR(36) PRIMARY KEY, '
                    'context_id VARCHAR(36) NOT NULL)'
                )
            )
        engine.dispose()
    db_url = f'sqlite+aiosqlite:///{path}'

    _run('--database-url', db_url, 'upgrade', REVISION)
    _run('--database-url', db_url, 'downgrade', PREV_REVISION)
