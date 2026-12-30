import contextlib
import json

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from a2a.client.errors import A2AClientError
from a2a.compat.v0_3.jsonrpc_transport import CompatJsonRpcTransport
from a2a.types.a2a_pb2 import (
    AgentCapabilities,
    AgentCard,
    CancelTaskRequest,
    DeleteTaskPushNotificationConfigRequest,
    GetExtendedAgentCardRequest,
    GetTaskPushNotificationConfigRequest,
    GetTaskRequest,
    ListTaskPushNotificationConfigsRequest,
    ListTaskPushNotificationConfigsResponse,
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
)
from a2a.utils._httpx_compat import httpx_lib
from a2a.utils.errors import (
    InternalError,
    InvalidParamsError,
    TaskNotFoundError,
)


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
    return CompatJsonRpcTransport(
        httpx_client=mock_httpx_client,
        agent_card=agent_card,
        url='http://example.com',
    )


@pytest.mark.asyncio
async def test_compat_jsonrpc_transport_send_message_response_msg_parsing(
    transport,
):
    async def mock_send_request(*args, **kwargs):
        return {
            'result': {
                'messageId': 'msg-123',
                'role': 'agent',
                'parts': [{'text': 'Hello'}],
            }
        }

    transport._send_request = mock_send_request

    req = SendMessageRequest(
        message=Message(message_id='msg-1', role=Role.ROLE_USER)
    )

    response = await transport.send_message(req)

    expected_response = SendMessageResponse(
        message=Message(
            message_id='msg-123',
            role=Role.ROLE_AGENT,
            parts=[{'text': 'Hello'}],
        )
    )
    assert response == expected_response


@pytest.mark.asyncio
async def test_compat_jsonrpc_transport_send_message_task(transport):
    async def mock_send_request(*args, **kwargs):
        return {
            'result': {
                'id': 'task-123',
                'contextId': 'ctx-456',
                'status': {
                    'state': 'working',
                    'message': {
                        'messageId': 'msg-123',
                        'role': 'agent',
                        'parts': [],
                    },
                },
            }
        }

    transport._send_request = mock_send_request

    req = SendMessageRequest(
        message=Message(message_id='msg-1', role=Role.ROLE_USER)
    )

    response = await transport.send_message(req)

    expected_response = SendMessageResponse(
        task=Task(
            id='task-123',
            context_id='ctx-456',
            status={
                'state': TaskState.TASK_STATE_WORKING,
                'message': {'message_id': 'msg-123', 'role': Role.ROLE_AGENT},
            },
        )
    )
    assert response == expected_response


@pytest.mark.asyncio
async def test_compat_jsonrpc_transport_get_task(transport):
    async def mock_send_request(*args, **kwargs):
        return {
            'result': {
                'id': 'task-123',
                'contextId': 'ctx-456',
                'status': {
                    'state': 'completed',
                    'message': {
                        'messageId': 'msg-789',
                        'role': 'agent',
                        'parts': [{'text': 'Done'}],
                    },
                },
            }
        }

    transport._send_request = mock_send_request

    req = GetTaskRequest(id='task-123')
    response = await transport.get_task(req)

    expected_response = Task(
        id='task-123',
        context_id='ctx-456',
        status={
            'state': TaskState.TASK_STATE_COMPLETED,
            'message': {
                'message_id': 'msg-789',
                'role': Role.ROLE_AGENT,
                'parts': [{'text': 'Done'}],
            },
        },
    )
    assert response == expected_response


@pytest.mark.asyncio
async def test_compat_jsonrpc_transport_cancel_task(transport):
    async def mock_send_request(*args, **kwargs):
        return {
            'result': {
                'id': 'task-123',
                'contextId': 'ctx-456',
                'status': {
                    'state': 'canceled',
                    'message': {
                        'messageId': 'msg-789',
                        'role': 'agent',
                        'parts': [{'text': 'Cancelled'}],
                    },
                },
            }
        }

    transport._send_request = mock_send_request

    req = CancelTaskRequest(id='task-123')
    response = await transport.cancel_task(req)

    expected_response = Task(
        id='task-123',
        context_id='ctx-456',
        status={
            'state': TaskState.TASK_STATE_CANCELED,
            'message': {
                'message_id': 'msg-789',
                'role': Role.ROLE_AGENT,
                'parts': [{'text': 'Cancelled'}],
            },
        },
    )
    assert response == expected_response


@pytest.mark.asyncio
async def test_compat_jsonrpc_transport_create_task_push_notification_config(
    transport,
):
    async def mock_send_request(*args, **kwargs):
        return {
            'result': {
                'taskId': 'task-123',
                'name': 'tasks/task-123/pushNotificationConfigs/push-123',
                'pushNotificationConfig': {
                    'url': 'http://push',
                    'id': 'push-123',
                },
            }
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
async def test_compat_jsonrpc_transport_get_task_push_notification_config(
    transport,
):
    async def mock_send_request(*args, **kwargs):
        return {
            'result': {
                'taskId': 'task-123',
                'name': 'tasks/task-123/pushNotificationConfigs/push-123',
                'pushNotificationConfig': {
                    'url': 'http://push',
                    'id': 'push-123',
                },
            }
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
async def test_compat_jsonrpc_transport_list_task_push_notification_configs(
    transport,
):
    async def mock_send_request(*args, **kwargs):
        return {
            'result': [
                {
                    'taskId': 'task-123',
                    'name': 'tasks/task-123/pushNotificationConfigs/push-123',
                    'pushNotificationConfig': {
                        'url': 'http://push',
                        'id': 'push-123',
                    },
                }
            ]
        }

    transport._send_request = mock_send_request

    req = ListTaskPushNotificationConfigsRequest(task_id='task-123')
    response = await transport.list_task_push_notification_configs(req)

    expected_response = ListTaskPushNotificationConfigsResponse(
        configs=[
            TaskPushNotificationConfig(
                id='push-123', task_id='task-123', url='http://push'
            )
        ]
    )
    assert response == expected_response


@pytest.mark.asyncio
async def test_compat_jsonrpc_transport_delete_task_push_notification_config(
    transport,
):
    async def mock_send_request(*args, **kwargs):
        return {'result': {}}

    transport._send_request = mock_send_request

    req = DeleteTaskPushNotificationConfigRequest(
        task_id='task-123', id='push-123'
    )
    assert await transport.delete_task_push_notification_config(req) is None


@pytest.mark.asyncio
async def test_compat_jsonrpc_transport_get_extended_agent_card(transport):
    async def mock_send_request(*args, **kwargs):
        return {
            'result': {
                'name': 'ExtendedAgent',
                'url': 'http://agent',
                'version': '1.0.0',
                'description': 'Description',
                'skills': [],
                'defaultInputModes': [],
                'defaultOutputModes': [],
                'capabilities': {},
                'supportsAuthenticatedExtendedCard': True,
            }
        }

    transport._send_request = mock_send_request

    req = GetExtendedAgentCardRequest()
    response = await transport.get_extended_agent_card(req)

    expected_response = AgentCard(
        name='ExtendedAgent',
        version='1.0.0',
        description='Description',
        capabilities=AgentCapabilities(extended_agent_card=True),
    )
    expected_response.supported_interfaces.add(
        url='http://agent',
        protocol_binding='JSONRPC',
        protocol_version='0.3.0',
    )
    assert response == expected_response


@pytest.mark.asyncio
async def test_compat_jsonrpc_transport_get_extended_agent_card_not_supported(
    transport,
):
    transport.agent_card.capabilities.extended_agent_card = False

    req = GetExtendedAgentCardRequest()
    response = await transport.get_extended_agent_card(req)

    assert response == transport.agent_card


@pytest.mark.asyncio
async def test_compat_jsonrpc_transport_get_extended_agent_card_method_name(
    transport,
):
    """Verify the correct v0.3 method name 'agent/getAuthenticatedExtendedCard' is used."""
    captured_request: dict | None = None

    async def mock_send_request(data, *args, **kwargs):
        nonlocal captured_request
        captured_request = data
        return {
            'result': {
                'name': 'ExtendedAgent',
                'url': 'http://agent',
                'version': '1.0.0',
                'description': 'Description',
                'skills': [],
                'defaultInputModes': [],
                'defaultOutputModes': [],
                'capabilities': {},
                'supportsAuthenticatedExtendedCard': True,
            }
        }

    transport._send_request = mock_send_request

    req = GetExtendedAgentCardRequest()
    await transport.get_extended_agent_card(req)

    assert captured_request is not None
    assert captured_request['method'] == 'agent/getAuthenticatedExtendedCard'


@pytest.mark.asyncio
async def test_compat_jsonrpc_transport_close(transport, mock_httpx_client):
    await transport.close()
    mock_httpx_client.aclose.assert_called_once()


@pytest.mark.asyncio
async def test_compat_jsonrpc_transport_send_message_streaming(transport):
    async def mock_send_stream_request(*args, **kwargs):
        task = Task(id='task-123', context_id='ctx')
        task.status.message.role = Role.ROLE_AGENT
        yield StreamResponse(task=task)
        yield StreamResponse(
            message=Message(message_id='msg-123', role=Role.ROLE_AGENT)
        )

    transport._send_stream_request = mock_send_stream_request

    req = SendMessageRequest(
        message=Message(message_id='msg-1', role=Role.ROLE_USER)
    )

    events = [event async for event in transport.send_message_streaming(req)]

    assert len(events) == 2
    expected_task = Task(id='task-123', context_id='ctx')
    expected_task.status.message.role = Role.ROLE_AGENT
    assert events[0] == StreamResponse(task=expected_task)
    assert events[1] == StreamResponse(
        message=Message(message_id='msg-123', role=Role.ROLE_AGENT)
    )


@pytest.mark.asyncio
async def test_compat_jsonrpc_transport_subscribe(transport):
    async def mock_send_stream_request(*args, **kwargs):
        task = Task(id='task-123', context_id='ctx')
        task.status.message.role = Role.ROLE_AGENT
        yield StreamResponse(task=task)

    transport._send_stream_request = mock_send_stream_request

    req = SubscribeToTaskRequest(id='task-123')
    events = [event async for event in transport.subscribe(req)]

    assert len(events) == 1
    expected_task = Task(id='task-123', context_id='ctx')
    expected_task.status.message.role = Role.ROLE_AGENT
    assert events[0] == StreamResponse(task=expected_task)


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
    'kind': 'task',
    'id': 'task-123',
    'contextId': 'ctx-456',
    'status': {'state': 'working'},
    'history': [
        {'messageId': f'm{i}', 'role': 'user', 'parts': []} for i in range(3)
    ],
}


@pytest.mark.asyncio
@pytest.mark.parametrize(('history_length', 'expected_ids'), _HISTORY_CASES)
async def test_compat_jsonrpc_transport_get_task_history_length(
    transport, history_length, expected_ids
):
    async def mock_send_request(rpc_request, context=None):
        assert rpc_request['params'].get('historyLength') == history_length
        return {'result': _V03_TASK_WITH_HISTORY}

    transport._send_request = mock_send_request

    req = GetTaskRequest(id='task-123', history_length=history_length)
    response = await transport.get_task(req)

    assert [m.message_id for m in response.history] == expected_ids


@pytest.mark.asyncio
@pytest.mark.parametrize(('history_length', 'expected_ids'), _HISTORY_CASES)
async def test_compat_jsonrpc_transport_send_message_history_length(
    transport, history_length, expected_ids
):
    async def mock_send_request(*args, **kwargs):
        return {'result': _V03_TASK_WITH_HISTORY}

    transport._send_request = mock_send_request

    req = SendMessageRequest(
        message=Message(message_id='msg-1', role=Role.ROLE_USER),
        configuration=SendMessageConfiguration(history_length=history_length),
    )
    response = await transport.send_message(req)

    assert [m.message_id for m in response.task.history] == expected_ids


@pytest.mark.asyncio
@pytest.mark.parametrize(('history_length', 'expected_ids'), _HISTORY_CASES)
async def test_compat_jsonrpc_transport_send_message_streaming_history_length(
    transport, history_length, expected_ids
):
    reply = StreamResponse(
        message=Message(message_id='reply', role=Role.ROLE_AGENT)
    )

    async def mock_send_stream_request(*args, **kwargs):
        task = Task(id='task-123', context_id='ctx')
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


def test_compat_jsonrpc_transport_handle_http_error(transport):
    mock_response = MagicMock(spec=httpx_lib.Response)
    mock_response.status_code = 400

    mock_request = MagicMock(spec=httpx_lib.Request)
    mock_request.url = 'http://example.com'

    error = httpx_lib.HTTPStatusError(
        'Error', request=mock_request, response=mock_response
    )

    with pytest.raises(A2AClientError) as exc_info:
        transport._handle_http_error(error)

    assert str(exc_info.value) == 'HTTP Error: 400'


def test_compat_jsonrpc_transport_handle_http_error_deeply_nested_body(
    transport,
):
    # No fixed depth reaches the recursion limit on every Python version.
    mock_response = MagicMock(spec=httpx_lib.Response)
    mock_response.status_code = 500
    mock_response.json.side_effect = RecursionError('maximum recursion depth')

    mock_request = MagicMock(spec=httpx_lib.Request)
    mock_request.url = 'http://example.com'

    error = httpx_lib.HTTPStatusError(
        'Error', request=mock_request, response=mock_response
    )

    with pytest.raises(A2AClientError, match='HTTP Error: 500'):
        transport._handle_http_error(error)


def test_compat_jsonrpc_transport_create_jsonrpc_error(transport):
    error_dict = {'code': -32602, 'message': 'Invalid parameters'}

    error = transport._create_jsonrpc_error(error_dict)
    assert isinstance(error, InvalidParamsError)
    assert str(error) == 'Invalid parameters'


@pytest.mark.asyncio
@pytest.mark.parametrize('streaming', [False, True])
async def test_compat_jsonrpc_transport_error_keeps_data(streaming):
    """The caller gets the `data` object that the server sent with the error."""
    data = {'errors': [{'field': 'message.message_id', 'message': 'required'}]}
    body = {
        'jsonrpc': '2.0',
        'id': '1',
        'error': {'code': -32602, 'message': 'Invalid', 'data': data},
    }
    transport = CompatJsonRpcTransport(
        httpx_client=httpx_lib.AsyncClient(
            transport=httpx_lib.MockTransport(
                lambda request: httpx_lib.Response(200, json=body)
            )
        ),
        agent_card=AgentCard(),
        url='http://example.com',
    )
    request = SendMessageRequest(message=Message(role=Role.ROLE_USER))

    async with transport:
        with pytest.raises(InvalidParamsError, match='Invalid') as exc_info:
            if streaming:
                async for _ in transport.send_message_streaming(request):
                    pass
            else:
                await transport.send_message(request)

    assert exc_info.value.data == data


@pytest.mark.parametrize('data', [None, 'details', ['details'], 1])
def test_compat_jsonrpc_transport_create_jsonrpc_error_non_object_data(
    transport, data
):
    """`A2AError.data` is a dict or None, so other JSON values are left out."""
    error = transport._create_jsonrpc_error(
        {'code': -32602, 'message': 'Invalid parameters', 'data': data}
    )
    assert isinstance(error, InvalidParamsError)
    assert error.data is None


def test_compat_jsonrpc_transport_create_jsonrpc_error_unknown(transport):
    error_dict = {'code': -12345, 'message': 'Unknown Error'}

    error = transport._create_jsonrpc_error(error_dict)
    assert isinstance(error, A2AClientError)
    assert str(error) == 'Unknown Error'


@pytest.mark.asyncio
async def test_compat_jsonrpc_transport_list_tasks(transport):
    with pytest.raises(NotImplementedError):
        await transport.list_tasks(ListTasksRequest())


@pytest.mark.asyncio
async def test_compat_jsonrpc_transport_send_message_empty(transport):
    async def mock_send_request(*args, **kwargs):
        return {'result': {}}

    transport._send_request = mock_send_request

    req = SendMessageRequest(
        message=Message(message_id='msg-1', role=Role.ROLE_USER)
    )

    response = await transport.send_message(req)
    assert response == SendMessageResponse()


@pytest.mark.asyncio
@patch('a2a.compat.v0_3.jsonrpc_transport.send_http_stream_request')
async def test_compat_jsonrpc_transport_send_stream_request(
    mock_send_http_stream_request, transport
):
    async def mock_generator(*args, **kwargs):
        yield b'{"result": {"id": "task-123", "contextId": "ctx-456", "kind": "task", "status": {"state": "working", "message": {"messageId": "msg-1", "role": "agent", "parts": []}}}}'

    mock_send_http_stream_request.return_value = mock_generator()

    events = [
        event
        async for event in transport._send_stream_request({'some': 'data'})
    ]

    assert len(events) == 1
    expected_task = Task(id='task-123', context_id='ctx-456')
    expected_task.status.state = TaskState.TASK_STATE_WORKING
    expected_task.status.message.message_id = 'msg-1'
    expected_task.status.message.role = Role.ROLE_AGENT
    assert events[0] == StreamResponse(task=expected_task)

    mock_send_http_stream_request.assert_called_once_with(
        transport.httpx_client,
        'POST',
        'http://example.com',
        transport._handle_http_error,
        transport._handle_sse_error,
        json={'some': 'data'},
        headers={'a2a-version': '0.3'},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'error',
    [
        None,
        json.JSONDecodeError('Expecting value', '', 0),
        RecursionError('maximum recursion depth'),
    ],
    ids=['real_input', 'not_json', 'deeply_nested'],
)
async def test_compat_jsonrpc_transport_unparsable_stream_event(
    transport, error
):
    async def events(*args, **kwargs):
        yield '{not json'

    with (
        patch(
            'a2a.compat.v0_3.jsonrpc_transport.send_http_stream_request', events
        ),
        patch('a2a.compat.v0_3.jsonrpc_transport.json.loads', side_effect=error)
        if error
        else contextlib.nullcontext(),
        pytest.raises(
            A2AClientError, match='Invalid JSON-RPC response in SSE stream'
        ) as exc_info,
    ):
        async for _ in transport._send_stream_request({}):
            pass

    assert isinstance(
        exc_info.value.__cause__, type(error) if error else json.JSONDecodeError
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('sse_data', 'match'),
    [
        ('[1]', 'expected an object, got list'),
        ('5', 'expected an object, got int'),
        ('{"error": "boom"}', 'error is not an object'),
    ],
    ids=['list', 'int', 'error_not_object'],
)
async def test_compat_jsonrpc_transport_non_object_stream_event(
    transport, sse_data, match
):
    async def events(*args, **kwargs):
        yield sse_data

    with (
        patch(
            'a2a.compat.v0_3.jsonrpc_transport.send_http_stream_request', events
        ),
        pytest.raises(A2AClientError, match=match),
    ):
        async for _ in transport._send_stream_request({}):
            pass


_STREAM_TASK = {
    'id': 'task-123',
    'contextId': 'ctx-456',
    'kind': 'task',
    'status': {'state': 'working'},
}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('sse_data', 'match'),
    [
        # An empty error object raises, as the stream did before.
        ({'error': {}}, 'Unknown Error'),
        # A null error with no result is not a valid response.
        ({'error': None}, "'result' is missing or null"),
        # Any other non-null error that is not an object raises.
        ({'error': False}, 'error is not an object: False'),
        ({'error': []}, r'error is not an object: \[\]'),
    ],
    ids=['empty_object', 'null_without_result', 'false', 'empty_list'],
)
async def test_compat_jsonrpc_transport_stream_event_error_member_raises(
    transport, sse_data, match
):
    async def events(*args, **kwargs):
        yield json.dumps(sse_data)

    with (
        patch(
            'a2a.compat.v0_3.jsonrpc_transport.send_http_stream_request', events
        ),
        pytest.raises(A2AClientError, match=match),
    ):
        async for _ in transport._send_stream_request({}):
            pass


@pytest.mark.asyncio
async def test_compat_jsonrpc_transport_stream_event_null_error_with_result(
    transport,
):
    """A null error alongside a real result is no error."""

    async def events(*args, **kwargs):
        yield json.dumps({'error': None, 'result': _STREAM_TASK})

    with patch(
        'a2a.compat.v0_3.jsonrpc_transport.send_http_stream_request', events
    ):
        events_out = [
            event async for event in transport._send_stream_request({})
        ]

    assert [event.task.id for event in events_out] == ['task-123']


@pytest.mark.asyncio
async def test_compat_jsonrpc_transport_stream_error_event_raises_mapped_error(
    agent_card,
):
    body = '{"jsonrpc": "2.0", "id": 1, "error": {"code": -32001, "message": "nf"}}'
    sse_text = f'event: error\ndata: {body}\n\n'
    client = httpx_lib.AsyncClient(
        transport=httpx_lib.MockTransport(
            lambda _request: httpx_lib.Response(
                200,
                headers={'content-type': 'text/event-stream'},
                content=sse_text.encode(),
            )
        )
    )
    transport = CompatJsonRpcTransport(
        httpx_client=client, agent_card=agent_card, url='http://example.com'
    )

    with pytest.raises(TaskNotFoundError, match='nf'):
        async for _ in transport._send_stream_request({}):
            pass


@pytest.mark.asyncio
@patch('a2a.compat.v0_3.jsonrpc_transport.send_http_stream_request')
async def test_compat_jsonrpc_transport_send_stream_request_without_kind(
    mock_send_http_stream_request, transport
):
    """Events from a server that omits `kind` are still recognized."""

    async def mock_generator(*args, **kwargs):
        yield b'{"result": {"id": "task-123", "contextId": "ctx-456", "status": {"state": "working"}}}'
        yield b'{"result": {"taskId": "task-123", "contextId": "ctx-456", "artifact": {"artifactId": "art-1", "parts": [{"text": "Hello"}]}}}'
        yield b'{"result": {"taskId": "task-123", "contextId": "ctx-456", "status": {"state": "completed"}, "final": true}}'
        yield b'{"result": {"messageId": "msg-1", "role": "agent", "parts": [{"text": "Bye"}]}}'

    mock_send_http_stream_request.return_value = mock_generator()

    events = [
        event
        async for event in transport._send_stream_request({'some': 'data'})
    ]

    assert [event.WhichOneof('payload') for event in events] == [
        'task',
        'artifact_update',
        'status_update',
        'message',
    ]
    artifact_update = events[1].artifact_update
    assert artifact_update.task_id == 'task-123'
    assert artifact_update.artifact.artifact_id == 'art-1'
    assert artifact_update.artifact.parts[0].text == 'Hello'
    assert (
        events[2].status_update.status.state == TaskState.TASK_STATE_COMPLETED
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('sse_data', 'expected_error'),
    [
        pytest.param('not json', A2AClientError, id='not-json'),
        pytest.param('["not", "an", "object"]', A2AClientError, id='list'),
        pytest.param('{"error": "boom"}', A2AClientError, id='error-string'),
        pytest.param(
            '{"error": {"code": -32001, "message": "x"}}',
            TaskNotFoundError,
            id='error-object',
        ),
    ],
)
@patch('a2a.compat.v0_3.jsonrpc_transport.send_http_stream_request')
async def test_compat_jsonrpc_transport_send_stream_request_malformed_event(
    mock_send_http_stream_request, transport, sse_data, expected_error
):
    """Malformed stream events raise A2A errors, not JSONDecodeError etc."""

    async def mock_generator(*args, **kwargs):
        yield sse_data

    mock_send_http_stream_request.return_value = mock_generator()

    with pytest.raises(expected_error):
        async for _ in transport._send_stream_request({'some': 'data'}):
            pass


@pytest.mark.asyncio
@patch('a2a.compat.v0_3.jsonrpc_transport.send_http_stream_request')
async def test_compat_jsonrpc_transport_send_stream_request_null_error(
    mock_send_http_stream_request, transport
):
    """A success event that carries `"error": null` is still yielded."""

    async def mock_generator(*args, **kwargs):
        yield '{"jsonrpc": "2.0", "id": "1", "error": null, "result": {"id": "task-123", "contextId": "ctx-456", "kind": "task", "status": {"state": "working"}}}'

    mock_send_http_stream_request.return_value = mock_generator()

    events = [
        event
        async for event in transport._send_stream_request({'some': 'data'})
    ]

    assert len(events) == 1
    assert events[0].task.id == 'task-123'
    assert events[0].task.status.state == TaskState.TASK_STATE_WORKING


@pytest.mark.asyncio
@patch('a2a.compat.v0_3.jsonrpc_transport.send_http_request')
async def test_compat_jsonrpc_transport_send_request(
    mock_send_http_request, transport
):
    mock_send_http_request.return_value = {'result': {'ok': True}}
    mock_request = httpx_lib.Request('POST', 'http://example.com')
    transport.httpx_client.build_request.return_value = mock_request

    res = await transport._send_request({'some': 'data'})
    assert res == {'result': {'ok': True}}

    transport.httpx_client.build_request.assert_called_once_with(
        'POST',
        'http://example.com',
        json={'some': 'data'},
        headers={'a2a-version': '0.3'},
    )
    mock_send_http_request.assert_called_once_with(
        transport.httpx_client, mock_request, transport._handle_http_error
    )


@pytest.mark.asyncio
@patch('a2a.compat.v0_3.jsonrpc_transport.send_http_request')
async def test_compat_jsonrpc_transport_mirrors_extension_header(
    mock_send_http_request, transport
):
    """Compat client must also emit the legacy X-A2A-Extensions header so
    that v0.3 servers (which only know that name) understand the request."""
    from a2a.client.client import ClientCallContext

    mock_send_http_request.return_value = {'result': {'ok': True}}
    transport.httpx_client.build_request.return_value = httpx_lib.Request(
        'POST', 'http://example.com'
    )

    context = ClientCallContext(
        service_parameters={'A2A-Extensions': 'foo,bar'}
    )

    await transport._send_request({'some': 'data'}, context=context)

    _, kwargs = transport.httpx_client.build_request.call_args
    headers = kwargs['headers']
    assert headers['A2A-Extensions'] == 'foo,bar'
    assert headers['X-A2A-Extensions'] == 'foo,bar'


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('response_data', 'expected_error'),
    [
        (
            {
                'jsonrpc': '2.0',
                'id': '1',
                'error': {'code': -32001, 'message': 'No task', 'reason': 'x'},
            },
            TaskNotFoundError,
        ),
        (
            {'jsonrpc': '2.0', 'id': '1', 'error': {'code': -32001}},
            TaskNotFoundError,
        ),
        ({'jsonrpc': '2.0', 'id': '1', 'error': 'boom'}, A2AClientError),
        ({'jsonrpc': '2.0', 'id': '1'}, A2AClientError),
        ({'jsonrpc': '2.0', 'id': '1', 'result': None}, A2AClientError),
        (['not', 'a', 'response'], A2AClientError),
    ],
)
@patch('a2a.compat.v0_3.jsonrpc_transport.send_http_request')
async def test_compat_jsonrpc_transport_malformed_response(
    mock_send_http_request, transport, response_data, expected_error
):
    """Bodies the json-rpc package rejects raise A2A errors, not TypeError."""
    mock_send_http_request.return_value = response_data

    with pytest.raises(expected_error):
        await transport.get_task(GetTaskRequest(id='task-123'))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'call',
    [
        lambda t: t.send_message(
            SendMessageRequest(
                message=Message(message_id='msg-1', role=Role.ROLE_USER)
            )
        ),
        lambda t: t.cancel_task(CancelTaskRequest(id='task-123')),
        lambda t: t.create_task_push_notification_config(
            TaskPushNotificationConfig(task_id='task-123', id='push-123')
        ),
        lambda t: t.get_task_push_notification_config(
            GetTaskPushNotificationConfigRequest(
                task_id='task-123', id='push-123'
            )
        ),
        lambda t: t.list_task_push_notification_configs(
            ListTaskPushNotificationConfigsRequest(task_id='task-123')
        ),
        lambda t: t.get_extended_agent_card(GetExtendedAgentCardRequest()),
    ],
    ids=[
        'send_message',
        'cancel_task',
        'create_push_config',
        'get_push_config',
        'list_push_configs',
        'get_extended_agent_card',
    ],
)
@patch('a2a.compat.v0_3.jsonrpc_transport.send_http_request')
async def test_compat_jsonrpc_transport_null_result(
    mock_send_http_request, transport, call
):
    """A null result is only valid for delete, so other methods reject it."""
    mock_send_http_request.return_value = {
        'jsonrpc': '2.0',
        'id': '1',
        'result': None,
    }

    with pytest.raises(A2AClientError, match="'result' is missing or null"):
        await call(transport)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'response_data',
    [
        {'jsonrpc': '2.0', 'id': '1', 'result': None},
        {'jsonrpc': '2.0', 'id': '1'},
    ],
    ids=['null_result', 'no_result'],
)
@patch('a2a.compat.v0_3.jsonrpc_transport.send_http_request')
async def test_compat_jsonrpc_transport_delete_push_config_null_result(
    mock_send_http_request, transport, response_data
):
    mock_send_http_request.return_value = response_data

    req = DeleteTaskPushNotificationConfigRequest(
        task_id='task-123', id='push-123'
    )
    assert await transport.delete_task_push_notification_config(req) is None


class TestJsonRpcErrorWithNonSuccessStatus:
    """A v0.3 JSON-RPC error body maps to its A2A error whatever the status.

    a2a-js sends internal errors with HTTP 500, and some servers send a
    not-found error with 404. Bodies that are not JSON-RPC errors keep the
    generic HTTP error. The 1.0 transport does the same since #1476.
    """

    @staticmethod
    def _transport(
        status_code: int, **response_kwargs
    ) -> CompatJsonRpcTransport:
        mock_transport = httpx_lib.MockTransport(
            lambda request: httpx_lib.Response(status_code, **response_kwargs)
        )
        return CompatJsonRpcTransport(
            httpx_client=httpx_lib.AsyncClient(transport=mock_transport),
            agent_card=AgentCard(),
            url='http://example.com',
        )

    @staticmethod
    def _error_body(code: int) -> dict[str, object]:
        return {
            'jsonrpc': '2.0',
            'id': '1',
            'error': {'code': code, 'message': 'server says why'},
        }

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ('status_code', 'code', 'expected_error'),
        [
            pytest.param(404, -32001, TaskNotFoundError, id='404-not-found'),
            pytest.param(500, -32603, InternalError, id='500-internal'),
        ],
    )
    async def test_unary_maps_error_body(
        self, status_code, code, expected_error
    ):
        transport = self._transport(status_code, json=self._error_body(code))

        async with transport:
            with pytest.raises(expected_error, match='server says why'):
                await transport.get_task(GetTaskRequest(id='task-123'))

    @pytest.mark.asyncio
    async def test_streaming_maps_error_body(self):
        transport = self._transport(500, json=self._error_body(-32603))

        async with transport:
            with pytest.raises(InternalError, match='server says why'):
                async for _ in transport.send_message_streaming(
                    SendMessageRequest(
                        message=Message(message_id='msg-1', role=Role.ROLE_USER)
                    )
                ):
                    pass

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        'response_kwargs',
        [
            pytest.param({'text': '<html>Bad Gateway</html>'}, id='html'),
            pytest.param({'json': {'error': 'gateway'}}, id='not-jsonrpc'),
            pytest.param(
                {'json': {'error': {'code': -32001, 'message': 'x'}}},
                id='no-jsonrpc-version',
            ),
            pytest.param(
                {
                    'json': {
                        'jsonrpc': '2.0',
                        'error': {'code': -1, 'message': 'x'},
                    }
                },
                id='unknown-code',
            ),
        ],
    )
    async def test_other_bodies_keep_the_http_error(self, response_kwargs):
        transport = self._transport(502, **response_kwargs)

        async with transport:
            with pytest.raises(A2AClientError, match='HTTP Error: 502'):
                await transport.get_task(GetTaskRequest(id='task-123'))

    @pytest.mark.asyncio
    async def test_streaming_other_body_keeps_the_http_error(self):
        transport = self._transport(502, text='<html>Bad Gateway</html>')

        async with transport:
            with pytest.raises(A2AClientError, match='HTTP Error: 502'):
                async for _ in transport.send_message_streaming(
                    SendMessageRequest(
                        message=Message(message_id='msg-1', role=Role.ROLE_USER)
                    )
                ):
                    pass
