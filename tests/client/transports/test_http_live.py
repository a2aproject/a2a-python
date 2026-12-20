import asyncio
import json

from collections.abc import AsyncIterator
from typing import Any

import pytest

from a2a.client.client import ClientCallContext
from a2a.client.errors import A2AClientError
from a2a.client.transports.base import ClientTransport, LiveStream
from a2a.client.transports.jsonrpc import JsonRpcTransport
from a2a.client.transports.rest import RestTransport
from a2a.client.transports.tenant_decorator import TenantTransportDecorator
from a2a.types.a2a_pb2 import (
    AgentCard,
    Message,
    Part,
    Role,
    SendMessageRequest,
    SendMessageResponse,
    StreamRequest,
    StreamResponse,
    SubscribeToTaskRequest,
    Task,
    TaskState,
    TaskStatus,
    TaskStatusUpdateEvent,
)
from a2a.utils._httpx_compat import httpx_lib
from a2a.utils.errors import (
    TaskNotFoundError,
    UnavailableError,
    UnsupportedOperationError,
)
from google.protobuf.json_format import MessageToDict, ParseDict


pytestmark = pytest.mark.httpx2

BINDINGS = ['rest', 'jsonrpc']
URL = 'http://agent.example.com/api'

TASK = StreamResponse(task=Task(id='t-1', context_id='c-1'))
SEND_TASK = SendMessageResponse(task=Task(id='t-1', context_id='c-1'))
SEND_MESSAGE = SendMessageResponse(
    message=Message(
        message_id='m-reply',
        role=Role.ROLE_AGENT,
        parts=[Part(text='reply')],
    )
)
DIRECT_MESSAGE = StreamResponse(
    message=Message(
        message_id='m-reply',
        role=Role.ROLE_AGENT,
        parts=[Part(text='reply')],
    )
)
WORKING = StreamResponse(
    status_update=TaskStatusUpdateEvent(
        task_id='t-1',
        context_id='c-1',
        status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
    )
)
DONE = StreamResponse(
    status_update=TaskStatusUpdateEvent(
        task_id='t-1',
        context_id='c-1',
        status=TaskStatus(state=TaskState.TASK_STATE_COMPLETED),
    )
)


def _message(text: str, task_id: str = '', tenant: str = '') -> StreamRequest:
    return StreamRequest(
        tenant=tenant,
        request=SendMessageRequest(
            message=Message(
                message_id=f'm-{text}',
                task_id=task_id,
                role=Role.ROLE_USER,
                parts=[Part(text=text)],
            )
        ),
    )


# Error answer -> (REST status, REST/JSON-RPC ErrorInfo reason, JSON-RPC code).
_ERRORS = {
    'task-not-found': (404, 'TASK_NOT_FOUND', -32001),
    'unsupported': (400, 'UNSUPPORTED_OPERATION', -32004),
    'unavailable': (503, 'UNAVAILABLE', -32603),
}


class _Agent:
    """Answers `SendLiveMessage` and `SendMessage` calls of one HTTP binding."""

    def __init__(self, binding: str) -> None:
        self.binding = binding
        self.streams: list[httpx_lib.Request] = []
        self.sends: list[httpx_lib.Request] = []
        self.events: asyncio.Queue[StreamResponse | None] = asyncio.Queue()
        self.answers: list[SendMessageResponse | str] = []
        self.stream_started = asyncio.Event()

    def _is_stream_call(self, request: httpx_lib.Request) -> bool:
        if 'text/event-stream' not in request.headers.get('accept', ''):
            return False
        if self.binding == 'rest':
            return str(request.url).endswith('/message:live')
        return json.loads(request.content)['method'] == 'SendLiveMessage'

    def stream_body(self, request: httpx_lib.Request) -> StreamRequest:
        data = json.loads(request.content)
        if self.binding == 'jsonrpc':
            assert data['method'] == 'SendLiveMessage'
            data = data['params']
        return ParseDict(data, StreamRequest())

    def send_body(self, request: httpx_lib.Request) -> SendMessageRequest:
        data = json.loads(request.content)
        if self.binding == 'jsonrpc':
            assert data['method'] == 'SendMessage'
            data = data['params']
        return ParseDict(data, SendMessageRequest())

    def _wrap(self, request: httpx_lib.Request, data: dict[str, Any]) -> Any:
        if self.binding == 'rest':
            return data
        rpc_id = json.loads(request.content)['id']
        return {'jsonrpc': '2.0', 'id': rpc_id, 'result': data}

    async def _sse(self, request: httpx_lib.Request) -> AsyncIterator[bytes]:
        while (event := await self.events.get()) is not None:
            data = self._wrap(request, MessageToDict(event))
            yield f'data: {json.dumps(data)}\n\n'.encode()

    async def handle(self, request: httpx_lib.Request) -> httpx_lib.Response:
        if self._is_stream_call(request):
            self.streams.append(request)
            self.stream_started.set()
            return httpx_lib.Response(
                200,
                headers={'content-type': 'text/event-stream'},
                content=self._sse(request),
            )
        if self.binding == 'rest':
            assert str(request.url).endswith('/message:send')
        else:
            assert json.loads(request.content)['method'] == 'SendMessage'
        self.sends.append(request)
        answer = self.answers.pop(0)
        if isinstance(answer, SendMessageResponse):
            return httpx_lib.Response(
                200, json=self._wrap(request, MessageToDict(answer))
            )
        code, reason, rpc_code = _ERRORS[answer]
        error_info = {
            '@type': 'type.googleapis.com/google.rpc.ErrorInfo',
            'reason': reason,
            'domain': 'a2a-protocol.org',
        }
        if self.binding == 'jsonrpc':
            rpc_id = json.loads(request.content)['id']
            return httpx_lib.Response(
                200,
                json={
                    'jsonrpc': '2.0',
                    'id': rpc_id,
                    'error': {
                        'code': rpc_code,
                        'message': answer,
                        'data': [error_info],
                    },
                },
            )
        return httpx_lib.Response(
            code,
            json={
                'error': {
                    'code': code,
                    'message': answer,
                    'details': [error_info],
                }
            },
        )


def _transport(binding: str, http: httpx_lib.AsyncClient) -> ClientTransport:
    cls = RestTransport if binding == 'rest' else JsonRpcTransport
    return cls(httpx_client=http, agent_card=AgentCard(), url=URL)


def _client(agent: _Agent) -> httpx_lib.AsyncClient:
    return httpx_lib.AsyncClient(
        transport=httpx_lib.MockTransport(agent.handle)
    )


async def _read(stream: LiveStream) -> list[StreamResponse]:
    return [response async for response in stream.responses()]


@pytest.mark.asyncio
@pytest.mark.parametrize('binding', BINDINGS)
async def test_new_task_opening_streams_events(binding: str) -> None:
    agent = _Agent(binding)
    for event in (TASK, WORKING, DONE, None):
        agent.events.put_nowait(event)
    async with _client(agent) as http:
        stream = await _transport(binding, http).send_live_message(
            _message('start')
        )
        responses = await _read(stream)
        await stream.close()

    assert responses == [TASK, WORKING, DONE]
    [call] = agent.streams
    assert call.method == 'POST'
    assert str(call.url) == (
        f'{URL}/message:live' if binding == 'rest' else URL
    )
    assert agent.stream_body(call) == _message('start')
    assert call.headers['a2a-version']
    assert agent.sends == []


@pytest.mark.asyncio
@pytest.mark.parametrize('binding', BINDINGS)
async def test_subscribe_opening_streams_events(binding: str) -> None:
    agent = _Agent(binding)
    for event in (TASK, DONE, None):
        agent.events.put_nowait(event)
    first = StreamRequest(
        tenant='acme', subscribe=SubscribeToTaskRequest(id='t-1')
    )
    async with _client(agent) as http:
        stream = await _transport(binding, http).send_live_message(first)
        responses = await _read(stream)
        await stream.close()

    assert responses == [TASK, DONE]
    [call] = agent.streams
    assert agent.stream_body(call) == first
    assert str(call.url) == (
        f'{URL}/acme/message:live' if binding == 'rest' else URL
    )


@pytest.mark.asyncio
@pytest.mark.parametrize('binding', BINDINGS)
async def test_opening_with_a_task_id_opens_a_stream(binding: str) -> None:
    agent = _Agent(binding)
    for event in (TASK, WORKING, DONE, None):
        agent.events.put_nowait(event)
    async with _client(agent) as http:
        stream = await _transport(binding, http).send_live_message(
            _message('more', task_id='t-1')
        )
        responses = await _read(stream)
        await stream.close()

    assert responses == [TASK, WORKING, DONE]
    assert agent.sends == []
    [call] = agent.streams
    assert agent.stream_body(call) == _message('more', task_id='t-1')
    assert str(call.url) == (
        f'{URL}/message:live' if binding == 'rest' else URL
    )


@pytest.mark.asyncio
@pytest.mark.parametrize('binding', BINDINGS)
async def test_failed_send_raises_and_the_stream_goes_on(
    binding: str,
) -> None:
    agent = _Agent(binding)
    agent.answers.append('unsupported')
    agent.events.put_nowait(TASK)
    async with _client(agent) as http:
        stream = await _transport(binding, http).send_live_message(
            StreamRequest(subscribe=SubscribeToTaskRequest(id='t-1'))
        )
        responses = aiter(stream.responses())
        assert await anext(responses) == TASK
        with pytest.raises(UnsupportedOperationError):
            await stream.send(_message('input', task_id='t-1'))
        agent.events.put_nowait(WORKING)
        agent.events.put_nowait(DONE)
        agent.events.put_nowait(None)
        rest = [response async for response in responses]
        await stream.close()

    assert rest == [WORKING, DONE]
    [call] = agent.sends
    sent = agent.send_body(call)
    assert sent.message.task_id == 't-1'
    assert sent.configuration.return_immediately is True


@pytest.mark.asyncio
@pytest.mark.parametrize('binding', BINDINGS)
async def test_send_answer_without_a_task_raises(binding: str) -> None:
    agent = _Agent(binding)
    agent.answers.append(SEND_MESSAGE)
    agent.events.put_nowait(TASK)
    async with _client(agent) as http:
        stream = await _transport(binding, http).send_live_message(
            StreamRequest(subscribe=SubscribeToTaskRequest(id='t-1'))
        )
        responses = aiter(stream.responses())
        assert await anext(responses) == TASK
        with pytest.raises(A2AClientError, match='did not return a task'):
            await stream.send(_message('input'))
        await stream.close()

    [call] = agent.sends
    sent = agent.send_body(call)
    assert sent.message.task_id == 't-1'
    assert sent.configuration.return_immediately is True


@pytest.mark.asyncio
@pytest.mark.parametrize('binding', BINDINGS)
async def test_send_answer_is_not_delivered_while_streaming(
    binding: str,
) -> None:
    agent = _Agent(binding)
    agent.answers.append(SEND_TASK)
    agent.events.put_nowait(TASK)
    async with _client(agent) as http:
        stream = await _transport(binding, http).send_live_message(
            _message('start')
        )
        responses = aiter(stream.responses())
        assert await anext(responses) == TASK
        result = await stream.send(_message('input', task_id='t-1'))
        agent.events.put_nowait(DONE)
        agent.events.put_nowait(None)
        rest = [response async for response in responses]
        await stream.close()

    assert result is None
    assert rest == [DONE]
    assert len(agent.sends) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('binding', BINDINGS)
async def test_send_after_done_sending_raises(binding: str) -> None:
    agent = _Agent(binding)
    async with _client(agent) as http:
        stream = await _transport(binding, http).send_live_message(
            _message('start')
        )
        await stream.done_sending()
        with pytest.raises(A2AClientError, match='done_sending'):
            await stream.send(_message('late', task_id='t-1'))
        await stream.close()

    assert agent.sends == []


@pytest.mark.asyncio
@pytest.mark.parametrize('binding', BINDINGS)
async def test_close_ends_a_waiting_reader(binding: str) -> None:
    agent = _Agent(binding)
    agent.events.put_nowait(TASK)
    received = asyncio.Event()
    async with _client(agent) as http:
        stream = await _transport(binding, http).send_live_message(
            _message('start')
        )

        async def read() -> list[StreamResponse]:
            seen = []
            async for response in stream.responses():
                seen.append(response)
                received.set()
            return seen

        reader = asyncio.create_task(read())
        await asyncio.wait_for(received.wait(), timeout=5)
        await stream.close()
        await stream.close()
        assert await asyncio.wait_for(reader, timeout=5) == [TASK]


@pytest.mark.asyncio
@pytest.mark.parametrize('binding', BINDINGS)
@pytest.mark.parametrize(
    ('answer', 'expected'),
    [
        ('unavailable', UnavailableError),
        ('task-not-found', TaskNotFoundError),
    ],
)
async def test_failed_send_raises_mapped_error(
    binding: str, answer: str, expected: type[Exception]
) -> None:
    agent = _Agent(binding)
    agent.answers.append(answer)
    agent.events.put_nowait(TASK)
    async with _client(agent) as http:
        stream = await _transport(binding, http).send_live_message(
            StreamRequest(subscribe=SubscribeToTaskRequest(id='t-1'))
        )
        responses = aiter(stream.responses())
        assert await anext(responses) == TASK
        with pytest.raises(expected):
            await stream.send(_message('input', task_id='t-1'))
        await stream.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('binding', BINDINGS)
@pytest.mark.parametrize(
    'bad_request',
    [
        StreamRequest(subscribe=SubscribeToTaskRequest(id='t-1')),
        StreamRequest(),
        StreamRequest(request=SendMessageRequest()),
    ],
    ids=['subscribe', 'empty', 'no-message'],
)
async def test_send_rejects_non_request_payload_without_wire_call(
    binding: str, bad_request: StreamRequest
) -> None:
    agent = _Agent(binding)
    agent.events.put_nowait(TASK)
    async with _client(agent) as http:
        stream = await _transport(binding, http).send_live_message(
            _message('start')
        )
        responses = aiter(stream.responses())
        assert await anext(responses) == TASK
        with pytest.raises(A2AClientError):
            await stream.send(bad_request)
        await stream.close()

    assert agent.sends == []
    assert len(agent.streams) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('binding', BINDINGS)
async def test_send_rejects_different_task_id_without_wire_call(
    binding: str,
) -> None:
    agent = _Agent(binding)
    agent.events.put_nowait(TASK)
    async with _client(agent) as http:
        stream = await _transport(binding, http).send_live_message(
            _message('start')
        )
        responses = aiter(stream.responses())
        assert await anext(responses) == TASK
        with pytest.raises(A2AClientError, match='bound to task'):
            await stream.send(_message('wrong', task_id='t-2'))
        await stream.close()

    assert agent.sends == []


@pytest.mark.asyncio
@pytest.mark.parametrize('binding', BINDINGS)
async def test_send_carries_opening_tenant_and_rejects_other_tenant(
    binding: str,
) -> None:
    agent = _Agent(binding)
    agent.events.put_nowait(TASK)
    agent.answers.extend([SEND_TASK, SEND_TASK, SEND_TASK])
    first = StreamRequest(
        tenant='acme', subscribe=SubscribeToTaskRequest(id='t-1')
    )
    explicit_other = _message('other', tenant='other')
    inner_other = StreamRequest(
        request=SendMessageRequest(
            tenant='other',
            message=Message(
                message_id='m-inner-other',
                role=Role.ROLE_USER,
                parts=[Part(text='inner-other')],
            ),
        )
    )
    disagreeing_tenants = StreamRequest(
        tenant='acme',
        request=SendMessageRequest(
            tenant='other',
            message=Message(
                message_id='m-disagree',
                role=Role.ROLE_USER,
                parts=[Part(text='disagree')],
            ),
        ),
    )
    async with _client(agent) as http:
        stream = await _transport(binding, http).send_live_message(first)
        responses = aiter(stream.responses())
        assert await anext(responses) == TASK
        await stream.send(_message('omitted'))
        await stream.send(_message('with-task', task_id='t-1'))
        await stream.send(_message('same-tenant', tenant='acme'))
        with pytest.raises(
            A2AClientError, match="bound to tenant 'acme', not 'other'"
        ):
            await stream.send(explicit_other)
        with pytest.raises(
            A2AClientError, match="bound to tenant 'acme', not 'other'"
        ):
            await stream.send(inner_other)
        with pytest.raises(A2AClientError, match='different tenants'):
            await stream.send(disagreeing_tenants)
        await stream.close()

    assert len(agent.sends) == 3
    for call in agent.sends:
        sent = agent.send_body(call)
        assert sent.tenant == 'acme'
        assert sent.message.task_id == 't-1'
        assert sent.configuration.return_immediately is True
        if binding == 'rest':
            assert str(call.url) == f'{URL}/acme/message:send'


@pytest.mark.asyncio
@pytest.mark.parametrize('binding', BINDINGS)
async def test_send_rejects_tenant_on_tenantless_session(binding: str) -> None:
    agent = _Agent(binding)
    agent.events.put_nowait(TASK)
    async with _client(agent) as http:
        stream = await _transport(binding, http).send_live_message(
            _message('start')
        )
        responses = aiter(stream.responses())
        assert await anext(responses) == TASK
        with pytest.raises(
            A2AClientError,
            match="has no tenant; cannot send for tenant 'acme'",
        ):
            await stream.send(_message('stray', tenant='acme'))
        await stream.close()

    assert agent.sends == []


@pytest.mark.asyncio
@pytest.mark.parametrize('binding', BINDINGS)
async def test_send_carries_opening_request_tenant(binding: str) -> None:
    agent = _Agent(binding)
    agent.events.put_nowait(TASK)
    agent.answers.append(SEND_TASK)
    first = StreamRequest(
        request=SendMessageRequest(
            tenant='acme',
            message=Message(
                message_id='m-start',
                role=Role.ROLE_USER,
                parts=[Part(text='start')],
            ),
        )
    )
    async with _client(agent) as http:
        stream = await _transport(binding, http).send_live_message(first)
        responses = aiter(stream.responses())
        assert await anext(responses) == TASK
        await stream.send(_message('next'))
        await stream.close()

    [call] = agent.sends
    sent = agent.send_body(call)
    assert sent.tenant == 'acme'
    assert sent.message.task_id == 't-1'
    assert sent.configuration.return_immediately is True
    if binding == 'rest':
        assert str(call.url) == f'{URL}/acme/message:send'


@pytest.mark.asyncio
@pytest.mark.parametrize('binding', BINDINGS)
async def test_send_does_not_modify_caller_request_and_reuses_context(
    binding: str,
) -> None:
    agent = _Agent(binding)
    agent.events.put_nowait(TASK)
    agent.answers.append(SEND_TASK)
    first = StreamRequest(
        tenant='acme', subscribe=SubscribeToTaskRequest(id='t-1')
    )
    caller_request = _message('keep-clean')
    context = ClientCallContext(service_parameters={'x-trace': 'trace-42'})
    async with _client(agent) as http:
        stream = await _transport(binding, http).send_live_message(
            first, context=context
        )
        responses = aiter(stream.responses())
        assert await anext(responses) == TASK
        await stream.send(caller_request)
        await stream.close()

    assert caller_request.tenant == ''
    assert caller_request.request.tenant == ''
    assert caller_request.request.message.task_id == ''
    assert caller_request.request.configuration.return_immediately is False
    [call] = agent.sends
    assert call.headers['x-trace'] == 'trace-42'
    sent = agent.send_body(call)
    assert sent.tenant == 'acme'
    assert sent.message.task_id == 't-1'
    assert sent.configuration.return_immediately is True


@pytest.mark.asyncio
@pytest.mark.parametrize('binding', BINDINGS)
async def test_tenant_decorator_sets_tenant_on_send_message(
    binding: str,
) -> None:
    agent = _Agent(binding)
    agent.events.put_nowait(TASK)
    agent.answers.append(SEND_TASK)
    async with _client(agent) as http:
        transport = TenantTransportDecorator(
            _transport(binding, http), tenant='acme'
        )
        stream = await transport.send_live_message(_message('start'))
        responses = aiter(stream.responses())
        assert await anext(responses) == TASK
        await stream.send(_message('next'))
        await stream.close()

    [open_call] = agent.streams
    [send_call] = agent.sends
    assert agent.stream_body(open_call).tenant == 'acme'
    sent = agent.send_body(send_call)
    assert sent.tenant == 'acme'
    assert sent.message.task_id == 't-1'
    assert sent.configuration.return_immediately is True
    if binding == 'rest':
        assert str(open_call.url) == f'{URL}/acme/message:live'
        assert str(send_call.url) == f'{URL}/acme/message:send'


@pytest.mark.asyncio
@pytest.mark.parametrize('binding', BINDINGS)
@pytest.mark.parametrize(
    'opening',
    [
        _message('continue', task_id='t-1'),
        StreamRequest(subscribe=SubscribeToTaskRequest(id='t-1')),
    ],
    ids=['existing-task-request', 'subscribe-without-generation'],
)
async def test_send_waits_for_first_event(
    binding: str, opening: StreamRequest
) -> None:
    agent = _Agent(binding)
    agent.answers.append(SEND_TASK)
    async with _client(agent) as http:
        stream = await _transport(binding, http).send_live_message(opening)
        await asyncio.wait_for(agent.stream_started.wait(), timeout=5)
        send_task = asyncio.create_task(stream.send(_message('next')))
        try:
            for _ in range(5):
                await asyncio.sleep(0)
            assert not send_task.done()
            assert agent.sends == []
            agent.events.put_nowait(TASK)
            await asyncio.wait_for(send_task, timeout=5)
        finally:
            if not send_task.done():
                send_task.cancel()
                await asyncio.gather(send_task, return_exceptions=True)
            await stream.close()

    assert len(agent.sends) == 1
    assert agent.send_body(agent.sends[0]).message.task_id == 't-1'


@pytest.mark.asyncio
@pytest.mark.parametrize('binding', BINDINGS)
async def test_send_does_not_wait_for_first_event_on_subscribe_with_generation(
    binding: str,
) -> None:
    agent = _Agent(binding)
    agent.answers.append(SEND_TASK)
    opening = StreamRequest(
        subscribe=SubscribeToTaskRequest(id='t-1', last_seen_generation=3)
    )
    async with _client(agent) as http:
        stream = await _transport(binding, http).send_live_message(opening)
        await asyncio.wait_for(agent.stream_started.wait(), timeout=5)
        # No opening snapshot is emitted on the stream; send() still proceeds.
        await asyncio.wait_for(stream.send(_message('next')), timeout=5)
        agent.events.put_nowait(DONE)
        agent.events.put_nowait(None)
        got = await _read(stream)
        await stream.close()

    assert got == [DONE]
    [call] = agent.sends
    sent = agent.send_body(call)
    assert sent.message.task_id == 't-1'
    assert sent.configuration.return_immediately is True


@pytest.mark.asyncio
@pytest.mark.parametrize('binding', BINDINGS)
async def test_message_reply_ends_session_before_waiting_send_wakes(
    binding: str,
) -> None:
    agent = _Agent(binding)
    async with _client(agent) as http:
        stream = await _transport(binding, http).send_live_message(
            _message('quick')
        )
        await asyncio.wait_for(agent.stream_started.wait(), timeout=5)
        send_task = asyncio.create_task(stream.send(_message('too-late')))
        try:
            for _ in range(5):
                await asyncio.sleep(0)
            assert not send_task.done()
            # Direct Message reply (no task); leave EOF unsent to prove the
            # Message itself marks the session ended before waking send().
            agent.events.put_nowait(DIRECT_MESSAGE)
            with pytest.raises(A2AClientError, match='live stream has ended'):
                await asyncio.wait_for(send_task, timeout=5)
            got = await _read(stream)
        finally:
            if not send_task.done():
                send_task.cancel()
                await asyncio.gather(send_task, return_exceptions=True)
            await stream.close()

    assert got == [DIRECT_MESSAGE]
    assert agent.sends == []


@pytest.mark.asyncio
@pytest.mark.parametrize('binding', BINDINGS)
async def test_concurrent_sends_are_serialized(binding: str) -> None:
    first_entered = asyncio.Event()
    release_first = asyncio.Event()
    order: list[str] = []
    agent = _Agent(binding)
    agent.events.put_nowait(TASK)
    agent.answers.extend([SEND_TASK, SEND_TASK])

    async def gated_handle(request: httpx_lib.Request) -> httpx_lib.Response:
        if agent._is_stream_call(request):  # noqa: SLF001
            return await agent.handle(request)
        text = agent.send_body(request).message.parts[0].text
        order.append(f'start:{text}')
        if text == 'first':
            first_entered.set()
            await release_first.wait()
        response = await agent.handle(request)
        order.append(f'end:{text}')
        return response

    async with httpx_lib.AsyncClient(
        transport=httpx_lib.MockTransport(gated_handle)
    ) as http:
        stream = await _transport(binding, http).send_live_message(
            _message('start')
        )
        responses = aiter(stream.responses())
        assert await anext(responses) == TASK
        first = asyncio.create_task(stream.send(_message('first')))
        await asyncio.wait_for(first_entered.wait(), timeout=5)
        second = asyncio.create_task(stream.send(_message('second')))
        try:
            for _ in range(5):
                await asyncio.sleep(0)
            assert order == ['start:first']
            release_first.set()
            await asyncio.wait_for(asyncio.gather(first, second), timeout=5)
        finally:
            release_first.set()
            for task in (first, second):
                if not task.done():
                    task.cancel()
            await asyncio.gather(first, second, return_exceptions=True)
            await stream.close()

    assert order == ['start:first', 'end:first', 'start:second', 'end:second']


@pytest.mark.asyncio
@pytest.mark.parametrize('binding', BINDINGS)
async def test_unrecognized_first_response_does_not_unblock_send(
    binding: str,
) -> None:
    events: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
    sends: list[httpx_lib.Request] = []
    first_sent = asyncio.Event()

    def _wrap(request: httpx_lib.Request, data: dict[str, Any]) -> Any:
        if binding == 'rest':
            return data
        rpc_id = json.loads(request.content)['id']
        return {'jsonrpc': '2.0', 'id': rpc_id, 'result': data}

    async def _sse(request: httpx_lib.Request) -> AsyncIterator[bytes]:
        while (payload := await events.get()) is not None:
            yield f'data: {json.dumps(_wrap(request, payload))}\n\n'.encode()
            first_sent.set()

    async def handle(request: httpx_lib.Request) -> httpx_lib.Response:
        is_stream = 'text/event-stream' in request.headers.get(
            'accept', ''
        ) and (
            str(request.url).endswith('/message:live')
            if binding == 'rest'
            else json.loads(request.content)['method'] == 'SendLiveMessage'
        )
        if is_stream:
            return httpx_lib.Response(
                200,
                headers={'content-type': 'text/event-stream'},
                content=_sse(request),
            )
        if binding == 'rest':
            assert str(request.url).endswith('/message:send')
        else:
            assert json.loads(request.content)['method'] == 'SendMessage'
        sends.append(request)
        return httpx_lib.Response(
            200, json=_wrap(request, MessageToDict(SEND_TASK))
        )

    events.put_nowait({'futureExtensionEvent': {'info': 'ignored'}})

    async with httpx_lib.AsyncClient(
        transport=httpx_lib.MockTransport(handle)
    ) as http:
        stream = await _transport(binding, http).send_live_message(
            _message('start')
        )
        await asyncio.wait_for(first_sent.wait(), timeout=5)
        send_task = asyncio.create_task(stream.send(_message('next')))
        try:
            for _ in range(5):
                await asyncio.sleep(0)
            if send_task.done():
                await send_task
            assert not send_task.done()
            events.put_nowait(MessageToDict(TASK))
            await asyncio.wait_for(send_task, timeout=5)
            events.put_nowait(MessageToDict(DONE))
            events.put_nowait(None)
            got = await _read(stream)
        finally:
            if not send_task.done():
                send_task.cancel()
                await asyncio.gather(send_task, return_exceptions=True)
            await stream.close()

    assert len(sends) == 1
    assert got == [TASK, DONE]
