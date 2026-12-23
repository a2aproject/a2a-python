"""widen tasks.context_id

Revision ID: a3d9c5e17b42
Revises: b5e3d1c8a2f7
Create Date: 2026-12-23 20:00:00.000000

"""

import logging

from collections.abc import Sequence

import sqlalchemy as sa


try:
    from alembic import context, op
except ImportError as e:
    raise ImportError(
        "A2A migrations require the 'db-cli' extra. Install with: 'pip install a2a-sdk[db-cli]'."
    ) from e

from a2a.migrations.migration_utils import table_exists


# revision identifiers, used by Alembic.
revision: str = 'a3d9c5e17b42'
down_revision: str | Sequence[str] | None = 'b5e3d1c8a2f7'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema: widen tasks.context_id from 36 to 255 characters."""
    # SQLite ignores VARCHAR lengths and cannot alter a column's type.
    if op.get_context().dialect.name == 'sqlite':
        return

    tasks_table = context.config.get_main_option('tasks_table', 'tasks')
    if table_exists(tasks_table):
        op.alter_column(
            tasks_table,
            'context_id',
            existing_type=sa.String(36),
            type_=sa.String(255),
            existing_nullable=False,
        )
    else:
        logging.warning(
            "Table '%s' does not exist. Skipping upgrade for this table.",
            tasks_table,
        )


def downgrade() -> None:
    """Keep the wider column: narrowing fails on, or truncates, longer IDs."""
