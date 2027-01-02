"""A2A semantic conventions: attribute keys and value mapping."""

from __future__ import annotations

import re

from urllib.parse import urlparse

from a2a.types import a2a_pb2
from a2a.types.a2a_pb2 import TaskState
from a2a.utils.errors import A2A_ERROR_REASONS, A2AError


A2A_METHOD_NAME = 'a2a.method.name'
A2A_PROTOCOL_VERSION = 'a2a.protocol.version'
A2A_TENANT = 'a2a.tenant'
A2A_MESSAGE_ID = 'a2a.message.id'
A2A_MESSAGE_REFERENCE_TASK_IDS = 'a2a.message.reference_task_ids'
A2A_TASK_ID = 'a2a.task.id'
A2A_TASK_STATE = 'a2a.task.state'
GEN_AI_CONVERSATION_ID = 'gen_ai.conversation.id'
GEN_AI_AGENT_NAME = 'gen_ai.agent.name'
GEN_AI_AGENT_DESCRIPTION = 'gen_ai.agent.description'
GEN_AI_AGENT_VERSION = 'gen_ai.agent.version'
ERROR_TYPE = 'error.type'
SERVER_ADDRESS = 'server.address'
SERVER_PORT = 'server.port'

_SDK_ALIASES = {
    'send_message_streaming': 'SendStreamingMessage',
    'subscribe': 'SubscribeToTask',
}

_CAMEL_BOUNDARY_1 = re.compile(r'([A-Z]+)([A-Z][a-z])')
_CAMEL_BOUNDARY_2 = re.compile(r'([a-z0-9])([A-Z])')


def _pascal_to_snake(name: str) -> str:
    return _CAMEL_BOUNDARY_2.sub(
        r'\1_\2', _CAMEL_BOUNDARY_1.sub(r'\1_\2', name)
    ).lower()


_SDK_TO_RPC_METHODS: dict[str, str] = {
    _pascal_to_snake(method.name): method.name
    for method in a2a_pb2.DESCRIPTOR.services_by_name['A2AService'].methods
}
_SDK_TO_RPC_METHODS.update(_SDK_ALIASES)

_TASK_STATE_NAMES: dict[int, str] = {
    value.number: value.name
    for value in reversed(TaskState.DESCRIPTOR.values)
    if value.number != TaskState.TASK_STATE_UNSPECIFIED
}

_MAX_PORT = 65535

_SCHEME_AUTHORITY_RE = re.compile(
    r'^[A-Za-z][A-Za-z0-9+.-]*://'
    r'([A-Za-z0-9._-]+)'
    r'(?::([0-9]{0,6}))?'
    r'(?:[/?#]|\Z)'
)

_HOST_PORT_RE = re.compile(
    r'^([A-Za-z0-9._-]+)'
    r'(?::([0-9]{0,6}))?'
    r'(?:[/?#]|\Z)'
)


def get_method_name(sdk_method: str) -> str:
    """Returns the semconv name of an SDK method, or the SDK name if unknown."""
    return _SDK_TO_RPC_METHODS.get(sdk_method, sdk_method)


def task_state_name(state: int) -> str | None:
    """Returns the conventions' name for a `TaskState`, or None if unset or unknown."""
    return _TASK_STATE_NAMES.get(state)


def error_type(error: BaseException) -> str:
    """Returns the `error.type` value for an exception.

    Prefers the A2A error reason, and falls back to the canonical name of the
    exception.
    """
    if isinstance(error, A2AError) and (
        reason := A2A_ERROR_REASONS.get(type(error))
    ):
        return reason
    error_cls = type(error)
    return f'{error_cls.__module__}.{error_cls.__qualname__}'


def host_port(url: str) -> tuple[str | None, int | None]:
    """Splits an interface URL into its `server.address` and `server.port`."""
    if not url:
        return None, None
    match = (
        _SCHEME_AUTHORITY_RE.match(url)
        if '//' in url
        else _HOST_PORT_RE.match(url)
    )
    if match is not None:
        host = match.group(1).lower()
        port_str = match.group(2)
        if not port_str:
            return host, None
        port = int(port_str)
        if port <= _MAX_PORT:
            return host, port
    try:
        parsed = urlparse(url if '//' in url else f'//{url}')
        port = parsed.port
    except ValueError:
        # Not a host:port URL, e.g. the gRPC target 'ipv4:10.0.0.1:50051'.
        return None, None
    return parsed.hostname, port
