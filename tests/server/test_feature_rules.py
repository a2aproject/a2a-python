"""Tests for the server's protocol-version feature rules."""

import pytest

from a2a.server._feature_rules import MESSAGE_UPDATE, SERVER_RULES
from a2a.types.a2a_pb2 import (
    Message,
    Task,
    TaskArtifactUpdateEvent,
    TaskMessageUpdateEvent,
    TaskStatusUpdateEvent,
)
from a2a.utils.feature_guard import FeatureGuard


@pytest.mark.parametrize(
    ('version', 'allowed'), [('0.3', False), ('1.0', False), ('1.1', True)]
)
def test_message_update_needs_1_1(version: str, allowed: bool) -> None:
    """Test that TaskMessageUpdateEvent is withheld from clients below 1.1."""
    event = TaskMessageUpdateEvent(task_id='t', message=Message(message_id='m'))

    assert (
        FeatureGuard(version, SERVER_RULES).allows(MESSAGE_UPDATE, event)
        is allowed
    )


@pytest.mark.parametrize('version', ['0.3', '1.0', '1.1'])
@pytest.mark.parametrize(
    'event',
    [
        Task(id='t'),
        TaskStatusUpdateEvent(task_id='t'),
        TaskArtifactUpdateEvent(task_id='t'),
        Message(message_id='m'),
    ],
    ids=['task', 'status', 'artifact', 'message'],
)
def test_other_events_are_not_gated(version: str, event: object) -> None:
    """Test that the message-update rule targets only that event type."""
    assert FeatureGuard(version, SERVER_RULES).allows(MESSAGE_UPDATE, event)
