import argparse
import logging
import os

from importlib.resources import files


try:
    from alembic import command
    from alembic.config import Config

except ImportError as e:
    raise ImportError(
        "CLI requires Alembic. Install with: 'pip install a2a-sdk[db-cli]'."
    ) from e


def _add_shared_args(
    parser: argparse.ArgumentParser, is_sub: bool = False
) -> None:
    """Add common arguments to the given parser."""
    prefix = 'sub_' if is_sub else ''
    parser.add_argument(
        '--database-url',
        dest=f'{prefix}database_url',
        help='Database URL to use for the migrations. If not set, the DATABASE_URL environment variable will be used.',
    )
    parser.add_argument(
        '--tasks-table',
        dest=f'{prefix}tasks_table',
        help='Custom tasks table to update. If not set, the default is "tasks".',
    )
    parser.add_argument(
        '--push-notification-configs-table',
        dest=f'{prefix}push_notification_configs_table',
        help='Custom push notification configs table to update. If not set, the default is "push_notification_configs".',
    )
    parser.add_argument(
        '-v',
        '--verbose',
        dest=f'{prefix}verbose',
        help='Enable verbose output (sets sqlalchemy.engine logging to INFO)',
        action='store_true',
    )
    parser.add_argument(
        '--sql',
        dest=f'{prefix}sql',
        help='Run migrations in sql mode (generate SQL instead of executing)',
        action='store_true',
    )
    parser.add_argument(
        '--task-events-table',
        dest=f'{prefix}task_events_table',
        help='Custom task events table to update. If not set, the default is "task_events".',
    )
    parser.add_argument(
        '--task-versions-table',
        dest=f'{prefix}task_versions_table',
        help='Custom task versions table to use. If not set, the default is "task_versions".',
    )
    parser.add_argument(
        '--replicas-table',
        dest=f'{prefix}replicas_table',
        help='Custom DatabaseWorkQueue replicas table to update. If not set, the default is "a2a_replicas".',
    )
    parser.add_argument(
        '--task-claims-table',
        dest=f'{prefix}task_claims_table',
        help='Custom DatabaseWorkQueue task claims table to update. If not set, the default is "a2a_task_claims".',
    )
    parser.add_argument(
        '--work-items-table',
        dest=f'{prefix}work_items_table',
        help='Custom DatabaseWorkQueue work items table to update. If not set, the default is "a2a_work_items".',
    )


def create_parser() -> argparse.ArgumentParser:
    """Create the argument parser for the migration tool."""
    parser = argparse.ArgumentParser(description='A2A Database Migration Tool')

    # Global options
    parser.add_argument(
        '--add_columns_owner_last_updated-default-owner',
        dest='owner',
        help="Value for the 'owner' column (used in specific migrations). If not set defaults to 'legacy_v03_no_user_info'",
    )
    _add_shared_args(parser)

    subparsers = parser.add_subparsers(dest='cmd', help='Migration command')

    # Upgrade command
    up_parser = subparsers.add_parser(
        'upgrade', help='Upgrade to a later version'
    )
    up_parser.add_argument(
        'revision',
        nargs='?',
        default='head',
        help='Revision target (default: head)',
    )
    up_parser.add_argument(
        '--add_columns_owner_last_updated-default-owner',
        dest='sub_owner',
        help="Value for the 'owner' column (used in specific migrations). If not set defaults to 'legacy_v03_no_user_info'",
    )
    _add_shared_args(up_parser, is_sub=True)

    # Downgrade command
    down_parser = subparsers.add_parser(
        'downgrade', help='Revert to a previous version'
    )
    down_parser.add_argument(
        'revision',
        nargs='?',
        default='base',
        help='Revision target (e.g., -1, base or a specific ID)',
    )
    _add_shared_args(down_parser, is_sub=True)

    # Current command
    current_parser = subparsers.add_parser(
        'current', help='Display the current revision for a database'
    )
    _add_shared_args(current_parser, is_sub=True)

    return parser


def run_migrations() -> None:
    """CLI tool to manage database migrations."""
    # Configure logging to show INFO messages
    logging.basicConfig(level=logging.INFO, format='%(levelname)s  %(message)s')

    parser = create_parser()
    args = parser.parse_args()

    # Default to upgrade head if no command is provided
    if not args.cmd:
        args.cmd = 'upgrade'
        args.revision = 'head'

    # Locate the bundled alembic.ini
    ini_path = files('a2a').joinpath('alembic.ini')
    cfg = Config(str(ini_path))

    # Dynamically set the script location
    migrations_path = files('a2a').joinpath('migrations')
    cfg.set_main_option('script_location', str(migrations_path))

    # Consolidate owner, db_url, tables, verbose and sql values
    owner = args.owner or getattr(args, 'sub_owner', None)
    db_url = args.database_url or getattr(args, 'sub_database_url', None)
    task_table = args.tasks_table or getattr(args, 'sub_tasks_table', None)
    push_notification_configs_table = (
        args.push_notification_configs_table
        or getattr(args, 'sub_push_notification_configs_table', None)
    )

    extra_tables = {
        option: getattr(args, option) or getattr(args, f'sub_{option}', None)
        for option in (
            'task_events_table',
            'task_versions_table',
            'replicas_table',
            'task_claims_table',
            'work_items_table',
        )
    }

    verbose = args.verbose or getattr(args, 'sub_verbose', False)
    sql = args.sql or getattr(args, 'sub_sql', False)

    # Pass custom arguments to the migration context. Alembic options go through
    # ConfigParser interpolation, so a literal '%' has to be written as '%%'.
    if owner:
        cfg.set_main_option(
            'add_columns_owner_last_updated_default_owner',
            owner.replace('%', '%%'),
        )
    if db_url:
        os.environ['DATABASE_URL'] = db_url
    if task_table:
        cfg.set_main_option('tasks_table', task_table.replace('%', '%%'))
    if push_notification_configs_table:
        cfg.set_main_option(
            'push_notification_configs_table',
            push_notification_configs_table.replace('%', '%%'),
        )
    for option, table_name in extra_tables.items():
        if table_name:
            cfg.set_main_option(option, table_name.replace('%', '%%'))
    if verbose:
        cfg.set_main_option('verbose', 'true')

    # Execute the requested command
    if args.cmd == 'upgrade':
        logging.info('Upgrading database to %s', args.revision)
        command.upgrade(cfg, args.revision, sql=sql)
    elif args.cmd == 'downgrade':
        logging.info('Downgrading database to %s', args.revision)
        command.downgrade(cfg, args.revision, sql=sql)
    elif args.cmd == 'current':
        command.current(cfg, verbose=verbose)

    logging.info('Done.')
