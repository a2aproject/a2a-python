"""Add A2A 1.1 schema.

Add ``generation`` columns to ``tasks`` and ``task_events`` with backfill,
create the ``DatabaseWorkQueue`` tables (``a2a_replicas``, ``a2a_task_claims``,
``a2a_work_items``) and their indexes, widen ``task_events.event_data`` to
``LONGBLOB`` on MySQL, and add ``timeline``, ``created_at`` and ``updated_at``
columns to ``tasks``.

Revision ID: 4e8b1f6a2c9d
Revises: b5e3d1c8a2f7
Create Date: 2026-12-08 12:00:00.000000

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

from a2a.migrations.migration_utils import (
    add_column,
    add_index,
    drop_column,
    drop_index,
    table_exists,
)


# revision identifiers, used by Alembic.
revision: str = '4e8b1f6a2c9d'
down_revision: str | Sequence[str] | None = 'b5e3d1c8a2f7'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


_TIMELINE_COLUMNS: tuple[tuple[str, sa.types.TypeEngine], ...] = (
    ('timeline', sa.JSON()),
    ('created_at', sa.DateTime()),
    ('updated_at', sa.DateTime()),
)


def _table_names() -> tuple[str, str, str, str, str, str]:
    """Return configured table names for the A2A 1.1 schema."""
    config = context.config
    return (
        config.get_main_option('tasks_table', 'tasks'),
        config.get_main_option('task_events_table', 'task_events'),
        config.get_main_option('task_versions_table', 'task_versions'),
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


def _upgrade_generation(
    tasks_table: str, events_table: str, versions_table: str
) -> None:
    """Add `generation` columns and backfill them.

    Every write so far bumped the task version and logged at most one event,
    so the version is the best available stand-in for the generation.
    """
    if table_exists(tasks_table):
        add_column(tasks_table, 'generation', True, sa.BigInteger())
        tasks = sa.table(
            tasks_table,
            sa.column('id', sa.String),
            sa.column('owner', sa.String),
            sa.column('generation', sa.BigInteger),
        )
        backfill: sa.ColumnElement = sa.literal(1)
        if table_exists(versions_table):
            versions = sa.table(
                versions_table,
                sa.column('task_id', sa.String),
                sa.column('owner', sa.String),
                sa.column('version', sa.BigInteger),
            )
            backfill = sa.func.coalesce(
                sa.select(versions.c.version)
                .where(
                    versions.c.task_id == tasks.c.id,
                    sa.or_(
                        versions.c.owner == tasks.c.owner,
                        sa.and_(
                            versions.c.owner.is_(None),
                            tasks.c.owner.is_(None),
                        ),
                    ),
                )
                .scalar_subquery(),
                1,
            )
        op.execute(
            tasks.update()
            .where(tasks.c.generation.is_(None))
            .values(generation=backfill)
        )
    else:
        logging.warning(
            "Table '%s' does not exist. Skipping upgrade for this table.",
            tasks_table,
        )

    if table_exists(events_table):
        add_column(events_table, 'generation', True, sa.BigInteger())
        events = sa.table(
            events_table,
            sa.column('task_version', sa.BigInteger),
            sa.column('generation', sa.BigInteger),
        )
        op.execute(
            events.update()
            .where(events.c.generation.is_(None))
            .values(generation=events.c.task_version)
        )
    else:
        logging.info(
            "Table '%s' does not exist. Skipping upgrade for this table.",
            events_table,
        )


def _upgrade_work_queue(
    replicas_table: str,
    claims_table: str,
    items_table: str,
    events_table: str,
) -> None:
    """Create the tables used by `DatabaseWorkQueue` and widen MySQL events."""
    offline = context.is_offline_mode()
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
    # and honor a configured custom `task_events_table` name.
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


def _upgrade_timeline(tasks_table: str) -> None:
    """Add timeline and timestamp columns. Tasks written before 1.1 keep them empty."""
    if not table_exists(tasks_table):
        logging.warning(
            "Table '%s' does not exist. Skipping upgrade for this table.",
            tasks_table,
        )
        return
    for name, type_ in _TIMELINE_COLUMNS:
        add_column(tasks_table, name, True, type_)


def _downgrade_timeline(tasks_table: str) -> None:
    """Drop the timeline and timestamp columns."""
    if table_exists(tasks_table):
        for name, _ in _TIMELINE_COLUMNS:
            drop_column(tasks_table, name)


def _downgrade_work_queue(
    replicas_table: str, claims_table: str, items_table: str
) -> None:
    """Drop the work queue tables and indexes."""
    offline = context.is_offline_mode()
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


def _downgrade_generation(tasks_table: str, events_table: str) -> None:
    """Drop the `generation` columns."""
    for table in (events_table, tasks_table):
        if table_exists(table):
            drop_column(table, 'generation')


def upgrade() -> None:
    """Apply the A2A 1.1 schema additions."""
    (
        tasks_table,
        events_table,
        versions_table,
        replicas_table,
        claims_table,
        items_table,
    ) = _table_names()
    _upgrade_generation(tasks_table, events_table, versions_table)
    _upgrade_work_queue(replicas_table, claims_table, items_table, events_table)
    _upgrade_timeline(tasks_table)


def downgrade() -> None:
    """Revert the A2A 1.1 schema additions.

    Note: ``task_events.event_data`` is intentionally not narrowed back from
    ``LONGBLOB`` to ``BLOB`` on MySQL, as narrowing would truncate rows larger
    than 64 KB.
    """
    (
        tasks_table,
        events_table,
        _,
        replicas_table,
        claims_table,
        items_table,
    ) = _table_names()
    _downgrade_timeline(tasks_table)
    _downgrade_work_queue(replicas_table, claims_table, items_table)
    _downgrade_generation(tasks_table, events_table)
