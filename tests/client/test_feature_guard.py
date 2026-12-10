"""Tests for the client feature guard."""

from unittest.mock import MagicMock

import pytest

from a2a.client._feature_guard import (
    ARTIFACT_UPDATES,
    CURRENT_GENERATION,
    IF_GENERATION_MATCH,
    LAST_SEEN_GENERATION,
    PUSH_PROTOCOL_VERSION,
    SEND_LIVE_MESSAGE,
    SEND_PUSH_PROTOCOL_VERSION,
    FeatureGuard,
    FeatureRule,
)
from a2a.client.errors import A2AClientError
from a2a.types.a2a_pb2 import (
    GetTaskRequest,
    ListTasksRequest,
    SendMessageConfiguration,
    SendMessageRequest,
    SubscribeToTaskRequest,
    TaskArtifactUpdateEvent,
    TaskPushNotificationConfig,
)


def _with_if_generation_match() -> SendMessageRequest:
    return SendMessageRequest(
        configuration=SendMessageConfiguration(if_generation_match=3)
    )


def _with_artifact_updates() -> SendMessageRequest:
    return SendMessageRequest(
        artifact_updates=[TaskArtifactUpdateEvent(task_id='t')]
    )


def _with_send_push_protocol_version() -> SendMessageRequest:
    return SendMessageRequest(
        configuration=SendMessageConfiguration(
            task_push_notification_config=TaskPushNotificationConfig(
                url='https://example.com/hook', protocol_version='1.1'
            )
        )
    )


def _with_current_generation() -> GetTaskRequest:
    return GetTaskRequest(id='t', current_generation=3)


def _with_last_seen_generation() -> SubscribeToTaskRequest:
    return SubscribeToTaskRequest(id='t', last_seen_generation=3)


def _with_push_protocol_version() -> TaskPushNotificationConfig:
    return TaskPushNotificationConfig(
        url='https://example.com/hook', protocol_version='1.1'
    )


@pytest.mark.parametrize(
    ('rule', 'make_request', 'make_plain_request'),
    [
        (IF_GENERATION_MATCH, _with_if_generation_match, SendMessageRequest),
        (ARTIFACT_UPDATES, _with_artifact_updates, SendMessageRequest),
        (
            SEND_PUSH_PROTOCOL_VERSION,
            _with_send_push_protocol_version,
            SendMessageRequest,
        ),
        (
            CURRENT_GENERATION,
            _with_current_generation,
            lambda: GetTaskRequest(id='t'),
        ),
        (
            LAST_SEEN_GENERATION,
            _with_last_seen_generation,
            lambda: SubscribeToTaskRequest(id='t'),
        ),
        (
            PUSH_PROTOCOL_VERSION,
            _with_push_protocol_version,
            lambda: TaskPushNotificationConfig(url='https://example.com/hook'),
        ),
    ],
    ids=[
        'if_generation_match',
        'artifact_updates',
        'send_push_protocol_version',
        'current_generation',
        'last_seen_generation',
        'push_protocol_version',
    ],
)
@pytest.mark.parametrize(
    ('version', 'should_raise'),
    [('0.3', True), ('1.0', True), ('1.1', False), ('1.2', False)],
)
@pytest.mark.parametrize('field_used', [True, False])
def test_feature_rule_check(  # noqa: PLR0913
    rule: FeatureRule,
    make_request,
    make_plain_request,
    version: str,
    should_raise: bool,
    field_used: bool,
) -> None:
    """Verify rules raise only for versions below 1.1 when the field is used."""
    request = make_request() if field_used else make_plain_request()

    if field_used and should_raise:
        with pytest.raises(
            A2AClientError, match=f'requires A2A 1.1.*{version}'
        ):
            rule.check(request, version)
    else:
        rule.check(request, version)


def test_if_generation_match_zero_counts_as_set() -> None:
    """Verify an explicit zero generation is treated as used."""
    request = SendMessageRequest(
        configuration=SendMessageConfiguration(if_generation_match=0)
    )

    with pytest.raises(A2AClientError, match='requires A2A 1.1'):
        IF_GENERATION_MATCH.check(request, '1.0')


def test_current_generation_zero_counts_as_set() -> None:
    """Verify an explicit zero generation is treated as used."""
    with pytest.raises(A2AClientError, match='requires A2A 1.1'):
        CURRENT_GENERATION.check(
            GetTaskRequest(id='t', current_generation=0), '1.0'
        )


def test_last_seen_generation_zero_counts_as_set() -> None:
    """Verify an explicit zero generation is treated as used."""
    with pytest.raises(A2AClientError, match='requires A2A 1.1'):
        LAST_SEEN_GENERATION.check(
            SubscribeToTaskRequest(id='t', last_seen_generation=0), '1.0'
        )


@pytest.mark.parametrize(
    'rule',
    [
        IF_GENERATION_MATCH,
        ARTIFACT_UPDATES,
        SEND_PUSH_PROTOCOL_VERSION,
        CURRENT_GENERATION,
        LAST_SEEN_GENERATION,
        PUSH_PROTOCOL_VERSION,
    ],
)
def test_feature_rule_ignores_other_request_types(rule: FeatureRule) -> None:
    """Verify a rule never triggers for a request type it doesn't check."""
    rule.check(ListTasksRequest(), '1.0')


@pytest.mark.parametrize(
    ('method', 'make_request'),
    [
        ('send_message', _with_if_generation_match),
        ('send_message_streaming', _with_if_generation_match),
        ('send_message', _with_send_push_protocol_version),
        ('send_live_message', SendMessageRequest),
        ('send_live_message', lambda: SubscribeToTaskRequest(id='t')),
        ('get_task', _with_current_generation),
        ('subscribe', _with_last_seen_generation),
        ('create_task_push_notification_config', _with_push_protocol_version),
    ],
)
def test_feature_guard_enforces_default_rules(
    method: str, make_request
) -> None:
    """Verify every guarded method rejects its 1.1-only field by default."""
    with pytest.raises(A2AClientError, match='requires A2A 1.1'):
        FeatureGuard('1.0').check(method, make_request())


@pytest.mark.parametrize(
    ('version', 'should_raise'),
    [('0.3', True), ('1.0', True), ('1.1', False), ('1.2', False)],
)
def test_send_live_message_rule_requires_1_1(
    version: str, should_raise: bool
) -> None:
    """Verify SendLiveMessage is rejected below A2A 1.1 and allowed on 1.1+."""
    if should_raise:
        with pytest.raises(
            A2AClientError, match=f'SendLiveMessage requires A2A 1.1.*{version}'
        ):
            SEND_LIVE_MESSAGE.check(SendMessageRequest(), version)
    else:
        SEND_LIVE_MESSAGE.check(SendMessageRequest(), version)


def test_feature_guard_unknown_method_is_noop() -> None:
    """Verify methods without rules are not checked."""
    FeatureGuard('1.0').check('list_tasks', _with_if_generation_match())


def test_feature_guard_custom_rules_replace_defaults() -> None:
    """Verify passing rules= drops the default rules."""
    guard = FeatureGuard('1.0', rules={'send_message': []})

    guard.check('send_message', _with_if_generation_match())


def test_feature_guard_first_failing_rule_raises() -> None:
    """Verify checking stops at the first failing rule."""
    first = FeatureRule(name='first', is_used=lambda _: True, min_version='1.1')
    second_is_used = MagicMock(return_value=True)
    second = FeatureRule(
        name='second', is_used=second_is_used, min_version='1.1'
    )
    guard = FeatureGuard('1.0', rules={'send_message': [first, second]})

    with pytest.raises(A2AClientError, match='first requires A2A 1.1'):
        guard.check('send_message', SendMessageRequest())

    second_is_used.assert_not_called()
