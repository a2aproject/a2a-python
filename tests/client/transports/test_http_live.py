import asyncio
import json

from collections.abc import AsyncGenerator, AsyncIterator
from typing import Any

import pytest

from a2a.client.client import ClientCallContext
from a2a.client.errors import A2AClientError
from a2a.client.transports._http_live import HttpLiveStream, SendMessage
from a2a.client.transports.base import ClientTransport, LiveStream
from a2a.client.transports.jsonrpc import JsonRpcTransport
from a2a.client.transports.rest import RestTransport
from a2a.types.a2a_pb2 import (
    AgentCard,
    Artifact,
    Message,
    Part,
    Role,
    SendMessageRequest,
    SendMessageResponse,
    StreamRequest,
    StreamResponse,
    SubscribeToTaskRequest,
    Task,
    TaskArtifactUpdateEvent,
    TaskState,
    TaskStatus,
    TaskStatusUpdateEvent,
)
from a2a.utils._httpx_compat import httpx_lib
from a2a.utils.errors import UnsupportedOperationError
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


def _message(
    text: str, task_id: str = '', tenant: str = '', inner_tenant: str = ''
) -> StreamRequest:
    return StreamRequest(
        tenant=tenant,
        request=SendMessageRequest(
            tenant=inner_tenant,
            message=Message(
                message_id=f'm-{text}',
                task_id=task_id,
                role=Role.ROLE_USER,
                parts=[Part(text=text)],
            ),
        ),
    )


class _Agent:
    """Answers `SendLiveMessage` and `SendMessage` calls of one HTTP binding."""

    def __init__(self, binding: str) -> None:
        self.binding = binding
        self.streams: list[httpx_lib.Request] = []
        self.sends: list[httpx_lib.Request] = []
        self.events: asyncio.Queue[StreamResponse | None] = asyncio.Queue()
        self.answers: list[SendMessageResponse] = []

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
        return httpx_lib.Response(
            200, json=self._wrap(request, MessageToDict(self.answers.pop(0)))
        )


def _transport(binding: str, http: httpx_lib.AsyncClient) -> ClientTransport:
    cls = RestTransport if binding == 'rest' else JsonRpcTransport
    return cls(httpx_client=http, agent_card=AgentCard(), url=URL)


def _client(agent: _Agent) -> httpx_lib.AsyncClient:
    return httpx_lib.AsyncClient(
        transport=httpx_lib.MockTransport(agent.handle)
    )


def _live_stream(
    first: StreamRequest,
    *initial: StreamResponse | None,
    send_message: SendMessage | None = None,
) -> tuple[
    HttpLiveStream,
    asyncio.Queue[StreamResponse | None],
    list[SendMessageRequest],
    asyncio.Event,
    asyncio.Event,
]:
    events: asyncio.Queue[StreamResponse | None] = asyncio.Queue()
    for item in initial:
        events.put_nowait(item)
    sent: list[SendMessageRequest] = []
    started = asyncio.Event()
    yielded = asyncio.Event()

    async def _open(_: StreamRequest) -> AsyncGenerator[StreamResponse, None]:
        started.set()
        while (event := await events.get()) is not None:
            yield event
            yielded.set()

    async def _send(request: SendMessageRequest) -> SendMessageResponse:
        sent.append(request)
        return (
            await send_message(request)
            if send_message is not None
            else SEND_TASK
        )

    return HttpLiveStream(first, _open, _send), events, sent, started, yielded


async def _read(stream: LiveStream) -> list[StreamResponse]:
    return [response async for response in stream.responses()]


@pytest.mark.asyncio
@pytest.mark.parametrize('binding', BINDINGS)
@pytest.mark.parametrize(
    ('opening', 'expected', 'rest_suffix'),
    [
        (_message('start'), [TASK, WORKING, DONE], '/message:live'),
        (
            StreamRequest(
                tenant='acme', subscribe=SubscribeToTaskRequest(id='t-1')
            ),
            [TASK, DONE],
            '/acme/message:live',
        ),
        (
            _message('more', task_id='t-1'),
            [TASK, WORKING, DONE],
            '/message:live',
        ),
    ],
    ids=['new-task', 'subscribe', 'existing-task'],
)
async def test_opening_streams_events(
    binding: str,
    opening: StreamRequest,
    expected: list[StreamResponse],
    rest_suffix: str,
) -> None:
    agent = _Agent(binding)
    for event in (*expected, None):
        agent.events.put_nowait(event)
    async with _client(agent) as http:
        stream = await _transport(binding, http).send_live_message(opening)
        responses = await _read(stream)
        await stream.close()

    assert responses == expected
    [call] = agent.streams
    assert call.method == 'POST'
    assert str(call.url) == (
        f'{URL}{rest_suffix}' if binding == 'rest' else URL
    )
    assert agent.stream_body(call) == opening
    assert call.headers['a2a-version']
    assert agent.sends == []


@pytest.mark.asyncio
async def test_failed_send_raises_and_the_stream_goes_on() -> None:
    async def _fail(_: SendMessageRequest) -> SendMessageResponse:
        raise UnsupportedOperationError

    stream, events, sent, _, _ = _live_stream(
        StreamRequest(subscribe=SubscribeToTaskRequest(id='t-1')),
        TASK,
        send_message=_fail,
    )
    responses = aiter(stream.responses())
    assert await anext(responses) == TASK
    with pytest.raises(UnsupportedOperationError):
        await stream.send(_message('input', task_id='t-1'))
    for ev in (WORKING, DONE, None):
        events.put_nowait(ev)
    rest = [response async for response in responses]
    await stream.close()

    assert rest == [WORKING, DONE]
    [req] = sent
    assert req.message.task_id == 't-1'
    assert req.configuration.return_immediately is True


@pytest.mark.asyncio
async def test_send_answer_without_a_task_raises() -> None:
    async def _reply(_: SendMessageRequest) -> SendMessageResponse:
        return SEND_MESSAGE

    stream, _, sent, _, _ = _live_stream(
        StreamRequest(subscribe=SubscribeToTaskRequest(id='t-1')),
        TASK,
        send_message=_reply,
    )
    assert await anext(aiter(stream.responses())) == TASK
    with pytest.raises(A2AClientError, match='did not return a task'):
        await stream.send(_message('input'))
    await stream.close()

    [req] = sent
    assert req.message.task_id == 't-1'
    assert req.configuration.return_immediately is True


@pytest.mark.asyncio
async def test_send_answer_is_not_delivered_while_streaming() -> None:
    stream, events, sent, _, _ = _live_stream(_message('start'), TASK)
    responses = aiter(stream.responses())
    assert await anext(responses) == TASK
    result = await stream.send(_message('input', task_id='t-1'))
    events.put_nowait(DONE)
    events.put_nowait(None)
    rest = [response async for response in responses]
    await stream.close()

    assert result is None
    assert rest == [DONE]
    assert len(sent) == 1


@pytest.mark.asyncio
async def test_send_after_done_sending_raises() -> None:
    stream, _, sent, _, _ = _live_stream(_message('start'))
    await stream.done_sending()
    with pytest.raises(A2AClientError, match='done_sending'):
        await stream.send(_message('late', task_id='t-1'))
    await stream.close()
    assert sent == []


@pytest.mark.asyncio
async def test_close_ends_a_waiting_reader() -> None:
    received = asyncio.Event()
    stream, _, _, _, _ = _live_stream(_message('start'), TASK)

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
@pytest.mark.parametrize(
    ('bad_request', 'match'),
    [
        (StreamRequest(subscribe=SubscribeToTaskRequest(id='t-1')), None),
        (StreamRequest(), None),
        (StreamRequest(request=SendMessageRequest()), None),
        (_message('wrong', task_id='t-2'), 'bound to task'),
        (
            _message('stray', tenant='acme'),
            "has no tenant; cannot send for tenant 'acme'",
        ),
    ],
    ids=[
        'subscribe',
        'empty',
        'no-message',
        'different-task-id',
        'tenant-on-tenantless',
    ],
)
async def test_send_rejects_non_request_payload_without_wire_call(
    bad_request: StreamRequest, match: str | None
) -> None:
    stream, _, sent, _, _ = _live_stream(_message('start'), TASK)
    assert await anext(aiter(stream.responses())) == TASK
    with pytest.raises(A2AClientError, match=match):
        await stream.send(bad_request)
    await stream.close()
    assert sent == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'first',
    [
        StreamRequest(
            tenant='acme', subscribe=SubscribeToTaskRequest(id='t-1')
        ),
        _message('start', inner_tenant='acme'),
    ],
    ids=['outer-tenant', 'inner-request-tenant'],
)
async def test_send_carries_opening_tenant_and_rejects_other_tenant(
    first: StreamRequest,
) -> None:
    stream, _, sent, _, _ = _live_stream(first, TASK)
    assert await anext(aiter(stream.responses())) == TASK
    await stream.send(_message('omitted'))
    await stream.send(_message('with-task', task_id='t-1'))
    await stream.send(_message('same-tenant', tenant='acme'))
    for bad, match in (
        (
            _message('other', tenant='other'),
            "bound to tenant 'acme', not 'other'",
        ),
        (
            _message('inner-other', inner_tenant='other'),
            "bound to tenant 'acme', not 'other'",
        ),
        (
            _message('disagree', tenant='acme', inner_tenant='other'),
            'different tenants',
        ),
    ):
        with pytest.raises(A2AClientError, match=match):
            await stream.send(bad)
    await stream.close()

    assert len(sent) == 3
    for req in sent:
        assert req.tenant == 'acme'
        assert req.message.task_id == 't-1'
        assert req.configuration.return_immediately is True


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
        assert await anext(aiter(stream.responses())) == TASK
        await stream.send(caller_request)
        await stream.close()

    assert caller_request.tenant == ''
    assert caller_request.request.tenant == ''
    assert caller_request.request.message.task_id == ''
    assert caller_request.request.configuration.return_immediately is False
    [call] = agent.sends
    assert call.headers['x-trace'] == 'trace-42'


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'opening',
    [
        _message('continue', task_id='t-1'),
        StreamRequest(subscribe=SubscribeToTaskRequest(id='t-1')),
    ],
    ids=['existing-task-request', 'subscribe-without-generation'],
)
async def test_send_waits_for_first_event(opening: StreamRequest) -> None:
    stream, events, sent, started, _ = _live_stream(opening)
    await asyncio.wait_for(started.wait(), timeout=5)
    send_task = asyncio.create_task(stream.send(_message('next')))
    try:
        for _ in range(5):
            await asyncio.sleep(0)
        assert not send_task.done()
        assert sent == []
        events.put_nowait(TASK)
        await asyncio.wait_for(send_task, timeout=5)
    finally:
        if not send_task.done():
            send_task.cancel()
            await asyncio.gather(send_task, return_exceptions=True)
        await stream.close()

    assert len(sent) == 1
    assert sent[0].message.task_id == 't-1'


@pytest.mark.asyncio
async def test_send_does_not_wait_for_first_event_on_subscribe_with_generation() -> (
    None
):
    opening = StreamRequest(
        subscribe=SubscribeToTaskRequest(id='t-1', last_seen_generation=3)
    )
    stream, events, sent, started, _ = _live_stream(opening)
    await asyncio.wait_for(started.wait(), timeout=5)
    # No opening snapshot is emitted on the stream; send() still proceeds.
    await asyncio.wait_for(stream.send(_message('next')), timeout=5)
    events.put_nowait(DONE)
    events.put_nowait(None)
    got = await _read(stream)
    await stream.close()

    assert got == [DONE]
    [req] = sent
    assert req.message.task_id == 't-1'
    assert req.configuration.return_immediately is True


@pytest.mark.asyncio
async def test_message_reply_ends_session_before_waiting_send_wakes() -> None:
    stream, events, sent, started, _ = _live_stream(_message('quick'))
    await asyncio.wait_for(started.wait(), timeout=5)
    send_task = asyncio.create_task(stream.send(_message('too-late')))
    try:
        for _ in range(5):
            await asyncio.sleep(0)
        assert not send_task.done()
        # Direct Message reply (no task); leave EOF unsent to prove the
        # Message itself marks the session ended before waking send().
        events.put_nowait(DIRECT_MESSAGE)
        with pytest.raises(A2AClientError, match='live stream has ended'):
            await asyncio.wait_for(send_task, timeout=5)
        got = await _read(stream)
    finally:
        if not send_task.done():
            send_task.cancel()
            await asyncio.gather(send_task, return_exceptions=True)
        await stream.close()

    assert got == [DIRECT_MESSAGE]
    assert sent == []


@pytest.mark.asyncio
async def test_concurrent_sends_are_serialized() -> None:
    first_entered = asyncio.Event()
    release_first = asyncio.Event()
    order: list[str] = []

    async def gated_send(request: SendMessageRequest) -> SendMessageResponse:
        text = request.message.parts[0].text
        order.append(f'start:{text}')
        if text == 'first':
            first_entered.set()
            await release_first.wait()
        order.append(f'end:{text}')
        return SEND_TASK

    stream, _, _, _, _ = _live_stream(
        _message('start'), TASK, send_message=gated_send
    )
    assert await anext(aiter(stream.responses())) == TASK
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
async def test_unrecognized_first_response_does_not_unblock_send() -> None:
    stream, events, sent, _, yielded = _live_stream(
        _message('start'), StreamResponse()
    )
    await asyncio.wait_for(yielded.wait(), timeout=5)
    send_task = asyncio.create_task(stream.send(_message('next')))
    try:
        for _ in range(5):
            await asyncio.sleep(0)
        assert not send_task.done()
        events.put_nowait(TASK)
        await asyncio.wait_for(send_task, timeout=5)
        events.put_nowait(DONE)
        events.put_nowait(None)
        got = await _read(stream)
    finally:
        if not send_task.done():
            send_task.cancel()
            await asyncio.gather(send_task, return_exceptions=True)
        await stream.close()

    assert len(sent) == 1
    assert got == [TASK, DONE]


@pytest.mark.asyncio
@pytest.mark.parametrize('binding', BINDINGS)
async def test_http_live_opening_and_send_with_artifact_updates(
    binding: str,
) -> None:
    """HTTP live stream learns task ID from artifact updates, binds later updates, and rejects wrong task IDs."""
    agent = _Agent(binding)
    agent.events.put_nowait(TASK)
    agent.answers.extend([SEND_TASK, SEND_TASK])

    def _art(artifact_id: str, task_id: str = '') -> TaskArtifactUpdateEvent:
        return TaskArtifactUpdateEvent(
            task_id=task_id,
            artifact=Artifact(
                artifact_id=artifact_id, parts=[Part(text=artifact_id)]
            ),
        )

    opening = StreamRequest(
        request=SendMessageRequest(artifact_updates=[_art('open', 't-1')])
    )
    msg_and_art = StreamRequest(
        request=SendMessageRequest(
            message=Message(
                message_id='m-1',
                role=Role.ROLE_USER,
                parts=[Part(text='hi')],
            ),
            artifact_updates=[_art('a-1')],
        )
    )
    art_only = StreamRequest(
        request=SendMessageRequest(artifact_updates=[_art('a-2')])
    )
    wrong_art_only = StreamRequest(
        request=SendMessageRequest(artifact_updates=[_art('bad', 't-2')])
    )
    wrong_art_with_msg = StreamRequest(
        request=SendMessageRequest(
            message=Message(
                message_id='m-2',
                role=Role.ROLE_USER,
                parts=[Part(text='hi')],
            ),
            artifact_updates=[_art('bad2', 't-2')],
        )
    )

    async with httpx_lib.AsyncClient(
        transport=httpx_lib.MockTransport(agent.handle)
    ) as http:
        stream = await _transport(binding, http).send_live_message(opening)
        # Task ID is known right from the opening request's artifact updates,
        # before even reading the first SSE event.
        await stream.send(msg_and_art)
        await stream.send(art_only)
        with pytest.raises(A2AClientError, match='bound to task'):
            await stream.send(wrong_art_only)
        with pytest.raises(A2AClientError, match='bound to task'):
            await stream.send(wrong_art_with_msg)
        await stream.close()

    assert len(agent.sends) == 2
    sent1 = agent.send_body(agent.sends[0])
    assert sent1.configuration.return_immediately is True
    assert sent1.message.task_id == 't-1'
    assert [u.task_id for u in sent1.artifact_updates] == ['t-1']

    sent2 = agent.send_body(agent.sends[1])
    assert sent2.configuration.return_immediately is True
    assert not sent2.HasField('message')
    assert [
        (u.task_id, u.artifact.artifact_id) for u in sent2.artifact_updates
    ] == [('t-1', 'a-2')]
