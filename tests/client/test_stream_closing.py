import json

from collections.abc import AsyncIterator
from unittest.mock import AsyncMock, MagicMock

import grpc
import pytest

from a2a import plugins
from a2a.client.base_client import BaseClient
from a2a.client.client import ClientConfig
from a2a.client.transports.base import ClientTransport
from a2a.client.transports.grpc import GrpcTransport
from a2a.client.transports.jsonrpc import JsonRpcTransport
from a2a.client.transports.rest import RestTransport
from a2a.client.transports.tenant_decorator import TenantTransportDecorator
from a2a.compat.v0_3 import a2a_v0_3_pb2
from a2a.compat.v0_3.grpc_transport import CompatGrpcTransport
from a2a.compat.v0_3.jsonrpc_transport import CompatJsonRpcTransport
from a2a.compat.v0_3.rest_transport import CompatRestTransport
from a2a.types.a2a_pb2 import (
    AgentCapabilities,
    AgentCard,
    AgentInterface,
    Message,
    Part,
    Role,
    SendMessageRequest,
    StreamResponse,
    SubscribeToTaskRequest,
    TaskState,
    TaskStatus,
    TaskStatusUpdateEvent,
)


def _card() -> AgentCard:
    return AgentCard(
        name='Remote',
        version='1.0',
        capabilities=AgentCapabilities(streaming=True),
        supported_interfaces=[
            AgentInterface(url='http://remote:9000', protocol_binding='JSONRPC')
        ],
    )


def _send_request() -> SendMessageRequest:
    return SendMessageRequest(
        message=Message(
            role=Role.ROLE_USER, message_id='m-1', parts=[Part(text='hi')]
        )
    )


def _status_event() -> StreamResponse:
    return StreamResponse(
        status_update=TaskStatusUpdateEvent(
            task_id='t-1',
            status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
        )
    )


def _message_event() -> StreamResponse:
    return StreamResponse(
        message=Message(
            role=Role.ROLE_AGENT,
            message_id='m-2',
            parts=[Part(text='done')],
        )
    )


def _make_sse_http_client(chunks: list[bytes]) -> tuple[MagicMock, MagicMock]:
    """Builds a mock AsyncClient whose streaming response records aclose()."""
    response = MagicMock()
    response.status_code = 200
    response.headers = {'content-type': 'text/event-stream'}
    response.raise_for_status = MagicMock()
    response.aclose = AsyncMock()

    async def aiter_bytes() -> AsyncIterator[bytes]:
        for chunk in chunks:
            yield chunk

    response.aiter_bytes = aiter_bytes

    http_client = MagicMock()
    http_client.is_closed = False
    http_client.build_request = MagicMock(return_value=MagicMock())
    http_client.send = AsyncMock(return_value=response)
    return http_client, response


@pytest.mark.parametrize('with_plugin', [False, True])
@pytest.mark.parametrize('method', ['send_message', 'subscribe'])
@pytest.mark.asyncio
async def test_base_client_early_aclose_closes_transport_stream(
    method: str, with_plugin: bool
) -> None:
    closed = False
    transport = AsyncMock(spec=ClientTransport)

    async def stream(request, *, context=None):
        nonlocal closed
        try:
            for _ in range(5):
                yield _status_event()
        finally:
            closed = True

    if method == 'send_message':
        transport.send_message_streaming = stream
    else:
        transport.subscribe = stream

    manager = (
        plugins.sequential(plugins.ClientPlugin())
        if with_plugin
        else plugins.PluginManager()
    )
    client = BaseClient(
        _card(), ClientConfig(streaming=True), transport, [], plugins=manager
    )

    events = (
        client.send_message(_send_request())
        if method == 'send_message'
        else client.subscribe(SubscribeToTaskRequest(id='t-1'))
    )
    await anext(events)
    assert not closed
    await events.aclose()
    assert closed


@pytest.mark.asyncio
async def test_base_client_message_early_return_closes_transport_stream() -> (
    None
):
    closed = False
    transport = AsyncMock(spec=ClientTransport)

    async def stream(request, *, context=None):
        nonlocal closed
        try:
            yield _message_event()
            yield _status_event()
        finally:
            closed = True

    transport.send_message_streaming = stream
    client = BaseClient(
        _card(),
        ClientConfig(streaming=True),
        transport,
        [],
        plugins=plugins.PluginManager(),
    )

    received = [e async for e in client.send_message(_send_request())]
    assert len(received) == 1
    assert received[0].HasField('message')
    assert closed


@pytest.mark.asyncio
async def test_base_client_accepts_async_iterator_without_aclose() -> None:
    class SimpleIterator:
        def __init__(self) -> None:
            self._items = iter([_status_event(), _status_event()])

        def __aiter__(self) -> 'SimpleIterator':
            return self

        async def __anext__(self) -> StreamResponse:
            try:
                return next(self._items)
            except StopIteration as e:
                raise StopAsyncIteration from e

    transport = AsyncMock(spec=ClientTransport)
    transport.send_message_streaming = lambda request, *, context=None: (
        SimpleIterator()
    )
    client = BaseClient(
        _card(),
        ClientConfig(streaming=True),
        transport,
        [],
        plugins=plugins.PluginManager(),
    )

    events = client.send_message(_send_request())
    await anext(events)
    await events.aclose()


@pytest.mark.parametrize('method', ['send_message', 'subscribe'])
@pytest.mark.asyncio
async def test_tenant_decorator_forwards_aclose(method: str) -> None:
    closed = False
    base = AsyncMock(spec=ClientTransport)

    async def stream(request, *, context=None):
        nonlocal closed
        try:
            for _ in range(5):
                yield _status_event()
        finally:
            closed = True

    if method == 'send_message':
        base.send_message_streaming = stream
    else:
        base.subscribe = stream

    decorated = TenantTransportDecorator(base, 'tenant-a')
    client = BaseClient(
        _card(),
        ClientConfig(streaming=True),
        decorated,
        [],
        plugins=plugins.PluginManager(),
    )
    events = (
        client.send_message(_send_request())
        if method == 'send_message'
        else client.subscribe(SubscribeToTaskRequest(id='t-1'))
    )
    await anext(events)
    assert not closed
    await events.aclose()
    assert closed


@pytest.mark.parametrize('method', ['send_message', 'subscribe'])
@pytest.mark.asyncio
async def test_jsonrpc_transport_early_close_closes_http_response(
    method: str,
) -> None:
    payload = json.dumps(
        {
            'jsonrpc': '2.0',
            'id': '1',
            'result': {
                'statusUpdate': {
                    'taskId': 't-1',
                    'status': {'state': 'TASK_STATE_WORKING'},
                }
            },
        }
    )
    chunk = f'data: {payload}\n\n'.encode()
    http_client, response = _make_sse_http_client([chunk, chunk])

    transport = JsonRpcTransport(http_client, _card(), 'http://remote:9000')
    client = BaseClient(
        _card(),
        ClientConfig(streaming=True),
        transport,
        [],
        plugins=plugins.PluginManager(),
    )
    events = (
        client.send_message(_send_request())
        if method == 'send_message'
        else client.subscribe(SubscribeToTaskRequest(id='t-1'))
    )
    await anext(events)
    response.aclose.assert_not_awaited()
    await events.aclose()
    response.aclose.assert_awaited_once()


@pytest.mark.parametrize('method', ['send_message', 'subscribe'])
@pytest.mark.asyncio
async def test_rest_transport_early_close_closes_http_response(
    method: str,
) -> None:
    payload = json.dumps(
        {
            'statusUpdate': {
                'taskId': 't-1',
                'status': {'state': 'TASK_STATE_WORKING'},
            }
        }
    )
    chunk = f'data: {payload}\n\n'.encode()
    http_client, response = _make_sse_http_client([chunk, chunk])

    transport = RestTransport(http_client, _card(), 'http://remote:9000')
    client = BaseClient(
        _card(),
        ClientConfig(streaming=True),
        transport,
        [],
        plugins=plugins.PluginManager(),
    )
    events = (
        client.send_message(_send_request())
        if method == 'send_message'
        else client.subscribe(SubscribeToTaskRequest(id='t-1'))
    )
    await anext(events)
    response.aclose.assert_not_awaited()
    await events.aclose()
    response.aclose.assert_awaited_once()


@pytest.mark.parametrize('method', ['send_message', 'subscribe'])
@pytest.mark.asyncio
async def test_compat_jsonrpc_transport_early_close_closes_http_response(
    method: str,
) -> None:
    payload = json.dumps(
        {
            'jsonrpc': '2.0',
            'id': '1',
            'result': {
                'kind': 'status-update',
                'taskId': 't-1',
                'contextId': 'c-1',
                'status': {'state': 'working'},
                'final': False,
            },
        }
    )
    chunk = f'data: {payload}\n\n'.encode()
    http_client, response = _make_sse_http_client([chunk, chunk])

    transport = CompatJsonRpcTransport(
        http_client, _card(), 'http://remote:9000'
    )
    client = BaseClient(
        _card(),
        ClientConfig(streaming=True),
        transport,
        [],
        plugins=plugins.PluginManager(),
    )
    events = (
        client.send_message(_send_request())
        if method == 'send_message'
        else client.subscribe(SubscribeToTaskRequest(id='t-1'))
    )
    await anext(events)
    response.aclose.assert_not_awaited()
    await events.aclose()
    response.aclose.assert_awaited_once()


@pytest.mark.parametrize('method', ['send_message', 'subscribe'])
@pytest.mark.asyncio
async def test_compat_rest_transport_early_close_closes_http_response(
    method: str,
) -> None:
    payload = json.dumps(
        {
            'statusUpdate': {
                'taskId': 't-1',
                'contextId': 'c-1',
                'status': {'state': 'TASK_STATE_WORKING'},
                'final': False,
            }
        }
    )
    chunk = f'data: {payload}\n\n'.encode()
    http_client, response = _make_sse_http_client([chunk, chunk])

    transport = CompatRestTransport(http_client, _card(), 'http://remote:9000')
    client = BaseClient(
        _card(),
        ClientConfig(streaming=True),
        transport,
        [],
        plugins=plugins.PluginManager(),
    )
    events = (
        client.send_message(_send_request())
        if method == 'send_message'
        else client.subscribe(SubscribeToTaskRequest(id='t-1'))
    )
    await anext(events)
    response.aclose.assert_not_awaited()
    await events.aclose()
    response.aclose.assert_awaited_once()


@pytest.mark.parametrize('method', ['send_message', 'subscribe'])
@pytest.mark.asyncio
async def test_grpc_transport_early_close_cancels_call(method: str) -> None:
    call = MagicMock()
    call.read = AsyncMock(
        side_effect=[_status_event(), _status_event(), grpc.aio.EOF]
    )
    call.cancel = MagicMock()

    channel = MagicMock()
    transport = GrpcTransport(channel, _card())
    transport.stub = MagicMock()
    transport.stub.SendStreamingMessage = MagicMock(return_value=call)
    transport.stub.SubscribeToTask = MagicMock(return_value=call)

    client = BaseClient(
        _card(),
        ClientConfig(streaming=True),
        transport,
        [],
        plugins=plugins.PluginManager(),
    )
    events = (
        client.send_message(_send_request())
        if method == 'send_message'
        else client.subscribe(SubscribeToTaskRequest(id='t-1'))
    )
    await anext(events)
    call.cancel.assert_not_called()
    await events.aclose()
    call.cancel.assert_called_once()


@pytest.mark.asyncio
async def test_grpc_transport_normal_eof_does_not_cancel_call() -> None:
    call = MagicMock()
    call.read = AsyncMock(side_effect=[_status_event(), grpc.aio.EOF])
    call.cancel = MagicMock()

    transport = GrpcTransport(MagicMock(), _card())
    transport.stub = MagicMock()
    transport.stub.SendStreamingMessage = MagicMock(return_value=call)

    client = BaseClient(
        _card(),
        ClientConfig(streaming=True),
        transport,
        [],
        plugins=plugins.PluginManager(),
    )
    received = [e async for e in client.send_message(_send_request())]
    assert len(received) == 1
    call.cancel.assert_not_called()


@pytest.mark.parametrize('method', ['send_message', 'subscribe'])
@pytest.mark.asyncio
async def test_compat_grpc_transport_early_close_cancels_call(
    method: str,
) -> None:
    v03_event = a2a_v0_3_pb2.StreamResponse(
        status_update=a2a_v0_3_pb2.TaskStatusUpdateEvent(
            task_id='t-1',
            context_id='c-1',
            status=a2a_v0_3_pb2.TaskStatus(
                state=a2a_v0_3_pb2.TaskState.TASK_STATE_WORKING
            ),
        )
    )
    call = MagicMock()
    call.read = AsyncMock(side_effect=[v03_event, v03_event, grpc.aio.EOF])
    call.cancel = MagicMock()

    transport = CompatGrpcTransport(MagicMock(), _card())
    transport.stub = MagicMock()
    transport.stub.SendStreamingMessage = MagicMock(return_value=call)
    transport.stub.TaskSubscription = MagicMock(return_value=call)

    client = BaseClient(
        _card(),
        ClientConfig(streaming=True),
        transport,
        [],
        plugins=plugins.PluginManager(),
    )
    events = (
        client.send_message(_send_request())
        if method == 'send_message'
        else client.subscribe(SubscribeToTaskRequest(id='t-1'))
    )
    await anext(events)
    call.cancel.assert_not_called()
    await events.aclose()
    call.cancel.assert_called_once()
