import json
import re

from collections.abc import AsyncGenerator, Callable, Iterator, Mapping
from contextlib import aclosing, contextmanager
from typing import TYPE_CHECKING, Any, NoReturn

from packaging.version import InvalidVersion

from a2a.client.client import ClientCallContext
from a2a.client.errors import A2AClientError, A2AClientTimeoutError
from a2a.utils._httpx_compat import (
    HTTP_STATUS_ERROR,
    REQUEST_ERROR,
    TIMEOUT_EXCEPTION,
    AsyncClient,
    HTTPStatusError,
    Request,
    Response,
)
from a2a.utils.constants import VERSION_HEADER
from a2a.utils.versions import major_minor


def _default_sse_error_handler(sse_data: str) -> NoReturn:
    raise A2AClientError(f'SSE stream error event received: {sse_data}')


@contextmanager
def handle_http_exceptions(
    status_error_handler: Callable[[HTTPStatusError], NoReturn] | None = None,
) -> Iterator[None]:
    """Handles common HTTP exceptions for REST and JSON-RPC transports.

    Args:
        status_error_handler: Optional handler for an HTTP status error.
            If provided, this handler should raise an appropriate domain-specific exception.
            If not provided, a default `A2AClientError` will be raised.
    """
    try:
        yield
    except TIMEOUT_EXCEPTION as e:
        raise A2AClientTimeoutError('Client Request timed out') from e
    except HTTP_STATUS_ERROR as e:
        if status_error_handler:
            status_error_handler(e)
        raise A2AClientError(f'HTTP Error {e.response.status_code}: {e}') from e
    except REQUEST_ERROR as e:
        raise A2AClientError(f'Network communication error: {e}') from e
    except json.JSONDecodeError as e:
        raise A2AClientError(f'JSON Decode Error: {e}') from e


def _is_newer(version: str, than: str) -> bool:
    try:
        return major_minor(version) > major_minor(than)
    except InvalidVersion:
        return False


def get_http_args(
    context: ClientCallContext | None,
    protocol_version: str | None = None,
    client_headers: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Extracts HTTP arguments from the client call context.

    `protocol_version` is sent as `A2A-Version` unless the context or the
    HTTP client's `client_headers` already set it. A newer version in
    `client_headers` is replaced with `protocol_version`.
    """
    http_kwargs: dict[str, Any] = {}
    headers = dict(context.service_parameters or {}) if context else {}
    if protocol_version and not any(
        key.lower() == VERSION_HEADER.lower() for key in headers
    ):
        client_version = next(
            (
                value
                for key, value in (client_headers or {}).items()
                if key.lower() == VERSION_HEADER.lower()
            ),
            None,
        )
        if client_version is None or _is_newer(
            client_version, protocol_version
        ):
            headers[VERSION_HEADER] = protocol_version
    if headers:
        http_kwargs['headers'] = headers
    if context and context.timeout is not None:
        http_kwargs['timeout'] = context.timeout
    return http_kwargs


async def send_http_request(
    httpx_client: AsyncClient,
    request: Request,
    status_error_handler: Callable[[HTTPStatusError], NoReturn] | None = None,
) -> dict[str, Any]:
    """Sends an HTTP request and parses the JSON response, handling common exceptions."""
    if httpx_client.is_closed:
        raise A2AClientError('HTTP client is closed')
    with handle_http_exceptions(status_error_handler):
        response = await httpx_client.send(request)
        response.raise_for_status()
        try:
            return response.json()
        except RecursionError as e:  # Nested too deeply to parse.
            raise A2AClientError(f'JSON Decode Error: {e}') from e


_SSE_LINE_END = re.compile(rb'\r\n|\r|\n')


async def _aiter_sse_lines(
    response: Response,
) -> AsyncGenerator[str, None]:
    """Yields SSE lines split on CRLF/LF/CR, decoding UTF-8 here, not via httpx.

    The unfinished line is kept as a list of pieces and joined once, and
    only the new chunk is scanned, so a long `data:` line that spans many
    chunks costs linear rather than quadratic time.
    """
    # SSE is always UTF-8, regardless of HTTP charset and client defaults.
    # CR and LF cannot split a UTF-8 code point, so decode complete lines.
    pieces: list[bytes] = []
    held_cr = False
    chunks = response.aiter_bytes()
    try:
        async for chunk in chunks:
            data = b'\r' + chunk if held_cr else chunk
            # Hold a trailing CR back: the next chunk may start with its LF.
            held_cr = data.endswith(b'\r')
            *lines, rest = _SSE_LINE_END.split(data[:-1] if held_cr else data)
            if lines:
                lines[0] = b''.join(pieces) + lines[0]
                pieces = []
                for line in lines:
                    yield line.decode('utf-8', errors='replace')
            if rest:
                pieces.append(rest)
    finally:
        close = getattr(chunks, 'aclose', None)
        if close is not None:
            await close()
    tail = b''.join(pieces)
    # A held CR at end of stream still ends a line, even an empty one. That
    # blank line is what dispatches the last event, so yield it too.
    if held_cr or tail:
        yield tail.decode('utf-8', errors='replace')


async def parse_sse_stream(
    response: Response,
) -> AsyncGenerator[tuple[str, str], None]:
    """Yields (event_name, data) from a streaming response.

    Conforms to the W3C Server-Sent Events specification.
    """
    event_name = 'message'
    payload_chunks: list[str] = []

    async with aclosing(_aiter_sse_lines(response)) as lines:
        async for raw_line in lines:
            # Empty line denotes the completion of the current event block
            if not raw_line:
                if payload_chunks:
                    yield event_name, '\n'.join(payload_chunks)
                event_name = 'message'
                payload_chunks = []
                continue

            # Ignore comment lines
            if raw_line.startswith(':'):
                continue

            # Split key and value by first colon
            parts = raw_line.split(':', 1)
            key = parts[0]
            val = parts[1] if len(parts) > 1 else ''

            # Strip a single optional leading space
            if val.startswith(' '):
                val = val[1:]

            if key == 'event':
                event_name = val
            elif key == 'data':
                payload_chunks.append(val)


async def send_http_stream_request(
    httpx_client: AsyncClient,
    method: str,
    url: str,
    status_error_handler: Callable[[HTTPStatusError], NoReturn] | None = None,
    sse_error_handler: Callable[[str], NoReturn] = _default_sse_error_handler,
    **kwargs: Any,
) -> AsyncGenerator[str]:
    """Sends a streaming HTTP request, yielding SSE data strings and handling exceptions.

    Args:
        httpx_client: The async HTTP client.
        method: The HTTP method (e.g. 'POST', 'GET').
        url: The URL to send the request to.
        status_error_handler: Handler for HTTP status errors. Should raise an
            appropriate domain-specific exception.
        sse_error_handler: Handler for SSE error events. Called with the
            raw SSE data string when an ``event: error`` SSE event is received.
            Should raise an appropriate domain-specific exception.
        **kwargs: Additional keyword arguments forwarded to ``aconnect_sse``.
    """
    if httpx_client.is_closed:
        raise A2AClientError('HTTP client is closed')
    with handle_http_exceptions(status_error_handler):
        async with _SSEEventSource(
            httpx_client, method, url, **kwargs
        ) as response:
            try:
                response.raise_for_status()
            except HTTP_STATUS_ERROR as e:
                # Read upfront streaming error content immediately, otherwise lower-level handlers
                # (e.g. response.json()) crash with 'ResponseNotRead' Access errors.
                await response.aread()
                raise e

            content_type = response.headers.get('content-type', '')
            media_type = content_type.split(';', 1)[0].strip().lower()
            # If the response is not a stream, read it standardly (e.g., upfront JSON-RPC error payload)
            if media_type != 'text/event-stream':
                content = await response.aread()
                yield content.decode('utf-8')
                return

            async with aclosing(parse_sse_stream(response)) as events:
                async for event_name, data in events:
                    if not data:
                        continue
                    if event_name == 'error':
                        sse_error_handler(data)
                    yield data


class _SSEEventSource:
    """Class-based context manager for managing streaming HTTP connections.

    Using a class with `__aenter__` and `__aexit__` instead of an
    `@asynccontextmanager` decorated function prevents event loop finalization
    crashes (specifically `RuntimeError: GeneratorExit thrown into an active
    generator`).

    This error occurs when an outer async generator (e.g., streaming reader)
    is abandoned early, causing the Python event loop to concurrently throw
    GeneratorExit into the nested context manager's suspended generator.
    Coroutine-based context managers are not async generators and avoid this
    collision (see https://bugs.python.org/issue38559).
    """

    if TYPE_CHECKING:
        _request: Request

    def __init__(
        self,
        client: AsyncClient,
        method: str,
        url: str,
        **kwargs: Any,
    ) -> None:
        headers: dict[str, str] = dict(kwargs.pop('headers', None) or {})
        present = {key.lower() for key in headers}
        if 'accept' not in present:
            headers['Accept'] = 'text/event-stream'
        if 'cache-control' not in present:
            headers['Cache-Control'] = 'no-store'
        self._request = client.build_request(
            method, url, headers=headers, **kwargs
        )
        self._client = client
        self._response: Response | None = None

    async def __aenter__(self) -> Response:
        self._response = await self._client.send(self._request, stream=True)
        return self._response

    async def __aexit__(self, *args: object) -> None:
        if self._response is not None:
            await self._response.aclose()
