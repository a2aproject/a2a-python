import json
import logging

from collections.abc import AsyncGenerator
from typing import Any, NoReturn
from uuid import uuid4

from jsonrpc.jsonrpc2 import JSONRPC20Request

from a2a.client.client import ClientCallContext
from a2a.client.errors import A2AClientError
from a2a.client.transports.base import ClientTransport
from a2a.client.transports.http_helpers import (
    get_http_args,
    send_http_request,
    send_http_stream_request,
)
from a2a.compat.v0_3 import conversions
from a2a.compat.v0_3 import types as types_v03
from a2a.compat.v0_3.extension_headers import add_legacy_extension_header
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
    SendMessageRequest,
    SendMessageResponse,
    StreamResponse,
    SubscribeToTaskRequest,
    Task,
    TaskPushNotificationConfig,
)
from a2a.utils._httpx_compat import AsyncClient, HTTPStatusError
from a2a.utils.constants import PROTOCOL_VERSION_0_3, VERSION_HEADER
from a2a.utils.errors import JSON_RPC_ERROR_CODE_MAP
from a2a.utils.task import apply_history_length
from a2a.utils.telemetry import SpanKind, trace_class


logger = logging.getLogger(__name__)

_JSON_RPC_ERROR_CODE_TO_A2A_ERROR = {
    code: error_type for error_type, code in JSON_RPC_ERROR_CODE_MAP.items()
}


def _infer_stream_event_kind(result: dict[str, Any]) -> str | None:
    """Guesses the `kind` of a stream event from a server that omits it."""
    if 'taskId' in result and 'final' in result:
        return 'status-update'
    if 'taskId' in result and 'artifact' in result:
        return 'artifact-update'
    if 'messageId' in result:
        return 'message'
    if 'id' in result:
        return 'task'
    return None


@trace_class(kind=SpanKind.CLIENT)
class CompatJsonRpcTransport(ClientTransport):
    """A backward compatible JSON-RPC transport for A2A v0.3."""

    def __init__(
        self,
        httpx_client: AsyncClient,
        agent_card: AgentCard | None,
        url: str,
        *,
        is_shared_httpx: bool = False,
    ):
        """Initializes the CompatJsonRpcTransport."""
        self.url = url
        self.httpx_client = httpx_client
        self.agent_card = agent_card
        self.is_shared_httpx = is_shared_httpx

    async def send_message(
        self,
        request: SendMessageRequest,
        *,
        context: ClientCallContext | None = None,
    ) -> SendMessageResponse:
        """Sends a non-streaming message request to the agent."""
        req_v03 = conversions.to_compat_send_message_request(
            request, request_id=0
        )

        rpc_request = JSONRPC20Request(
            method='message/send',
            params=req_v03.params.model_dump(
                by_alias=True, exclude_none=True, mode='json'
            ),
            _id=str(uuid4()),
        )
        response_data = await self._send_request(
            dict(rpc_request.data), context
        )
        result_dict = response_data['result']
        if not isinstance(result_dict, dict):
            return SendMessageResponse()

        kind = result_dict.get('kind')

        # Fallback for old servers that might omit kind
        if not kind:
            if 'messageId' in result_dict:
                kind = 'message'
            elif 'id' in result_dict:
                kind = 'task'

        if kind == 'task':
            return SendMessageResponse(
                task=apply_history_length(
                    conversions.to_core_task(
                        types_v03.Task.model_validate(result_dict)
                    ),
                    request.configuration,
                )
            )
        if kind == 'message':
            return SendMessageResponse(
                message=conversions.to_core_message(
                    types_v03.Message.model_validate(result_dict)
                )
            )

        return SendMessageResponse()

    async def send_message_streaming(
        self,
        request: SendMessageRequest,
        *,
        context: ClientCallContext | None = None,
    ) -> AsyncGenerator[StreamResponse]:
        """Sends a streaming message request to the agent and yields responses as they arrive."""
        req_v03 = conversions.to_compat_send_message_request(
            request, request_id=0
        )

        rpc_request = JSONRPC20Request(
            method='message/stream',
            params=req_v03.params.model_dump(
                by_alias=True, exclude_none=True, mode='json'
            ),
            _id=str(uuid4()),
        )
        async for event in self._send_stream_request(
            dict(rpc_request.data),
            context,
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
        req_v03 = conversions.to_compat_get_task_request(request, request_id=0)

        rpc_request = JSONRPC20Request(
            method='tasks/get',
            params=req_v03.params.model_dump(
                by_alias=True, exclude_none=True, mode='json'
            ),
            _id=str(uuid4()),
        )
        response_data = await self._send_request(
            dict(rpc_request.data), context
        )
        result = response_data['result']
        # v0.3 reads history_length=0 as unlimited, so apply the v1.0
        # semantics to the task that comes back.
        return apply_history_length(
            conversions.to_core_task(types_v03.Task.model_validate(result)),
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
            'ListTasks is not supported in A2A v0.3 JSONRPC.'
        )

    async def cancel_task(
        self,
        request: CancelTaskRequest,
        *,
        context: ClientCallContext | None = None,
    ) -> Task:
        """Requests the agent to cancel a specific task."""
        req_v03 = conversions.to_compat_cancel_task_request(
            request, request_id=0
        )

        rpc_request = JSONRPC20Request(
            method='tasks/cancel',
            params=req_v03.params.model_dump(
                by_alias=True, exclude_none=True, mode='json'
            ),
            _id=str(uuid4()),
        )
        response_data = await self._send_request(
            dict(rpc_request.data), context
        )
        result = response_data['result']

        return conversions.to_core_task(types_v03.Task.model_validate(result))

    async def create_task_push_notification_config(
        self,
        request: TaskPushNotificationConfig,
        *,
        context: ClientCallContext | None = None,
    ) -> TaskPushNotificationConfig:
        """Sets or updates the push notification configuration for a specific task."""
        req_v03 = (
            conversions.to_compat_create_task_push_notification_config_request(
                request, request_id=0
            )
        )
        rpc_request = JSONRPC20Request(
            method='tasks/pushNotificationConfig/set',
            params=req_v03.params.model_dump(
                by_alias=True, exclude_none=True, mode='json'
            ),
            _id=str(uuid4()),
        )
        response_data = await self._send_request(
            dict(rpc_request.data), context
        )
        result = response_data['result']

        return conversions.to_core_task_push_notification_config(
            types_v03.TaskPushNotificationConfig.model_validate(result)
        )

    async def get_task_push_notification_config(
        self,
        request: GetTaskPushNotificationConfigRequest,
        *,
        context: ClientCallContext | None = None,
    ) -> TaskPushNotificationConfig:
        """Retrieves the push notification configuration for a specific task."""
        req_v03 = (
            conversions.to_compat_get_task_push_notification_config_request(
                request, request_id=0
            )
        )
        rpc_request = JSONRPC20Request(
            method='tasks/pushNotificationConfig/get',
            params=req_v03.params.model_dump(
                by_alias=True, exclude_none=True, mode='json'
            ),
            _id=str(uuid4()),
        )
        response_data = await self._send_request(
            dict(rpc_request.data), context
        )
        result = response_data['result']

        return conversions.to_core_task_push_notification_config(
            types_v03.TaskPushNotificationConfig.model_validate(result)
        )

    async def list_task_push_notification_configs(
        self,
        request: ListTaskPushNotificationConfigsRequest,
        *,
        context: ClientCallContext | None = None,
    ) -> ListTaskPushNotificationConfigsResponse:
        """Lists push notification configurations for a specific task."""
        req_v03 = (
            conversions.to_compat_list_task_push_notification_config_request(
                request, request_id=0
            )
        )
        rpc_request = JSONRPC20Request(
            method='tasks/pushNotificationConfig/list',
            params=req_v03.params.model_dump(
                by_alias=True, exclude_none=True, mode='json'
            ),
            _id=str(uuid4()),
        )
        response_data = await self._send_request(
            dict(rpc_request.data), context
        )
        configs_data = response_data['result']
        if not isinstance(configs_data, list):
            return ListTaskPushNotificationConfigsResponse()

        response = ListTaskPushNotificationConfigsResponse()
        for config_data in configs_data:
            response.configs.append(
                conversions.to_core_task_push_notification_config(
                    types_v03.TaskPushNotificationConfig.model_validate(
                        config_data
                    )
                )
            )
        return response

    async def delete_task_push_notification_config(
        self,
        request: DeleteTaskPushNotificationConfigRequest,
        *,
        context: ClientCallContext | None = None,
    ) -> None:
        """Deletes the push notification configuration for a specific task."""
        req_v03 = (
            conversions.to_compat_delete_task_push_notification_config_request(
                request, request_id=0
            )
        )
        rpc_request = JSONRPC20Request(
            method='tasks/pushNotificationConfig/delete',
            params=req_v03.params.model_dump(
                by_alias=True, exclude_none=True, mode='json'
            ),
            _id=str(uuid4()),
        )
        # A v0.3 server answers a successful delete with a null result.
        await self._send_request(
            dict(rpc_request.data), context, allow_null_result=True
        )

    async def subscribe(
        self,
        request: SubscribeToTaskRequest,
        *,
        context: ClientCallContext | None = None,
    ) -> AsyncGenerator[StreamResponse]:
        """Reconnects to get task updates."""
        req_v03 = conversions.to_compat_subscribe_to_task_request(
            request, request_id=0
        )
        rpc_request = JSONRPC20Request(
            method='tasks/resubscribe',
            params=req_v03.params.model_dump(
                by_alias=True, exclude_none=True, mode='json'
            ),
            _id=str(uuid4()),
        )
        async for event in self._send_stream_request(
            dict(rpc_request.data),
            context,
        ):
            yield event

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

        rpc_request = JSONRPC20Request(
            method='agent/getAuthenticatedExtendedCard',
            params={},
            _id=str(uuid4()),
        )
        response_data = await self._send_request(
            dict(rpc_request.data), context
        )
        result = response_data['result']

        card = conversions.to_core_agent_card(
            types_v03.AgentCard.model_validate(result)
        )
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

    def _create_jsonrpc_error(self, error_dict: dict[str, Any]) -> Exception:
        """Raises a specific error based on jsonrpc error code."""
        code = error_dict.get('code')
        message = error_dict.get('message', 'Unknown Error')
        data = error_dict.get('data')

        if isinstance(code, int):
            error_class = _JSON_RPC_ERROR_CODE_TO_A2A_ERROR.get(code)
            if error_class:
                return error_class(
                    message, data=data if isinstance(data, dict) else None
                )

        return A2AClientError(message)

    def _check_jsonrpc_response(
        self, response_data: Any, *, allow_null_result: bool = False
    ) -> dict[str, Any]:
        """Returns a JSON-RPC success response, raising A2A errors otherwise.

        A missing or null ``result`` is accepted only with ``allow_null_result``.
        """
        if not isinstance(response_data, dict):
            raise A2AClientError(
                'Invalid JSON-RPC response: expected an object, got '
                f'{type(response_data).__name__}'
            )
        error = response_data.get('error')
        if error:
            if not isinstance(error, dict):
                raise A2AClientError(
                    f'Invalid JSON-RPC response: error is not an object: '
                    f'{error!r}'
                )
            raise self._create_jsonrpc_error(error)
        if response_data.get('result') is None and not allow_null_result:
            raise A2AClientError(
                "Invalid JSON-RPC response: 'result' is missing or null"
            )
        return response_data

    def _handle_http_error(self, e: HTTPStatusError) -> NoReturn:
        """Raises the A2A error a non-2xx JSON-RPC error body carries, else HTTP Error."""
        try:
            body = e.response.json()
        except (
            ValueError,
            RecursionError,
        ):  # Not JSON, not valid UTF-8, or nested too deeply.
            body = None
        error = (
            body.get('error')
            if isinstance(body, dict) and body.get('jsonrpc') == '2.0'
            else None
        )
        if isinstance(error, dict):
            code = error.get('code')
            if (
                isinstance(code, int)
                and code in _JSON_RPC_ERROR_CODE_TO_A2A_ERROR
            ):
                raise self._create_jsonrpc_error(error) from e
        raise A2AClientError(f'HTTP Error: {e.response.status_code}') from e

    async def _send_stream_request(
        self,
        json_data: dict[str, Any],
        context: ClientCallContext | None = None,
    ) -> AsyncGenerator[StreamResponse]:
        """Sends an HTTP stream request."""
        http_kwargs = get_http_args(context)
        http_kwargs.setdefault('headers', {})
        http_kwargs['headers'][VERSION_HEADER.lower()] = PROTOCOL_VERSION_0_3
        add_legacy_extension_header(http_kwargs['headers'])

        async for sse_data in send_http_stream_request(
            self.httpx_client,
            'POST',
            self.url,
            self._handle_http_error,
            self._handle_sse_error,
            json=json_data,
            **http_kwargs,
        ):
            try:
                data = json.loads(sse_data)
            except (json.JSONDecodeError, RecursionError) as e:
                raise A2AClientError(
                    f'Invalid JSON-RPC response in SSE stream: {e}'
                ) from e
            # _check_jsonrpc_response skips a falsy error, but the stream
            # raises for any error that is not null.
            has_error = isinstance(data, dict) and 'error' in data
            if has_error and data['error'] is not None:
                error = data['error']
                if not isinstance(error, dict):
                    raise A2AClientError(
                        f'Invalid JSON-RPC response: error is not an object: '
                        f'{error!r}'
                    )
                raise self._create_jsonrpc_error(error)
            # A null error is no error only beside a real result.
            data = self._check_jsonrpc_response(
                data, allow_null_result=not has_error
            )

            result_dict = data.get('result', {})
            if not isinstance(result_dict, dict):
                continue

            kind = result_dict.get('kind') or _infer_stream_event_kind(
                result_dict
            )

            result: (
                types_v03.Task
                | types_v03.Message
                | types_v03.TaskStatusUpdateEvent
                | types_v03.TaskArtifactUpdateEvent
            )
            if kind == 'task':
                result = types_v03.Task.model_validate(result_dict)
            elif kind == 'message':
                result = types_v03.Message.model_validate(result_dict)
            elif kind == 'status-update':
                result = types_v03.TaskStatusUpdateEvent.model_validate(
                    result_dict
                )
            elif kind == 'artifact-update':
                result = types_v03.TaskArtifactUpdateEvent.model_validate(
                    result_dict
                )
            else:
                continue

            yield conversions.to_core_stream_response(
                types_v03.SendStreamingMessageSuccessResponse(result=result)
            )

    def _handle_sse_error(self, sse_data: str) -> NoReturn:
        """Handles SSE error events by parsing JSON-RPC error payload and raising the appropriate domain error."""
        try:
            response_data = json.loads(sse_data)
        except (json.JSONDecodeError, RecursionError):
            response_data = None
        if isinstance(response_data, dict) and isinstance(
            response_data.get('error'), dict
        ):
            raise self._create_jsonrpc_error(response_data['error'])
        raise A2AClientError(f'SSE stream error: {sse_data}')

    async def _send_request(
        self,
        json_data: dict[str, Any],
        context: ClientCallContext | None = None,
        *,
        allow_null_result: bool = False,
    ) -> dict[str, Any]:
        """Sends a JSON-RPC request and returns the checked success response."""
        http_kwargs = get_http_args(context)
        http_kwargs.setdefault('headers', {})
        http_kwargs['headers'][VERSION_HEADER.lower()] = PROTOCOL_VERSION_0_3
        add_legacy_extension_header(http_kwargs['headers'])

        request = self.httpx_client.build_request(
            'POST',
            self.url,
            json=json_data,
            **http_kwargs,
        )
        response_data = await send_http_request(
            self.httpx_client, request, self._handle_http_error
        )
        return self._check_jsonrpc_response(
            response_data, allow_null_result=allow_null_result
        )
