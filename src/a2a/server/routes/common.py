import math

from abc import ABC, abstractmethod
from base64 import b64encode
from datetime import datetime, timezone
from inspect import signature
from typing import TYPE_CHECKING, Any

from google.protobuf import struct_pb2, timestamp_pb2
from google.protobuf.json_format import SerializeToJsonError
from typing_extensions import override

from a2a.types.a2a_pb2 import (
    Artifact,
    ListTasksResponse,
    Message,
    Part,
    Role,
    TaskState,
    TaskStatus,
)


if TYPE_CHECKING:
    from sse_starlette.sse import EventSourceResponse
    from starlette.authentication import BaseUser
    from starlette.requests import Request
    from starlette.types import Receive, Scope, Send
else:
    try:
        from sse_starlette.sse import EventSourceResponse
        from starlette.authentication import BaseUser
        from starlette.requests import Request
    except ImportError:
        EventSourceResponse = Any
        Request = Any
        BaseUser = Any

from a2a.auth.user import UnauthenticatedUser, User
from a2a.extensions.common import (
    HTTP_EXTENSION_HEADER,
    get_requested_extensions,
)
from a2a.server.context import ServerCallContext


if TYPE_CHECKING or EventSourceResponse is not Any:

    class ClosingEventSourceResponse(EventSourceResponse):
        """Close the body iterator when an ASGI response stops streaming."""

        @override
        async def __call__(
            self, scope: 'Scope', receive: 'Receive', send: 'Send'
        ) -> None:
            try:
                await super().__call__(scope, receive, send)
            finally:
                close = getattr(self.body_iterator, 'aclose', None)
                if close is not None:
                    await close()
else:
    ClosingEventSourceResponse = Any


_UTC = timezone.utc
_fromtimestamp = datetime.fromtimestamp
_b64encode = b64encode
_isfinite = math.isfinite
_isnan = math.isnan

_MIN_TIMESTAMP_SECONDS = -62135596800
_MAX_TIMESTAMP_SECONDS = 253402300799
_MAX_TIMESTAMP_NANOS = 999_999_999

_TASK_STATE_NAMES = {
    TaskState.TASK_STATE_SUBMITTED: 'TASK_STATE_SUBMITTED',
    TaskState.TASK_STATE_WORKING: 'TASK_STATE_WORKING',
    TaskState.TASK_STATE_COMPLETED: 'TASK_STATE_COMPLETED',
    TaskState.TASK_STATE_FAILED: 'TASK_STATE_FAILED',
    TaskState.TASK_STATE_CANCELED: 'TASK_STATE_CANCELED',
    TaskState.TASK_STATE_INPUT_REQUIRED: 'TASK_STATE_INPUT_REQUIRED',
    TaskState.TASK_STATE_REJECTED: 'TASK_STATE_REJECTED',
    TaskState.TASK_STATE_AUTH_REQUIRED: 'TASK_STATE_AUTH_REQUIRED',
}

_ROLE_NAMES = {
    Role.ROLE_USER: 'ROLE_USER',
    Role.ROLE_AGENT: 'ROLE_AGENT',
}


def _format_timestamp(ts: timestamp_pb2.Timestamp) -> str:
    """Formats a protobuf Timestamp as an RFC 3339 UTC string."""
    seconds = ts.seconds
    nanos = ts.nanos
    if (
        seconds < _MIN_TIMESTAMP_SECONDS
        or seconds > _MAX_TIMESTAMP_SECONDS
        or nanos < 0
        or nanos > _MAX_TIMESTAMP_NANOS
    ):
        return ts.ToJsonString()
    iso = _fromtimestamp(seconds, _UTC).isoformat()
    if nanos == 0:
        return f'{iso[:19]}Z'
    if nanos % 1_000_000 == 0:
        return f'{iso[:19]}.{nanos // 1_000_000:03d}Z'
    if nanos % 1_000 == 0:
        return f'{iso[:19]}.{nanos // 1_000:06d}Z'
    return f'{iso[:19]}.{nanos:09d}Z'


def _serialize_value(value: struct_pb2.Value) -> Any:
    """Converts a google.protobuf.Value to its ProtoJSON Python value."""
    which = value.WhichOneof('kind')
    if which == 'string_value':
        return value.string_value
    if which == 'number_value':
        number = value.number_value
        if not _isfinite(number):
            kind = 'NaN' if _isnan(number) else 'Infinity'
            raise SerializeToJsonError(
                'Failed to serialize value field: '
                f'Fail to serialize {kind} for Value.number_value, '
                'which would parse as string_value.'
            )
        return number
    if which == 'bool_value':
        return value.bool_value
    if which == 'struct_value':
        return _serialize_struct(value.struct_value)
    if which == 'list_value':
        return [_serialize_value(item) for item in value.list_value.values]
    return None


def _serialize_struct(struct: struct_pb2.Struct) -> dict[str, Any]:
    """Converts a google.protobuf.Struct to a Python dictionary."""
    fields = struct.fields
    return {key: _serialize_value(fields[key]) for key in fields}


def _serialize_part(part: Part) -> dict[str, Any]:
    """Converts a Part protobuf message to its ProtoJSON dictionary."""
    result: dict[str, Any] = {}
    if part.HasField('text'):
        result['text'] = part.text
    elif part.HasField('data'):
        result['data'] = _serialize_value(part.data)
    elif part.HasField('raw'):
        result['raw'] = _b64encode(part.raw).decode('ascii')
    elif part.HasField('url'):
        result['url'] = part.url
    if part.HasField('metadata'):
        result['metadata'] = _serialize_struct(part.metadata)
    filename = part.filename
    if filename:
        result['filename'] = filename
    media_type = part.media_type
    if media_type:
        result['mediaType'] = media_type
    return result


def _serialize_artifact(artifact: Artifact) -> dict[str, Any]:
    """Converts an Artifact protobuf message to its ProtoJSON dictionary."""
    result: dict[str, Any] = {}
    artifact_id = artifact.artifact_id
    if artifact_id:
        result['artifactId'] = artifact_id
    name = artifact.name
    if name:
        result['name'] = name
    description = artifact.description
    if description:
        result['description'] = description
    parts = artifact.parts
    if parts:
        result['parts'] = [_serialize_part(part) for part in parts]
    if artifact.HasField('metadata'):
        result['metadata'] = _serialize_struct(artifact.metadata)
    extensions = artifact.extensions
    if extensions:
        result['extensions'] = list(extensions)
    return result


def _serialize_message(message: Message) -> dict[str, Any]:
    """Converts a Message protobuf message to its ProtoJSON dictionary."""
    result: dict[str, Any] = {}
    message_id = message.message_id
    if message_id:
        result['messageId'] = message_id
    context_id = message.context_id
    if context_id:
        result['contextId'] = context_id
    task_id = message.task_id
    if task_id:
        result['taskId'] = task_id
    role = message.role
    if role:
        result['role'] = _ROLE_NAMES.get(role, role)
    parts = message.parts
    if parts:
        result['parts'] = [_serialize_part(part) for part in parts]
    if message.HasField('metadata'):
        result['metadata'] = _serialize_struct(message.metadata)
    extensions = message.extensions
    if extensions:
        result['extensions'] = list(extensions)
    reference_task_ids = message.reference_task_ids
    if reference_task_ids:
        result['referenceTaskIds'] = list(reference_task_ids)
    return result


def _serialize_status(status: TaskStatus) -> dict[str, Any]:
    """Converts a TaskStatus protobuf message to its ProtoJSON dictionary."""
    result: dict[str, Any] = {}
    state = status.state
    if state:
        result['state'] = _TASK_STATE_NAMES.get(state, state)
    if status.HasField('message'):
        result['message'] = _serialize_message(status.message)
    if status.HasField('timestamp'):
        try:
            result['timestamp'] = _format_timestamp(status.timestamp)
        except ValueError as exc:
            raise SerializeToJsonError(
                f'Failed to serialize timestamp field: {exc}.'
            ) from exc
    return result


def serialize_list_tasks_response(
    response: ListTasksResponse, include_artifacts: bool
) -> dict[str, Any]:
    """Serializes a ListTasks response according to artifact semantics.

    The pagination fields are always printed. Each task is serialized the
    same way as ``GetTask``, so unset nested fields (such as an empty
    ``history``) stay omitted; only ``artifacts`` follows ``include_artifacts``.
    """
    tasks: list[dict[str, Any]] = []
    for task in response.tasks:
        item: dict[str, Any] = {}
        task_id = task.id
        if task_id:
            item['id'] = task_id
        context_id = task.context_id
        if context_id:
            item['contextId'] = context_id
        if task.HasField('status'):
            item['status'] = _serialize_status(task.status)
        if include_artifacts:
            artifacts = task.artifacts
            item['artifacts'] = (
                [_serialize_artifact(artifact) for artifact in artifacts]
                if artifacts
                else []
            )
        history = task.history
        if history:
            item['history'] = [_serialize_message(msg) for msg in history]
        if task.HasField('metadata'):
            item['metadata'] = _serialize_struct(task.metadata)
        tasks.append(item)
    return {
        'tasks': tasks,
        'nextPageToken': response.next_page_token,
        'pageSize': response.page_size,
        'totalSize': response.total_size,
    }


def create_event_source_response(
    content: Any,
    shutdown_grace_period: float = 0,
    *,
    response_class: type['EventSourceResponse'] | None = None,
) -> 'EventSourceResponse':
    """Creates an SSE response, preserving support for older sse-starlette.

    A non-zero grace period requires cooperative shutdown support from
    sse-starlette, provided by the HTTP server optional dependencies.
    """
    if shutdown_grace_period < 0:
        raise ValueError('shutdown_grace_period must be >= 0')
    response_type = response_class or EventSourceResponse
    if shutdown_grace_period:
        if (
            'shutdown_grace_period'
            not in signature(response_type.__init__).parameters
        ):
            raise RuntimeError(
                'Configuring shutdown_grace_period requires sse-starlette with '
                'cooperative shutdown support. Upgrade the dependencies for '
                'a2a-sdk[http-server].'
            )
        return response_type(
            content, shutdown_grace_period=shutdown_grace_period
        )
    return response_type(content)


class StarletteUser(User):
    """Adapts a Starlette BaseUser to the A2A User interface."""

    def __init__(self, user: BaseUser):
        self._user = user

    @property
    def is_authenticated(self) -> bool:
        """Returns whether the current user is authenticated."""
        return self._user.is_authenticated

    @property
    def user_name(self) -> str:
        """Returns the user name of the current user."""
        return self._user.display_name


class ServerCallContextBuilder(ABC):
    """A class for building ServerCallContexts using the Starlette Request."""

    @abstractmethod
    def build(self, request: Request) -> ServerCallContext:
        """Builds a ServerCallContext from a Starlette Request."""


class DefaultServerCallContextBuilder(ServerCallContextBuilder):
    """A default implementation of ServerCallContextBuilder."""

    def build(self, request: Request) -> ServerCallContext:
        """Builds a ServerCallContext from a Starlette Request.

        Args:
            request: The incoming Starlette Request object.

        Returns:
            A ServerCallContext instance populated with user and state
            information from the request.
        """
        state = {}
        if 'auth' in request.scope:
            state['auth'] = request.auth
        state['headers'] = dict(request.headers)
        return ServerCallContext(
            user=self.build_user(request),
            state=state,
            requested_extensions=get_requested_extensions(
                request.headers.getlist(HTTP_EXTENSION_HEADER)
            ),
        )

    def build_user(self, request: Request) -> User:
        """Builds a User from a Starlette Request.

        Args:
            request: The incoming Starlette Request object.

        Returns:
            A User instance populated with user information from the request.
        """
        if 'user' in request.scope:
            return StarletteUser(request.user)
        return UnauthenticatedUser()
