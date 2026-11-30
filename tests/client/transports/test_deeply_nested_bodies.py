"""A deeply nested JSON body raises an A2A error, not a bare RecursionError.

No fixed depth reaches the recursion limit on every Python version, so these
tests make ``response.json()`` raise RecursionError directly, as #1540 does.
"""

from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from a2a.client.errors import A2AClientError
from a2a.client.transports.http_helpers import send_http_request
from a2a.client.transports.jsonrpc import JsonRpcTransport
from a2a.client.transports.rest import RestTransport
from a2a.compat.v0_3.jsonrpc_transport import CompatJsonRpcTransport
from a2a.compat.v0_3.rest_transport import CompatRestTransport
from a2a.types.a2a_pb2 import AgentCard


def _deeply_nested(status_code: int) -> MagicMock:
    response = MagicMock(spec=httpx.Response)
    response.status_code = status_code
    response.json.side_effect = RecursionError('maximum recursion depth')
    return response


@pytest.mark.asyncio
async def test_send_http_request_raises_json_decode_error():
    client = MagicMock(spec=httpx.AsyncClient)
    client.is_closed = False
    client.send = AsyncMock(return_value=_deeply_nested(200))

    with pytest.raises(A2AClientError, match='JSON Decode Error'):
        await send_http_request(client, MagicMock(spec=httpx.Request))


@pytest.mark.parametrize(
    'transport_class',
    [
        JsonRpcTransport,
        RestTransport,
        CompatJsonRpcTransport,
        CompatRestTransport,
    ],
)
def test_error_body_falls_back_to_the_http_error(transport_class):
    transport = transport_class(
        httpx_client=MagicMock(spec=httpx.AsyncClient),
        agent_card=AgentCard(),
        url='http://example.com',
    )
    error = httpx.HTTPStatusError(
        'Error',
        request=httpx.Request('POST', 'http://example.com'),
        response=_deeply_nested(500),
    )

    with pytest.raises(A2AClientError, match='HTTP Error:? 500'):
        transport._handle_http_error(error)


def _jsonrpc_transport() -> JsonRpcTransport:
    return JsonRpcTransport(
        httpx_client=MagicMock(spec=httpx.AsyncClient),
        agent_card=AgentCard(),
        url='http://example.com',
    )


@pytest.mark.asyncio
async def test_jsonrpc_stream_event_raises_client_error():
    async def events(*args, **kwargs):
        yield '[[[]]]'

    with (
        patch('a2a.client.transports.jsonrpc.send_http_stream_request', events),
        patch(
            'a2a.client.transports.jsonrpc.json.loads',
            side_effect=RecursionError('maximum recursion depth'),
        ),
        pytest.raises(A2AClientError, match='Invalid JSON-RPC response'),
    ):
        async for _ in _jsonrpc_transport()._send_stream_request({}):
            pass


def test_jsonrpc_sse_error_event_raises_client_error():
    with (
        patch(
            'a2a.client.transports.jsonrpc.json.loads',
            side_effect=RecursionError('maximum recursion depth'),
        ),
        pytest.raises(A2AClientError, match='SSE stream error'),
    ):
        _jsonrpc_transport()._handle_sse_error('[[[]]]')
