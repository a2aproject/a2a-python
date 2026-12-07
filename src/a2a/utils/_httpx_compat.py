"""Compatibility layer for `httpx2` (default) and optional `httpx`.

`httpx2` is the default HTTP client in a2a-sdk 2.0+. When `httpx` is also
installed (for example, supplied by a caller via `ClientConfig.httpx_client`),
its classes are included in type unions and exception catch-tuples so callers
passing an `httpx.AsyncClient` continue to work seamlessly.
"""

from typing import TYPE_CHECKING, Any

import httpx2


httpx_lib = httpx2

if TYPE_CHECKING:
    from typing import TypeAlias

    import httpx

    AsyncClient: TypeAlias = httpx2.AsyncClient | httpx.AsyncClient
    Response: TypeAlias = httpx2.Response | httpx.Response
    HTTPStatusError: TypeAlias = httpx2.HTTPStatusError | httpx.HTTPStatusError
    Request: TypeAlias = Any  # Request may be httpx2.Request or httpx.Request

    HTTP_STATUS_ERROR: tuple[
        type[httpx2.HTTPStatusError | httpx.HTTPStatusError], ...
    ]
    REQUEST_ERROR: tuple[type[httpx2.RequestError | httpx.RequestError], ...]
    TIMEOUT_EXCEPTION: tuple[
        type[httpx2.TimeoutException | httpx.TimeoutException], ...
    ]
    STREAM_CLOSED: tuple[type[httpx2.StreamClosed | httpx.StreamClosed], ...]
    RESPONSE_NOT_READ: tuple[
        type[httpx2.ResponseNotRead | httpx.ResponseNotRead], ...
    ]
else:
    try:
        import httpx

        AsyncClient = httpx2.AsyncClient | httpx.AsyncClient
        Request = httpx2.Request | httpx.Request
        Response = httpx2.Response | httpx.Response
        HTTPStatusError = httpx2.HTTPStatusError | httpx.HTTPStatusError

        HTTP_STATUS_ERROR = (
            httpx2.HTTPStatusError,
            httpx.HTTPStatusError,
        )
        REQUEST_ERROR = (
            httpx2.RequestError,
            httpx.RequestError,
        )
        TIMEOUT_EXCEPTION = (
            httpx2.TimeoutException,
            httpx.TimeoutException,
        )
        STREAM_CLOSED = (
            httpx2.StreamClosed,
            httpx.StreamClosed,
        )
        RESPONSE_NOT_READ = (
            httpx2.ResponseNotRead,
            httpx.ResponseNotRead,
        )

    except (ImportError, AttributeError):
        AsyncClient = httpx2.AsyncClient
        Request = httpx2.Request
        Response = httpx2.Response
        HTTPStatusError = httpx2.HTTPStatusError

        HTTP_STATUS_ERROR = (httpx2.HTTPStatusError,)
        REQUEST_ERROR = (httpx2.RequestError,)
        TIMEOUT_EXCEPTION = (httpx2.TimeoutException,)
        STREAM_CLOSED = (httpx2.StreamClosed,)
        RESPONSE_NOT_READ = (httpx2.ResponseNotRead,)


__all__ = [
    'HTTP_STATUS_ERROR',
    'REQUEST_ERROR',
    'RESPONSE_NOT_READ',
    'STREAM_CLOSED',
    'TIMEOUT_EXCEPTION',
    'AsyncClient',
    'HTTPStatusError',
    'Request',
    'Response',
    'httpx_lib',
]
