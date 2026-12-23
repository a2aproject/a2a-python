"""Tests for a2a.server.models module."""

from collections.abc import Callable

import pytest

from a2a.server.models import (
    Base,
    PushNotificationConfigModel,
    TaskEventModel,
    TaskModel,
    TaskVersionModel,
    create_push_notification_config_model,
    create_task_event_model,
    create_task_model,
    create_task_version_model,
)
from sqlalchemy.orm import DeclarativeBase


@pytest.mark.parametrize(
    ('factory', 'default_model'),
    [
        (create_task_model, TaskModel),
        (create_push_notification_config_model, PushNotificationConfigModel),
        (create_task_event_model, TaskEventModel),
        (create_task_version_model, TaskVersionModel),
    ],
)
def test_factory_reuses_its_mapping(
    factory: Callable[..., type], default_model: type
) -> None:
    class FirstBase(DeclarativeBase):
        pass

    class SecondBase(DeclarativeBase):
        pass

    assert factory() is default_model
    assert factory(default_model.__tablename__, Base) is default_model

    first = factory('custom_table', FirstBase)
    assert factory(table_name='custom_table', base=FirstBase) is first
    second = factory('custom_table', SecondBase)
    assert second is not first
    assert first.__table__.metadata is FirstBase.metadata
    assert second.__table__.metadata is SecondBase.metadata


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
