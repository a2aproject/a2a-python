"""Refuses requests using features the negotiated agent interface lacks."""

from collections.abc import Mapping, Sequence
from typing import Any

from a2a.client.errors import A2AClientError
from a2a.types.a2a_pb2 import (
    GetTaskRequest,
    ListTasksRequest,
    SendMessageRequest,
    SubscribeToTaskRequest,
    TaskPushNotificationConfig,
    TaskView,
)
from a2a.utils.feature_guard import FeatureGuard, FeatureRule


IF_GENERATION_MATCH = FeatureRule(
    name='configuration.ifGenerationMatch',
    is_used=lambda request: (
        isinstance(request, SendMessageRequest)
        and request.configuration.HasField('if_generation_match')
    ),
    min_version='1.1',
)
ARTIFACT_UPDATES = FeatureRule(
    name='artifactUpdates',
    is_used=lambda request: (
        isinstance(request, SendMessageRequest)
        and bool(request.artifact_updates)
    ),
    min_version='1.1',
)
SEND_PUSH_PROTOCOL_VERSION = FeatureRule(
    name='configuration.taskPushNotificationConfig.protocolVersion',
    is_used=lambda request: (
        isinstance(request, SendMessageRequest)
        and bool(
            request.configuration.task_push_notification_config.protocol_version
        )
    ),
    min_version='1.1',
)
CURRENT_GENERATION = FeatureRule(
    name='currentGeneration',
    is_used=lambda request: (
        isinstance(request, GetTaskRequest)
        and request.HasField('current_generation')
    ),
    min_version='1.1',
)
LAST_SEEN_GENERATION = FeatureRule(
    name='lastSeenGeneration',
    is_used=lambda request: (
        isinstance(request, SubscribeToTaskRequest)
        and request.HasField('last_seen_generation')
    ),
    min_version='1.1',
)
PUSH_PROTOCOL_VERSION = FeatureRule(
    name='protocolVersion',
    is_used=lambda request: (
        isinstance(request, TaskPushNotificationConfig)
        and bool(request.protocol_version)
    ),
    min_version='1.1',
)
SEND_LIVE_MESSAGE = FeatureRule(
    name='SendLiveMessage',
    is_used=lambda _request: True,
    min_version='1.1',
)
SEND_TASK_VIEW = FeatureRule(
    name='configuration.taskView',
    is_used=lambda request: (
        isinstance(request, SendMessageRequest)
        and request.configuration.task_view != TaskView.TASK_VIEW_UNSPECIFIED
    ),
    min_version='1.1',
)
TASK_VIEW = FeatureRule(
    name='view',
    is_used=lambda request: (
        isinstance(request, GetTaskRequest | ListTasksRequest)
        and request.view != TaskView.TASK_VIEW_UNSPECIFIED
    ),
    min_version='1.1',
)

_SEND_MESSAGE_RULES = (
    IF_GENERATION_MATCH,
    ARTIFACT_UPDATES,
    SEND_PUSH_PROTOCOL_VERSION,
    SEND_TASK_VIEW,
)

DEFAULT_RULES: Mapping[str, Sequence[FeatureRule]] = {
    'send_message': _SEND_MESSAGE_RULES,
    'send_message_streaming': _SEND_MESSAGE_RULES,
    'send_live_message': (SEND_LIVE_MESSAGE,),
    'get_task': (CURRENT_GENERATION, TASK_VIEW),
    'list_tasks': (TASK_VIEW,),
    'subscribe': (LAST_SEEN_GENERATION,),
    'create_task_push_notification_config': (PUSH_PROTOCOL_VERSION,),
}


class ClientFeatureGuard(FeatureGuard):
    """Checks outgoing requests against the negotiated protocol version."""

    def __init__(
        self,
        protocol_version: str,
        rules: Mapping[str, Sequence[FeatureRule]] = DEFAULT_RULES,
    ) -> None:
        # `BaseClient` method name -> rules checked before that call.
        super().__init__(protocol_version, rules)

    def check(self, method: str, request: Any) -> None:
        """Raises `A2AClientError` if `request` can't be sent to the interface."""
        rule = self.first_unsupported(method, request)
        if rule is not None:
            raise A2AClientError(
                f'{rule.name} requires A2A {rule.min_version}, '
                f'but the agent interface uses {self._protocol_version}.'
            )
