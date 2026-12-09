"""add timeline, created_at and updated_at to tasks

Revision ID: 9d1e6b2f4a85
Revises: c4f2a91e7d30
Create Date: 2026-12-08 12:00:00.000000

"""

import logging

from collections.abc import Sequence

import sqlalchemy as sa


try:
    from alembic import context
except ImportError as e:
    raise ImportError(
        "A2A migrations require the 'db-cli' extra. Install with: 'pip install a2a-sdk[db-cli]'."
    ) from e

from a2a.migrations.migration_utils import (
    add_column,
    drop_column,
    table_exists,
)


# revision identifiers, used by Alembic.
revision: str = '9d1e6b2f4a85'
down_revision: str | Sequence[str] | None = 'c4f2a91e7d30'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


_COLUMNS: tuple[tuple[str, sa.types.TypeEngine], ...] = (
    ('timeline', sa.JSON()),
    ('created_at', sa.DateTime()),
    ('updated_at', sa.DateTime()),
)


def upgrade() -> None:
    """Add the columns. Tasks written before 1.1 keep them empty."""
    tasks_table = context.config.get_main_option('tasks_table', 'tasks')
    if not table_exists(tasks_table):
        logging.warning(
            "Table '%s' does not exist. Skipping upgrade for this table.",
            tasks_table,
        )
        return
    for name, type_ in _COLUMNS:
        add_column(tasks_table, name, True, type_)


def downgrade() -> None:
    """Drop the columns."""
    tasks_table = context.config.get_main_option('tasks_table', 'tasks')
    if table_exists(tasks_table):
        for name, _ in _COLUMNS:
            drop_column(tasks_table, name)
