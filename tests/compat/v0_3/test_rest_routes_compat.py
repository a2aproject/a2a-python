import json
import logging

from collections.abc import AsyncIterator
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from a2a.compat.v0_3 import a2a_v0_3_pb2, rest_adapter
from a2a.compat.v0_3.rest_adapter import REST03Adapter
from a2a.compat.v0_3.rest_transport import CompatRestTransport
from a2a.server.request_handlers.request_handler import RequestHandler
from a2a.server.routes import create_agent_card_routes
from a2a.server.routes.rest_routes import create_rest_routes
from a2a.types.a2a_pb2 import (
    AgentCard,
    DeleteTaskPushNotificationConfigRequest,
    Message as Message10,
    Part as Part10,
    Role as Role10,
    Task as Task10,
    TaskState as TaskState10,
    TaskStatus as TaskStatus10,
)
from a2a.utils._httpx_compat import httpx_lib
from a2a.utils.errors import (
    ContentTypeNotSupportedError,
    TaskNotFoundError,
)
from fastapi import FastAPI
from google.protobuf import json_format
from starlette.applications import Starlette
from starlette.datastructures import Headers
from starlette.requests import Request


pytestmark = pytest.mark.httpx2


logger = logging.getLogger(__name__)


@pytest.mark.anyio
async def test_shutdown_grace_period_is_passed_to_event_source_response(
    request_handler: RequestHandler,
) -> None:
    async def stream(
        request: Request, context: object
    ) -> AsyncIterator[dict[str, str]]:
        yield {'result': 'value'}

    adapter = REST03Adapter(
        http_handler=request_handler,
        shutdown_grace_period=30.0,
    )
    mock_req = MagicMock(spec=Request)
    mock_req.body = AsyncMock(return_value=b'{}')
    mock_req.headers = Headers({'a2a-version': '0.3'})
    mock_req.user = MagicMock(is_authenticated=False)
    mock_req.auth = None
    mock_req.scope = {}

    with patch.object(
        rest_adapter, 'create_event_source_response'
    ) as response_class:
        await adapter._handle_streaming_request(stream, mock_req)

    response_class.assert_called_once()
    assert response_class.call_args.kwargs['shutdown_grace_period'] == 30.0


@pytest.fixture
async def agent_card() -> AgentCard:
    mock_agent_card = MagicMock(spec=AgentCard)
    mock_agent_card.url = 'http://mockurl.com'

    # Mock the capabilities object with streaming disabled
    mock_capabilities = MagicMock()
    mock_capabilities.streaming = False
    mock_capabilities.push_notifications = True
    mock_capabilities.extended_agent_card = True
    mock_agent_card.capabilities = mock_capabilities

    return mock_agent_card


@pytest.fixture
async def request_handler() -> RequestHandler:
    return MagicMock(spec=RequestHandler)


@pytest.fixture
async def app(
    agent_card: AgentCard,
    request_handler: RequestHandler,
) -> Starlette:
    """Builds the Starlette application for testing."""
    request_handler._agent_card = agent_card
    rest_routes = create_rest_routes(
        request_handler=request_handler, enable_v0_3_compat=True
    )
    agent_card_routes = create_agent_card_routes(
        agent_card=agent_card, card_url='/well-known/agent.json'
    )
    return Starlette(routes=rest_routes + agent_card_routes)


@pytest.fixture
async def client(app: FastAPI) -> httpx_lib.AsyncClient:
    return httpx_lib.AsyncClient(
        transport=httpx_lib.ASGITransport(app=app), base_url='http://testapp'
    )


@pytest.mark.anyio
async def test_send_message_success_message_v03(
    client: httpx_lib.AsyncClient, request_handler: MagicMock
) -> None:
    expected_response = a2a_v0_3_pb2.SendMessageResponse(
        msg=a2a_v0_3_pb2.Message(
            message_id='test',
            role=a2a_v0_3_pb2.Role.ROLE_AGENT,
            content=[a2a_v0_3_pb2.Part(text='response message')],
        ),
    )
    request_handler.on_message_send.return_value = Message10(
        message_id='test',
        role=Role10.ROLE_AGENT,
        parts=[Part10(text='response message')],
    )

    request = a2a_v0_3_pb2.SendMessageRequest(
        request=a2a_v0_3_pb2.Message(
            message_id='req',
            role=a2a_v0_3_pb2.Role.ROLE_USER,
            content=[a2a_v0_3_pb2.Part(text='hello')],
        ),
    )

    response = await client.post(
        '/v1/message:send', json=json_format.MessageToDict(request)
    )
    response.raise_for_status()

    actual_response = a2a_v0_3_pb2.SendMessageResponse()
    json_format.Parse(response.text, actual_response)
    assert expected_response == actual_response


@pytest.mark.anyio
async def test_send_message_success_task_v03(
    client: httpx_lib.AsyncClient, request_handler: MagicMock
) -> None:
    expected_response = a2a_v0_3_pb2.SendMessageResponse(
        task=a2a_v0_3_pb2.Task(
            id='test_task_id',
            context_id='test_context_id',
            status=a2a_v0_3_pb2.TaskStatus(
                state=a2a_v0_3_pb2.TaskState.TASK_STATE_COMPLETED,
            ),
        ),
    )
    request_handler.on_message_send.return_value = Task10(
        id='test_task_id',
        context_id='test_context_id',
        status=TaskStatus10(
            state=TaskState10.TASK_STATE_COMPLETED,
        ),
    )

    request = a2a_v0_3_pb2.SendMessageRequest(
        request=a2a_v0_3_pb2.Message(),
    )

    response = await client.post(
        '/v1/message:send', json=json_format.MessageToDict(request)
    )
    response.raise_for_status()

    actual_response = a2a_v0_3_pb2.SendMessageResponse()
    json_format.Parse(response.text, actual_response)
    assert expected_response == actual_response


@pytest.mark.anyio
async def test_get_task_v03(
    client: httpx_lib.AsyncClient, request_handler: MagicMock
) -> None:
    expected_response = a2a_v0_3_pb2.Task(
        id='test_task_id',
        context_id='test_context_id',
        status=a2a_v0_3_pb2.TaskStatus(
            state=a2a_v0_3_pb2.TaskState.TASK_STATE_COMPLETED,
        ),
    )
    request_handler.on_get_task.return_value = Task10(
        id='test_task_id',
        context_id='test_context_id',
        status=TaskStatus10(
            state=TaskState10.TASK_STATE_COMPLETED,
        ),
    )

    response = await client.get('/v1/tasks/test_task_id')
    response.raise_for_status()

    actual_response = a2a_v0_3_pb2.Task()
    json_format.Parse(response.text, actual_response)
    assert expected_response == actual_response


@pytest.mark.anyio
async def test_get_task_v03_non_integer_history_length(
    client: httpx_lib.AsyncClient, request_handler: MagicMock
) -> None:
    response = await client.get('/v1/tasks/test_task_id?historyLength=abc')

    assert response.status_code == 400
    assert response.json()['error']['status'] == 'INVALID_ARGUMENT'
    request_handler.on_get_task.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize(
    'path',
    ['/v1/message:send', '/v1/tasks/test_task_id/pushNotificationConfigs'],
)
async def test_invalid_utf8_body_v03_is_bad_request(
    client: httpx_lib.AsyncClient, path: str
) -> None:
    response = await client.post(
        path, content=b'{"message": {"messageId": "\xff"}}'
    )

    assert response.status_code == 400
    assert response.json()['error']['status'] == 'INVALID_ARGUMENT'


@pytest.mark.anyio
async def test_delete_push_notification_config_v03(
    client: httpx_lib.AsyncClient, request_handler: MagicMock
) -> None:
    request_handler.on_delete_task_push_notification_config.return_value = None

    response = await client.delete(
        '/v1/tasks/test_task_id/pushNotificationConfigs/push-1'
    )

    assert response.status_code == 200
    assert response.json() == {}
    request_handler.on_delete_task_push_notification_config.assert_awaited_once()
    params = request_handler.on_delete_task_push_notification_config.call_args[
        0
    ][0]
    assert params == DeleteTaskPushNotificationConfigRequest(
        task_id='test_task_id', id='push-1'
    )


@pytest.mark.anyio
async def test_delete_push_notification_config_v03_unknown_task_returns_404(
    client: httpx_lib.AsyncClient, request_handler: MagicMock
) -> None:
    request_handler.on_delete_task_push_notification_config.side_effect = (
        TaskNotFoundError
    )

    response = await client.delete(
        '/v1/tasks/unknown/pushNotificationConfigs/push-1'
    )

    assert response.status_code == 404
    assert response.json()['error']['status'] == 'NOT_FOUND'


@pytest.mark.anyio
async def test_compat_rest_client_deletes_push_notification_config(
    client: httpx_lib.AsyncClient, request_handler: MagicMock
) -> None:
    request_handler.on_delete_task_push_notification_config.return_value = None
    transport = CompatRestTransport(
        httpx_client=client,
        agent_card=AgentCard(),
        url='http://testapp',
    )

    await transport.delete_task_push_notification_config(
        DeleteTaskPushNotificationConfigRequest(
            task_id='test_task_id', id='push-1'
        )
    )

    request_handler.on_delete_task_push_notification_config.assert_awaited_once()
    params = request_handler.on_delete_task_push_notification_config.call_args[
        0
    ][0]
    assert params == DeleteTaskPushNotificationConfigRequest(
        task_id='test_task_id', id='push-1'
    )


@pytest.mark.anyio
async def test_list_tasks_not_in_v03_adapter_routes(
    request_handler: RequestHandler,
) -> None:
    adapter = REST03Adapter(http_handler=request_handler)
    assert ('/v1/tasks', 'GET') not in adapter.routes()


@pytest.mark.anyio
async def test_cancel_task_v03(
    client: httpx_lib.AsyncClient, request_handler: MagicMock
) -> None:
    expected_response = a2a_v0_3_pb2.Task(
        id='test_task_id',
        context_id='test_context_id',
        status=a2a_v0_3_pb2.TaskStatus(
            state=a2a_v0_3_pb2.TaskState.TASK_STATE_CANCELLED,
        ),
    )
    request_handler.on_cancel_task.return_value = Task10(
        id='test_task_id',
        context_id='test_context_id',
        status=TaskStatus10(
            state=TaskState10.TASK_STATE_CANCELED,
        ),
    )

    response = await client.post('/v1/tasks/test_task_id:cancel')
    response.raise_for_status()

    actual_response = a2a_v0_3_pb2.Task()
    json_format.Parse(response.text, actual_response)
    assert expected_response == actual_response


@pytest.mark.anyio
async def test_v03_streaming_does_not_ascii_escape_non_ascii(
    request_handler: RequestHandler,
) -> None:
    """v0.3 REST streaming must emit raw UTF-8 for non-ASCII characters.

    Regression test for https://github.com/a2aproject/a2a-python/issues/1078.
    """
    adapter = REST03Adapter(http_handler=request_handler)
    non_ascii_text = '你好'

    async def stream_with_non_ascii(
        request: Request, context: object
    ) -> AsyncIterator[dict]:
        yield {'msg': {'text': non_ascii_text}}

    mock_req = MagicMock(spec=Request)
    mock_req.body = AsyncMock(return_value=b'{}')
    mock_req.headers = Headers({'a2a-version': '0.3'})
    mock_req.user = MagicMock(is_authenticated=False)
    mock_req.auth = None
    mock_req.scope = {}

    response = await adapter._handle_streaming_request(
        stream_with_non_ascii, mock_req
    )
    chunks = []
    async for chunk in response.body_iterator:
        chunks.append(chunk)

    assert len(chunks) == 1
    chunk = chunks[0]
    payload = getattr(chunk, 'data', chunk)
    if isinstance(payload, bytes):
        payload = payload.decode('utf-8')
    assert non_ascii_text in payload
    assert '\\u4f60\\u597d' not in payload


@pytest.mark.anyio
async def test_v03_message_stream_malformed_json_returns_400(
    client: httpx_lib.AsyncClient, request_handler: MagicMock
) -> None:
    response = await client.post(
        '/v1/message:stream',
        content=b'{bad',
        headers={'Content-Type': 'application/json'},
    )

    assert response.status_code == 400
    assert response.headers['content-type'].startswith('application/json')
    assert response.json()['error']['status'] == 'INVALID_ARGUMENT'
    request_handler.on_message_send_stream.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize(
    'endpoint',
    ['/v1/message:send', '/v1/message:stream'],
)
@pytest.mark.parametrize(
    'content_part',
    [
        {},
        {'file': {'fileWithBytes': 'iVBORw0KGgo='}},
    ],
    ids=['empty_part', 'non_utf8_file_bytes'],
)
async def test_v03_message_endpoints_invalid_part_returns_400(
    client: httpx_lib.AsyncClient,
    request_handler: MagicMock,
    endpoint: str,
    content_part: dict[str, object],
) -> None:
    response = await client.post(
        endpoint,
        json={
            'request': {
                'messageId': 'msg-1',
                'role': 'ROLE_USER',
                'content': [content_part],
            }
        },
    )

    assert response.status_code == 400
    assert response.headers['content-type'].startswith('application/json')
    body = response.json()
    assert body['error']['status'] == 'INVALID_ARGUMENT'
    assert body['error']['details'][0]['reason'] == 'INVALID_PARAMS'
    request_handler.on_message_send.assert_not_called()
    request_handler.on_message_send_stream.assert_not_called()


@pytest.mark.anyio
async def test_v03_subscribe_unknown_task_returns_404(
    client: httpx_lib.AsyncClient, request_handler: MagicMock
) -> None:
    async def not_found(*args: object, **kwargs: object) -> AsyncIterator[None]:
        raise TaskNotFoundError
        yield

    request_handler.on_subscribe_to_task.side_effect = not_found

    response = await client.post('/v1/tasks/unknown:subscribe')

    assert response.status_code == 404
    assert response.json()['error']['status'] == 'NOT_FOUND'


@pytest.mark.anyio
async def test_v03_streaming_yields_all_events_in_order(
    request_handler: RequestHandler,
) -> None:
    adapter = REST03Adapter(http_handler=request_handler)

    async def stream(
        request: Request, context: object
    ) -> AsyncIterator[dict[str, int]]:
        for i in range(3):
            yield {'n': i}

    mock_req = MagicMock(spec=Request)
    mock_req.body = AsyncMock(return_value=b'{}')
    mock_req.headers = Headers({'a2a-version': '0.3'})
    mock_req.user = MagicMock(is_authenticated=False)
    mock_req.auth = None
    mock_req.scope = {}

    response = await adapter._handle_streaming_request(stream, mock_req)
    chunks = [chunk async for chunk in response.body_iterator]

    assert [json.loads(chunk) for chunk in chunks] == [
        {'n': 0},
        {'n': 1},
        {'n': 2},
    ]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ('error', 'expected_code', 'expected_message'),
    [
        (ContentTypeNotSupportedError(message='no audio'), 400, 'no audio'),
        (RuntimeError('internal detail'), 500, 'unknown exception'),
    ],
)
@pytest.mark.parametrize(
    ('handler_name', 'path'),
    [
        ('on_message_send_stream', '/v1/message:stream'),
        ('on_subscribe_to_task', '/v1/tasks/t1:subscribe'),
    ],
)
async def test_v03_stream_error_after_first_event_sends_error_event(
    client: httpx_lib.AsyncClient,
    request_handler: MagicMock,
    handler_name: str,
    path: str,
    error: Exception,
    expected_code: int,
    expected_message: str,
) -> None:
    async def fail_midway(
        *args: object, **kwargs: object
    ) -> AsyncIterator[Task10]:
        yield Task10(
            id='t1',
            context_id='c1',
            status=TaskStatus10(state=TaskState10.TASK_STATE_WORKING),
        )
        raise error

    getattr(request_handler, handler_name).side_effect = fail_midway
    body = json_format.MessageToDict(
        a2a_v0_3_pb2.SendMessageRequest(
            request=a2a_v0_3_pb2.Message(
                message_id='m1',
                role=a2a_v0_3_pb2.Role.ROLE_USER,
                content=[a2a_v0_3_pb2.Part(text='hi')],
            )
        )
    )

    response = await client.post(path, json=body)

    assert response.status_code == 200
    first, last = response.text.strip().split('\r\n\r\n')
    assert json.loads(first.removeprefix('data: '))['task']['id'] == 't1'
    event_line, data_line = last.split('\r\n')
    assert event_line == 'event: error'
    payload = json.loads(data_line.removeprefix('data: '))
    assert payload['error']['code'] == expected_code
    assert payload['error']['message'] == expected_message
