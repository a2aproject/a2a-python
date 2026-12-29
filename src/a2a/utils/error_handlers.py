import functools
import inspect
import logging

from collections.abc import AsyncGenerator, Awaitable, Callable, Coroutine
from contextlib import aclosing
from http import HTTPStatus
from typing import TYPE_CHECKING, Any


if TYPE_CHECKING:
    from starlette.exceptions import HTTPException
    from starlette.responses import JSONResponse, Response
else:
    try:
        from starlette.exceptions import HTTPException
        from starlette.responses import JSONResponse, Response
    except ImportError:
        HTTPException = ()  # isinstance() needs a type or a tuple of types
        JSONResponse = Any
        Response = Any


from google.protobuf.json_format import MessageToDict, ParseError

from a2a.utils.errors import (
    A2A_ERROR_MAPPING,
    A2A_ERROR_REASONS,
    A2AError,
    ErrorMapping,
    InternalError,
    InvalidParamsError,
)
from a2a.utils.proto_utils import validation_errors_to_bad_request


logger = logging.getLogger(__name__)


ERROR_INFO_TYPE = 'type.googleapis.com/google.rpc.ErrorInfo'
BAD_REQUEST_TYPE = 'type.googleapis.com/google.rpc.BadRequest'
A2A_DOMAIN = 'a2a-protocol.org'
JSON_MEDIA_TYPE = 'application/json'

# The HTTP mapping of google/rpc/code.proto. Other codes are INVALID_ARGUMENT
# below 500 and INTERNAL from there on.
_HTTP_TO_GRPC_STATUS: dict[int, str] = {
    HTTPStatus.UNAUTHORIZED: 'UNAUTHENTICATED',
    HTTPStatus.FORBIDDEN: 'PERMISSION_DENIED',
    HTTPStatus.NOT_FOUND: 'NOT_FOUND',
    HTTPStatus.TOO_MANY_REQUESTS: 'RESOURCE_EXHAUSTED',
    HTTPStatus.NOT_IMPLEMENTED: 'UNIMPLEMENTED',
    HTTPStatus.SERVICE_UNAVAILABLE: 'UNAVAILABLE',
    HTTPStatus.GATEWAY_TIMEOUT: 'DEADLINE_EXCEEDED',
}


def _error_info(
    reason: str, metadata: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Build a single ``google.rpc.ErrorInfo`` typed-detail object."""
    return {
        '@type': ERROR_INFO_TYPE,
        'reason': reason,
        'domain': A2A_DOMAIN,
        'metadata': metadata if metadata is not None else {},
    }


def build_error_details(error: A2AError) -> list[dict[str, Any]]:
    """Build the typed-details array for an :class:`A2AError`.

    Always emits a leading ``google.rpc.ErrorInfo`` carrying the A2A reason
    and ``error.data`` as ``metadata``. For `InvalidParamsError` whose ``data``
    contains an ``errors`` list of validation details, also appends
    a ``google.rpc.BadRequest`` so all transports surface field-level
    violations identically.
    """
    reason = A2A_ERROR_REASONS.get(type(error), 'UNKNOWN_ERROR')
    metadata = error.data if isinstance(error.data, dict) else {}
    details: list[dict[str, Any]] = [_error_info(reason, metadata)]

    if (
        isinstance(error, InvalidParamsError)
        and isinstance(error.data, dict)
        and error.data.get('errors')
    ):
        bad_request_dict = MessageToDict(
            validation_errors_to_bad_request(error.data['errors']),
            preserving_proto_field_name=False,
        )
        details.append(
            {
                '@type': BAD_REQUEST_TYPE,
                'fieldViolations': bad_request_dict.get('fieldViolations', []),
            }
        )

    return details


def _build_error_payload(
    code: int,
    status: str,
    message: str,
    details: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Helper function to build the JSON error payload."""
    payload: dict[str, Any] = {
        'code': code,
        'status': status,
        'message': message,
    }
    if details:
        payload['details'] = details
    return {'error': payload}


def build_rest_error_payload(error: Exception) -> dict[str, Any]:
    """Build a REST error payload dict from an exception.

    Returns:
        A dict with the error payload in the standard REST error format.
    """
    if isinstance(error, A2AError):
        mapping = A2A_ERROR_MAPPING.get(
            type(error), ErrorMapping(500, 'INTERNAL', 'INTERNAL_ERROR')
        )
        # SECURITY WARNING: Data attached to A2AError.data is serialized
        # unaltered and exposed publicly to the client in the REST API
        # response (as ErrorInfo.metadata).
        return _build_error_payload(
            code=mapping.http_code,
            status=mapping.grpc_status,
            message=getattr(error, 'message', str(error)),
            details=build_error_details(error),
        )
    if isinstance(error, ParseError):
        return _build_error_payload(
            code=400,
            status='INVALID_ARGUMENT',
            message=str(error),
            details=[_error_info('INVALID_REQUEST')],
        )
    if isinstance(error, HTTPException):
        code = error.status_code
        return _build_error_payload(
            code=code,
            status=_HTTP_TO_GRPC_STATUS.get(
                code,
                'INVALID_ARGUMENT'
                if code < HTTPStatus.INTERNAL_SERVER_ERROR
                else 'INTERNAL',
            ),
            message=str(error.detail),
            # JSON-RPC reports an oversized body as InvalidRequestError too.
            details=[_error_info('INVALID_REQUEST')]
            if code == HTTPStatus.REQUEST_ENTITY_TOO_LARGE
            else None,
        )
    return _build_error_payload(
        code=500,
        status='INTERNAL',
        message='unknown exception',
    )


def _create_error_response(
    error: Exception, media_type: str = JSON_MEDIA_TYPE
) -> Response:
    """Helper function to create a JSONResponse for an error."""
    headers = None
    if isinstance(error, A2AError):
        log_level = (
            logging.ERROR
            if isinstance(error, InternalError)
            else logging.WARNING
        )
        logger.log(
            log_level,
            "Request error: Code=%s, Message='%s'%s",
            getattr(error, 'code', 'N/A'),
            getattr(error, 'message', str(error)),
            f', Data={error.data}' if error.data else '',
        )
    elif isinstance(error, ParseError):
        logger.warning('Parse error: %s', str(error))
    elif isinstance(error, HTTPException):
        logger.warning('HTTP error: %s', error)
        headers = error.headers
    else:
        logger.exception('Unknown error occurred')

    payload = build_rest_error_payload(error)
    # Extract HTTP status code from the payload
    http_code = payload.get('error', {}).get('code', 500)
    return JSONResponse(
        content=payload,
        status_code=http_code,
        headers=headers,
        media_type=media_type,
    )


def rest_error_handler(
    func: Callable[..., Awaitable[Response]] | None = None,
    *,
    media_type: str = JSON_MEDIA_TYPE,
) -> Callable:
    """Decorator to catch A2AError and map it to an appropriate JSONResponse.

    Use it as ``@rest_error_handler``, or as
    ``@rest_error_handler(media_type=...)`` to set the error Content-Type.

    Args:
        func: The handler to wrap. None when called with arguments only.
        media_type: The Content-Type of the error response.

    Returns:
        The wrapped handler, or a partial decorator if ``func`` is None.
    """
    if func is None:
        return functools.partial(rest_error_handler, media_type=media_type)

    @functools.wraps(func)
    async def wrapper(*args: Any, **kwargs: Any) -> Response:
        try:
            return await func(*args, **kwargs)
        except Exception as error:  # noqa: BLE001
            return _create_error_response(error, media_type)

    return wrapper


def rest_stream_error_handler(
    func: Callable[..., Coroutine[Any, Any, Any]] | None = None,
    *,
    media_type: str = JSON_MEDIA_TYPE,
) -> Callable:
    """Decorator to catch A2AError for a streaming method. Maps synchronous errors to JSONResponse and logs streaming errors.

    Use it as ``@rest_stream_error_handler``, or as
    ``@rest_stream_error_handler(media_type=...)`` to set the error
    Content-Type.

    Args:
        func: The handler to wrap. None when called with arguments only.
        media_type: The Content-Type of a synchronous error response.

    Returns:
        The wrapped handler, or a partial decorator if ``func`` is None.
    """
    if func is None:
        return functools.partial(
            rest_stream_error_handler, media_type=media_type
        )

    def _log_error(error: Exception) -> None:
        if isinstance(error, A2AError):
            log_level = (
                logging.ERROR
                if isinstance(error, InternalError)
                else logging.WARNING
            )
            logger.log(
                log_level,
                "Request error: Code=%s, Message='%s'%s",
                getattr(error, 'code', 'N/A'),
                getattr(error, 'message', str(error)),
                f', Data={error.data}' if error.data else '',
            )
        else:
            logger.exception('Unknown streaming error occurred')

    @functools.wraps(func)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            response = await func(*args, **kwargs)

            # If the response has an async generator body (like EventSourceResponse),
            # we must wrap it to catch errors that occur during stream execution.
            if hasattr(response, 'body_iterator') and inspect.isasyncgen(
                response.body_iterator
            ):
                original_iterator = response.body_iterator

                async def error_catching_iterator() -> AsyncGenerator[
                    Any, None
                ]:
                    try:
                        async with aclosing(original_iterator) as events:
                            async for item in events:
                                yield item
                    except Exception as stream_error:
                        _log_error(stream_error)
                        raise stream_error

                response.body_iterator = error_catching_iterator()

        except Exception as e:  # noqa: BLE001
            return _create_error_response(e, media_type)
        else:
            return response

    return wrapper
