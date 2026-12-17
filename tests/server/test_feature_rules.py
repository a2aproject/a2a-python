"""Tests for the server's protocol-version feature rules."""

from collections.abc import Callable

import pytest

from a2a.server._feature_rules import (
    MESSAGE_UPDATE,
    OPEN_STREAM,
    SERVER_RULES,
    server_feature_guard,
)
from a2a.server.context import ServerCallContext
from a2a.types.a2a_pb2 import (
    Message,
    Task,
    TaskArtifactUpdateEvent,
    TaskMessageUpdateEvent,
    TaskStatusUpdateEvent,
)
from a2a.utils.constants import PROTOCOL_VERSION_0_3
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


def _assigned_1_1() -> ServerCallContext:
    context = ServerCallContext()
    context.protocol_version = '1.1'
    return context


@pytest.mark.parametrize(
    ('make_context', 'allowed'),
    [
        pytest.param(lambda: None, False, id='none'),
        pytest.param(ServerCallContext, False, id='undeclared'),
        pytest.param(
            lambda: ServerCallContext(protocol_version='0.3'),
            False,
            id='declared-0.3',
        ),
        pytest.param(
            lambda: ServerCallContext(protocol_version='1.0'),
            False,
            id='declared-1.0',
        ),
        pytest.param(
            lambda: ServerCallContext(protocol_version='1.1'),
            True,
            id='declared-1.1',
        ),
        pytest.param(
            lambda: ServerCallContext(protocol_version='1.2'),
            True,
            id='declared-1.2',
        ),
        pytest.param(_assigned_1_1, True, id='assigned-1.1'),
        pytest.param(
            lambda: _assigned_1_1().model_copy(), True, id='copied-1.1'
        ),
        pytest.param(
            lambda: ServerCallContext().model_copy(),
            False,
            id='copied-undeclared',
        ),
    ],
)
def test_server_feature_guard_uses_the_declared_version(
    make_context: Callable[[], ServerCallContext | None], allowed: bool
) -> None:
    """Test that only a declared 1.1+ version gets message updates and open streams."""
    guard = server_feature_guard(make_context())
    update = TaskMessageUpdateEvent(
        task_id='t', message=Message(message_id='m')
    )

    assert guard.allows(MESSAGE_UPDATE, update) is allowed
    assert guard.allows(OPEN_STREAM, None) is allowed
    for event in (
        Task(id='t'),
        TaskStatusUpdateEvent(task_id='t'),
        TaskArtifactUpdateEvent(task_id='t'),
        Message(message_id='m'),
    ):
        assert guard.allows(MESSAGE_UPDATE, event)


def test_server_feature_guard_uses_oldest_version_without_context() -> None:
    """Test that None falls back to 0.3 while an undeclared context uses 1.0."""
    assert (
        server_feature_guard(None)._protocol_version == PROTOCOL_VERSION_0_3  # noqa: SLF001
    )
    assert (
        server_feature_guard(ServerCallContext())._protocol_version == '1.0'  # noqa: SLF001
    )
