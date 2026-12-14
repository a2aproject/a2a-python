"""Tests for a2a.utils.error_handlers module."""

import asyncio
import logging

from collections.abc import AsyncGenerator
from unittest.mock import patch

import pytest

from a2a.server.request_handlers.response_helpers import build_error_response
from a2a.server.routes.common import create_event_source_response
from a2a.types import (
    InternalError,
)
from a2a.types.a2a_pb2 import Message, SendMessageRequest
from a2a.utils.error_handlers import (
    build_rest_error_payload,
    rest_error_handler,
    rest_stream_error_handler,
)
from a2a.utils.errors import (
    InvalidParamsError,
    InvalidRequestError,
)
from a2a.utils.proto_utils import validate_proto_required_fields
from google.protobuf import any_pb2
from google.protobuf.json_format import ParseDict


class MockJSONResponse:
    def __init__(self, content, status_code, media_type=None):
        self.content = content
        self.status_code = status_code
        self.media_type = media_type


class MockEventSourceResponse:
    def __init__(self, body_iterator):
        self.body_iterator = body_iterator


@pytest.mark.asyncio
async def test_rest_error_handler_server_error():
    """Test rest_error_handler with A2AError."""
    error = InvalidRequestError(message='Bad request')

    @rest_error_handler
    async def failing_func():
        raise error

    with patch('a2a.utils.error_handlers.JSONResponse', MockJSONResponse):
        result = await failing_func()

    assert isinstance(result, MockJSONResponse)
    assert result.status_code == 400
    assert result.media_type == 'application/json'
    assert result.content == {
        'error': {
            'code': 400,
            'status': 'INVALID_ARGUMENT',
            'message': 'Bad request',
            'details': [
                {
                    '@type': 'type.googleapis.com/google.rpc.ErrorInfo',
                    'reason': 'INVALID_REQUEST',
                    'domain': 'a2a-protocol.org',
                    'metadata': {},
                }
            ],
        }
    }


@pytest.mark.asyncio
async def test_rest_error_handler_unknown_exception():
    """Test rest_error_handler with unknown exception."""

    @rest_error_handler
    async def failing_func():
        raise ValueError('Unexpected error')

    with patch('a2a.utils.error_handlers.JSONResponse', MockJSONResponse):
        result = await failing_func()

    assert isinstance(result, MockJSONResponse)
    assert result.status_code == 500
    assert result.media_type == 'application/json'
    assert result.content == {
        'error': {
            'code': 500,
            'status': 'INTERNAL',
            'message': 'unknown exception',
        }
    }


@pytest.mark.asyncio
async def test_rest_stream_error_handler_server_error():
    """Test rest_stream_error_handler with A2AError."""
    error = InternalError(message='Internal server error')

    @rest_stream_error_handler
    async def failing_stream():
        raise error

    response = await failing_stream()

    assert response.status_code == 500


@pytest.mark.asyncio
async def test_rest_stream_error_handler_reraises_exception():
    """Test rest_stream_error_handler catches other exceptions and returns JSONResponse."""

    @rest_stream_error_handler
    async def failing_stream():
        raise RuntimeError('Stream failed')

    response = await failing_stream()
    assert response.status_code == 500


@pytest.mark.asyncio
async def test_rest_error_handler_success():
    """Test rest_error_handler on success."""

    @rest_error_handler
    async def successful_func():
        return 'success'

    result = await successful_func()
    assert result == 'success'


@pytest.mark.asyncio
async def test_rest_stream_error_handler_generator_error(caplog):
    """Test rest_stream_error_handler catches error during async generation after first success."""
    error = InternalError(message='Stream error during generation')

    async def failing_generator():
        yield 'success chunk 1'
        raise error

    @rest_stream_error_handler
    async def successful_prep_failing_stream():
        return MockEventSourceResponse(failing_generator())

    response = await successful_prep_failing_stream()

    # Assert it returns successfully
    assert isinstance(response, MockEventSourceResponse)

    # Now consume the stream
    chunks = []
    with (
        caplog.at_level(logging.ERROR),
        pytest.raises(InternalError) as exc_info,
    ):
        async for chunk in response.body_iterator:
            chunks.append(chunk)  # noqa: PERF401
    assert chunks == ['success chunk 1']
    assert exc_info.value == error


@pytest.mark.asyncio
async def test_rest_stream_error_handler_generator_unknown_error(caplog):
    """Test rest_stream_error_handler catches unknown error during async generation."""

    async def failing_generator():
        yield 'success chunk 1'
        raise RuntimeError('Unknown stream failure')

    @rest_stream_error_handler
    async def successful_prep_failing_stream():
        return MockEventSourceResponse(failing_generator())

    response = await successful_prep_failing_stream()

    chunks = []
    with (
        caplog.at_level(logging.ERROR),
        pytest.raises(RuntimeError, match='Unknown stream failure'),
    ):
        async for chunk in response.body_iterator:
            chunks.append(chunk)  # noqa: PERF401
    assert chunks == ['success chunk 1']
    assert 'Unknown streaming error occurred' in caplog.text


@pytest.mark.asyncio
async def test_rest_stream_error_handler_success():
    """Test rest_stream_error_handler on success."""

    @rest_stream_error_handler
    async def successful_stream():
        return 'success_stream'

    result = await successful_stream()
    assert result == 'success_stream'


def test_build_rest_error_payload_invalid_params_includes_bad_request():
    """REST error payload for InvalidParamsError with validation errors must
    include both an ErrorInfo and a BadRequest typed-detail entry, matching
    the gRPC Status.details shape (see a2aproject/A2A#1627)."""
    error = InvalidParamsError(
        message='Validation failed',
        data={
            'errors': [
                {'field': 'message.parts', 'message': 'At least one required'},
                {'field': 'message.role', 'message': 'Unknown role'},
            ]
        },
    )

    payload = build_rest_error_payload(error)

    assert payload['error']['code'] == 400
    assert payload['error']['status'] == 'INVALID_ARGUMENT'
    assert payload['error']['message'] == 'Validation failed'

    details = payload['error']['details']
    assert len(details) == 2

    error_info, bad_request = details
    assert error_info == {
        '@type': 'type.googleapis.com/google.rpc.ErrorInfo',
        'reason': 'INVALID_PARAMS',
        'domain': 'a2a-protocol.org',
        'metadata': {},
    }
    assert bad_request == {
        '@type': 'type.googleapis.com/google.rpc.BadRequest',
        'fieldViolations': [
            {
                'field': 'message.parts',
                'description': 'At least one required',
            },
            {'field': 'message.role', 'description': 'Unknown role'},
        ],
    }


def test_build_rest_error_payload_invalid_params_no_validation_errors():
    """InvalidParamsError without ``data['errors']`` must not append a
    BadRequest entry — only the canonical ErrorInfo."""
    error = InvalidParamsError(message='Bad params')
    payload = build_rest_error_payload(error)
    assert len(payload['error']['details']) == 1
    assert payload['error']['details'][0]['@type'] == (
        'type.googleapis.com/google.rpc.ErrorInfo'
    )


@pytest.mark.asyncio
async def test_rest_stream_error_handler_closes_underlying_generator_on_aclose() -> (
    None
):
    """Closing the wrapped body_iterator closes the underlying async generator."""
    closed = False

    async def inner_generator() -> AsyncGenerator[str, None]:
        nonlocal closed
        try:
            yield 'chunk 1'
            yield 'chunk 2'
        finally:
            closed = True

    @rest_stream_error_handler
    async def streaming_endpoint() -> MockEventSourceResponse:
        return MockEventSourceResponse(inner_generator())

    response = await streaming_endpoint()
    first = await anext(response.body_iterator)
    assert first == 'chunk 1'
    assert not closed

    await response.body_iterator.aclose()
    assert closed


@pytest.mark.asyncio
async def test_rest_stream_error_handler_event_source_disconnect_closes_inner_generator(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Disconnecting an EventSourceResponse closes the wrapped SSE generator."""
    closed = False
    first_chunk_sent = asyncio.Event()
    send_gate = asyncio.Event()

    async def inner_generator() -> AsyncGenerator[dict[str, str], None]:
        nonlocal closed
        try:
            yield {'data': 'chunk 1'}
            yield {'data': 'chunk 2'}
        finally:
            closed = True

    @rest_stream_error_handler
    async def streaming_endpoint() -> object:
        return create_event_source_response(inner_generator())

    response = await streaming_endpoint()

    async def consume_like_event_source() -> None:
        try:
            async for _ in response.body_iterator:
                first_chunk_sent.set()
                await send_gate.wait()
        finally:
            await response.body_iterator.aclose()

    with caplog.at_level(logging.ERROR):
        task = asyncio.create_task(consume_like_event_source())
        await first_chunk_sent.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert task.cancelled()
    assert closed
    assert 'Unknown streaming error occurred' not in caplog.text


def test_validation_error_details_are_valid_protojson_any() -> None:
    """Every detail must parse as a ProtoJSON ``Any``: ``ErrorInfo.metadata``
    is ``map<string, string>``, so validation errors must not be in it."""
    with pytest.raises(InvalidParamsError) as exc_info:
        validate_proto_required_fields(SendMessageRequest(message=Message()))
    error = exc_info.value

    rest_details = build_rest_error_payload(error)['error']['details']
    jsonrpc_details = build_error_response('req-1', error)['error']['data']

    for detail in [*rest_details, *jsonrpc_details]:
        ParseDict(detail, any_pb2.Any())


def test_build_rest_error_payload_encodes_non_string_metadata() -> None:
    """Non-string ``error.data`` values are JSON-encoded into metadata."""
    error = InternalError(data={'reason': 'boom', 'attempts': 3, 'ids': ['a']})

    error_info = build_rest_error_payload(error)['error']['details'][0]

    assert error_info['metadata'] == {
        'reason': 'boom',
        'attempts': '3',
        'ids': '["a"]',
    }
    ParseDict(error_info, any_pb2.Any())
