import base64
import logging
import math

from typing import Any

from google.protobuf import struct_pb2
from google.protobuf.json_format import ParseDict, ParseError

from a2a.compat.v0_3 import types as types_v03
from a2a.compat.v0_3.versions import is_legacy_version
from a2a.types import a2a_pb2 as pb2_v10
from a2a.utils import constants, errors


logger = logging.getLogger(__name__)

_isfinite = math.isfinite
_b64decode = base64.b64decode
_b64encode = base64.b64encode
# Match ParseDict's default max_recursion_depth=100 (2 frames per Struct/Value
# or ListValue/Value nesting level).
_MAX_STRUCT_DEPTH = 50


_COMPAT_TO_CORE_TASK_STATE: dict[types_v03.TaskState, Any] = {
    types_v03.TaskState.unknown: pb2_v10.TaskState.TASK_STATE_UNSPECIFIED,
    types_v03.TaskState.submitted: pb2_v10.TaskState.TASK_STATE_SUBMITTED,
    types_v03.TaskState.working: pb2_v10.TaskState.TASK_STATE_WORKING,
    types_v03.TaskState.completed: pb2_v10.TaskState.TASK_STATE_COMPLETED,
    types_v03.TaskState.failed: pb2_v10.TaskState.TASK_STATE_FAILED,
    types_v03.TaskState.canceled: pb2_v10.TaskState.TASK_STATE_CANCELED,
    types_v03.TaskState.input_required: pb2_v10.TaskState.TASK_STATE_INPUT_REQUIRED,
    types_v03.TaskState.rejected: pb2_v10.TaskState.TASK_STATE_REJECTED,
    types_v03.TaskState.auth_required: pb2_v10.TaskState.TASK_STATE_AUTH_REQUIRED,
}

_CORE_TO_COMPAT_TASK_STATE: dict[Any, types_v03.TaskState] = {
    v: k for k, v in _COMPAT_TO_CORE_TASK_STATE.items()
}


def _populate_value_slow(dst: struct_pb2.Value, value: Any, depth: int) -> None:
    """Populate a protobuf Value for built-in and subclassed types."""
    if depth >= _MAX_STRUCT_DEPTH:
        raise ParseError('Message too deep. Max recursion depth is 100')
    if isinstance(value, str):
        dst.string_value = value
    elif isinstance(value, bool):
        dst.bool_value = value
    elif isinstance(value, (int, float)):
        dst.number_value = value
    elif value is None:
        dst.null_value = struct_pb2.NULL_VALUE
    elif isinstance(value, dict):
        _populate_struct_fields(dst.struct_value, value, depth + 1)
    elif isinstance(value, (list, tuple)):
        list_value = dst.list_value
        if not value:
            list_value.SetInParent()
        else:
            values = list_value.values
            next_depth = depth + 1
            for item in value:
                _populate_value(values.add(), item, next_depth)
    else:
        raise ParseError(f'Value {value!r} has unexpected type {type(value)}.')


def _populate_value(dst: struct_pb2.Value, value: Any, depth: int = 0) -> None:
    """Populate a protobuf Value directly without json_format reflection."""
    if depth >= _MAX_STRUCT_DEPTH:
        raise ParseError('Message too deep. Max recursion depth is 100')
    t = type(value)
    if t is str:
        dst.string_value = value
    elif t is int or t is float:
        dst.number_value = value
    elif t is dict:
        _populate_struct_fields(dst.struct_value, value, depth + 1)
    elif t is list:
        list_value = dst.list_value
        if not value:
            list_value.SetInParent()
        else:
            values = list_value.values
            next_depth = depth + 1
            for item in value:
                _populate_value(values.add(), item, next_depth)
    elif t is bool:
        dst.bool_value = value
    elif value is None:
        dst.null_value = struct_pb2.NULL_VALUE
    else:
        _populate_value_slow(dst, value, depth)


def _populate_struct_fields(
    dst: struct_pb2.Struct, value: Any, depth: int = 0
) -> None:
    """Populate a protobuf Struct directly from a Python dict."""
    if depth >= _MAX_STRUCT_DEPTH:
        raise ParseError('Message too deep. Max recursion depth is 100')
    if type(value) is not dict and not isinstance(value, dict):
        raise ParseError(f'Struct must be in a dict which is {value!r}.')
    fields = dst.fields
    if not value:
        dst.Clear()
        return
    for key, item in value.items():
        if type(key) is not str and not isinstance(key, str):
            raise TypeError('bad argument type for built-in operation')
        _populate_value(fields.get_or_create(key), item, depth)


def _value_to_py(val: struct_pb2.Value) -> Any:
    """Convert a protobuf Value directly to a Python JSON-compatible value."""
    kind = val.WhichOneof('kind')
    if kind == 'string_value':
        return val.string_value
    if kind == 'number_value':
        num = val.number_value
        if not _isfinite(num):
            if math.isnan(num):
                raise ValueError(
                    'Fail to serialize NaN for Value.number_value, '
                    'which would parse as string_value'
                )
            raise ValueError(
                'Fail to serialize Infinity for Value.number_value, '
                'which would parse as string_value'
            )
        return num
    if kind == 'struct_value':
        return _struct_to_dict(val.struct_value)
    if kind == 'list_value':
        return [_value_to_py(item) for item in val.list_value.values]
    if kind == 'bool_value':
        return val.bool_value
    return None


def _struct_to_dict(struct_msg: struct_pb2.Struct) -> dict[str, Any]:
    """Convert a protobuf Struct directly to a Python dict."""
    fields = struct_msg.fields
    if not fields:
        return {}
    return {key: _value_to_py(fields[key]) for key in fields}


def _populate_core_file_part(
    core_part: pb2_v10.Part, file_part: types_v03.FilePart
) -> None:
    """Populate a v1.0 Part protobuf from a v0.3 FilePart."""
    file_obj = file_part.file
    if isinstance(file_obj, types_v03.FileWithBytes):
        core_part.raw = _b64decode(file_obj.bytes)
        if file_obj.mime_type:
            core_part.media_type = file_obj.mime_type
        if file_obj.name:
            core_part.filename = file_obj.name
    elif isinstance(file_obj, types_v03.FileWithUri):
        core_part.url = file_obj.uri
        if file_obj.mime_type:
            core_part.media_type = file_obj.mime_type
        if file_obj.name:
            core_part.filename = file_obj.name

    if file_part.metadata is not None:
        _populate_struct_fields(core_part.metadata, file_part.metadata)


def _populate_core_part_from_root(core_part: pb2_v10.Part, root: Any) -> None:
    """Populate an existing v1.0 Part protobuf from a v0.3 Part root model."""
    if isinstance(root, types_v03.TextPart):
        core_part.text = root.text
        if root.metadata is not None:
            _populate_struct_fields(core_part.metadata, root.metadata)

    elif isinstance(root, types_v03.DataPart):
        if root.metadata is None:
            data_part_compat = False
        else:
            meta = dict(root.metadata)
            data_part_compat = meta.pop('data_part_compat', False)
            if meta:
                _populate_struct_fields(core_part.metadata, meta)

        if data_part_compat:
            _populate_value(core_part.data, root.data['value'])
        else:
            _populate_struct_fields(core_part.data.struct_value, root.data)

    elif isinstance(root, types_v03.FilePart):
        _populate_core_file_part(core_part, root)


def to_core_part(compat_part: types_v03.Part) -> pb2_v10.Part:  # noqa: PLR0912
    """Converts a v0.3 Part (Pydantic model) to a v1.0 core Part (Protobuf object)."""
    core_part = pb2_v10.Part()
    root = compat_part.root

    if isinstance(root, types_v03.TextPart):
        core_part.text = root.text
        if root.metadata is not None:
            ParseDict(root.metadata, core_part.metadata)

    elif isinstance(root, types_v03.DataPart):
        if root.metadata is None:
            data_part_compat = False
        else:
            meta = dict(root.metadata)
            data_part_compat = meta.pop('data_part_compat', False)
            if meta:
                ParseDict(meta, core_part.metadata)

        if data_part_compat:
            val = root.data['value']
            ParseDict(val, core_part.data)
        else:
            ParseDict(root.data, core_part.data.struct_value)

    elif isinstance(root, types_v03.FilePart):
        if isinstance(root.file, types_v03.FileWithBytes):
            core_part.raw = base64.b64decode(root.file.bytes)
            if root.file.mime_type:
                core_part.media_type = root.file.mime_type
            if root.file.name:
                core_part.filename = root.file.name
        elif isinstance(root.file, types_v03.FileWithUri):
            core_part.url = root.file.uri
            if root.file.mime_type:
                core_part.media_type = root.file.mime_type
            if root.file.name:
                core_part.filename = root.file.name

        if root.metadata is not None:
            ParseDict(root.metadata, core_part.metadata)

    return core_part


def to_compat_part(core_part: pb2_v10.Part) -> types_v03.Part:
    """Converts a v1.0 core Part (Protobuf object) to a v0.3 Part (Pydantic model)."""
    which = core_part.WhichOneof('content')
    metadata = (
        _struct_to_dict(core_part.metadata)
        if core_part.HasField('metadata')
        else None
    )

    if which == 'text':
        return types_v03.Part(
            root=types_v03.TextPart(text=core_part.text, metadata=metadata)
        )

    if which == 'data':
        # core_part.data is a google.protobuf.Value. It can be converted to dict.
        data_dict = _value_to_py(core_part.data)
        if not isinstance(data_dict, dict):
            data_dict = {'value': data_dict}
            metadata = metadata or {}
            metadata['data_part_compat'] = True

        return types_v03.Part(
            root=types_v03.DataPart(data=data_dict, metadata=metadata)
        )

    if which in ('raw', 'url'):
        media_type = core_part.media_type if core_part.media_type else None
        filename = core_part.filename if core_part.filename else None

        if which == 'raw':
            b64 = _b64encode(core_part.raw).decode('utf-8')
            file_obj_bytes = types_v03.FileWithBytes(
                bytes=b64, mime_type=media_type, name=filename
            )
            return types_v03.Part(
                root=types_v03.FilePart(file=file_obj_bytes, metadata=metadata)
            )
        file_obj_uri = types_v03.FileWithUri(
            uri=core_part.url, mime_type=media_type, name=filename
        )
        return types_v03.Part(
            root=types_v03.FilePart(file=file_obj_uri, metadata=metadata)
        )

    raise ValueError(f'Unknown part content type: {which}')


def _populate_core_message(
    core_msg: pb2_v10.Message, compat_msg: types_v03.Message
) -> None:
    """Populate a v1.0 core Message protobuf in place."""
    core_msg.message_id = compat_msg.message_id
    if compat_msg.context_id:
        core_msg.context_id = compat_msg.context_id
    if compat_msg.task_id:
        core_msg.task_id = compat_msg.task_id
    if compat_msg.reference_task_ids:
        core_msg.reference_task_ids.extend(compat_msg.reference_task_ids)

    role = compat_msg.role
    if role == types_v03.Role.user:
        core_msg.role = pb2_v10.Role.ROLE_USER
    elif role == types_v03.Role.agent:
        core_msg.role = pb2_v10.Role.ROLE_AGENT

    if compat_msg.metadata:
        _populate_struct_fields(core_msg.metadata, compat_msg.metadata)

    if compat_msg.extensions:
        core_msg.extensions.extend(compat_msg.extensions)

    parts = core_msg.parts
    for p in compat_msg.parts:
        _populate_core_part_from_root(parts.add(), p.root)


def to_core_message(compat_msg: types_v03.Message) -> pb2_v10.Message:
    """Convert message to v1.0 core type."""
    core_msg = pb2_v10.Message()
    _populate_core_message(core_msg, compat_msg)
    return core_msg


def to_compat_message(core_msg: pb2_v10.Message) -> types_v03.Message:
    """Convert message to v0.3 compat type."""
    role = (
        types_v03.Role.user
        if core_msg.role == pb2_v10.Role.ROLE_USER
        else types_v03.Role.agent
    )
    return types_v03.Message(
        message_id=core_msg.message_id,
        role=role,
        context_id=core_msg.context_id or None,
        task_id=core_msg.task_id or None,
        reference_task_ids=list(core_msg.reference_task_ids)
        if core_msg.reference_task_ids
        else None,
        metadata=_struct_to_dict(core_msg.metadata)
        if core_msg.metadata
        else None,
        extensions=list(core_msg.extensions) if core_msg.extensions else None,
        parts=[to_compat_part(p) for p in core_msg.parts],
    )


def _populate_core_task_status(
    core_status: pb2_v10.TaskStatus, compat_status: types_v03.TaskStatus
) -> None:
    """Populate a v1.0 core TaskStatus protobuf in place."""
    if compat_status.state:
        core_status.state = _COMPAT_TO_CORE_TASK_STATE.get(
            compat_status.state, pb2_v10.TaskState.TASK_STATE_UNSPECIFIED
        )

    if compat_status.message:
        _populate_core_message(core_status.message, compat_status.message)
    if compat_status.timestamp:
        core_status.timestamp.FromJsonString(
            str(compat_status.timestamp).replace('+00:00', 'Z')
        )


def to_core_task_status(
    compat_status: types_v03.TaskStatus,
) -> pb2_v10.TaskStatus:
    """Convert task status to v1.0 core type."""
    core_status = pb2_v10.TaskStatus()
    _populate_core_task_status(core_status, compat_status)
    return core_status


def to_compat_task_status(
    core_status: pb2_v10.TaskStatus,
) -> types_v03.TaskStatus:
    """Convert task status to v0.3 compat type."""
    state_enum = _CORE_TO_COMPAT_TASK_STATE.get(
        core_status.state, types_v03.TaskState.unknown
    )

    update = (
        to_compat_message(core_status.message)
        if core_status.HasField('message')
        else None
    )
    ts = (
        core_status.timestamp.ToJsonString()
        if core_status.HasField('timestamp')
        else None
    )

    return types_v03.TaskStatus(state=state_enum, message=update, timestamp=ts)


def _populate_core_artifact(
    core_artifact: pb2_v10.Artifact, compat_artifact: types_v03.Artifact
) -> None:
    """Populate a v1.0 core Artifact protobuf in place."""
    core_artifact.artifact_id = compat_artifact.artifact_id
    if compat_artifact.name:
        core_artifact.name = compat_artifact.name
    if compat_artifact.description:
        core_artifact.description = compat_artifact.description
    parts = core_artifact.parts
    for p in compat_artifact.parts:
        _populate_core_part_from_root(parts.add(), p.root)
    if compat_artifact.metadata:
        _populate_struct_fields(
            core_artifact.metadata, compat_artifact.metadata
        )
    if compat_artifact.extensions:
        core_artifact.extensions.extend(compat_artifact.extensions)


def _populate_core_task(
    core_task: pb2_v10.Task, compat_task: types_v03.Task
) -> None:
    """Populate a v1.0 core Task protobuf in place."""
    core_task.id = compat_task.id
    core_task.context_id = compat_task.context_id
    if compat_task.status:
        _populate_core_task_status(core_task.status, compat_task.status)
    if compat_task.history:
        history = core_task.history
        for m in compat_task.history:
            _populate_core_message(history.add(), m)
    if compat_task.artifacts:
        artifacts = core_task.artifacts
        for a in compat_task.artifacts:
            _populate_core_artifact(artifacts.add(), a)
    if compat_task.metadata:
        _populate_struct_fields(core_task.metadata, compat_task.metadata)


def to_core_task(compat_task: types_v03.Task) -> pb2_v10.Task:
    """Convert task to v1.0 core type."""
    core_task = pb2_v10.Task()
    _populate_core_task(core_task, compat_task)
    return core_task


def to_compat_task(core_task: pb2_v10.Task) -> types_v03.Task:
    """Convert task to v0.3 compat type."""
    return types_v03.Task(
        id=core_task.id,
        context_id=core_task.context_id,
        status=to_compat_task_status(core_task.status)
        if core_task.HasField('status')
        else types_v03.TaskStatus(state=types_v03.TaskState.unknown),
        history=[to_compat_message(m) for m in core_task.history]
        if core_task.history
        else None,
        artifacts=[to_compat_artifact(a) for a in core_task.artifacts]
        if core_task.artifacts
        else None,
        metadata=_struct_to_dict(core_task.metadata)
        if core_task.HasField('metadata')
        else None,
    )


def _populate_core_authentication_info(
    core_auth: pb2_v10.AuthenticationInfo,
    compat_auth: types_v03.PushNotificationAuthenticationInfo,
) -> None:
    """Populate a v1.0 core AuthenticationInfo protobuf in place."""
    if compat_auth.schemes:
        core_auth.scheme = compat_auth.schemes[0]
    if compat_auth.credentials:
        core_auth.credentials = compat_auth.credentials


def to_core_authentication_info(
    compat_auth: types_v03.PushNotificationAuthenticationInfo,
) -> pb2_v10.AuthenticationInfo:
    """Convert authentication info to v1.0 core type."""
    core_auth = pb2_v10.AuthenticationInfo()
    _populate_core_authentication_info(core_auth, compat_auth)
    return core_auth


def to_compat_authentication_info(
    core_auth: pb2_v10.AuthenticationInfo,
) -> types_v03.PushNotificationAuthenticationInfo:
    """Convert authentication info to v0.3 compat type."""
    return types_v03.PushNotificationAuthenticationInfo(
        schemes=[core_auth.scheme] if core_auth.scheme else [],
        credentials=core_auth.credentials if core_auth.credentials else None,
    )


def _populate_core_push_notification_config(
    core_config: pb2_v10.TaskPushNotificationConfig,
    compat_config: types_v03.PushNotificationConfig,
) -> None:
    """Populate push notification config fields in place."""
    core_config.url = compat_config.url
    if compat_config.id:
        core_config.id = compat_config.id
    if compat_config.token:
        core_config.token = compat_config.token
    if compat_config.authentication:
        _populate_core_authentication_info(
            core_config.authentication, compat_config.authentication
        )


def to_core_push_notification_config(
    compat_config: types_v03.PushNotificationConfig,
) -> pb2_v10.TaskPushNotificationConfig:
    """Convert push notification config to v1.0 core type."""
    core_config = pb2_v10.TaskPushNotificationConfig()
    _populate_core_push_notification_config(core_config, compat_config)
    return core_config


def to_compat_push_notification_config(
    core_config: pb2_v10.TaskPushNotificationConfig,
) -> types_v03.PushNotificationConfig:
    """Convert push notification config to v0.3 compat type."""
    return types_v03.PushNotificationConfig(
        url=core_config.url if core_config.url else '',
        id=core_config.id if core_config.id else None,
        token=core_config.token if core_config.token else None,
        authentication=to_compat_authentication_info(core_config.authentication)
        if core_config.HasField('authentication')
        else None,
    )


def to_core_send_message_configuration(
    compat_config: types_v03.MessageSendConfiguration,
) -> pb2_v10.SendMessageConfiguration:
    """Convert send message configuration to v1.0 core type."""
    core_config = pb2_v10.SendMessageConfiguration()
    # Result will be blocking by default (return_immediately=False)
    if compat_config.accepted_output_modes:
        core_config.accepted_output_modes.extend(
            compat_config.accepted_output_modes
        )
    if compat_config.push_notification_config:
        core_config.task_push_notification_config.CopyFrom(
            to_core_push_notification_config(
                compat_config.push_notification_config
            )
        )
    # v0.3 treats 0 as unlimited, so leave it unset.
    if compat_config.history_length:
        core_config.history_length = compat_config.history_length
    if compat_config.blocking is not None:
        core_config.return_immediately = not compat_config.blocking
    return core_config


def to_compat_send_message_configuration(
    core_config: pb2_v10.SendMessageConfiguration,
) -> types_v03.MessageSendConfiguration:
    """Convert send message configuration to v0.3 compat type."""
    return types_v03.MessageSendConfiguration(
        accepted_output_modes=list(core_config.accepted_output_modes)
        if core_config.accepted_output_modes
        else None,
        push_notification_config=to_compat_push_notification_config(
            core_config.task_push_notification_config
        )
        if core_config.HasField('task_push_notification_config')
        else None,
        history_length=core_config.history_length
        if core_config.HasField('history_length')
        else None,
        blocking=not core_config.return_immediately,
    )


def to_core_artifact(compat_artifact: types_v03.Artifact) -> pb2_v10.Artifact:
    """Convert artifact to v1.0 core type."""
    core_artifact = pb2_v10.Artifact()
    _populate_core_artifact(core_artifact, compat_artifact)
    return core_artifact


def to_compat_artifact(core_artifact: pb2_v10.Artifact) -> types_v03.Artifact:
    """Convert artifact to v0.3 compat type."""
    return types_v03.Artifact(
        artifact_id=core_artifact.artifact_id,
        name=core_artifact.name if core_artifact.name else None,
        description=core_artifact.description
        if core_artifact.description
        else None,
        parts=[to_compat_part(p) for p in core_artifact.parts],
        metadata=_struct_to_dict(core_artifact.metadata)
        if core_artifact.HasField('metadata')
        else None,
        extensions=list(core_artifact.extensions)
        if core_artifact.extensions
        else None,
    )


def _populate_core_task_status_update_event(
    core_event: pb2_v10.TaskStatusUpdateEvent,
    compat_event: types_v03.TaskStatusUpdateEvent,
) -> None:
    """Populate a v1.0 core TaskStatusUpdateEvent protobuf in place."""
    core_event.task_id = compat_event.task_id
    core_event.context_id = compat_event.context_id
    if compat_event.status:
        _populate_core_task_status(core_event.status, compat_event.status)
    if compat_event.metadata:
        _populate_struct_fields(core_event.metadata, compat_event.metadata)


def to_core_task_status_update_event(
    compat_event: types_v03.TaskStatusUpdateEvent,
) -> pb2_v10.TaskStatusUpdateEvent:
    """Convert task status update event to v1.0 core type."""
    core_event = pb2_v10.TaskStatusUpdateEvent()
    _populate_core_task_status_update_event(core_event, compat_event)
    return core_event


def to_compat_task_status_update_event(
    core_event: pb2_v10.TaskStatusUpdateEvent,
) -> types_v03.TaskStatusUpdateEvent:
    """Convert task status update event to v0.3 compat type."""
    status = (
        to_compat_task_status(core_event.status)
        if core_event.HasField('status')
        else types_v03.TaskStatus(state=types_v03.TaskState.unknown)
    )
    final = status.state in (
        types_v03.TaskState.completed,
        types_v03.TaskState.canceled,
        types_v03.TaskState.failed,
        types_v03.TaskState.rejected,
    )
    return types_v03.TaskStatusUpdateEvent(
        task_id=core_event.task_id,
        context_id=core_event.context_id,
        status=status,
        metadata=_struct_to_dict(core_event.metadata)
        if core_event.HasField('metadata')
        else None,
        final=final,
    )


def _populate_core_task_artifact_update_event(
    core_event: pb2_v10.TaskArtifactUpdateEvent,
    compat_event: types_v03.TaskArtifactUpdateEvent,
) -> None:
    """Populate a v1.0 core TaskArtifactUpdateEvent protobuf in place."""
    core_event.task_id = compat_event.task_id
    core_event.context_id = compat_event.context_id
    if compat_event.artifact:
        _populate_core_artifact(core_event.artifact, compat_event.artifact)
    if compat_event.append is not None:
        core_event.append = compat_event.append
    if compat_event.last_chunk is not None:
        core_event.last_chunk = compat_event.last_chunk
    if compat_event.metadata:
        _populate_struct_fields(core_event.metadata, compat_event.metadata)


def to_core_task_artifact_update_event(
    compat_event: types_v03.TaskArtifactUpdateEvent,
) -> pb2_v10.TaskArtifactUpdateEvent:
    """Convert task artifact update event to v1.0 core type."""
    core_event = pb2_v10.TaskArtifactUpdateEvent()
    _populate_core_task_artifact_update_event(core_event, compat_event)
    return core_event


def to_core_security_requirement(
    compat_req: dict[str, list[str]],
) -> pb2_v10.SecurityRequirement:
    """Convert security requirement to v1.0 core type."""
    core_req = pb2_v10.SecurityRequirement()
    schemes = core_req.schemes
    for scheme_name, scopes in compat_req.items():
        schemes[scheme_name].list.extend(scopes)
    return core_req


def to_compat_security_requirement(
    core_req: pb2_v10.SecurityRequirement,
) -> dict[str, list[str]]:
    """Convert security requirement to v0.3 compat type."""
    return {
        scheme_name: list(string_list.list)
        for scheme_name, string_list in core_req.schemes.items()
    }


def _keep_safest_oauth_flow(
    compat_flows: types_v03.OAuthFlows,
) -> types_v03.OAuthFlows:
    """Drop all but the safest flow of a 0.3 object that declares several."""
    present = [
        attr
        for _, attr in constants.LEGACY_OAUTH_FLOW_PRECEDENCE
        if getattr(compat_flows, attr) is not None
    ]
    if len(present) <= 1:
        return compat_flows
    kept = present[0]
    logger.warning(
        '0.3 OAuth2 scheme lists multiple flows %s; keeping %r.',
        present,
        kept,
    )
    return types_v03.OAuthFlows(**{kept: getattr(compat_flows, kept)})


def to_core_oauth_flows(
    compat_flows: types_v03.OAuthFlows,
) -> pb2_v10.OAuthFlows:
    """Convert oauth flows to v1.0 core type.

    1.0 `OAuthFlows` is a oneof, so only the safest declared flow is kept.
    """
    compat_flows = _keep_safest_oauth_flow(compat_flows)
    core_flows = pb2_v10.OAuthFlows()
    if compat_flows.authorization_code:
        src = compat_flows.authorization_code
        dst = core_flows.authorization_code
        dst.authorization_url = src.authorization_url
        dst.token_url = src.token_url
        dst.scopes.update(src.scopes)
        if src.refresh_url:
            dst.refresh_url = src.refresh_url

    if compat_flows.client_credentials:
        src_cc = compat_flows.client_credentials
        dst_cc = core_flows.client_credentials
        dst_cc.token_url = src_cc.token_url
        dst_cc.scopes.update(src_cc.scopes)
        if src_cc.refresh_url:
            dst_cc.refresh_url = src_cc.refresh_url

    if compat_flows.implicit:
        src_impl = compat_flows.implicit
        dst_impl = core_flows.implicit
        dst_impl.authorization_url = src_impl.authorization_url
        dst_impl.scopes.update(src_impl.scopes)
        if src_impl.refresh_url:
            dst_impl.refresh_url = src_impl.refresh_url

    if compat_flows.password:
        src_pass = compat_flows.password
        dst_pass = core_flows.password
        dst_pass.token_url = src_pass.token_url
        dst_pass.scopes.update(src_pass.scopes)
        if src_pass.refresh_url:
            dst_pass.refresh_url = src_pass.refresh_url

    return core_flows


def to_compat_oauth_flows(
    core_flows: pb2_v10.OAuthFlows,
) -> types_v03.OAuthFlows:
    """Convert oauth flows to v0.3 compat type."""
    which = core_flows.WhichOneof('flow')
    auth_code, client_cred, implicit, password = None, None, None, None

    if which == 'authorization_code':
        auth_code = types_v03.AuthorizationCodeOAuthFlow(
            authorization_url=core_flows.authorization_code.authorization_url,
            token_url=core_flows.authorization_code.token_url,
            scopes=dict(core_flows.authorization_code.scopes),
            refresh_url=core_flows.authorization_code.refresh_url
            if core_flows.authorization_code.refresh_url
            else None,
        )
    elif which == 'client_credentials':
        client_cred = types_v03.ClientCredentialsOAuthFlow(
            token_url=core_flows.client_credentials.token_url,
            scopes=dict(core_flows.client_credentials.scopes),
            refresh_url=core_flows.client_credentials.refresh_url
            if core_flows.client_credentials.refresh_url
            else None,
        )
    elif which == 'implicit':
        implicit = types_v03.ImplicitOAuthFlow(
            authorization_url=core_flows.implicit.authorization_url,
            scopes=dict(core_flows.implicit.scopes),
            refresh_url=core_flows.implicit.refresh_url
            if core_flows.implicit.refresh_url
            else None,
        )
    elif which == 'password':
        password = types_v03.PasswordOAuthFlow(
            token_url=core_flows.password.token_url,
            scopes=dict(core_flows.password.scopes),
            refresh_url=core_flows.password.refresh_url
            if core_flows.password.refresh_url
            else None,
        )
    # Note: device_code from v1.0 is dropped since v0.3 doesn't support it

    return types_v03.OAuthFlows(
        authorization_code=auth_code,
        client_credentials=client_cred,
        implicit=implicit,
        password=password,
    )


def to_core_security_scheme(
    compat_scheme: types_v03.SecurityScheme,
) -> pb2_v10.SecurityScheme:
    """Convert security scheme to v1.0 core type."""
    core_scheme = pb2_v10.SecurityScheme()
    root = compat_scheme.root

    if isinstance(root, types_v03.APIKeySecurityScheme):
        core_scheme.api_key_security_scheme.location = root.in_.value
        core_scheme.api_key_security_scheme.name = root.name
        if root.description:
            core_scheme.api_key_security_scheme.description = root.description

    elif isinstance(root, types_v03.HTTPAuthSecurityScheme):
        core_scheme.http_auth_security_scheme.scheme = root.scheme
        if root.bearer_format:
            core_scheme.http_auth_security_scheme.bearer_format = (
                root.bearer_format
            )
        if root.description:
            core_scheme.http_auth_security_scheme.description = root.description

    elif isinstance(root, types_v03.OAuth2SecurityScheme):
        core_scheme.oauth2_security_scheme.flows.CopyFrom(
            to_core_oauth_flows(root.flows)
        )
        if root.oauth2_metadata_url:
            core_scheme.oauth2_security_scheme.oauth2_metadata_url = (
                root.oauth2_metadata_url
            )
        if root.description:
            core_scheme.oauth2_security_scheme.description = root.description

    elif isinstance(root, types_v03.OpenIdConnectSecurityScheme):
        core_scheme.open_id_connect_security_scheme.open_id_connect_url = (
            root.open_id_connect_url
        )
        if root.description:
            core_scheme.open_id_connect_security_scheme.description = (
                root.description
            )

    elif isinstance(root, types_v03.MutualTLSSecurityScheme):
        # Mutual TLS has no required fields other than description which is optional
        core_scheme.mtls_security_scheme.SetInParent()
        if root.description:
            core_scheme.mtls_security_scheme.description = root.description

    return core_scheme


def to_compat_security_scheme(
    core_scheme: pb2_v10.SecurityScheme,
) -> types_v03.SecurityScheme:
    """Convert security scheme to v0.3 compat type."""
    which = core_scheme.WhichOneof('scheme')

    if which == 'api_key_security_scheme':
        s_api = core_scheme.api_key_security_scheme
        return types_v03.SecurityScheme(
            root=types_v03.APIKeySecurityScheme(
                in_=types_v03.In(s_api.location),
                name=s_api.name,
                description=s_api.description if s_api.description else None,
            )
        )

    if which == 'http_auth_security_scheme':
        s_http = core_scheme.http_auth_security_scheme
        return types_v03.SecurityScheme(
            root=types_v03.HTTPAuthSecurityScheme(
                scheme=s_http.scheme,
                bearer_format=s_http.bearer_format
                if s_http.bearer_format
                else None,
                description=s_http.description if s_http.description else None,
            )
        )

    if which == 'oauth2_security_scheme':
        s_oauth = core_scheme.oauth2_security_scheme
        return types_v03.SecurityScheme(
            root=types_v03.OAuth2SecurityScheme(
                flows=to_compat_oauth_flows(s_oauth.flows),
                oauth2_metadata_url=s_oauth.oauth2_metadata_url
                if s_oauth.oauth2_metadata_url
                else None,
                description=s_oauth.description
                if s_oauth.description
                else None,
            )
        )

    if which == 'open_id_connect_security_scheme':
        s_oidc = core_scheme.open_id_connect_security_scheme
        return types_v03.SecurityScheme(
            root=types_v03.OpenIdConnectSecurityScheme(
                open_id_connect_url=s_oidc.open_id_connect_url,
                description=s_oidc.description if s_oidc.description else None,
            )
        )

    if which == 'mtls_security_scheme':
        s_mtls = core_scheme.mtls_security_scheme
        return types_v03.SecurityScheme(
            root=types_v03.MutualTLSSecurityScheme(
                description=s_mtls.description if s_mtls.description else None
            )
        )

    raise ValueError(f'Unknown security scheme type: {which}')


def to_core_agent_interface(
    compat_interface: types_v03.AgentInterface,
) -> pb2_v10.AgentInterface:
    """Convert agent interface to v1.0 core type."""
    return pb2_v10.AgentInterface(
        url=compat_interface.url,
        protocol_binding=compat_interface.transport,
        protocol_version=constants.PROTOCOL_VERSION_0_3,  # Defaulting for legacy
    )


def to_compat_agent_interface(
    core_interface: pb2_v10.AgentInterface,
) -> types_v03.AgentInterface:
    """Convert agent interface to v0.3 compat type."""
    return types_v03.AgentInterface(
        url=core_interface.url, transport=core_interface.protocol_binding
    )


def to_core_agent_provider(
    compat_provider: types_v03.AgentProvider,
) -> pb2_v10.AgentProvider:
    """Convert agent provider to v1.0 core type."""
    return pb2_v10.AgentProvider(
        url=compat_provider.url, organization=compat_provider.organization
    )


def to_compat_agent_provider(
    core_provider: pb2_v10.AgentProvider,
) -> types_v03.AgentProvider:
    """Convert agent provider to v0.3 compat type."""
    return types_v03.AgentProvider(
        url=core_provider.url, organization=core_provider.organization
    )


def _populate_core_agent_extension(
    core_ext: pb2_v10.AgentExtension, compat_ext: types_v03.AgentExtension
) -> None:
    """Populate a v1.0 core AgentExtension protobuf in place."""
    if compat_ext.uri:
        core_ext.uri = compat_ext.uri
    if compat_ext.description:
        core_ext.description = compat_ext.description
    if compat_ext.required is not None:
        core_ext.required = compat_ext.required
    if compat_ext.params:
        _populate_struct_fields(core_ext.params, compat_ext.params)


def to_core_agent_extension(
    compat_ext: types_v03.AgentExtension,
) -> pb2_v10.AgentExtension:
    """Convert agent extension to v1.0 core type."""
    core_ext = pb2_v10.AgentExtension()
    _populate_core_agent_extension(core_ext, compat_ext)
    return core_ext


def to_compat_agent_extension(
    core_ext: pb2_v10.AgentExtension,
) -> types_v03.AgentExtension:
    """Convert agent extension to v0.3 compat type."""
    return types_v03.AgentExtension(
        uri=core_ext.uri,
        description=core_ext.description if core_ext.description else None,
        required=core_ext.required,
        params=_struct_to_dict(core_ext.params)
        if core_ext.HasField('params')
        else None,
    )


def _populate_core_agent_capabilities(
    core_cap: pb2_v10.AgentCapabilities, compat_cap: types_v03.AgentCapabilities
) -> None:
    """Populate a v1.0 core AgentCapabilities protobuf in place."""
    if compat_cap.streaming is not None:
        core_cap.streaming = compat_cap.streaming
    if compat_cap.push_notifications is not None:
        core_cap.push_notifications = compat_cap.push_notifications
    if compat_cap.extensions:
        extensions = core_cap.extensions
        for e in compat_cap.extensions:
            _populate_core_agent_extension(extensions.add(), e)


def to_core_agent_capabilities(
    compat_cap: types_v03.AgentCapabilities,
) -> pb2_v10.AgentCapabilities:
    """Convert agent capabilities to v1.0 core type."""
    core_cap = pb2_v10.AgentCapabilities()
    _populate_core_agent_capabilities(core_cap, compat_cap)
    return core_cap


def to_compat_agent_capabilities(
    core_cap: pb2_v10.AgentCapabilities,
) -> types_v03.AgentCapabilities:
    """Convert agent capabilities to v0.3 compat type."""
    return types_v03.AgentCapabilities(
        streaming=core_cap.streaming
        if core_cap.HasField('streaming')
        else None,
        push_notifications=core_cap.push_notifications
        if core_cap.HasField('push_notifications')
        else None,
        extensions=[to_compat_agent_extension(e) for e in core_cap.extensions]
        if core_cap.extensions
        else None,
        state_transition_history=None,  # No longer supported in v1.0
    )


def _populate_core_agent_skill(
    core_skill: pb2_v10.AgentSkill, compat_skill: types_v03.AgentSkill
) -> None:
    """Populate a v1.0 core AgentSkill protobuf in place."""
    core_skill.id = compat_skill.id
    core_skill.name = compat_skill.name
    core_skill.description = compat_skill.description
    if compat_skill.tags:
        core_skill.tags.extend(compat_skill.tags)
    if compat_skill.examples:
        core_skill.examples.extend(compat_skill.examples)
    if compat_skill.input_modes:
        core_skill.input_modes.extend(compat_skill.input_modes)
    if compat_skill.output_modes:
        core_skill.output_modes.extend(compat_skill.output_modes)
    if compat_skill.security:
        reqs = core_skill.security_requirements
        for r in compat_skill.security:
            dst_req = reqs.add()
            for scheme_name, scopes in r.items():
                dst_req.schemes[scheme_name].list.extend(scopes)


def to_core_agent_skill(
    compat_skill: types_v03.AgentSkill,
) -> pb2_v10.AgentSkill:
    """Convert agent skill to v1.0 core type."""
    core_skill = pb2_v10.AgentSkill()
    _populate_core_agent_skill(core_skill, compat_skill)
    return core_skill


def to_compat_agent_skill(
    core_skill: pb2_v10.AgentSkill,
) -> types_v03.AgentSkill:
    """Convert agent skill to v0.3 compat type."""
    return types_v03.AgentSkill(
        id=core_skill.id,
        name=core_skill.name,
        description=core_skill.description,
        tags=list(core_skill.tags) if core_skill.tags else [],
        examples=list(core_skill.examples) if core_skill.examples else None,
        input_modes=list(core_skill.input_modes)
        if core_skill.input_modes
        else None,
        output_modes=list(core_skill.output_modes)
        if core_skill.output_modes
        else None,
        security=[
            to_compat_security_requirement(r)
            for r in core_skill.security_requirements
        ]
        if core_skill.security_requirements
        else None,
    )


def _populate_core_agent_card_signature(
    core_sig: pb2_v10.AgentCardSignature,
    compat_sig: types_v03.AgentCardSignature,
) -> None:
    """Populate a v1.0 core AgentCardSignature protobuf in place."""
    core_sig.protected = compat_sig.protected
    core_sig.signature = compat_sig.signature
    if compat_sig.header:
        _populate_struct_fields(core_sig.header, compat_sig.header)


def to_core_agent_card_signature(
    compat_sig: types_v03.AgentCardSignature,
) -> pb2_v10.AgentCardSignature:
    """Convert agent card signature to v1.0 core type."""
    core_sig = pb2_v10.AgentCardSignature()
    _populate_core_agent_card_signature(core_sig, compat_sig)
    return core_sig


def to_compat_agent_card_signature(
    core_sig: pb2_v10.AgentCardSignature,
) -> types_v03.AgentCardSignature:
    """Convert agent card signature to v0.3 compat type."""
    return types_v03.AgentCardSignature(
        protected=core_sig.protected,
        signature=core_sig.signature,
        header=_struct_to_dict(core_sig.header)
        if core_sig.HasField('header')
        else None,
    )


def _populate_core_agent_card_skills_and_signatures(
    core_card: pb2_v10.AgentCard, compat_card: types_v03.AgentCard
) -> None:
    """Populate skills and signatures on a v1.0 AgentCard in place."""
    if compat_card.skills:
        skills = core_card.skills
        for skill in compat_card.skills:
            _populate_core_agent_skill(skills.add(), skill)
    if compat_card.signatures:
        signatures = core_card.signatures
        for sig in compat_card.signatures:
            _populate_core_agent_card_signature(signatures.add(), sig)


def _populate_core_security_requirement(
    core_req: pb2_v10.SecurityRequirement, compat_req: dict[str, list[str]]
) -> None:
    """Populate a v1.0 SecurityRequirement protobuf in place."""
    for scheme_name, scopes in compat_req.items():
        core_req.schemes[scheme_name].list.extend(scopes)


def _populate_core_agent_card_interfaces(
    core_card: pb2_v10.AgentCard, compat_card: types_v03.AgentCard
) -> None:
    """Populate supported_interfaces on a v1.0 AgentCard in place."""
    interfaces = core_card.supported_interfaces
    interfaces.add(
        url=compat_card.url,
        protocol_binding=compat_card.preferred_transport or 'JSONRPC',
        protocol_version=compat_card.protocol_version
        or constants.PROTOCOL_VERSION_0_3,
    )
    if compat_card.additional_interfaces:
        for iface in compat_card.additional_interfaces:
            dst_iface = interfaces.add()
            dst_iface.url = iface.url
            dst_iface.protocol_binding = iface.transport
            dst_iface.protocol_version = constants.PROTOCOL_VERSION_0_3


def to_core_agent_card(compat_card: types_v03.AgentCard) -> pb2_v10.AgentCard:
    """Convert agent card to v1.0 core type."""
    core_card = pb2_v10.AgentCard(
        name=compat_card.name,
        description=compat_card.description,
        version=compat_card.version,
    )

    _populate_core_agent_card_interfaces(core_card, compat_card)

    if compat_card.provider:
        core_card.provider.url = compat_card.provider.url
        core_card.provider.organization = compat_card.provider.organization

    if compat_card.documentation_url:
        core_card.documentation_url = compat_card.documentation_url

    if compat_card.icon_url:
        core_card.icon_url = compat_card.icon_url

    _populate_core_agent_capabilities(
        core_card.capabilities, compat_card.capabilities
    )
    core_card.capabilities.SetInParent()
    if compat_card.supports_authenticated_extended_card is not None:
        core_card.capabilities.extended_agent_card = (
            compat_card.supports_authenticated_extended_card
        )

    if compat_card.security_schemes:
        for k, v in compat_card.security_schemes.items():
            core_card.security_schemes[k].CopyFrom(to_core_security_scheme(v))

    if compat_card.security:
        reqs = core_card.security_requirements
        for r in compat_card.security:
            _populate_core_security_requirement(reqs.add(), r)

    if compat_card.default_input_modes:
        core_card.default_input_modes.extend(compat_card.default_input_modes)

    if compat_card.default_output_modes:
        core_card.default_output_modes.extend(compat_card.default_output_modes)

    _populate_core_agent_card_skills_and_signatures(core_card, compat_card)

    return core_card


def to_compat_agent_card(core_card: pb2_v10.AgentCard) -> types_v03.AgentCard:
    # Map supported interfaces back to legacy layout
    """Convert agent card to v0.3 compat type."""
    compat_interfaces = [
        interface
        for interface in core_card.supported_interfaces
        if (
            (not interface.protocol_version)
            or is_legacy_version(interface.protocol_version)
        )
    ]
    if not compat_interfaces:
        raise errors.VersionNotSupportedError(
            'AgentCard must have at least one interface with compatible protocol version.'
        )

    primary_interface = compat_interfaces[0]
    additional_interfaces = [
        to_compat_agent_interface(i) for i in compat_interfaces[1:]
    ]

    compat_cap = to_compat_agent_capabilities(core_card.capabilities)
    supports_authenticated_extended_card = (
        core_card.capabilities.extended_agent_card
        if core_card.capabilities.HasField('extended_agent_card')
        else None
    )

    return types_v03.AgentCard(
        name=core_card.name,
        description=core_card.description,
        version=core_card.version,
        url=primary_interface.url,
        preferred_transport=primary_interface.protocol_binding,
        protocol_version=primary_interface.protocol_version
        or constants.PROTOCOL_VERSION_0_3,
        additional_interfaces=additional_interfaces or None,
        provider=to_compat_agent_provider(core_card.provider)
        if core_card.HasField('provider')
        else None,
        documentation_url=core_card.documentation_url
        if core_card.HasField('documentation_url')
        else None,
        icon_url=core_card.icon_url if core_card.HasField('icon_url') else None,
        capabilities=compat_cap,
        supports_authenticated_extended_card=supports_authenticated_extended_card,
        security_schemes={
            k: to_compat_security_scheme(v)
            for k, v in core_card.security_schemes.items()
        }
        if core_card.security_schemes
        else None,
        security=[
            to_compat_security_requirement(r)
            for r in core_card.security_requirements
        ]
        if core_card.security_requirements
        else None,
        default_input_modes=list(core_card.default_input_modes)
        if core_card.default_input_modes
        else [],
        default_output_modes=list(core_card.default_output_modes)
        if core_card.default_output_modes
        else [],
        skills=[to_compat_agent_skill(s) for s in core_card.skills]
        if core_card.skills
        else [],
        signatures=[
            to_compat_agent_card_signature(s) for s in core_card.signatures
        ]
        if core_card.signatures
        else None,
    )


def to_compat_task_artifact_update_event(
    core_event: pb2_v10.TaskArtifactUpdateEvent,
) -> types_v03.TaskArtifactUpdateEvent:
    """Convert task artifact update event to v0.3 compat type."""
    return types_v03.TaskArtifactUpdateEvent(
        task_id=core_event.task_id,
        context_id=core_event.context_id,
        artifact=to_compat_artifact(core_event.artifact),
        append=core_event.append,
        last_chunk=core_event.last_chunk,
        metadata=_struct_to_dict(core_event.metadata)
        if core_event.HasField('metadata')
        else None,
    )


def to_core_task_push_notification_config(
    compat_config: types_v03.TaskPushNotificationConfig,
) -> pb2_v10.TaskPushNotificationConfig:
    """Convert task push notification config to v1.0 core type."""
    core_config = pb2_v10.TaskPushNotificationConfig(
        task_id=compat_config.task_id
    )
    if compat_config.push_notification_config:
        _populate_core_push_notification_config(
            core_config, compat_config.push_notification_config
        )
    return core_config


def to_compat_task_push_notification_config(
    core_config: pb2_v10.TaskPushNotificationConfig,
) -> types_v03.TaskPushNotificationConfig:
    """Convert task push notification config to v0.3 compat type."""
    return types_v03.TaskPushNotificationConfig(
        task_id=core_config.task_id,
        push_notification_config=to_compat_push_notification_config(
            core_config
        ),
    )


def to_core_send_message_request(
    compat_req: types_v03.SendMessageRequest,
) -> pb2_v10.SendMessageRequest:
    """Convert send message request to v1.0 core type."""
    core_req = pb2_v10.SendMessageRequest()
    if compat_req.params.message:
        try:
            _populate_core_message(core_req.message, compat_req.params.message)
        except ValueError as e:
            # Raised by base64 decoding of file bytes, which v0.3 model
            # validation does not check.
            raise errors.InvalidParamsError(
                message=f'Failed to parse message field: {e}.'
            ) from e
    if compat_req.params.configuration:
        core_req.configuration.CopyFrom(
            to_core_send_message_configuration(compat_req.params.configuration)
        )
    if compat_req.params.metadata:
        _populate_struct_fields(core_req.metadata, compat_req.params.metadata)
    return core_req


def to_compat_send_message_request(
    core_req: pb2_v10.SendMessageRequest, request_id: str | int
) -> types_v03.SendMessageRequest:
    """Convert send message request to v0.3 compat type."""
    return types_v03.SendMessageRequest(
        id=request_id,
        params=types_v03.MessageSendParams(
            message=to_compat_message(core_req.message),
            configuration=to_compat_send_message_configuration(
                core_req.configuration
            )
            if core_req.HasField('configuration')
            else None,
            metadata=_struct_to_dict(core_req.metadata)
            if core_req.HasField('metadata')
            else None,
        ),
    )


def to_core_get_task_request(
    compat_req: types_v03.GetTaskRequest,
) -> pb2_v10.GetTaskRequest:
    """Convert get task request to v1.0 core type."""
    core_req = pb2_v10.GetTaskRequest()
    core_req.id = compat_req.params.id
    # v0.3 treats 0 as unlimited, so leave it unset.
    if compat_req.params.history_length:
        core_req.history_length = compat_req.params.history_length
    return core_req


def to_compat_get_task_request(
    core_req: pb2_v10.GetTaskRequest, request_id: str | int
) -> types_v03.GetTaskRequest:
    """Convert get task request to v0.3 compat type."""
    return types_v03.GetTaskRequest(
        id=request_id,
        params=types_v03.TaskQueryParams(
            id=core_req.id,
            history_length=core_req.history_length
            if core_req.HasField('history_length')
            else None,
        ),
    )


def to_core_cancel_task_request(
    compat_req: types_v03.CancelTaskRequest,
) -> pb2_v10.CancelTaskRequest:
    """Convert cancel task request to v1.0 core type."""
    core_req = pb2_v10.CancelTaskRequest(id=compat_req.params.id)
    if compat_req.params.metadata:
        _populate_struct_fields(core_req.metadata, compat_req.params.metadata)
    return core_req


def to_compat_cancel_task_request(
    core_req: pb2_v10.CancelTaskRequest, request_id: str | int
) -> types_v03.CancelTaskRequest:
    """Convert cancel task request to v0.3 compat type."""
    return types_v03.CancelTaskRequest(
        id=request_id,
        params=types_v03.TaskIdParams(
            id=core_req.id,
            metadata=_struct_to_dict(core_req.metadata)
            if core_req.HasField('metadata')
            else None,
        ),
    )


def to_core_get_task_push_notification_config_request(
    compat_req: types_v03.GetTaskPushNotificationConfigRequest,
) -> pb2_v10.GetTaskPushNotificationConfigRequest:
    """Convert get task push notification config request to v1.0 core type."""
    if isinstance(
        compat_req.params, types_v03.GetTaskPushNotificationConfigParams
    ):
        return pb2_v10.GetTaskPushNotificationConfigRequest(
            task_id=compat_req.params.id,
            id=compat_req.params.push_notification_config_id,
        )
    return pb2_v10.GetTaskPushNotificationConfigRequest(
        task_id=compat_req.params.id
    )


def to_compat_get_task_push_notification_config_request(
    core_req: pb2_v10.GetTaskPushNotificationConfigRequest,
    request_id: str | int,
) -> types_v03.GetTaskPushNotificationConfigRequest:
    """Convert get task push notification config request to v0.3 compat type."""
    params: (
        types_v03.GetTaskPushNotificationConfigParams | types_v03.TaskIdParams
    )
    if core_req.id:
        params = types_v03.GetTaskPushNotificationConfigParams(
            id=core_req.task_id, push_notification_config_id=core_req.id
        )
    else:
        params = types_v03.TaskIdParams(id=core_req.task_id)
    return types_v03.GetTaskPushNotificationConfigRequest(
        id=request_id, params=params
    )


def to_core_delete_task_push_notification_config_request(
    compat_req: types_v03.DeleteTaskPushNotificationConfigRequest,
) -> pb2_v10.DeleteTaskPushNotificationConfigRequest:
    """Convert delete task push notification config request to v1.0 core type."""
    return pb2_v10.DeleteTaskPushNotificationConfigRequest(
        task_id=compat_req.params.id,
        id=compat_req.params.push_notification_config_id,
    )


def to_compat_delete_task_push_notification_config_request(
    core_req: pb2_v10.DeleteTaskPushNotificationConfigRequest,
    request_id: str | int,
) -> types_v03.DeleteTaskPushNotificationConfigRequest:
    """Convert delete task push notification config request to v0.3 compat type."""
    return types_v03.DeleteTaskPushNotificationConfigRequest(
        id=request_id,
        params=types_v03.DeleteTaskPushNotificationConfigParams(
            id=core_req.task_id, push_notification_config_id=core_req.id
        ),
    )


def to_core_create_task_push_notification_config_request(
    compat_req: types_v03.SetTaskPushNotificationConfigRequest,
) -> pb2_v10.TaskPushNotificationConfig:
    """Convert create task push notification config request to v1.0 core type."""
    core_req = pb2_v10.TaskPushNotificationConfig(
        task_id=compat_req.params.task_id
    )
    if compat_req.params.push_notification_config:
        _populate_core_push_notification_config(
            core_req, compat_req.params.push_notification_config
        )
    return core_req


def to_compat_create_task_push_notification_config_request(
    core_req: pb2_v10.TaskPushNotificationConfig,
    request_id: str | int,
) -> types_v03.SetTaskPushNotificationConfigRequest:
    """Convert create task push notification config request to v0.3 compat type."""
    return types_v03.SetTaskPushNotificationConfigRequest(
        id=request_id,
        params=types_v03.TaskPushNotificationConfig(
            task_id=core_req.task_id,
            push_notification_config=to_compat_push_notification_config(
                core_req
            ),
        ),
    )


def to_core_subscribe_to_task_request(
    compat_req: types_v03.TaskResubscriptionRequest,
) -> pb2_v10.SubscribeToTaskRequest:
    """Convert subscribe to task request to v1.0 core type."""
    return pb2_v10.SubscribeToTaskRequest(id=compat_req.params.id)


def to_compat_subscribe_to_task_request(
    core_req: pb2_v10.SubscribeToTaskRequest, request_id: str | int
) -> types_v03.TaskResubscriptionRequest:
    """Convert subscribe to task request to v0.3 compat type."""
    return types_v03.TaskResubscriptionRequest(
        id=request_id, params=types_v03.TaskIdParams(id=core_req.id)
    )


def to_core_list_task_push_notification_config_request(
    compat_req: types_v03.ListTaskPushNotificationConfigRequest,
) -> pb2_v10.ListTaskPushNotificationConfigsRequest:
    """Convert list task push notification config request to v1.0 core type."""
    core_req = pb2_v10.ListTaskPushNotificationConfigsRequest()
    if compat_req.params.id:
        core_req.task_id = compat_req.params.id
    return core_req


def to_compat_list_task_push_notification_config_request(
    core_req: pb2_v10.ListTaskPushNotificationConfigsRequest,
    request_id: str | int,
) -> types_v03.ListTaskPushNotificationConfigRequest:
    """Convert list task push notification config request to v0.3 compat type."""
    return types_v03.ListTaskPushNotificationConfigRequest(
        id=request_id,
        params=types_v03.ListTaskPushNotificationConfigParams(
            id=core_req.task_id
        ),
    )


def to_core_list_task_push_notification_config_response(
    compat_res: types_v03.ListTaskPushNotificationConfigResponse,
) -> pb2_v10.ListTaskPushNotificationConfigsResponse:
    """Convert list task push notification config response to v1.0 core type."""
    core_res = pb2_v10.ListTaskPushNotificationConfigsResponse()
    root = compat_res.root
    if isinstance(
        root, types_v03.ListTaskPushNotificationConfigSuccessResponse
    ):
        for c in root.result:
            core_res.configs.append(to_core_task_push_notification_config(c))
    return core_res


def to_compat_list_task_push_notification_config_response(
    core_res: pb2_v10.ListTaskPushNotificationConfigsResponse,
    request_id: str | int | None = None,
) -> types_v03.ListTaskPushNotificationConfigResponse:
    """Convert list task push notification config response to v0.3 compat type."""
    return types_v03.ListTaskPushNotificationConfigResponse(
        root=types_v03.ListTaskPushNotificationConfigSuccessResponse(
            id=request_id,
            result=[
                to_compat_task_push_notification_config(c)
                for c in core_res.configs
            ],
        )
    )


def to_core_send_message_response(
    compat_res: types_v03.SendMessageResponse,
) -> pb2_v10.SendMessageResponse:
    """Convert send message response to v1.0 core type."""
    core_res = pb2_v10.SendMessageResponse()
    root = compat_res.root
    if isinstance(root, types_v03.SendMessageSuccessResponse):
        if isinstance(root.result, types_v03.Task):
            _populate_core_task(core_res.task, root.result)
        else:
            _populate_core_message(core_res.message, root.result)
    return core_res


def to_compat_send_message_response(
    core_res: pb2_v10.SendMessageResponse, request_id: str | int | None = None
) -> types_v03.SendMessageResponse:
    """Convert send message response to v0.3 compat type."""
    if core_res.HasField('task'):
        result_task = to_compat_task(core_res.task)
        return types_v03.SendMessageResponse(
            root=types_v03.SendMessageSuccessResponse(
                id=request_id, result=result_task
            )
        )
    result_msg = to_compat_message(core_res.message)
    return types_v03.SendMessageResponse(
        root=types_v03.SendMessageSuccessResponse(
            id=request_id, result=result_msg
        )
    )


def to_core_stream_response(
    compat_res: types_v03.SendStreamingMessageSuccessResponse,
) -> pb2_v10.StreamResponse:
    """Convert stream response to v1.0 core type."""
    core_res = pb2_v10.StreamResponse()
    root = compat_res.result

    if isinstance(root, types_v03.TaskArtifactUpdateEvent):
        _populate_core_task_artifact_update_event(
            core_res.artifact_update, root
        )
    elif isinstance(root, types_v03.TaskStatusUpdateEvent):
        _populate_core_task_status_update_event(core_res.status_update, root)
    elif isinstance(root, types_v03.Message):
        _populate_core_message(core_res.message, root)
    elif isinstance(root, types_v03.Task):
        _populate_core_task(core_res.task, root)

    return core_res


def to_compat_stream_response(
    core_res: pb2_v10.StreamResponse, request_id: str | int | None = None
) -> types_v03.SendStreamingMessageSuccessResponse:
    """Convert stream response to v0.3 compat type."""
    which = core_res.WhichOneof('payload')
    if which == 'message':
        return types_v03.SendStreamingMessageSuccessResponse(
            id=request_id, result=to_compat_message(core_res.message)
        )
    if which == 'task':
        return types_v03.SendStreamingMessageSuccessResponse(
            id=request_id, result=to_compat_task(core_res.task)
        )
    if which == 'status_update':
        return types_v03.SendStreamingMessageSuccessResponse(
            id=request_id,
            result=to_compat_task_status_update_event(core_res.status_update),
        )
    if which == 'artifact_update':
        return types_v03.SendStreamingMessageSuccessResponse(
            id=request_id,
            result=to_compat_task_artifact_update_event(
                core_res.artifact_update
            ),
        )

    raise ValueError(f'Unknown stream response event type: {which}')


def to_core_get_extended_agent_card_request(
    compat_req: types_v03.GetAuthenticatedExtendedCardRequest,
) -> pb2_v10.GetExtendedAgentCardRequest:
    """Convert get extended agent card request to v1.0 core type."""
    return pb2_v10.GetExtendedAgentCardRequest()


def to_compat_get_extended_agent_card_request(
    core_req: pb2_v10.GetExtendedAgentCardRequest, request_id: str | int
) -> types_v03.GetAuthenticatedExtendedCardRequest:
    """Convert get extended agent card request to v0.3 compat type."""
    return types_v03.GetAuthenticatedExtendedCardRequest(id=request_id)
