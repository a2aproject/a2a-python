import json
import logging

from collections.abc import AsyncIterator
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from a2a.compat.v0_3 import jsonrpc_adapter, types as types_v03
from a2a.compat.v0_3.jsonrpc_adapter import JSONRPC03Adapter
from a2a.server.context import ServerCallContext
from a2a.server.request_handlers.request_handler import RequestHandler
from a2a.server.routes import create_jsonrpc_routes
from a2a.server.routes.common import DefaultServerCallContextBuilder
from a2a.types.a2a_pb2 import (
    AgentCapabilities,
    AgentCard,
    Message as Message10,
    Part as Part10,
    Role as Role10,
    Task as Task10,
    TaskState as TaskState10,
    TaskStatus as TaskStatus10,
)
from a2a.utils.errors import (
    A2AError,
    TaskNotCancelableError,
    TaskNotFoundError,
    UnsupportedOperationError,
)
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.testclient import TestClient


pytestmark = pytest.mark.httpx2


logger = logging.getLogger(__name__)


@pytest.mark.asyncio
async def test_shutdown_grace_period_is_passed_to_event_source_response(
    mock_handler: AsyncMock,
) -> None:
    async def stream_generator() -> AsyncIterator[MagicMock]:
        yield MagicMock()

    adapter = JSONRPC03Adapter(
        http_handler=mock_handler,
        shutdown_grace_period=30.0,
    )
    adapter.handler.on_message_send_stream = MagicMock(
        return_value=stream_generator()
    )
    request_obj = MagicMock(method='message/stream')

    with patch.object(
        jsonrpc_adapter, 'create_event_source_response'
    ) as response_class:
        await adapter._process_streaming_request(
            request_id='1',
            request_obj=request_obj,
            context=ServerCallContext(),
        )

    response_class.assert_called_once()
    assert response_class.call_args.kwargs['shutdown_grace_period'] == 30.0


@pytest.fixture
def mock_handler():
    handler = AsyncMock(spec=RequestHandler)
    handler.on_message_send.return_value = Message10(
        message_id='test',
        role=Role10.ROLE_AGENT,
        parts=[Part10(text='response message')],
    )
    handler.on_get_task.return_value = Task10(
        id='test_task_id',
        context_id='test_context_id',
        status=TaskStatus10(
            state=TaskState10.TASK_STATE_COMPLETED,
        ),
    )
    return handler


@pytest.fixture
def agent_card():
    card = AgentCard(
        name='TestAgent',
        description='Test Description',
        version='1.0.0',
        capabilities=AgentCapabilities(
            streaming=False, push_notifications=True, extended_agent_card=True
        ),
    )
    interface = card.supported_interfaces.add()
    interface.url = 'http://mockurl.com'
    interface.protocol_binding = 'jsonrpc'
    interface.protocol_version = '0.3'
    return card


@pytest.fixture
def test_app(mock_handler, agent_card):
    mock_handler._agent_card = agent_card
    jsonrpc_routes = create_jsonrpc_routes(
        request_handler=mock_handler,
        enable_v0_3_compat=True,
        rpc_url='/',
    )
    return Starlette(routes=jsonrpc_routes)


@pytest.fixture
def client(test_app):
    return TestClient(test_app)


def test_send_message_v03_compat(
    client: TestClient, mock_handler: AsyncMock
) -> None:
    request_payload = {
        'jsonrpc': '2.0',
        'id': '1',
        'method': 'message/send',
        'params': {
            'message': {
                'messageId': 'req',
                'role': 'user',
                'parts': [{'text': 'hello'}],
            }
        },
    }

    response = client.post('/', json=request_payload)
    assert response.status_code == 200
    data = response.json()

    assert data['jsonrpc'] == '2.0'
    assert data['id'] == '1'
    assert 'result' in data
    assert data['result']['messageId'] == 'test'
    assert data['result']['parts'][0]['text'] == 'response message'


def test_send_message_v03_compat_keeps_builder_tenant(
    mock_handler: AsyncMock, agent_card: AgentCard
) -> None:
    class TenantContextBuilder(DefaultServerCallContextBuilder):
        def build(self, request: Request) -> ServerCallContext:
            context = super().build(request)
            context.tenant = 'caller-tenant'
            return context

    mock_handler._agent_card = agent_card
    routes = create_jsonrpc_routes(
        request_handler=mock_handler,
        enable_v0_3_compat=True,
        rpc_url='/',
        context_builder=TenantContextBuilder(),
    )
    request_payload = {
        'jsonrpc': '2.0',
        'id': '1',
        'method': 'message/send',
        'params': {
            'message': {
                'messageId': 'req',
                'role': 'user',
                'parts': [{'text': 'hello'}],
            }
        },
    }

    response = TestClient(Starlette(routes=routes)).post(
        '/', json=request_payload
    )

    assert 'result' in response.json()
    call_context = mock_handler.on_message_send.call_args[0][1]
    assert call_context.tenant == 'caller-tenant'


def test_get_task_v03_compat(
    client: TestClient, mock_handler: AsyncMock
) -> None:
    request_payload = {
        'jsonrpc': '2.0',
        'id': '2',
        'method': 'tasks/get',
        'params': {'id': 'test_task_id'},
    }

    response = client.post('/', json=request_payload)
    assert response.status_code == 200
    data = response.json()

    assert data['jsonrpc'] == '2.0'
    assert data['id'] == '2'
    assert 'result' in data
    assert data['result']['id'] == 'test_task_id'
    assert data['result']['status']['state'] == 'completed'


def test_delete_push_notification_config_v03_compat_returns_null_result(
    client: TestClient, mock_handler: AsyncMock
) -> None:
    """A successful delete carries `"result": null`, as JSON-RPC 2.0 requires."""
    mock_handler.on_delete_task_push_notification_config.return_value = None
    request_payload = {
        'jsonrpc': '2.0',
        'id': '5',
        'method': 'tasks/pushNotificationConfig/delete',
        'params': {'id': 'test_task_id', 'pushNotificationConfigId': 'cfg'},
    }

    response = client.post('/', json=request_payload)
    assert response.status_code == 200
    data = response.json()

    assert data == {'jsonrpc': '2.0', 'id': '5', 'result': None}
    types_v03.DeleteTaskPushNotificationConfigResponse.model_validate(data)


def test_get_extended_agent_card_v03_compat(
    client: TestClient, mock_handler: AsyncMock, agent_card: AgentCard
) -> None:
    """Test that the v0.3 method name 'agent/getAuthenticatedExtendedCard' is correctly routed."""
    mock_handler.on_get_extended_agent_card.return_value = agent_card
    request_payload = {
        'jsonrpc': '2.0',
        'id': '3',
        'method': 'agent/getAuthenticatedExtendedCard',
        'params': {},
    }

    response = client.post('/', json=request_payload)
    assert response.status_code == 200
    data = response.json()

    assert data['jsonrpc'] == '2.0'
    assert data['id'] == '3'
    assert 'result' in data
    # The result should be a v0.3 AgentCard
    assert 'supportsAuthenticatedExtendedCard' in data['result']


def test_get_task_not_found_v03_compat(
    client: TestClient, mock_handler: AsyncMock
) -> None:
    mock_handler.on_get_task.return_value = None
    request_payload = {
        'jsonrpc': '2.0',
        'id': '4',
        'method': 'tasks/get',
        'params': {'id': 'missing_task_id'},
    }

    response = client.post('/', json=request_payload)
    assert response.status_code == 200
    data = response.json()

    assert data['id'] == '4'
    assert data['error']['code'] == -32001
    assert data['error']['message'] == 'Task not found'


def test_invalid_params_v03_compat(
    client: TestClient, mock_handler: AsyncMock
) -> None:
    # The JSON-RPC envelope is valid but the params are not: a v0.3 Message
    # requires `parts`, so validating params fails and must return -32602.
    request_payload = {
        'jsonrpc': '2.0',
        'id': '7',
        'method': 'message/send',
        'params': {'message': {'messageId': 'req', 'role': 'user'}},
    }

    response = client.post('/', json=request_payload)
    assert response.status_code == 200
    data = response.json()

    assert data['id'] == '7'
    assert data['error']['code'] == -32602
    mock_handler.on_message_send.assert_not_called()


@pytest.mark.parametrize('file_bytes', ['a', '\u00e9'])
def test_invalid_file_bytes_v03_compat(
    client: TestClient, mock_handler: AsyncMock, file_bytes: str
) -> None:
    # `bytes` passes v0.3 model validation as a plain string, so invalid
    # base64 is only caught during conversion and must return -32602.
    request_payload = {
        'jsonrpc': '2.0',
        'id': '8',
        'method': 'message/send',
        'params': {
            'message': {
                'messageId': 'req',
                'role': 'user',
                'parts': [{'kind': 'file', 'file': {'bytes': file_bytes}}],
            }
        },
    }

    response = client.post('/', json=request_payload)
    assert response.status_code == 200
    data = response.json()

    assert data['id'] == '8'
    assert data['error']['code'] == -32602
    mock_handler.on_message_send.assert_not_called()


@pytest.mark.parametrize('file_bytes', ['a', '\u00e9'])
def test_message_stream_invalid_file_bytes_v03_compat(
    client: TestClient, mock_handler: AsyncMock, file_bytes: str
) -> None:
    request_payload = {
        'jsonrpc': '2.0',
        'id': '9',
        'method': 'message/stream',
        'params': {
            'message': {
                'messageId': 'req',
                'role': 'user',
                'parts': [{'kind': 'file', 'file': {'bytes': file_bytes}}],
            }
        },
    }

    response = client.post('/', json=request_payload)
    assert response.status_code == 200
    events = [
        json.loads(line.removeprefix('data:'))
        for line in response.text.splitlines()
        if line.startswith('data:')
    ]

    assert len(events) == 1
    assert events[0]['id'] == '9'
    assert events[0]['error']['code'] == -32602
    mock_handler.on_message_send_stream.assert_not_called()


@pytest.mark.parametrize(
    ('error', 'expected_code'),
    [
        (TaskNotFoundError(), -32001),
        (TaskNotCancelableError(), -32002),
        (UnsupportedOperationError(), -32004),
    ],
)
def test_cancel_task_v03_compat_maps_a2a_error_codes(
    client: TestClient,
    mock_handler: AsyncMock,
    error: A2AError,
    expected_code: int,
) -> None:
    mock_handler.on_cancel_task.side_effect = error
    request_payload = {
        'jsonrpc': '2.0',
        'id': '5',
        'method': 'tasks/cancel',
        'params': {'id': 'test_task_id'},
    }

    response = client.post('/', json=request_payload)
    assert response.status_code == 200
    data = response.json()

    assert data['id'] == '5'
    assert data['error']['code'] == expected_code
    assert data['error']['message'] == error.message


def test_message_stream_v03_compat_maps_a2a_error_code(
    client: TestClient, mock_handler: AsyncMock
) -> None:
    async def failing_stream(
        *args: object, **kwargs: object
    ) -> AsyncIterator[MagicMock]:
        raise TaskNotFoundError
        yield MagicMock()

    mock_handler.on_message_send_stream = failing_stream
    request_payload = {
        'jsonrpc': '2.0',
        'id': '6',
        'method': 'message/stream',
        'params': {
            'message': {
                'messageId': 'req',
                'role': 'user',
                'parts': [{'text': 'hello'}],
            }
        },
    }

    response = client.post('/', json=request_payload)
    assert response.status_code == 200
    events = [
        json.loads(line.removeprefix('data:'))
        for line in response.text.splitlines()
        if line.startswith('data:')
    ]

    assert len(events) == 1
    assert events[0]['id'] == '6'
    assert events[0]['error']['code'] == -32001
    assert events[0]['error']['message'] == 'Task not found'


def _assert_error_logged(
    records: list[logging.LogRecord],
    err: BaseException,
) -> None:
    assert any(
        record.name == jsonrpc_adapter.__name__
        and record.levelno == logging.ERROR
        and record.exc_info is not None
        and record.exc_info[1] is err
        and record.exc_info[2] is not None
        for record in records
    )


def test_unhandled_exception_v03_compat_returns_generic_internal_error(
    client: TestClient,
    mock_handler: AsyncMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    err = RuntimeError('secret v03 db detail')
    mock_handler.on_get_task.side_effect = err
    request_payload = {
        'jsonrpc': '2.0',
        'id': '8',
        'method': 'tasks/get',
        'params': {'id': 'test_task_id'},
    }

    response = client.post('/', json=request_payload)

    assert response.status_code == 200
    data = response.json()
    assert data['id'] == '8'
    assert data['error']['code'] == -32603
    assert data['error']['message'] == 'Internal error'
    assert 'secret v03 db detail' not in response.text
    _assert_error_logged(caplog.records, err)


def test_message_stream_unhandled_exception_v03_compat_returns_generic_internal_error(
    client: TestClient,
    mock_handler: AsyncMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    err = RuntimeError('secret v03 stream detail')

    async def failing_stream(
        *args: object, **kwargs: object
    ) -> AsyncIterator[MagicMock]:
        raise err
        yield MagicMock()

    mock_handler.on_message_send_stream = failing_stream
    request_payload = {
        'jsonrpc': '2.0',
        'id': '9',
        'method': 'message/stream',
        'params': {
            'message': {
                'messageId': 'req',
                'role': 'user',
                'parts': [{'text': 'hello'}],
            }
        },
    }

    response = client.post('/', json=request_payload)

    assert response.status_code == 200
    events = [
        json.loads(line.removeprefix('data:'))
        for line in response.text.splitlines()
        if line.startswith('data:')
    ]
    assert len(events) == 1
    assert events[0] == {
        'jsonrpc': '2.0',
        'id': '9',
        'error': {'code': -32603, 'message': 'Internal error'},
    }
    assert 'secret v03 stream detail' not in response.text
    _assert_error_logged(caplog.records, err)
