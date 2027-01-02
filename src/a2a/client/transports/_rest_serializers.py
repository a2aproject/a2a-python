"""Direct ProtoJSON serializers for v1.0 REST client requests."""

import math

from base64 import b64encode
from datetime import datetime, timezone
from typing import Any

from google.protobuf import struct_pb2, timestamp_pb2
from google.protobuf.json_format import SerializeToJsonError

from a2a.types.a2a_pb2 import (
    AuthenticationInfo,
    CancelTaskRequest,
    GetTaskRequest,
    ListTaskPushNotificationConfigsRequest,
    ListTasksRequest,
    Message,
    Part,
    Role,
    SendMessageConfiguration,
    SendMessageRequest,
    TaskPushNotificationConfig,
    TaskState,
)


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
    fields = struct.fields
    return {key: _serialize_value(fields[key]) for key in fields}


def _serialize_part(part: Part) -> dict[str, Any]:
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


def _serialize_message(message: Message) -> dict[str, Any]:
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


def _serialize_authentication(auth: AuthenticationInfo) -> dict[str, Any]:
    result: dict[str, Any] = {}
    scheme = auth.scheme
    if scheme:
        result['scheme'] = scheme
    credentials = auth.credentials
    if credentials:
        result['credentials'] = credentials
    return result


def serialize_push_notification_config(
    request: TaskPushNotificationConfig,
) -> dict[str, Any]:
    """Serializes a TaskPushNotificationConfig to a ProtoJSON dictionary."""
    result: dict[str, Any] = {}
    tenant = request.tenant
    if tenant:
        result['tenant'] = tenant
    config_id = request.id
    if config_id:
        result['id'] = config_id
    task_id = request.task_id
    if task_id:
        result['taskId'] = task_id
    url = request.url
    if url:
        result['url'] = url
    token = request.token
    if token:
        result['token'] = token
    if request.HasField('authentication'):
        result['authentication'] = _serialize_authentication(
            request.authentication
        )
    return result


def _serialize_send_message_configuration(
    config: SendMessageConfiguration,
) -> dict[str, Any]:
    result: dict[str, Any] = {}
    accepted_output_modes = config.accepted_output_modes
    if accepted_output_modes:
        result['acceptedOutputModes'] = list(accepted_output_modes)
    if config.HasField('task_push_notification_config'):
        result['taskPushNotificationConfig'] = (
            serialize_push_notification_config(
                config.task_push_notification_config
            )
        )
    if config.HasField('history_length'):
        result['historyLength'] = config.history_length
    if config.return_immediately:
        result['returnImmediately'] = True
    return result


def serialize_send_message_request(
    request: SendMessageRequest,
) -> dict[str, Any]:
    """Serializes a SendMessageRequest to a ProtoJSON dictionary."""
    result: dict[str, Any] = {}
    tenant = request.tenant
    if tenant:
        result['tenant'] = tenant
    if request.HasField('message'):
        result['message'] = _serialize_message(request.message)
    if request.HasField('configuration'):
        result['configuration'] = _serialize_send_message_configuration(
            request.configuration
        )
    if request.HasField('metadata'):
        result['metadata'] = _serialize_struct(request.metadata)
    return result


def serialize_get_task_params(request: GetTaskRequest) -> dict[str, Any]:
    """Serializes GetTaskRequest query parameters (excluding path fields)."""
    if request.HasField('history_length'):
        return {'historyLength': request.history_length}
    return {}


def serialize_list_tasks_params(request: ListTasksRequest) -> dict[str, Any]:
    """Serializes ListTasksRequest query parameters (excluding tenant)."""
    params: dict[str, Any] = {}
    context_id = request.context_id
    if context_id:
        params['contextId'] = context_id
    status = request.status
    if status:
        params['status'] = _TASK_STATE_NAMES.get(status, status)
    if request.HasField('page_size'):
        params['pageSize'] = request.page_size
    page_token = request.page_token
    if page_token:
        params['pageToken'] = page_token
    if request.HasField('history_length'):
        params['historyLength'] = request.history_length
    if request.HasField('status_timestamp_after'):
        try:
            params['statusTimestampAfter'] = _format_timestamp(
                request.status_timestamp_after
            )
        except ValueError as exc:
            raise SerializeToJsonError(
                f'Failed to serialize statusTimestampAfter field: {exc}.'
            ) from exc
    if request.HasField('include_artifacts'):
        params['includeArtifacts'] = request.include_artifacts
    return params


def serialize_cancel_task_request(
    request: CancelTaskRequest,
) -> dict[str, Any]:
    """Serializes a CancelTaskRequest to a ProtoJSON dictionary."""
    result: dict[str, Any] = {}
    tenant = request.tenant
    if tenant:
        result['tenant'] = tenant
    task_id = request.id
    if task_id:
        result['id'] = task_id
    if request.HasField('metadata'):
        result['metadata'] = _serialize_struct(request.metadata)
    return result


def serialize_list_push_notification_configs_params(
    request: ListTaskPushNotificationConfigsRequest,
) -> dict[str, Any]:
    """Serializes ListTaskPushNotificationConfigsRequest query parameters."""
    params: dict[str, Any] = {}
    page_size = request.page_size
    if page_size:
        params['pageSize'] = page_size
    page_token = request.page_token
    if page_token:
        params['pageToken'] = page_token
    return params
