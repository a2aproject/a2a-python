# Copyright 2025 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Utilities for working with proto types.

This module provides helper functions for common proto type operations.
"""

import base64
import logging

from typing import TYPE_CHECKING, Any, TypeVar, TypedDict, cast

from google.api.field_behavior_pb2 import FieldBehavior, field_behavior
from google.protobuf.descriptor import FieldDescriptor
from google.protobuf.json_format import Parse, ParseDict, ParseError
from google.protobuf.message import Message as ProtobufMessage
from google.rpc import error_details_pb2

from a2a.utils._jcs import MAX_DEPTH, CanonicalizationError
from a2a.utils.errors import InvalidParamsError


if TYPE_CHECKING:
    from starlette.datastructures import QueryParams
else:
    try:
        from starlette.datastructures import QueryParams
    except ImportError:
        QueryParams = Any

from a2a.types.a2a_pb2 import (
    Message,
    SendMessageRequest,
    StreamError,
    StreamResponse,
    Task,
    TaskArtifactUpdateEvent,
    TaskMessageUpdateEvent,
    TaskStatusUpdateEvent,
)


logger = logging.getLogger(__name__)


# Define Event type locally to avoid circular imports
Event = (
    Message
    | Task
    | TaskStatusUpdateEvent
    | TaskArtifactUpdateEvent
    | TaskMessageUpdateEvent
)

_MessageT = TypeVar('_MessageT', bound=ProtobufMessage)


def parse_lenient(
    data: dict[str, Any] | str | bytes, message: _MessageT
) -> _MessageT:
    """Parses ProtoJSON into message, ignoring unrecognized fields.

    Args:
        data: A decoded JSON object, or raw ProtoJSON text/bytes.
        message: The message to parse into. Mutated in place and returned.

    Returns:
        The parsed message.

    Raises:
        ParseError: If the data is not valid ProtoJSON, including bytes that
            are not valid UTF-8 and decoded values that are not objects.
    """
    if isinstance(data, bytes):
        try:
            data = data.decode('utf-8')
        except UnicodeDecodeError as e:
            raise ParseError(f'Failed to load JSON: {e}.') from e
    if isinstance(data, str):
        return Parse(data, message, ignore_unknown_fields=True)
    # A message is a JSON object. With ignore_unknown_fields, ParseDict reads
    # an empty list as an empty message (it iterates the value as if it were
    # the object's keys), and raises TypeError for null or a number.
    if not isinstance(data, dict):
        raise ParseError(
            f'Expected a JSON object for {message.DESCRIPTOR.name}, '
            f'got {type(data).__name__}.'
        )
    return ParseDict(data, message, ignore_unknown_fields=True)


def to_stream_response(
    event: Event | TaskMessageUpdateEvent | StreamError,
) -> StreamResponse:
    """Convert internal Event to StreamResponse proto.

    Args:
        event: The event (Task, Message, TaskStatusUpdateEvent,
            TaskArtifactUpdateEvent, TaskMessageUpdateEvent or StreamError)

    Returns:
        A StreamResponse proto with the appropriate field set.
    """
    response = StreamResponse()
    if isinstance(event, Task):
        response.task.CopyFrom(event)
    elif isinstance(event, Message):
        response.message.CopyFrom(event)
    elif isinstance(event, TaskStatusUpdateEvent):
        response.status_update.CopyFrom(event)
    elif isinstance(event, TaskArtifactUpdateEvent):
        response.artifact_update.CopyFrom(event)
    elif isinstance(event, TaskMessageUpdateEvent):
        response.message_update.CopyFrom(event)
    elif isinstance(event, StreamError):
        response.error.CopyFrom(event)
    else:
        raise TypeError(f'Unsupported stream response event: {type(event)!r}')
    return response


def make_dict_serializable(value: Any) -> Any:
    """Dict pre-processing utility: converts non-serializable values to serializable form.

    Use this when you want to normalize a dictionary before dict->Struct conversion.

    Args:
        value: The value to convert.

    Returns:
        A serializable value.
    """
    if isinstance(value, str | int | float | bool) or value is None:
        return value
    if isinstance(value, dict):
        return {k: make_dict_serializable(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [make_dict_serializable(item) for item in value]
    return str(value)


def normalize_large_integers_to_strings(
    value: Any, max_safe_digits: int = 15
) -> Any:
    """Integer preprocessing utility: converts large integers to strings.

    Use this when you want to convert large integers to strings considering
    JavaScript's MAX_SAFE_INTEGER (2^53 - 1) limitation.

    Args:
        value: The value to convert.
        max_safe_digits: Maximum safe integer digits (default: 15).

    Returns:
        A normalized value.
    """
    max_safe_int = 10**max_safe_digits - 1

    def _normalize(item: Any) -> Any:
        if isinstance(item, int) and abs(item) > max_safe_int:
            return str(item)
        if isinstance(item, dict):
            return {k: _normalize(v) for k, v in item.items()}
        if isinstance(item, list | tuple):
            return [_normalize(i) for i in item]
        return item

    return _normalize(value)


def parse_string_integers_in_dict(value: Any, max_safe_digits: int = 15) -> Any:
    """String post-processing utility: converts large integer strings back to integers.

    Use this when you want to restore large integer strings to integers
    after Struct->dict conversion.

    Args:
        value: The value to convert.
        max_safe_digits: Maximum safe integer digits (default: 15).

    Returns:
        A parsed value.
    """
    if isinstance(value, dict):
        return {
            k: parse_string_integers_in_dict(v, max_safe_digits)
            for k, v in value.items()
        }
    if isinstance(value, list | tuple):
        return [
            parse_string_integers_in_dict(item, max_safe_digits)
            for item in value
        ]
    if isinstance(value, str):
        # Handle potential negative numbers.
        stripped_value = value.lstrip('-')
        if stripped_value.isdigit() and len(stripped_value) > max_safe_digits:
            return int(value)
    return value


def parse_params(params: QueryParams, message: ProtobufMessage) -> None:
    """Converts REST query parameters back into a Protobuf message.

    Handles A2A-specific pre-processing before calling ParseDict:
    - Booleans: 'true'/'false' -> True/False
    - Repeated: Supports BOTH repeated keys and comma-separated values.
    - Others: Handles string->enum/timestamp/number conversion via ParseDict.

    See Also:
        https://a2a-protocol.org/latest/specification/#115-query-parameter-naming-for-request-parameters
    """
    descriptor = message.DESCRIPTOR
    fields = {
        f.camelcase_name: cast('FieldDescriptor', f) for f in descriptor.fields
    }
    processed: dict[str, Any] = {}

    keys = params.keys()

    for k in keys:
        if k not in fields:
            continue

        field = fields[k]
        v_list = params.getlist(k)

        if field.is_repeated:
            accumulated: list[Any] = []
            for v in v_list:
                if not v:
                    continue
                if isinstance(v, str):
                    accumulated.extend([x for x in v.split(',') if x])
                else:
                    accumulated.append(v)
            processed[k] = accumulated
        else:
            # For non-repeated fields, the last one wins.
            raw_val = v_list[-1]
            if raw_val is not None:
                parsed_val: Any = raw_val
                if field.type == field.TYPE_BOOL and isinstance(raw_val, str):
                    if raw_val.lower() not in ('true', 'false'):
                        raise ParseError(
                            f'Invalid boolean query parameter {k}: expected "true" or "false".'
                        )
                    parsed_val = raw_val.lower() == 'true'
                processed[k] = parsed_val

    ParseDict(processed, message, ignore_unknown_fields=True)


class ValidationDetail(TypedDict):
    """Structured validation error detail."""

    field: str
    message: str


def _check_required_field_violation(
    msg: ProtobufMessage, field: FieldDescriptor
) -> ValidationDetail | None:
    """Check if a required field is missing or invalid."""
    val = getattr(msg, field.name)
    if (
        field.type == FieldDescriptor.TYPE_MESSAGE
        and field.message_type is not None
        and field.message_type.GetOptions().map_entry
    ):
        # Proto3 does not distinguish an absent map from an empty map, and
        # map fields such as OAuthFlow.scopes may legitimately be empty even
        # when marked REQUIRED; exempt all map_entry fields globally.
        return None
    if field.is_repeated:
        if not val:
            return ValidationDetail(
                field=field.name,
                message='Field must contain at least one element.',
            )
    elif field.has_presence:
        if not msg.HasField(field.name):
            return ValidationDetail(
                field=field.name, message='Field is required.'
            )
    elif val == field.default_value:
        return ValidationDetail(field=field.name, message='Field is required.')
    return None


def _append_nested_errors(
    errors: list[ValidationDetail],
    prefix: str,
    sub_errs: list[ValidationDetail],
) -> None:
    """Format nested validation errors and append to errors list."""
    for sub in sub_errs:
        sub_field = sub['field']
        errors.append(
            ValidationDetail(
                field=f'{prefix}.{sub_field}' if sub_field else prefix,
                message=sub['message'],
            )
        )


def _recurse_validation(
    msg: ProtobufMessage, field: FieldDescriptor
) -> list[ValidationDetail]:
    """Recurse validation for nested messages and map fields."""
    errors: list[ValidationDetail] = []
    if field.type != FieldDescriptor.TYPE_MESSAGE:
        return errors

    val = getattr(msg, field.name)
    if not field.is_repeated:
        if msg.HasField(field.name):
            sub_errs = _validate_proto_required_fields_internal(val)
            _append_nested_errors(errors, field.name, sub_errs)
    elif (
        field.message_type is not None
        and field.message_type.GetOptions().map_entry
    ):
        for k, v in val.items():
            if isinstance(v, ProtobufMessage):
                sub_errs = _validate_proto_required_fields_internal(v)
                _append_nested_errors(errors, f'{field.name}[{k}]', sub_errs)
    else:
        for i, item in enumerate(val):
            sub_errs = _validate_proto_required_fields_internal(item)
            _append_nested_errors(errors, f'{field.name}[{i}]', sub_errs)
    return errors


def _validate_proto_required_fields_internal(
    msg: ProtobufMessage,
) -> list[ValidationDetail]:
    """Internal validation that returns a list of error dictionaries."""
    desc = msg.DESCRIPTOR
    # Well-known google.protobuf types (e.g. Struct / Value / ListValue) carry
    # no google.api.field_behavior REQUIRED annotations and may be attacker-
    # controlled arbitrary JSON trees (AgentExtension.params); skipping them
    # avoids unbounded recursion on deeply nested Struct payloads.
    if desc.full_name.startswith('google.protobuf.'):
        return []
    errors: list[ValidationDetail] = []

    for raw_field in desc.fields:
        # `desc.fields` is typed as a union of the pure-Python and C-extension
        # FieldDescriptor; narrow to the canonical one for the helpers below.
        field = cast('FieldDescriptor', raw_field)
        options = field.GetOptions()
        if FieldBehavior.REQUIRED in options.Extensions[field_behavior]:  # type: ignore[index]  # ty: ignore[invalid-argument-type]
            violation = _check_required_field_violation(msg, field)
            if violation:
                errors.append(violation)
        errors.extend(_recurse_validation(msg, field))
    # A2A 1.1 lets a request carry only `artifact_updates`, so `message` is
    # no longer marked REQUIRED in the proto. Reject empty SendMessageRequests
    # here (including nested inside StreamRequest) while letting
    # artifact_updates-only requests reach validate_supported_send_fields().
    if (
        isinstance(msg, SendMessageRequest)
        and not msg.HasField('message')
        and not msg.artifact_updates
    ):
        errors.insert(
            0, ValidationDetail(field='message', message='Field is required.')
        )
    return errors


def validate_proto_required_fields(msg: ProtobufMessage) -> None:
    """Validate that all fields marked as REQUIRED are present on the proto message.

    Args:
        msg: The Protobuf message to validate.

    Raises:
        InvalidParamsError: If a required field is missing or empty.
    """
    errors = _validate_proto_required_fields_internal(msg)

    if errors:
        raise InvalidParamsError(
            message='Validation failed', data={'errors': errors}
        )


_SPEC_FIELD_PRESENCE_URL = (
    'https://a2a-protocol.org/latest/specification/'
    '#57-field-presence-and-optionality'
)


class AgentCardValidationError(ValueError):
    """Raised when an AgentCard is missing one or more REQUIRED fields."""

    def __init__(
        self, message: str, errors: list[ValidationDetail] | None = None
    ) -> None:
        super().__init__(message)
        self.errors: list[ValidationDetail] = list(errors or [])

    def __reduce__(
        self,
    ) -> tuple[
        type['AgentCardValidationError'], tuple[str, list[ValidationDetail]]
    ]:
        """Support pickling and copying with structured error details."""
        return (type(self), (str(self), self.errors))


def validate_agent_card(
    msg: ProtobufMessage, source: str = 'agent_card:'
) -> None:
    """Validate that all REQUIRED fields on an AgentCard are present and non-empty.

    Args:
        msg: The AgentCard protobuf message to validate. Objects that are not
            Protobuf messages (for example test doubles) are not checked.
        source: Context prefix included in the error message.

    Raises:
        AgentCardValidationError: If any REQUIRED field is missing or empty.
    """
    if not isinstance(msg, ProtobufMessage):
        return
    errors = _validate_proto_required_fields_internal(msg)
    if not errors:
        return
    missing = ', '.join(err['field'] for err in errors)
    raise AgentCardValidationError(
        f'{source} {msg.DESCRIPTOR.name} is not spec-compliant - '
        f'REQUIRED fields missing or empty: {missing}. '
        f'See {_SPEC_FIELD_PRESENCE_URL}',
        errors=errors,
    )


def warn_on_missing_required_fields(msg: ProtobufMessage, source: str) -> bool:
    """Log a warning if fields marked as REQUIRED are missing or empty.

    Unlike `validate_proto_required_fields`, this never raises, so it can
    surface spec violations without breaking callers that currently rely on
    non-compliant messages.

    Args:
        msg: The Protobuf message to check.
        source: Where the message was passed in, used in the log message.

    Returns:
        True if every REQUIRED field is set, False otherwise. Objects that
        are not Protobuf messages (for example test doubles) are not checked.
    """
    if not isinstance(msg, ProtobufMessage):
        return True
    errors = _validate_proto_required_fields_internal(msg)
    if not errors:
        return True
    logger.warning(
        '%s %s is not spec-compliant - REQUIRED fields missing or empty: '
        '%s. This is allowed and does not raise, but it may not verify or '
        'interoperate across SDKs and could be rejected in a future major '
        'release. See %s',
        source,
        msg.DESCRIPTOR.name,
        ', '.join(err['field'] for err in errors),
        _SPEC_FIELD_PRESENCE_URL,
    )
    return False


def validation_errors_to_bad_request(
    errors: list[ValidationDetail],
) -> error_details_pb2.BadRequest:
    """Convert validation error details to a gRPC BadRequest proto."""
    bad_request = error_details_pb2.BadRequest()
    for err in errors:
        violation = bad_request.field_violations.add()
        violation.field = err['field']
        violation.description = err['message']
    return bad_request


def bad_request_to_validation_errors(
    bad_request: error_details_pb2.BadRequest,
) -> list[ValidationDetail]:
    """Convert a gRPC BadRequest proto to validation error details."""
    return [
        ValidationDetail(field=v.field, message=v.description)
        for v in bad_request.field_violations
    ]


_INT64_FIELD_TYPES = frozenset(
    {
        FieldDescriptor.TYPE_INT64,
        FieldDescriptor.TYPE_UINT64,
        FieldDescriptor.TYPE_SINT64,
        FieldDescriptor.TYPE_FIXED64,
        FieldDescriptor.TYPE_SFIXED64,
    }
)
_STRUCT_FULL_NAME = 'google.protobuf.Struct'
_VALUE_FULL_NAME = 'google.protobuf.Value'
_LIST_VALUE_FULL_NAME = 'google.protobuf.ListValue'


def _check_canonical_depth(depth: int) -> None:
    if depth > MAX_DEPTH:
        raise CanonicalizationError(
            f'nesting exceeds the maximum depth of {MAX_DEPTH}'
        )


def _field_is_required(field: FieldDescriptor) -> bool:
    options = field.GetOptions()
    return FieldBehavior.REQUIRED in options.Extensions[field_behavior]  # type: ignore[index]  # ty: ignore[invalid-argument-type]


def _field_is_real_oneof(field: FieldDescriptor) -> bool:
    """Returns True for a real proto `oneof` (excluding synthetic proto3 optional)."""
    oneof = field.containing_oneof
    if oneof is None:
        return False
    # Proto3 `optional` fields are represented as single-field synthetic oneofs
    # named `_{field.name}`. Real oneofs never use that synthetic wrapper.
    return not (len(oneof.fields) == 1 and oneof.name == f'_{field.name}')


def _struct_to_canonical(msg: Any, depth: int) -> dict[str, Any]:
    """Converts a `google.protobuf.Struct` preserving every JSON value verbatim."""
    _check_canonical_depth(depth)
    return {
        key: _value_to_canonical(val, depth + 1)
        for key, val in msg.fields.items()
    }


def _list_value_to_canonical(msg: Any, depth: int) -> list[Any]:
    """Converts a `google.protobuf.ListValue` preserving every JSON element verbatim."""
    _check_canonical_depth(depth)
    return [_value_to_canonical(item, depth + 1) for item in msg.values]


def _value_to_canonical(msg: Any, depth: int) -> Any:
    """Converts a `google.protobuf.Value` preserving null, empty string/list/dict, and numbers."""
    kind = msg.WhichOneof('kind')
    if kind is None or kind == 'null_value':
        return None
    if kind == 'number_value':
        # Pass raw float to `_jcs.canonicalize`: casting large whole floats
        # (>= 2**53) to int would trip `_jcs`'s safe-int check instead of using
        # the IEEE 754 ECMAScript formatter.
        return float(msg.number_value)
    if kind == 'string_value':
        return str(msg.string_value)
    if kind == 'bool_value':
        return bool(msg.bool_value)
    if kind == 'struct_value':
        return _struct_to_canonical(msg.struct_value, depth)
    if kind == 'list_value':
        return _list_value_to_canonical(msg.list_value, depth)
    raise CanonicalizationError(f'Unsupported protobuf Value kind: {kind!r}')


def _scalar_to_canonical(field: FieldDescriptor, value: Any) -> Any:
    """Serializes a single protobuf scalar/enum value per ProtoJSON."""
    field_type = field.type
    if field_type == FieldDescriptor.TYPE_ENUM:
        enum_val = (
            field.enum_type.values_by_number.get(value)
            if field.enum_type is not None
            else None
        )
        return enum_val.name if enum_val is not None else int(value)
    if field_type == FieldDescriptor.TYPE_BYTES:
        return base64.b64encode(bytes(value)).decode('ascii')
    if field_type in _INT64_FIELD_TYPES:
        return str(int(value))
    if field_type in (FieldDescriptor.TYPE_DOUBLE, FieldDescriptor.TYPE_FLOAT):
        return float(value)
    if field_type == FieldDescriptor.TYPE_BOOL:
        return bool(value)
    if field_type == FieldDescriptor.TYPE_STRING:
        return str(value)
    if field_type in (
        FieldDescriptor.TYPE_INT32,
        FieldDescriptor.TYPE_UINT32,
        FieldDescriptor.TYPE_SINT32,
        FieldDescriptor.TYPE_FIXED32,
        FieldDescriptor.TYPE_SFIXED32,
    ):
        return int(value)
    raise CanonicalizationError(
        f'Unsupported protobuf field type {field_type} for field {field.full_name}'
    )


def _map_key_to_canonical(key: Any) -> str:
    if isinstance(key, bool):
        return 'true' if key else 'false'
    return str(key)


def _map_field_to_canonical(
    field: FieldDescriptor, mapping: Any, depth: int
) -> dict[str, Any]:
    _check_canonical_depth(depth)
    if field.message_type is None:
        raise CanonicalizationError(
            f'Map field {field.full_name} is missing a message descriptor'
        )
    val_field = field.message_type.fields_by_name['value']
    if val_field.type == FieldDescriptor.TYPE_MESSAGE:
        return {
            _map_key_to_canonical(k): message_to_canonical_dict(
                v, depth=depth + 1
            )
            for k, v in mapping.items()
        }
    return {
        _map_key_to_canonical(k): _scalar_to_canonical(val_field, v)
        for k, v in mapping.items()
    }


def _repeated_field_to_canonical(
    field: FieldDescriptor, items: Any, depth: int
) -> list[Any]:
    _check_canonical_depth(depth)
    if field.type == FieldDescriptor.TYPE_MESSAGE:
        return [
            message_to_canonical_dict(item, depth=depth + 1) for item in items
        ]
    return [_scalar_to_canonical(field, item) for item in items]


def _field_to_canonical(
    msg: ProtobufMessage,
    field: FieldDescriptor,
    *,
    required: bool,
    depth: int,
) -> tuple[bool, Any]:
    """Serializes one field of `msg`. Returns `(include, canonical_value)`."""
    # 1. Map fields (encoded in protobuf as repeated map_entry messages).
    if (
        field.type == FieldDescriptor.TYPE_MESSAGE
        and field.message_type is not None
        and field.message_type.GetOptions().map_entry
    ):
        mapping = getattr(msg, field.name)
        if not mapping and not required:
            return False, None
        return True, _map_field_to_canonical(field, mapping, depth + 1)

    # 2. Repeated fields (non-map).
    if field.is_repeated:
        items = getattr(msg, field.name)
        if not items and not required:
            return False, None
        return True, _repeated_field_to_canonical(field, items, depth + 1)

    # 3. Singular sub-message fields (including `oneof` message arms).
    # Singular messages always carry explicit presence in proto3; emit if and
    # only if present (`HasField`), preserving `{}` when explicitly set without
    # fabricating `{}` for absent messages.
    if field.type == FieldDescriptor.TYPE_MESSAGE:
        if not msg.HasField(field.name):
            return False, None
        return True, message_to_canonical_dict(
            getattr(msg, field.name), depth=depth + 1
        )

    # 4. Singular scalar/enum fields with explicit presence (`proto3 optional`
    # or scalar `oneof` arm).
    if field.has_presence:
        if not msg.HasField(field.name):
            return False, None
        return True, _scalar_to_canonical(field, getattr(msg, field.name))

    # 5. Singular implicit-presence scalar/enum fields.
    val = getattr(msg, field.name)
    if val != field.default_value or required:
        return True, _scalar_to_canonical(field, val)
    return False, None


def message_to_canonical_dict(
    msg: ProtobufMessage,
    *,
    depth: int = 1,
    skip_fields: frozenset[str] = frozenset(),
) -> Any:
    """Converts a Protobuf message into a schema-aware JSON value per A2A §8.4.1.

    Rules enforced:
    - `google.protobuf.Struct` / `Value` / `ListValue` preserve all JSON values
      verbatim (`null`, `""`, `[]`, `{}`, `0`, `false`, numbers, strings).
    - `REQUIRED` fields with implicit presence (scalars, repeated, map) are
      always emitted even when at their default value (`""`, `[]`, `{}`).
    - Explicit-presence fields (`proto3 optional` scalars, singular messages,
      and selected `oneof` arms) are emitted if and only if `HasField` is True,
      preserving empty messages (`{}`) and default scalars (`""`, `false`).
    - Non-empty `map` and `repeated` fields preserve every entry/element
      verbatim, including `{}` message values (`{"bearer": {}}`, `[{}]`) and
      `""` string values (`scopes={"read": ""}`).
    - Non-`REQUIRED` implicit-presence fields at their default value (and empty
      non-`REQUIRED` repeated/map fields) are omitted.
    """
    full_name = msg.DESCRIPTOR.full_name
    if full_name == _STRUCT_FULL_NAME:
        return _struct_to_canonical(msg, depth)
    if full_name == _VALUE_FULL_NAME:
        return _value_to_canonical(msg, depth)
    if full_name == _LIST_VALUE_FULL_NAME:
        return _list_value_to_canonical(msg, depth)
    if full_name.startswith('google.protobuf.'):
        raise CanonicalizationError(
            f'Unsupported well-known protobuf type for canonicalization: {full_name}'
        )

    _check_canonical_depth(depth)
    result: dict[str, Any] = {}

    for raw_field in msg.DESCRIPTOR.fields:
        field = cast('FieldDescriptor', raw_field)
        if field.name in skip_fields:
            continue
        required = _field_is_required(field) and not _field_is_real_oneof(field)
        include, value = _field_to_canonical(
            msg, field, required=required, depth=depth
        )
        if include:
            result[field.json_name] = value

    return result
