"""Unified helper functions for creating and handling A2A types."""

import math
import uuid

from collections.abc import Sequence
from typing import Any

from google.protobuf import struct_pb2
from google.protobuf.json_format import ParseError

from a2a.types.a2a_pb2 import (
    Artifact,
    Message,
    Part,
    Role,
    StreamResponse,
    Task,
    TaskArtifactUpdateEvent,
    TaskState,
    TaskStatus,
    TaskStatusUpdateEvent,
)


# --- Message Helpers ---


def new_message(
    parts: list[Part],
    context_id: str | None = None,
    task_id: str | None = None,
    role: Role = Role.ROLE_AGENT,
) -> Message:
    """Creates a new message containing a list of Parts."""
    return Message(
        role=role,
        parts=parts,
        message_id=str(uuid.uuid4()),
        task_id=task_id,
        context_id=context_id,
    )


def new_text_message(
    text: str,
    media_type: str | None = None,
    context_id: str | None = None,
    task_id: str | None = None,
    role: Role = Role.ROLE_AGENT,
) -> Message:
    """Creates a new message containing a single text Part."""
    return new_message(
        parts=[new_text_part(text, media_type=media_type)],
        context_id=context_id,
        task_id=task_id,
        role=role,
    )


def get_message_text(message: Message, delimiter: str = '\n') -> str:
    """Extracts and joins all text content from a Message's parts."""
    return delimiter.join(get_text_parts(message.parts))


def new_data_message(
    data: Any,
    media_type: str | None = None,
    context_id: str | None = None,
    task_id: str | None = None,
    role: Role = Role.ROLE_AGENT,
) -> Message:
    """Creates a new message containing a single data Part.

    Args:
        data: JSON-serializable data to embed (dict, list, str, etc.).
        media_type: Optional MIME type of the part content (e.g., "text/plain", "application/json", "image/png").
        context_id: Optional context ID.
        task_id: Optional task ID.
        role: The role of the message sender (default: ROLE_AGENT).

    Returns:
        A Message with a single data Part.
    """
    return new_message(
        parts=[new_data_part(data, media_type=media_type)],
        context_id=context_id,
        task_id=task_id,
        role=role,
    )


def new_raw_message(  # noqa: PLR0913
    raw: bytes,
    media_type: str | None = None,
    filename: str | None = None,
    context_id: str | None = None,
    task_id: str | None = None,
    role: Role = Role.ROLE_AGENT,
) -> Message:
    """Creates a new message containing a single raw bytes Part.

    Args:
        raw: The raw bytes content.
        media_type: Optional MIME type (e.g. 'image/png').
        filename: Optional filename.
        context_id: Optional context ID.
        task_id: Optional task ID.
        role: The role of the message sender (default: ROLE_AGENT).

    Returns:
        A Message with a single raw Part.
    """
    return new_message(
        parts=[new_raw_part(raw, media_type=media_type, filename=filename)],
        context_id=context_id,
        task_id=task_id,
        role=role,
    )


def new_url_message(  # noqa: PLR0913
    url: str,
    media_type: str | None = None,
    filename: str | None = None,
    context_id: str | None = None,
    task_id: str | None = None,
    role: Role = Role.ROLE_AGENT,
) -> Message:
    """Creates a new message containing a single URL Part.

    Args:
        url: The URL pointing to the file content.
        media_type: Optional MIME type (e.g. 'image/png').
        filename: Optional filename.
        context_id: Optional context ID.
        task_id: Optional task ID.
        role: The role of the message sender (default: ROLE_AGENT).

    Returns:
        A Message with a single URL Part.
    """
    return new_message(
        parts=[new_url_part(url, media_type=media_type, filename=filename)],
        context_id=context_id,
        task_id=task_id,
        role=role,
    )


# --- Artifact Helpers ---


def new_artifact(
    parts: list[Part],
    name: str,
    description: str | None = None,
    artifact_id: str | None = None,
) -> Artifact:
    """Creates a new Artifact object."""
    return Artifact(
        artifact_id=artifact_id or str(uuid.uuid4()),
        parts=parts,
        name=name,
        description=description,
    )


def new_text_artifact(
    name: str,
    text: str,
    media_type: str | None = None,
    description: str | None = None,
    artifact_id: str | None = None,
) -> Artifact:
    """Creates a new Artifact object containing only a single text Part."""
    return new_artifact(
        [new_text_part(text, media_type=media_type)],
        name,
        description,
        artifact_id=artifact_id,
    )


def new_data_artifact(
    name: str,
    data: Any,
    media_type: str | None = None,
    description: str | None = None,
    artifact_id: str | None = None,
) -> Artifact:
    """Creates a new Artifact object containing only a single data Part.

    Args:
        name: The name of the artifact.
        data: JSON-serializable data to embed (dict, list, str, etc.).
        media_type: Optional MIME type of the part content (e.g., "text/plain", "application/json", "image/png").
        description: Optional description.
        artifact_id: Optional artifact ID (auto-generated if not provided).

    Returns:
        An Artifact with a single data Part.
    """
    return new_artifact(
        [new_data_part(data, media_type=media_type)],
        name,
        description,
        artifact_id=artifact_id,
    )


def new_raw_artifact(  # noqa: PLR0913
    name: str,
    raw: bytes,
    media_type: str | None = None,
    filename: str | None = None,
    description: str | None = None,
    artifact_id: str | None = None,
) -> Artifact:
    """Creates a new Artifact object containing only a single raw bytes Part.

    Args:
        name: The name of the artifact.
        raw: The raw bytes content.
        media_type: Optional MIME type (e.g. 'image/png').
        filename: Optional filename.
        description: Optional description.
        artifact_id: Optional artifact ID (auto-generated if not provided).

    Returns:
        An Artifact with a single raw Part.
    """
    return new_artifact(
        [new_raw_part(raw, media_type=media_type, filename=filename)],
        name,
        description,
        artifact_id=artifact_id,
    )


def new_url_artifact(  # noqa: PLR0913
    name: str,
    url: str,
    media_type: str | None = None,
    filename: str | None = None,
    description: str | None = None,
    artifact_id: str | None = None,
) -> Artifact:
    """Creates a new Artifact object containing only a single URL Part.

    Args:
        name: The name of the artifact.
        url: The URL pointing to the file content.
        media_type: Optional MIME type (e.g. 'image/png').
        filename: Optional filename.
        description: Optional description.
        artifact_id: Optional artifact ID (auto-generated if not provided).

    Returns:
        An Artifact with a single URL Part.
    """
    return new_artifact(
        [new_url_part(url, media_type=media_type, filename=filename)],
        name,
        description,
        artifact_id=artifact_id,
    )


def get_artifact_text(artifact: Artifact, delimiter: str = '\n') -> str:
    """Extracts and joins all text content from an Artifact's parts."""
    return delimiter.join(get_text_parts(artifact.parts))


# --- Task Helpers ---


def new_task_from_user_message(user_message: Message) -> Task:
    """Creates a new Task object from an initial user message."""
    if user_message.role != Role.ROLE_USER:
        raise ValueError('Message must be from a user')
    if not user_message.parts:
        raise ValueError('Message parts cannot be empty')
    for part in user_message.parts:
        if part.HasField('text') and not part.text:
            raise ValueError('Message.text cannot be empty')

    return Task(
        status=TaskStatus(state=TaskState.TASK_STATE_SUBMITTED),
        id=user_message.task_id or str(uuid.uuid4()),
        context_id=user_message.context_id or str(uuid.uuid4()),
        history=[user_message],
    )


def new_task(
    task_id: str,
    context_id: str,
    state: TaskState,
    artifacts: list[Artifact] | None = None,
    history: list[Message] | None = None,
) -> Task:
    """Creates a Task object with a specified status."""
    if history is None:
        history = []
    if artifacts is None:
        artifacts = []

    return Task(
        status=TaskStatus(state=state),
        id=task_id,
        context_id=context_id,
        artifacts=artifacts,
        history=history,
    )


# --- Part Helpers ---

_MAX_VALUE_RECURSION_DEPTH = 100
_NULL_VALUE = struct_pb2.NULL_VALUE
_isfinite = math.isfinite
_isnan = math.isnan


def _check_container_depth(depth: int, is_non_empty: bool) -> int:
    """Validates nesting depth before populating a Struct or ListValue."""
    next_depth = depth + 2
    if depth >= _MAX_VALUE_RECURSION_DEPTH or (
        is_non_empty and next_depth > _MAX_VALUE_RECURSION_DEPTH
    ):
        raise ParseError(
            'Message too deep. '
            f'Max recursion depth is {_MAX_VALUE_RECURSION_DEPTH}'
        )
    return next_depth


def _populate_struct(
    data: dict[Any, Any],
    target: struct_pb2.Value,
    depth: int,
) -> None:
    next_depth = _check_container_depth(depth, bool(data))
    struct_msg = target.struct_value
    struct_msg.SetInParent()
    fields = struct_msg.fields
    for key, item in data.items():
        _populate_value(item, fields.get_or_create(key), next_depth)


def _populate_list(
    data: list[Any] | tuple[Any, ...],
    target: struct_pb2.Value,
    depth: int,
) -> None:
    next_depth = _check_container_depth(depth, bool(data))
    list_msg = target.list_value
    list_msg.SetInParent()
    values = list_msg.values
    for item in data:
        _populate_value(item, values.add(), next_depth)


def _populate_value_slow(
    data: Any,
    target: struct_pb2.Value,
    depth: int,
) -> None:
    if data is None:
        target.null_value = _NULL_VALUE
    elif isinstance(data, dict):
        next_depth = _check_container_depth(depth, bool(data))
        struct_msg = target.struct_value
        struct_msg.SetInParent()
        fields = struct_msg.fields
        for key in data:
            _populate_value(data[key], fields.get_or_create(key), next_depth)
    elif isinstance(data, (list, tuple)):
        _populate_list(data, target, depth)
    elif isinstance(data, bool):
        target.bool_value = data
    elif isinstance(data, str):
        target.string_value = data
    elif isinstance(data, (int, float)):
        target.number_value = data
    else:
        raise ParseError(
            f'Value {data} has unexpected type {type(data)} at Value'
        )


def _populate_value(
    data: Any,
    target: struct_pb2.Value,
    depth: int,
) -> None:
    """Populates a ``google.protobuf.Value`` directly from a Python JSON value."""
    if depth > _MAX_VALUE_RECURSION_DEPTH:
        raise ParseError(
            'Message too deep. '
            f'Max recursion depth is {_MAX_VALUE_RECURSION_DEPTH}'
        )
    value_type = type(data)
    if value_type is str:
        target.string_value = data
        return
    if value_type is int or value_type is float:
        target.number_value = data
        return
    if value_type is bool:
        target.bool_value = data
        return
    if value_type is dict:
        _populate_struct(data, target, depth)
        return
    if value_type is list or value_type is tuple:
        _populate_list(data, target, depth)
        return
    if data is None:
        target.null_value = _NULL_VALUE
        return
    _populate_value_slow(data, target, depth)


def _value_to_python(value: struct_pb2.Value) -> Any:
    """Converts a ``google.protobuf.Value`` directly to a Python JSON value."""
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
    if which == 'bool_value':
        return value.bool_value
    if which == 'struct_value':
        fields = value.struct_value.fields
        return {key: _value_to_python(fields[key]) for key in fields}
    if which == 'list_value':
        return [_value_to_python(item) for item in value.list_value.values]
    return None


def new_text_part(
    text: str,
    media_type: str | None = None,
) -> Part:
    """Creates a Part with text content.

    Args:
        text: The text content.
        media_type: Optional MIME type (e.g. 'text/plain', 'text/markdown').

    Returns:
        A Part with the text field set.
    """
    return Part(text=text, media_type=media_type or '')


def new_data_part(
    data: Any,
    media_type: str | None = None,
) -> Part:
    """Creates a Part with structured data (google.protobuf.Value).

    Note:
        ``google.protobuf.Value`` stores every number as a double, so whole
        numbers lose their integer type here and are read back as floats
        (``4326`` becomes ``4326.0``). See ``get_data_parts``.

    Args:
        data: JSON-serializable data to embed (dict, list, str, etc.).
        media_type: Optional MIME type of the part content (e.g., "text/plain", "application/json", "image/png").

    Returns:
        A Part with the data field set.
    """
    part = Part(media_type=media_type or '')
    _populate_value(data, part.data, 1)
    return part


def new_raw_part(
    raw: bytes,
    media_type: str | None = None,
    filename: str | None = None,
) -> Part:
    """Creates a Part with raw bytes content.

    Args:
        raw: The raw bytes content.
        media_type: Optional MIME type (e.g. 'image/png').
        filename: Optional filename.

    Returns:
        A Part with the raw field set.
    """
    return Part(
        raw=raw,
        media_type=media_type or '',
        filename=filename or '',
    )


def new_url_part(
    url: str,
    media_type: str | None = None,
    filename: str | None = None,
) -> Part:
    """Creates a Part with a URL pointing to file content.

    Args:
        url: The URL to the file content.
        media_type: Optional MIME type (e.g. 'image/png').
        filename: Optional filename.

    Returns:
        A Part with the url field set.
    """
    return Part(
        url=url,
        media_type=media_type or '',
        filename=filename or '',
    )


def get_text_parts(parts: Sequence[Part]) -> list[str]:
    """Extracts text content from all text Parts."""
    return [part.text for part in parts if part.HasField('text')]


def get_data_parts(parts: Sequence[Part]) -> list[Any]:
    """Extracts structured data from all data Parts.

    Each returned element is the Python object obtained by converting
    the ``google.protobuf.Value`` to its ProtoJSON Python value.

    Note:
        Whole numbers come back as floats (``4326`` becomes ``4326.0``)
        because ``google.protobuf.Value`` stores numbers as doubles. For
        fields you model as integers, narrow floats with ``is_integer()``.

    Args:
        parts: A sequence of ``Part`` objects.

    Returns:
        A list of deserialized Python objects from any data Parts found.
    """
    return [
        _value_to_python(part.data) for part in parts if part.HasField('data')
    ]


def get_raw_parts(parts: Sequence[Part]) -> list[bytes]:
    """Extracts raw bytes content from all raw Parts.

    Args:
        parts: A sequence of ``Part`` objects.

    Returns:
        A list of ``bytes`` from any raw Parts found.
    """
    return [part.raw for part in parts if part.HasField('raw')]


def get_url_parts(parts: Sequence[Part]) -> list[str]:
    """Extracts URL strings from all URL Parts.

    Args:
        parts: A sequence of ``Part`` objects.

    Returns:
        A list of URL strings from any URL Parts found.
    """
    return [part.url for part in parts if part.HasField('url')]


# --- Event & Stream Helpers ---


def new_text_status_update_event(
    task_id: str,
    context_id: str,
    state: TaskState,
    text: str,
) -> TaskStatusUpdateEvent:
    """Creates a TaskStatusUpdateEvent with a single text message."""
    return TaskStatusUpdateEvent(
        task_id=task_id,
        context_id=context_id,
        status=TaskStatus(
            state=state,
            message=new_text_message(
                text=text,
                role=Role.ROLE_AGENT,
                context_id=context_id,
                task_id=task_id,
            ),
        ),
    )


def new_text_artifact_update_event(  # noqa: PLR0913
    task_id: str,
    context_id: str,
    name: str,
    text: str,
    append: bool = False,
    last_chunk: bool = False,
    artifact_id: str | None = None,
) -> TaskArtifactUpdateEvent:
    """Creates a TaskArtifactUpdateEvent with a single text artifact."""
    return TaskArtifactUpdateEvent(
        task_id=task_id,
        context_id=context_id,
        artifact=new_text_artifact(
            name=name, text=text, artifact_id=artifact_id
        ),
        append=append,
        last_chunk=last_chunk,
    )


def new_data_artifact_update_event(  # noqa: PLR0913
    task_id: str,
    context_id: str,
    name: str,
    data: Any,
    media_type: str | None = None,
    append: bool = False,
    last_chunk: bool = False,
    artifact_id: str | None = None,
) -> TaskArtifactUpdateEvent:
    """Creates a TaskArtifactUpdateEvent with a single data artifact.

    Args:
        task_id: The task ID.
        context_id: The context ID.
        name: The name of the artifact.
        data: JSON-serializable data to embed (dict, list, str, etc.).
        media_type: Optional MIME type of the part content.
        append: Whether to append to the existing artifact.
        last_chunk: Whether this is the last chunk.
        artifact_id: Optional artifact ID (auto-generated if not provided).

    Returns:
        A TaskArtifactUpdateEvent with a single data artifact.
    """
    return TaskArtifactUpdateEvent(
        task_id=task_id,
        context_id=context_id,
        artifact=new_data_artifact(
            name=name,
            data=data,
            media_type=media_type,
            artifact_id=artifact_id,
        ),
        append=append,
        last_chunk=last_chunk,
    )


def new_raw_artifact_update_event(  # noqa: PLR0913
    task_id: str,
    context_id: str,
    name: str,
    raw: bytes,
    media_type: str | None = None,
    filename: str | None = None,
    append: bool = False,
    last_chunk: bool = False,
    artifact_id: str | None = None,
) -> TaskArtifactUpdateEvent:
    """Creates a TaskArtifactUpdateEvent with a single raw bytes artifact.

    Args:
        task_id: The task ID.
        context_id: The context ID.
        name: The name of the artifact.
        raw: The raw bytes content.
        media_type: Optional MIME type (e.g. 'image/png').
        filename: Optional filename.
        append: Whether to append to the existing artifact.
        last_chunk: Whether this is the last chunk.
        artifact_id: Optional artifact ID (auto-generated if not provided).

    Returns:
        A TaskArtifactUpdateEvent with a single raw artifact.
    """
    return TaskArtifactUpdateEvent(
        task_id=task_id,
        context_id=context_id,
        artifact=new_raw_artifact(
            name=name,
            raw=raw,
            media_type=media_type,
            filename=filename,
            artifact_id=artifact_id,
        ),
        append=append,
        last_chunk=last_chunk,
    )


def new_url_artifact_update_event(  # noqa: PLR0913
    task_id: str,
    context_id: str,
    name: str,
    url: str,
    media_type: str | None = None,
    filename: str | None = None,
    append: bool = False,
    last_chunk: bool = False,
    artifact_id: str | None = None,
) -> TaskArtifactUpdateEvent:
    """Creates a TaskArtifactUpdateEvent with a single URL artifact.

    Args:
        task_id: The task ID.
        context_id: The context ID.
        name: The name of the artifact.
        url: The URL pointing to the file content.
        media_type: Optional MIME type (e.g. 'image/png').
        filename: Optional filename.
        append: Whether to append to the existing artifact.
        last_chunk: Whether this is the last chunk.
        artifact_id: Optional artifact ID (auto-generated if not provided).

    Returns:
        A TaskArtifactUpdateEvent with a single URL artifact.
    """
    return TaskArtifactUpdateEvent(
        task_id=task_id,
        context_id=context_id,
        artifact=new_url_artifact(
            name=name,
            url=url,
            media_type=media_type,
            filename=filename,
            artifact_id=artifact_id,
        ),
        append=append,
        last_chunk=last_chunk,
    )


def get_stream_response_text(
    response: StreamResponse, delimiter: str = '\n'
) -> str:
    """Extracts text content from a StreamResponse."""
    if response.HasField('message'):
        return get_message_text(response.message, delimiter)
    if response.HasField('task'):
        texts = [
            get_artifact_text(a, delimiter) for a in response.task.artifacts
        ]
        return delimiter.join(t for t in texts if t)
    if response.HasField('status_update'):
        if response.status_update.status.HasField('message'):
            return get_message_text(
                response.status_update.status.message, delimiter
            )
        return ''
    if response.HasField('artifact_update'):
        return get_artifact_text(response.artifact_update.artifact, delimiter)
    return ''
