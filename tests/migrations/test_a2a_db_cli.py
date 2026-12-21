import os

from unittest.mock import patch

import pytest

from a2a.a2a_db_cli import run_migrations


@pytest.fixture
def mock_alembic_command():
    with (
        patch('alembic.command.upgrade') as mock_upgrade,
        patch('alembic.command.downgrade') as mock_downgrade,
    ):
        yield mock_upgrade, mock_downgrade


@pytest.fixture
def mock_alembic_config():
    with patch('a2a.a2a_db_cli.Config') as mock_config:
        yield mock_config


def test_cli_upgrade_offline(mock_alembic_command, mock_alembic_config):
    mock_upgrade, _ = mock_alembic_command
    custom_owner = 'test-owner'
    tasks_table = 'my_tasks'
    push_table = 'my_push'

    # Simulate: a2a-db upgrade head --sql --add_columns_owner_last_updated-default-ownertest-owner --tasks-table my_tasks --push-notification-configs-table my_push -v
    test_args = [
        'a2a-db',
        'upgrade',
        'head',
        '--sql',
        '--add_columns_owner_last_updated-default-owner',
        custom_owner,
        '--tasks-table',
        tasks_table,
        '--push-notification-configs-table',
        push_table,
        '-v',
    ]
    with patch('sys.argv', test_args):
        with patch.dict(os.environ, {'DATABASE_URL': 'sqlite:///test.db'}):
            run_migrations()

    # Verify upgrade parameters
    args, kwargs = mock_upgrade.call_args
    assert kwargs['sql'] is True
    assert args[1] == 'head'

    # Verify options were set in config instance
    # Note: Using assert_any_call because multiple options are set
    mock_alembic_config.return_value.set_main_option.assert_any_call(
        'add_columns_owner_last_updated_default_owner', custom_owner
    )
    mock_alembic_config.return_value.set_main_option.assert_any_call(
        'tasks_table', tasks_table
    )
    mock_alembic_config.return_value.set_main_option.assert_any_call(
        'push_notification_configs_table', push_table
    )
    mock_alembic_config.return_value.set_main_option.assert_any_call(
        'verbose', 'true'
    )


def test_cli_downgrade_offline(mock_alembic_command, mock_alembic_config):
    _, mock_downgrade = mock_alembic_command
    tasks_table = 'old_tasks'

    # Simulate: a2a-db downgrade base --sql --tasks-table old_tasks
    test_args = [
        'a2a-db',
        'downgrade',
        'base',
        '--sql',
        '--tasks-table',
        tasks_table,
    ]
    with patch('sys.argv', test_args):
        with patch.dict(os.environ, {'DATABASE_URL': 'sqlite:///test.db'}):
            run_migrations()

    args, kwargs = mock_downgrade.call_args
    assert kwargs['sql'] is True
    assert args[1] == 'base'

    # Verify tables option
    mock_alembic_config.return_value.set_main_option.assert_any_call(
        'tasks_table', tasks_table
    )


def test_cli_default_upgrade(mock_alembic_command, mock_alembic_config):
    mock_upgrade, _ = mock_alembic_command

    # Simulate: a2a-db (no args)
    test_args = ['a2a-db']
    with patch('sys.argv', test_args):
        with patch.dict(os.environ, {'DATABASE_URL': 'sqlite:///test.db'}):
            run_migrations()

    # Should default to upgrade head
    mock_upgrade.assert_called_once()
    args, kwargs = mock_upgrade.call_args
    assert args[1] == 'head'
    assert kwargs['sql'] is False


def test_cli_database_url_flag(mock_alembic_command, mock_alembic_config):
    mock_upgrade, _ = mock_alembic_command
    custom_db = 'sqlite:///custom_cli.db'

    # Simulate: a2a-db --database-url sqlite:///custom_cli.db
    test_args = ['a2a-db', '--database-url', custom_db]
    with patch('sys.argv', test_args):
        with patch.dict(os.environ, {}, clear=True):
            run_migrations()
            # Verify the CLI tool set the environment variable
            assert os.environ['DATABASE_URL'] == custom_db

    mock_upgrade.assert_called()


def test_cli_owner_with_downgrade_error(
    mock_alembic_command, mock_alembic_config
):
    # This should trigger parser.error(). Flag --add_columns_owner_last_updated-default-owner is not allowed with downgrade
    test_args = [
        'a2a-db',
        'downgrade',
        'base',
        '--add_columns_owner_last_updated-default-owner',
        'some-owner',
    ]

    with patch('sys.argv', test_args):
        with patch.dict(os.environ, {'DATABASE_URL': 'sqlite:///test.db'}):
            # argparse calls sys.exit on error
            with pytest.raises(SystemExit):
                run_migrations()


_NEW_TABLE_OPTIONS = {
    'task_events_table': ('--task-events-table', 'my_events'),
    'task_versions_table': ('--task-versions-table', 'my_versions'),
    'replicas_table': ('--replicas-table', 'my_replicas'),
    'task_claims_table': ('--task-claims-table', 'my_claims'),
    'work_items_table': ('--work-items-table', 'my_items'),
}


@pytest.mark.parametrize('position', ['global', 'upgrade', 'downgrade'])
def test_cli_cluster_table_flags(
    mock_alembic_command, mock_alembic_config, position
):
    flags = [
        part
        for flag, value in _NEW_TABLE_OPTIONS.values()
        for part in (flag, value)
    ]
    if position == 'global':
        test_args = ['a2a-db', *flags, 'upgrade', 'head']
    else:
        test_args = ['a2a-db', position, 'head', *flags]
    with patch('sys.argv', test_args):
        with patch.dict(os.environ, {'DATABASE_URL': 'sqlite:///test.db'}):
            run_migrations()

    set_main_option = mock_alembic_config.return_value.set_main_option
    for option, (_, value) in _NEW_TABLE_OPTIONS.items():
        set_main_option.assert_any_call(option, value)


def test_cli_cluster_table_flags_are_optional(
    mock_alembic_command, mock_alembic_config
):
    test_args = ['a2a-db', 'upgrade', 'head', '--tasks-table', 'my_tasks']
    with patch('sys.argv', test_args):
        with patch.dict(os.environ, {'DATABASE_URL': 'sqlite:///test.db'}):
            run_migrations()

    set_options = {
        call.args[0]
        for call in mock_alembic_config.return_value.set_main_option.mock_calls
    }
    assert 'tasks_table' in set_options
    assert not set_options & set(_NEW_TABLE_OPTIONS)


def test_cli_upgrade_with_percent_in_table_and_owner(mock_alembic_command):
    mock_upgrade, _ = mock_alembic_command
    test_args = [
        'a2a-db',
        'upgrade',
        'head',
        '--tasks-table',
        'tasks%v2',
        '--push-notification-configs-table',
        'push%v2',
        '--add_columns_owner_last_updated-default-owner',
        'a%b',
    ]
    with patch('sys.argv', test_args):
        with patch.dict(os.environ, {'DATABASE_URL': 'sqlite:///test.db'}):
            run_migrations()

    # A real Config: an unescaped '%' fails in set_main_option with
    # "invalid interpolation syntax", and reading back undoes the escaping.
    cfg = mock_upgrade.call_args.args[0]
    assert cfg.get_main_option('tasks_table') == 'tasks%v2'
    assert cfg.get_main_option('push_notification_configs_table') == 'push%v2'
    assert (
        cfg.get_main_option('add_columns_owner_last_updated_default_owner')
        == 'a%b'
    )


def test_cli_upgrade_with_percent_in_cluster_tables(mock_alembic_command):
    mock_upgrade, _ = mock_alembic_command
    expected = {
        option: f'{value}%v2'
        for option, (_, value) in _NEW_TABLE_OPTIONS.items()
    }
    flags = [
        part
        for option, (flag, _) in _NEW_TABLE_OPTIONS.items()
        for part in (flag, expected[option])
    ]
    test_args = ['a2a-db', 'upgrade', 'head', *flags]
    with patch('sys.argv', test_args):
        with patch.dict(os.environ, {'DATABASE_URL': 'sqlite:///test.db'}):
            run_migrations()

    cfg = mock_upgrade.call_args.args[0]
    for option, value in expected.items():
        assert cfg.get_main_option(option) == value
