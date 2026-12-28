"""Constants for well-known URIs used throughout the A2A Python SDK."""

from enum import Enum

from a2a.types.a2a_pb2 import TaskState


AGENT_CARD_WELL_KNOWN_PATH = '/.well-known/agent-card.json'
DEFAULT_RPC_URL = '/'
DEFAULT_LIST_TASKS_PAGE_SIZE = 50
"""Default page size for the `tasks/list` method."""

MAX_LIST_TASKS_PAGE_SIZE = 100
"""Maximum page size for the `tasks/list` method."""

A2A_JSON_MEDIA_TYPE = 'application/a2a+json'
"""Media type for HTTP+JSON binding payloads."""

LEGACY_OAUTH_FLOW_PRECEDENCE: tuple[tuple[str, str], ...] = (
    ('authorizationCode', 'authorization_code'),
    ('clientCredentials', 'client_credentials'),
    ('implicit', 'implicit'),
    ('password', 'password'),
)
"""Legacy OAuth2 flows as (JSON name, field name), safest first.

A 0.3 card may list several, but 1.0 `OAuthFlows` is a oneof, so only one
survives; this is the order that choice follows.
"""


class TransportProtocol(str, Enum):
    """Transport protocol string constants."""

    JSONRPC = 'JSONRPC'
    HTTP_JSON = 'HTTP+JSON'
    GRPC = 'GRPC'


JSONRPC_PARSE_ERROR_CODE = -32700
VERSION_HEADER = 'A2A-Version'

PROTOCOL_VERSION_1_0 = '1.0'
PROTOCOL_VERSION_0_3 = '0.3'
PROTOCOL_VERSION_CURRENT = PROTOCOL_VERSION_1_0

TERMINAL_TASK_STATES: frozenset[TaskState.ValueType] = frozenset(
    {
        TaskState.TASK_STATE_COMPLETED,
        TaskState.TASK_STATE_CANCELED,
        TaskState.TASK_STATE_FAILED,
        TaskState.TASK_STATE_REJECTED,
    }
)

INTERRUPTED_TASK_STATES: frozenset[TaskState.ValueType] = frozenset(
    {
        TaskState.TASK_STATE_INPUT_REQUIRED,
        TaskState.TASK_STATE_AUTH_REQUIRED,
    }
)
