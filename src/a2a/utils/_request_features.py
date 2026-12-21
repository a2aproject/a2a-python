"""A2A request feature rules shared by the client and LegacyRequestHandler.

Each rule describes a request-side A2A protocol feature and the minimum
protocol version that defines it. `ClientFeatureGuard` uses `REQUEST_RULES`
to refuse requests an older agent interface cannot serve, and
`LegacyRequestHandler` uses the same table to warn when an incoming request
relies on an A2A 1.1 feature.
"""

from collections.abc import Mapping, Sequence

from a2a.types.a2a_pb2 import (
    GetTaskRequest,
    ListTasksRequest,
    SendMessageRequest,
    SubscribeToTaskRequest,
    TaskPushNotificationConfig,
    TaskView,
)
from a2a.utils.constants import PROTOCOL_VERSION_1_1
from a2a.utils.feature_guard import FeatureRule


IF_GENERATION_MATCH = FeatureRule(
    name='configuration.ifGenerationMatch',
    is_used=lambda request: (
        isinstance(request, SendMessageRequest)
        and request.configuration.HasField('if_generation_match')
    ),
    min_version=PROTOCOL_VERSION_1_1,
)
ARTIFACT_UPDATES = FeatureRule(
    name='artifactUpdates',
    is_used=lambda request: (
        isinstance(request, SendMessageRequest)
        and bool(request.artifact_updates)
    ),
    min_version=PROTOCOL_VERSION_1_1,
)
SEND_PUSH_PROTOCOL_VERSION = FeatureRule(
    name='configuration.taskPushNotificationConfig.protocolVersion',
    is_used=lambda request: (
        isinstance(request, SendMessageRequest)
        and bool(
            request.configuration.task_push_notification_config.protocol_version
        )
    ),
    min_version=PROTOCOL_VERSION_1_1,
)
CURRENT_GENERATION = FeatureRule(
    name='currentGeneration',
    is_used=lambda request: (
        isinstance(request, GetTaskRequest)
        and request.HasField('current_generation')
    ),
    min_version=PROTOCOL_VERSION_1_1,
)
LAST_SEEN_GENERATION = FeatureRule(
    name='lastSeenGeneration',
    is_used=lambda request: (
        isinstance(request, SubscribeToTaskRequest)
        and request.HasField('last_seen_generation')
    ),
    min_version=PROTOCOL_VERSION_1_1,
)
PUSH_PROTOCOL_VERSION = FeatureRule(
    name='protocolVersion',
    is_used=lambda request: (
        isinstance(request, TaskPushNotificationConfig)
        and bool(request.protocol_version)
    ),
    min_version=PROTOCOL_VERSION_1_1,
)
SEND_LIVE_MESSAGE = FeatureRule(
    name='SendLiveMessage',
    is_used=lambda _request: True,
    min_version=PROTOCOL_VERSION_1_1,
)
SEND_TASK_VIEW = FeatureRule(
    name='configuration.taskView',
    is_used=lambda request: (
        isinstance(request, SendMessageRequest)
        and request.configuration.task_view != TaskView.TASK_VIEW_UNSPECIFIED
    ),
    min_version=PROTOCOL_VERSION_1_1,
)
TASK_VIEW = FeatureRule(
    name='view',
    is_used=lambda request: (
        isinstance(request, GetTaskRequest | ListTasksRequest)
        and request.view != TaskView.TASK_VIEW_UNSPECIFIED
    ),
    min_version=PROTOCOL_VERSION_1_1,
)

_SEND_MESSAGE_RULES = (
    IF_GENERATION_MATCH,
    ARTIFACT_UPDATES,
    SEND_PUSH_PROTOCOL_VERSION,
    SEND_TASK_VIEW,
)

REQUEST_RULES: Mapping[str, Sequence[FeatureRule]] = {
    'send_message': _SEND_MESSAGE_RULES,
    'send_message_streaming': _SEND_MESSAGE_RULES,
    'send_live_message': (
        SEND_LIVE_MESSAGE,
        *_SEND_MESSAGE_RULES,
        LAST_SEEN_GENERATION,
    ),
    'get_task': (CURRENT_GENERATION, TASK_VIEW),
    'list_tasks': (TASK_VIEW,),
    'subscribe': (LAST_SEEN_GENERATION,),
    'create_task_push_notification_config': (PUSH_PROTOCOL_VERSION,),
}
