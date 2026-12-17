"""SendLiveMessage over REST and JSON-RPC, against `DefaultRequestHandlerV2`."""

import asyncio
import json

from collections.abc import AsyncGenerator, AsyncIterator
from typing import Any

import pytest
import pytest_asyncio

from a2a.helpers.proto_helpers import new_task_from_user_message
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.context import ServerCallContext
from a2a.server.events import EventQueue, TaskEvent
from a2a.server.request_handlers import (
    DefaultRequestHandlerV2,
    RequestHandler,
)
from a2a.server.routes import create_jsonrpc_routes
from a2a.server.routes.rest_routes import create_rest_routes
from a2a.server.tasks import TaskUpdater
from a2a.server.tasks.inmemory_task_store import InMemoryTaskStore
from a2a.types.a2a_pb2 import (
    AgentCapabilities,
    AgentCard,
    Message,
    Part,
    Role,
    SendMessageConfiguration,
    SendMessageRequest,
    StreamError,
    StreamRequest,
    StreamResponse,
    SubscribeToTaskRequest,
    Task,
    TaskState,
    TaskView,
)
from a2a.utils import constants
from a2a.utils._httpx_compat import httpx_lib
from a2a.utils.errors import InvalidParamsError
from google.protobuf.json_format import MessageToDict, ParseDict
from starlette.applications import Starlette


pytestmark = pytest.mark.httpx2

TIMEOUT = 10
BINDINGS = ['rest', 'jsonrpc']


class _Agent(AgentExecutor):
    """`hold` waits for `gate`, `read` reads input until `done`, `finish` completes."""

    def __init__(self) -> None:
        self.seen: list[str] = []
        self.executions = 0
        self.gate = asyncio.Event()
        self.holding = asyncio.Event()
        self.reading = asyncio.Event()

    async def execute(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        self.executions += 1
        text = context.get_user_input()
        self.seen.append(text)
        task = context.current_task
        if task is None:
            task = new_task_from_user_message(context.message)
            await event_queue.enqueue_event(task)
        updater = TaskUpdater(event_queue, task.id, task.context_id)
        await updater.start_work()
        words = text.split()
        if 'hold' in words:
            self.holding.set()
            await self.gate.wait()
        if 'read' in words:
            self.reading.set()
            async for item in context.inputs:
                got = item.message.parts[0].text
                self.seen.append(got)
                if got == 'done':
                    break
        if 'finish' in words or 'done' in self.seen:
            await updater.complete()
        else:
            await updater.requires_input()

    async def cancel(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        del context, event_queue


class _Handler(DefaultRequestHandlerV2):
    """Signals once a live stream has sent its first event."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.streaming = asyncio.Event()

    async def on_send_live_message(
        self, requests: AsyncIterator[StreamRequest], context: ServerCallContext
    ) -> AsyncGenerator[TaskEvent | StreamError, None]:
        async for event in super().on_send_live_message(requests, context):
            yield event
            self.streaming.set()


class _NoLiveHandler(DefaultRequestHandlerV2):
    """A handler that keeps the `RequestHandler` defaults for live messages."""

    on_send_live_message = RequestHandler.on_send_live_message
    on_send_live_input = RequestHandler.on_send_live_input


def _card() -> AgentCard:
    return AgentCard(
        name='Live Agent',
        description='SendLiveMessage over HTTP.',
        version='1.0.0',
        capabilities=AgentCapabilities(streaming=True),
        default_input_modes=['text/plain'],
        default_output_modes=['text/plain'],
    )


def _send(text: str, task_id: str = '') -> SendMessageRequest:
    return SendMessageRequest(
        message=Message(
            role=Role.ROLE_USER,
            message_id=f'msg-{text}',
            task_id=task_id,
            parts=[Part(text=text)],
        )
    )


def _started(text: str) -> SendMessageRequest:
    request = _send(text)
    request.configuration.CopyFrom(
        SendMessageConfiguration(return_immediately=True)
    )
    return request


class Server:
    def __init__(
        self, agent: _Agent, handler: DefaultRequestHandlerV2, http: Any
    ) -> None:
        self.agent = agent
        self.handler = handler
        self.http = http

    async def call(
        self, binding: str, request: StreamRequest
    ) -> tuple[int, str, Any]:
        """Posts one `StreamRequest`; returns `(status, content type, body)`.

        A stream body is the list of its event payloads.
        """
        payload = MessageToDict(request)
        if binding == 'rest':
            response = await self.http.post('/message:live', json=payload)
        else:
            response = await self.http.post(
                '/jsonrpc',
                json={
                    'jsonrpc': '2.0',
                    'id': 7,
                    'method': 'SendLiveMessage',
                    'params': payload,
                },
            )
        content_type = response.headers['content-type']
        if content_type.startswith('text/event-stream'):
            body: Any = [
                json.loads(line[len('data:') :])
                for line in response.text.splitlines()
                if line.startswith('data:')
            ]
        else:
            body = response.json()
        return response.status_code, content_type, body

    async def live_input(
        self, binding: str, request: StreamRequest
    ) -> StreamResponse:
        """Posts a follow-up call; returns its single `StreamResponse`."""
        status, content_type, body = await self.call(binding, request)
        assert status == 200, body
        if binding == 'rest':
            assert content_type.startswith(constants.A2A_JSON_MEDIA_TYPE)
        else:
            assert body['id'] == 7
            assert 'error' not in body, body
            body = body['result']
        return ParseDict(body, StreamResponse())

    async def fails(
        self, binding: str, request: StreamRequest
    ) -> tuple[int, dict[str, Any]]:
        """Posts a call that must fail; returns `(status, error)`.

        For REST the status is the HTTP status and `error` the REST error
        payload; for JSON-RPC the status is the JSON-RPC error code.
        """
        status, content_type, body = await self.call(binding, request)
        assert not content_type.startswith('text/event-stream'), body
        if binding == 'rest':
            return status, body['error']
        assert status == 200
        assert body['id'] == 7
        assert 'result' not in body, body
        return body['error']['code'], body['error']


def _rest_reason(error: dict[str, Any]) -> str:
    return error['details'][0]['reason']


def _events(binding: str, body: list[Any]) -> list[StreamResponse]:
    if binding == 'jsonrpc':
        assert all(item['id'] == 7 for item in body)
        body = [item['result'] for item in body]
    return [ParseDict(item, StreamResponse()) for item in body]


async def _serve(
    handler_type: type[DefaultRequestHandlerV2] = _Handler,
    live_input: bool = True,
) -> AsyncGenerator[Server, None]:
    agent = _Agent()
    handler = handler_type(
        agent_executor=agent,
        task_store=InMemoryTaskStore(),
        agent_card=_card(),
        live_input=live_input,
    )
    app = Starlette(
        routes=[
            *create_jsonrpc_routes(request_handler=handler, rpc_url='/jsonrpc'),
            *create_rest_routes(request_handler=handler),
        ]
    )
    async with httpx_lib.AsyncClient(
        transport=httpx_lib.ASGITransport(app=app),
        base_url='http://testserver',
        headers={constants.VERSION_HEADER: constants.PROTOCOL_VERSION_CURRENT},
        timeout=TIMEOUT,
    ) as http:
        try:
            yield Server(agent, handler, http)
        finally:
            agent.gate.set()
            await handler.aclose()


@pytest_asyncio.fixture
async def live() -> AsyncGenerator[Server, None]:
    async for server in _serve():
        yield server


@pytest_asyncio.fixture
async def queued() -> AsyncGenerator[Server, None]:
    async for server in _serve(live_input=False):
        yield server


@pytest.mark.asyncio
@pytest.mark.parametrize('binding', BINDINGS)
async def test_new_task_opens_a_stream_until_the_task_ends(
    live: Server, binding: str
) -> None:
    status, content_type, body = await asyncio.wait_for(
        live.call(binding, StreamRequest(request=_send('finish'))), TIMEOUT
    )

    assert status == 200
    assert content_type.startswith('text/event-stream')
    events = _events(binding, body)
    assert events[0].HasField('task')
    assert events[-1].status_update.status.state == (
        TaskState.TASK_STATE_COMPLETED
    )
    assert not [e for e in events if e.HasField('error')]


@pytest.mark.asyncio
@pytest.mark.parametrize('binding', BINDINGS)
async def test_subscribe_opens_a_stream(live: Server, binding: str) -> None:
    task = await live.handler.on_message_send(
        _started('hold finish'), ServerCallContext()
    )
    await asyncio.wait_for(live.agent.holding.wait(), TIMEOUT)

    call = asyncio.create_task(
        live.call(
            binding, StreamRequest(subscribe=SubscribeToTaskRequest(id=task.id))
        )
    )
    await asyncio.wait_for(live.handler.streaming.wait(), TIMEOUT)  # type: ignore[attr-defined]
    live.agent.gate.set()
    status, content_type, body = await asyncio.wait_for(call, TIMEOUT)

    assert status == 200
    assert content_type.startswith('text/event-stream')
    events = _events(binding, body)
    assert events[0].task.id == task.id
    assert events[-1].status_update.status.state == (
        TaskState.TASK_STATE_COMPLETED
    )


@pytest.mark.asyncio
@pytest.mark.parametrize('binding', BINDINGS)
async def test_input_to_a_running_task_reaches_the_agent(
    live: Server, binding: str
) -> None:
    task = await live.handler.on_message_send(
        _started('read'), ServerCallContext()
    )
    await asyncio.wait_for(live.agent.reading.wait(), TIMEOUT)

    response = await asyncio.wait_for(
        live.live_input(binding, StreamRequest(request=_send('done', task.id))),
        TIMEOUT,
    )

    assert response.task.id == task.id
    assert 'done' in [m.parts[0].text for m in response.task.history]
    assert live.agent.seen == ['read', 'done']
    assert live.agent.executions == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('binding', BINDINGS)
async def test_follow_up_while_the_agent_works_fails_without_live_input(
    queued: Server, binding: str
) -> None:
    task = await queued.handler.on_message_send(
        _started('hold'), ServerCallContext()
    )
    await asyncio.wait_for(queued.agent.holding.wait(), TIMEOUT)

    status, error = await asyncio.wait_for(
        queued.fails(binding, StreamRequest(request=_send('busy', task.id))),
        TIMEOUT,
    )

    if binding == 'rest':
        assert status == 400
        assert _rest_reason(error) == 'UNSUPPORTED_OPERATION'
    else:
        assert status == -32004
    assert queued.agent.seen == ['hold']


@pytest.mark.asyncio
@pytest.mark.parametrize('binding', BINDINGS)
async def test_follow_up_to_a_terminal_task_fails_the_call(
    live: Server, binding: str
) -> None:
    task = await live.handler.on_message_send(
        _send('finish'), ServerCallContext()
    )
    assert isinstance(task, Task)
    assert task.status.state == TaskState.TASK_STATE_COMPLETED

    status, error = await live.fails(
        binding, StreamRequest(request=_send('late', task.id))
    )

    if binding == 'rest':
        assert status == 400
        assert _rest_reason(error) == 'UNSUPPORTED_OPERATION'
    else:
        assert status == -32004
    assert error['message'] == (
        f'Task {task.id} is in terminal state: TASK_STATE_COMPLETED'
    )


@pytest.mark.asyncio
@pytest.mark.parametrize('binding', BINDINGS)
async def test_invalid_follow_up_fails_the_call(
    live: Server, binding: str
) -> None:
    task = await live.handler.on_message_send(
        _started('read'), ServerCallContext()
    )
    await asyncio.wait_for(live.agent.reading.wait(), TIMEOUT)
    request = _send('stray', task.id)
    request.message.context_id = 'another-context'

    status, error = await live.fails(binding, StreamRequest(request=request))

    if binding == 'rest':
        assert status == 400
        assert _rest_reason(error) == 'INVALID_PARAMS'
        assert error['status'] == 'INVALID_ARGUMENT'
    else:
        assert status == -32602
    assert error['message'] == (
        f'Context another-context does not match context '
        f'{task.context_id} of task {task.id}'
    )
    assert live.agent.seen == ['read']


@pytest.mark.asyncio
@pytest.mark.parametrize('binding', BINDINGS)
async def test_follow_up_with_a_stale_generation_fails_the_call(
    live: Server, binding: str
) -> None:
    task = await live.handler.on_message_send(
        _started('read'), ServerCallContext()
    )
    await asyncio.wait_for(live.agent.reading.wait(), TIMEOUT)
    request = _send('stale', task.id)
    request.configuration.if_generation_match = 999

    status, error = await live.fails(binding, StreamRequest(request=request))

    if binding == 'rest':
        assert status == 409
        assert _rest_reason(error) == 'TASK_GENERATION_MISMATCH'
    else:
        assert status == -32010
    assert live.agent.seen == ['read']


@pytest.mark.asyncio
@pytest.mark.parametrize('binding', BINDINGS)
async def test_input_to_a_missing_task_fails_the_call(
    live: Server, binding: str
) -> None:
    status, _, body = await live.call(
        binding, StreamRequest(request=_send('hello', 'missing'))
    )

    if binding == 'rest':
        assert status == 404
        assert body['error']['status'] == 'NOT_FOUND'
    else:
        assert status == 200
        assert body['error']['code'] == -32001
        assert 'result' not in body


@pytest.mark.asyncio
@pytest.mark.parametrize('binding', BINDINGS)
async def test_empty_payload_fails_the_call(live: Server, binding: str) -> None:
    status, error = await live.fails(binding, StreamRequest())

    if binding == 'rest':
        assert status == 400
        assert _rest_reason(error) == 'INVALID_PARAMS'
    else:
        assert status == -32602
    assert error['message'] == 'The request has no payload'


@pytest.mark.asyncio
@pytest.mark.parametrize('binding', BINDINGS)
@pytest.mark.parametrize(
    'request_',
    [
        StreamRequest(request=_send('hello')),
        StreamRequest(request=_send('hello', 'task-1')),
    ],
    ids=['stream', 'input'],
)
async def test_handler_without_live_support_fails_the_call(
    binding: str, request_: StreamRequest
) -> None:
    async for server in _serve(_NoLiveHandler):
        status, _, body = await server.call(binding, request_)

        if binding == 'rest':
            assert status == 400
            assert body['error']['details'][0]['reason'] == (
                'UNSUPPORTED_OPERATION'
            )
        else:
            assert body['error']['code'] == -32004


@pytest.mark.asyncio
async def test_send_live_input_without_a_stream_returns_the_saved_task() -> (
    None
):
    agent = _Agent()
    handler = DefaultRequestHandlerV2(
        agent_executor=agent,
        task_store=InMemoryTaskStore(),
        agent_card=_card(),
        live_input=True,
    )
    context = ServerCallContext()
    try:
        task = await handler.on_message_send(_started('read'), context)
        await asyncio.wait_for(agent.reading.wait(), TIMEOUT)

        with pytest.raises(InvalidParamsError):
            await handler.on_send_live_input(
                StreamRequest(request=SendMessageRequest()), context
            )
        request = _send('more', task.id)
        request.configuration.history_length = 1
        saved = await asyncio.wait_for(
            handler.on_send_live_input(StreamRequest(request=request), context),
            TIMEOUT,
        )
    finally:
        await handler.aclose()

    assert isinstance(saved, Task)
    assert saved.id == task.id
    assert [m.parts[0].text for m in saved.history] == ['more']


@pytest.mark.asyncio
async def test_send_live_input_applies_task_view() -> None:
    agent = _Agent()
    handler = DefaultRequestHandlerV2(
        agent_executor=agent,
        task_store=InMemoryTaskStore(),
        agent_card=_card(),
        live_input=True,
    )
    context = ServerCallContext()
    try:
        task = await handler.on_message_send(_started('read'), context)
        await asyncio.wait_for(agent.reading.wait(), TIMEOUT)

        request = _send('more', task.id)
        request.configuration.task_view = TaskView.TASK_VIEW_SUMMARY
        saved = await asyncio.wait_for(
            handler.on_send_live_input(StreamRequest(request=request), context),
            TIMEOUT,
        )
    finally:
        await handler.aclose()

    assert isinstance(saved, Task)
    assert saved.id == task.id
    assert not saved.history
    assert not saved.timeline
