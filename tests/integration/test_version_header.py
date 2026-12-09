import pytest

from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events import EventQueue
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import create_agent_card_routes, create_jsonrpc_routes
from a2a.server.routes.rest_routes import create_rest_routes
from a2a.server.tasks.inmemory_push_notification_config_store import (
    InMemoryPushNotificationConfigStore,
)
from a2a.server.tasks.inmemory_task_store import InMemoryTaskStore
from a2a.types.a2a_pb2 import (
    AgentCapabilities,
    AgentCard,
    AgentInterface,
    AgentSkill,
    Task,
)
from a2a.utils.constants import VERSION_HEADER
from fastapi import FastAPI
from starlette.testclient import TestClient


pytestmark = pytest.mark.httpx2


class DummyAgentExecutor(AgentExecutor):
    async def execute(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        pass

    async def cancel(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        pass


@pytest.fixture
def test_app():
    agent_card = AgentCard(
        name='Test Agent',
        description='Version header test agent.',
        version='1.0.0',
        supported_interfaces=[
            AgentInterface(
                url='http://localhost/jsonrpc',
                protocol_binding='JSONRPC',
                protocol_version='1.0',
            )
        ],
        capabilities=AgentCapabilities(streaming=True),
        default_input_modes=['text/plain'],
        default_output_modes=['text/plain'],
        skills=[
            AgentSkill(
                id='v', name='V', description='Version skill.', tags=['v']
            )
        ],
    )
    handler = DefaultRequestHandler(
        agent_executor=DummyAgentExecutor(),
        task_store=InMemoryTaskStore(),
        agent_card=agent_card,
        push_config_store=InMemoryPushNotificationConfigStore(),
    )

    async def mock_on_message_send(request, context, *args, **kwargs):
        app.state.protocol_versions.append(context.protocol_version)
        task = Task(id='task-123')
        task.status.message.message_id = 'msg-123'
        return task

    async def mock_on_message_send_stream(request, context, *args, **kwargs):
        app.state.protocol_versions.append(context.protocol_version)
        task = Task(id='task-123')
        task.status.message.message_id = 'msg-123'
        yield task

    handler.on_message_send = mock_on_message_send
    handler.on_message_send_stream = mock_on_message_send_stream

    app = FastAPI()
    app.state.protocol_versions = []
    agent_card_routes = create_agent_card_routes(
        agent_card=agent_card, card_url='/'
    )
    jsonrpc_routes = create_jsonrpc_routes(
        request_handler=handler, rpc_url='/jsonrpc', enable_v0_3_compat=True
    )
    app.routes.extend(agent_card_routes)
    app.routes.extend(jsonrpc_routes)

    rest_routes = create_rest_routes(
        request_handler=handler, path_prefix='/rest', enable_v0_3_compat=True
    )
    app.routes.extend(rest_routes)
    return app


@pytest.fixture
def client(test_app):
    return TestClient(test_app, raise_server_exceptions=False)


@pytest.mark.parametrize('transport', ['rest', 'jsonrpc'])
@pytest.mark.parametrize('endpoint_ver', ['0.3', '1.0'])
@pytest.mark.parametrize('is_streaming', [False, True])
@pytest.mark.parametrize(
    'header_val, allowed_endpoints',
    [
        # Missing/blank header defaults to 1.0 on 1.x endpoints and 0.3 on v0.3 compat endpoints.
        (None, {'0.3', '1.0'}),
        ('', {'0.3', '1.0'}),
        ('   ', {'0.3', '1.0'}),
        ('0.3', {'0.3'}),
        ('1.0', {'1.0'}),
        ('1.1', {'1.0'}),
        ('1.0.5', {'1.0'}),
        ('1.2', set()),
        ('2', set()),
        ('INVALID', set()),
    ],
)
def test_version_header_integration(  # noqa: PLR0913
    client,
    test_app,
    transport,
    endpoint_ver,
    is_streaming,
    header_val,
    allowed_endpoints,
):
    headers = {}
    if header_val is not None:
        headers[VERSION_HEADER] = header_val

    expect_success = endpoint_ver in allowed_endpoints

    if transport == 'rest':
        if endpoint_ver == '0.3':
            url = (
                '/rest/v1/message:stream'
                if is_streaming
                else '/rest/v1/message:send'
            )
        else:
            url = (
                '/rest/message:stream' if is_streaming else '/rest/message:send'
            )

        payload = {
            'message': {
                'messageId': 'msg1',
                'role': 'ROLE_USER' if endpoint_ver == '1.0' else 'user',
                'parts': [{'text': 'hello'}] if endpoint_ver == '1.0' else None,
                'content': [{'text': 'hello'}]
                if endpoint_ver == '0.3'
                else None,
            }
        }
        if endpoint_ver == '0.3':
            del payload['message']['parts']
        else:
            del payload['message']['content']

        if is_streaming:
            headers['Accept'] = 'text/event-stream'
            with client.stream(
                'POST', url, json=payload, headers=headers
            ) as response:
                response.read()

                if expect_success:
                    assert response.status_code == 200, response.text
                else:
                    assert response.status_code == 400, response.text
        else:
            response = client.post(url, json=payload, headers=headers)
            if expect_success:
                assert response.status_code == 200, response.text
            else:
                assert response.status_code == 400, response.text

    else:
        url = '/jsonrpc'
        if endpoint_ver == '0.3':
            payload = {
                'jsonrpc': '2.0',
                'id': '1',
                'method': 'message/stream' if is_streaming else 'message/send',
                'params': {
                    'message': {
                        'messageId': 'msg1',
                        'role': 'user',
                        'parts': [{'text': 'hello'}],
                    }
                },
            }
        else:
            payload = {
                'jsonrpc': '2.0',
                'id': '1',
                'method': 'SendStreamingMessage'
                if is_streaming
                else 'SendMessage',
                'params': {
                    'message': {
                        'messageId': 'msg1',
                        'role': 'ROLE_USER',
                        'parts': [{'text': 'hello'}],
                    }
                },
            }

        if is_streaming:
            headers['Accept'] = 'text/event-stream'
            with client.stream(
                'POST', url, json=payload, headers=headers
            ) as response:
                response.read()

                if expect_success:
                    assert response.status_code == 200, response.text
                    assert (
                        'result' in response.text or 'task' in response.text
                    ), response.text
                else:
                    assert response.status_code == 200
                    assert 'error' in response.text.lower(), response.text
        else:
            response = client.post(url, json=payload, headers=headers)
            assert response.status_code == 200, response.text
            resp_data = response.json()
            if expect_success:
                assert 'result' in resp_data, resp_data
            else:
                assert 'error' in resp_data, resp_data
                expected_code = -32603 if endpoint_ver == '0.3' else -32009
                assert resp_data['error']['code'] == expected_code

    # The server records `Major.Minor`; missing/blank defaults to 1.0 on 1.x
    # and 0.3 on v0.3 compat endpoints.
    stripped_header = header_val.strip() if header_val is not None else ''
    expected_version = (
        '.'.join(stripped_header.split('.')[:2])
        if stripped_header
        else endpoint_ver
    )
    assert test_app.state.protocol_versions == (
        [expected_version] if expect_success else []
    )


_V03_PARAMS = {
    'message': {'messageId': 'm', 'role': 'user', 'parts': [{'text': 'hi'}]}
}


@pytest.mark.parametrize(
    ('url', 'payload', 'expected_code'),
    [
        ('/rest/message:send', {}, 400),
        ('/rest/message:stream', {}, 400),
        ('/rest/v1/message:send', {}, 400),
        ('/rest/v1/message:stream', {}, 400),
        (
            '/jsonrpc',
            {'jsonrpc': '2.0', 'id': '1', 'method': 'SendMessage'},
            -32600,
        ),
        (
            '/jsonrpc',
            {'jsonrpc': '2.0', 'id': '1', 'method': 'SendStreamingMessage'},
            -32600,
        ),
        (
            '/jsonrpc',
            {
                'jsonrpc': '2.0',
                'id': '1',
                'method': 'message/send',
                'params': _V03_PARAMS,
            },
            -32600,
        ),
        (
            '/jsonrpc',
            {
                'jsonrpc': '2.0',
                'id': '1',
                'method': 'message/stream',
                'params': _V03_PARAMS,
            },
            -32600,
        ),
    ],
)
def test_duplicate_version_header_is_rejected(
    client, test_app, url, payload, expected_code
):
    """A repeated A2A-Version header is rejected even when the values match."""
    headers = [(VERSION_HEADER, '1.0'), (VERSION_HEADER, '1.0')]

    response = client.post(url, json=payload, headers=headers)

    if url.startswith('/rest'):
        assert response.status_code == expected_code, response.text
    else:
        assert response.json()['error']['code'] == expected_code, response.text
    assert 'A2A-Version values specified' in response.text
    assert test_app.state.protocol_versions == []
