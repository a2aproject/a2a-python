"""add work queue tables

Revision ID: c4f2a91e7d30
Revises: 7c2f4e91b0d3
Create Date: 2026-11-21 18:00:00.000000

"""

import logging

from collections.abc import Sequence

import sqlalchemy as sa

from sqlalchemy.dialects import mysql


try:
    from alembic import context, op
except ImportError as e:
    raise ImportError(
        "A2A migrations require the 'db-cli' extra. Install with: 'pip install a2a-sdk[db-cli]'."
    ) from e

from a2a.migrations.migration_utils import add_index, drop_index, table_exists


# revision identifiers, used by Alembic.
revision: str = 'c4f2a91e7d30'
down_revision: str | Sequence[str] | None = '7c2f4e91b0d3'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _table_names() -> tuple[str, str, str]:
    """Return the configured replicas, task claims and work items table names."""
    config = context.config
    return (
        config.get_main_option('replicas_table', 'a2a_replicas'),
        config.get_main_option('task_claims_table', 'a2a_task_claims'),
        config.get_main_option('work_items_table', 'a2a_work_items'),
    )


def _id_type() -> sa.types.TypeEngine:
    """BigInteger, except on SQLite, whose AUTOINCREMENT needs INTEGER."""
    return sa.BigInteger().with_variant(sa.Integer(), 'sqlite')


def _binary_type() -> sa.types.TypeEngine:
    """LargeBinary, widened to LONGBLOB on MySQL where BLOB caps at 64 KB."""
    return sa.LargeBinary().with_variant(mysql.LONGBLOB(), 'mysql')


def upgrade() -> None:
    """Upgrade schema: create the tables used by `DatabaseWorkQueue`."""
    offline = context.is_offline_mode()
    replicas_table, claims_table, items_table = _table_names()
    if offline or not table_exists(replicas_table):
        op.create_table(
            replicas_table,
            sa.Column('replica_id', sa.String(255), primary_key=True),
            sa.Column('beat', sa.BigInteger(), nullable=False),
            sa.Column('dead', sa.Boolean(), nullable=False),
        )
    else:
        logging.info(
            "Table '%s' already exists. Skipping creation.", replicas_table
        )

    if offline or not table_exists(claims_table):
        op.create_table(
            claims_table,
            sa.Column('task_id', sa.String(36), primary_key=True),
            sa.Column('replica_id', sa.String(255), nullable=False),
            sa.Column('epoch', sa.BigInteger(), nullable=False),
            sa.Column('context', sa.JSON(), nullable=False),
            sa.Column('turn_running', sa.Boolean(), nullable=False),
        )
    else:
        logging.info(
            "Table '%s' already exists. Skipping creation.", claims_table
        )
    add_index(claims_table, f'ix_{claims_table}_replica_id', ['replica_id'])

    if offline or not table_exists(items_table):
        op.create_table(
            items_table,
            sa.Column('id', _id_type(), primary_key=True, autoincrement=True),
            sa.Column('task_id', sa.String(36), nullable=False),
            sa.Column('state', sa.String(16), nullable=False),
            sa.Column('submitter', sa.String(255), nullable=False),
            sa.Column('kind', sa.String(16), nullable=False),
            sa.Column('streaming', sa.Boolean(), nullable=False),
            sa.Column('request', _binary_type(), nullable=False),
            sa.Column('context', sa.JSON(), nullable=False),
            sa.Column('turn_start', sa.JSON(), nullable=True),
            sa.Column('result', sa.JSON(), nullable=True),
            sqlite_autoincrement=True,
        )
    else:
        logging.info(
            "Table '%s' already exists. Skipping creation.", items_table
        )
    add_index(items_table, f'ix_{items_table}_task_id', ['task_id'])
    add_index(
        items_table, f'ix_{items_table}_state_task_id', ['state', 'task_id']
    )

    # Widen task_events.event_data to LONGBLOB on MySQL (default BLOB caps at
    # 64 KB, which truncates large TaskMessageUpdateEvent / artifact events).
    # Use op.get_context().dialect so offline `--sql` mode also emits the ALTER,
    # and honor a configured custom `task_events_table` name like 7c2f4e91b0d3.
    events_table = context.config.get_main_option(
        'task_events_table', 'task_events'
    )
    if op.get_context().dialect.name == 'mysql' and (
        offline or table_exists(events_table)
    ):
        op.alter_column(
            events_table,
            'event_data',
            existing_type=sa.LargeBinary(),
            type_=mysql.LONGBLOB(),
            existing_nullable=False,
        )


def downgrade() -> None:
    """Downgrade schema: drop the work queue tables.

    Note: ``task_events.event_data`` is intentionally not narrowed back from
    ``LONGBLOB`` to ``BLOB`` on MySQL, as narrowing would truncate rows larger
    than 64 KB.
    """
    offline = context.is_offline_mode()
    replicas_table, claims_table, items_table = _table_names()
    if offline or table_exists(items_table):
        drop_index(items_table, f'ix_{items_table}_state_task_id')
        drop_index(items_table, f'ix_{items_table}_task_id')
        op.drop_table(items_table)
    if offline or table_exists(claims_table):
        drop_index(claims_table, f'ix_{claims_table}_replica_id')
    for table in (claims_table, replicas_table):
        if offline or table_exists(table):
            op.drop_table(table)
        else:
            logging.info("Table '%s' does not exist. Skipping drop.", table)
