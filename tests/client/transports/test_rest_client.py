import json

from collections.abc import AsyncGenerator
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio

from a2a.client.client import ClientCallContext
from a2a.client.errors import A2AClientError
from a2a.client.transports.rest import RestTransport
from a2a.extensions.common import HTTP_EXTENSION_HEADER
from a2a.helpers.proto_helpers import new_text_message
from a2a.server.context import ServerCallContext
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import create_rest_routes
from a2a.server.tasks import (
    InMemoryPushNotificationConfigStore,
    InMemoryTaskStore,
)
from a2a.types.a2a_pb2 import (
    AgentCapabilities,
    AgentCard,
    AgentInterface,
    CancelTaskRequest,
    DeleteTaskPushNotificationConfigRequest,
    GetExtendedAgentCardRequest,
    GetTaskPushNotificationConfigRequest,
    GetTaskRequest,
    ListTaskPushNotificationConfigsRequest,
    ListTasksRequest,
    SendMessageRequest,
    SubscribeToTaskRequest,
    Task,
    TaskPushNotificationConfig,
    TaskState,
    TaskStatus,
)
from a2a.utils._httpx_compat import httpx_lib
from a2a.utils.constants import (
    PROTOCOL_VERSION_CURRENT,
    VERSION_HEADER,
    TransportProtocol,
)
from a2a.utils.errors import (
    A2A_ERROR_MAPPING,
    MethodNotFoundError,
    TaskNotFoundError,
)
from google.protobuf import json_format
from google.protobuf.timestamp_pb2 import Timestamp
from starlette.applications import Starlette


pytestmark = pytest.mark.httpx2


@pytest.fixture
def mock_httpx_client() -> AsyncMock:
    client = AsyncMock(spec=httpx_lib.AsyncClient)
    client.is_closed = False
    return client


@pytest.fixture
def mock_agent_card() -> MagicMock:
    mock = MagicMock(spec=AgentCard, url='http://agent.example.com/api')
    mock.supported_interfaces = [
        AgentInterface(
            protocol_binding=TransportProtocol.HTTP_JSON,
            url='http://agent.example.com/api',
        )
    ]
    mock.capabilities = MagicMock()
    mock.capabilities.extended_agent_card = False
    return mock


async def async_iterable_from_list(
    items: list[str],
) -> AsyncGenerator[str, None]:
    """Helper to create an async iterable from a list."""
    for item in items:
        yield item


def _assert_extensions_header(mock_kwargs: dict, expected_extensions: set[str]):
    headers = mock_kwargs.get('headers', {})
    assert HTTP_EXTENSION_HEADER in headers
    header_value = headers[HTTP_EXTENSION_HEADER]
    actual_extensions = {e.strip() for e in header_value.split(',')}
    assert actual_extensions == expected_extensions


class TestRestTransport:
    @pytest.mark.asyncio
    @patch('a2a.client.transports.http_helpers._SSEEventSource')
    async def test_send_message_streaming_timeout(
        self,
        mock_aconnect_sse: AsyncMock,
        mock_httpx_client: AsyncMock,
        mock_agent_card: MagicMock,
    ):
        client = RestTransport(
            httpx_client=mock_httpx_client,
            agent_card=mock_agent_card,
            url='http://agent.example.com/api',
        )
        params = SendMessageRequest(
            message=new_text_message(text='Hello stream')
        )
        mock_response = AsyncMock(spec=httpx_lib.Response)
        mock_response.headers = {'content-type': 'text/event-stream'}
        mock_response.raise_for_status.return_value = None
        mock_response.aiter_bytes.side_effect = httpx_lib.TimeoutException(
            'Read timed out'
        )
        mock_aconnect_sse.return_value.__aenter__.return_value = mock_response

        with pytest.raises(A2AClientError) as exc_info:
            _ = [
                item
                async for item in client.send_message_streaming(request=params)
            ]

        assert 'Client Request timed out' in str(exc_info.value)

    @pytest.mark.parametrize('error_cls', list(A2A_ERROR_MAPPING.keys()))
    @pytest.mark.asyncio
    async def test_rest_mapped_errors(
        self,
        mock_httpx_client: AsyncMock,
        mock_agent_card: MagicMock,
        error_cls,
    ):
        """Test handling of mapped REST HTTP error responses."""
        client = RestTransport(
            httpx_client=mock_httpx_client,
            agent_card=mock_agent_card,
            url='http://agent.example.com/api',
        )
        params = SendMessageRequest(message=new_text_message(text='Hello'))

        mock_build_request = MagicMock(
            return_value=AsyncMock(spec=httpx_lib.Request)
        )
        mock_httpx_client.build_request = mock_build_request

        http_code, status, reason = A2A_ERROR_MAPPING[error_cls]

        mock_response = AsyncMock(spec=httpx_lib.Response)
        mock_response.status_code = http_code

        mock_response.json.return_value = {
            'error': {
                'code': http_code,
                'status': status,
                'message': 'Mapped Error',
                'details': [
                    {
                        '@type': 'type.googleapis.com/google.rpc.ErrorInfo',
                        'reason': reason,
                        'domain': 'a2a-protocol.org',
                        'metadata': {'retry': '1'},
                    }
                ],
            }
        }

        error = httpx_lib.HTTPStatusError(
            'Server Error',
            request=httpx_lib.Request('POST', 'http://test.url'),
            response=mock_response,
        )

        mock_httpx_client.send.side_effect = error

        with pytest.raises(error_cls) as exc_info:
            await client.send_message(request=params)

        assert type(exc_info.value) is error_cls
        assert exc_info.value.message == 'Mapped Error'
        assert exc_info.value.data == {'retry': '1'}

    @pytest.mark.parametrize(
        ('status_code', 'body', 'expected_error'),
        [
            (401, {'error': 'invalid_token'}, A2AClientError),
            (404, {'error': 'Not Found'}, MethodNotFoundError),
            (502, ['bad gateway'], A2AClientError),
            (500, 'Internal Server Error', A2AClientError),
            (503, None, A2AClientError),
            (503, ValueError('not json'), A2AClientError),
        ],
    )
    def test_rest_non_status_error_bodies(
        self,
        mock_httpx_client: AsyncMock,
        mock_agent_card: MagicMock,
        status_code,
        body,
        expected_error,
    ):
        """Non-Status or non-JSON error bodies (e.g. from a proxy) fall back to the HTTP status."""
        client = RestTransport(
            httpx_client=mock_httpx_client,
            agent_card=mock_agent_card,
            url='http://agent.example.com/api',
        )
        mock_response = MagicMock(spec=httpx_lib.Response)
        mock_response.status_code = status_code
        if isinstance(body, Exception):
            mock_response.json.side_effect = body
        else:
            mock_response.json.return_value = body
        error = httpx_lib.HTTPStatusError(
            'Error',
            request=httpx_lib.Request('GET', 'http://test.url'),
            response=mock_response,
        )

        with pytest.raises(expected_error) as exc_info:
            client._handle_http_error(error)

        assert type(exc_info.value) is expected_error

    def test_rest_deeply_nested_error_body(
        self, mock_httpx_client: AsyncMock, mock_agent_card: MagicMock
    ):
        """No fixed depth reaches the recursion limit on every Python version."""
        client = RestTransport(
            httpx_client=mock_httpx_client,
            agent_card=mock_agent_card,
            url='http://agent.example.com/api',
        )
        mock_response = MagicMock(spec=httpx_lib.Response)
        mock_response.status_code = 500
        mock_response.json.side_effect = RecursionError(
            'maximum recursion depth'
        )
        error = httpx_lib.HTTPStatusError(
            'Error',
            request=httpx_lib.Request('GET', 'http://test.url'),
            response=mock_response,
        )

        with pytest.raises(A2AClientError, match='HTTP Error 500'):
            client._handle_http_error(error)

    @pytest.mark.asyncio
    async def test_send_message_with_timeout_context(
        self, mock_httpx_client: AsyncMock, mock_agent_card: MagicMock
    ):
        """Test that send_message passes context timeout to build_request."""

        client = RestTransport(
            httpx_client=mock_httpx_client,
            agent_card=mock_agent_card,
            url='http://agent.example.com/api',
        )
        params = SendMessageRequest(message=new_text_message(text='Hello'))
        context = ClientCallContext(timeout=10.0)

        mock_build_request = MagicMock(
            return_value=AsyncMock(spec=httpx_lib.Request)
        )
        mock_httpx_client.build_request = mock_build_request

        mock_response = AsyncMock(spec=httpx_lib.Response)
        mock_response.status_code = 200
        mock_response.json = MagicMock(return_value={})
        mock_httpx_client.send.return_value = mock_response

        await client.send_message(request=params, context=context)

        mock_build_request.assert_called_once()
        _, kwargs = mock_build_request.call_args
        assert 'timeout' in kwargs
        assert kwargs['timeout'] == 10.0

    @pytest.mark.asyncio
    async def test_url_serialization(
        self, mock_httpx_client: AsyncMock, mock_agent_card: MagicMock
    ):
        """Test that query parameters are correctly serialized to the URL."""
        client = RestTransport(
            httpx_client=mock_httpx_client,
            agent_card=mock_agent_card,
            url='http://agent.example.com/api',
        )

        timestamp = Timestamp()
        timestamp.FromJsonString('2024-03-09T16:00:00Z')

        request = ListTasksRequest(
            tenant='my-tenant',
            status=TaskState.TASK_STATE_WORKING,
            include_artifacts=True,
            status_timestamp_after=timestamp,
        )

        # Use real build_request to get actual URL serialization
        mock_httpx_client.build_request.side_effect = (
            httpx_lib.AsyncClient().build_request
        )
        mock_httpx_client.send.return_value = AsyncMock(
            spec=httpx_lib.Response, status_code=200, json=lambda: {'tasks': []}
        )

        await client.list_tasks(request=request)

        mock_httpx_client.send.assert_called_once()
        sent_request = mock_httpx_client.send.call_args[0][0]

        # Check decoded query parameters for spec compliance
        params = sent_request.url.params
        assert params['status'] == 'TASK_STATE_WORKING'
        assert params['includeArtifacts'] == 'true'
        assert params['statusTimestampAfter'] == '2024-03-09T16:00:00Z'
        assert 'tenant' not in params


class TestRestTransportExtensions:
    @pytest.mark.asyncio
    async def test_send_message_with_default_extensions(
        self, mock_httpx_client: AsyncMock, mock_agent_card: MagicMock
    ):
        """Test that send_message adds extensions to headers."""
        client = RestTransport(
            httpx_client=mock_httpx_client,
            agent_card=mock_agent_card,
            url='http://agent.example.com/api',
        )
        params = SendMessageRequest(message=new_text_message(text='Hello'))

        # Mock the build_request method to capture its inputs
        mock_build_request = MagicMock(
            return_value=AsyncMock(spec=httpx_lib.Request)
        )
        mock_httpx_client.build_request = mock_build_request

        # Mock the send method
        mock_response = AsyncMock(spec=httpx_lib.Response)
        mock_response.status_code = 200
        mock_response.json = MagicMock(return_value={})
        mock_httpx_client.send.return_value = mock_response

        context = ClientCallContext(
            service_parameters={
                'A2A-Extensions': 'https://example.com/test-ext/v1,https://example.com/test-ext/v2'
            }
        )
        await client.send_message(request=params, context=context)

        mock_build_request.assert_called_once()
        _, kwargs = mock_build_request.call_args

        _assert_extensions_header(
            kwargs,
            {
                'https://example.com/test-ext/v1',
                'https://example.com/test-ext/v2',
            },
        )

    @pytest.mark.asyncio
    @patch('a2a.client.transports.http_helpers._SSEEventSource')
    async def test_send_message_streaming_with_new_extensions(
        self,
        mock_aconnect_sse: AsyncMock,
        mock_httpx_client: AsyncMock,
        mock_agent_card: MagicMock,
    ):
        """Test A2A-Extensions header in send_message_streaming."""
        client = RestTransport(
            httpx_client=mock_httpx_client,
            agent_card=mock_agent_card,
            url='http://agent.example.com/api',
        )
        params = SendMessageRequest(
            message=new_text_message(text='Hello stream')
        )

        mock_response = AsyncMock(spec=httpx_lib.Response)
        mock_response.headers = {'content-type': 'text/event-stream'}
        mock_response.raise_for_status.return_value = None
        mock_response.aiter_bytes.return_value = async_iterable_from_list([])
        mock_aconnect_sse.return_value.__aenter__.return_value = mock_response

        context = ClientCallContext(
            service_parameters={
                'A2A-Extensions': 'https://example.com/test-ext/v2'
            }
        )

        async for _ in client.send_message_streaming(
            request=params, context=context
        ):
            pass

        mock_aconnect_sse.assert_called_once()
        _, kwargs = mock_aconnect_sse.call_args

        _assert_extensions_header(
            kwargs,
            {
                'https://example.com/test-ext/v2',
            },
        )

    @pytest.mark.asyncio
    @patch('a2a.client.transports.http_helpers._SSEEventSource')
    async def test_send_message_streaming_server_error_propagates(
        self,
        mock_aconnect_sse: AsyncMock,
        mock_httpx_client: AsyncMock,
        mock_agent_card: MagicMock,
    ):
        """Test that send_message_streaming propagates server errors (e.g., 403, 500) directly."""
        client = RestTransport(
            httpx_client=mock_httpx_client,
            agent_card=mock_agent_card,
            url='http://agent.example.com/api',
        )
        request = SendMessageRequest(
            message=new_text_message(text='Error stream')
        )

        mock_response = AsyncMock(spec=httpx_lib.Response)
        mock_response.status_code = 403
        mock_response.headers = {'content-type': 'text/event-stream'}
        mock_response.raise_for_status.side_effect = httpx_lib.HTTPStatusError(
            'Forbidden',
            request=httpx_lib.Request('POST', 'http://test.url'),
            response=mock_response,
        )
        mock_response.aiter_bytes.return_value = async_iterable_from_list([])
        mock_aconnect_sse.return_value.__aenter__.return_value = mock_response

        with pytest.raises(A2AClientError) as exc_info:
            async for _ in client.send_message_streaming(request=request):
                pass

        assert 'HTTP Error 403' in str(exc_info.value)

        mock_aconnect_sse.assert_called_once()

    @pytest.mark.asyncio
    async def test_get_card_with_extended_card_support_with_extensions(
        self, mock_httpx_client: AsyncMock
    ):
        """Test get_extended_agent_card with extensions passed to  call when extended card support is enabled.
        Tests that the extensions are added to the GET request."""
        extensions_str = (
            'https://example.com/test-ext/v1,https://example.com/test-ext/v2'
        )
        agent_card = AgentCard(
            name='Test Agent',
            description='Test Agent Description',
            version='1.0.0',
            capabilities=AgentCapabilities(extended_agent_card=True),
        )
        interface = agent_card.supported_interfaces.add()
        interface.protocol_binding = TransportProtocol.HTTP_JSON
        interface.url = 'http://agent.example.com/api'

        client = RestTransport(
            httpx_client=mock_httpx_client,
            agent_card=agent_card,
            url='http://agent.example.com/api',
        )

        mock_response = AsyncMock(spec=httpx_lib.Response)
        mock_response.status_code = 200
        mock_response.json.return_value = json_format.MessageToDict(
            agent_card
        )  # Extended card same for mock
        mock_httpx_client.send.return_value = mock_response

        request = GetExtendedAgentCardRequest()

        context = ClientCallContext(
            service_parameters={HTTP_EXTENSION_HEADER: extensions_str}
        )

        with patch.object(
            client, '_execute_request', new_callable=AsyncMock
        ) as mock_execute_request:
            mock_execute_request.return_value = json_format.MessageToDict(
                agent_card
            )
            await client.get_extended_agent_card(request, context=context)

        mock_execute_request.assert_called_once()
        call_args = mock_execute_request.call_args
        assert (
            call_args[1].get('context') == context or call_args[0][3] == context
        )

        _context = call_args[1].get('context') or call_args[0][3]
        assert _context.service_parameters == {
            HTTP_EXTENSION_HEADER: extensions_str
        }


class TestTaskCallback:
    """Tests for the task callback methods."""

    @pytest.mark.asyncio
    async def test_list_task_push_notification_configs_success(
        self, mock_httpx_client: AsyncMock, mock_agent_card: MagicMock
    ):
        """Test successful task multiple callbacks retrieval."""
        client = RestTransport(
            httpx_client=mock_httpx_client,
            agent_card=mock_agent_card,
            url='http://agent.example.com/api',
        )
        task_id = 'task-1'
        mock_response = AsyncMock(spec=httpx_lib.Response)
        mock_response.status_code = 200
        mock_response.json.return_value = {
            'configs': [
                {
                    'taskId': task_id,
                    'id': 'config-1',
                    'url': 'https://example.com',
                }
            ]
        }
        mock_httpx_client.send.return_value = mock_response

        # Mock the build_request method to capture its inputs
        mock_build_request = MagicMock(
            return_value=AsyncMock(spec=httpx_lib.Request)
        )
        mock_httpx_client.build_request = mock_build_request

        request = ListTaskPushNotificationConfigsRequest(
            task_id=task_id,
        )
        response = await client.list_task_push_notification_configs(request)

        assert len(response.configs) == 1
        assert response.configs[0].task_id == task_id

        mock_build_request.assert_called_once()
        call_args = mock_build_request.call_args
        assert call_args[0][0] == 'GET'
        assert f'/tasks/{task_id}/pushNotificationConfigs' in call_args[0][1]

    @pytest.mark.asyncio
    async def test_delete_task_push_notification_config_success(
        self, mock_httpx_client: AsyncMock, mock_agent_card: MagicMock
    ):
        """Test successful task callback deletion."""
        client = RestTransport(
            httpx_client=mock_httpx_client,
            agent_card=mock_agent_card,
            url='http://agent.example.com/api',
        )
        task_id = 'task-1'
        mock_response = AsyncMock(spec=httpx_lib.Response)
        mock_response.status_code = 200
        mock_response.json.return_value = {}
        mock_httpx_client.send.return_value = mock_response

        # Mock the build_request method to capture its inputs
        mock_build_request = MagicMock(
            return_value=AsyncMock(spec=httpx_lib.Request)
        )
        mock_httpx_client.build_request = mock_build_request

        request = DeleteTaskPushNotificationConfigRequest(
            task_id=task_id,
            id='config-1',
        )
        await client.delete_task_push_notification_config(request)

        mock_build_request.assert_called_once()
        call_args = mock_build_request.call_args
        assert call_args[0][0] == 'DELETE'
        assert (
            f'/tasks/{task_id}/pushNotificationConfigs/config-1'
            in call_args[0][1]
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ('status_code', 'content'),
        [(200, b'{}'), (204, b''), (200, b'')],
        ids=['json_object', 'no_content', 'empty_200'],
    )
    async def test_delete_task_push_notification_config_ignores_body(
        self, mock_agent_card: MagicMock, status_code: int, content: bytes
    ):
        """Servers confirm a deletion with `{}`, 204, or a 200 with no body."""
        transport = httpx_lib.MockTransport(
            lambda request: httpx_lib.Response(status_code, content=content)
        )
        async with httpx_lib.AsyncClient(transport=transport) as http_client:
            client = RestTransport(
                httpx_client=http_client,
                agent_card=mock_agent_card,
                url='http://agent.example.com/api',
            )
            await client.delete_task_push_notification_config(
                DeleteTaskPushNotificationConfigRequest(
                    task_id='task-1', id='config-1'
                )
            )

    @pytest.mark.asyncio
    async def test_delete_task_push_notification_config_maps_errors(
        self, mock_agent_card: MagicMock
    ):
        """An error response still raises the mapped A2A error."""
        body = {
            'error': {
                'code': 404,
                'status': 'NOT_FOUND',
                'message': 'Task task-1 not found',
                'details': [
                    {
                        '@type': 'type.googleapis.com/google.rpc.ErrorInfo',
                        'reason': 'TASK_NOT_FOUND',
                        'domain': 'a2a-protocol.org',
                    }
                ],
            }
        }
        transport = httpx_lib.MockTransport(
            lambda request: httpx_lib.Response(404, json=body)
        )
        async with httpx_lib.AsyncClient(transport=transport) as http_client:
            client = RestTransport(
                httpx_client=http_client,
                agent_card=mock_agent_card,
                url='http://agent.example.com/api',
            )
            with pytest.raises(TaskNotFoundError):
                await client.delete_task_push_notification_config(
                    DeleteTaskPushNotificationConfigRequest(
                        task_id='task-1', id='config-1'
                    )
                )

    @pytest.mark.asyncio
    async def test_delete_task_push_notification_config_closed_client(
        self, mock_httpx_client: AsyncMock, mock_agent_card: MagicMock
    ):
        """A closed HTTP client raises before anything is sent."""
        mock_httpx_client.is_closed = True
        client = RestTransport(
            httpx_client=mock_httpx_client,
            agent_card=mock_agent_card,
            url='http://agent.example.com/api',
        )

        with pytest.raises(A2AClientError, match='HTTP client is closed'):
            await client.delete_task_push_notification_config(
                DeleteTaskPushNotificationConfigRequest(
                    task_id='task-1', id='config-1'
                )
            )

        mock_httpx_client.send.assert_not_called()


class TestRestTransportTenant:
    """Tests for tenant path prepending in RestTransport."""

    @pytest.mark.parametrize(
        'method_name, request_obj, expected_path',
        [
            (
                'send_message',
                SendMessageRequest(
                    tenant='my-tenant',
                    message=new_text_message(text='hi'),
                ),
                '/my-tenant/message:send',
            ),
            (
                'list_tasks',
                ListTasksRequest(tenant='my-tenant'),
                '/my-tenant/tasks',
            ),
            (
                'get_task',
                GetTaskRequest(tenant='my-tenant', id='task-123'),
                '/my-tenant/tasks/task-123',
            ),
            (
                'cancel_task',
                CancelTaskRequest(tenant='my-tenant', id='task-123'),
                '/my-tenant/tasks/task-123:cancel',
            ),
            (
                'create_task_push_notification_config',
                TaskPushNotificationConfig(
                    tenant='my-tenant', task_id='task-123'
                ),
                '/my-tenant/tasks/task-123/pushNotificationConfigs',
            ),
            (
                'get_task_push_notification_config',
                GetTaskPushNotificationConfigRequest(
                    tenant='my-tenant', task_id='task-123', id='cfg-1'
                ),
                '/my-tenant/tasks/task-123/pushNotificationConfigs/cfg-1',
            ),
            (
                'list_task_push_notification_configs',
                ListTaskPushNotificationConfigsRequest(
                    tenant='my-tenant', task_id='task-123'
                ),
                '/my-tenant/tasks/task-123/pushNotificationConfigs',
            ),
            (
                'delete_task_push_notification_config',
                DeleteTaskPushNotificationConfigRequest(
                    tenant='my-tenant', task_id='task-123', id='cfg-1'
                ),
                '/my-tenant/tasks/task-123/pushNotificationConfigs/cfg-1',
            ),
        ],
    )
    @pytest.mark.asyncio
    async def test_rest_methods_prepend_tenant(
        self,
        method_name,
        request_obj,
        expected_path,
        mock_httpx_client,
        mock_agent_card,
    ):
        client = RestTransport(
            httpx_client=mock_httpx_client,
            agent_card=mock_agent_card,
            url='http://agent.example.com/api',
        )

        # 1. Get the method dynamically
        method = getattr(client, method_name)

        # 2. Setup mocks
        mock_httpx_client.build_request.return_value = MagicMock(
            spec=httpx_lib.Request
        )
        mock_httpx_client.send.return_value = AsyncMock(
            spec=httpx_lib.Response,
            status_code=200,
            json=MagicMock(return_value={}),
        )

        # 3. Call the method
        await method(request=request_obj)

        # 4. Verify the URL
        args, _ = mock_httpx_client.build_request.call_args
        assert args[1] == f'http://agent.example.com/api{expected_path}'

    @pytest.mark.asyncio
    async def test_rest_get_extended_agent_card_prepend_tenant(
        self,
        mock_httpx_client,
        mock_agent_card,
    ):
        mock_agent_card.capabilities.extended_agent_card = True
        client = RestTransport(
            httpx_client=mock_httpx_client,
            agent_card=mock_agent_card,
            url='http://agent.example.com/api',
        )

        request = GetExtendedAgentCardRequest(tenant='my-tenant')

        # 1. Setup mocks
        mock_httpx_client.build_request.return_value = MagicMock(
            spec=httpx_lib.Request
        )
        mock_httpx_client.send.return_value = AsyncMock(
            spec=httpx_lib.Response,
            status_code=200,
            json=MagicMock(return_value={}),
        )

        # 2. Call the method
        await client.get_extended_agent_card(request=request)

        # 3. Verify the URL
        args, _ = mock_httpx_client.build_request.call_args
        assert (
            args[1]
            == 'http://agent.example.com/api/my-tenant/extendedAgentCard'
        )

    @pytest.mark.asyncio
    async def test_rest_get_task_prepend_empty_tenant(
        self,
        mock_httpx_client,
        mock_agent_card,
    ):
        client = RestTransport(
            httpx_client=mock_httpx_client,
            agent_card=mock_agent_card,
            url='http://agent.example.com/api',
        )

        request = GetTaskRequest(tenant='', id='task-123')

        # 1. Setup mocks
        mock_httpx_client.build_request.return_value = MagicMock(
            spec=httpx_lib.Request
        )
        mock_httpx_client.send.return_value = AsyncMock(
            spec=httpx_lib.Response,
            status_code=200,
            json=MagicMock(return_value={}),
        )

        # 2. Call the method
        await client.get_task(request=request)

        # 3. Verify the URL
        args, _ = mock_httpx_client.build_request.call_args
        assert args[1] == 'http://agent.example.com/api/tasks/task-123'

    @pytest.mark.parametrize(
        'method_name, request_obj, expected_path',
        [
            (
                'subscribe',
                SubscribeToTaskRequest(tenant='my-tenant', id='task-123'),
                '/my-tenant/tasks/task-123:subscribe',
            ),
            (
                'send_message_streaming',
                SendMessageRequest(
                    tenant='my-tenant',
                    message=new_text_message(text='hi'),
                ),
                '/my-tenant/message:stream',
            ),
        ],
    )
    @pytest.mark.asyncio
    @patch('a2a.client.transports.http_helpers._SSEEventSource')
    async def test_rest_streaming_methods_prepend_tenant(  # noqa: PLR0913
        self,
        mock_aconnect_sse,
        method_name,
        request_obj,
        expected_path,
        mock_httpx_client,
        mock_agent_card,
    ):
        client = RestTransport(
            httpx_client=mock_httpx_client,
            agent_card=mock_agent_card,
            url='http://agent.example.com/api',
        )

        # 1. Get the method dynamically
        method = getattr(client, method_name)

        # 2. Setup mocks
        mock_response = AsyncMock(spec=httpx_lib.Response)
        mock_response.headers = {'content-type': 'text/event-stream'}
        mock_response.raise_for_status.return_value = None
        mock_response.aiter_bytes.return_value = async_iterable_from_list([])
        mock_aconnect_sse.return_value.__aenter__.return_value = mock_response

        # 3. Call the method
        async for _ in method(request=request_obj):
            pass

        # 4. Verify the URL and method
        mock_aconnect_sse.assert_called_once()
        args, kwargs = mock_aconnect_sse.call_args
        # method is 2nd positional argument
        assert args[1] == ('GET' if method_name == 'subscribe' else 'POST')
        if method_name == 'subscribe':
            assert kwargs.get('json') is None
        else:
            assert kwargs.get('json') == json_format.MessageToDict(request_obj)

        # url is 3rd positional argument in aconnect_sse(client, method, url, ...)
        assert args[2] == f'http://agent.example.com/api{expected_path}'


class TestRestTransportPathEncoding:
    """Ids with reserved URL characters reach their own resource.

    Runs a real request handler behind the REST routes, so a wrong path
    reads or deletes the wrong resource.
    """

    @pytest_asyncio.fixture
    async def transport(self) -> AsyncGenerator[RestTransport, None]:
        task_store = InMemoryTaskStore()
        await task_store.save(
            Task(
                id='t1',
                context_id='c1',
                status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
            ),
            ServerCallContext(),
        )
        agent_card = AgentCard(
            capabilities=AgentCapabilities(push_notifications=True)
        )
        request_handler = DefaultRequestHandler(
            None,
            task_store,
            agent_card,
            push_config_store=InMemoryPushNotificationConfigStore(),
        )
        app = Starlette(
            routes=create_rest_routes(request_handler=request_handler)
        )
        httpx_client = httpx_lib.AsyncClient(
            transport=httpx_lib.ASGITransport(app=app),
            headers={VERSION_HEADER: PROTOCOL_VERSION_CURRENT},
        )
        transport = RestTransport(httpx_client, agent_card, 'http://agent')
        yield transport
        await transport.close()

    @pytest.mark.asyncio
    async def test_delete_push_config_keeps_config_with_shared_prefix(
        self, transport: RestTransport
    ):
        for config_id in ('alerts', 'alerts#ops'):
            await transport.create_task_push_notification_config(
                TaskPushNotificationConfig(
                    task_id='t1',
                    id=config_id,
                    url='https://hooks.example.com/hook',
                )
            )

        await transport.delete_task_push_notification_config(
            DeleteTaskPushNotificationConfigRequest(
                task_id='t1', id='alerts#ops'
            )
        )

        response = await transport.list_task_push_notification_configs(
            ListTaskPushNotificationConfigsRequest(task_id='t1')
        )
        assert [config.id for config in response.configs] == ['alerts']

    @pytest.mark.asyncio
    async def test_get_task_does_not_return_task_named_by_id_prefix(
        self, transport: RestTransport
    ):
        with pytest.raises(TaskNotFoundError):
            await transport.get_task(GetTaskRequest(id='t1?x'))


class TestRestUnrecognizedResponseFields:
    """Spec 5.7: unrecognized response fields are ignored (issue #1341)."""

    @pytest.mark.asyncio
    async def test_get_task_ignores_unrecognized_fields(
        self, mock_httpx_client: AsyncMock, mock_agent_card: MagicMock
    ):
        """Unknown keys are skipped at every depth; known ones still parse."""
        client = RestTransport(
            httpx_client=mock_httpx_client,
            agent_card=mock_agent_card,
            url='http://agent.example.com/api',
        )
        mock_httpx_client.build_request = MagicMock(
            return_value=AsyncMock(spec=httpx_lib.Request)
        )
        mock_response = AsyncMock(spec=httpx_lib.Response)
        mock_response.raise_for_status = MagicMock()
        mock_response.json = MagicMock(
            return_value={
                'id': 'task-1',
                'contextId': 'ctx-1',
                'status': {
                    'state': 'TASK_STATE_COMPLETED',
                    'someNestedField': 'y',
                },
                'someNewField': 'x',
            }
        )
        mock_httpx_client.send.return_value = mock_response

        task = await client.get_task(GetTaskRequest(id='task-1'))

        assert task.id == 'task-1'
        assert task.context_id == 'ctx-1'
        assert task.status.state == TaskState.TASK_STATE_COMPLETED

    @pytest.mark.asyncio
    @patch('a2a.client.transports.http_helpers._SSEEventSource')
    async def test_send_message_streaming_ignores_unrecognized_fields(
        self,
        mock_sse_source: AsyncMock,
        mock_httpx_client: AsyncMock,
        mock_agent_card: MagicMock,
    ):
        """This branch parses with Parse, not ParseDict, so it needs its own case."""
        client = RestTransport(
            httpx_client=mock_httpx_client,
            agent_card=mock_agent_card,
            url='http://agent.example.com/api',
        )
        payload = {
            'message': {
                'messageId': 'r1',
                'role': 'ROLE_AGENT',
                'parts': [{'text': 'hello'}],
            },
            'someNewField': 'x',
        }
        mock_response = AsyncMock(spec=httpx_lib.Response)
        mock_response.raise_for_status = MagicMock()
        mock_response.headers = {'content-type': 'text/event-stream'}
        mock_response.aiter_bytes.return_value = async_iterable_from_list(
            [f'data: {json.dumps(payload)}\n\n'.encode()]
        )
        mock_sse_source.return_value.__aenter__.return_value = mock_response

        events = [
            event
            async for event in client.send_message_streaming(
                SendMessageRequest(message=new_text_message(text='Hello'))
            )
        ]

        assert len(events) == 1
        assert events[0].message.message_id == 'r1'
        assert events[0].message.parts[0].text == 'hello'

    @pytest.mark.asyncio
    @pytest.mark.parametrize('body', [[], None])
    async def test_get_task_rejects_body_that_is_not_an_object(
        self,
        mock_httpx_client: AsyncMock,
        mock_agent_card: MagicMock,
        body: object,
    ):
        """A 200 body that is not an object is not read as an empty Task."""
        client = RestTransport(
            httpx_client=mock_httpx_client,
            agent_card=mock_agent_card,
            url='http://agent.example.com/api',
        )
        mock_httpx_client.build_request = MagicMock(
            return_value=AsyncMock(spec=httpx_lib.Request)
        )
        mock_response = AsyncMock(spec=httpx_lib.Response)
        mock_response.raise_for_status = MagicMock()
        mock_response.json = MagicMock(return_value=body)
        mock_httpx_client.send.return_value = mock_response

        with pytest.raises(json_format.ParseError, match='JSON object'):
            await client.get_task(GetTaskRequest(id='task-1'))


_TASK_NOT_FOUND_BODY = {
    'error': {
        'code': 404,
        'status': 'NOT_FOUND',
        'message': 'Task t1 not found',
        'details': [
            {
                '@type': 'type.googleapis.com/google.rpc.ErrorInfo',
                'reason': 'TASK_NOT_FOUND',
                'domain': 'a2a-protocol.org',
            }
        ],
    }
}


class TestRestStreamErrors:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        'sse_text',
        [
            f'event: error\ndata: {json.dumps(_TASK_NOT_FOUND_BODY)}\n\n',
            f'data: {json.dumps(_TASK_NOT_FOUND_BODY)}\n\n',
        ],
        ids=['error_event', 'data_event'],
    )
    @patch('a2a.client.transports.http_helpers._SSEEventSource')
    async def test_stream_error_raises_mapped_error(
        self,
        mock_sse_source: AsyncMock,
        mock_httpx_client: AsyncMock,
        mock_agent_card: MagicMock,
        sse_text: str,
    ):
        """An error body raises whether or not the event is named `error`."""
        client = RestTransport(
            httpx_client=mock_httpx_client,
            agent_card=mock_agent_card,
            url='http://agent.example.com/api',
        )
        mock_response = AsyncMock(spec=httpx_lib.Response)
        mock_response.raise_for_status = MagicMock()
        mock_response.headers = {'content-type': 'text/event-stream'}
        mock_response.aiter_bytes.return_value = async_iterable_from_list(
            [sse_text.encode()]
        )
        mock_sse_source.return_value.__aenter__.return_value = mock_response

        with pytest.raises(TaskNotFoundError, match='Task t1 not found'):
            async for _ in client.subscribe(SubscribeToTaskRequest(id='t1')):
                pass

    @pytest.mark.parametrize(
        'error',
        [
            json.JSONDecodeError('Expecting value', '', 0),
            RecursionError('maximum recursion depth'),
        ],
        ids=['not_json', 'deeply_nested'],
    )
    def test_unparsable_error_event_raises_client_error(
        self,
        mock_httpx_client: AsyncMock,
        mock_agent_card: MagicMock,
        error: Exception,
    ):
        client = RestTransport(
            httpx_client=mock_httpx_client,
            agent_card=mock_agent_card,
            url='http://agent.example.com/api',
        )

        with (
            patch('a2a.client.transports.rest.json.loads', side_effect=error),
            pytest.raises(A2AClientError, match=r'\[\[\[\]\]\]'),
        ):
            client._handle_sse_error('[[[]]]')

    @pytest.mark.asyncio
    @patch('a2a.client.transports.http_helpers._SSEEventSource')
    async def test_deeply_nested_stream_data_event_raises_client_error(
        self,
        mock_sse_source: AsyncMock,
        mock_httpx_client: AsyncMock,
        mock_agent_card: MagicMock,
    ):
        """A data event whose JSON parse hits RecursionError raises A2AClientError."""
        client = RestTransport(
            httpx_client=mock_httpx_client,
            agent_card=mock_agent_card,
            url='http://agent.example.com/api',
        )
        mock_response = AsyncMock(spec=httpx_lib.Response)
        mock_response.raise_for_status = MagicMock()
        mock_response.headers = {'content-type': 'text/event-stream'}
        mock_response.aiter_bytes.return_value = async_iterable_from_list(
            [b'data: [[[]]]\n\n']
        )
        mock_sse_source.return_value.__aenter__.return_value = mock_response

        # No fixed depth reaches the recursion limit on every Python version.
        with (
            patch(
                'a2a.client.transports.rest.json.loads',
                side_effect=RecursionError('maximum recursion depth'),
            ),
            pytest.raises(A2AClientError, match='Invalid stream event'),
        ):
            async for _ in client.subscribe(SubscribeToTaskRequest(id='t1')):
                pass

    @pytest.mark.asyncio
    @patch('a2a.client.transports.http_helpers._SSEEventSource')
    async def test_stream_event_of_unknown_type_is_still_yielded(
        self,
        mock_sse_source: AsyncMock,
        mock_httpx_client: AsyncMock,
        mock_agent_card: MagicMock,
    ):
        """An event with no known payload and no error stays a lenient parse."""
        client = RestTransport(
            httpx_client=mock_httpx_client,
            agent_card=mock_agent_card,
            url='http://agent.example.com/api',
        )
        mock_response = AsyncMock(spec=httpx_lib.Response)
        mock_response.raise_for_status = MagicMock()
        mock_response.headers = {'content-type': 'text/event-stream'}
        mock_response.aiter_bytes.return_value = async_iterable_from_list(
            [f'data: {json.dumps({"someNewEvent": {"id": "e1"}})}\n\n'.encode()]
        )
        mock_sse_source.return_value.__aenter__.return_value = mock_response

        events = [
            event
            async for event in client.subscribe(SubscribeToTaskRequest(id='t1'))
        ]

        assert len(events) == 1
        assert events[0].WhichOneof('payload') is None

    @pytest.mark.asyncio
    @patch('a2a.client.transports.http_helpers._SSEEventSource')
    async def test_stream_event_with_plain_error_raises(
        self,
        mock_sse_source: AsyncMock,
        mock_httpx_client: AsyncMock,
        mock_agent_card: MagicMock,
    ):
        """An `error` key raises even when it would parse as a payload."""
        client = RestTransport(
            httpx_client=mock_httpx_client,
            agent_card=mock_agent_card,
            url='http://agent.example.com/api',
        )
        mock_response = AsyncMock(spec=httpx_lib.Response)
        mock_response.raise_for_status = MagicMock()
        mock_response.headers = {'content-type': 'text/event-stream'}
        mock_response.aiter_bytes.return_value = async_iterable_from_list(
            [f'data: {json.dumps({"error": "upstream reset"})}\n\n'.encode()]
        )
        mock_sse_source.return_value.__aenter__.return_value = mock_response

        with pytest.raises(A2AClientError):
            async for _ in client.subscribe(SubscribeToTaskRequest(id='t1')):
                pass


class TestRestProtocolVersionHeader:
    """Tests for the A2A-Version header sent by the transport."""

    async def _send(
        self,
        agent_card: AgentCard,
        client_headers: dict[str, str] | None = None,
        **transport_kwargs: str,
    ) -> tuple[RestTransport, list[httpx_lib.Request]]:
        requests: list[httpx_lib.Request] = []

        def respond(request: httpx_lib.Request) -> httpx_lib.Response:
            requests.append(request)
            return httpx_lib.Response(200, json={}, request=request)

        async with httpx_lib.AsyncClient(
            transport=httpx_lib.MockTransport(respond), headers=client_headers
        ) as client:
            headers_before = httpx_lib.Headers(client.headers)
            transport = RestTransport(
                client,
                agent_card,
                'http://agent.example.com',
                **transport_kwargs,
            )
            await transport.send_message(
                SendMessageRequest(message=new_text_message(text='Hello'))
            )
            assert client.headers == headers_before
        return transport, requests

    @pytest.mark.asyncio
    async def test_explicit_protocol_version_is_sent(self, mock_agent_card):
        transport, requests = await self._send(
            mock_agent_card, protocol_version='1.0'
        )

        assert transport.protocol_version == '1.0'
        assert requests[0].headers.get_list('a2a-version') == ['1.0']

    @pytest.mark.asyncio
    async def test_default_protocol_version_is_current(self, mock_agent_card):
        _, requests = await self._send(mock_agent_card)

        assert requests[0].headers.get_list('a2a-version') == [
            PROTOCOL_VERSION_CURRENT
        ]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ('client_version', 'protocol_version'), [('1.0', '1.1'), ('1.1', '1.0')]
    )
    async def test_older_of_client_header_and_protocol_version_is_sent(
        self, mock_agent_card, client_version, protocol_version
    ):
        _, requests = await self._send(
            mock_agent_card,
            client_headers={'A2A-Version': client_version},
            protocol_version=protocol_version,
        )

        assert requests[0].headers.get_list('a2a-version') == ['1.0']

    @pytest.mark.asyncio
    async def test_streaming_sends_protocol_version(self, mock_agent_card):
        requests: list[httpx_lib.Request] = []

        def respond(request: httpx_lib.Request) -> httpx_lib.Response:
            requests.append(request)
            return httpx_lib.Response(
                200,
                content=b'',
                headers={'content-type': 'text/event-stream'},
                request=request,
            )

        async with httpx_lib.AsyncClient(
            transport=httpx_lib.MockTransport(respond)
        ) as client:
            transport = RestTransport(
                client,
                mock_agent_card,
                'http://agent.example.com',
                protocol_version='1.0',
            )
            async for _ in transport.send_message_streaming(
                SendMessageRequest(message=new_text_message(text='Hello'))
            ):
                pass

        assert requests[0].headers.get_list('a2a-version') == ['1.0']

    @pytest.mark.asyncio
    async def test_delete_push_config_sends_protocol_version(
        self, mock_agent_card
    ):
        requests: list[httpx_lib.Request] = []

        def respond(request: httpx_lib.Request) -> httpx_lib.Response:
            requests.append(request)
            return httpx_lib.Response(200, json={}, request=request)

        async with httpx_lib.AsyncClient(
            transport=httpx_lib.MockTransport(respond)
        ) as client:
            transport = RestTransport(
                client,
                mock_agent_card,
                'http://agent.example.com',
                protocol_version='1.0',
            )
            await transport.delete_task_push_notification_config(
                DeleteTaskPushNotificationConfigRequest(task_id='t', id='c')
            )

        assert requests[0].method == 'DELETE'
        assert requests[0].headers.get_list('a2a-version') == ['1.0']


@pytest.mark.asyncio
@pytest.mark.parametrize('allow_get', [True, False])
async def test_subscribe_uses_get_and_falls_back_to_post(
    allow_get: bool, mock_agent_card: MagicMock
) -> None:
    seen: list[tuple[str, dict[str, str]]] = []
    event = json.dumps({'task': {'id': 't1', 'generation': '3'}})

    def respond(request: httpx_lib.Request) -> httpx_lib.Response:
        assert request.url.path == '/tasks/t1:subscribe'
        seen.append((request.method, dict(request.url.params)))
        if request.method == 'GET' and not allow_get:
            return httpx_lib.Response(405, request=request)
        return httpx_lib.Response(
            200,
            headers={'content-type': 'text/event-stream'},
            content=f'data: {event}\n\n'.encode(),
            request=request,
        )

    async with httpx_lib.AsyncClient(
        transport=httpx_lib.MockTransport(respond)
    ) as http:
        client = RestTransport(
            httpx_client=http, agent_card=mock_agent_card, url='http://test'
        )
        events = [
            e
            async for e in client.subscribe(
                SubscribeToTaskRequest(id='t1', last_seen_generation=2)
            )
        ]

    assert [e.task.generation for e in events] == [3]
    expected = [('GET', {'lastSeenGeneration': '2'})]
    if not allow_get:
        expected.append(('POST', {'lastSeenGeneration': '2'}))
    assert seen == expected


class _TrackingSSEStream(httpx_lib.AsyncByteStream):
    """An SSE byte stream that records when httpx closes the HTTP response."""

    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks
        self.closed = False

    async def __aiter__(self):
        for chunk in self._chunks:
            yield chunk

    async def aclose(self) -> None:
        self.closed = True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('method', 'fallback_post'),
    [
        ('send_message_streaming', False),
        ('subscribe', False),
        ('subscribe', True),
    ],
)
async def test_closing_rest_stream_early_closes_http_response(
    method: str,
    fallback_post: bool,
    mock_agent_card: MagicMock,
) -> None:
    """Closing a REST stream generator early closes the HTTP response before aclose returns."""
    body = f'data: {json.dumps({"task": {"id": "t1"}})}\n\n'.encode()
    byte_stream = _TrackingSSEStream([body, body])
    mock_transport = httpx_lib.MockTransport(
        lambda request: (
            httpx_lib.Response(405, request=request)
            if fallback_post and request.method == 'GET'
            else httpx_lib.Response(
                200,
                headers={'content-type': 'text/event-stream'},
                stream=byte_stream,
                request=request,
            )
        )
    )

    async with httpx_lib.AsyncClient(transport=mock_transport) as http:
        client = RestTransport(
            http, mock_agent_card, 'http://agent.example.com'
        )
        stream = (
            client.send_message_streaming(
                SendMessageRequest(message=new_text_message(text='hi'))
            )
            if method == 'send_message_streaming'
            else client.subscribe(SubscribeToTaskRequest(id='t1'))
        )
        first = await anext(stream)
        assert first.task.id == 't1'
        assert not byte_stream.closed
        await stream.aclose()
        assert byte_stream.closed
