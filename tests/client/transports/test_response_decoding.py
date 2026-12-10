import json

import pytest

from a2a.client.errors import A2AClientError
from a2a.client.transports.http_helpers import (
    send_http_request,
    send_http_stream_request,
)
from a2a.client.transports.jsonrpc import JsonRpcTransport
from a2a.client.transports.rest import RestTransport
from a2a.types.a2a_pb2 import AgentCard, GetTaskRequest
from a2a.utils._httpx_compat import httpx_lib


pytestmark = [pytest.mark.asyncio, pytest.mark.httpx2]

_INVALID_BODIES = [
    pytest.param(b'{"id":"caf\xe9"}', id='invalid-utf8'),
    pytest.param(b'\xff\xfe{', id='truncated-utf16'),
]


@pytest.mark.parametrize('transport_class', [JsonRpcTransport, RestTransport])
@pytest.mark.parametrize('body', _INVALID_BODIES)
async def test_unary_invalid_encoding_raises_client_error(
    transport_class: type[JsonRpcTransport] | type[RestTransport], body: bytes
) -> None:
    def respond(request: httpx_lib.Request) -> httpx_lib.Response:
        return httpx_lib.Response(
            200, headers={'Content-Type': 'application/json'}, content=body
        )

    async with httpx_lib.AsyncClient(
        transport=httpx_lib.MockTransport(respond)
    ) as client:
        transport = transport_class(client, AgentCard(), 'https://agent.test')
        with pytest.raises(A2AClientError, match='JSON Decode Error') as error:
            await transport.get_task(GetTaskRequest(id='task-1'))

    assert isinstance(error.value.__cause__, UnicodeDecodeError)


@pytest.mark.parametrize('transport_class', [JsonRpcTransport, RestTransport])
async def test_unary_valid_utf8_is_preserved(
    transport_class: type[JsonRpcTransport] | type[RestTransport],
) -> None:
    task = {'id': 'café', 'contextId': '東京'}
    payload = (
        {'jsonrpc': '2.0', 'id': '1', 'result': task}
        if transport_class is JsonRpcTransport
        else task
    )

    def respond(request: httpx_lib.Request) -> httpx_lib.Response:
        return httpx_lib.Response(
            200,
            headers={'Content-Type': 'application/json'},
            content=json.dumps(payload, ensure_ascii=False).encode('utf-8'),
        )

    async with httpx_lib.AsyncClient(
        transport=httpx_lib.MockTransport(respond)
    ) as client:
        transport = transport_class(client, AgentCard(), 'https://agent.test')
        result = await transport.get_task(GetTaskRequest(id='task-1'))

    assert result.id == 'café'
    assert result.context_id == '東京'


@pytest.mark.parametrize('body', _INVALID_BODIES)
@pytest.mark.parametrize('content_type', ['application/json', 'text/plain'])
async def test_stream_fallback_invalid_encoding_raises_client_error(
    body: bytes,
    content_type: str,
) -> None:
    def respond(request: httpx_lib.Request) -> httpx_lib.Response:
        return httpx_lib.Response(
            200, headers={'Content-Type': content_type}, content=body
        )

    async with httpx_lib.AsyncClient(
        transport=httpx_lib.MockTransport(respond)
    ) as client:
        with pytest.raises(
            A2AClientError, match='Response Decode Error'
        ) as error:
            async for _ in send_http_stream_request(
                client, 'GET', 'https://agent.test'
            ):
                pass

    assert isinstance(error.value.__cause__, UnicodeDecodeError)


async def test_transport_decoding_error_is_not_mislabeled_as_json() -> None:
    transport_error = UnicodeDecodeError('utf-8', b'\xff', 0, 1, 'transport')

    def respond(request: httpx_lib.Request) -> httpx_lib.Response:
        raise transport_error

    async with httpx_lib.AsyncClient(
        transport=httpx_lib.MockTransport(respond)
    ) as client:
        request = client.build_request('GET', 'https://agent.test')
        with pytest.raises(UnicodeDecodeError) as error:
            await send_http_request(client, request)

    assert error.value is transport_error
