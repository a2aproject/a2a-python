import json

from collections.abc import AsyncGenerator, Awaitable, Callable
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio

from a2a.client.errors import A2AClientError
from a2a.compat.v0_3 import types as types_v03
from a2a.compat.v0_3.rest_transport import CompatRestTransport
from a2a.server.context import ServerCallContext
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.request_handlers.request_handler import RequestHandler
from a2a.server.routes import create_rest_routes
from a2a.server.tasks import (
    InMemoryPushNotificationConfigStore,
    InMemoryTaskStore,
)
from a2a.types.a2a_pb2 import (
    AgentCapabilities,
    AgentCard,
    CancelTaskRequest,
    DeleteTaskPushNotificationConfigRequest,
    GetExtendedAgentCardRequest,
    GetTaskPushNotificationConfigRequest,
    GetTaskRequest,
    ListTaskPushNotificationConfigsRequest,
    ListTasksRequest,
    Message,
    Role,
    SendMessageConfiguration,
    SendMessageRequest,
    SendMessageResponse,
    StreamResponse,
    SubscribeToTaskRequest,
    Task,
    TaskPushNotificationConfig,
    TaskState,
    TaskStatus,
)
from a2a.utils._httpx_compat import Request, Response, httpx_lib
from a2a.utils.errors import (
    A2AError,
    InvalidParamsError,
    MethodNotFoundError,
    TaskNotCancelableError,
    TaskNotFoundError,
)
from starlette.applications import Starlette


pytestmark = pytest.mark.httpx2


@pytest.fixture
def mock_httpx_client():
    client = AsyncMock(spec=httpx_lib.AsyncClient)
    client.is_closed = False
    return client


@pytest.fixture
def agent_card():
    return AgentCard(capabilities=AgentCapabilities(extended_agent_card=True))


@pytest.fixture
def transport(mock_httpx_client, agent_card):
    return CompatRestTransport(
        httpx_client=mock_httpx_client,
        agent_card=agent_card,
        url='http://example.com',
    )


@pytest.mark.asyncio
async def test_compat_rest_transport_send_message_response_msg_parsing(
    transport,
):
    mock_response = MagicMock(spec=httpx_lib.Response)
    mock_response.json.return_value = {
        'msg': {'messageId': 'msg-123', 'role': 'agent'}
    }

    async def mock_send_request(*args, **kwargs):
        return mock_response.json()

    transport._send_request = mock_send_request

    req = SendMessageRequest(
        message=Message(message_id='msg-1', role=Role.ROLE_USER)
    )

    response = await transport.send_message(req)

    expected_response = SendMessageResponse(
        message=Message(message_id='msg-123', role=Role.ROLE_AGENT)
    )
    assert response == expected_response


@pytest.mark.asyncio
async def test_compat_rest_transport_send_message_task(transport):
    mock_response = MagicMock(spec=httpx_lib.Response)
    mock_response.json.return_value = {'task': {'id': 'task-123'}}

    async def mock_send_request(*args, **kwargs):
        return mock_response.json()

    transport._send_request = mock_send_request

    req = SendMessageRequest(
        message=Message(message_id='msg-1', role=Role.ROLE_USER)
    )

    response = await transport.send_message(req)

    expected_response = SendMessageResponse(
        task=Task(id='task-123', status=Task(id='task-123').status)
    )
    assert response == expected_response


@pytest.mark.asyncio
async def test_compat_rest_transport_get_task(transport):
    async def mock_send_request(*args, **kwargs):
        return {'id': 'task-123'}

    transport._send_request = mock_send_request

    req = GetTaskRequest(id='task-123')
    response = await transport.get_task(req)

    expected_response = Task(id='task-123', status=TaskStatus())
    assert response == expected_response


@pytest.mark.asyncio
async def test_compat_rest_transport_cancel_task(transport):
    async def mock_send_request(*args, **kwargs):
        return {'id': 'task-123'}

    transport._send_request = mock_send_request

    req = CancelTaskRequest(id='task-123')
    response = await transport.cancel_task(req)

    expected_response = Task(id='task-123', status=TaskStatus())
    assert response == expected_response


@pytest.mark.asyncio
async def test_compat_rest_transport_create_task_push_notification_config(
    transport,
):
    async def mock_send_request(*args, **kwargs):
        return {
            'name': 'tasks/task-123/pushNotificationConfigs/push-123',
            'pushNotificationConfig': {'url': 'http://push', 'id': 'push-123'},
        }

    transport._send_request = mock_send_request

    req = TaskPushNotificationConfig(
        task_id='task-123', id='push-123', url='http://push'
    )
    response = await transport.create_task_push_notification_config(req)

    expected_response = TaskPushNotificationConfig(
        id='push-123', task_id='task-123', url='http://push'
    )
    assert response == expected_response


@pytest.mark.asyncio
async def test_compat_rest_transport_get_task_push_notification_config(
    transport,
):
    async def mock_send_request(*args, **kwargs):
        return {
            'name': 'tasks/task-123/pushNotificationConfigs/push-123',
            'pushNotificationConfig': {'url': 'http://push', 'id': 'push-123'},
        }

    transport._send_request = mock_send_request

    req = GetTaskPushNotificationConfigRequest(
        task_id='task-123', id='push-123'
    )
    response = await transport.get_task_push_notification_config(req)

    expected_response = TaskPushNotificationConfig(
        id='push-123', task_id='task-123', url='http://push'
    )
    assert response == expected_response


@pytest.mark.asyncio
async def test_compat_rest_transport_get_extended_agent_card(transport):
    async def mock_send_request(*args, **kwargs):
        return {
            'name': 'ExtendedAgent',
            'capabilities': {},
            'supportsAuthenticatedExtendedCard': True,
        }

    transport._send_request = mock_send_request

    req = GetExtendedAgentCardRequest()
    response = await transport.get_extended_agent_card(req)

    assert response.name == 'ExtendedAgent'
    assert response.capabilities.extended_agent_card is True


@pytest.mark.asyncio
async def test_compat_rest_transport_get_extended_agent_card_keeps_security(
    transport,
):
    """v0.3 servers send the card as JSON, not as the v0.3 proto."""
    card = types_v03.AgentCard(
        name='ExtendedAgent',
        description='Extended',
        version='1.0.0',
        url='http://example.com',
        capabilities=types_v03.AgentCapabilities(),
        default_input_modes=['text/plain'],
        default_output_modes=['text/plain'],
        skills=[
            types_v03.AgentSkill(
                id='skill-1',
                name='Skill',
                description='Skill',
                tags=['tag'],
                security=[{'bearer': []}],
            )
        ],
        security_schemes={
            'bearer': types_v03.SecurityScheme(
                root=types_v03.HTTPAuthSecurityScheme(scheme='bearer')
            )
        },
        security=[{'bearer': []}],
        supports_authenticated_extended_card=True,
    )

    async def mock_send_request(*args, **kwargs):
        # Same serialization as REST03Handler.on_get_extended_agent_card.
        return card.model_dump(mode='json', exclude_none=True)

    transport._send_request = mock_send_request

    response = await transport.get_extended_agent_card(
        GetExtendedAgentCardRequest()
    )

    scheme = response.security_schemes['bearer']
    assert scheme.WhichOneof('scheme') == 'http_auth_security_scheme'
    assert scheme.http_auth_security_scheme.scheme == 'bearer'
    assert list(response.security_requirements[0].schemes) == ['bearer']
    assert list(response.skills[0].security_requirements[0].schemes) == [
        'bearer'
    ]


@pytest.mark.asyncio
async def test_compat_rest_transport_get_extended_agent_card_not_supported(
    transport,
):
    transport.agent_card.capabilities.extended_agent_card = False

    req = GetExtendedAgentCardRequest()
    response = await transport.get_extended_agent_card(req)

    assert response == transport.agent_card


@pytest.mark.asyncio
async def test_compat_rest_transport_close(transport, mock_httpx_client):
    await transport.close()
    mock_httpx_client.aclose.assert_called_once()


@pytest.mark.asyncio
async def test_compat_rest_transport_send_message_streaming(transport):
    async def mock_send_stream_request(*args, **kwargs):
        task = Task(id='task-123')
        task.status.message.role = Role.ROLE_AGENT
        yield StreamResponse(task=task)
        yield StreamResponse(message=Message(message_id='msg-123'))

    transport._send_stream_request = mock_send_stream_request

    req = SendMessageRequest(
        message=Message(message_id='msg-1', role=Role.ROLE_USER)
    )

    events = [event async for event in transport.send_message_streaming(req)]

    assert len(events) == 2
    expected_task = Task(id='task-123')
    expected_task.status.message.role = Role.ROLE_AGENT
    assert events[0] == StreamResponse(task=expected_task)
    assert events[1] == StreamResponse(message=Message(message_id='msg-123'))


def create_405_error():
    mock_response = MagicMock(spec=httpx_lib.Response)
    mock_response.status_code = 405
    mock_response.json.return_value = {
        'type': 'MethodNotAllowed',
        'message': 'Method Not Allowed',
    }
    mock_request = MagicMock(spec=httpx_lib.Request)
    mock_request.url = 'http://example.com/v1/tasks/task-123:subscribe'

    status_error = httpx_lib.HTTPStatusError(
        '405 Method Not Allowed', request=mock_request, response=mock_response
    )
    raise A2AClientError('HTTP Error 405') from status_error


def create_500_error():
    mock_response = MagicMock(spec=httpx_lib.Response)
    mock_response.status_code = 500
    mock_response.json.return_value = {
        'type': 'InternalError',
        'message': 'Internal Error',
    }
    mock_request = MagicMock(spec=httpx_lib.Request)

    status_error = httpx_lib.HTTPStatusError(
        '500 Internal Error', request=mock_request, response=mock_response
    )
    raise A2AClientError('HTTP Error 500') from status_error


@pytest.mark.asyncio
async def test_compat_rest_transport_subscribe_post_works_no_retry(transport):
    """Scenario: POST works, no retry."""

    async def mock_stream(method, path, context=None, json=None):
        assert method == 'POST'
        assert json is None
        task = Task(id='task-123')
        task.status.message.role = Role.ROLE_AGENT
        yield StreamResponse(task=task)

    transport._send_stream_request = mock_stream

    req = SubscribeToTaskRequest(id='task-123')
    events = [event async for event in transport.subscribe(req)]

    assert len(events) == 1
    expected_task = Task(id='task-123')
    expected_task.status.message.role = Role.ROLE_AGENT
    assert events[0] == StreamResponse(task=expected_task)
    assert transport._subscribe_method_override is None


@pytest.mark.asyncio
async def test_compat_rest_transport_subscribe_post_405_retry_get_success(
    transport,
):
    """Scenario: POST returns 405, automatic retry GET. Second call uses GET directly."""
    call_count = 0

    async def mock_stream(method, path, context=None, json=None):
        nonlocal call_count
        call_count += 1
        if method == 'POST':
            assert json is None
            create_405_error()
        if method == 'GET':
            assert json is None
            task = Task(id='task-123')
            task.status.message.role = Role.ROLE_AGENT
            yield StreamResponse(task=task)

    transport._send_stream_request = mock_stream

    req = SubscribeToTaskRequest(id='task-123')
    events = [event async for event in transport.subscribe(req)]

    assert len(events) == 1
    assert call_count == 2
    assert transport._subscribe_method_override == 'GET'

    # Second call should use GET directly
    call_count = 0
    events = [event async for event in transport.subscribe(req)]
    assert len(events) == 1
    assert call_count == 1  # Only GET called
    assert transport._subscribe_method_override == 'GET'


@pytest.mark.asyncio
async def test_compat_rest_transport_subscribe_post_405_get_405_fails(
    transport,
):
    """Scenario: POST return 405, retry GET, return 405 - error. Second call is just POST."""

    method_count = {}

    async def mock_stream(method, path, context=None, json=None):
        method_count[method] = method_count.get(method, 0) + 1
        if method in {'POST', 'GET'}:
            assert json is None
        # To make it an async generator even when it raises
        if False:
            yield
        create_405_error()

    transport._send_stream_request = mock_stream

    req = SubscribeToTaskRequest(id='task-123')
    with pytest.raises(A2AClientError) as exc_info:
        [event async for event in transport.subscribe(req)]

    assert '405' in str(exc_info.value)
    assert transport._subscribe_method_override == 'POST'
    assert method_count == {'POST': 1, 'GET': 1}
    assert transport._subscribe_auto_method_override is False

    # Second call should try POST directly and fail without retry
    with pytest.raises(A2AClientError):
        [event async for event in transport.subscribe(req)]
    assert transport._subscribe_auto_method_override is False
    assert transport._subscribe_method_override == 'POST'
    assert method_count == {'POST': 2, 'GET': 1}


@pytest.mark.asyncio
async def test_compat_rest_transport_subscribe_post_500_no_retry(transport):
    """Scenario: POST return 500, no automatic retry."""
    call_count = 0

    async def mock_stream(method, path, context=None, json=None):
        nonlocal call_count
        call_count += 1
        assert method == 'POST'
        assert json is None
        if False:
            yield
        create_500_error()

    transport._send_stream_request = mock_stream

    req = SubscribeToTaskRequest(id='task-123')
    with pytest.raises(A2AClientError) as exc_info:
        [event async for event in transport.subscribe(req)]

    assert '500' in str(exc_info.value)
    assert call_count == 1  # No retry on 500
    assert transport._subscribe_method_override is None


@pytest.mark.asyncio
async def test_compat_rest_transport_subscribe_method_override_avoids_retry_get(
    mock_httpx_client, agent_card
):
    """Scenario: Init with GET override, server returns 405, no automatic retry."""
    transport = CompatRestTransport(
        httpx_client=mock_httpx_client,
        agent_card=agent_card,
        url='http://example.com',
        subscribe_method_override='GET',
    )
    call_count = 0

    async def mock_stream(method, path, context=None, json=None):
        nonlocal call_count
        call_count += 1
        assert method == 'GET'
        assert json is None
        if False:
            yield
        create_405_error()

    transport._send_stream_request = mock_stream

    req = SubscribeToTaskRequest(id='task-123')
    with pytest.raises(A2AClientError) as exc_info:
        [event async for event in transport.subscribe(req)]

    assert '405' in str(exc_info.value)
    assert call_count == 1


@pytest.mark.asyncio
async def test_compat_rest_transport_subscribe_method_override_avoids_retry_post(
    mock_httpx_client, agent_card
):
    """Scenario: Init with POST override, server returns 405, no automatic retry."""
    transport = CompatRestTransport(
        httpx_client=mock_httpx_client,
        agent_card=agent_card,
        url='http://example.com',
        subscribe_method_override='POST',
    )
    call_count = 0

    async def mock_stream(method, path, context=None, json=None):
        nonlocal call_count
        call_count += 1
        assert method == 'POST'
        assert json is None
        if False:
            yield
        create_405_error()

    transport._send_stream_request = mock_stream

    req = SubscribeToTaskRequest(id='task-123')
    with pytest.raises(A2AClientError) as exc_info:
        [event async for event in transport.subscribe(req)]

    assert '405' in str(exc_info.value)
    assert call_count == 1


def test_compat_rest_transport_handle_http_error(transport):
    mock_response = MagicMock(spec=httpx_lib.Response)
    mock_response.status_code = 400
    mock_response.json.return_value = {
        'type': 'InvalidParamsError',
        'message': 'Invalid parameters',
    }

    mock_request = MagicMock(spec=httpx_lib.Request)
    mock_request.url = 'http://example.com'

    error = httpx_lib.HTTPStatusError(
        'Error', request=mock_request, response=mock_response
    )

    with pytest.raises(InvalidParamsError) as exc_info:
        transport._handle_http_error(error)

    assert str(exc_info.value) == 'Invalid parameters'


def test_compat_rest_transport_handle_http_error_not_found(transport):
    mock_response = MagicMock(spec=httpx_lib.Response)
    mock_response.status_code = 404
    mock_response.json.side_effect = json.JSONDecodeError('msg', 'doc', 0)

    mock_request = MagicMock(spec=httpx_lib.Request)
    mock_request.url = 'http://example.com'

    error = httpx_lib.HTTPStatusError(
        'Error', request=mock_request, response=mock_response
    )

    with pytest.raises(MethodNotFoundError):
        transport._handle_http_error(error)


def test_compat_rest_transport_handle_http_error_generic(transport):
    mock_response = MagicMock(spec=httpx_lib.Response)
    mock_response.status_code = 500
    mock_response.json.side_effect = json.JSONDecodeError('msg', 'doc', 0)

    mock_request = MagicMock(spec=httpx_lib.Request)
    mock_request.url = 'http://example.com'

    error = httpx_lib.HTTPStatusError(
        'Error', request=mock_request, response=mock_response
    )

    with pytest.raises(A2AClientError):
        transport._handle_http_error(error)


@pytest.mark.asyncio
async def test_compat_rest_transport_list_tasks(transport):
    with pytest.raises(NotImplementedError):
        await transport.list_tasks(ListTasksRequest())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('page_size', 'page_token', 'expected_params', 'next_page_token'),
    [
        (0, '', {}, ''),
        (2, '', {'pageSize': '2'}, 'next+/='),
        (
            2,
            'next+/=',
            {'pageSize': '2', 'pageToken': 'next+/='},
            '',
        ),
    ],
    ids=['unpaginated', 'first-page', 'last-page'],
)
async def test_compat_rest_transport_list_task_push_notification_configs(
    agent_card: AgentCard,
    page_size: int,
    page_token: str,
    expected_params: dict[str, str],
    next_page_token: str,
) -> None:
    received: list[Request] = []

    def handle_request(request: Request) -> Response:
        received.append(request)
        return httpx_lib.Response(
            200,
            json={
                'configs': [
                    {
                        'name': 'tasks/task-123/pushNotificationConfigs/push-1',
                        'pushNotificationConfig': {
                            'url': 'http://push-1',
                            'id': 'push-1',
                        },
                    },
                    {
                        'name': 'tasks/task-123/pushNotificationConfigs/push-2',
                        'pushNotificationConfig': {
                            'url': 'http://push-2',
                            'id': 'push-2',
                        },
                    },
                ],
                **(
                    {'nextPageToken': next_page_token}
                    if next_page_token
                    else {}
                ),
            },
        )

    async with httpx_lib.AsyncClient(
        transport=httpx_lib.MockTransport(handle_request)
    ) as httpx_client:
        transport = CompatRestTransport(
            httpx_client=httpx_client,
            agent_card=agent_card,
            url='http://example.com',
        )
        response = await transport.list_task_push_notification_configs(
            ListTaskPushNotificationConfigsRequest(
                task_id='task-123', page_size=page_size, page_token=page_token
            )
        )

    assert response.next_page_token == next_page_token
    (request,) = received
    assert request.method == 'GET'
    assert request.url.path == '/v1/tasks/task-123/pushNotificationConfigs'
    assert dict(request.url.params) == expected_params
    assert list(response.configs) == [
        TaskPushNotificationConfig(
            id='push-1', task_id='task-123', url='http://push-1'
        ),
        TaskPushNotificationConfig(
            id='push-2', task_id='task-123', url='http://push-2'
        ),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('status_code', 'content'),
    [(200, b'{}'), (204, b''), (200, b'')],
    ids=['json_object', 'no_content', 'empty_200'],
)
async def test_compat_rest_transport_delete_task_push_notification_config(
    agent_card, status_code, content
):
    """v0.3 servers confirm a deletion with `{}`, 204, or a 200 with no body."""
    requests: list[httpx_lib.Request] = []

    def handler(request: httpx_lib.Request) -> httpx_lib.Response:
        requests.append(request)
        return httpx_lib.Response(status_code, content=content)

    async with httpx_lib.AsyncClient(
        transport=httpx_lib.MockTransport(handler)
    ) as http_client:
        transport = CompatRestTransport(
            http_client, agent_card, 'http://example.com'
        )
        response = await transport.delete_task_push_notification_config(
            DeleteTaskPushNotificationConfigRequest(
                task_id='task-123', id='push-123'
            )
        )

    assert response is None
    assert len(requests) == 1
    assert requests[0].method == 'DELETE'
    assert (
        requests[0].url.raw_path
        == b'/v1/tasks/task-123/pushNotificationConfigs/push-123'
    )
    assert requests[0].headers['a2a-version'] == '0.3'


@pytest.mark.asyncio
async def test_compat_rest_transport_delete_task_push_notification_config_error(
    agent_card,
):
    """An error response still raises the mapped A2A error."""
    body = {'type': 'TaskNotFoundError', 'message': 'Task not found'}

    async with httpx_lib.AsyncClient(
        transport=httpx_lib.MockTransport(
            lambda request: httpx_lib.Response(404, json=body)
        )
    ) as http_client:
        transport = CompatRestTransport(
            http_client, agent_card, 'http://example.com'
        )
        with pytest.raises(TaskNotFoundError, match='Task not found'):
            await transport.delete_task_push_notification_config(
                DeleteTaskPushNotificationConfigRequest(
                    task_id='task-123', id='push-123'
                )
            )


@pytest.mark.asyncio
async def test_compat_rest_transport_delete_task_push_notification_config_closed_client(
    agent_card,
):
    """A closed HTTP client raises an A2A error and sends nothing."""
    requests: list[httpx_lib.Request] = []

    def handler(request: httpx_lib.Request) -> httpx_lib.Response:
        requests.append(request)
        return httpx_lib.Response(204)

    http_client = httpx_lib.AsyncClient(
        transport=httpx_lib.MockTransport(handler)
    )
    transport = CompatRestTransport(
        http_client, agent_card, 'http://example.com'
    )
    await http_client.aclose()

    with pytest.raises(A2AClientError, match='HTTP client is closed'):
        await transport.delete_task_push_notification_config(
            DeleteTaskPushNotificationConfigRequest(
                task_id='task-123', id='push-123'
            )
        )

    assert requests == []


@pytest.mark.asyncio
async def test_compat_rest_transport_send_message_empty(transport):
    async def mock_send_request(*args, **kwargs):
        return {}

    transport._send_request = mock_send_request

    req = SendMessageRequest(
        message=Message(message_id='msg-1', role=Role.ROLE_USER)
    )

    response = await transport.send_message(req)
    assert response == SendMessageResponse()


@pytest.mark.asyncio
async def test_compat_rest_transport_send_message_without_configuration(
    transport,
):
    """No configuration is sent, so the server keeps its blocking default."""
    sent: dict = {}

    async def mock_execute_request(method, path, context=None, json=None):
        sent.update(json)
        return {}

    transport._execute_request = mock_execute_request

    req = SendMessageRequest(
        message=Message(message_id='msg-1', role=Role.ROLE_USER)
    )
    await transport.send_message(req)

    assert 'configuration' not in sent


@pytest.mark.asyncio
async def test_compat_rest_transport_send_message_with_configuration(
    transport,
):
    sent: dict = {}

    async def mock_execute_request(method, path, context=None, json=None):
        sent.update(json)
        return {}

    transport._execute_request = mock_execute_request

    req = SendMessageRequest(
        message=Message(message_id='msg-1', role=Role.ROLE_USER),
        configuration=SendMessageConfiguration(
            accepted_output_modes=['text/plain']
        ),
    )
    await transport.send_message(req)

    assert sent['configuration']['blocking'] is True


@pytest.mark.asyncio
async def test_compat_rest_transport_send_message_uses_json_names(transport):
    """The v0.3 spec requires json_name keys in HTTP+JSON bodies."""
    sent: dict = {}

    async def mock_execute_request(method, path, context=None, json=None):
        sent.update(json)
        return {}

    transport._execute_request = mock_execute_request

    req = SendMessageRequest(
        message=Message(
            message_id='msg-1',
            context_id='ctx-1',
            task_id='task-1',
            role=Role.ROLE_USER,
        ),
        configuration=SendMessageConfiguration(
            accepted_output_modes=['text/plain']
        ),
    )
    await transport.send_message(req)

    assert 'request' not in sent
    assert sent['message']['messageId'] == 'msg-1'
    assert sent['message']['contextId'] == 'ctx-1'
    assert sent['message']['taskId'] == 'task-1'
    assert sent['configuration']['acceptedOutputModes'] == ['text/plain']


@pytest.mark.asyncio
async def test_compat_rest_transport_send_message_streaming_uses_json_names(
    transport,
):
    sent: dict = {}

    async def mock_send_stream_request(method, path, context=None, json=None):
        sent.update(json)
        yield StreamResponse(message=Message(message_id='msg-123'))

    transport._send_stream_request = mock_send_stream_request

    req = SendMessageRequest(
        message=Message(
            message_id='msg-1', context_id='ctx-1', role=Role.ROLE_USER
        )
    )
    _ = [event async for event in transport.send_message_streaming(req)]

    assert 'request' not in sent
    assert sent['message']['messageId'] == 'msg-1'
    assert sent['message']['contextId'] == 'ctx-1'


@pytest.mark.asyncio
async def test_compat_rest_transport_create_task_push_notification_config_uses_json_names(
    transport,
):
    sent: dict = {}

    async def mock_execute_request(method, path, context=None, json=None):
        sent.update(json)
        return {
            'name': 'tasks/task-123/pushNotificationConfigs/push-123',
            'pushNotificationConfig': {'url': 'http://push', 'id': 'push-123'},
        }

    transport._execute_request = mock_execute_request

    req = TaskPushNotificationConfig(
        task_id='task-123', id='push-123', url='http://push'
    )
    await transport.create_task_push_notification_config(req)

    assert sent['configId'] == 'push-123'
    assert sent['config']['pushNotificationConfig']['id'] == 'push-123'
    assert 'config_id' not in sent


@pytest.mark.asyncio
async def test_compat_rest_transport_get_task_no_history(transport):
    async def mock_execute_request(method, path, context=None, params=None):
        assert 'historyLength' not in params
        return {'id': 'task-123'}

    transport._execute_request = mock_execute_request

    req = GetTaskRequest(id='task-123')
    response = await transport.get_task(req)
    expected_response = Task(id='task-123', status=TaskStatus())
    assert response == expected_response


@pytest.mark.asyncio
async def test_compat_rest_transport_get_task_with_history(transport):
    async def mock_execute_request(method, path, context=None, params=None):
        assert params['historyLength'] == 10
        return {'id': 'task-123'}

    transport._execute_request = mock_execute_request

    req = GetTaskRequest(id='task-123', history_length=10)
    response = await transport.get_task(req)
    expected_response = Task(id='task-123', status=TaskStatus())
    assert response == expected_response


# v0.3 reads history_length=0 as unlimited, so the agent sends the whole
# history back. A v1.0 caller asking for 0 still has to get none.
_HISTORY_CASES = [
    (None, ['m0', 'm1', 'm2']),
    (0, []),
    (1, ['m2']),
    (3, ['m0', 'm1', 'm2']),
    (5, ['m0', 'm1', 'm2']),
]

_V03_TASK_WITH_HISTORY = {
    'id': 'task-123',
    'contextId': 'ctx-456',
    'status': {'state': 'TASK_STATE_WORKING'},
    'history': [{'messageId': f'm{i}', 'role': 'ROLE_USER'} for i in range(3)],
}


@pytest.mark.asyncio
@pytest.mark.parametrize(('history_length', 'expected_ids'), _HISTORY_CASES)
async def test_compat_rest_transport_get_task_history_length(
    transport, history_length, expected_ids
):
    async def mock_execute_request(method, path, context=None, params=None):
        assert params.get('historyLength') == history_length
        return _V03_TASK_WITH_HISTORY

    transport._execute_request = mock_execute_request

    req = GetTaskRequest(id='task-123', history_length=history_length)
    response = await transport.get_task(req)

    assert [m.message_id for m in response.history] == expected_ids


@pytest.mark.asyncio
@pytest.mark.parametrize(('history_length', 'expected_ids'), _HISTORY_CASES)
async def test_compat_rest_transport_send_message_history_length(
    transport, history_length, expected_ids
):
    async def mock_execute_request(method, path, context=None, json=None):
        return {'task': _V03_TASK_WITH_HISTORY}

    transport._execute_request = mock_execute_request

    req = SendMessageRequest(
        message=Message(message_id='msg-1', role=Role.ROLE_USER),
        configuration=SendMessageConfiguration(history_length=history_length),
    )
    response = await transport.send_message(req)

    assert [m.message_id for m in response.task.history] == expected_ids


@pytest.mark.asyncio
@pytest.mark.parametrize(('history_length', 'expected_ids'), _HISTORY_CASES)
async def test_compat_rest_transport_send_message_streaming_history_length(
    transport, history_length, expected_ids
):
    reply = StreamResponse(
        message=Message(message_id='reply', role=Role.ROLE_AGENT)
    )

    async def mock_send_stream_request(*args, **kwargs):
        task = Task(id='task-123')
        for i in range(3):
            task.history.add(message_id=f'm{i}', role=Role.ROLE_USER)
        yield StreamResponse(task=task)
        yield reply

    transport._send_stream_request = mock_send_stream_request

    req = SendMessageRequest(
        message=Message(message_id='msg-1', role=Role.ROLE_USER),
        configuration=SendMessageConfiguration(history_length=history_length),
    )
    events = [event async for event in transport.send_message_streaming(req)]

    assert [m.message_id for m in events[0].task.history] == expected_ids
    assert events[1] == reply


def test_compat_rest_transport_handle_http_error_invalid_error_type(transport):
    mock_response = MagicMock(spec=httpx_lib.Response)
    mock_response.status_code = 500
    mock_response.json.return_value = {
        'type': 123,
        'message': 'Invalid parameters',
    }

    mock_request = MagicMock(spec=httpx_lib.Request)
    mock_request.url = 'http://example.com'

    error = httpx_lib.HTTPStatusError(
        'Error', request=mock_request, response=mock_response
    )

    with pytest.raises(A2AClientError):
        transport._handle_http_error(error)


@pytest.mark.parametrize(
    ('status_code', 'body', 'expected_error'),
    [
        (401, 'invalid_token', A2AClientError),
        (404, ['Not Found'], MethodNotFoundError),
        (503, None, A2AClientError),
    ],
)
def test_compat_rest_transport_handle_http_error_non_object_body(
    transport, status_code, body, expected_error
):
    mock_response = MagicMock(spec=httpx_lib.Response)
    mock_response.status_code = status_code
    mock_response.json.return_value = body

    mock_request = MagicMock(spec=httpx_lib.Request)
    mock_request.url = 'http://example.com'

    error = httpx_lib.HTTPStatusError(
        'Error', request=mock_request, response=mock_response
    )

    with pytest.raises(expected_error):
        transport._handle_http_error(error)


def test_compat_rest_transport_handle_http_error_deeply_nested_body(transport):
    # No fixed depth reaches the recursion limit on every Python version.
    mock_response = MagicMock(spec=httpx_lib.Response)
    mock_response.status_code = 500
    mock_response.json.side_effect = RecursionError('maximum recursion depth')

    mock_request = MagicMock(spec=httpx_lib.Request)
    mock_request.url = 'http://example.com'

    error = httpx_lib.HTTPStatusError(
        'Error', request=mock_request, response=mock_response
    )

    with pytest.raises(A2AClientError, match='HTTP Error 500'):
        transport._handle_http_error(error)


def test_compat_rest_transport_handle_http_error_unknown_error_type(transport):
    mock_response = MagicMock(spec=httpx_lib.Response)
    mock_response.status_code = 500
    mock_response.json.return_value = {
        'type': 'SomeUnknownErrorClass',
        'message': 'Unknown',
    }

    mock_request = MagicMock(spec=httpx_lib.Request)
    mock_request.url = 'http://example.com'

    error = httpx_lib.HTTPStatusError(
        'Error', request=mock_request, response=mock_response
    )

    with pytest.raises(A2AClientError):
        transport._handle_http_error(error)


@pytest.mark.parametrize(
    ('status_code', 'status', 'reason', 'message', 'expected_error'),
    [
        (
            404,
            'NOT_FOUND',
            'TASK_NOT_FOUND',
            'Task not found',
            TaskNotFoundError,
        ),
        (
            400,
            'FAILED_PRECONDITION',
            'TASK_NOT_CANCELABLE',
            'Task cannot be canceled',
            TaskNotCancelableError,
        ),
    ],
)
def test_compat_rest_transport_handle_http_error_google_rpc_status(
    transport: CompatRestTransport,
    status_code: int,
    status: str,
    reason: str,
    message: str,
    expected_error: type[A2AError],
) -> None:
    mock_response = MagicMock(spec=httpx_lib.Response)
    mock_response.status_code = status_code
    mock_response.json.return_value = {
        'error': {
            'code': status_code,
            'status': status,
            'message': message,
            'details': [
                {
                    '@type': 'type.googleapis.com/google.rpc.ErrorInfo',
                    'reason': reason,
                    'domain': 'a2a-protocol.org',
                    'metadata': {},
                }
            ],
        }
    }

    mock_request = MagicMock(spec=httpx_lib.Request)
    mock_request.url = 'http://example.com'

    error = httpx_lib.HTTPStatusError(
        'Error', request=mock_request, response=mock_response
    )

    with pytest.raises(expected_error) as exc_info:
        transport._handle_http_error(error)

    assert str(exc_info.value) == message


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('handler_method', 'handler_error', 'call'),
    [
        (
            'on_get_task',
            TaskNotFoundError,
            lambda t: t.get_task(GetTaskRequest(id='missing')),
        ),
        (
            'on_cancel_task',
            TaskNotFoundError,
            lambda t: t.cancel_task(CancelTaskRequest(id='missing')),
        ),
        (
            'on_cancel_task',
            TaskNotCancelableError,
            lambda t: t.cancel_task(CancelTaskRequest(id='done')),
        ),
    ],
    ids=['get_missing', 'cancel_missing', 'cancel_completed'],
)
async def test_compat_rest_transport_maps_errors_from_v03_compat_server(
    agent_card: AgentCard,
    handler_method: str,
    handler_error: type[A2AError],
    call: Callable[[CompatRestTransport], Awaitable[Task]],
) -> None:
    request_handler = MagicMock(spec=RequestHandler)
    getattr(request_handler, handler_method).side_effect = handler_error()
    app = Starlette(
        routes=create_rest_routes(
            request_handler=request_handler, enable_v0_3_compat=True
        )
    )

    async with httpx_lib.AsyncClient(
        transport=httpx_lib.ASGITransport(app=app), base_url='http://testserver'
    ) as httpx_client:
        transport = CompatRestTransport(
            httpx_client=httpx_client,
            agent_card=agent_card,
            url='http://testserver',
        )

        with pytest.raises(handler_error):
            await call(transport)


def _sse_transport(content: str) -> CompatRestTransport:
    """A transport whose server answers every request with this SSE body."""
    return CompatRestTransport(
        httpx_client=httpx_lib.AsyncClient(
            transport=httpx_lib.MockTransport(
                lambda request: httpx_lib.Response(
                    200,
                    headers={'content-type': 'text/event-stream'},
                    content=content.encode(),
                )
            )
        ),
        agent_card=AgentCard(),
        url='http://example.com',
    )


_TASK_EVENT = 'data: {"task": {"id": "t1", "contextId": "c1"}}\n\n'

# google.rpc.Status body, as the a2a-go v0.3 REST server sends it.
_STATUS_ERROR = {
    'error': {
        'code': 404,
        'status': 'NOT_FOUND',
        'message': 'task not found',
        'details': [
            {
                '@type': 'type.googleapis.com/google.rpc.ErrorInfo',
                'reason': 'TASK_NOT_FOUND',
                'domain': 'a2a-protocol.org',
                'metadata': {'timestamp': '2026-01-01T00:00:00Z'},
            }
        ],
    }
}


@pytest.mark.asyncio
@pytest.mark.parametrize('event_line', ['', 'event: error\n'])
@pytest.mark.parametrize('first_event', ['', _TASK_EVENT])
@pytest.mark.parametrize('method', ['send_message_streaming', 'subscribe'])
async def test_compat_rest_transport_stream_error_is_mapped(
    event_line, first_event, method
):
    request = (
        SubscribeToTaskRequest(id='t1')
        if method == 'subscribe'
        else SendMessageRequest(
            message=Message(message_id='m1', role=Role.ROLE_USER)
        )
    )
    transport = _sse_transport(
        f'{first_event}{event_line}data: {json.dumps(_STATUS_ERROR)}\n\n'
    )

    events = []
    async with transport:
        with pytest.raises(TaskNotFoundError, match='task not found') as exc:
            async for event in getattr(transport, method)(request):
                events.append(event)

    assert [event.task.id for event in events] == (
        ['t1'] if first_event else []
    )
    assert exc.value.data == {'timestamp': '2026-01-01T00:00:00Z'}


@pytest.mark.asyncio
@pytest.mark.parametrize('event_line', ['', 'event: error\n'])
async def test_compat_rest_transport_stream_error_without_known_reason(
    event_line,
):
    """a2a-java names the error class instead of a google.rpc.Status."""
    body = '{"error": "io.a2a.spec.InternalError", "message": "model is down"}'
    transport = _sse_transport(f'{event_line}data: {body}\n\n')

    async with transport:
        with pytest.raises(A2AClientError, match='model is down'):
            async for _ in transport.subscribe(SubscribeToTaskRequest(id='t1')):
                pass


@pytest.mark.asyncio
async def test_compat_rest_transport_stream_null_error_is_ignored():
    transport = _sse_transport(
        'data: {"task": {"id": "t1"}, "error": null}\n\n'
    )

    async with transport:
        events = [
            event
            async for event in transport.subscribe(
                SubscribeToTaskRequest(id='t1')
            )
        ]

    assert [event.task.id for event in events] == ['t1']


@pytest.mark.asyncio
async def test_compat_rest_transport_stream_error_event_not_json():
    transport = _sse_transport('event: error\ndata: upstream timed out\n\n')

    async with transport:
        with pytest.raises(A2AClientError, match='upstream timed out'):
            async for _ in transport.subscribe(SubscribeToTaskRequest(id='t1')):
                pass


@pytest.mark.asyncio
@patch('a2a.compat.v0_3.rest_transport.send_http_stream_request')
async def test_compat_rest_transport_send_stream_request(
    mock_send_http_stream_request, transport
):
    async def mock_generator(*args, **kwargs):
        yield b'{"task": {"id": "task-123"}}'

    mock_send_http_stream_request.return_value = mock_generator()

    events = [
        event async for event in transport._send_stream_request('POST', '/test')
    ]

    assert len(events) == 1
    expected_task = Task(id='task-123', status=TaskStatus())
    assert events[0] == StreamResponse(task=expected_task)

    mock_send_http_stream_request.assert_called_once_with(
        transport.httpx_client,
        'POST',
        'http://example.com/test',
        transport._handle_http_error,
        transport._handle_sse_error,
        json=None,
        headers={'a2a-version': '0.3'},
    )


@pytest.mark.asyncio
@patch('a2a.compat.v0_3.rest_transport.send_http_request')
async def test_compat_rest_transport_execute_request(
    mock_send_http_request, transport
):
    mock_send_http_request.return_value = {'ok': True}
    mock_request = httpx_lib.Request('POST', 'http://example.com')
    transport.httpx_client.build_request.return_value = mock_request

    res = await transport._execute_request(
        'POST', '/test', json={'some': 'data'}
    )
    assert res == {'ok': True}

    # Assert httpx client build_request was called correctly
    transport.httpx_client.build_request.assert_called_once_with(
        'POST',
        'http://example.com/test',
        json={'some': 'data'},
        params=None,
        headers={'a2a-version': '0.3'},
    )
    mock_send_http_request.assert_called_once_with(
        transport.httpx_client, mock_request, transport._handle_http_error
    )


class TestCompatRestTransportPathEncoding:
    """Ids with reserved URL characters reach their own resource.

    Runs a real request handler behind the v0.3 REST routes, so a wrong path
    reads the wrong resource.
    """

    @pytest_asyncio.fixture
    async def transport(self) -> AsyncGenerator[CompatRestTransport, None]:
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
            routes=create_rest_routes(
                request_handler=request_handler, enable_v0_3_compat=True
            )
        )
        httpx_client = httpx_lib.AsyncClient(
            transport=httpx_lib.ASGITransport(app=app)
        )
        transport = CompatRestTransport(
            httpx_client, agent_card, 'http://agent'
        )
        yield transport
        await transport.close()

    @pytest.mark.asyncio
    async def test_get_push_config_does_not_return_config_named_by_prefix(
        self, transport: CompatRestTransport
    ):
        for config_id, url in (
            ('alerts', 'https://hooks.example.com/alerts'),
            ('alerts#ops', 'https://hooks.example.com/ops'),
        ):
            await transport.create_task_push_notification_config(
                TaskPushNotificationConfig(task_id='t1', id=config_id, url=url)
            )

        config = await transport.get_task_push_notification_config(
            GetTaskPushNotificationConfigRequest(task_id='t1', id='alerts#ops')
        )

        assert config.id == 'alerts#ops'
        assert config.url == 'https://hooks.example.com/ops'

    @pytest.mark.asyncio
    async def test_get_task_does_not_return_task_named_by_id_prefix(
        self, transport: CompatRestTransport
    ):
        with pytest.raises(TaskNotFoundError):
            await transport.get_task(GetTaskRequest(id='t1?x'))

    @pytest.mark.asyncio
    async def test_delete_push_config_does_not_delete_config_named_by_prefix(
        self, transport: CompatRestTransport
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
