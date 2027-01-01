import asyncio
import json

from collections.abc import AsyncGenerator
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.testclient import TestClient
from starlette.types import Message as ASGIMessage, Scope


try:
    from starlette.authentication import BaseUser as StarletteBaseUser
except ImportError:
    StarletteBaseUser = MagicMock()  # type: ignore

from a2a.extensions.common import HTTP_EXTENSION_HEADER
from a2a.server.context import ServerCallContext
from a2a.server.request_handlers.request_handler import RequestHandler
from a2a.server.routes import jsonrpc_dispatcher
from a2a.server.routes.common import DefaultServerCallContextBuilder
from a2a.server.routes.jsonrpc_dispatcher import JsonRpcDispatcher
from a2a.server.routes.jsonrpc_routes import create_jsonrpc_routes
from a2a.types.a2a_pb2 import (
    AgentCapabilities,
    AgentCard,
    Artifact,
    ListTaskPushNotificationConfigsResponse,
    ListTasksResponse,
    Message,
    Part,
    Role,
    SendMessageRequest,
    Task,
    TaskArtifactUpdateEvent,
    TaskPushNotificationConfig,
    TaskState,
    TaskStatus,
)
from a2a.utils.errors import TaskNotFoundError


pytestmark = pytest.mark.httpx2


# --- JsonRpcDispatcher Tests ---


@pytest.fixture
def mock_handler():
    handler = AsyncMock(spec=RequestHandler)
    handler.on_message_send.return_value = Message(
        message_id='test',
        role=Role.ROLE_AGENT,
        parts=[Part(text='response message')],
    )
    return handler


@pytest.fixture
def test_app(mock_handler):
    mock_agent_card = MagicMock(spec=AgentCard)
    mock_agent_card.url = 'http://mockurl.com'
    mock_agent_card.capabilities = MagicMock()
    mock_agent_card.capabilities.streaming = False

    jsonrpc_routes = create_jsonrpc_routes(
        request_handler=mock_handler, rpc_url='/'
    )

    from starlette.applications import Starlette

    return Starlette(routes=jsonrpc_routes)


@pytest.fixture
def client(test_app):
    return TestClient(test_app, headers={'A2A-Version': '1.0'})


def _make_send_message_request(
    text: str = 'hi', tenant: str | None = None
) -> dict:
    params: dict[str, Any] = {
        'message': {
            'messageId': '1',
            'role': 'ROLE_USER',
            'parts': [{'text': text}],
        }
    }
    if tenant is not None:
        params['tenant'] = tenant

    return {
        'jsonrpc': '2.0',
        'id': '1',
        'method': 'SendMessage',
        'params': params,
    }


class _TenantContextBuilder(DefaultServerCallContextBuilder):
    """Sets the tenant the way a builder that authenticates the caller would."""

    def build(self, request):
        context = super().build(request)
        context.tenant = 'caller-tenant'
        return context


class TestJsonRpcRequestIds:
    """JSON booleans are not numeric JSON-RPC request identifiers."""

    @pytest.mark.parametrize('request_id', [True, False])
    def test_boolean_id_is_rejected(
        self, client: TestClient, mock_handler: AsyncMock, request_id: bool
    ) -> None:
        request = _make_send_message_request()
        request['id'] = request_id

        response = client.post('/', json=request)
        body = response.json()

        assert response.status_code == 200
        assert body['id'] is None
        assert body['error']['code'] == -32600
        mock_handler.on_message_send.assert_not_awaited()

    @pytest.mark.parametrize('request_id', [0, 1, '', 'request'])
    def test_integer_and_string_ids_are_preserved(
        self, client: TestClient, mock_handler: AsyncMock, request_id: int | str
    ) -> None:
        request = _make_send_message_request()
        request['id'] = request_id

        response = client.post('/', json=request)
        body = response.json()

        assert response.status_code == 200
        assert body['id'] == request_id
        assert type(body['id']) is type(request_id)
        assert 'result' in body
        mock_handler.on_message_send.assert_awaited_once()


class TestUnrecognizedFields:
    """Unrecognized fields are ignored, for forward compatibility."""

    def test_unknown_field_in_params_is_ignored(self, client):
        request = _make_send_message_request()
        request['params']['x_custom_field'] = 'test'

        body = client.post('/', json=request).json()

        assert 'error' not in body
        assert 'result' in body

    def test_unknown_field_inside_message_is_ignored(self, client):
        request = _make_send_message_request()
        request['params']['message']['x_custom_field'] = 'test'

        body = client.post('/', json=request).json()

        assert 'error' not in body
        assert 'result' in body

    def test_a_structurally_wrong_value_is_still_rejected(self, client):
        """Leniency covers unknown names, not values of the wrong shape."""
        request = _make_send_message_request()
        request['params']['message']['parts'] = 'not-a-list'

        body = client.post('/', json=request).json()

        assert body['error']['code'] == -32602

    def test_unknown_enum_value_is_accepted_as_unspecified(self, client):
        """A documented side effect of ignore_unknown_fields, pinned here.

        protobuf applies the same forward-compatibility rule to enum values
        as to field names, and the flag cannot be taken for one and not the
        other. A future ROLE_* therefore arrives as ROLE_UNSPECIFIED (0)
        rather than failing the request.
        """
        request = _make_send_message_request()
        request['params']['message']['role'] = 'ROLE_FROM_THE_FUTURE'

        body = client.post('/', json=request).json()

        assert 'error' not in body


class TestParseErrorDataShape:
    """error.data is an array of objects, each carrying @type."""

    @pytest.fixture
    def parse_error(self, client) -> dict:
        request = _make_send_message_request()
        request['params']['message']['parts'] = 'not-a-list'
        return client.post('/', json=request).json()['error']

    def test_data_is_a_typed_array(self, parse_error):
        assert isinstance(parse_error['data'], list)
        assert parse_error['data'][0]['@type'].endswith('google.rpc.ErrorInfo')
        assert parse_error['data'][0]['reason'] == 'INVALID_PARAMS'

    def test_parse_diagnostic_survives_in_metadata(self, parse_error):
        assert 'parts' in parse_error['data'][0]['metadata']['parseError']


class TestMalformedJsonBody:
    def test_invalid_utf8_is_a_parse_error(self, client):
        response = client.post(
            '/',
            content=b'{"jsonrpc": "2.0", "id": 1, "method": "GetTask", '
            b'"params": {"id": "\xff"}}',
            headers={'Content-Type': 'application/json'},
        )

        assert response.json()['error']['code'] == -32700

    def test_deeply_nested_body_is_a_parse_error(self, client):
        # No fixed depth reaches the recursion limit on every Python
        # version, so raise RecursionError from the parse directly (#1540).
        with patch(
            'starlette.requests.Request.json',
            new=AsyncMock(
                side_effect=RecursionError('maximum recursion depth')
            ),
        ):
            response = client.post('/', json=_make_send_message_request())

        assert response.json()['error']['code'] == -32700

    def test_reported_through_logging_not_stderr(self, client, capsys, caplog):
        response = client.post(
            '/',
            content=b'{not json',
            headers={'Content-Type': 'application/json'},
        )

        assert response.json()['error']['code'] == -32700
        assert 'Traceback' not in capsys.readouterr().err
        assert any(
            record.name == jsonrpc_dispatcher.__name__
            and record.levelname == 'WARNING'
            for record in caplog.records
        )


class TestJsonRpcDispatcherOptionalDependencies:
    @pytest.fixture(scope='class')
    def mock_app_params(self) -> dict:
        mock_handler = MagicMock(spec=RequestHandler)
        mock_agent_card = MagicMock(spec=AgentCard)
        mock_agent_card.url = 'http://example.com'
        mock_handler._agent_card = mock_agent_card
        return {'request_handler': mock_handler}

    @pytest.fixture(scope='class')
    def mark_pkg_starlette_not_installed(self):
        pkg_starlette_installed_flag = (
            jsonrpc_dispatcher._package_starlette_installed
        )
        jsonrpc_dispatcher._package_starlette_installed = False
        yield
        jsonrpc_dispatcher._package_starlette_installed = (
            pkg_starlette_installed_flag
        )

    def test_create_dispatcher_with_missing_deps_raises_importerror(
        self, mock_app_params: dict, mark_pkg_starlette_not_installed: Any
    ):
        with pytest.raises(
            ImportError,
            match=(
                'Packages `starlette` and `sse-starlette` are required to use'
                ' the `JsonRpcDispatcher`'
            ),
        ):
            JsonRpcDispatcher(**mock_app_params)


class TestJsonRpcDispatcherStreamingResponse:
    def test_shutdown_grace_period_is_passed_to_event_source_response(
        self, mock_handler
    ) -> None:
        async def stream_generator() -> AsyncGenerator[dict[str, Any]]:
            yield {'result': {}}

        dispatcher = JsonRpcDispatcher(
            request_handler=mock_handler,
            shutdown_grace_period=30.0,
        )

        response = dispatcher._create_response(
            ServerCallContext(), stream_generator()
        )

        assert getattr(response, '_shutdown_grace_period') == 30.0


class TestJsonRpcDispatcherExtensions:
    def test_request_with_single_extension(self, client, mock_handler):
        headers = {HTTP_EXTENSION_HEADER: 'foo'}
        response = client.post(
            '/',
            headers=headers,
            json=_make_send_message_request(),
        )
        response.raise_for_status()

        mock_handler.on_message_send.assert_called_once()
        call_context = mock_handler.on_message_send.call_args[0][1]
        assert isinstance(call_context, ServerCallContext)
        assert call_context.requested_extensions == {'foo'}

    def test_request_with_comma_separated_extensions(
        self, client, mock_handler
    ):
        headers = {HTTP_EXTENSION_HEADER: 'foo, bar'}
        response = client.post(
            '/',
            headers=headers,
            json=_make_send_message_request(),
        )
        response.raise_for_status()

        mock_handler.on_message_send.assert_called_once()
        call_context = mock_handler.on_message_send.call_args[0][1]
        assert call_context.requested_extensions == {'foo', 'bar'}

    def test_method_added_to_call_context_state(self, client, mock_handler):
        response = client.post(
            '/',
            json=_make_send_message_request(),
        )
        response.raise_for_status()

        mock_handler.on_message_send.assert_called_once()
        call_context = mock_handler.on_message_send.call_args[0][1]
        assert call_context.state['method'] == 'SendMessage'


class TestJsonRpcDispatcherTenant:
    def test_tenant_extraction_from_params(self, client, mock_handler):
        tenant_id = 'my-tenant-123'
        response = client.post(
            '/',
            json=_make_send_message_request(tenant=tenant_id),
        )
        response.raise_for_status()

        mock_handler.on_message_send.assert_called_once()
        call_context = mock_handler.on_message_send.call_args[0][1]
        assert isinstance(call_context, ServerCallContext)
        assert call_context.tenant == tenant_id

    def test_no_tenant_extraction(self, client, mock_handler):
        response = client.post(
            '/',
            json=_make_send_message_request(tenant=None),
        )
        response.raise_for_status()

        mock_handler.on_message_send.assert_called_once()
        call_context = mock_handler.on_message_send.call_args[0][1]
        assert isinstance(call_context, ServerCallContext)
        assert call_context.tenant == ''

    @pytest.fixture
    def builder_tenant_client(self, mock_handler):
        from starlette.applications import Starlette

        routes = create_jsonrpc_routes(
            request_handler=mock_handler,
            rpc_url='/',
            context_builder=_TenantContextBuilder(),
        )
        return TestClient(
            Starlette(routes=routes), headers={'A2A-Version': '1.0'}
        )

    @pytest.mark.parametrize('request_tenant', [None, 'caller-tenant'])
    def test_builder_tenant_is_kept(
        self, builder_tenant_client, mock_handler, request_tenant
    ):
        response = builder_tenant_client.post(
            '/',
            json=_make_send_message_request(tenant=request_tenant),
        )
        response.raise_for_status()

        call_context = mock_handler.on_message_send.call_args[0][1]
        assert call_context.tenant == 'caller-tenant'

    def test_mismatched_tenant_is_rejected(
        self, builder_tenant_client, mock_handler
    ):
        response = builder_tenant_client.post(
            '/',
            json=_make_send_message_request(tenant='other-tenant'),
        )

        assert response.json()['error']['code'] == -32602
        mock_handler.on_message_send.assert_not_called()


class TestJsonRpcDispatcherV03Compat:
    def test_shutdown_grace_period_is_forwarded_to_adapter(
        self, mock_handler
    ) -> None:
        with patch.object(
            jsonrpc_dispatcher, 'JSONRPC03Adapter'
        ) as adapter_class:
            JsonRpcDispatcher(
                request_handler=mock_handler,
                enable_v0_3_compat=True,
                shutdown_grace_period=30.0,
            )

        adapter_class.assert_called_once()
        assert adapter_class.call_args.kwargs['http_handler'] is mock_handler
        assert adapter_class.call_args.kwargs['shutdown_grace_period'] == 30.0

    def test_v0_3_compat_flag_routes_to_adapter(self, mock_handler):
        mock_agent_card = MagicMock(spec=AgentCard)
        mock_agent_card.url = 'http://mockurl.com'
        mock_agent_card.capabilities = MagicMock()
        mock_agent_card.capabilities.streaming = False

        mock_handler._agent_card = mock_agent_card

        from starlette.applications import Starlette

        jsonrpc_routes = create_jsonrpc_routes(
            request_handler=mock_handler, enable_v0_3_compat=True, rpc_url='/'
        )
        app = Starlette(routes=jsonrpc_routes)
        client = TestClient(app)

        request_data = {
            'jsonrpc': '2.0',
            'id': '1',
            'method': 'message/send',
            'params': {
                'message': {
                    'messageId': 'msg-1',
                    'role': 'ROLE_USER',
                    'parts': [{'text': 'Hello'}],
                }
            },
        }

        dispatcher_instance = jsonrpc_routes[0].endpoint.__self__
        with patch.object(
            dispatcher_instance._v03_adapter,
            'handle_request',
            new_callable=AsyncMock,
        ) as mock_handle:
            mock_handle.return_value = JSONResponse(
                {'jsonrpc': '2.0', 'id': '1', 'result': {}}
            )

            response = client.post('/', json=request_data)

            response.raise_for_status()
            assert mock_handle.called
            assert mock_handle.call_args[1]['method'] == 'message/send'


def _make_jsonrpc_request(method: str, params: dict | None = None) -> dict:
    """Helper to build a JSON-RPC 2.0 request dict."""
    return {
        'jsonrpc': '2.0',
        'id': '1',
        'method': method,
        'params': params or {},
    }


class TestJsonRpcDispatcherMethodRouting:
    """Tests that each JSON-RPC method name routes to the correct handler."""

    @pytest.fixture
    def handler(self):
        handler = AsyncMock(spec=RequestHandler)
        handler.on_message_send.return_value = Message(
            message_id='test',
            role=Role.ROLE_AGENT,
            parts=[Part(text='ok')],
        )
        handler.on_cancel_task.return_value = Task(
            id='task1',
            context_id='ctx1',
            status=TaskStatus(state=TaskState.TASK_STATE_CANCELED),
        )
        handler.on_get_task.return_value = Task(
            id='task1',
            context_id='ctx1',
            status=TaskStatus(state=TaskState.TASK_STATE_SUBMITTED),
        )
        handler.on_list_tasks.return_value = ListTasksResponse()
        handler.on_create_task_push_notification_config.return_value = (
            TaskPushNotificationConfig(task_id='t1', url='https://example.com')
        )
        handler.on_get_task_push_notification_config.return_value = (
            TaskPushNotificationConfig(task_id='t1', url='https://example.com')
        )
        handler.on_list_task_push_notification_configs.return_value = (
            ListTaskPushNotificationConfigsResponse()
        )
        handler.on_delete_task_push_notification_config.return_value = None
        return handler

    @pytest.fixture
    def agent_card(self):
        return AgentCard(
            capabilities=AgentCapabilities(
                streaming=True,
                push_notifications=True,
                extended_agent_card=True,
            ),
            name='TestAgent',
            version='1.0',
        )

    @pytest.fixture
    def client(self, handler, agent_card):
        jsonrpc_routes = create_jsonrpc_routes(
            request_handler=handler,
            rpc_url='/',
        )
        from starlette.applications import Starlette

        app = Starlette(routes=jsonrpc_routes)
        return TestClient(app, headers={'A2A-Version': '1.0'})

    # --- Non-streaming method routing tests ---

    def test_send_message_routes_to_on_message_send(self, client, handler):
        response = client.post(
            '/',
            json=_make_jsonrpc_request(
                'SendMessage',
                {
                    'message': {
                        'messageId': '1',
                        'role': 'ROLE_USER',
                        'parts': [{'text': 'hello'}],
                    }
                },
            ),
        )
        response.raise_for_status()

        handler.on_message_send.assert_called_once()
        call_context = handler.on_message_send.call_args[0][1]
        assert call_context.state['method'] == 'SendMessage'

    def test_cancel_task_routes_to_on_cancel_task(self, client, handler):
        response = client.post(
            '/',
            json=_make_jsonrpc_request('CancelTask', {'id': 'task1'}),
        )
        response.raise_for_status()

        handler.on_cancel_task.assert_called_once()
        call_context = handler.on_cancel_task.call_args[0][1]
        assert call_context.state['method'] == 'CancelTask'

    def test_get_task_routes_to_on_get_task(self, client, handler):
        response = client.post(
            '/',
            json=_make_jsonrpc_request('GetTask', {'id': 'task1'}),
        )
        response.raise_for_status()

        handler.on_get_task.assert_called_once()
        call_context = handler.on_get_task.call_args[0][1]
        assert call_context.state['method'] == 'GetTask'

    def test_list_tasks_routes_to_on_list_tasks(self, client, handler):
        response = client.post(
            '/',
            json=_make_jsonrpc_request('ListTasks'),
        )
        response.raise_for_status()

        handler.on_list_tasks.assert_called_once()
        call_context = handler.on_list_tasks.call_args[0][1]
        assert call_context.state['method'] == 'ListTasks'

    @pytest.mark.parametrize(
        ('params', 'artifacts_expected'),
        [
            pytest.param({}, False, id='default'),
            pytest.param({'includeArtifacts': True}, True, id='included'),
        ],
    )
    def test_list_tasks_artifact_presence(
        self,
        client: TestClient,
        handler: AsyncMock,
        params: dict[str, Any],
        artifacts_expected: bool,
    ) -> None:
        handler.on_list_tasks.return_value = ListTasksResponse(
            tasks=[Task(id='task1')]
        )

        response = client.post(
            '/', json=_make_jsonrpc_request('ListTasks', params)
        )
        response.raise_for_status()

        task = response.json()['result']['tasks'][0]
        assert ('artifacts' in task) is artifacts_expected

    def test_create_push_notification_config_routes_correctly(
        self, client, handler
    ):
        response = client.post(
            '/',
            json=_make_jsonrpc_request(
                'CreateTaskPushNotificationConfig',
                {'taskId': 't1', 'url': 'https://example.com'},
            ),
        )
        response.raise_for_status()

        handler.on_create_task_push_notification_config.assert_called_once()
        call_context = (
            handler.on_create_task_push_notification_config.call_args[0][1]
        )
        assert (
            call_context.state['method'] == 'CreateTaskPushNotificationConfig'
        )

    def test_get_push_notification_config_routes_correctly(
        self, client, handler
    ):
        response = client.post(
            '/',
            json=_make_jsonrpc_request(
                'GetTaskPushNotificationConfig',
                {'taskId': 't1', 'id': 'config1'},
            ),
        )
        response.raise_for_status()

        handler.on_get_task_push_notification_config.assert_called_once()
        call_context = handler.on_get_task_push_notification_config.call_args[
            0
        ][1]
        assert call_context.state['method'] == 'GetTaskPushNotificationConfig'

    def test_list_push_notification_configs_routes_correctly(
        self, client, handler
    ):
        response = client.post(
            '/',
            json=_make_jsonrpc_request(
                'ListTaskPushNotificationConfigs',
                {'taskId': 't1'},
            ),
        )
        response.raise_for_status()

        handler.on_list_task_push_notification_configs.assert_called_once()
        call_context = handler.on_list_task_push_notification_configs.call_args[
            0
        ][1]
        assert call_context.state['method'] == 'ListTaskPushNotificationConfigs'

    def test_delete_push_notification_config_routes_correctly(
        self, client, handler
    ):
        response = client.post(
            '/',
            json=_make_jsonrpc_request(
                'DeleteTaskPushNotificationConfig',
                {'taskId': 't1', 'id': 'config1'},
            ),
        )
        response.raise_for_status()
        data = response.json()
        assert data.get('result') is None

        handler.on_delete_task_push_notification_config.assert_called_once()
        call_context = (
            handler.on_delete_task_push_notification_config.call_args[0][1]
        )
        assert (
            call_context.state['method'] == 'DeleteTaskPushNotificationConfig'
        )

    def test_get_extended_agent_card_routes_correctly(
        self, handler, agent_card
    ):
        captured: dict[str, Any] = {}

        async def capture_modifier(card, context):
            captured['method'] = context.state.get('method')
            return card

        handler.on_get_extended_agent_card.return_value = agent_card
        jsonrpc_routes = create_jsonrpc_routes(
            request_handler=handler,
            rpc_url='/',
        )
        from starlette.applications import Starlette

        app = Starlette(routes=jsonrpc_routes)
        client = TestClient(app, headers={'A2A-Version': '1.0'})

        response = client.post(
            '/',
            json=_make_jsonrpc_request('GetExtendedAgentCard'),
        )
        response.raise_for_status()
        data = response.json()
        assert 'result' in data
        assert data['result']['name'] == 'TestAgent'
        handler.on_get_extended_agent_card.assert_called_once()

    # --- Streaming method routing tests ---

    @pytest.mark.asyncio
    async def test_send_streaming_message_routes_to_on_message_send_stream(
        self, handler, agent_card
    ):
        async def stream_generator():
            yield TaskArtifactUpdateEvent(
                artifact=Artifact(
                    artifact_id='a1',
                    name='result',
                    parts=[Part(text='streamed')],
                ),
                task_id='task1',
                context_id='ctx1',
                append=False,
                last_chunk=True,
            )

        handler.on_message_send_stream = MagicMock(
            return_value=stream_generator()
        )

        jsonrpc_routes = create_jsonrpc_routes(
            request_handler=handler,
            rpc_url='/',
        )
        from starlette.applications import Starlette

        app = Starlette(routes=jsonrpc_routes)
        client = TestClient(app, headers={'A2A-Version': '1.0'})

        try:
            with client.stream(
                'POST',
                '/',
                json=_make_jsonrpc_request(
                    'SendStreamingMessage',
                    {
                        'message': {
                            'messageId': '1',
                            'role': 'ROLE_USER',
                            'parts': [{'text': 'hello'}],
                        }
                    },
                ),
            ) as response:
                assert response.status_code == 200
                assert response.headers['content-type'].startswith(
                    'text/event-stream'
                )
                content = b''
                for chunk in response.iter_bytes():
                    content += chunk
                assert b'a1' in content
        finally:
            client.close()
            await asyncio.sleep(0.1)

        handler.on_message_send_stream.assert_called_once()
        call_context = handler.on_message_send_stream.call_args[0][1]
        assert call_context.state['method'] == 'SendStreamingMessage'

    @pytest.mark.asyncio
    async def test_subscribe_to_task_routes_to_on_subscribe_to_task(
        self, handler, agent_card
    ):
        async def stream_generator():
            yield TaskArtifactUpdateEvent(
                artifact=Artifact(
                    artifact_id='a1',
                    name='result',
                    parts=[Part(text='streamed')],
                ),
                task_id='task1',
                context_id='ctx1',
                append=False,
                last_chunk=True,
            )

        handler.on_subscribe_to_task = MagicMock(
            return_value=stream_generator()
        )

        jsonrpc_routes = create_jsonrpc_routes(
            request_handler=handler,
            rpc_url='/',
        )
        from starlette.applications import Starlette

        app = Starlette(routes=jsonrpc_routes)
        client = TestClient(app, headers={'A2A-Version': '1.0'})

        try:
            with client.stream(
                'POST',
                '/',
                json=_make_jsonrpc_request(
                    'SubscribeToTask',
                    {
                        'id': 'task1',
                    },
                ),
            ) as response:
                assert response.status_code == 200
                assert response.headers['content-type'].startswith(
                    'text/event-stream'
                )
                content = b''
                for chunk in response.iter_bytes():
                    content += chunk
                assert b'a1' in content
        finally:
            client.close()
            await asyncio.sleep(0.1)

        handler.on_subscribe_to_task.assert_called_once()
        call_context = handler.on_subscribe_to_task.call_args[0][1]
        assert call_context.state['method'] == 'SubscribeToTask'

    @pytest.mark.asyncio
    async def test_streaming_response_does_not_ascii_escape_non_ascii(
        self, handler, agent_card
    ):
        """Non-ASCII characters (e.g. CJK) must be emitted as raw UTF-8."""
        non_ascii_text = '你好'

        async def stream_generator():
            yield TaskArtifactUpdateEvent(
                artifact=Artifact(
                    artifact_id='a1',
                    name='result',
                    parts=[Part(text=non_ascii_text)],
                ),
                task_id='task1',
                context_id='ctx1',
                append=False,
                last_chunk=True,
            )

        handler.on_message_send_stream = MagicMock(
            return_value=stream_generator()
        )

        jsonrpc_routes = create_jsonrpc_routes(
            request_handler=handler,
            rpc_url='/',
        )
        from starlette.applications import Starlette

        app = Starlette(routes=jsonrpc_routes)
        client = TestClient(app, headers={'A2A-Version': '1.0'})

        try:
            with client.stream(
                'POST',
                '/',
                json=_make_jsonrpc_request(
                    'SendStreamingMessage',
                    {
                        'message': {
                            'messageId': '1',
                            'role': 'ROLE_USER',
                            'parts': [{'text': non_ascii_text}],
                        }
                    },
                ),
            ) as response:
                assert response.status_code == 200
                content = b''
                for chunk in response.iter_bytes():
                    content += chunk
        finally:
            client.close()
            await asyncio.sleep(0.1)

        assert non_ascii_text.encode('utf-8') in content
        assert b'\\u4f60\\u597d' not in content


class _NonClosingAsyncIterator:
    """Async iterator with an explicit aclose() hook for cleanup assertions."""

    def __init__(self, items: list[Any], error: BaseException | None = None):
        self._items = iter(items)
        self._error = error
        self.closed = False

    def __aiter__(self) -> '_NonClosingAsyncIterator':
        return self

    async def __anext__(self) -> Any:
        try:
            return next(self._items)
        except StopIteration:
            if self._error is not None:
                raise self._error from None
            raise StopAsyncIteration from None

    async def aclose(self) -> None:
        self.closed = True


def _make_jsonrpc_stream_request(method: str) -> Request:
    payload = _make_jsonrpc_request(
        method,
        {
            'message': {
                'messageId': '1',
                'role': 'ROLE_USER',
                'parts': [{'text': 'hello'}],
            }
        }
        if method == 'SendStreamingMessage'
        else {'id': 'task-1'},
    )
    body = json.dumps(payload).encode('utf-8')
    delivered = False

    async def receive() -> ASGIMessage:
        nonlocal delivered
        if not delivered:
            delivered = True
            return {'type': 'http.request', 'body': body, 'more_body': False}
        return {'type': 'http.disconnect'}

    return Request(
        {
            'type': 'http',
            'method': 'POST',
            'path': '/',
            'headers': [
                (b'a2a-version', b'1.0'),
                (b'content-type', b'application/json'),
            ],
        },
        receive=receive,
    )


class TestJsonRpcStreamProducerCleanup:
    """JSON-RPC streaming responses close their owned producer at every exit."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        'method', ['SendStreamingMessage', 'SubscribeToTask']
    )
    @pytest.mark.parametrize('disconnect', ['aclose', 'asgi', 'send-error'])
    async def test_jsonrpc_stream_closes_handler_on_disconnect(
        self, method: str, disconnect: str
    ) -> None:
        closed = asyncio.Event()

        async def events() -> AsyncGenerator[Task, None]:
            try:
                yield Task(id='first')
                yield Task(id='second')
            finally:
                closed.set()

        # Retain the producer so garbage collection cannot satisfy the assertion.
        stream = events()
        handler = MagicMock(spec=RequestHandler)
        handler.on_message_send_stream.return_value = stream
        handler.on_subscribe_to_task.return_value = stream
        dispatcher = JsonRpcDispatcher(handler)
        response = await dispatcher.handle_requests(
            _make_jsonrpc_stream_request(method)
        )

        if disconnect == 'aclose':
            await anext(response.body_iterator)
            assert not closed.is_set()
            await response.body_iterator.aclose()
        else:
            frame_sent = asyncio.Event()

            async def receive() -> ASGIMessage:
                await frame_sent.wait()
                return {'type': 'http.disconnect'}

            async def send(message: ASGIMessage) -> None:
                if message['type'] == 'http.response.body' and message.get(
                    'body'
                ):
                    if disconnect == 'send-error':
                        raise ConnectionError('Disconnected during send')
                    frame_sent.set()
                    await asyncio.Event().wait()

            scope: Scope = {'type': 'http', 'method': 'POST', 'path': '/'}
            if disconnect == 'send-error':
                with pytest.raises(ConnectionError):
                    await asyncio.wait_for(
                        response(scope, receive, send), timeout=1
                    )
            else:
                await asyncio.wait_for(
                    response(scope, receive, send), timeout=1
                )

        assert closed.is_set()

    @pytest.mark.asyncio
    async def test_jsonrpc_stream_closes_handler_on_midstream_a2a_error(
        self,
    ) -> None:
        closed = asyncio.Event()

        async def events() -> AsyncGenerator[Task, None]:
            try:
                yield Task(id='first')
                raise TaskNotFoundError('Task vanished')
            finally:
                closed.set()

        stream = events()
        handler = MagicMock(spec=RequestHandler)
        handler.on_message_send_stream.return_value = stream
        dispatcher = JsonRpcDispatcher(handler)
        response = await dispatcher.handle_requests(
            _make_jsonrpc_stream_request('SendStreamingMessage')
        )

        first = await anext(response.body_iterator)
        assert 'first' in first['data']
        error = await anext(response.body_iterator)
        assert error['event'] == 'error'
        assert '-32001' in error['data']
        with pytest.raises(StopAsyncIteration):
            await anext(response.body_iterator)
        assert closed.is_set()

    @pytest.mark.asyncio
    async def test_jsonrpc_stream_closes_handler_on_serialization_error(
        self,
    ) -> None:
        closed = asyncio.Event()

        async def events() -> AsyncGenerator[Task, None]:
            try:
                yield Task(id='first')
                yield Task(id='second')
                yield Task(id='unreachable')
            finally:
                closed.set()

        stream = events()
        handler = MagicMock(spec=RequestHandler)
        handler.on_message_send_stream.return_value = stream
        dispatcher = JsonRpcDispatcher(handler)
        response = await dispatcher.handle_requests(
            _make_jsonrpc_stream_request('SendStreamingMessage')
        )

        real_dumps = jsonrpc_dispatcher.json_utils.dumps
        calls = 0

        def failing_dumps(obj: Any) -> str:
            nonlocal calls
            calls += 1
            if calls == 2:
                raise TypeError('Unserializable payload')
            return real_dumps(obj)

        with patch.object(
            jsonrpc_dispatcher.json_utils, 'dumps', side_effect=failing_dumps
        ):
            first = await anext(response.body_iterator)
            assert 'first' in first['data']
            error = await anext(response.body_iterator)
            assert error['event'] == 'error'
            await response.body_iterator.aclose()

        assert closed.is_set()

    @pytest.mark.asyncio
    async def test_jsonrpc_stream_closes_handler_on_empty_or_failed_prefetch(
        self,
    ) -> None:
        empty_stream = _NonClosingAsyncIterator([])
        failing_stream = _NonClosingAsyncIterator(
            [], error=RuntimeError('boom')
        )

        handler = MagicMock(spec=RequestHandler)
        handler.on_message_send_stream.return_value = empty_stream
        dispatcher = JsonRpcDispatcher(handler)
        response = await dispatcher.handle_requests(
            _make_jsonrpc_stream_request('SendStreamingMessage')
        )
        with pytest.raises(StopAsyncIteration):
            await anext(response.body_iterator)
        assert empty_stream.closed

        handler.on_message_send_stream.return_value = failing_stream
        error_response = await dispatcher.handle_requests(
            _make_jsonrpc_stream_request('SendStreamingMessage')
        )
        assert isinstance(error_response, JSONResponse)
        assert error_response.body is not None
        assert b'-32603' in error_response.body
        assert failing_stream.closed

    @pytest.mark.asyncio
    async def test_wrap_stream_closes_handler_when_closed_after_first_event(
        self,
    ) -> None:
        closed = asyncio.Event()

        async def events() -> AsyncGenerator[Task, None]:
            try:
                yield Task(id='first')
                yield Task(id='second')
            finally:
                closed.set()

        stream = events()
        handler = MagicMock(spec=RequestHandler)
        handler.on_message_send_stream.return_value = stream
        dispatcher = JsonRpcDispatcher(handler)
        context = ServerCallContext(
            state={
                'headers': {'a2a-version': '1.0'},
                'method': 'SendStreamingMessage',
            }
        )

        wrapped = await dispatcher._process_streaming_request(
            'req-1', SendMessageRequest(), context
        )
        first = await anext(wrapped)
        assert first['result']['task']['id'] == 'first'
        assert not closed.is_set()
        await wrapped.aclose()
        assert closed.is_set()


if __name__ == '__main__':
    pytest.main([__file__])
