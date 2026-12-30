import asyncio
import json

from collections.abc import AsyncGenerator, AsyncIterator
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from a2a.server.context import ServerCallContext
from a2a.server.request_handlers.request_handler import RequestHandler
from a2a.server.routes import rest_dispatcher
from a2a.server.routes.rest_dispatcher import (
    RestDispatcher,
)
from a2a.server.routes.rest_routes import create_rest_routes
from a2a.types.a2a_pb2 import (
    AgentCapabilities,
    AgentCard,
    Artifact,
    CancelTaskRequest,
    ListTaskPushNotificationConfigsResponse,
    ListTasksResponse,
    Message,
    Task,
    TaskPushNotificationConfig,
    TaskState,
)
from a2a.utils._httpx_compat import httpx_lib
from a2a.utils.errors import (
    UnsupportedOperationError,
)
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import Message as ASGIMessage, Scope


@pytest.fixture
def agent_card():
    card = MagicMock(spec=AgentCard)
    card.capabilities = AgentCapabilities(
        streaming=True,
        push_notifications=True,
        extended_agent_card=True,
    )
    return card


@pytest.fixture
def mock_handler(agent_card):
    handler = AsyncMock(spec=RequestHandler)
    # Default success cases
    handler._agent_card = agent_card
    handler.on_message_send.return_value = Message(message_id='test_msg')
    handler.on_cancel_task.return_value = Task(id='test_task')
    handler.on_get_task.return_value = Task(id='test_task')
    handler.on_get_extended_agent_card.return_value = agent_card()
    handler.on_list_tasks.return_value = ListTasksResponse()
    handler.on_get_task_push_notification_config.return_value = (
        TaskPushNotificationConfig(url='http://test')
    )
    handler.on_create_task_push_notification_config.return_value = (
        TaskPushNotificationConfig(url='http://test')
    )
    handler.on_list_task_push_notification_configs.return_value = (
        ListTaskPushNotificationConfigsResponse()
    )

    # Streaming mocks
    async def mock_stream(*args, **kwargs) -> AsyncIterator[Task]:
        yield Task(id='chunk1')
        yield Task(id='chunk2')

    handler.on_message_send_stream.side_effect = mock_stream
    handler.on_subscribe_to_task.side_effect = mock_stream
    return handler


@pytest.fixture
def rest_dispatcher_instance(mock_handler):
    return RestDispatcher(request_handler=mock_handler)


from starlette.datastructures import Headers, QueryParams


pytestmark = pytest.mark.httpx2


def make_mock_request(
    method: str = 'GET',
    path_params: dict | None = None,
    query_params: dict | None = None,
    headers: dict | None = None,
    body: bytes = b'{}',
) -> Request:
    mock_req = MagicMock(spec=Request)
    mock_req.method = method
    mock_req.path_params = path_params or {}
    mock_req.query_params = query_params or {}

    # Default valid headers for A2A
    default_headers = {'a2a-version': '1.0'}
    if headers:
        default_headers.update(headers)

    mock_req.headers = Headers(default_headers)
    mock_req.body = AsyncMock(return_value=body)

    # Needs to be able to build ServerCallContext, so provide .user and .auth etc. if needed
    mock_req.user = MagicMock(is_authenticated=False)
    mock_req.auth = None
    mock_req.scope = {}
    return mock_req


class TestRestDispatcherInitialization:
    @pytest.fixture(scope='class')
    def mark_pkg_starlette_not_installed(self):
        pkg_starlette_installed_flag = (
            rest_dispatcher._package_starlette_installed
        )
        rest_dispatcher._package_starlette_installed = False
        yield
        rest_dispatcher._package_starlette_installed = (
            pkg_starlette_installed_flag
        )

    def test_missing_starlette_raises_importerror(
        self, mark_pkg_starlette_not_installed, mock_handler
    ):
        with pytest.raises(
            ImportError,
            match='Packages `starlette` and `sse-starlette` are required',
        ):
            RestDispatcher(request_handler=mock_handler)


@pytest.mark.asyncio
class TestRestDispatcherContextManagement:
    async def test_build_call_context(self, rest_dispatcher_instance):
        req = make_mock_request(path_params={'tenant': 'my-tenant'})
        context = rest_dispatcher_instance._build_call_context(req)

        assert isinstance(context, ServerCallContext)
        assert context.tenant == 'my-tenant'
        assert context.state['headers']['a2a-version'] == '1.0'


@pytest.mark.asyncio
class TestRestDispatcherEndpoints:
    async def test_on_message_send_throws_error_for_unsupported_version(
        self, rest_dispatcher_instance, mock_handler
    ):
        # 0.3 is currently not supported for direct message sending on RestDispatcher
        req = make_mock_request(method='POST', headers={'a2a-version': '0.3.0'})
        response = await rest_dispatcher_instance.on_message_send(req)

        # VersionNotSupportedError maps to 400 Bad Request
        assert response.status_code == 400

    async def test_on_message_send_returns_message(
        self, rest_dispatcher_instance, mock_handler
    ):
        req = make_mock_request(method='POST')
        response = await rest_dispatcher_instance.on_message_send(req)

        assert isinstance(response, JSONResponse)
        assert response.status_code == 200
        data = json.loads(response.body)
        assert 'message' in data

    async def test_on_message_send_returns_task(
        self, rest_dispatcher_instance, mock_handler
    ):
        mock_handler.on_message_send.return_value = Task(id='new_task')
        req = make_mock_request(method='POST')

        response = await rest_dispatcher_instance.on_message_send(req)
        assert response.status_code == 200
        data = json.loads(response.body)
        assert 'task' in data
        assert data['task']['id'] == 'new_task'

    async def test_on_cancel_task_success(
        self, rest_dispatcher_instance, mock_handler
    ):
        req = make_mock_request(method='POST', path_params={'id': 'test_task'})
        response = await rest_dispatcher_instance.on_cancel_task(req)

        assert response.status_code == 200
        data = json.loads(response.body)
        assert data['id'] == 'test_task'

    async def test_on_cancel_task_not_found(
        self, rest_dispatcher_instance, mock_handler
    ):
        mock_handler.on_cancel_task.return_value = None
        req = make_mock_request(method='POST', path_params={'id': 'test_task'})

        response = await rest_dispatcher_instance.on_cancel_task(req)
        assert response.status_code == 404  # TaskNotFoundError maps to 404

    async def test_on_cancel_task_forwards_metadata_and_keeps_path_id(
        self,
        rest_dispatcher_instance: RestDispatcher,
        mock_handler: AsyncMock,
    ) -> None:
        body = json.dumps(
            {
                'id': 'body_id_ignored',
                'metadata': {'reason': 'user_aborted', 'nested': {'step': 3}},
            }
        ).encode('utf-8')
        req = make_mock_request(
            method='POST', path_params={'id': 'test_task'}, body=body
        )

        response = await rest_dispatcher_instance.on_cancel_task(req)
        assert response.status_code == 200
        mock_handler.on_cancel_task.assert_awaited_once()
        cancel_params = mock_handler.on_cancel_task.call_args.args[0]
        assert cancel_params == CancelTaskRequest(
            id='test_task',
            metadata={'reason': 'user_aborted', 'nested': {'step': 3}},
        )

    @pytest.mark.parametrize('body', [b'', b'   \n\t '])
    async def test_on_cancel_task_accepts_empty_body(
        self,
        rest_dispatcher_instance: RestDispatcher,
        mock_handler: AsyncMock,
        body: bytes,
    ) -> None:
        req = make_mock_request(
            method='POST', path_params={'id': 'test_task'}, body=body
        )

        response = await rest_dispatcher_instance.on_cancel_task(req)
        assert response.status_code == 200
        mock_handler.on_cancel_task.assert_awaited_once()
        cancel_params = mock_handler.on_cancel_task.call_args.args[0]
        assert cancel_params == CancelTaskRequest(id='test_task')
        assert not cancel_params.HasField('metadata')

    async def test_on_cancel_task_invalid_json_body_returns_400(
        self,
        rest_dispatcher_instance: RestDispatcher,
        mock_handler: AsyncMock,
    ) -> None:
        req = make_mock_request(
            method='POST', path_params={'id': 'test_task'}, body=b'{not-json'
        )

        response = await rest_dispatcher_instance.on_cancel_task(req)
        assert response.status_code == 400
        mock_handler.on_cancel_task.assert_not_awaited()

    async def test_on_get_task_success(
        self, rest_dispatcher_instance, mock_handler
    ):
        req = make_mock_request(method='GET', path_params={'id': 'test_task'})
        response = await rest_dispatcher_instance.on_get_task(req)

        assert response.status_code == 200
        data = json.loads(response.body)
        assert data['id'] == 'test_task'

    async def test_on_get_task_not_found(
        self, rest_dispatcher_instance, mock_handler
    ):
        mock_handler.on_get_task.return_value = None
        req = make_mock_request(
            method='GET', path_params={'id': 'missing_task'}
        )

        response = await rest_dispatcher_instance.on_get_task(req)
        assert response.status_code == 404

    async def test_list_tasks(self, rest_dispatcher_instance, mock_handler):
        req = make_mock_request(method='GET')
        response = await rest_dispatcher_instance.list_tasks(req)
        assert response.status_code == 200

    @pytest.mark.parametrize(
        ('query_params', 'artifacts_expected'),
        [
            pytest.param(QueryParams(), False, id='default'),
            pytest.param(
                QueryParams({'includeArtifacts': 'true'}),
                True,
                id='included',
            ),
            pytest.param(
                QueryParams({'includeArtifacts': 'false'}),
                False,
                id='excluded',
            ),
            pytest.param(
                QueryParams({'includeArtifacts': 'TRUE'}),
                True,
                id='uppercase-true',
            ),
            pytest.param(
                QueryParams({'includeArtifacts': 'False'}),
                False,
                id='mixed-case-false',
            ),
        ],
    )
    async def test_list_tasks_artifact_presence(
        self,
        rest_dispatcher_instance: RestDispatcher,
        mock_handler: AsyncMock,
        query_params: QueryParams,
        artifacts_expected: bool,
    ) -> None:
        mock_handler.on_list_tasks.return_value = ListTasksResponse(
            tasks=[
                Task(
                    id='test_task',
                    artifacts=[Artifact(artifact_id='test-artifact')],
                )
            ]
        )
        req = make_mock_request(method='GET', query_params=query_params)

        response = await rest_dispatcher_instance.list_tasks(req)

        task = json.loads(response.body)['tasks'][0]
        assert ('artifacts' in task) is artifacts_expected
        if artifacts_expected:
            assert task['artifacts'][0]['artifactId'] == 'test-artifact'

    async def test_list_tasks_omits_unset_task_fields(
        self,
        rest_dispatcher_instance: RestDispatcher,
        mock_handler: AsyncMock,
    ) -> None:
        mock_handler.on_list_tasks.return_value = ListTasksResponse(
            tasks=[Task(id='t1', context_id='c1')], page_size=1
        )
        req = make_mock_request(
            method='GET', query_params=QueryParams({'historyLength': '0'})
        )

        response = await rest_dispatcher_instance.list_tasks(req)

        assert json.loads(response.body) == {
            'tasks': [{'id': 't1', 'contextId': 'c1'}],
            'nextPageToken': '',
            'pageSize': 1,
            'totalSize': 0,
        }

    @pytest.mark.parametrize(
        'value', ['garbage', '', '0', '1', ' ', ' true ', 'private-query-value']
    )
    async def test_list_tasks_rejects_invalid_boolean_query(
        self, mock_handler: AsyncMock, value: str
    ) -> None:
        app = Starlette(routes=create_rest_routes(mock_handler))
        async with httpx_lib.AsyncClient(
            transport=httpx_lib.ASGITransport(app=app),
            base_url='http://test',
            trust_env=False,
        ) as client:
            response = await client.get(
                '/tasks',
                params={'includeArtifacts': value},
                headers={'a2a-version': '1.0'},
            )

        assert response.status_code == 400
        assert response.json()['error']['status'] == 'INVALID_ARGUMENT'
        assert 'includeArtifacts' in response.json()['error']['message']
        if value.strip():
            assert value not in response.json()['error']['message']
        mock_handler.on_list_tasks.assert_not_awaited()

    @pytest.mark.parametrize(
        'value',
        [
            'completed',
            'TASK_STATE_RUNNING',
            'TASK_STATE_UNSPECIFIED',
            '99',
            '',
            'private-query-value',
        ],
    )
    async def test_list_tasks_rejects_unknown_status_filter(
        self, mock_handler: AsyncMock, value: str
    ) -> None:
        app = Starlette(routes=create_rest_routes(mock_handler))
        async with httpx_lib.AsyncClient(
            transport=httpx_lib.ASGITransport(app=app),
            base_url='http://test',
            trust_env=False,
        ) as client:
            response = await client.get(
                '/tasks',
                params={'status': value},
                headers={'a2a-version': '1.0'},
            )

        assert response.status_code == 400
        error = response.json()['error']
        assert error['status'] == 'INVALID_ARGUMENT'
        assert 'status' in error['message']
        assert 'TASK_STATE_COMPLETED' in error['message']
        if value:
            assert value not in error['message']
        violations = [
            v for d in error['details'] for v in d.get('fieldViolations', [])
        ]
        assert [v['field'] for v in violations] == ['status']
        mock_handler.on_list_tasks.assert_not_awaited()

    async def test_list_tasks_passes_known_status_filter(
        self, mock_handler: AsyncMock
    ) -> None:
        app = Starlette(routes=create_rest_routes(mock_handler))
        async with httpx_lib.AsyncClient(
            transport=httpx_lib.ASGITransport(app=app),
            base_url='http://test',
            trust_env=False,
        ) as client:
            response = await client.get(
                '/tasks?status=completed&status=TASK_STATE_COMPLETED',
                headers={'a2a-version': '1.0'},
            )

        assert response.status_code == 200
        params = mock_handler.on_list_tasks.call_args[0][0]
        assert params.status == TaskState.TASK_STATE_COMPLETED

    async def test_get_push_notification(
        self, rest_dispatcher_instance, mock_handler
    ):
        req = make_mock_request(
            method='GET', path_params={'id': 'task1', 'push_id': 'push1'}
        )
        response = await rest_dispatcher_instance.get_push_notification(req)
        assert response.status_code == 200
        data = json.loads(response.body)
        assert data['url'] == 'http://test'

    async def test_delete_push_notification(
        self, rest_dispatcher_instance, mock_handler
    ):
        req = make_mock_request(
            method='DELETE', path_params={'id': 'task1', 'push_id': 'push1'}
        )
        response = await rest_dispatcher_instance.delete_push_notification(req)
        assert response.status_code == 200

    async def test_handle_authenticated_agent_card(
        self, rest_dispatcher_instance
    ):
        req = make_mock_request()
        response = (
            await rest_dispatcher_instance.handle_authenticated_agent_card(req)
        )
        assert response.status_code == 200


@pytest.mark.asyncio
class TestRestDispatcherStreaming:
    async def test_shutdown_grace_period_is_passed_to_streaming_responses(
        self, mock_handler
    ) -> None:
        async def stream(
            context: ServerCallContext,
        ) -> AsyncIterator[dict[str, str]]:
            yield {'result': 'value'}

        async def empty_stream(
            context: ServerCallContext,
        ) -> AsyncIterator[dict[str, str]]:
            for item in []:
                yield item

        dispatcher = RestDispatcher(
            request_handler=mock_handler,
            shutdown_grace_period=30.0,
        )
        req = make_mock_request(method='POST')

        response = await dispatcher._handle_streaming(req, stream)
        empty_response = await dispatcher._handle_streaming(req, empty_stream)

        assert getattr(response, '_shutdown_grace_period') == 30.0
        assert getattr(empty_response, '_shutdown_grace_period') == 30.0

    async def test_on_message_send_stream_success(
        self, rest_dispatcher_instance
    ):
        req = make_mock_request(method='POST')
        response = await rest_dispatcher_instance.on_message_send_stream(req)

        assert response.status_code == 200

        chunks = []
        async for chunk in response.body_iterator:
            chunks.append(chunk)

        assert len(chunks) == 2
        assert 'chunk1' in chunks[0].data
        assert 'chunk2' in chunks[1].data

    async def test_on_subscribe_to_task_success(self, rest_dispatcher_instance):
        req = make_mock_request(method='GET', path_params={'id': 'test_task'})
        response = await rest_dispatcher_instance.on_subscribe_to_task(req)

        assert response.status_code == 200

        chunks = []
        async for chunk in response.body_iterator:
            chunks.append(chunk)

        assert len(chunks) == 2
        assert 'chunk1' in chunks[0].data
        assert 'chunk2' in chunks[1].data

    async def test_on_message_send_stream_handler_error(self, mock_handler):
        mock_handler.on_message_send_stream.side_effect = (
            UnsupportedOperationError('Mocked error')
        )

        dispatcher = RestDispatcher(request_handler=mock_handler)
        req = make_mock_request(method='POST')

        response = await dispatcher.on_message_send_stream(req)
        assert response.status_code == 400

    async def test_streaming_does_not_ascii_escape_non_ascii(
        self, rest_dispatcher_instance
    ):
        """Non-ASCII characters in SSE payloads must pass through as raw UTF-8.

        Regression test for https://github.com/a2aproject/a2a-python/issues/1078.
        """
        non_ascii_text = '你好'

        async def stream_with_non_ascii(
            context: ServerCallContext,
        ) -> AsyncIterator[dict]:
            yield {'msg': {'text': non_ascii_text}}
            yield {'msg': {'text': f'echo: {non_ascii_text}'}}

        # Drive _handle_streaming directly to assert on the serialized bytes
        # produced by json.dumps, independent of protobuf encoding details.
        req = make_mock_request(method='POST')
        response = await rest_dispatcher_instance._handle_streaming(
            req, stream_with_non_ascii
        )
        assert response.status_code == 200

        chunks = []
        async for chunk in response.body_iterator:
            chunks.append(chunk)

        assert len(chunks) == 2
        for chunk in chunks:
            payload = getattr(chunk, 'data', chunk)
            if isinstance(payload, bytes):
                payload = payload.decode('utf-8')
            assert non_ascii_text in payload
            assert '\\u4f60\\u597d' not in payload


def _request() -> Request:
    return Request(
        {
            'type': 'http',
            'method': 'POST',
            'path': '/',
            'headers': [(b'a2a-version', b'1.0')],
            'path_params': {'id': 'task'},
        },
        receive=AsyncMock(
            return_value={
                'type': 'http.request',
                'body': b'{}',
                'more_body': False,
            }
        ),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize('endpoint', ['message', 'subscribe'])
@pytest.mark.parametrize('disconnect', ['aclose', 'asgi', 'send-error'])
async def test_rest_stream_closes_handler_on_disconnect(
    endpoint: str, disconnect: str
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
    dispatcher = RestDispatcher(handler)
    request = _request()
    if endpoint == 'message':
        response = await dispatcher.on_message_send_stream(request)
    else:
        response = await dispatcher.on_subscribe_to_task(request)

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
            if message['type'] == 'http.response.body' and message.get('body'):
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
            await asyncio.wait_for(response(scope, receive, send), timeout=1)

    assert closed.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize('invalid_first', [True, False])
async def test_rest_stream_closes_on_serialization_error(
    invalid_first: bool,
) -> None:
    closed = asyncio.Event()

    async def events(
        context: ServerCallContext,
    ) -> AsyncGenerator[dict[str, Any], None]:
        try:
            if not invalid_first:
                yield {'message': 'first'}
            yield {'invalid': object()}
            yield {'unreachable': True}
        finally:
            closed.set()

    stream = events(ServerCallContext())
    response = await RestDispatcher(MagicMock())._handle_streaming(
        _request(), lambda context: stream
    )
    if invalid_first:
        with pytest.raises(TypeError):
            await anext(response.body_iterator)
    else:
        await anext(response.body_iterator)
        error = await anext(response.body_iterator)
        assert error.event == 'error'
        await response.body_iterator.aclose()
    assert closed.is_set()
