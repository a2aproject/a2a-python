"""JSON-RPC envelope schema utilities for A2A server routes."""

from typing import Any

from google.protobuf.message import Message

from a2a.server.routes._proto_schema import message_schema
from a2a.types.a2a_pb2 import (
    CancelTaskRequest,
    DeleteTaskPushNotificationConfigRequest,
    GetExtendedAgentCardRequest,
    GetTaskPushNotificationConfigRequest,
    GetTaskRequest,
    ListTaskPushNotificationConfigsRequest,
    ListTasksRequest,
    SendMessageRequest,
    StreamRequest,
    SubscribeToTaskRequest,
    TaskPushNotificationConfig,
)


METHOD_TYPES: dict[str, type[Message]] = {
    'SendMessage': SendMessageRequest,
    'SendStreamingMessage': SendMessageRequest,
    'SendLiveMessage': StreamRequest,
    'GetTask': GetTaskRequest,
    'ListTasks': ListTasksRequest,
    'CancelTask': CancelTaskRequest,
    'CreateTaskPushNotificationConfig': TaskPushNotificationConfig,
    'GetTaskPushNotificationConfig': GetTaskPushNotificationConfigRequest,
    'ListTaskPushNotificationConfigs': ListTaskPushNotificationConfigsRequest,
    'DeleteTaskPushNotificationConfig': DeleteTaskPushNotificationConfigRequest,
    'SubscribeToTask': SubscribeToTaskRequest,
    'GetExtendedAgentCard': GetExtendedAgentCardRequest,
}

DESCRIPTION = """\
A2A JSON-RPC 2.0 endpoint. The `method` field selects the operation;
`params` must match that method's schema (see the `oneOf` below).

**Supported methods:**

- `SendMessage` — Send a message to the agent (returns a Task or response Message).
- `SendStreamingMessage` — Send a message and receive a Server-Sent Events stream.
- `SendLiveMessage` — Send a live message: a Server-Sent Events stream, or the task when the message is for an existing task.
- `GetTask` — Fetch a task by ID.
- `ListTasks` — List tasks with pagination and filtering.
- `CancelTask` — Cancel an in-progress task.
- `CreateTaskPushNotificationConfig` — Register a push-notification config on a task.
- `GetTaskPushNotificationConfig` — Read a single push-notification config.
- `ListTaskPushNotificationConfigs` — List all push-notification configs for a task.
- `DeleteTaskPushNotificationConfig` — Delete a push-notification config.
- `SubscribeToTask` — Subscribe to task events via Server-Sent Events.
- `GetExtendedAgentCard` — Fetch the authenticated extended agent card.
"""


def envelope_schema(components: dict[str, Any]) -> dict[str, Any]:
    """Builds the A2ARequest JSON-RPC envelope schema with a oneOf over all method params."""
    params_refs = [
        message_schema(cls.DESCRIPTOR, components)
        for cls in dict.fromkeys(METHOD_TYPES.values())
    ]

    components['A2ARequest'] = {
        'type': 'object',
        'required': ['jsonrpc', 'method'],
        'properties': {
            'jsonrpc': {'type': 'string', 'enum': ['2.0']},
            'id': {
                'oneOf': [
                    {'type': 'string'},
                    {'type': 'integer'},
                    {'type': 'null'},
                ],
            },
            'method': {
                'type': 'string',
                'enum': list(METHOD_TYPES),
            },
            'params': {'oneOf': params_refs},
        },
    }
    return {'$ref': '#/components/schemas/A2ARequest'}
