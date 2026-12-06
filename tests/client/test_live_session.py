import asyncio

from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import AsyncMock

import pytest

from a2a import plugins
from a2a.client.base_client import BaseClient
from a2a.client.client import ClientCallContext, ClientConfig
from a2a.client.errors import A2AClientError
from a2a.client.live_session import LiveSession
from a2a.client.transports import LiveStream
from a2a.client.transports.base import ClientTransport
from a2a.plugins import ClientRequest, ClientResponse
from a2a.types.a2a_pb2 import (
    AgentCapabilities,
    AgentCard,
    Message,
    Part,
    Role,
    SendMessageRequest,
    StreamError,
    StreamRequest,
    StreamResponse,
    SubscribeToTaskRequest,
    Task,
)


class FakeStream(LiveStream):
    def __init__(self, responses: list[StreamResponse]) -> None:
        self.first: StreamRequest | None = None
        self.context: ClientCallContext | None = None
        self.sent: list[StreamRequest] = []
        self.done = False
        self.closed = False
        self._responses = responses

    async def send(self, request: StreamRequest) -> None:
        self.sent.append(request)

    async def done_sending(self) -> None:
        self.done = True

    async def responses(self) -> AsyncIterator[StreamResponse]:
        for response in self._responses:
            yield response

    async def close(self) -> None:
        self.closed = True


def _transport(stream: FakeStream) -> AsyncMock:
    transport = AsyncMock(spec=ClientTransport)

    async def open_stream(
        request: StreamRequest, *, context: ClientCallContext | None = None
    ) -> LiveStream:
        stream.first = request
        stream.context = context
        return stream

    transport.send_live_message = open_stream
    return transport


def _client(
    transport: AsyncMock,
    *,
    streaming: bool = True,
    plugin: plugins.ClientPlugin | None = None,
) -> BaseClient:
    return BaseClient(
        AgentCard(capabilities=AgentCapabilities(streaming=True)),
        ClientConfig(streaming=streaming),
        transport,
        plugins=plugins.sequential(plugin) if plugin else None,
    )


def _send(text: str) -> SendMessageRequest:
    return SendMessageRequest(
        message=Message(
            role=Role.ROLE_USER, message_id=text, parts=[Part(text=text)]
        )
    )


RESPONSES = [
    StreamResponse(task=Task(id='t-1')),
    StreamResponse(error=StreamError(code='UNAVAILABLE', reference_id='b')),
]


@pytest.mark.asyncio
async def test_session_sends_messages_and_yields_responses() -> None:
    stream = FakeStream(RESPONSES)

    async with await _client(_transport(stream)).send_live_message(
        _send('a')
    ) as session:
        await session.send(_send('b'))
        await session.done_sending()
        responses = [r async for r in session]

    assert stream.first is not None
    assert stream.first.request.message == _send('a').message
    assert [r.request.message for r in stream.sent] == [_send('b').message]
    assert stream.done
    assert stream.closed
    assert responses == RESPONSES


@pytest.mark.asyncio
async def test_session_can_be_used_without_context_manager() -> None:
    stream = FakeStream(RESPONSES)
    session = await _client(_transport(stream)).send_live_message(
        SubscribeToTaskRequest(id='t-1')
    )
    assert stream.first == StreamRequest(
        subscribe=SubscribeToTaskRequest(id='t-1')
    )

    responses = [r async for r in session]
    await session.close()
    assert responses == RESPONSES


@pytest.mark.asyncio
async def test_streaming_off_raises_before_connecting() -> None:
    stream = FakeStream([])

    with pytest.raises(NotImplementedError):
        await _client(_transport(stream), streaming=False).send_live_message(
            _send('a')
        )

    assert stream.first is None


@pytest.mark.asyncio
async def test_transports_without_live_streams_refuse_to_open() -> None:
    transport = AsyncMock(spec=ClientTransport)

    with pytest.raises(NotImplementedError, match='gRPC'):
        await ClientTransport.send_live_message(transport, StreamRequest())


class _Recorder(plugins.ClientPlugin):
    def __init__(self, *, inject_header: bool = False) -> None:
        self.calls: list[tuple[str, Any]] = []
        self.errors: list[BaseException | None] = []
        self._inject_header = inject_header

    async def before_client_request(self, request: ClientRequest) -> None:
        if self._inject_header:
            request.context.service_parameters = {'x-auth': 'k'}
        self.calls.append(('before', request.method))

    async def after_client_request(self, response: ClientResponse) -> None:
        self.calls.append(('after', response.payload))
        self.errors.append(response.error)


@pytest.mark.asyncio
async def test_plugins_run_around_the_stream() -> None:
    stream = FakeStream(RESPONSES)
    recorder = _Recorder(inject_header=True)
    client = _client(_transport(stream), plugin=recorder)

    async with await client.send_live_message(_send('a')) as session:
        responses = [r async for r in session]

    assert stream.context is not None
    assert stream.context.service_parameters == {'x-auth': 'k'}
    assert responses == RESPONSES
    assert recorder.calls == [
        ('before', 'send_live_message'),
        ('after', RESPONSES[0]),
        ('after', RESPONSES[1]),
        ('after', None),
    ]


@pytest.mark.asyncio
async def test_cancelled_live_stream_runs_final_plugin_with_error() -> None:
    recorder = _Recorder()
    client = _client(_transport(BlockingStream()), plugin=recorder)
    session = await client.send_live_message(_send('a'))

    async def read() -> None:
        async for _ in session:
            pass

    reader = asyncio.create_task(read())
    await asyncio.sleep(0.01)
    reader.cancel()
    with pytest.raises(asyncio.CancelledError):
        await reader
    await session.close()

    assert recorder.calls == [
        ('before', 'send_live_message'),
        ('after', None),
    ]
    assert isinstance(recorder.errors[-1], asyncio.CancelledError)


@pytest.mark.asyncio
async def test_live_session_directly_constructible_from_live_stream() -> None:
    stream = FakeStream(RESPONSES)
    async with LiveSession(stream) as session:
        await session.send(_send('b'))
        responses = [r async for r in session]
    assert responses == RESPONSES
    assert stream.closed


@pytest.mark.asyncio
async def test_closed_session_refuses_send_and_runs_final_plugin_on_early_break() -> (
    None
):
    recorder = _Recorder()
    stream = FakeStream(RESPONSES)
    client = _client(_transport(stream), plugin=recorder)

    async with await client.send_live_message(_send('a')) as session:
        async for response in session:
            assert response == RESPONSES[0]
            break

    with pytest.raises(A2AClientError, match='closed'):
        await session.send(_send('after-close'))

    assert recorder.calls == [
        ('before', 'send_live_message'),
        ('after', RESPONSES[0]),
        ('after', None),
    ]


@pytest.mark.asyncio
async def test_follow_up_live_send_does_not_repeat_push_config_or_polling() -> (
    None
):
    from a2a.types.a2a_pb2 import TaskPushNotificationConfig

    stream = FakeStream([])
    client = BaseClient(
        AgentCard(capabilities=AgentCapabilities(streaming=True)),
        ClientConfig(
            streaming=True,
            polling=True,
            push_notification_config=TaskPushNotificationConfig(
                url='https://example.com/hook'
            ),
        ),
        _transport(stream),
    )
    async with await client.send_live_message(_send('a')) as session:
        await session.send(_send('b'))

    assert stream.first is not None
    assert stream.first.request.configuration.HasField(
        'task_push_notification_config'
    )
    assert stream.first.request.configuration.return_immediately is False
    assert not stream.sent[0].request.configuration.HasField(
        'task_push_notification_config'
    )
    assert stream.sent[0].request.configuration.return_immediately is False


@pytest.mark.asyncio
async def test_session_skips_unrecognized_stream_response_payload() -> None:
    stream = FakeStream([StreamResponse(), RESPONSES[0]])
    async with await _client(_transport(stream)).send_live_message(
        _send('a')
    ) as session:
        responses = [r async for r in session]
    assert responses == [RESPONSES[0]]


@pytest.mark.asyncio
async def test_closing_before_reading_still_ends_the_plugin_call() -> None:
    recorder = _Recorder()
    client = _client(_transport(FakeStream(RESPONSES)), plugin=recorder)

    async with await client.send_live_message(_send('a')):
        pass

    assert recorder.calls == [
        ('before', 'send_live_message'),
        ('after', None),
    ]


class BlockingStream(FakeStream):
    """A stream whose read waits until close() is called."""

    def __init__(self) -> None:
        super().__init__([])
        self._closed = asyncio.Event()

    async def responses(self) -> AsyncIterator[StreamResponse]:
        await self._closed.wait()
        return
        yield

    async def close(self) -> None:
        self.closed = True
        self._closed.set()


@pytest.mark.asyncio
async def test_close_ends_a_reader_in_another_task() -> None:
    session = await _client(_transport(BlockingStream())).send_live_message(
        _send('a')
    )
    reader = asyncio.create_task(_read_all(session))
    await asyncio.sleep(0.01)

    await session.close()

    assert await asyncio.wait_for(reader, 1) == []


async def _read_all(session) -> list:  # noqa: ANN001
    return [r async for r in session]


@pytest.mark.asyncio
async def test_early_break_closes_transport_responses_generator() -> None:
    """PR 2B S4: breaking out of LiveSession closes the underlying transport generator."""
    gen_closed = False

    class TrackingStream(FakeStream):
        async def responses(self) -> AsyncIterator[StreamResponse]:
            nonlocal gen_closed
            try:
                for response in self._responses:
                    yield response
            finally:
                gen_closed = True

    stream = TrackingStream(RESPONSES)
    async with await _client(_transport(stream)).send_live_message(
        _send('a')
    ) as session:
        async for _ in session:
            break
    assert gen_closed is True


@pytest.mark.asyncio
async def test_live_session_tracks_task_and_context_ids() -> None:
    """LiveSession exposes task_id and context_id once observed on the stream."""
    responses = [
        StreamResponse(task=Task(id='t-42', context_id='c-99')),
    ]
    async with await _client(
        _transport(FakeStream(responses))
    ).send_live_message(_send('a')) as session:
        assert session.task_id is None
        assert session.context_id is None
        _ = [r async for r in session]
        assert session.task_id == 't-42'
        assert session.context_id == 'c-99'


@pytest.mark.asyncio
async def test_grpc_unimplemented_maps_to_unsupported_operation_error() -> None:
    """PR 2B S5: bare gRPC UNIMPLEMENTED maps to UnsupportedOperationError."""
    import grpc

    from a2a.client.transports.grpc import _map_grpc_error
    from a2a.utils.errors import UnsupportedOperationError

    err = grpc.aio.AioRpcError(
        code=grpc.StatusCode.UNIMPLEMENTED,
        initial_metadata=grpc.aio.Metadata(),
        trailing_metadata=grpc.aio.Metadata(),
        details='Method not found',
    )
    with pytest.raises(UnsupportedOperationError, match='Method not found'):
        _map_grpc_error(err)


@pytest.mark.skipif(
    __import__('sys').version_info < (3, 11),
    reason='Python 3.10 does not expose Task.cancelling()',
)
@pytest.mark.asyncio
async def test_grpc_live_stream_caller_cancel_propagates_cancelled_error() -> (
    None
):
    """PR 2B S2: cancelling a task awaiting send() propagates CancelledError even after close()."""
    from a2a.client.transports.grpc import _GrpcLiveStream

    writing = asyncio.Event()

    class BlockingCall:
        async def write(self, _req: object) -> None:
            writing.set()
            await asyncio.sleep(10)

        def cancel(self) -> bool:
            return True

    stream = _GrpcLiveStream(BlockingCall())
    sender = asyncio.create_task(stream.send(StreamRequest()))
    await writing.wait()
    await stream.close()
    sender.cancel()

    with pytest.raises(asyncio.CancelledError):
        await sender


@pytest.mark.asyncio
async def test_open_failure_and_cancel_run_final_plugin_with_error() -> None:
    """_open_live invokes after_client_request with error on failure or cancellation."""
    for exc in (RuntimeError('boom'), asyncio.CancelledError()):
        recorder = _Recorder()
        transport = AsyncMock(spec=ClientTransport)
        transport.send_live_message = AsyncMock(side_effect=exc)
        client = _client(transport, plugin=recorder)

        with pytest.raises(type(exc)):
            await client.send_live_message(_send('a'))

        assert recorder.calls == [
            ('before', 'send_live_message'),
            ('after', None),
        ]
        assert isinstance(recorder.errors[-1], type(exc))
