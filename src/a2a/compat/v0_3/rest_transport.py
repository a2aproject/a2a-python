import contextlib
import json
import logging

from collections.abc import AsyncGenerator
from typing import Any, NoReturn
from urllib.parse import quote

import httpx

from google.protobuf.json_format import MessageToDict, Parse, ParseDict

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
from a2a.utils._httpx_compat import (
    HTTP_STATUS_ERROR,
    RESPONSE_NOT_READ,
    STREAM_CLOSED,
    AsyncClient,
    HTTPStatusError,
    Request,
)
from a2a.utils.constants import PROTOCOL_VERSION_0_3, VERSION_HEADER
from a2a.utils.errors import JSON_RPC_ERROR_CODE_MAP, MethodNotFoundError
from a2a.utils.proto_utils import warn_on_missing_required_fields
from a2a.utils.task import apply_history_length
from a2a.utils.telemetry import SpanKind, trace_class


logger = logging.getLogger(__name__)

_A2A_ERROR_NAME_TO_CLS = {
    error_type.__name__: error_type for error_type in JSON_RPC_ERROR_CODE_MAP
}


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

        response_data = await self._execute_request(
            'POST',
            '/v1/message:send',
            context=context,
            json=MessageToDict(req_proto),
        )

        resp_proto = ParseDict(
            response_data,
            a2a_v0_3_pb2.SendMessageResponse(),
            ignore_unknown_fields=True,
        )
        which = resp_proto.WhichOneof('payload')
        if which == 'task':
            return SendMessageResponse(
                task=apply_history_length(
                    conversions.to_core_task(
                        proto_utils.FromProto.task(resp_proto.task)
                    ),
                    request.configuration,
                )
            )
        if which == 'msg':
            return SendMessageResponse(
                message=conversions.to_core_message(
                    proto_utils.FromProto.message(resp_proto.msg)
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
        req_proto = a2a_v0_3_pb2.SendMessageRequest(
            request=proto_utils.ToProto.message(req_v03.params.message),
            configuration=proto_utils.ToProto.message_send_configuration(
                req_v03.params.configuration
            ),
            metadata=proto_utils.ToProto.metadata(req_v03.params.metadata),
        )

        async for event in self._send_stream_request(
            'POST',
            '/v1/message:stream',
            context=context,
            json=MessageToDict(req_proto),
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
        resp_proto = ParseDict(
            response_data, a2a_v0_3_pb2.Task(), ignore_unknown_fields=True
        )
        # v0.3 reads history_length=0 as unlimited, so apply the v1.0
        # semantics to the task that comes back.
        return apply_history_length(
            conversions.to_core_task(proto_utils.FromProto.task(resp_proto)),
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
        resp_proto = ParseDict(
            response_data, a2a_v0_3_pb2.Task(), ignore_unknown_fields=True
        )
        return conversions.to_core_task(proto_utils.FromProto.task(resp_proto))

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
        req_proto = a2a_v0_3_pb2.CreateTaskPushNotificationConfigRequest(
            parent=f'tasks/{request.task_id}',
            config_id=req_v03.params.push_notification_config.id,
            config=proto_utils.ToProto.task_push_notification_config(
                req_v03.params
            ),
        )
        response_data = await self._execute_request(
            'POST',
            f'/v1/tasks/{_quote_id(request.task_id)}/pushNotificationConfigs',
            context=context,
            json=MessageToDict(req_proto),
        )
        resp_proto = ParseDict(
            response_data,
            a2a_v0_3_pb2.TaskPushNotificationConfig(),
            ignore_unknown_fields=True,
        )
        return conversions.to_core_task_push_notification_config(
            proto_utils.FromProto.task_push_notification_config(resp_proto)
        )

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
        resp_proto = ParseDict(
            response_data,
            a2a_v0_3_pb2.TaskPushNotificationConfig(),
            ignore_unknown_fields=True,
        )
        return conversions.to_core_task_push_notification_config(
            proto_utils.FromProto.task_push_notification_config(resp_proto)
        )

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
        resp_proto = ParseDict(
            response_data,
            a2a_v0_3_pb2.ListTaskPushNotificationConfigResponse(),
            ignore_unknown_fields=True,
        )
        response = conversions.to_core_list_task_push_notification_config_response(
            proto_utils.FromProto.list_task_push_notification_config_response(
                resp_proto
            )
        )
        response.next_page_token = resp_proto.next_page_token
        return response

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
                json.JSONDecodeError,
                ValueError,
                RecursionError,
                *RESPONSE_NOT_READ,
            ):
                error_data = {}
            if not isinstance(error_data, dict):
                error_data = {}

            # Servers built on this SDK answer v0.3 REST requests with a
            # google.rpc.Status body, the same as the v1.0 REST binding.
            mapped = _parse_rest_error(error_data, str(e))
            if mapped:
                raise mapped from e

            error_type = error_data.get('type')
            message = error_data.get('message', str(e))

            if isinstance(error_type, str):
                exception_cls = _A2A_ERROR_NAME_TO_CLS.get(error_type)
                if exception_cls:
                    raise exception_cls(message) from e
        except (json.JSONDecodeError, ValueError):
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
            error_payload = json.loads(sse_data)
        except (json.JSONDecodeError, RecursionError) as e:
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
            payload = json.loads(sse_data)
        except (json.JSONDecodeError, RecursionError):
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
            self._raise_in_band_error(sse_data)
            event_proto = a2a_v0_3_pb2.StreamResponse()
            Parse(sse_data, event_proto, ignore_unknown_fields=True)
            yield conversions.to_core_stream_response(
                types_v03.SendStreamingMessageSuccessResponse(
                    result=proto_utils.FromProto.stream_response(event_proto)
                )
            )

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
