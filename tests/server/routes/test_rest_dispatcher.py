import json

from collections.abc import AsyncIterator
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
)
from a2a.utils._httpx_compat import httpx_lib
from a2a.utils.errors import (
    UnavailableError,
    UnsupportedOperationError,
)
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse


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
        assert context.protocol_version == '1.0'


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

    async def test_on_message_send_unavailable_error_returns_503(
        self, rest_dispatcher_instance, mock_handler
    ):
        mock_handler.on_message_send.side_effect = UnavailableError(
            message='Not accepting input'
        )
        req = make_mock_request(method='POST')

        response = await rest_dispatcher_instance.on_message_send(req)
        assert response.status_code == 503
        data = json.loads(response.body)
        assert data['error']['code'] == 503
        assert data['error']['status'] == 'UNAVAILABLE'
        assert data['error']['message'] == 'Not accepting input'
        assert data['error']['details'][0]['reason'] == 'UNAVAILABLE'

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

    async def test_on_subscribe_to_task_parses_last_seen_generation(
        self, rest_dispatcher_instance, mock_handler
    ):
        req = make_mock_request(
            method='GET',
            path_params={'id': 'test_task'},
            query_params=QueryParams({'lastSeenGeneration': '5'}),
        )
        response = await rest_dispatcher_instance.on_subscribe_to_task(req)
        async for _ in response.body_iterator:
            pass

        params = mock_handler.on_subscribe_to_task.call_args.args[0]
        assert params.id == 'test_task'
        assert params.HasField('last_seen_generation')
        assert params.last_seen_generation == 5

    async def test_on_get_task_parses_current_generation(
        self, rest_dispatcher_instance, mock_handler
    ):
        req = make_mock_request(
            method='GET',
            path_params={'id': 'test_task'},
            query_params=QueryParams({'currentGeneration': '3'}),
        )
        await rest_dispatcher_instance.on_get_task(req)

        params = mock_handler.on_get_task.call_args.args[0]
        assert params.HasField('current_generation')
        assert params.current_generation == 3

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

    async def test_on_send_live_message_delegates_to_on_open_live_stream(
        self, mock_handler
    ):
        async def open_stream(*args, **kwargs) -> AsyncIterator[Task]:
            yield Task(id='task-1')

        mock_handler.on_open_live_stream.side_effect = open_stream
        dispatcher = RestDispatcher(request_handler=mock_handler)
        req = make_mock_request(
            method='POST',
            body={
                'request': {
                    'message': {
                        'messageId': 'm1',
                        'taskId': 'task-1',
                        'role': 'ROLE_USER',
                        'parts': [{'text': 'hi'}],
                    }
                }
            },
        )
        response = await dispatcher.on_send_live_message(req)
        assert response.status_code == 200
        mock_handler.on_open_live_stream.assert_called_once()
        mock_handler.on_send_live_message.assert_not_called()
