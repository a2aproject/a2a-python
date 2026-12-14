import json
import logging

from collections.abc import AsyncGenerator
from typing import Any, NoReturn
from urllib.parse import parse_qsl, quote, urlsplit, urlunsplit

import httpx

from google.protobuf.json_format import MessageToDict, ParseDict, ParseError
from google.rpc import error_details_pb2

from a2a.client.client import ClientCallContext
from a2a.client.errors import A2AClientError
from a2a.client.transports.base import ClientTransport
from a2a.client.transports.http_helpers import (
    get_http_args,
    handle_http_exceptions,
    send_http_request,
    send_http_stream_request,
)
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
from a2a.utils._httpx_compat import AsyncClient, HTTPStatusError, Request
from a2a.utils.errors import A2A_REASON_TO_ERROR, MethodNotFoundError
from a2a.utils.proto_utils import (
    bad_request_to_validation_errors,
    parse_lenient,
)
from a2a.utils.telemetry import SpanKind, trace_class


logger = logging.getLogger(__name__)


def _parse_rest_error(
    error_payload: Any,
    fallback_message: str,
) -> Exception | None:
    """Parses a REST error payload and returns the appropriate A2AError.

    Args:
        error_payload: The parsed JSON error payload. Any JSON value is
            accepted, since a proxy or gateway may answer with a body that
            is not a ``google.rpc.Status``.
        fallback_message: Message to use if the payload has no ``message``.

    Returns:
        The mapped A2AError if a known reason was found, otherwise ``None``.
    """
    if not isinstance(error_payload, dict):
        return None
    error_data = error_payload.get('error')
    if not isinstance(error_data, dict):
        return None
    message = error_data.get('message', fallback_message)
    details = error_data.get('details', [])
    if not isinstance(details, list):
        return None

    validation_errors = None
    for detail in details:
        if (
            not isinstance(detail, dict)
            or detail.get('@type')
            != 'type.googleapis.com/google.rpc.BadRequest'
        ):
            continue
        try:
            bad_request = ParseDict(
                {'fieldViolations': detail.get('fieldViolations', [])},
                error_details_pb2.BadRequest(),
                ignore_unknown_fields=True,
            )
        except ParseError:
            continue
        validation_errors = bad_request_to_validation_errors(bad_request)

    # The `details` array can contain multiple different error objects.
    # We extract the first `ErrorInfo` object because it contains the
    # specific `reason` code needed to map this back to a Python A2AError.
    for d in details:
        if (
            isinstance(d, dict)
            and d.get('@type') == 'type.googleapis.com/google.rpc.ErrorInfo'
        ):
            reason = d.get('reason')
            metadata = d.get('metadata') or {}
            if isinstance(reason, str):
                exception_cls = A2A_REASON_TO_ERROR.get(reason)
                if exception_cls:
                    exc = exception_cls(message)
                    if metadata:
                        exc.data = metadata
                    if validation_errors is not None:
                        exc.data = {
                            **(exc.data if isinstance(exc.data, dict) else {}),
                            'errors': validation_errors,
                        }
                    return exc
            break

    return None


def _quote_id(value: str) -> str:
    """Percent-encodes an id so it stays a single URL path segment."""
    return quote(value, safe='')


@trace_class(kind=SpanKind.CLIENT)
class RestTransport(ClientTransport):
    """A REST transport for the A2A client."""

    def __init__(
        self,
        httpx_client: AsyncClient,
        agent_card: AgentCard,
        url: str,
        is_shared_httpx: bool = False,
    ):
        """Initializes the RestTransport.

        A query string on `url` (e.g. a gateway key such as ``?code=...``) is
        kept apart from the path, so the method paths are appended to the
        path and the query is sent with every request.
        """
        parts = urlsplit(url)
        self._base_query: list[tuple[str, str]] = parse_qsl(
            parts.query, keep_blank_values=True
        )
        self.url = urlunsplit(parts._replace(query='', fragment='')).rstrip('/')
        self.httpx_client = httpx_client
        self.agent_card = agent_card
        self.is_shared_httpx = is_shared_httpx

    def _with_base_query(
        self, params: dict[str, Any] | None
    ) -> dict[str, Any] | list[tuple[str, Any]] | None:
        """Adds the interface URL's own query parameters to a request's.

        httpx replaces a URL's query string when `params` is given, so the
        query from the interface URL has to travel in `params` instead.
        """
        if not self._base_query:
            return params
        merged: list[tuple[str, Any]] = list(self._base_query)
        for key, value in (params or {}).items():
            if isinstance(value, list | tuple):
                merged.extend((key, item) for item in value)
            else:
                merged.append((key, value))
        return merged

    async def send_message(
        self,
        request: SendMessageRequest,
        *,
        context: ClientCallContext | None = None,
    ) -> SendMessageResponse:
        """Sends a non-streaming message request to the agent."""
        response_data = await self._execute_request(
            'POST',
            '/message:send',
            request.tenant,
            context=context,
            json=MessageToDict(request),
        )
        response: SendMessageResponse = parse_lenient(
            response_data, SendMessageResponse()
        )
        return response

    async def send_message_streaming(
        self,
        request: SendMessageRequest,
        *,
        context: ClientCallContext | None = None,
    ) -> AsyncGenerator[StreamResponse]:
        """Sends a streaming message request to the agent and yields responses as they arrive."""
        payload = MessageToDict(request)

        async for event in self._send_stream_request(
            'POST',
            '/message:stream',
            request.tenant,
            context=context,
            json=payload,
        ):
            yield event

    async def get_task(
        self,
        request: GetTaskRequest,
        *,
        context: ClientCallContext | None = None,
    ) -> Task:
        """Retrieves the current state and history of a specific task."""
        params = MessageToDict(request)
        if 'id' in params:
            del params['id']  # id is part of the URL path
        if 'tenant' in params:
            del params['tenant']

        response_data = await self._execute_request(
            'GET',
            f'/tasks/{_quote_id(request.id)}',
            request.tenant,
            context=context,
            params=params,
        )
        response: Task = parse_lenient(response_data, Task())
        return response

    async def list_tasks(
        self,
        request: ListTasksRequest,
        *,
        context: ClientCallContext | None = None,
    ) -> ListTasksResponse:
        """Retrieves tasks for an agent."""
        params = MessageToDict(request)
        if 'tenant' in params:
            del params['tenant']

        response_data = await self._execute_request(
            'GET',
            '/tasks',
            request.tenant,
            context=context,
            params=params,
        )
        response: ListTasksResponse = parse_lenient(
            response_data, ListTasksResponse()
        )
        return response

    async def cancel_task(
        self,
        request: CancelTaskRequest,
        *,
        context: ClientCallContext | None = None,
    ) -> Task:
        """Requests the agent to cancel a specific task."""
        response_data = await self._execute_request(
            'POST',
            f'/tasks/{_quote_id(request.id)}:cancel',
            request.tenant,
            context=context,
            json=MessageToDict(request),
        )
        response: Task = parse_lenient(response_data, Task())
        return response

    async def create_task_push_notification_config(
        self,
        request: TaskPushNotificationConfig,
        *,
        context: ClientCallContext | None = None,
    ) -> TaskPushNotificationConfig:
        """Sets or updates the push notification configuration for a specific task."""
        response_data = await self._execute_request(
            'POST',
            f'/tasks/{_quote_id(request.task_id)}/pushNotificationConfigs',
            request.tenant,
            context=context,
            json=MessageToDict(request),
        )
        response: TaskPushNotificationConfig = parse_lenient(
            response_data, TaskPushNotificationConfig()
        )
        return response

    async def get_task_push_notification_config(
        self,
        request: GetTaskPushNotificationConfigRequest,
        *,
        context: ClientCallContext | None = None,
    ) -> TaskPushNotificationConfig:
        """Retrieves the push notification configuration for a specific task."""
        params = MessageToDict(request)
        if 'id' in params:
            del params['id']
        if 'taskId' in params:
            del params['taskId']
        if 'tenant' in params:
            del params['tenant']

        response_data = await self._execute_request(
            'GET',
            f'/tasks/{_quote_id(request.task_id)}'
            f'/pushNotificationConfigs/{_quote_id(request.id)}',
            request.tenant,
            context=context,
            params=params,
        )
        response: TaskPushNotificationConfig = parse_lenient(
            response_data, TaskPushNotificationConfig()
        )
        return response

    async def list_task_push_notification_configs(
        self,
        request: ListTaskPushNotificationConfigsRequest,
        *,
        context: ClientCallContext | None = None,
    ) -> ListTaskPushNotificationConfigsResponse:
        """Lists push notification configurations for a specific task."""
        params = MessageToDict(request)
        if 'taskId' in params:
            del params['taskId']
        if 'tenant' in params:
            del params['tenant']

        response_data = await self._execute_request(
            'GET',
            f'/tasks/{_quote_id(request.task_id)}/pushNotificationConfigs',
            request.tenant,
            context=context,
            params=params,
        )
        response: ListTaskPushNotificationConfigsResponse = parse_lenient(
            response_data, ListTaskPushNotificationConfigsResponse()
        )
        return response

    async def delete_task_push_notification_config(
        self,
        request: DeleteTaskPushNotificationConfigRequest,
        *,
        context: ClientCallContext | None = None,
    ) -> None:
        """Deletes the push notification configuration for a specific task."""
        params = MessageToDict(request)
        if 'id' in params:
            del params['id']
        if 'taskId' in params:
            del params['taskId']
        if 'tenant' in params:
            del params['tenant']

        path = self._get_path(
            f'/tasks/{_quote_id(request.task_id)}'
            f'/pushNotificationConfigs/{_quote_id(request.id)}',
            request.tenant,
        )
        http_request: Request = self.httpx_client.build_request(
            'DELETE',
            f'{self.url}{path}',
            params=self._with_base_query(params),
            **get_http_args(context),
        )
        if self.httpx_client.is_closed:
            raise A2AClientError('HTTP client is closed')
        # The body is not read: servers confirm the deletion with `{}`,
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
        """Reconnects to get task updates."""
        async for event in self._send_stream_request(
            'POST',
            f'/tasks/{_quote_id(request.id)}:subscribe',
            request.tenant,
            context=context,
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
        if not card.capabilities.extended_agent_card:
            return card

        response_data = await self._execute_request(
            'GET', '/extendedAgentCard', request.tenant, context=context
        )

        return parse_lenient(response_data, AgentCard())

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

    def _get_path(self, base_path: str, tenant: str) -> str:
        """Returns the full path, prepending the tenant if provided."""
        return f'/{tenant}{base_path}' if tenant else base_path

    def _handle_http_error(self, e: HTTPStatusError) -> NoReturn:
        """Handles HTTP status errors and raises the appropriate A2AError."""
        try:
            error_payload = e.response.json()
            mapped = _parse_rest_error(error_payload, str(e))
            if mapped:
                raise mapped from e
        except (json.JSONDecodeError, ValueError, RecursionError):
            pass

        status_code = e.response.status_code
        if status_code == httpx.codes.NOT_FOUND:
            raise MethodNotFoundError(
                f'Resource not found: {e.request.url}'
            ) from e

        raise A2AClientError(f'HTTP Error {status_code}: {e}') from e

    def _handle_sse_error(self, sse_data: str) -> NoReturn:
        """Handles SSE error events by parsing the REST error payload and raising the appropriate A2AError."""
        try:
            error_payload = json.loads(sse_data)
        except (json.JSONDecodeError, RecursionError) as e:
            raise A2AClientError(sse_data) from e
        mapped = _parse_rest_error(error_payload, sse_data)
        if mapped:
            raise mapped
        raise A2AClientError(sse_data)

    async def _send_stream_request(
        self,
        method: str,
        target: str,
        tenant: str,
        context: ClientCallContext | None = None,
        *,
        json: dict[str, Any] | None = None,
    ) -> AsyncGenerator[StreamResponse]:
        path = self._get_path(target, tenant)
        http_kwargs = get_http_args(context)

        async for sse_data in send_http_stream_request(
            self.httpx_client,
            method,
            f'{self.url}{path}',
            self._handle_http_error,
            self._handle_sse_error,
            json=json,
            params=self._with_base_query(None),
            **http_kwargs,
        ):
            event: StreamResponse = parse_lenient(sse_data, StreamResponse())
            if event.WhichOneof('payload') is None:
                self._raise_in_band_error(sse_data)
            yield event

    def _raise_in_band_error(self, sse_data: str) -> None:
        """Raises the error carried by a data event, if it carries one.

        The HTTP+JSON binding defines no SSE event type for errors, so a
        server may send the ``google.rpc.Status`` body as an ordinary data
        event instead of an ``event: error`` one. ``StreamResponse`` has no
        ``error`` field, so that body parses to an event with no payload.
        """
        payload = json.loads(sse_data)
        if isinstance(payload, dict) and 'error' in payload:
            self._handle_sse_error(sse_data)

    async def _send_request(self, request: Request) -> dict[str, Any]:
        return await send_http_request(
            self.httpx_client, request, self._handle_http_error
        )

    async def _execute_request(  # noqa: PLR0913
        self,
        method: str,
        target: str,
        tenant: str,
        context: ClientCallContext | None = None,
        *,
        json: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        path = self._get_path(target, tenant)
        http_kwargs = get_http_args(context)

        request = self.httpx_client.build_request(
            method,
            f'{self.url}{path}',
            json=json,
            params=self._with_base_query(params),
            **http_kwargs,
        )
        return await self._send_request(request)
