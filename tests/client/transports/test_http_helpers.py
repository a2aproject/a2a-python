import json

from collections.abc import AsyncIterator
from unittest.mock import AsyncMock, MagicMock

import pytest

from a2a.client.client import ClientCallContext
from a2a.client.errors import A2AClientError
from a2a.client.transports.http_helpers import (
    _SSEEventSource,
    _default_sse_error_handler,
    get_http_args,
    parse_sse_stream,
    send_http_request,
    send_http_stream_request,
)
from a2a.client.transports.jsonrpc import JsonRpcTransport
from a2a.client.transports.rest import RestTransport
from a2a.types.a2a_pb2 import AgentCard, GetTaskRequest
from a2a.utils._httpx_compat import httpx_lib


pytestmark = pytest.mark.httpx2


def test_default_sse_error_handler():
    with pytest.raises(
        A2AClientError, match='SSE stream error event received: error_msg'
    ):
        _default_sse_error_handler('error_msg')


@pytest.mark.asyncio
async def test_parse_sse_stream_edge_cases():
    response = httpx_lib.Response(
        200,
        content=_byte_chunks(
            [
                b': comment line (should be ignored)\n',
                b'event: custom_event\n',
                b'data:  hello\n',
                b'data: world\n',
                b'\n',
                b'\n',
                b'data: \n',
                b'\n',
            ]
        ),
    )

    events = [e async for e in parse_sse_stream(response)]
    assert events == [
        ('custom_event', ' hello\nworld'),
        ('message', ''),
    ]


async def _byte_chunks(chunks: list[bytes]) -> AsyncIterator[bytes]:
    for chunk in chunks:
        yield chunk


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('content_type', 'default_encoding'),
    [
        pytest.param('text/event-stream', 'utf-8', id='utf8-control'),
        pytest.param(
            'TEXT/EVENT-STREAM; charset=utf-8', 'utf-8', id='uppercase'
        ),
        pytest.param(
            ' text/event-stream ; charset=utf-8', 'utf-8', id='whitespace'
        ),
        pytest.param(
            'text/event-stream; charset=iso-8859-1',
            'utf-8',
            id='response-charset',
        ),
        pytest.param(
            'text/event-stream', 'iso-8859-1', id='client-default-encoding'
        ),
    ],
)
async def test_send_http_stream_request_sse_uses_utf8(
    content_type: str, default_encoding: str
) -> None:
    """Decode SSE as UTF-8 even when HTTP text decoding selects another charset."""
    body = 'data: café 東京\r\n\r\n'.encode('utf-8')
    chunks = [body[i : i + 1] for i in range(len(body))]

    def respond(request: httpx_lib.Request) -> httpx_lib.Response:
        return httpx_lib.Response(
            200,
            headers={'Content-Type': content_type},
            content=_byte_chunks(chunks),
        )

    async with httpx_lib.AsyncClient(
        transport=httpx_lib.MockTransport(respond),
        default_encoding=default_encoding,
    ) as client:
        events = [
            event
            async for event in send_http_stream_request(
                client, 'GET', 'https://agent.example'
            )
        ]

    assert events == ['café 東京']


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('chunks', 'expected'),
    [
        pytest.param(
            ['data: a b c\x85d\n\n'.encode()],
            [('message', 'a b c\x85d')],
            id='unicode-line-separators-stay-in-data',
        ),
        pytest.param(
            [b'data: a\xe2\x80', b'\xa8b\r', b'\ndata: c\r\r'],
            [('message', 'a b\nc')],
            id='crlf-and-character-split-across-chunks',
        ),
        pytest.param(
            [b'data: a\r'],
            [],
            id='event-without-blank-line-is-not-dispatched',
        ),
    ],
)
async def test_parse_sse_stream_ends_lines_only_at_cr_or_lf(
    chunks: list[bytes], expected: list[tuple[str, str]]
) -> None:
    """Only CRLF, LF and CR end a line, as the SSE specification requires."""
    response = httpx_lib.Response(200, content=_byte_chunks(chunks))

    events = [e async for e in parse_sse_stream(response)]

    assert events == expected


@pytest.mark.asyncio
@pytest.mark.timeout(10)
async def test_parse_sse_stream_long_data_line_over_many_chunks() -> None:
    """A multi-megabyte data: line read in small chunks stays linear."""
    payload = 'x' * (2 * 1024 * 1024)
    body = f'data: {payload}\r\n\r\n'.encode()
    chunk_size = 512
    chunks = [body[i : i + chunk_size] for i in range(0, len(body), chunk_size)]
    response = httpx_lib.Response(200, content=_byte_chunks(chunks))

    # Re-joining and re-scanning the whole line on every chunk took tens of
    # seconds here; the linear version takes well under a second.
    events = [e async for e in parse_sse_stream(response)]

    assert events == [('message', payload)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'content_type',
    [
        'application/json',
        'application/json; profile="text/event-stream"',
        'text/event-stream-custom',
    ],
)
async def test_send_http_stream_request_non_sse(content_type: str) -> None:
    body = '{"error": "plain error response"}'

    def respond(request: httpx_lib.Request) -> httpx_lib.Response:
        return httpx_lib.Response(
            200,
            headers={'Content-Type': content_type},
            content=_byte_chunks([body.encode('utf-8')]),
        )

    async with httpx_lib.AsyncClient(
        transport=httpx_lib.MockTransport(respond)
    ) as client:
        chunks = [
            chunk
            async for chunk in send_http_stream_request(
                client, 'GET', 'https://agent.example'
            )
        ]

    assert chunks == [body]


def test_get_http_args_passes_timeout_through_unwrapped():
    """The timeout stays a bare float, for the client itself to wrap."""
    http_kwargs = get_http_args(ClientCallContext(timeout=5.0))

    assert http_kwargs['timeout'] == 5.0
    assert not isinstance(http_kwargs['timeout'], httpx_lib.Timeout)

    request = httpx_lib.AsyncClient().build_request(
        'GET', 'http://test', **http_kwargs
    )
    assert request.extensions['timeout'] == {
        'connect': 5.0,
        'read': 5.0,
        'write': 5.0,
        'pool': 5.0,
    }


def test_sse_event_source_sets_default_stream_headers():
    source = _SSEEventSource(httpx_lib.AsyncClient(), 'GET', 'http://test')

    assert source._request.headers['Accept'] == 'text/event-stream'
    assert source._request.headers['Cache-Control'] == 'no-store'


@pytest.mark.parametrize(
    'caller_spelling', ['accept', 'Accept', 'ACCEPT', 'AcCePt']
)
def test_sse_event_source_keeps_caller_accept_whatever_its_case(
    caller_spelling: str,
):
    """A caller's own Accept wins, and is never joined by a second one.

    HTTP header names are case-insensitive, so matching the caller's
    spelling exactly is not enough to detect that they already set one.
    """
    source = _SSEEventSource(
        httpx_lib.AsyncClient(),
        'GET',
        'http://test',
        headers={caller_spelling: 'application/json'},
    )

    assert source._request.headers.get_list('accept') == ['application/json']


@pytest.mark.asyncio
async def test_send_http_request_deeply_nested_body_raises_json_decode_error():
    # No fixed depth reaches the recursion limit on every Python version.
    response = MagicMock(spec=httpx_lib.Response)
    response.json.side_effect = RecursionError('maximum recursion depth')
    client = MagicMock(spec=httpx_lib.AsyncClient)
    client.is_closed = False
    client.send = AsyncMock(return_value=response)

    with pytest.raises(A2AClientError, match='JSON Decode Error'):
        await send_http_request(client, MagicMock(spec=httpx_lib.Request))


_INVALID_BODIES = [
    pytest.param(b'{"id":"caf\xe9"}', id='invalid-utf8'),
    pytest.param(b'\xff\xfe{', id='truncated-utf16'),
]


@pytest.mark.parametrize('transport_class', [JsonRpcTransport, RestTransport])
@pytest.mark.parametrize('body', _INVALID_BODIES)
@pytest.mark.asyncio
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
@pytest.mark.asyncio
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
@pytest.mark.asyncio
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


@pytest.mark.asyncio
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


@pytest.mark.asyncio
async def test_parse_sse_stream_strips_single_leading_utf8_bom() -> None:
    """A single leading UTF-8 BOM is stripped before parsing the first line."""
    response = httpx_lib.Response(
        200,
        content=_byte_chunks([b'\xef\xbb\xbfdata: hello\n\n']),
    )

    events = [e async for e in parse_sse_stream(response)]

    assert events == [('message', 'hello')]

    double_bom = httpx_lib.Response(
        200,
        content=_byte_chunks(
            [b'\xef\xbb\xbf\xef\xbb\xbfdata: ignored\n\ndata: second\n\n']
        ),
    )

    events = [e async for e in parse_sse_stream(double_bom)]

    assert events == [('message', 'second')]


@pytest.mark.asyncio
async def test_parse_sse_stream_defaults_empty_event_field_to_message() -> None:
    """An empty event: field resets the event type to 'message' per SSE spec."""
    response = httpx_lib.Response(
        200,
        content=_byte_chunks(
            [
                b'event: custom\n',
                b'event:\n',
                b'data: hello\n',
                b'\n',
            ]
        ),
    )

    events = [e async for e in parse_sse_stream(response)]

    assert events == [('message', 'hello')]
