import asyncio
import json

from collections.abc import AsyncIterator
from typing import Any

import pytest

from a2a.client.errors import A2AClientError
from a2a.client.transports.base import ClientTransport, LiveStream
from a2a.client.transports.jsonrpc import JsonRpcTransport
from a2a.client.transports.rest import RestTransport
from a2a.types.a2a_pb2 import (
    AgentCard,
    Message,
    Part,
    Role,
    SendMessageRequest,
    StreamRequest,
    StreamResponse,
    SubscribeToTaskRequest,
    Task,
    TaskState,
    TaskStatus,
    TaskStatusUpdateEvent,
)
from a2a.utils._httpx_compat import httpx_lib
from a2a.utils.errors import TaskNotFoundError, UnsupportedOperationError
from google.protobuf.json_format import MessageToDict, ParseDict


pytestmark = pytest.mark.httpx2

BINDINGS = ['rest', 'jsonrpc']
URL = 'http://agent.example.com/api'

TASK = StreamResponse(task=Task(id='t-1', context_id='c-1'))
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
NO_TASK = StreamResponse(
    status_update=TaskStatusUpdateEvent(task_id='t-1', context_id='c-1')
)


def _message(text: str, task_id: str = '') -> StreamRequest:
    return StreamRequest(
        request=SendMessageRequest(
            message=Message(
                message_id=f'm-{text}',
                task_id=task_id,
                role=Role.ROLE_USER,
                parts=[Part(text=text)],
            )
        )
    )


# Error answer -> (REST status, REST reason, JSON-RPC code).
_ERRORS = {
    'task-not-found': (404, 'TASK_NOT_FOUND', -32001),
    'unsupported': (400, 'UNSUPPORTED_OPERATION', -32004),
}


class _Agent:
    """Answers `SendLiveMessage` calls of one HTTP binding."""

    def __init__(self, binding: str) -> None:
        self.binding = binding
        self.streams: list[httpx_lib.Request] = []
        self.follow_ups: list[httpx_lib.Request] = []
        self.events: asyncio.Queue[StreamResponse | None] = asyncio.Queue()
        self.answers: list[StreamResponse | str] = []

    def body(self, request: httpx_lib.Request) -> StreamRequest:
        data = json.loads(request.content)
        if self.binding == 'jsonrpc':
            assert data['method'] == 'SendLiveMessage'
            data = data['params']
        return ParseDict(data, StreamRequest())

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
        if not self.body(request).request.message.task_id:
            self.streams.append(request)
            return httpx_lib.Response(
                200,
                headers={'content-type': 'text/event-stream'},
                content=self._sse(request),
            )
        self.follow_ups.append(request)
        answer = self.answers.pop(0)
        if isinstance(answer, StreamResponse):
            return httpx_lib.Response(
                200, json=self._wrap(request, MessageToDict(answer))
            )
        code, reason, rpc_code = _ERRORS[answer]
        if self.binding == 'jsonrpc':
            rpc_id = json.loads(request.content)['id']
            return httpx_lib.Response(
                200,
                json={
                    'jsonrpc': '2.0',
                    'id': rpc_id,
                    'error': {'code': rpc_code, 'message': answer},
                },
            )
        return httpx_lib.Response(
            code,
            json={
                'error': {
                    'code': code,
                    'message': answer,
                    'details': [
                        {
                            '@type': 'type.googleapis.com/google.rpc.ErrorInfo',
                            'reason': reason,
                            'domain': 'a2a-protocol.org',
                        }
                    ],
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
    assert agent.body(call) == _message('start')
    assert call.headers['a2a-version']
    assert agent.follow_ups == []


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
    assert agent.body(call) == first
    assert str(call.url) == (
        f'{URL}/acme/message:live' if binding == 'rest' else URL
    )


@pytest.mark.asyncio
@pytest.mark.parametrize('binding', BINDINGS)
async def test_opening_with_a_task_id_makes_one_follow_up_call(
    binding: str,
) -> None:
    agent = _Agent(binding)
    agent.answers.append(TASK)
    async with _client(agent) as http:
        stream = await _transport(binding, http).send_live_message(
            _message('more', task_id='t-1')
        )
        responses = await _read(stream)
        with pytest.raises(A2AClientError, match='live stream has ended'):
            await stream.send(_message('again', task_id='t-1'))
        await stream.close()

    assert responses == [TASK]
    assert agent.streams == []
    [call] = agent.follow_ups
    assert agent.body(call) == _message('more', task_id='t-1')


@pytest.mark.asyncio
@pytest.mark.parametrize('binding', BINDINGS)
async def test_failed_follow_up_raises_from_send_and_the_stream_goes_on(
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
    [call] = agent.follow_ups
    assert agent.body(call) == _message('input', task_id='t-1')


@pytest.mark.asyncio
@pytest.mark.parametrize('binding', BINDINGS)
async def test_follow_up_answer_without_a_task_raises(binding: str) -> None:
    agent = _Agent(binding)
    agent.answers.append(NO_TASK)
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

    [call] = agent.follow_ups
    assert agent.body(call) == _message('input', task_id='t-1')


@pytest.mark.asyncio
@pytest.mark.parametrize('binding', BINDINGS)
async def test_follow_up_answer_is_not_delivered_while_streaming(
    binding: str,
) -> None:
    agent = _Agent(binding)
    agent.answers.append(TASK)
    agent.events.put_nowait(TASK)
    async with _client(agent) as http:
        stream = await _transport(binding, http).send_live_message(
            _message('start')
        )
        responses = aiter(stream.responses())
        assert await anext(responses) == TASK
        await stream.send(_message('input', task_id='t-1'))
        agent.events.put_nowait(DONE)
        agent.events.put_nowait(None)
        rest = [response async for response in responses]
        await stream.close()

    assert rest == [DONE]
    assert len(agent.follow_ups) == 1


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

    assert agent.follow_ups == []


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
async def test_failed_follow_up_raises_mapped_error(binding: str) -> None:
    agent = _Agent(binding)
    agent.answers.append('task-not-found')
    agent.events.put_nowait(TASK)
    async with _client(agent) as http:
        stream = await _transport(binding, http).send_live_message(
            StreamRequest(subscribe=SubscribeToTaskRequest(id='t-1'))
        )
        responses = aiter(stream.responses())
        assert await anext(responses) == TASK
        with pytest.raises(TaskNotFoundError):
            await stream.send(_message('input', task_id='t-2'))
        await stream.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('binding', BINDINGS)
async def test_send_refuses_a_request_that_is_not_a_follow_up(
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
        with pytest.raises(A2AClientError, match="stream's task"):
            await stream.send(
                StreamRequest(subscribe=SubscribeToTaskRequest(id='t-1'))
            )
        await stream.close()

    assert agent.follow_ups == []
    assert len(agent.streams) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('binding', BINDINGS)
async def test_follow_up_carries_opening_tenant(binding: str) -> None:
    agent = _Agent(binding)
    agent.events.put_nowait(TASK)
    agent.answers.extend([TASK, TASK, TASK])
    first = StreamRequest(
        tenant='acme', subscribe=SubscribeToTaskRequest(id='t-1')
    )
    explicit_other = StreamRequest(
        tenant='other',
        request=SendMessageRequest(
            message=Message(
                message_id='m-other',
                role=Role.ROLE_USER,
                parts=[Part(text='other')],
            )
        ),
    )
    async with _client(agent) as http:
        stream = await _transport(binding, http).send_live_message(first)
        responses = aiter(stream.responses())
        assert await anext(responses) == TASK
        await stream.send(_message('omitted'))
        await stream.send(_message('with-task', task_id='t-1'))
        await stream.send(explicit_other)
        await stream.close()

    call_omitted, call_with_task, call_other = agent.follow_ups
    for call, expected_tenant in (
        (call_omitted, 'acme'),
        (call_with_task, 'acme'),
        (call_other, 'other'),
    ):
        sent = agent.body(call)
        assert (sent.tenant or sent.request.tenant) == expected_tenant
        assert sent.request.message.task_id == 't-1'
        if binding == 'rest':
            assert str(call.url) == f'{URL}/{expected_tenant}/message:live'


@pytest.mark.asyncio
@pytest.mark.parametrize('binding', BINDINGS)
async def test_follow_up_carries_opening_request_tenant(binding: str) -> None:
    agent = _Agent(binding)
    agent.events.put_nowait(TASK)
    agent.answers.append(TASK)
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

    [call] = agent.follow_ups
    sent = agent.body(call)
    assert (sent.tenant or sent.request.tenant) == 'acme'
    assert sent.request.message.task_id == 't-1'
    if binding == 'rest':
        assert str(call.url) == f'{URL}/acme/message:live'


@pytest.mark.asyncio
@pytest.mark.parametrize('binding', BINDINGS)
async def test_unrecognized_first_response_does_not_unblock_send(
    binding: str,
) -> None:
    events: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
    follow_ups: list[httpx_lib.Request] = []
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
        data = json.loads(request.content)
        body = data['params'] if binding == 'jsonrpc' else data
        req = ParseDict(body, StreamRequest())
        if not req.request.message.task_id:
            return httpx_lib.Response(
                200,
                headers={'content-type': 'text/event-stream'},
                content=_sse(request),
            )
        follow_ups.append(request)
        return httpx_lib.Response(200, json=_wrap(request, MessageToDict(TASK)))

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

    assert len(follow_ups) == 1
    assert got == [TASK, DONE]
