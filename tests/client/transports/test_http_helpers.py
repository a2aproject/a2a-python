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


@pytest.mark.parametrize(
    ('service_parameters', 'protocol_version', 'expected_headers'),
    [
        pytest.param(None, '1.0', {'A2A-Version': '1.0'}, id='no-context'),
        pytest.param(None, None, None, id='no-version-no-headers'),
        pytest.param(
            {'A2A-Version': '1.1'},
            '1.0',
            {'A2A-Version': '1.1'},
            id='context-version-wins',
        ),
        pytest.param(
            {'a2a-version': '1.1'},
            '1.0',
            {'a2a-version': '1.1'},
            id='context-version-wins-case-insensitive',
        ),
        pytest.param(
            {'X-Foo': 'y'},
            '1.0',
            {'X-Foo': 'y', 'A2A-Version': '1.0'},
            id='merged-with-other-headers',
        ),
    ],
)
def test_get_http_args_protocol_version(
    service_parameters: dict[str, str] | None,
    protocol_version: str | None,
    expected_headers: dict[str, str] | None,
) -> None:
    """The protocol version is sent unless the context already sets it."""
    context = (
        ClientCallContext(service_parameters=service_parameters)
        if service_parameters
        else None
    )

    http_kwargs = get_http_args(context, protocol_version)

    if expected_headers is None:
        assert 'headers' not in http_kwargs
    else:
        assert http_kwargs['headers'] == expected_headers


@pytest.mark.parametrize('key', ['A2A-Version', 'a2a-version'])
def test_get_http_args_keeps_client_protocol_version(key: str) -> None:
    """A version on the HTTP client is kept, unless it is newer."""
    client_headers = {key: '1.0'}

    assert 'headers' not in get_http_args(None, '1.1', client_headers)
    assert 'headers' not in get_http_args(None, '1.0', client_headers)

    client_headers[key] = 'not-a-version'
    assert 'headers' not in get_http_args(None, '1.0', client_headers)

    client_headers[key] = '1.1'
    http_kwargs = get_http_args(None, '1.0', client_headers)
    assert http_kwargs['headers'] == {'A2A-Version': '1.0'}

    per_call = ClientCallContext(service_parameters={key: '1.1'})
    http_kwargs = get_http_args(per_call, '1.0', client_headers)
    assert http_kwargs['headers'] == {key: '1.1'}


class _TrackingSSEStream(httpx_lib.AsyncByteStream):
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self._chunks:
            yield chunk

    async def aclose(self) -> None:
        self.closed = True


@pytest.mark.asyncio
async def test_closing_send_http_stream_request_closes_response() -> None:
    """Closing send_http_stream_request early closes nested generators and the response."""
    byte_stream = _TrackingSSEStream([b'data: first\n\n', b'data: second\n\n'])
    aiter_closed = False

    async def tracked_aiter_bytes() -> AsyncIterator[bytes]:
        nonlocal aiter_closed
        try:
            async for chunk in byte_stream:
                yield chunk
        finally:
            aiter_closed = True

    def respond(request: httpx_lib.Request) -> httpx_lib.Response:
        response = httpx_lib.Response(
            200,
            headers={'Content-Type': 'text/event-stream'},
            stream=byte_stream,
            request=request,
        )
        response.aiter_bytes = tracked_aiter_bytes  # type: ignore[method-assign]
        return response

    async with httpx_lib.AsyncClient(
        transport=httpx_lib.MockTransport(respond)
    ) as client:
        stream = send_http_stream_request(
            client, 'GET', 'https://agent.example'
        )
        assert await anext(stream) == 'first'
        assert not byte_stream.closed
        assert not aiter_closed
        await stream.aclose()
        assert byte_stream.closed
        assert aiter_closed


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
