"""Tests for the client feature guard."""

from unittest.mock import MagicMock

import pytest

from a2a.client._feature_guard import (
    ARTIFACT_UPDATES,
    IF_GENERATION_MATCH,
    FeatureGuard,
    FeatureRule,
)
from a2a.client.errors import A2AClientError
from a2a.types.a2a_pb2 import (
    GetTaskRequest,
    SendMessageConfiguration,
    SendMessageRequest,
    TaskArtifactUpdateEvent,
)


def _with_if_generation_match() -> SendMessageRequest:
    return SendMessageRequest(
        configuration=SendMessageConfiguration(if_generation_match=3)
    )


def _with_artifact_updates() -> SendMessageRequest:
    return SendMessageRequest(
        artifact_updates=[TaskArtifactUpdateEvent(task_id='t')]
    )


@pytest.mark.parametrize(
    ('rule', 'make_request'),
    [
        (IF_GENERATION_MATCH, _with_if_generation_match),
        (ARTIFACT_UPDATES, _with_artifact_updates),
    ],
    ids=['if_generation_match', 'artifact_updates'],
)
@pytest.mark.parametrize(
    ('version', 'should_raise'),
    [('0.3', True), ('1.0', True), ('1.1', False), ('1.2', False)],
)
@pytest.mark.parametrize('field_used', [True, False])
def test_feature_rule_check(
    rule: FeatureRule,
    make_request,
    version: str,
    should_raise: bool,
    field_used: bool,
) -> None:
    """Verify rules raise only for versions below 1.1 when the field is used."""
    request = make_request() if field_used else SendMessageRequest()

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


@pytest.mark.parametrize('rule', [IF_GENERATION_MATCH, ARTIFACT_UPDATES])
def test_feature_rule_ignores_other_request_types(rule: FeatureRule) -> None:
    """Verify non-SendMessage requests never trigger the rules."""
    rule.check(GetTaskRequest(id='t'), '1.0')


@pytest.mark.parametrize('method', ['send_message', 'send_message_streaming'])
def test_feature_guard_enforces_send_methods(method: str) -> None:
    """Verify both send methods are guarded by default."""
    with pytest.raises(A2AClientError, match='requires A2A 1.1'):
        FeatureGuard('1.0').check(method, _with_if_generation_match())


def test_feature_guard_unknown_method_is_noop() -> None:
    """Verify methods without rules are not checked."""
    FeatureGuard('1.0').check('get_task', _with_if_generation_match())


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
