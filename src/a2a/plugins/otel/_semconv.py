"""A2A semantic conventions: attribute keys and value mapping."""

from __future__ import annotations

from urllib.parse import urlparse


try:
    import grpc  # type: ignore[reportMissingModuleSource]
except ImportError:
    grpc = None  # type: ignore

from a2a.types import a2a_pb2
from a2a.types.a2a_pb2 import TaskState
from a2a.utils._httpx_compat import HTTP_STATUS_ERROR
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

_RPC_NAMES = frozenset(
    method.name
    for method in a2a_pb2.DESCRIPTOR.services_by_name['A2AService'].methods
)


def get_method_name(sdk_method: str) -> str:
    """Returns the semconv name of an SDK method, or the SDK name if unknown."""
    if sdk_method in _SDK_ALIASES:
        return _SDK_ALIASES[sdk_method]
    pascal = sdk_method.title().replace('_', '')
    if pascal in _RPC_NAMES:
        return pascal
    return sdk_method  ## Unknown methods should keep the name as-is


def task_state_name(state: int) -> str | None:
    """Returns the conventions' name for a `TaskState`, or None if unset or unknown."""
    if state == TaskState.TASK_STATE_UNSPECIFIED:
        return None
    try:
        return TaskState.Name(state)
    except ValueError:
        # A newer peer may send a numeric enum value this SDK cannot name.
        return None


def error_type(error: BaseException, *, client: bool = False) -> str:
    """Returns the `error.type` value for an exception.

    Prefers the A2A error reason. On the client, an error without one takes
    the status code of the HTTP or gRPC response that caused it. Otherwise
    falls back to the canonical name of the exception.
    """
    if isinstance(error, A2AError) and (
        reason := A2A_ERROR_REASONS.get(type(error))
    ):
        return reason
    if client and (status := _status_code(error.__cause__)):
        return status
    return f'{type(error).__module__}.{type(error).__qualname__}'


def _status_code(cause: BaseException | None) -> str | None:
    """Returns the status code of an HTTP or gRPC error, or None."""
    if isinstance(cause, HTTP_STATUS_ERROR):
        return str(cause.response.status_code)
    if grpc is not None and isinstance(cause, grpc.aio.AioRpcError):
        return cause.code().name
    return None


def host_port(url: str) -> tuple[str | None, int | None]:
    """Splits an interface URL into its `server.address` and `server.port`."""
    if not url:
        return None, None
    try:
        parsed = urlparse(url if '//' in url else f'//{url}')
        port = parsed.port
    except ValueError:
        # Not a host:port URL, e.g. the gRPC target 'ipv4:10.0.0.1:50051'.
        return None, None
    return parsed.hostname, port
