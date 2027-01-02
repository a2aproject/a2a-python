import base64
import binascii
import contextlib
import json
import logging
import math
import re

from collections.abc import AsyncGenerator
from typing import Any, NoReturn
from urllib.parse import quote

import httpx

from google.protobuf import struct_pb2, timestamp_pb2
from google.protobuf.json_format import (
    MessageToDict,
    ParseDict,
    ParseError,
)

from a2a.client.card_resolver import parse_agent_card
from a2a.client.client import ClientCallContext
from a2a.client.errors import A2AClientError
from a2a.client.transports.base import ClientTransport
from a2a.client.transports.http_helpers import (
    get_http_args,
    handle_http_exceptions,
    send_http_request,
    send_http_stream_request,
)
from a2a.client.transports.rest import _parse_rest_error
from a2a.compat.v0_3 import (
    a2a_v0_3_pb2,
    conversions,
    proto_utils,
)
from a2a.compat.v0_3 import (
    types as types_v03,
)
from a2a.compat.v0_3.extension_headers import add_legacy_extension_header
from a2a.types import a2a_pb2 as core_pb2
from a2a.types.a2a_pb2 import (
    AgentCard,
    CancelTaskRequest,
    DeleteTaskPushNotificationConfigRequest,
    GetExtendedAgentCardRequest,
    GetTaskPushNotificationConfigRequest,
    GetTaskRequest,
    ListTaskPushNotificationConfigsRequest,
    ListTaskPushNotificationConfigsResponse,
    ListTasksRequest,
    ListTasksResponse,
    Message,
    Part,
    SendMessageRequest,
    SendMessageResponse,
    StreamResponse,
    SubscribeToTaskRequest,
    Task,
    TaskPushNotificationConfig,
)
from a2a.utils._httpx_compat import (
    HTTP_STATUS_ERROR,
    RESPONSE_NOT_READ,
    STREAM_CLOSED,
    AsyncClient,
    HTTPStatusError,
    Request,
)
from a2a.utils.constants import PROTOCOL_VERSION_0_3, VERSION_HEADER
from a2a.utils.errors import (
    JSON_RPC_ERROR_CODE_MAP,
    InvalidParamsError,
    MethodNotFoundError,
)
from a2a.utils.proto_utils import warn_on_missing_required_fields
from a2a.utils.task import apply_history_length
from a2a.utils.telemetry import SpanKind, trace_class


logger = logging.getLogger(__name__)

_A2A_ERROR_NAME_TO_CLS = {
    error_type.__name__: error_type for error_type in JSON_RPC_ERROR_CODE_MAP
}

_json_loads = json.loads
_json_decode_error = json.JSONDecodeError
_b64encode = base64.b64encode
_b64decode = base64.b64decode
_urlsafe_b64decode = base64.urlsafe_b64decode
_isfinite = math.isfinite
_isnan = math.isnan
_TASK_PUSH_CONFIG_NAME_MATCH = proto_utils.TASK_PUSH_CONFIG_NAME_MATCH
_NULL_VALUE = struct_pb2.NULL_VALUE
_HIGH_SURROGATE_START = 0xD800
_HIGH_SURROGATE_END = _HIGH_SURROGATE_START + 0x3FF
_LOW_SURROGATE_START = 0xDC00
_LOW_SURROGATE_END = _LOW_SURROGATE_START + 0x3FF
_UNPAIRED_SURROGATE_PATTERN = re.compile(
    f'[{chr(_HIGH_SURROGATE_START)}-{chr(_HIGH_SURROGATE_END)}]'
    f'(?![{chr(_LOW_SURROGATE_START)}-{chr(_LOW_SURROGATE_END)}])'
    f'|(?<![{chr(_HIGH_SURROGATE_START)}-{chr(_HIGH_SURROGATE_END)}])'
    f'[{chr(_LOW_SURROGATE_START)}-{chr(_LOW_SURROGATE_END)}]'
)
_VALID_EXTENSION_NAME = re.compile(r'\[[a-zA-Z0-9\._]*\]$')
_MAX_PARSE_DEPTH = 100
_MIN_INT32 = -(2**31)
_MAX_INT32 = 2**31 - 1
_ROLE_USER: Any = int(core_pb2.Role.ROLE_USER)
_ROLE_AGENT: Any = int(core_pb2.Role.ROLE_AGENT)
_FEBRUARY = 2
_RFC3339_BASE_LEN = 20
_RFC3339_UTC_LENGTHS = (20, 24, 27, 30)
_FRAC_LEN_TO_NS_SCALE = {3: 1_000_000, 6: 1_000, 9: 1}
_MAX_YEAR = 9999
_MAX_MONTH = 12
_MAX_HOUR = 23
_MAX_MINUTE_SECOND = 59
_LEAP_FEB_DAYS = 29
_DAYS_IN_MONTH = (0, 31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)

_V03_TO_CORE_TASK_STATE: dict[int, int] = {
    a2a_v0_3_pb2.TaskState.TASK_STATE_SUBMITTED: (
        core_pb2.TaskState.TASK_STATE_SUBMITTED
    ),
    a2a_v0_3_pb2.TaskState.TASK_STATE_WORKING: (
        core_pb2.TaskState.TASK_STATE_WORKING
    ),
    a2a_v0_3_pb2.TaskState.TASK_STATE_COMPLETED: (
        core_pb2.TaskState.TASK_STATE_COMPLETED
    ),
    a2a_v0_3_pb2.TaskState.TASK_STATE_CANCELLED: (
        core_pb2.TaskState.TASK_STATE_CANCELED
    ),
    a2a_v0_3_pb2.TaskState.TASK_STATE_FAILED: (
        core_pb2.TaskState.TASK_STATE_FAILED
    ),
    a2a_v0_3_pb2.TaskState.TASK_STATE_INPUT_REQUIRED: (
        core_pb2.TaskState.TASK_STATE_INPUT_REQUIRED
    ),
    a2a_v0_3_pb2.TaskState.TASK_STATE_REJECTED: (
        core_pb2.TaskState.TASK_STATE_REJECTED
    ),
    a2a_v0_3_pb2.TaskState.TASK_STATE_AUTH_REQUIRED: (
        core_pb2.TaskState.TASK_STATE_AUTH_REQUIRED
    ),
}

_V03_TASK_STATE_BY_NAME: dict[Any, int] = {
    **{v.name: v.number for v in a2a_v0_3_pb2.TaskState.DESCRIPTOR.values},
    **{v.number: v.number for v in a2a_v0_3_pb2.TaskState.DESCRIPTOR.values},
}

_V03_ROLE_BY_NAME: dict[Any, int] = {
    **{v.name: v.number for v in a2a_v0_3_pb2.Role.DESCRIPTOR.values},
    **{v.number: v.number for v in a2a_v0_3_pb2.Role.DESCRIPTOR.values},
}

_V03_PROTO_SPECS: tuple[tuple[Any, str], ...] = (
    (
        a2a_v0_3_pb2.SendMessageRequest,
        '1:request:message:11:0::a2a.v1.Message:'
        '|2:configuration:configuration:11:0::a2a.v1.SendMessageConfiguration:'
        '|3:metadata:metadata:11:0::google.protobuf.Struct:',
    ),
    (
        a2a_v0_3_pb2.SendMessageConfiguration,
        '1:accepted_output_modes:acceptedOutputModes:9:1:::'
        '|2:push_notification:pushNotification:11:0::'
        'a2a.v1.PushNotificationConfig:'
        '|3:history_length:historyLength:5:0:::'
        '|4:blocking:blocking:8:0:::',
    ),
    (
        a2a_v0_3_pb2.Message,
        '1:message_id:messageId:9:0:::|2:context_id:contextId:9:0:::'
        '|3:task_id:taskId:9:0:::|4:role:role:14:0:::a2a.v1.Role'
        '|5:content:content:11:1::a2a.v1.Part:'
        '|6:metadata:metadata:11:0::google.protobuf.Struct:'
        '|7:extensions:extensions:9:1:::',
    ),
    (
        a2a_v0_3_pb2.Part,
        '1:text:text:9:0:part::|2:file:file:11:0:part:a2a.v1.FilePart:'
        '|3:data:data:11:0:part:a2a.v1.DataPart:'
        '|4:metadata:metadata:11:0::google.protobuf.Struct:',
    ),
    (
        a2a_v0_3_pb2.FilePart,
        '1:file_with_uri:fileWithUri:9:0:file::'
        '|2:file_with_bytes:fileWithBytes:12:0:file::'
        '|3:mime_type:mimeType:9:0:::|4:name:name:9:0:::',
    ),
    (
        a2a_v0_3_pb2.DataPart,
        '1:data:data:11:0::google.protobuf.Struct:',
    ),
    (
        a2a_v0_3_pb2.Task,
        '1:id:id:9:0:::|2:context_id:contextId:9:0:::'
        '|3:status:status:11:0::a2a.v1.TaskStatus:'
        '|4:artifacts:artifacts:11:1::a2a.v1.Artifact:'
        '|5:history:history:11:1::a2a.v1.Message:'
        '|6:metadata:metadata:11:0::google.protobuf.Struct:',
    ),
    (
        a2a_v0_3_pb2.TaskStatus,
        '1:state:state:14:0:::a2a.v1.TaskState'
        '|2:update:message:11:0::a2a.v1.Message:'
        '|3:timestamp:timestamp:11:0::google.protobuf.Timestamp:',
    ),
    (
        a2a_v0_3_pb2.Artifact,
        '1:artifact_id:artifactId:9:0:::|3:name:name:9:0:::'
        '|4:description:description:9:0:::|5:parts:parts:11:1::a2a.v1.Part:'
        '|6:metadata:metadata:11:0::google.protobuf.Struct:'
        '|7:extensions:extensions:9:1:::',
    ),
    (
        a2a_v0_3_pb2.TaskStatusUpdateEvent,
        '1:task_id:taskId:9:0:::|2:context_id:contextId:9:0:::'
        '|3:status:status:11:0::a2a.v1.TaskStatus:|4:final:final:8:0:::'
        '|5:metadata:metadata:11:0::google.protobuf.Struct:',
    ),
    (
        a2a_v0_3_pb2.TaskArtifactUpdateEvent,
        '1:task_id:taskId:9:0:::|2:context_id:contextId:9:0:::'
        '|3:artifact:artifact:11:0::a2a.v1.Artifact:|4:append:append:8:0:::'
        '|5:last_chunk:lastChunk:8:0:::'
        '|6:metadata:metadata:11:0::google.protobuf.Struct:',
    ),
    (
        a2a_v0_3_pb2.CreateTaskPushNotificationConfigRequest,
        '1:parent:parent:9:0:::|2:config_id:configId:9:0:::'
        '|3:config:config:11:0::a2a.v1.TaskPushNotificationConfig:',
    ),
    (
        a2a_v0_3_pb2.TaskPushNotificationConfig,
        '1:name:name:9:0:::'
        '|2:push_notification_config:pushNotificationConfig:11:0::'
        'a2a.v1.PushNotificationConfig:',
    ),
    (
        a2a_v0_3_pb2.PushNotificationConfig,
        '1:id:id:9:0:::|2:url:url:9:0:::|3:token:token:9:0:::'
        '|4:authentication:authentication:11:0::a2a.v1.AuthenticationInfo:',
    ),
    (
        a2a_v0_3_pb2.AuthenticationInfo,
        '1:schemes:schemes:9:1:::|2:credentials:credentials:9:0:::',
    ),
    (
        a2a_v0_3_pb2.SendMessageResponse,
        '1:task:task:11:0:payload:a2a.v1.Task:'
        '|2:msg:message:11:0:payload:a2a.v1.Message:',
    ),
    (
        a2a_v0_3_pb2.ListTaskPushNotificationConfigResponse,
        '1:configs:configs:11:1::a2a.v1.TaskPushNotificationConfig:'
        '|2:next_page_token:nextPageToken:9:0:::',
    ),
    (
        a2a_v0_3_pb2.StreamResponse,
        '1:task:task:11:0:payload:a2a.v1.Task:'
        '|2:msg:message:11:0:payload:a2a.v1.Message:'
        '|3:status_update:statusUpdate:11:0:payload:'
        'a2a.v1.TaskStatusUpdateEvent:'
        '|4:artifact_update:artifactUpdate:11:0:payload:'
        'a2a.v1.TaskArtifactUpdateEvent:',
    ),
)

_CORE_PROTO_SPECS: tuple[tuple[Any, str], ...] = (
    (
        core_pb2.SendMessageRequest,
        '1:tenant:tenant:9:0:::|2:message:message:11:0::lf.a2a.v1.Message:'
        '|3:configuration:configuration:11:0::lf.a2a.v1.SendMessageConfiguration:'
        '|4:metadata:metadata:11:0::google.protobuf.Struct:',
    ),
    (
        core_pb2.SendMessageConfiguration,
        '1:accepted_output_modes:acceptedOutputModes:9:1:::'
        '|2:task_push_notification_config:taskPushNotificationConfig:11:0::'
        'lf.a2a.v1.TaskPushNotificationConfig:'
        '|3:history_length:historyLength:5:0:_history_length::'
        '|4:return_immediately:returnImmediately:8:0:::',
    ),
    (
        core_pb2.Message,
        '1:message_id:messageId:9:0:::|2:context_id:contextId:9:0:::'
        '|3:task_id:taskId:9:0:::|4:role:role:14:0:::lf.a2a.v1.Role'
        '|5:parts:parts:11:1::lf.a2a.v1.Part:'
        '|6:metadata:metadata:11:0::google.protobuf.Struct:'
        '|7:extensions:extensions:9:1:::'
        '|8:reference_task_ids:referenceTaskIds:9:1:::',
    ),
    (
        core_pb2.Part,
        '1:text:text:9:0:content::|2:raw:raw:12:0:content::'
        '|3:url:url:9:0:content::|4:data:data:11:0:content:google.protobuf.Value:'
        '|5:metadata:metadata:11:0::google.protobuf.Struct:'
        '|6:filename:filename:9:0:::|7:media_type:mediaType:9:0:::',
    ),
    (
        core_pb2.Task,
        '1:id:id:9:0:::|2:context_id:contextId:9:0:::'
        '|3:status:status:11:0::lf.a2a.v1.TaskStatus:'
        '|4:artifacts:artifacts:11:1::lf.a2a.v1.Artifact:'
        '|5:history:history:11:1::lf.a2a.v1.Message:'
        '|6:metadata:metadata:11:0::google.protobuf.Struct:',
    ),
    (
        core_pb2.TaskStatus,
        '1:state:state:14:0:::lf.a2a.v1.TaskState'
        '|2:message:message:11:0::lf.a2a.v1.Message:'
        '|3:timestamp:timestamp:11:0::google.protobuf.Timestamp:',
    ),
    (
        core_pb2.Artifact,
        '1:artifact_id:artifactId:9:0:::|2:name:name:9:0:::'
        '|3:description:description:9:0:::'
        '|4:parts:parts:11:1::lf.a2a.v1.Part:'
        '|5:metadata:metadata:11:0::google.protobuf.Struct:'
        '|6:extensions:extensions:9:1:::',
    ),
    (
        core_pb2.TaskPushNotificationConfig,
        '1:tenant:tenant:9:0:::|2:id:id:9:0:::|3:task_id:taskId:9:0:::'
        '|4:url:url:9:0:::|5:token:token:9:0:::'
        '|6:authentication:authentication:11:0::lf.a2a.v1.AuthenticationInfo:',
    ),
    (
        core_pb2.AuthenticationInfo,
        '1:scheme:scheme:9:0:::|2:credentials:credentials:9:0:::',
    ),
    (
        core_pb2.StreamResponse,
        '1:task:task:11:0:payload:lf.a2a.v1.Task:'
        '|2:message:message:11:0:payload:lf.a2a.v1.Message:'
        '|3:status_update:statusUpdate:11:0:payload:'
        'lf.a2a.v1.TaskStatusUpdateEvent:'
        '|4:artifact_update:artifactUpdate:11:0:payload:'
        'lf.a2a.v1.TaskArtifactUpdateEvent:',
    ),
    (
        core_pb2.TaskStatusUpdateEvent,
        '1:task_id:taskId:9:0:::|2:context_id:contextId:9:0:::'
        '|3:status:status:11:0::lf.a2a.v1.TaskStatus:'
        '|4:metadata:metadata:11:0::google.protobuf.Struct:',
    ),
    (
        core_pb2.TaskArtifactUpdateEvent,
        '1:task_id:taskId:9:0:::|2:context_id:contextId:9:0:::'
        '|3:artifact:artifact:11:0::lf.a2a.v1.Artifact:'
        '|4:append:append:8:0:::|5:last_chunk:lastChunk:8:0:::'
        '|6:metadata:metadata:11:0::google.protobuf.Struct:',
    ),
    (
        core_pb2.ListTaskPushNotificationConfigsResponse,
        '1:configs:configs:11:1::lf.a2a.v1.TaskPushNotificationConfig:'
        '|2:next_page_token:nextPageToken:9:0:::',
    ),
)


class _DuplicateJsonKeyError(Exception):
    """Internal signal raised when a JSON object contains duplicate keys."""

    def __init__(self, key: str) -> None:
        super().__init__(key)
        self.key = key


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Builds a dict from JSON object pairs, flagging duplicate keys like Parse."""
    result = dict(pairs)
    if len(result) != len(pairs):
        seen: set[str] = set()
        for key, _ in pairs:
            if key in seen:
                raise _DuplicateJsonKeyError(key)
            seen.add(key)
    return result


def _matches_descriptor(
    msg_desc: Any,
    expected: tuple[tuple[Any, ...], ...],
) -> bool:
    """Checks whether a protobuf message descriptor matches the expected layout."""
    fields = msg_desc.fields
    if len(fields) != len(expected):
        return False
    for field, spec in zip(fields, expected, strict=True):
        oneof_name = (
            field.containing_oneof.name if field.containing_oneof else None
        )
        msg_name = field.message_type.full_name if field.message_type else None
        enum_name = field.enum_type.full_name if field.enum_type else None
        actual = (
            field.number,
            field.name,
            field.json_name,
            field.type,
            field.is_repeated,
            oneof_name,
            msg_name,
            enum_name,
        )
        if actual != spec:
            return False
    return True


def _decode_field_specs(encoded: str) -> tuple[tuple[Any, ...], ...]:
    """Decodes compact field descriptor specs into tuples for _matches_descriptor."""
    specs: list[tuple[Any, ...]] = []
    for entry in encoded.split('|'):
        num, name, json_name, kind, rep, oneof, msg, enum = entry.split(':')
        specs.append(
            (
                int(num),
                name,
                json_name,
                int(kind),
                rep == '1',
                oneof or None,
                msg or None,
                enum or None,
            )
        )
    return tuple(specs)


def _check_v03_proto_schema() -> bool:
    """Verifies v0.3 protobuf descriptors match the direct serializer layout."""
    return all(
        _matches_descriptor(msg_cls.DESCRIPTOR, _decode_field_specs(spec))
        for msg_cls, spec in _V03_PROTO_SPECS
    )


def _check_core_proto_schema() -> bool:
    """Verifies v1.0 core protobuf descriptors match the direct parser layout."""
    return all(
        _matches_descriptor(msg_cls.DESCRIPTOR, _decode_field_specs(spec))
        for msg_cls, spec in _CORE_PROTO_SPECS
    )


_FAST_V03_PROTO_SCHEMA = _check_v03_proto_schema()
_FAST_CORE_PROTO_SCHEMA = _check_core_proto_schema()
_FAST_FULL_SCHEMA = _FAST_V03_PROTO_SCHEMA and _FAST_CORE_PROTO_SCHEMA


def _days_from_civil(year: int, month: int, day: int) -> int:
    """Converts a Gregorian calendar date to days since 1970-01-01."""
    adjusted_year = year - (1 if month <= _FEBRUARY else 0)
    era = adjusted_year // 400
    year_of_era = adjusted_year - era * 400
    adjusted_month = month + (9 if month <= _FEBRUARY else -3)
    day_of_year = (153 * adjusted_month + 2) // 5 + day - 1
    day_of_era = (
        year_of_era * 365 + year_of_era // 4 - year_of_era // 100 + day_of_year
    )
    return era * 146097 + day_of_era - 719468


def _try_parse_utc_rfc3339(value: str) -> tuple[int, int] | None:
    """Fast-parses canonical UTC RFC 3339 timestamps ending with 'Z'."""
    length = len(value)
    if (
        length not in _RFC3339_UTC_LENGTHS
        or value[-1] != 'Z'
        or not value.isascii()
        or value[4] != '-'
        or value[7] != '-'
        or value[10] != 'T'
        or value[13] != ':'
        or value[16] != ':'
    ):
        return None
    year_s, month_s, day_s = value[0:4], value[5:7], value[8:10]
    hour_s, minute_s, second_s = value[11:13], value[14:16], value[17:19]
    if not (
        year_s.isdigit()
        and month_s.isdigit()
        and day_s.isdigit()
        and hour_s.isdigit()
        and minute_s.isdigit()
        and second_s.isdigit()
    ):
        return None
    year, month, day = int(year_s), int(month_s), int(day_s)
    hour, minute, second = int(hour_s), int(minute_s), int(second_s)
    max_day = _DAYS_IN_MONTH[month] if 1 <= month <= _MAX_MONTH else 0
    if month == _FEBRUARY and (
        year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)
    ):
        max_day = _LEAP_FEB_DAYS
    if not (
        1 <= year <= _MAX_YEAR
        and 1 <= day <= max_day
        and 0 <= hour <= _MAX_HOUR
        and 0 <= minute <= _MAX_MINUTE_SECOND
        and 0 <= second <= _MAX_MINUTE_SECOND
    ):
        return None
    if length == _RFC3339_BASE_LEN:
        nanos = 0
    elif value[19] == '.' and value[_RFC3339_BASE_LEN:-1].isdigit():
        fraction = value[_RFC3339_BASE_LEN:-1]
        nanos = int(fraction) * _FRAC_LEN_TO_NS_SCALE[len(fraction)]
    else:
        return None
    seconds = (
        _days_from_civil(year, month, day) * 86400
        + hour * 3600
        + minute * 60
        + second
    )
    return seconds, nanos


def _check_str_value(value: Any, field_name: str) -> str:
    """Validates a ProtoJSON string scalar and rejects unpaired surrogates."""
    if type(value) is not str:
        raise ParseError(
            f'Failed to parse {field_name} field: '
            'expected string or bytes-like object.'
        )
    if not value.isascii() and _UNPAIRED_SURROGATE_PATTERN.search(value):
        raise ParseError(
            f'Failed to parse {field_name} field: Unpaired surrogate.'
        )
    return value


def _check_bool_value(value: Any, field_name: str) -> bool:
    """Validates a ProtoJSON boolean scalar strictly."""
    if type(value) is not bool:
        raise ParseError(
            f'Failed to parse {field_name} field: '
            'Expected true or false without quotes.'
        )
    return value


def _parse_str_list(value: Any, field_name: str) -> list[str]:
    """Parses a repeated string field, rejecting non-lists and null items."""
    if type(value) is not list and type(value) is not tuple:
        raise ParseError(
            f'repeated field {field_name} must be in [] which is {value}.'
        )
    result: list[str] = []
    for item in value:
        if item is None:
            raise ParseError(
                'null is not allowed to be used as an element '
                f'in a repeated field at {field_name}.'
            )
        result.append(_check_str_value(item, field_name))
    return result


def _parse_timestamp_value(
    value: Any, target: timestamp_pb2.Timestamp, field_name: str
) -> None:
    """Parses an RFC 3339 timestamp string into a protobuf Timestamp."""
    if type(value) is not str:
        raise ParseError(
            f'Failed to parse {field_name} field: '
            'expected string or bytes-like object.'
        )
    parsed = _try_parse_utc_rfc3339(value)
    if parsed is not None:
        target.seconds, target.nanos = parsed
        return
    try:
        target.FromJsonString(value)
    except ValueError as exc:
        raise ParseError(f'Failed to parse {field_name} field: {exc}.') from exc


def _parse_v03_enum(
    value: Any, by_name: dict[Any, int], field_name: str
) -> int:
    """Parses an open proto3 v0.3 enum value, ignoring unknown strings."""
    try:
        enum_val = by_name.get(value)
    except TypeError:
        enum_val = None
    if enum_val is not None:
        return enum_val
    try:
        parsed = int(value)
    except ValueError:
        if type(value) is str:
            return 0
        raise ParseError(
            f'Failed to parse {field_name} field: Invalid enum value {value!r}.'
        ) from None
    except TypeError:
        raise ParseError(
            f'Failed to parse {field_name} field: Invalid enum value {value!r}.'
        ) from None
    if _MIN_INT32 <= parsed <= _MAX_INT32:
        return parsed
    raise ParseError(
        f'Failed to parse {field_name} field: Value out of range: {parsed}.'
    )


def _decode_v03_bytes(value: Any, field_name: str) -> bytes:
    """Decodes a ProtoJSON bytes field using urlsafe_b64decode with padding."""
    if isinstance(value, str):
        encoded = value.encode('utf-8')
    elif isinstance(value, bytes):
        encoded = value
    else:
        raise ParseError(
            f'Failed to parse {field_name} field: expected bytes or string.'
        )
    try:
        return _urlsafe_b64decode(encoded + b'=' * (4 - len(encoded) % 4))
    except (binascii.Error, ValueError) as exc:
        raise ParseError(f'Failed to parse {field_name} field: {exc}.') from exc


def _require_dict(value: Any, msg_name: str) -> dict[str, Any]:
    """Ensures a JSON object value is a dict, raising ParseError otherwise."""
    if type(value) is not dict:
        raise ParseError(f'{msg_name} must be in a dict which is {value!r}.')
    return value


def _require_message_list(
    value: Any, field_name: str
) -> list[Any] | tuple[Any, ...]:
    """Validates a repeated message field list."""
    if type(value) is list or type(value) is tuple:
        return value
    raise ParseError(
        f'repeated field {field_name} must be in [] which is {value}.'
    )


def _check_not_extension_key(key: str, full_name: str) -> None:
    """Matches json_format rejecting bracketed extension keys on closed messages."""
    if key.startswith('[') and _VALID_EXTENSION_NAME.match(key):
        raise ParseError(
            f'Message type {full_name} does not have extensions at {key}.'
        )


def _serialize_value(value: struct_pb2.Value) -> Any:
    """Converts a protobuf Value directly to a Python JSON value."""
    which = value.WhichOneof('kind')
    if which == 'string_value':
        return value.string_value
    if which == 'number_value':
        number = value.number_value
        if not _isfinite(number):
            kind = 'NaN' if _isnan(number) else 'Infinity'
            raise ValueError(
                f'Fail to serialize {kind} for Value.number_value, '
                'which would parse as string_value'
            )
        return number
    if which == 'struct_value':
        return {
            k: _serialize_value(v) for k, v in value.struct_value.fields.items()
        }
    if which == 'list_value':
        return [_serialize_value(item) for item in value.list_value.values]
    if which == 'bool_value':
        return value.bool_value
    return None


def _serialize_struct(struct: struct_pb2.Struct) -> dict[str, Any]:
    """Converts a protobuf Struct directly to a Python dict."""
    return {key: _serialize_value(val) for key, val in struct.fields.items()}


def _serialize_core_file_to_v03(part: Part) -> dict[str, Any]:
    """Serializes a v1.0 raw/url Part's file payload into a v0.3 FilePart dict."""
    file_dict: dict[str, Any] = {}
    if part.media_type:
        file_dict['mimeType'] = part.media_type
    if part.filename:
        file_dict['name'] = part.filename
    if part.WhichOneof('content') == 'raw':
        # v0.3 conversions base64-encode raw bytes, ToProto.file stores that
        # base64 string as UTF-8 bytes, and MessageToDict base64-encodes again.
        return {
            'fileWithBytes': _b64encode(_b64encode(part.raw)).decode('ascii'),
            **file_dict,
        }
    return {'fileWithUri': part.url, **file_dict}


def _serialize_core_part_to_v03(part: Part) -> dict[str, Any]:
    """Serializes a v1.0 core Part directly into its v0.3 REST dict."""
    which = part.WhichOneof('content')
    metadata: dict[str, Any] | None = (
        _serialize_struct(part.metadata) if part.HasField('metadata') else None
    )
    if which == 'text':
        result: dict[str, Any] = {'text': part.text}
    elif which == 'data':
        data_val = _serialize_value(part.data)
        if type(data_val) is not dict:
            data_val = {'value': data_val}
            metadata = (
                {'data_part_compat': True}
                if metadata is None
                else {**metadata, 'data_part_compat': True}
            )
        result = {'data': {'data': data_val}}
    elif which in ('raw', 'url'):
        result = {'file': _serialize_core_file_to_v03(part)}
    else:
        raise ValueError(f'Unknown part content type: {which}')
    if metadata is not None:
        result['metadata'] = metadata
    return result


def _serialize_core_message_to_v03(msg: Message) -> dict[str, Any]:
    """Serializes a v1.0 core Message directly into its v0.3 REST dict."""
    result: dict[str, Any] = {}
    if msg.message_id:
        result['messageId'] = msg.message_id
    if msg.context_id:
        result['contextId'] = msg.context_id
    if msg.task_id:
        result['taskId'] = msg.task_id
    result['role'] = 'ROLE_USER' if msg.role == _ROLE_USER else 'ROLE_AGENT'
    if msg.parts:
        result['content'] = [_serialize_core_part_to_v03(p) for p in msg.parts]
    if msg.metadata:
        result['metadata'] = _serialize_struct(msg.metadata)
    if msg.extensions:
        result['extensions'] = list(msg.extensions)
    return result


def _serialize_v03_auth_dict(scheme: str, credentials: str) -> dict[str, Any]:
    """Builds a v0.3 AuthenticationInfo dict from scalar scheme and credentials."""
    auth_dict: dict[str, Any] = {}
    if scheme:
        auth_dict['schemes'] = [scheme]
    if credentials:
        auth_dict['credentials'] = credentials
    return auth_dict


def _serialize_core_push_config_to_v03(
    config: TaskPushNotificationConfig,
) -> dict[str, Any]:
    """Serializes a v1.0 TaskPushNotificationConfig to a v0.3 PushNotificationConfig dict."""
    result: dict[str, Any] = {}
    if config.id:
        result['id'] = config.id
    if config.url:
        result['url'] = config.url
    if config.token:
        result['token'] = config.token
    if config.HasField('authentication'):
        result['authentication'] = _serialize_v03_auth_dict(
            config.authentication.scheme, config.authentication.credentials
        )
    return result


def _serialize_send_message_request(
    request: SendMessageRequest,
) -> dict[str, Any]:
    """Serializes a v1.0 SendMessageRequest directly to a v0.3 REST dict."""
    if not _FAST_FULL_SCHEMA:
        req_v03 = conversions.to_compat_send_message_request(
            request, request_id=0
        )
        req_proto = a2a_v0_3_pb2.SendMessageRequest(
            request=proto_utils.ToProto.message(req_v03.params.message),
            configuration=proto_utils.ToProto.message_send_configuration(
                req_v03.params.configuration
            ),
            metadata=proto_utils.ToProto.metadata(req_v03.params.metadata),
        )
        return MessageToDict(req_proto)
    result: dict[str, Any] = {
        'message': _serialize_core_message_to_v03(request.message),
    }
    if request.HasField('configuration'):
        cfg = request.configuration
        cfg_dict: dict[str, Any] = {}
        if cfg.accepted_output_modes:
            cfg_dict['acceptedOutputModes'] = list(cfg.accepted_output_modes)
        if cfg.HasField('task_push_notification_config'):
            cfg_dict['pushNotification'] = _serialize_core_push_config_to_v03(
                cfg.task_push_notification_config
            )
        if cfg.HasField('history_length') and cfg.history_length:
            cfg_dict['historyLength'] = cfg.history_length
        if not cfg.return_immediately:
            cfg_dict['blocking'] = True
        result['configuration'] = cfg_dict
    if request.HasField('metadata'):
        result['metadata'] = _serialize_struct(request.metadata)
    return result


def _serialize_create_push_config_request(
    request: TaskPushNotificationConfig,
) -> dict[str, Any]:
    """Serializes a v1.0 TaskPushNotificationConfig directly to v0.3 REST dict."""
    if not _FAST_FULL_SCHEMA:
        req_v03 = (
            conversions.to_compat_create_task_push_notification_config_request(
                request, request_id=0
            )
        )
        req_proto = a2a_v0_3_pb2.CreateTaskPushNotificationConfigRequest(
            parent=f'tasks/{request.task_id}',
            config_id=req_v03.params.push_notification_config.id,
            config=proto_utils.ToProto.task_push_notification_config(
                req_v03.params
            ),
        )
        return MessageToDict(req_proto)
    push_cfg: dict[str, Any] = {}
    if request.id:
        push_cfg['id'] = request.id
    if request.url:
        push_cfg['url'] = request.url
    if request.token:
        push_cfg['token'] = request.token
    if request.HasField('authentication'):
        push_cfg['authentication'] = _serialize_v03_auth_dict(
            request.authentication.scheme, request.authentication.credentials
        )
    result: dict[str, Any] = {
        'parent': f'tasks/{request.task_id}',
        'config': {
            'name': (
                f'tasks/{request.task_id}'
                f'/pushNotificationConfigs/{request.id or "None"}'
            ),
            'pushNotificationConfig': push_cfg,
        },
    }
    if request.id:
        result['configId'] = request.id
    return result


def _populate_value(
    target: struct_pb2.Value,
    value: Any,
    depth: int,
    *,
    reject_nonfinite: bool = False,
) -> None:
    """Populates a protobuf Value directly from a parsed Python JSON value."""
    next_depth = depth + 1
    if next_depth > _MAX_PARSE_DEPTH:
        raise ParseError(
            f'Message too deep. Max recursion depth is {_MAX_PARSE_DEPTH}'
        )
    value_type = type(value)
    if value_type is str:
        target.string_value = value
    elif value_type is int or value_type is float:
        if value_type is float and not _isfinite(value) and reject_nonfinite:
            kind = 'NaN' if _isnan(value) else 'Infinity'
            raise ValueError(
                f'Fail to serialize {kind} for Value.number_value, '
                'which would parse as string_value'
            )
        try:
            target.number_value = value
        except (OverflowError, ValueError) as exc:
            raise ParseError(str(exc)) from exc
    elif value_type is dict:
        _populate_struct_fields(
            target.struct_value,
            value,
            next_depth,
            reject_nonfinite=reject_nonfinite,
        )
    elif value_type is list or value_type is tuple:
        _populate_list_value(
            target, value, next_depth, reject_nonfinite=reject_nonfinite
        )
    elif value_type is bool:
        target.bool_value = value
    elif value is None:
        target.null_value = _NULL_VALUE
    else:
        raise ParseError(f'Value {value!r} has unexpected type {value_type}.')


def _populate_list_value(
    target: struct_pb2.Value,
    value: list[Any] | tuple[Any, ...],
    depth: int,
    *,
    reject_nonfinite: bool = False,
) -> None:
    """Populates a Value.list_value field from a Python list or tuple."""
    list_value = target.list_value
    if not value:
        list_value.SetInParent()
        return
    values = list_value.values
    for item in value:
        _populate_value(
            values.add(), item, depth, reject_nonfinite=reject_nonfinite
        )


def _populate_struct_fields(
    target: struct_pb2.Struct,
    value: Any,
    depth: int,
    *,
    reject_nonfinite: bool = False,
) -> bool:
    """Populates a protobuf Struct directly; returns True if any field was set."""
    next_depth = depth + 1
    if next_depth > _MAX_PARSE_DEPTH:
        raise ParseError(
            f'Message too deep. Max recursion depth is {_MAX_PARSE_DEPTH}'
        )
    if type(value) is not dict:
        raise ParseError(f'Struct must be in a dict which is {value!r}.')
    target.Clear()
    if not value:
        return False
    fields = target.fields
    for key, item in value.items():
        if type(key) is not str:
            raise ParseError(f'Struct key must be str, got {type(key)}.')
        _populate_value(
            fields.get_or_create(key),
            item,
            next_depth,
            reject_nonfinite=reject_nonfinite,
        )
    return True


def _populate_optional_core_struct(
    target: struct_pb2.Struct, value: Any, depth: int
) -> None:
    """Populates a core Struct only when non-empty so {} leaves it unset."""
    if type(value) is not dict:
        raise ParseError(f'Struct must be in a dict which is {value!r}.')
    if value:
        _populate_struct_fields(target, value, depth, reject_nonfinite=True)


def _raise_multiple_oneof(msg_name: str, oneof_name: str) -> NoReturn:
    """Raises a ParseError for conflicting oneof fields in ProtoJSON."""
    raise ParseError(
        f'Message type "{msg_name}" should not have '
        f'multiple "{oneof_name}" oneof fields.'
    )


_DEFERRED_ERR_FROM_PROTO = 1
_DEFERRED_ERR_TO_CORE = 2
_DeferredErr = tuple[int, int, Exception]


def _pick_earlier_err(
    current: _DeferredErr | None,
    candidate: _DeferredErr | None,
) -> _DeferredErr | None:
    """Keeps the earliest deferred conversion error in stage then field order."""
    if candidate is None:
        return current
    if current is None or candidate[:2] < current[:2]:
        return candidate
    return current


def _apply_core_file_oneof(
    target: Part, file_key: str, file_value: Any
) -> _DeferredErr | None:
    """Sets the oneof field on a v1.0 core file Part, deferring conversion errors."""
    if file_key in ('fileWithUri', 'file_with_uri'):
        target.url = _check_str_value(file_value, file_key)
        return None
    raw = _decode_v03_bytes(file_value, file_key)
    try:
        text = raw.decode('utf-8')
    except UnicodeDecodeError as exc:
        return (_DEFERRED_ERR_FROM_PROTO, 0, exc)
    try:
        target.raw = _b64decode(text)
    except binascii.Error as exc:
        return (_DEFERRED_ERR_TO_CORE, 0, exc)
    return None


def _populate_core_file_part(
    target: Part,
    file_obj: dict[str, Any],
    part_meta: dict[str, Any] | None,
    depth: int,
) -> _DeferredErr | None:
    """Populates a v1.0 core file Part from a v0.3 FilePart dict."""
    if depth + 1 > _MAX_PARSE_DEPTH:
        raise ParseError(
            f'Message too deep. Max recursion depth is {_MAX_PARSE_DEPTH}'
        )
    file_set = False
    deferred: _DeferredErr | None = None
    for file_key, file_value in file_obj.items():
        if file_value is None:
            continue
        if file_key in (
            'fileWithUri',
            'file_with_uri',
            'fileWithBytes',
            'file_with_bytes',
        ):
            if file_set:
                _raise_multiple_oneof('a2a.v1.FilePart', 'file')
            file_set = True
            deferred = _apply_core_file_oneof(target, file_key, file_value)
        elif file_key in ('mimeType', 'mime_type'):
            checked = _check_str_value(file_value, file_key)
            if checked:
                target.media_type = checked
        elif file_key == 'name':
            checked = _check_str_value(file_value, 'name')
            if checked:
                target.filename = checked
        else:
            _check_not_extension_key(file_key, 'a2a.v1.FilePart')
    if not file_set:
        target.raw = b''
    if part_meta:
        _populate_optional_core_struct(target.metadata, part_meta, depth)
    return deferred


def _populate_core_data_part(
    target: Part,
    data_obj: dict[str, Any],
    part_meta: dict[str, Any] | None,
    depth: int,
) -> _DeferredErr | None:
    """Populates a v1.0 core data Part from a v0.3 DataPart dict."""
    if depth + 1 > _MAX_PARSE_DEPTH:
        raise ParseError(
            f'Message too deep. Max recursion depth is {_MAX_PARSE_DEPTH}'
        )
    data_compat = False
    if part_meta:
        remaining_meta = {
            k: v for k, v in part_meta.items() if k != 'data_part_compat'
        }
        data_compat = bool(part_meta.get('data_part_compat', False))
        if remaining_meta:
            _populate_optional_core_struct(
                target.metadata, remaining_meta, depth
            )
    inner_data = data_obj.get('data')
    inner_dict = (
        {} if inner_data is None else _require_dict(inner_data, 'Struct')
    )
    if data_compat:
        if 'value' not in inner_dict:
            return (_DEFERRED_ERR_TO_CORE, 0, KeyError('value'))
        _populate_value(
            target.data, inner_dict['value'], depth + 1, reject_nonfinite=True
        )
    elif not inner_dict:
        target.data.struct_value.SetInParent()
    else:
        _populate_struct_fields(
            target.data.struct_value,
            inner_dict,
            depth + 1,
            reject_nonfinite=True,
        )
    return None


def _finalize_core_part(
    target: Part,
    file_obj: dict[str, Any] | None,
    data_obj: dict[str, Any] | None,
    part_meta: dict[str, Any] | None,
    depth: int,
) -> _DeferredErr | None:
    """Completes non-text v1.0 core Part population after the first pass."""
    if target.WhichOneof('content') == 'text':
        if part_meta:
            _populate_optional_core_struct(target.metadata, part_meta, depth)
        return None
    if file_obj is not None:
        return _populate_core_file_part(target, file_obj, part_meta, depth)
    if data_obj is not None:
        return _populate_core_data_part(target, data_obj, part_meta, depth)
    return None


def _populate_core_part(
    target: Part, obj: dict[str, Any], depth: int
) -> _DeferredErr | None:
    """Populates a v1.0 core Part directly from a validated v0.3 Part dict."""
    if depth > _MAX_PARSE_DEPTH:
        raise ParseError(
            f'Message too deep. Max recursion depth is {_MAX_PARSE_DEPTH}'
        )
    payload_set = False
    part_meta: dict[str, Any] | None = None
    data_obj: dict[str, Any] | None = None
    file_obj: dict[str, Any] | None = None
    for key, val in obj.items():
        if val is None:
            continue
        if key in ('text', 'file', 'data'):
            if payload_set:
                _raise_multiple_oneof('a2a.v1.Part', 'part')
            payload_set = True
            if key == 'text':
                target.text = _check_str_value(val, 'text')
            elif key == 'file':
                file_obj = _require_dict(val, 'FilePart')
            else:
                data_obj = _require_dict(val, 'DataPart')
        elif key == 'metadata':
            meta_dict = _require_dict(val, 'Struct')
            part_meta = meta_dict or None
        else:
            _check_not_extension_key(key, 'a2a.v1.Part')

    if not payload_set:
        return (
            _DEFERRED_ERR_FROM_PROTO,
            0,
            ValueError(f'Unsupported part type: {a2a_v0_3_pb2.Part()}'),
        )
    return _finalize_core_part(target, file_obj, data_obj, part_meta, depth)


def _populate_core_parts(
    target: Message | Any, val: Any, field_name: str, depth: int
) -> _DeferredErr | None:
    """Populates v1.0 core Message.parts or Artifact.parts from a v0.3 list."""
    parts = target.parts
    first_err: _DeferredErr | None = None
    for item in _require_message_list(val, field_name):
        if item is None:
            raise ParseError(
                'null is not allowed to be used as an element '
                f'in a repeated field at {field_name}.'
            )
        first_err = _pick_earlier_err(
            first_err,
            _populate_core_part(
                parts.add(), _require_dict(item, 'Part'), depth + 1
            ),
        )
    return first_err


def _populate_core_message(
    target: Message, data: Any, depth: int
) -> _DeferredErr | None:
    """Populates a v1.0 core Message directly from a validated v0.3 Message dict."""
    if depth > _MAX_PARSE_DEPTH:
        raise ParseError(
            f'Message too deep. Max recursion depth is {_MAX_PARSE_DEPTH}'
        )
    obj = _require_dict(data, 'Message')
    first_err: _DeferredErr | None = None
    for key, val in obj.items():
        if val is None:
            continue
        if key in ('messageId', 'message_id'):
            target.message_id = _check_str_value(val, key)
        elif key in ('contextId', 'context_id'):
            target.context_id = _check_str_value(val, key)
        elif key in ('taskId', 'task_id'):
            target.task_id = _check_str_value(val, key)
        elif key == 'role':
            role_val = _parse_v03_enum(val, _V03_ROLE_BY_NAME, 'role')
            target.role = _ROLE_USER if role_val == _ROLE_USER else _ROLE_AGENT
        elif key == 'content':
            first_err = _populate_core_parts(target, val, 'content', depth)
        elif key == 'metadata':
            _populate_optional_core_struct(target.metadata, val, depth)
        elif key == 'extensions':
            target.extensions.extend(_parse_str_list(val, 'extensions'))
        else:
            _check_not_extension_key(key, 'a2a.v1.Message')
    if target.role != _ROLE_USER:
        target.role = _ROLE_AGENT
    return first_err


def _populate_core_task_status(
    target: Any, data: Any, depth: int
) -> _DeferredErr | None:
    """Populates a v1.0 core TaskStatus directly from a v0.3 TaskStatus dict."""
    if depth > _MAX_PARSE_DEPTH:
        raise ParseError(
            f'Message too deep. Max recursion depth is {_MAX_PARSE_DEPTH}'
        )
    obj = _require_dict(data, 'TaskStatus')
    first_err: _DeferredErr | None = None
    for key, val in obj.items():
        if val is None:
            continue
        if key == 'state':
            raw_state = _parse_v03_enum(val, _V03_TASK_STATE_BY_NAME, 'state')
            target.state = _V03_TO_CORE_TASK_STATE.get(raw_state, 0)
        elif key in ('message', 'update'):
            target.message.Clear()
            err = _populate_core_message(target.message, val, depth + 1)
            if err is not None:
                first_err = (err[0], 0, err[2])
        elif key == 'timestamp':
            _parse_timestamp_value(val, target.timestamp, 'timestamp')
        else:
            _check_not_extension_key(key, 'a2a.v1.TaskStatus')
    return first_err


def _populate_core_artifact(
    target: Any, data: Any, depth: int
) -> _DeferredErr | None:
    """Populates a v1.0 core Artifact directly from a v0.3 Artifact dict."""
    if depth > _MAX_PARSE_DEPTH:
        raise ParseError(
            f'Message too deep. Max recursion depth is {_MAX_PARSE_DEPTH}'
        )
    obj = _require_dict(data, 'Artifact')
    first_err: _DeferredErr | None = None
    for key, val in obj.items():
        if val is None:
            continue
        if key in ('artifactId', 'artifact_id'):
            target.artifact_id = _check_str_value(val, key)
        elif key == 'name':
            target.name = _check_str_value(val, 'name')
        elif key == 'description':
            target.description = _check_str_value(val, 'description')
        elif key == 'parts':
            first_err = _populate_core_parts(target, val, 'parts', depth)
        elif key == 'metadata':
            _populate_optional_core_struct(target.metadata, val, depth)
        elif key == 'extensions':
            target.extensions.extend(_parse_str_list(val, 'extensions'))
        else:
            _check_not_extension_key(key, 'a2a.v1.Artifact')
    return first_err


def _populate_core_task_artifacts(
    target: Task, val: Any, depth: int
) -> _DeferredErr | None:
    """Populates v1.0 core Task.artifacts from a v0.3 list."""
    artifacts = target.artifacts
    first_err: _DeferredErr | None = None
    for item in _require_message_list(val, 'artifacts'):
        if item is None:
            raise ParseError(
                'null is not allowed to be used as an element '
                'in a repeated field at artifacts.'
            )
        err = _populate_core_artifact(artifacts.add(), item, depth + 1)
        if err is not None:
            first_err = _pick_earlier_err(first_err, (err[0], 1, err[2]))
    return first_err


def _populate_core_task_history(
    target: Task, val: Any, depth: int
) -> _DeferredErr | None:
    """Populates v1.0 core Task.history from a v0.3 list."""
    history = target.history
    first_err: _DeferredErr | None = None
    for item in _require_message_list(val, 'history'):
        if item is None:
            raise ParseError(
                'null is not allowed to be used as an element '
                'in a repeated field at history.'
            )
        err = _populate_core_message(history.add(), item, depth + 1)
        if err is not None:
            first_err = _pick_earlier_err(first_err, (err[0], 2, err[2]))
    return first_err


def _populate_core_task(
    target: Task, data: Any, depth: int = 2
) -> Exception | None:
    """Populates a v1.0 core Task directly from a v0.3 Task dict."""
    if depth > _MAX_PARSE_DEPTH:
        raise ParseError(
            f'Message too deep. Max recursion depth is {_MAX_PARSE_DEPTH}'
        )
    obj = _require_dict(data, 'Task')
    first_err: _DeferredErr | None = None
    for key, val in obj.items():
        if val is None:
            continue
        if key == 'id':
            target.id = _check_str_value(val, 'id')
        elif key in ('contextId', 'context_id'):
            target.context_id = _check_str_value(val, key)
        elif key == 'status':
            err = _populate_core_task_status(target.status, val, depth + 1)
            if err is not None:
                first_err = _pick_earlier_err(first_err, (err[0], 0, err[2]))
        elif key == 'artifacts':
            first_err = _pick_earlier_err(
                first_err, _populate_core_task_artifacts(target, val, depth)
            )
        elif key == 'history':
            first_err = _pick_earlier_err(
                first_err, _populate_core_task_history(target, val, depth)
            )
        elif key == 'metadata':
            _populate_optional_core_struct(target.metadata, val, depth)
        else:
            _check_not_extension_key(key, 'a2a.v1.Task')
    if not target.HasField('status'):
        target.status.SetInParent()
    return first_err[2] if first_err is not None else None


def _populate_core_auth_info(
    target: TaskPushNotificationConfig, auth: dict[str, Any]
) -> None:
    """Populates v1.0 AuthenticationInfo fields from a v0.3 dict."""
    target.authentication.SetInParent()
    for auth_key, auth_value in auth.items():
        if auth_value is None:
            continue
        if auth_key == 'schemes':
            schemes = _parse_str_list(auth_value, 'schemes')
            if schemes:
                target.authentication.scheme = schemes[0]
        elif auth_key == 'credentials':
            target.authentication.credentials = _check_str_value(
                auth_value, 'credentials'
            )
        else:
            _check_not_extension_key(auth_key, 'a2a.v1.AuthenticationInfo')


def _populate_core_push_config_inner(
    target: TaskPushNotificationConfig, cfg: dict[str, Any]
) -> None:
    """Populates v1.0 PushNotificationConfig fields from a v0.3 dict."""
    for config_key, config_value in cfg.items():
        if config_value is None:
            continue
        if config_key == 'id':
            target.id = _check_str_value(config_value, 'id')
        elif config_key == 'url':
            target.url = _check_str_value(config_value, 'url')
        elif config_key == 'token':
            target.token = _check_str_value(config_value, 'token')
        elif config_key == 'authentication':
            _populate_core_auth_info(
                target, _require_dict(config_value, 'AuthenticationInfo')
            )
        else:
            _check_not_extension_key(
                config_key, 'a2a.v1.PushNotificationConfig'
            )


def _populate_core_push_config(
    target: TaskPushNotificationConfig, data: Any
) -> _DeferredErr | None:
    """Populates a v1.0 TaskPushNotificationConfig directly from a v0.3 dict."""
    obj = _require_dict(data, 'TaskPushNotificationConfig')
    name_val = ''
    for key, val in obj.items():
        if val is None:
            continue
        if key == 'name':
            name_val = _check_str_value(val, 'name')
        elif key in ('pushNotificationConfig', 'push_notification_config'):
            _populate_core_push_config_inner(
                target, _require_dict(val, 'PushNotificationConfig')
            )
        else:
            _check_not_extension_key(key, 'a2a.v1.TaskPushNotificationConfig')

    match = _TASK_PUSH_CONFIG_NAME_MATCH.match(name_val)
    if not match:
        return (
            _DEFERRED_ERR_TO_CORE,
            0,
            InvalidParamsError(
                message=f'Bad TaskPushNotificationConfig resource name {name_val}'
            ),
        )
    target.task_id = match.group(1)
    return None


def _populate_core_status_update(
    target: Any, data: Any, depth: int
) -> _DeferredErr | None:
    """Populates a v1.0 TaskStatusUpdateEvent directly from a v0.3 dict."""
    if depth > _MAX_PARSE_DEPTH:
        raise ParseError(
            f'Message too deep. Max recursion depth is {_MAX_PARSE_DEPTH}'
        )
    obj = _require_dict(data, 'TaskStatusUpdateEvent')
    first_err: _DeferredErr | None = None
    for key, val in obj.items():
        if val is None:
            continue
        if key in ('taskId', 'task_id'):
            target.task_id = _check_str_value(val, key)
        elif key in ('contextId', 'context_id'):
            target.context_id = _check_str_value(val, key)
        elif key == 'status':
            first_err = _populate_core_task_status(
                target.status, val, depth + 1
            )
        elif key == 'final':
            _check_bool_value(val, 'final')
        elif key == 'metadata':
            _populate_optional_core_struct(target.metadata, val, depth)
        else:
            _check_not_extension_key(key, 'a2a.v1.TaskStatusUpdateEvent')
    if not target.HasField('status'):
        target.status.SetInParent()
    return first_err


def _populate_core_artifact_update(
    target: Any, data: Any, depth: int
) -> _DeferredErr | None:
    """Populates a v1.0 TaskArtifactUpdateEvent directly from a v0.3 dict."""
    if depth > _MAX_PARSE_DEPTH:
        raise ParseError(
            f'Message too deep. Max recursion depth is {_MAX_PARSE_DEPTH}'
        )
    obj = _require_dict(data, 'TaskArtifactUpdateEvent')
    first_err: _DeferredErr | None = None
    for key, val in obj.items():
        if val is None:
            continue
        if key in ('taskId', 'task_id'):
            target.task_id = _check_str_value(val, key)
        elif key in ('contextId', 'context_id'):
            target.context_id = _check_str_value(val, key)
        elif key == 'artifact':
            first_err = _populate_core_artifact(target.artifact, val, depth + 1)
        elif key == 'append':
            target.append = _check_bool_value(val, 'append')
        elif key in ('lastChunk', 'last_chunk'):
            target.last_chunk = _check_bool_value(val, key)
        elif key == 'metadata':
            _populate_optional_core_struct(target.metadata, val, depth)
        else:
            _check_not_extension_key(key, 'a2a.v1.TaskArtifactUpdateEvent')
    if not target.HasField('artifact'):
        target.artifact.SetInParent()
    return first_err


def _coerce_top_level_dict(
    data: Any, msg_name: str, known_keys: tuple[str, ...]
) -> dict[str, Any] | None:
    """Matches Parse(..., ignore_unknown_fields=True) on non-dict top-level input."""
    if type(data) is dict:
        return data
    if type(data) is str:
        return {}
    if type(data) in (list, tuple):
        for item in data:
            if type(item) is not str:
                raise ParseError(
                    f'Failed to parse {item} field: '
                    'expected string or bytes-like object.'
                )
            if item in known_keys:
                raise ParseError(
                    f'Failed to parse {msg_name}: '
                    'string indices must be integers.'
                )
        return {}
    raise TypeError(f'{type(data).__name__!r} object is not iterable')


_STREAM_RESPONSE_KEYS = (
    'task',
    'message',
    'msg',
    'statusUpdate',
    'status_update',
    'artifactUpdate',
    'artifact_update',
)


def _populate_core_stream_response(
    obj: dict[str, Any],
) -> StreamResponse:
    """Populates a v1.0 StreamResponse from a validated v0.3 StreamResponse dict."""
    core_resp = StreamResponse()
    payload_set = False
    deferred: _DeferredErr | None = None
    for key, val in obj.items():
        if val is None:
            continue
        if key in _STREAM_RESPONSE_KEYS:
            if payload_set:
                _raise_multiple_oneof('a2a.v1.StreamResponse', 'payload')
            payload_set = True
            if key == 'task':
                err = _populate_core_task(core_resp.task, val, 2)
                deferred = (1, 0, err) if err is not None else None
            elif key in ('message', 'msg'):
                deferred = _populate_core_message(core_resp.message, val, 2)
            elif key in ('statusUpdate', 'status_update'):
                deferred = _populate_core_status_update(
                    core_resp.status_update, val, 2
                )
            else:
                deferred = _populate_core_artifact_update(
                    core_resp.artifact_update, val, 2
                )
        else:
            _check_not_extension_key(key, 'a2a.v1.StreamResponse')
    if not payload_set:
        raise ValueError('Unsupported StreamResponse type')
    if deferred is not None:
        raise deferred[2]
    return core_resp


def _parse_v03_stream_response_to_core(data: Any) -> StreamResponse:
    """Parses a v0.3 StreamResponse JSON value directly into a v1.0 StreamResponse."""
    if not _FAST_FULL_SCHEMA:
        event_proto = a2a_v0_3_pb2.StreamResponse()
        ParseDict(data, event_proto, ignore_unknown_fields=True)
        return conversions.to_core_stream_response(
            types_v03.SendStreamingMessageSuccessResponse(
                result=proto_utils.FromProto.stream_response(event_proto)
            )
        )
    obj = _coerce_top_level_dict(data, 'StreamResponse', _STREAM_RESPONSE_KEYS)
    if obj is None:
        raise ValueError('Unsupported StreamResponse type')
    return _populate_core_stream_response(obj)


def _parse_v03_send_message_response_to_core(
    data: Any,
) -> SendMessageResponse:
    """Parses a v0.3 SendMessageResponse dict directly into v1.0 SendMessageResponse."""
    if not _FAST_FULL_SCHEMA:
        resp_proto = a2a_v0_3_pb2.SendMessageResponse()
        ParseDict(data, resp_proto, ignore_unknown_fields=True)
        which = resp_proto.WhichOneof('payload')
        if which == 'task':
            return SendMessageResponse(
                task=conversions.to_core_task(
                    proto_utils.FromProto.task(resp_proto.task)
                )
            )
        if which == 'msg':
            return SendMessageResponse(
                message=conversions.to_core_message(
                    proto_utils.FromProto.message(resp_proto.msg)
                )
            )
        return SendMessageResponse()
    obj = _require_dict(data, 'SendMessageResponse')
    core_resp = SendMessageResponse()
    payload_set = False
    deferred: _DeferredErr | None = None
    for key, val in obj.items():
        if val is None:
            continue
        if key in ('task', 'message', 'msg'):
            if payload_set:
                _raise_multiple_oneof('a2a.v1.SendMessageResponse', 'payload')
            payload_set = True
            if key == 'task':
                err = _populate_core_task(core_resp.task, val, 2)
                deferred = (1, 0, err) if err is not None else None
            else:
                deferred = _populate_core_message(core_resp.message, val, 2)
        else:
            _check_not_extension_key(key, 'a2a.v1.SendMessageResponse')
    if deferred is not None:
        raise deferred[2]
    return core_resp


def _parse_v03_task_to_core(data: Any) -> Task:
    """Parses a v0.3 Task dict directly into a v1.0 Task."""
    if not _FAST_FULL_SCHEMA:
        resp_proto = a2a_v0_3_pb2.Task()
        ParseDict(data, resp_proto, ignore_unknown_fields=True)
        return conversions.to_core_task(proto_utils.FromProto.task(resp_proto))
    obj = _coerce_top_level_dict(
        data,
        'Task',
        (
            'id',
            'contextId',
            'context_id',
            'status',
            'artifacts',
            'history',
            'metadata',
        ),
    )
    if obj is None:
        return Task(status=core_pb2.TaskStatus())
    core_task = Task()
    deferred = _populate_core_task(core_task, obj, 1)
    if deferred is not None:
        raise deferred
    return core_task


def _parse_v03_task_push_config_to_core(
    data: Any,
) -> TaskPushNotificationConfig:
    """Parses a v0.3 TaskPushNotificationConfig dict directly into v1.0."""
    if not _FAST_FULL_SCHEMA:
        resp_proto = a2a_v0_3_pb2.TaskPushNotificationConfig()
        ParseDict(data, resp_proto, ignore_unknown_fields=True)
        return conversions.to_core_task_push_notification_config(
            proto_utils.FromProto.task_push_notification_config(resp_proto)
        )
    core_cfg = TaskPushNotificationConfig()
    deferred = _populate_core_push_config(core_cfg, data)
    if deferred is not None:
        raise deferred[2]
    return core_cfg


def _parse_v03_list_task_push_configs_to_core(
    data: Any,
) -> ListTaskPushNotificationConfigsResponse:
    """Parses v0.3 ListTaskPushNotificationConfigResponse dict directly into v1.0."""
    if not _FAST_FULL_SCHEMA:
        resp_proto = a2a_v0_3_pb2.ListTaskPushNotificationConfigResponse()
        ParseDict(data, resp_proto, ignore_unknown_fields=True)
        response = conversions.to_core_list_task_push_notification_config_response(
            proto_utils.FromProto.list_task_push_notification_config_response(
                resp_proto
            )
        )
        response.next_page_token = resp_proto.next_page_token
        return response
    obj = _require_dict(data, 'ListTaskPushNotificationConfigResponse')
    core_resp = ListTaskPushNotificationConfigsResponse()
    deferred: _DeferredErr | None = None
    for key, val in obj.items():
        if val is None:
            continue
        if key == 'configs':
            configs = core_resp.configs
            for idx, item in enumerate(_require_message_list(val, 'configs')):
                if item is None:
                    raise ParseError(
                        'null is not allowed to be used as an element '
                        'in a repeated field at configs.'
                    )
                err = _populate_core_push_config(configs.add(), item)
                if err is not None:
                    deferred = _pick_earlier_err(
                        deferred, (err[0], idx, err[2])
                    )
        elif key in ('nextPageToken', 'next_page_token'):
            core_resp.next_page_token = _check_str_value(val, key)
        else:
            _check_not_extension_key(
                key, 'a2a.v1.ListTaskPushNotificationConfigResponse'
            )
    if deferred is not None:
        raise deferred[2]
    return core_resp


def _quote_id(value: str) -> str:
    """Percent-encodes an id so it stays a single URL path segment."""
    return quote(value, safe='')


@trace_class(kind=SpanKind.CLIENT)
class CompatRestTransport(ClientTransport):
    """A backward compatible REST transport for A2A v0.3."""

    def __init__(
        self,
        httpx_client: AsyncClient,
        agent_card: AgentCard | None,
        url: str,
        subscribe_method_override: str | None = None,
        *,
        is_shared_httpx: bool = False,
    ):
        """Initializes the CompatRestTransport."""
        self.url = url.removesuffix('/')
        self.httpx_client = httpx_client
        self.agent_card = agent_card
        self.is_shared_httpx = is_shared_httpx
        self._subscribe_method_override = subscribe_method_override
        self._subscribe_auto_method_override = subscribe_method_override is None

    async def send_message(
        self,
        request: SendMessageRequest,
        *,
        context: ClientCallContext | None = None,
    ) -> SendMessageResponse:
        """Sends a non-streaming message request to the agent."""
        response_data = await self._execute_request(
            'POST',
            '/v1/message:send',
            context=context,
            json=_serialize_send_message_request(request),
        )

        response = _parse_v03_send_message_response_to_core(response_data)
        if response.HasField('task'):
            return SendMessageResponse(
                task=apply_history_length(response.task, request.configuration)
            )
        return response

    async def send_message_streaming(
        self,
        request: SendMessageRequest,
        *,
        context: ClientCallContext | None = None,
    ) -> AsyncGenerator[StreamResponse]:
        """Sends a streaming message request to the agent and yields responses as they arrive."""
        async for event in self._send_stream_request(
            'POST',
            '/v1/message:stream',
            context=context,
            json=_serialize_send_message_request(request),
        ):
            if event.HasField('task'):
                yield StreamResponse(
                    task=apply_history_length(event.task, request.configuration)
                )
            else:
                yield event

    async def get_task(
        self,
        request: GetTaskRequest,
        *,
        context: ClientCallContext | None = None,
    ) -> Task:
        """Retrieves the current state and history of a specific task."""
        params = {}
        if request.HasField('history_length'):
            params['historyLength'] = request.history_length

        response_data = await self._execute_request(
            'GET',
            f'/v1/tasks/{_quote_id(request.id)}',
            context=context,
            params=params,
        )
        # v0.3 reads history_length=0 as unlimited, so apply the v1.0
        # semantics to the task that comes back.
        return apply_history_length(
            _parse_v03_task_to_core(response_data),
            request,
        )

    async def list_tasks(
        self,
        request: ListTasksRequest,
        *,
        context: ClientCallContext | None = None,
    ) -> ListTasksResponse:
        """Retrieves tasks for an agent."""
        raise NotImplementedError(
            'ListTasks is not supported in A2A v0.3 REST.'
        )

    async def cancel_task(
        self,
        request: CancelTaskRequest,
        *,
        context: ClientCallContext | None = None,
    ) -> Task:
        """Requests the agent to cancel a specific task."""
        response_data = await self._execute_request(
            'POST',
            f'/v1/tasks/{_quote_id(request.id)}:cancel',
            context=context,
        )
        return _parse_v03_task_to_core(response_data)

    async def create_task_push_notification_config(
        self,
        request: TaskPushNotificationConfig,
        *,
        context: ClientCallContext | None = None,
    ) -> TaskPushNotificationConfig:
        """Sets or updates the push notification configuration for a specific task."""
        response_data = await self._execute_request(
            'POST',
            f'/v1/tasks/{_quote_id(request.task_id)}/pushNotificationConfigs',
            context=context,
            json=_serialize_create_push_config_request(request),
        )
        return _parse_v03_task_push_config_to_core(response_data)

    async def get_task_push_notification_config(
        self,
        request: GetTaskPushNotificationConfigRequest,
        *,
        context: ClientCallContext | None = None,
    ) -> TaskPushNotificationConfig:
        """Retrieves the push notification configuration for a specific task."""
        response_data = await self._execute_request(
            'GET',
            f'/v1/tasks/{_quote_id(request.task_id)}'
            f'/pushNotificationConfigs/{_quote_id(request.id)}',
            context=context,
        )
        return _parse_v03_task_push_config_to_core(response_data)

    async def list_task_push_notification_configs(
        self,
        request: ListTaskPushNotificationConfigsRequest,
        *,
        context: ClientCallContext | None = None,
    ) -> ListTaskPushNotificationConfigsResponse:
        """Lists push notification configurations for a specific task."""
        params: dict[str, int | str] = {}
        if request.page_size:
            params['pageSize'] = request.page_size
        if request.page_token:
            params['pageToken'] = request.page_token
        response_data = await self._execute_request(
            'GET',
            f'/v1/tasks/{_quote_id(request.task_id)}/pushNotificationConfigs',
            context=context,
            params=params or None,
        )
        return _parse_v03_list_task_push_configs_to_core(response_data)

    async def delete_task_push_notification_config(
        self,
        request: DeleteTaskPushNotificationConfigRequest,
        *,
        context: ClientCallContext | None = None,
    ) -> None:
        """Deletes the push notification configuration for a specific task."""
        http_request = self._build_request(
            'DELETE',
            f'/v1/tasks/{_quote_id(request.task_id)}'
            f'/pushNotificationConfigs/{_quote_id(request.id)}',
            context=context,
        )
        if self.httpx_client.is_closed:
            raise A2AClientError('HTTP client is closed')
        # The body is not read: v0.3 servers confirm the deletion with `{}`,
        # with 204 No Content, or with a 200 that has no body.
        with handle_http_exceptions(self._handle_http_error):
            response = await self.httpx_client.send(http_request)
            response.raise_for_status()

    async def subscribe(
        self,
        request: SubscribeToTaskRequest,
        *,
        context: ClientCallContext | None = None,
    ) -> AsyncGenerator[StreamResponse]:
        """Reconnects to get task updates.

        This method implements backward compatibility logic for the subscribe
        endpoint. It first attempts to use POST, which is the official method
        for A2A subscribe endpoint. If the server returns 405 Method Not Allowed,
        it falls back to GET and remembers this preference for future calls
        on this transport instance. If both fail with 405, it will default back
        to POST for next calls but will not retry again.
        """
        subscribe_method = self._subscribe_method_override or 'POST'
        try:
            async for event in self._send_stream_request(
                subscribe_method,
                f'/v1/tasks/{_quote_id(request.id)}:subscribe',
                context=context,
            ):
                yield event
        except A2AClientError as e:
            # Check for 405 Method Not Allowed in the cause (an HTTP status error)
            cause = e.__cause__
            if (
                isinstance(cause, HTTP_STATUS_ERROR)
                and cause.response.status_code == httpx.codes.METHOD_NOT_ALLOWED
            ):
                if self._subscribe_method_override:
                    if self._subscribe_auto_method_override:
                        self._subscribe_auto_method_override = False
                        self._subscribe_method_override = 'POST'
                    raise
                else:
                    self._subscribe_method_override = 'GET'
                    async for event in self.subscribe(request, context=context):
                        yield event
            else:
                raise

    async def get_extended_agent_card(
        self,
        request: GetExtendedAgentCardRequest,
        *,
        context: ClientCallContext | None = None,
    ) -> AgentCard:
        """Retrieves the Extended AgentCard."""
        card = self.agent_card
        if card and not card.capabilities.extended_agent_card:
            return card

        response_data = await self._execute_request(
            'GET', '/v1/card', context=context
        )
        # v0.3 servers send the card as JSON. parse_agent_card reads it like
        # the card resolver does, and still accepts a card missing required
        # fields, which only gets a warning.
        card = parse_agent_card(response_data)
        warn_on_missing_required_fields(card, 'v0.3 extended agent card')
        self.agent_card = card
        return card

    async def close(self) -> None:
        """Closes the httpx client unless it is shared."""
        if self.is_shared_httpx:
            logger.debug(
                'Cannot close a shared httpx client; only the provider '
                'that supplied it via ClientConfig.httpx_client can close it.'
            )
            return
        if self.httpx_client.is_closed:
            raise A2AClientError('HTTP client is already closed')
        try:
            await self.httpx_client.aclose()
        except Exception as e:
            raise A2AClientError(f'Failed to close HTTP client: {e}') from e

    def _handle_http_error(self, e: HTTPStatusError) -> NoReturn:
        """Handles HTTP status errors and raises the appropriate A2AError."""
        try:
            with contextlib.suppress(*STREAM_CLOSED):
                e.response.read()

            try:
                error_data = e.response.json()
            except (
                _json_decode_error,
                ValueError,
                RecursionError,
                *RESPONSE_NOT_READ,
            ):
                error_data = {}
            if not isinstance(error_data, dict):
                error_data = {}

            error_type = error_data.get('type')
            message = error_data.get('message', str(e))

            if isinstance(error_type, str):
                exception_cls = _A2A_ERROR_NAME_TO_CLS.get(error_type)
                if exception_cls:
                    raise exception_cls(message) from e
        except (_json_decode_error, ValueError):
            pass

        status_code = e.response.status_code
        if status_code == httpx.codes.NOT_FOUND:
            raise MethodNotFoundError(
                f'Resource not found: {e.request.url}'
            ) from e

        raise A2AClientError(f'HTTP Error {status_code}: {e}') from e

    def _handle_sse_error(self, sse_data: str) -> NoReturn:
        """Raises the A2A error that an error in a stream stands for."""
        try:
            error_payload = _json_loads(sse_data)
        except (_json_decode_error, RecursionError) as e:
            raise A2AClientError(sse_data) from e
        mapped = _parse_rest_error(error_payload, sse_data)
        raise mapped or A2AClientError(sse_data)

    def _raise_in_band_error(self, sse_data: str) -> None:
        """Raises the error carried by a data event, if it carries one.

        a2a-go and a2a-java send a stream error as an ordinary data event.
        This runs before the event is parsed, because a2a-java puts the text
        in ``message``, which would parse to an empty agent message.
        """
        try:
            payload = _json_loads(sse_data)
        except (_json_decode_error, RecursionError):
            return
        if isinstance(payload, dict) and payload.get('error') is not None:
            self._handle_sse_error(sse_data)

    async def _send_stream_request(
        self,
        method: str,
        path: str,
        context: ClientCallContext | None = None,
        *,
        json: dict[str, Any] | None = None,
    ) -> AsyncGenerator[StreamResponse]:
        http_kwargs = get_http_args(context)
        http_kwargs.setdefault('headers', {})
        http_kwargs['headers'][VERSION_HEADER.lower()] = PROTOCOL_VERSION_0_3
        add_legacy_extension_header(http_kwargs['headers'])

        async for sse_data in send_http_stream_request(
            self.httpx_client,
            method,
            f'{self.url}{path}',
            self._handle_http_error,
            self._handle_sse_error,
            json=json,
            **http_kwargs,
        ):
            try:
                payload = _json_loads(
                    sse_data, object_pairs_hook=_reject_duplicate_keys
                )
            except _DuplicateJsonKeyError as duplicate_err:
                try:
                    error_payload = _json_loads(sse_data)
                except (_json_decode_error, RecursionError):
                    error_payload = None
                if (
                    isinstance(error_payload, dict)
                    and error_payload.get('error') is not None
                ):
                    raise (
                        _parse_rest_error(error_payload, sse_data)
                        or A2AClientError(sse_data)
                    ) from duplicate_err
                raise ParseError(
                    f'Failed to load JSON: duplicate key {duplicate_err.key}.'
                ) from duplicate_err
            except (_json_decode_error, RecursionError) as parse_err:
                raise ParseError(
                    f'Failed to load JSON: {parse_err}.'
                ) from parse_err

            if type(payload) is dict and payload.get('error') is not None:
                self._handle_sse_error(sse_data)

            try:
                event = _parse_v03_stream_response_to_core(payload)
            except TypeError as parse_err:
                raise ParseError(
                    f'Failed to parse JSON: {parse_err}.'
                ) from parse_err
            yield event

    async def _send_request(self, request: Request) -> dict[str, Any]:
        return await send_http_request(
            self.httpx_client, request, self._handle_http_error
        )

    def _build_request(
        self,
        method: str,
        path: str,
        context: ClientCallContext | None = None,
        *,
        json: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> Request:
        http_kwargs = get_http_args(context)
        http_kwargs.setdefault('headers', {})
        http_kwargs['headers'][VERSION_HEADER.lower()] = PROTOCOL_VERSION_0_3
        add_legacy_extension_header(http_kwargs['headers'])

        return self.httpx_client.build_request(
            method,
            f'{self.url}{path}',
            json=json,
            params=params,
            **http_kwargs,
        )

    async def _execute_request(
        self,
        method: str,
        path: str,
        context: ClientCallContext | None = None,
        *,
        json: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        request = self._build_request(
            method, path, context, json=json, params=params
        )
        return await self._send_request(request)
