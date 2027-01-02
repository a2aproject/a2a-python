import asyncio
import logging
import math
import time

from base64 import b64encode
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from typing import Any

from google.protobuf import timestamp_pb2
from google.protobuf.json_format import MessageToDict, SerializeToJsonError

from a2a.plugins.manager import PluginManager, get_global
from a2a.plugins.types import PushRequest, PushResult
from a2a.server.context import ServerCallContext
from a2a.server.tasks.push_notification_config_store import (
    PushNotificationConfigStore,
)
from a2a.server.tasks.push_notification_sender import (
    PushNotificationEvent,
    PushNotificationSender,
)
from a2a.types.a2a_pb2 import (
    Artifact,
    Message,
    Part,
    Role,
    Task,
    TaskArtifactUpdateEvent,
    TaskPushNotificationConfig,
    TaskState,
    TaskStatus,
    TaskStatusUpdateEvent,
)
from a2a.utils._httpx_compat import AsyncClient
from a2a.utils.proto_utils import to_stream_response


logger = logging.getLogger(__name__)

_UTC = timezone.utc
_fromtimestamp = datetime.fromtimestamp
_b64encode = b64encode
_isfinite = math.isfinite
_isnan = math.isnan

_MIN_TIMESTAMP_SECONDS = -62135596800
_MAX_TIMESTAMP_SECONDS = 253402300799
_MAX_TIMESTAMP_NANOS = 999_999_999
_NANOS_PER_MS = 1_000_000
_NANOS_PER_US = 1_000

_TASK_STATE_NAMES: dict[int, str] = {
    value.number: value.name
    for value in TaskState.DESCRIPTOR.values
    if value.number != TaskState.TASK_STATE_UNSPECIFIED
}

_ROLE_NAMES: dict[int, str] = {
    value.number: value.name
    for value in Role.DESCRIPTOR.values
    if value.number != Role.ROLE_UNSPECIFIED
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
        try:
            return ts.ToJsonString()
        except ValueError as exc:
            raise SerializeToJsonError(
                f'Failed to serialize timestamp field: {exc}'
            ) from exc
    iso = _fromtimestamp(seconds, _UTC).isoformat()
    if nanos == 0:
        return f'{iso[:19]}Z'
    if nanos % _NANOS_PER_MS == 0:
        return f'{iso[:19]}.{nanos // _NANOS_PER_MS:03d}Z'
    if nanos % _NANOS_PER_US == 0:
        return f'{iso[:19]}.{nanos // _NANOS_PER_US:06d}Z'
    return f'{iso[:19]}.{nanos:09d}Z'


def _serialize_value(value: Any) -> Any:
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


def _serialize_struct(struct: Any) -> dict[str, Any]:
    """Converts a google.protobuf.Struct to a Python dictionary."""
    return {key: _serialize_value(val) for key, val in struct.fields.items()}


def _serialize_part(part: Part) -> dict[str, Any]:
    """Converts a Part protobuf message to its ProtoJSON dictionary."""
    result: dict[str, Any] = {}
    if part.HasField('text'):
        result['text'] = part.text
    elif part.HasField('raw'):
        result['raw'] = _b64encode(part.raw).decode('ascii')
    elif part.HasField('url'):
        result['url'] = part.url
    elif part.HasField('data'):
        result['data'] = _serialize_value(part.data)
    if part.HasField('metadata'):
        result['metadata'] = _serialize_struct(part.metadata)
    if part.filename:
        result['filename'] = part.filename
    if part.media_type:
        result['mediaType'] = part.media_type
    return result


def _serialize_message(message: Message) -> dict[str, Any]:
    """Converts a Message protobuf to its ProtoJSON dictionary."""
    result: dict[str, Any] = {}
    if message.role:
        role_name = _ROLE_NAMES.get(message.role)
        if role_name is None:
            return MessageToDict(message)
        result['role'] = role_name
    if message.extensions:
        result['extensions'] = list(message.extensions)
    if message.message_id:
        result['messageId'] = message.message_id
    if message.context_id:
        result['contextId'] = message.context_id
    if message.task_id:
        result['taskId'] = message.task_id
    if message.parts:
        result['parts'] = [_serialize_part(p) for p in message.parts]
    if message.HasField('metadata'):
        result['metadata'] = _serialize_struct(message.metadata)
    if message.reference_task_ids:
        result['referenceTaskIds'] = list(message.reference_task_ids)
    return result


def _serialize_artifact(artifact: Artifact) -> dict[str, Any]:
    """Converts an Artifact protobuf to its ProtoJSON dictionary."""
    result: dict[str, Any] = {}
    if artifact.artifact_id:
        result['artifactId'] = artifact.artifact_id
    if artifact.name:
        result['name'] = artifact.name
    if artifact.description:
        result['description'] = artifact.description
    if artifact.parts:
        result['parts'] = [_serialize_part(p) for p in artifact.parts]
    if artifact.HasField('metadata'):
        result['metadata'] = _serialize_struct(artifact.metadata)
    if artifact.extensions:
        result['extensions'] = list(artifact.extensions)
    return result


def _serialize_status(status: TaskStatus) -> dict[str, Any]:
    """Converts a TaskStatus protobuf to its ProtoJSON dictionary."""
    result: dict[str, Any] = {}
    if status.state:
        state_name = _TASK_STATE_NAMES.get(status.state)
        if state_name is None:
            return MessageToDict(status)
        result['state'] = state_name
    if status.HasField('message'):
        result['message'] = _serialize_message(status.message)
    if status.HasField('timestamp'):
        result['timestamp'] = _format_timestamp(status.timestamp)
    return result


def _serialize_task(task: Task) -> dict[str, Any]:
    """Converts a Task protobuf to its ProtoJSON dictionary."""
    result: dict[str, Any] = {}
    if task.id:
        result['id'] = task.id
    if task.context_id:
        result['contextId'] = task.context_id
    if task.HasField('status'):
        result['status'] = _serialize_status(task.status)
    if task.artifacts:
        result['artifacts'] = [_serialize_artifact(a) for a in task.artifacts]
    if task.history:
        result['history'] = [_serialize_message(m) for m in task.history]
    if task.HasField('metadata'):
        result['metadata'] = _serialize_struct(task.metadata)
    return result


def _serialize_status_update(event: TaskStatusUpdateEvent) -> dict[str, Any]:
    """Converts a TaskStatusUpdateEvent to its ProtoJSON dictionary."""
    result: dict[str, Any] = {}
    if event.task_id:
        result['taskId'] = event.task_id
    if event.context_id:
        result['contextId'] = event.context_id
    if event.HasField('status'):
        result['status'] = _serialize_status(event.status)
    if event.HasField('metadata'):
        result['metadata'] = _serialize_struct(event.metadata)
    return result


def _serialize_artifact_update(
    event: TaskArtifactUpdateEvent,
) -> dict[str, Any]:
    """Converts a TaskArtifactUpdateEvent to its ProtoJSON dictionary."""
    result: dict[str, Any] = {}
    if event.task_id:
        result['taskId'] = event.task_id
    if event.context_id:
        result['contextId'] = event.context_id
    if event.HasField('artifact'):
        result['artifact'] = _serialize_artifact(event.artifact)
    if event.append:
        result['append'] = True
    if event.last_chunk:
        result['lastChunk'] = True
    if event.HasField('metadata'):
        result['metadata'] = _serialize_struct(event.metadata)
    return result


def _serialize_event(event: PushNotificationEvent) -> dict[str, Any]:
    """Serializes a push notification event as a StreamResponse ProtoJSON dict."""
    if isinstance(event, Task):
        return {'task': _serialize_task(event)}
    if isinstance(event, TaskStatusUpdateEvent):
        return {'statusUpdate': _serialize_status_update(event)}
    if isinstance(event, TaskArtifactUpdateEvent):
        return {'artifactUpdate': _serialize_artifact_update(event)}
    if isinstance(event, Message):
        return {'message': _serialize_message(event)}
    return MessageToDict(to_stream_response(event))


class BasePushNotificationSender(PushNotificationSender):
    """Base implementation of PushNotificationSender interface."""

    def __init__(
        self,
        httpx_client: AsyncClient,
        config_store: PushNotificationConfigStore,
        context: ServerCallContext | None = None,
        *,
        push_url_validator: Callable[[str], Awaitable[bool]] | None = None,
        plugins: PluginManager | None = None,
    ) -> None:
        """Initializes the BasePushNotificationSender.

        Args:
            httpx_client: An async HTTP client instance to send notifications.
            config_store: A PushNotificationConfigStore instance to
              retrieve configurations.
            context: Deprecated and ignored. Accepted only for
              backward compatibility with 1.0 callers that constructed
              the sender with a (typically dummy) ServerCallContext.
              Pass None (the default) in new code. A non-None
              value logs a deprecation warning and is otherwise
              ignored.
            push_url_validator: Async callable that returns True to
              accept a push URL, or False to reject it. Defaults to
              None (no library screening). The spec lists these checks
              as SHOULD, so deployments that want the built-in policy
              should pass ``validate_push_notification_url``.
            plugins: Plugin manager whose `PushPlugin` hooks run for every
              delivery, whichever request handler uses this sender.
              Defaults to the global manager at construction time; it is
              independent of the manager passed to the request handler.
        """
        if context is not None:
            logger.warning(
                'BasePushNotificationSender no longer uses the context '
                'parameter; it is accepted only for backward compatibility '
                'with 1.0 and will be removed in a future major version. '
                'Push notifications now fan out across all owners via '
                'PushNotificationConfigStore.get_info_for_dispatch; the '
                'caller identity is not carried into dispatch. Drop the '
                'context argument from the constructor call.'
            )
        self._client = httpx_client
        self._config_store = config_store
        self._push_url_validator = push_url_validator
        self._plugins = plugins if plugins is not None else get_global()

    async def send_notification(
        self, task_id: str, event: PushNotificationEvent
    ) -> None:
        """Sends a push notification for an event if configuration exists.

        Best-effort by design: failures to read the configuration store or
        to deliver a notification are logged and do not raise.
        """
        try:
            push_configs = await self._config_store.get_info_for_dispatch(
                task_id
            )
        except Exception:
            # Push delivery is best-effort: an infrastructure failure while
            # reading the config store must not propagate into the task
            # lifecycle.
            logger.exception(
                'Failed to read push notification configs for task_id=%s; '
                'skipping push notification delivery.',
                task_id,
            )
            return
        if not push_configs:
            return

        payload_cache: list[dict[str, Any]] | None = (
            [] if len(push_configs) > 1 else None
        )
        if len(push_configs) == 1:
            ok = await self._dispatch_notification(
                event, push_configs[0], task_id, payload_cache
            )
            if not ok:
                logger.warning(
                    'Some push notifications failed to send for task_id=%s',
                    task_id,
                )
            return

        awaitables = [
            self._dispatch_notification(
                event, push_info, task_id, payload_cache
            )
            for push_info in push_configs
        ]
        results = await asyncio.gather(*awaitables)

        if not all(results):
            logger.warning(
                'Some push notifications failed to send for task_id=%s', task_id
            )

    async def _dispatch_notification(
        self,
        event: PushNotificationEvent,
        push_info: TaskPushNotificationConfig,
        task_id: str,
        payload_cache: list[dict[str, Any]] | None = None,
    ) -> bool:
        url = push_info.url
        if self._push_url_validator is not None:
            try:
                accepted = await self._push_url_validator(url)
            except Exception:
                logger.exception(
                    'Push URL validator raised for task_id=%s, URL: %s. '
                    'Failing closed and treating the URL as rejected.',
                    task_id,
                    url,
                )
                return False
            if not accepted:
                return False
        plugins = self._plugins if self._plugins.has_push_hooks else None
        request = PushRequest(
            task_id, url, self._build_headers(push_info, task_id), event
        )

        if plugins is not None:
            # before_push_send may add headers or set request.skip. The
            # validated URL is captured above and cannot be redirected.
            try:
                await plugins.before_push_send(request)
            except Exception as e:
                logger.exception(
                    'Push plugin failed before sending for task_id=%s to '
                    'URL: %s.',
                    task_id,
                    url,
                )
                await self._report(plugins, PushResult(request, 0.0, None, e))
                return False
            if request.skip:
                logger.debug(
                    'Push-notification for task_id=%s to URL: %s skipped by a '
                    'plugin',
                    task_id,
                    url,
                )
                await self._report(
                    plugins, PushResult(request, 0.0, None, None, skipped=True)
                )
                return True

        start = time.monotonic() if plugins is not None else 0.0
        status_code: int | None = None
        error: Exception | None = None
        try:
            if payload_cache is not None:
                if not payload_cache:
                    payload_cache.append(_serialize_event(event))
                payload = payload_cache[0]
            else:
                payload = _serialize_event(event)
            response = await self._client.post(
                url,
                json=payload,
                headers=request.headers,
            )
            status_code = response.status_code
            response.raise_for_status()
        except Exception as e:
            error = e
            logger.exception(
                'Error sending push-notification for task_id=%s to URL: %s.',
                task_id,
                url,
            )
        else:
            logger.info(
                'Push-notification sent for task_id=%s to URL: %s', task_id, url
            )
        if plugins is not None:
            await self._report(
                plugins,
                PushResult(
                    request, time.monotonic() - start, status_code, error
                ),
            )
        return error is None

    def _build_headers(
        self, push_info: TaskPushNotificationConfig, task_id: str
    ) -> dict[str, str]:
        """Builds the delivery headers from the push config."""
        headers: dict[str, str] = {}
        if push_info.token:
            headers['X-A2A-Notification-Token'] = push_info.token
        auth = push_info.authentication
        if push_info.HasField('authentication'):
            if auth.scheme and auth.credentials:
                headers['Authorization'] = f'{auth.scheme} {auth.credentials}'
            elif auth.scheme:
                logger.warning(
                    'Push config %s sets an authentication scheme with no '
                    'credentials; sending no Authorization header for '
                    'task_id=%s',
                    push_info.id,
                    task_id,
                )
        return headers

    @staticmethod
    async def _report(plugins: PluginManager, result: PushResult) -> None:
        """Calls on_push_sent, keeping a raising manager from failing delivery."""
        try:
            await plugins.on_push_sent(result)
        except Exception:
            logger.exception('Push plugin failed in on_push_sent')
