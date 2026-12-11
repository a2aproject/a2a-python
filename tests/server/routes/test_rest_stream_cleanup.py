"""REST SSE dispatch must close each layer of its producer stream promptly."""

import asyncio

from collections.abc import AsyncGenerator, AsyncIterator
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from a2a.server.context import ServerCallContext
from a2a.server.request_handlers.request_handler import RequestHandler
from a2a.server.routes.rest_dispatcher import RestDispatcher
from a2a.types.a2a_pb2 import Task
from starlette.requests import Request
from starlette.types import Message, Scope


def _request() -> Request:
    return Request(
        {
            'type': 'http',
            'method': 'POST',
            'path': '/',
            'headers': [(b'a2a-version', b'1.0')],
            'path_params': {'id': 'task'},
        },
        receive=AsyncMock(
            return_value={
                'type': 'http.request',
                'body': b'{}',
                'more_body': False,
            }
        ),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize('endpoint', ['message', 'subscribe'])
@pytest.mark.parametrize(
    'disconnect', ['aclose', 'asgi', 'send-error', 'before-body']
)
async def test_rest_stream_closes_handler_on_disconnect(
    endpoint: str, disconnect: str
) -> None:
    closed = asyncio.Event()

    async def events() -> AsyncGenerator[Task, None]:
        try:
            yield Task(id='first')
            yield Task(id='second')
        finally:
            closed.set()

    # Retain the producer so garbage collection cannot satisfy the assertion.
    stream = events()
    handler = MagicMock(spec=RequestHandler)
    handler.on_message_send_stream.return_value = stream
    handler.on_subscribe_to_task.return_value = stream
    dispatcher = RestDispatcher(handler)
    request = _request()
    if endpoint == 'message':
        response = await dispatcher.on_message_send_stream(request)
    else:
        response = await dispatcher.on_subscribe_to_task(request)

    if disconnect == 'aclose':
        await anext(response.body_iterator)
        assert not closed.is_set()
        await response.body_iterator.aclose()
    else:
        frame_sent = asyncio.Event()

        async def receive() -> Message:
            await frame_sent.wait()
            return {'type': 'http.disconnect'}

        async def send(message: Message) -> None:
            if disconnect == 'before-body':
                raise ConnectionError('Disconnected before response headers')
            if message['type'] == 'http.response.body' and message.get('body'):
                if disconnect == 'send-error':
                    raise ConnectionError('Disconnected during send')
                frame_sent.set()
                await asyncio.Event().wait()

        scope: Scope = {'type': 'http', 'method': 'POST', 'path': '/'}
        if disconnect in ('send-error', 'before-body'):
            with pytest.raises(ConnectionError):
                await asyncio.wait_for(
                    response(scope, receive, send), timeout=1
                )
        else:
            await asyncio.wait_for(response(scope, receive, send), timeout=1)

    assert closed.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize('invalid_first', [True, False])
async def test_rest_stream_closes_on_serialization_error(
    invalid_first: bool,
) -> None:
    closed = asyncio.Event()

    async def events(
        context: ServerCallContext,
    ) -> AsyncGenerator[dict[str, Any], None]:
        try:
            if not invalid_first:
                yield {'message': 'first'}
            yield {'invalid': object()}
            yield {'unreachable': True}
        finally:
            closed.set()

    stream = events(ServerCallContext())
    response = await RestDispatcher(MagicMock())._handle_streaming(
        _request(), lambda context: stream
    )
    if invalid_first:
        with pytest.raises(TypeError):
            await anext(response.body_iterator)
    else:
        await anext(response.body_iterator)
        error = await anext(response.body_iterator)
        assert error.event == 'error'
        await response.body_iterator.aclose()
    assert closed.is_set()


@pytest.mark.asyncio
async def test_rest_stream_supports_iterator_without_aclose() -> None:
    class Events:
        def __init__(self) -> None:
            self.remaining = 2

        def __aiter__(self) -> AsyncIterator[dict[str, int]]:
            return self

        async def __anext__(self) -> dict[str, int]:
            if not self.remaining:
                raise StopAsyncIteration
            self.remaining -= 1
            return {'remaining': self.remaining}

    response = await RestDispatcher(MagicMock())._handle_streaming(
        _request(), lambda context: Events()
    )
    chunks = [chunk async for chunk in response.body_iterator]
    assert len(chunks) == 2


@pytest.mark.asyncio
async def test_rest_stream_closes_when_response_construction_fails() -> None:
    closed = asyncio.Event()

    async def events() -> AsyncGenerator[dict[str, str], None]:
        try:
            yield {'message': 'first'}
        finally:
            closed.set()

    stream = events()
    dispatcher = RestDispatcher(MagicMock(), shutdown_grace_period=-1)
    with pytest.raises(ValueError, match='shutdown_grace_period'):
        await dispatcher._handle_streaming(_request(), lambda context: stream)
    assert closed.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize('outcome', ['empty', 'error', 'cancel', 'exhausted'])
async def test_rest_stream_closes_iterator_for_each_exit(outcome: str) -> None:
    started = asyncio.Event()

    class Events:
        def __init__(self) -> None:
            self.close_count = 0
            self.remaining = 2

        def __aiter__(self) -> AsyncIterator[dict[str, int]]:
            return self

        async def __anext__(self) -> dict[str, int]:
            started.set()
            if outcome == 'empty' or not self.remaining:
                raise StopAsyncIteration
            if outcome == 'error':
                raise ValueError('Failed before the first event')
            if outcome == 'cancel':
                await asyncio.Event().wait()
            self.remaining -= 1
            return {'remaining': self.remaining}

        async def aclose(self) -> None:
            self.close_count += 1

    stream = Events()
    pending = asyncio.create_task(
        RestDispatcher(MagicMock())._handle_streaming(
            _request(), lambda context: stream
        )
    )
    if outcome == 'cancel':
        await started.wait()
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
    elif outcome == 'error':
        with pytest.raises(ValueError, match='Failed before the first event'):
            await pending
    else:
        response = await pending
        chunks = [chunk async for chunk in response.body_iterator]
        assert len(chunks) == (0 if outcome == 'empty' else 2)
    assert stream.close_count == 1
