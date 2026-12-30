from unittest.mock import AsyncMock

import pytest

from a2a.server.request_handlers.request_handler import RequestHandler
from a2a.server.routes import create_jsonrpc_routes, create_rest_routes
from a2a.types import Task
from a2a.utils._httpx_compat import httpx_lib
from starlette.applications import Starlette


pytestmark = pytest.mark.httpx2


@pytest.fixture
def handler() -> AsyncMock:
    handler = AsyncMock(spec=RequestHandler)
    handler.on_get_task.return_value = Task(id='t')
    return handler


@pytest.fixture
def client(handler: AsyncMock) -> httpx_lib.AsyncClient:
    app = Starlette(
        routes=[
            *create_jsonrpc_routes(
                handler, rpc_url='/', enable_v0_3_compat=True
            ),
            *create_rest_routes(handler, enable_v0_3_compat=True),
        ]
    )
    return httpx_lib.AsyncClient(
        transport=httpx_lib.ASGITransport(app=app), base_url='http://test'
    )


@pytest.mark.anyio
@pytest.mark.parametrize('length', [2**31, -(2**31) - 1])
async def test_v03_rest_history_length_out_of_range(
    client: httpx_lib.AsyncClient, handler: AsyncMock, length: int
) -> None:
    async with client:
        response = await client.get(
            '/v1/tasks/t', params={'historyLength': length}
        )

    assert response.status_code == 400
    assert response.json()['error']['status'] == 'INVALID_ARGUMENT'
    handler.on_get_task.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('method', 'params'),
    [
        ('tasks/get', {'id': 't', 'historyLength': 2**31}),
        (
            'message/send',
            {
                'message': {
                    'messageId': 'req',
                    'role': 'user',
                    'parts': [{'text': 'hello'}],
                },
                'configuration': {'historyLength': 2**31},
            },
        ),
    ],
)
async def test_v03_jsonrpc_history_length_out_of_range(
    client: httpx_lib.AsyncClient,
    handler: AsyncMock,
    method: str,
    params: dict[str, object],
) -> None:
    payload = {'jsonrpc': '2.0', 'method': method, 'params': params, 'id': '1'}
    async with client:
        response = await client.post('/', json=payload)

    assert response.status_code == 200
    assert response.json()['id'] == '1'
    assert response.json()['error']['code'] == -32602
    handler.on_get_task.assert_not_called()
    handler.on_message_send.assert_not_called()


@pytest.mark.asyncio
async def test_v03_history_length_accepts_int32_max(
    client: httpx_lib.AsyncClient, handler: AsyncMock
) -> None:
    async with client:
        response = await client.get(
            '/v1/tasks/t', params={'historyLength': 2**31 - 1}
        )

    assert response.status_code == 200
    assert handler.on_get_task.await_args.args[0].history_length == 2**31 - 1
