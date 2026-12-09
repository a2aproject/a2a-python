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

_REPLICAS = 'a2a_replicas'
_CLAIMS = 'a2a_task_claims'
_ITEMS = 'a2a_work_items'


def _id_type() -> sa.types.TypeEngine:
    """BigInteger, except on SQLite, whose AUTOINCREMENT needs INTEGER."""
    return sa.BigInteger().with_variant(sa.Integer(), 'sqlite')


def _binary_type() -> sa.types.TypeEngine:
    """LargeBinary, widened to LONGBLOB on MySQL where BLOB caps at 64 KB."""
    return sa.LargeBinary().with_variant(mysql.LONGBLOB(), 'mysql')


def upgrade() -> None:
    """Upgrade schema: create the tables used by `DatabaseWorkQueue`."""
    offline = context.is_offline_mode()
    if offline or not table_exists(_REPLICAS):
        op.create_table(
            _REPLICAS,
            sa.Column('replica_id', sa.String(255), primary_key=True),
            sa.Column('beat', sa.BigInteger(), nullable=False),
            sa.Column('dead', sa.Boolean(), nullable=False),
        )
    else:
        logging.info("Table '%s' already exists. Skipping creation.", _REPLICAS)

    if offline or not table_exists(_CLAIMS):
        op.create_table(
            _CLAIMS,
            sa.Column('task_id', sa.String(36), primary_key=True),
            sa.Column('replica_id', sa.String(255), nullable=False),
            sa.Column('epoch', sa.BigInteger(), nullable=False),
            sa.Column('context', sa.JSON(), nullable=False),
            sa.Column('turn_running', sa.Boolean(), nullable=False),
        )
    else:
        logging.info("Table '%s' already exists. Skipping creation.", _CLAIMS)
    add_index(_CLAIMS, f'ix_{_CLAIMS}_replica_id', ['replica_id'])

    if offline or not table_exists(_ITEMS):
        op.create_table(
            _ITEMS,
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
        logging.info("Table '%s' already exists. Skipping creation.", _ITEMS)
    add_index(_ITEMS, f'ix_{_ITEMS}_task_id', ['task_id'])
    add_index(_ITEMS, f'ix_{_ITEMS}_state_task_id', ['state', 'task_id'])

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
    if offline or table_exists(_ITEMS):
        drop_index(_ITEMS, f'ix_{_ITEMS}_state_task_id')
        drop_index(_ITEMS, f'ix_{_ITEMS}_task_id')
        op.drop_table(_ITEMS)
    if offline or table_exists(_CLAIMS):
        drop_index(_CLAIMS, f'ix_{_CLAIMS}_replica_id')
    for table in (_CLAIMS, _REPLICAS):
        if offline or table_exists(table):
            op.drop_table(table)
        else:
            logging.info("Table '%s' does not exist. Skipping drop.", table)
