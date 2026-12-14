"""Tests for a2a.server.models module."""

from a2a.server.models import (
    create_push_notification_config_model,
    create_task_model,
)
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy.orm.attributes import NO_VALUE


def test_create_task_model():
    """Test dynamic task model creation."""

    # Create a fresh base to avoid table conflicts
    class TestBase(DeclarativeBase):
        pass

    # Create with default table name
    default_task_model = create_task_model('test_tasks_1', TestBase)
    assert default_task_model.__tablename__ == 'test_tasks_1'
    assert default_task_model.__name__ == 'TaskModel_test_tasks_1'

    # Create with custom table name
    custom_task_model = create_task_model('test_tasks_2', TestBase)
    assert custom_task_model.__tablename__ == 'test_tasks_2'
    assert custom_task_model.__name__ == 'TaskModel_test_tasks_2'


def test_custom_task_model_compares_json_values() -> None:
    """Only changes to JSON values should mark a task column dirty."""

    class TestBase(DeclarativeBase):
        pass

    model = create_task_model('custom_tasks', TestBase)
    compare = model.task_metadata.type.compare_values
    original = {'nested': [None, 1, False], 'key': 'value'}
    assert compare(original, {'key': 'value', 'nested': [None, 1.0, False]})
    assert not compare(
        original, {'nested': [None, True, False], 'key': 'value'}
    )
    assert not compare(original, {'nested': [None, 1], 'key': 'value'})
    assert not compare(original, {'nested': [None, 1, False]})
    assert not compare(original, {'nested': [None, 1, False], 'k': 'value'})
    assert not compare(None, NO_VALUE)


def test_create_push_notification_config_model():
    """Test dynamic push notification config model creation."""

    # Create a fresh base to avoid table conflicts
    class TestBase(DeclarativeBase):
        pass

    # Create with default table name
    default_model = create_push_notification_config_model(
        'test_push_configs_1', TestBase
    )
    assert default_model.__tablename__ == 'test_push_configs_1'

    # Create with custom table name
    custom_model = create_push_notification_config_model(
        'test_push_configs_2', TestBase
    )
    assert custom_model.__tablename__ == 'test_push_configs_2'
    assert 'test_push_configs_2' in custom_model.__name__
