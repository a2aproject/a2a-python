"""SendLiveMessage over REST and JSON-RPC, against `DefaultRequestHandlerV2`."""

import asyncio
import json

from collections.abc import AsyncGenerator
from contextlib import aclosing
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from a2a import plugins
from a2a.helpers.proto_helpers import new_task_from_user_message
from a2a.plugins import ServerRequest, ServerResponse
from a2a.server.agent_execution import (
    AgentExecutor,
    RequestContext,
    _live_inbox as live_inbox_mod,
)
from a2a.server.cluster.version import TaskVersion
from a2a.server.cluster.work_queue import Admission, Outcome
from a2a.server.context import ServerCallContext
from a2a.server.events import EventQueue, TaskEvent
from a2a.server.request_handlers import (
    DefaultRequestHandlerV2,
    RequestHandler,
)
from a2a.server.request_handlers.live_session import (
    LiveStreamHandler,
    LiveStreamHost,
)
from a2a.server.routes import create_jsonrpc_routes
from a2a.server.routes.rest_routes import create_rest_routes
from a2a.server.tasks import TaskUpdater
from a2a.server.tasks.inmemory_task_store import InMemoryTaskStore
from a2a.types.a2a_pb2 import (
    AgentCapabilities,
    AgentCard,
    Artifact,
    Message,
    Part,
    Role,
    SendMessageConfiguration,
    SendMessageRequest,
    StreamError,
    StreamRequest,
    StreamResponse,
    Task,
    TaskArtifactUpdateEvent,
    TaskState,
    TaskStatusUpdateEvent,
)
from a2a.utils import constants
from a2a.utils._httpx_compat import httpx_lib
from a2a.utils.errors import (
    A2AError,
    InvalidParamsError,
    UnavailableError,
    UnsupportedOperationError,
)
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


class _LiveAgent(_Agent):
    @property
    def supports_live_input(self) -> bool:
        return True


class _Handler(DefaultRequestHandlerV2):
    """Signals once an HTTP live stream has sent its first event."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.streaming = asyncio.Event()

    async def on_open_live_stream(
        self, params: StreamRequest, context: ServerCallContext
    ) -> AsyncGenerator[TaskEvent, None]:
        async for event in super().on_open_live_stream(params, context):
            yield event
            self.streaming.set()


class _NoLiveHandler(DefaultRequestHandlerV2):
    """A handler that keeps the `RequestHandler` defaults for live messages."""

    on_send_live_message = RequestHandler.on_send_live_message
    on_open_live_stream = RequestHandler.on_open_live_stream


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


async def _collect(
    stream: AsyncGenerator[TaskEvent, None],
) -> list[TaskEvent]:
    async with aclosing(stream) as items:
        return [event async for event in items]


def _stub_host(admission: Admission) -> LiveStreamHost:
    async def _forwarded(*_args: Any) -> AsyncGenerator[TaskEvent, None]:
        if False:
            yield Task(id='t-1')

    return LiveStreamHost(
        plugins=plugins.sequential(),
        agent_card=_card(),
        validate_required_extensions=False,
        task_streams=cast('Any', SimpleNamespace()),
        validate_send=AsyncMock(return_value=('t-1', None)),
        submit_work=AsyncMock(return_value=admission),
        forwarded_new_task_events=_forwarded,
    )


class Server:
    def __init__(self, agent: _Agent, handler: _Handler, http: Any) -> None:
        self.agent = agent
        self.handler = handler
        self.http = http

    async def call_raw(
        self, binding: str, payload: dict[str, Any]
    ) -> tuple[int, str, Any]:
        """Posts a raw JSON payload; returns `(status, content type, body)`."""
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

    async def call(
        self, binding: str, request: StreamRequest
    ) -> tuple[int, str, Any]:
        """Posts one `StreamRequest`; returns `(status, content type, body)`.

        A stream body is the list of its event payloads.
        """
        return await self.call_raw(binding, MessageToDict(request))

    async def fails(
        self, binding: str, request: StreamRequest
    ) -> tuple[int, dict[str, Any]]:
        """Posts a call that must fail; returns `(status, error)`.

        For REST the status is the HTTP status and `error` the REST error
        payload; for JSON-RPC the status is the JSON-RPC error code.
        """
        return await self.fails_raw(binding, MessageToDict(request))

    async def fails_raw(
        self, binding: str, payload: dict[str, Any]
    ) -> tuple[int, dict[str, Any]]:
        """Posts a raw payload that must fail without opening a stream."""
        status, content_type, body = await self.call_raw(binding, payload)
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


async def _serve(live_input: bool = True) -> AsyncGenerator[Server, None]:
    agent: _Agent = _LiveAgent() if live_input else _Agent()
    handler = _Handler(
        agent_executor=agent,
        task_store=InMemoryTaskStore(),
        agent_card=_card(),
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
async def test_opening_request_to_existing_idle_task_opens_a_stream(
    live: Server, binding: str
) -> None:
    task = await live.handler.on_message_send(
        _send('first'), ServerCallContext()
    )
    assert isinstance(task, Task)
    assert task.status.state == TaskState.TASK_STATE_INPUT_REQUIRED

    status, content_type, body = await asyncio.wait_for(
        live.call(binding, StreamRequest(request=_send('finish', task.id))),
        TIMEOUT,
    )

    assert status == 200
    assert content_type.startswith('text/event-stream')
    events = _events(binding, body)
    assert events[0].HasField('task')
    assert events[0].task.id == task.id
    assert 'finish' in [m.parts[0].text for m in events[0].task.history]
    assert events[-1].status_update.status.state == (
        TaskState.TASK_STATE_COMPLETED
    )
    assert not [e for e in events if e.HasField('error')]


@pytest.mark.asyncio
async def test_opening_request_to_a_running_task_opens_a_stream(
    live: Server,
) -> None:
    task = await live.handler.on_message_send(
        _started('read'), ServerCallContext()
    )
    await asyncio.wait_for(live.agent.reading.wait(), TIMEOUT)

    events = await asyncio.wait_for(
        _collect(
            live.handler.on_open_live_stream(
                StreamRequest(request=_send('done', task.id)),
                ServerCallContext(),
            )
        ),
        TIMEOUT,
    )

    assert isinstance(events[0], Task)
    assert events[0].id == task.id
    assert 'done' in [m.parts[0].text for m in events[0].history]
    assert isinstance(events[-1], TaskStatusUpdateEvent)
    assert events[-1].status.state == TaskState.TASK_STATE_COMPLETED
    assert not [e for e in events if isinstance(e, StreamError)]
    assert live.agent.seen == ['read', 'done']
    assert live.agent.executions == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('binding', BINDINGS)
async def test_opening_request_while_the_agent_works_fails_without_live_input(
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
        assert status == 503
        assert _rest_reason(error) == 'UNAVAILABLE'
    else:
        assert status == -32603
    assert queued.agent.seen == ['hold']


@pytest.mark.asyncio
async def test_opening_request_when_inbox_is_full_fails(
    live: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(live_inbox_mod, '_MAX_UNREAD_INPUTS', 1)
    task = await live.handler.on_message_send(
        _started('hold'), ServerCallContext()
    )
    await asyncio.wait_for(live.agent.holding.wait(), TIMEOUT)

    # First opening input fills the inbox of capacity 1 while the turn holds.
    async with aclosing(
        live.handler.on_open_live_stream(
            StreamRequest(request=_send('first-unread', task.id)),
            ServerCallContext(),
        )
    ) as first:
        await asyncio.wait_for(anext(first), TIMEOUT)
        # Second opening input is declined with RESOURCE_EXHAUSTED -> UnavailableError.
        async with aclosing(
            live.handler.on_open_live_stream(
                StreamRequest(request=_send('overflow', task.id)),
                ServerCallContext(),
            )
        ) as overflow:
            with pytest.raises(UnavailableError):
                await asyncio.wait_for(anext(overflow), TIMEOUT)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('case', 'expected_error'),
    [
        ('context-mismatch', InvalidParamsError),
        ('terminal-task', UnsupportedOperationError),
    ],
)
async def test_invalid_opening_request_fails_the_call(
    live: Server, case: str, expected_error: type[A2AError]
) -> None:
    ctx = ServerCallContext()
    if case == 'context-mismatch':
        task = await live.handler.on_message_send(_started('read'), ctx)
        await asyncio.wait_for(live.agent.reading.wait(), TIMEOUT)
        request = _send('stray', task.id)
        request.message.context_id = 'another-context'
        expected_msg = (
            f'Context another-context does not match context '
            f'{task.context_id} of task {task.id}'
        )
    else:
        task = await live.handler.on_message_send(_send('finish'), ctx)
        assert isinstance(task, Task)
        assert task.status.state == TaskState.TASK_STATE_COMPLETED
        request = _send('late', task.id)
        expected_msg = (
            f'Task {task.id} is in terminal state: TASK_STATE_COMPLETED'
        )

    async with aclosing(
        live.handler.on_open_live_stream(StreamRequest(request=request), ctx)
    ) as stream:
        with pytest.raises(expected_error) as exc_info:
            await anext(stream)

    assert exc_info.value.message == expected_msg
    if case == 'context-mismatch':
        assert live.agent.seen == ['read']


@pytest.mark.asyncio
async def test_opening_request_declined_terminal_by_consumer_fails() -> None:
    """When the task reaches a terminal state after admission, downlink closes and no stream opens."""
    loop = asyncio.get_running_loop()
    turn_start: asyncio.Future[TaskVersion] = loop.create_future()
    turn_start.cancel()
    outcome: asyncio.Future[Outcome] = loop.create_future()
    outcome.set_result(
        Outcome(
            stream_error=StreamError(
                code='FAILED_PRECONDITION',
                message='Task ended before taking input',
            )
        )
    )
    downlink = SimpleNamespace(aclose=AsyncMock())
    admission = Admission(
        events=cast('Any', downlink),
        outcome=outcome,
        turn_start=turn_start,
    )
    handler = LiveStreamHandler(_stub_host(admission), ServerCallContext())

    async with aclosing(
        handler.run_single(StreamRequest(request=_send('late', 't-1')))
    ) as stream:
        with pytest.raises(UnsupportedOperationError) as exc_info:
            await asyncio.wait_for(anext(stream), TIMEOUT)

    assert exc_info.value.message == 'Task ended before taking input'
    downlink.aclose.assert_awaited_once()


@pytest.mark.asyncio
async def test_opening_request_forwarded_outcome_a2a_error_fails() -> None:
    """An A2AError from a forwarded outcome surfaces as the ordinary error response."""
    loop = asyncio.get_running_loop()
    outcome: asyncio.Future[Outcome] = loop.create_future()
    outcome.set_exception(
        UnavailableError(message='Owner replica did not answer in time')
    )
    admission = Admission(
        events=None, outcome=outcome, turn_start=loop.create_future()
    )
    handler = LiveStreamHandler(_stub_host(admission), ServerCallContext())

    async with aclosing(
        handler.run_single(StreamRequest(request=_send('fwd', 't-1')))
    ) as stream:
        with pytest.raises(UnavailableError) as exc_info:
            await asyncio.wait_for(anext(stream), TIMEOUT)

    assert exc_info.value.message == 'Owner replica did not answer in time'


@pytest.mark.asyncio
async def test_outcome_failure_after_save_writes_no_stream_error() -> None:
    """Once the opening input is saved, a later outcome failure emits no StreamError."""
    loop = asyncio.get_running_loop()
    turn_start: asyncio.Future[TaskVersion] = loop.create_future()
    turn_start.set_result(TaskVersion(1))
    outcome_cancelled = asyncio.Event()
    fail_outcome = asyncio.Event()
    outcome_error: asyncio.Future[Outcome] = loop.create_future()

    async def _outcome() -> Outcome:
        try:
            await fail_outcome.wait()
            return await asyncio.shield(outcome_error)
        except asyncio.CancelledError:
            outcome_cancelled.set()
            raise

    async def _events_gen() -> AsyncGenerator[TaskEvent, None]:
        yield Task(id='t-1', context_id='ctx-1')
        await asyncio.wait_for(outcome_cancelled.wait(), TIMEOUT)
        outcome_error.set_result(
            Outcome(
                stream_error=StreamError(
                    code='UNAVAILABLE', message='dropped after save'
                )
            )
        )
        fail_outcome.set()
        completed = Task(id='t-1', context_id='ctx-1')
        completed.status.state = TaskState.TASK_STATE_COMPLETED
        yield completed

    admission = Admission(
        events=_events_gen(),
        outcome=asyncio.create_task(_outcome()),
        turn_start=turn_start,
    )
    handler = LiveStreamHandler(_stub_host(admission), ServerCallContext())

    events = await asyncio.wait_for(
        _collect(
            handler.run_single(
                StreamRequest(request=_send('after-save', 't-1'))
            )
        ),
        TIMEOUT,
    )

    assert len(events) == 2
    assert isinstance(events[0], Task)
    assert isinstance(events[1], Task)
    assert events[1].status.state == TaskState.TASK_STATE_COMPLETED
    assert not [e for e in events if isinstance(e, StreamError)]
    assert outcome_cancelled.is_set()


@pytest.mark.asyncio
async def test_unread_saved_input_when_turn_finishes_writes_no_stream_error(
    live: Server,
) -> None:
    """A real turn finishing without reading saved opening input emits no StreamError."""
    task = await live.handler.on_message_send(
        _started('hold finish'), ServerCallContext()
    )
    await asyncio.wait_for(live.agent.holding.wait(), TIMEOUT)

    call = asyncio.create_task(
        _collect(
            live.handler.on_open_live_stream(
                StreamRequest(request=_send('unread', task.id)),
                ServerCallContext(),
            )
        )
    )
    await asyncio.wait_for(live.handler.streaming.wait(), TIMEOUT)
    live.agent.gate.set()
    events = await asyncio.wait_for(call, TIMEOUT)

    assert isinstance(events[0], Task)
    assert isinstance(events[-1], TaskStatusUpdateEvent)
    assert events[-1].status.state == TaskState.TASK_STATE_COMPLETED
    assert not [e for e in events if isinstance(e, StreamError)]


@pytest.mark.asyncio
@pytest.mark.parametrize('binding', BINDINGS)
@pytest.mark.parametrize(
    'payload',
    [{}, {'futureExtension': {'value': 1}}],
    ids=['empty', 'unknown'],
)
async def test_missing_or_unknown_payload_fails_the_call(
    live: Server, binding: str, payload: dict[str, Any]
) -> None:
    status, error = await live.fails_raw(binding, payload)

    if binding == 'rest':
        assert status == 400
        assert _rest_reason(error) == 'INVALID_PARAMS'
    else:
        assert status == -32602
    assert error['message'] == 'Unknown request payload'


@pytest.mark.asyncio
async def test_handler_without_live_support_fails_the_call() -> None:
    handler = _NoLiveHandler(
        agent_executor=_LiveAgent(),
        task_store=InMemoryTaskStore(),
        agent_card=_card(),
    )
    try:
        async with aclosing(
            handler.on_open_live_stream(
                StreamRequest(request=_send('hello')), ServerCallContext()
            )
        ) as stream:
            with pytest.raises(UnsupportedOperationError):
                await anext(stream)
    finally:
        await handler.aclose()


@pytest.mark.asyncio
async def test_open_live_stream_runs_plugin_hooks_after_tenant_binding() -> (
    None
):
    recorded: list[tuple[str, str, str]] = []

    class _Recorder(plugins.ServerPlugin):
        async def before_handler_run(self, request: ServerRequest) -> None:
            recorded.append(('before', request.method, request.context.tenant))

        async def after_handler_run(self, response: ServerResponse) -> None:
            if response.is_final:
                recorded.append(
                    ('after_final', response.method, response.context.tenant)
                )

    handler = DefaultRequestHandlerV2(
        agent_executor=_LiveAgent(),
        task_store=InMemoryTaskStore(),
        agent_card=_card(),
        plugins=plugins.sequential(_Recorder()),
    )
    try:
        events = [
            event
            async for event in handler.on_open_live_stream(
                StreamRequest(tenant='acme', request=_send('finish')),
                ServerCallContext(),
            )
        ]
    finally:
        await handler.aclose()

    assert isinstance(events[-1], TaskStatusUpdateEvent)
    assert events[-1].status.state == TaskState.TASK_STATE_COMPLETED
    assert recorded == [
        ('before', 'send_live_message', 'acme'),
        ('after_final', 'send_live_message', 'acme'),
    ]


@pytest.mark.asyncio
async def test_open_live_stream_shapes_opening_task_and_validates_request(
    live: Server,
) -> None:
    ctx = ServerCallContext()
    task = await live.handler.on_message_send(_send('first'), ctx)
    assert isinstance(task, Task)

    async with aclosing(
        live.handler.on_open_live_stream(
            StreamRequest(request=SendMessageRequest()), ctx
        )
    ) as bad_stream:
        with pytest.raises(InvalidParamsError):
            await anext(bad_stream)

    request = _send('finish', task.id)
    request.configuration.history_length = 1
    events = [
        event
        async for event in live.handler.on_open_live_stream(
            StreamRequest(request=request), ctx
        )
    ]

    assert isinstance(events[0], Task)
    assert events[0].id == task.id
    assert [m.parts[0].text for m in events[0].history] == ['finish']
    assert not [e for e in events if isinstance(e, StreamError)]


@pytest.mark.asyncio
@pytest.mark.parametrize('binding', BINDINGS)
async def test_opening_with_artifact_updates_matches_grpc_rules(
    binding: str,
) -> None:
    """HTTP live openings with artifact updates (new, existing, artifacts-only, rejected) match gRPC."""
    update_new = TaskArtifactUpdateEvent(
        artifact=Artifact(artifact_id='init-art', parts=[Part(text='v0')])
    )

    # 1. Rejected with ordinary error and no stream when user_artifacts=False.
    agent_no = _LiveAgent()
    handler_no = _Handler(
        agent_executor=agent_no,
        task_store=InMemoryTaskStore(),
        agent_card=_card(),
    )
    app_no = Starlette(
        routes=[
            *create_rest_routes(handler_no),
            *create_jsonrpc_routes(handler_no, rpc_url='/jsonrpc'),
        ]
    )
    async with httpx_lib.AsyncClient(
        transport=httpx_lib.ASGITransport(app=app_no),
        base_url='http://test',
        headers={constants.VERSION_HEADER: '1.1'},
    ) as http_no:
        srv_no = Server(agent_no, handler_no, http_no)
        bad_open = _send('finish')
        bad_open.artifact_updates.append(update_new)
        code, error = await srv_no.fails(
            binding, StreamRequest(request=bad_open)
        )
        if binding == 'rest':
            assert code == 400
            assert _rest_reason(error) == 'UNSUPPORTED_OPERATION'
        else:
            assert code == -32004
    await handler_no.aclose()

    # 2. Accepted when user_artifacts=True: new task, existing task, artifacts-only existing task.
    card_yes = _card()
    card_yes.capabilities.user_artifacts = True
    agent = _LiveAgent()
    handler = _Handler(
        agent_executor=agent,
        task_store=InMemoryTaskStore(),
        agent_card=card_yes,
    )
    app = Starlette(
        routes=[
            *create_rest_routes(handler),
            *create_jsonrpc_routes(handler, rpc_url='/jsonrpc'),
        ]
    )
    try:
        async with httpx_lib.AsyncClient(
            transport=httpx_lib.ASGITransport(app=app),
            base_url='http://test',
            headers={constants.VERSION_HEADER: '1.1'},
        ) as http:
            srv = Server(agent, handler, http)

            # 2a. New task with message + artifact_updates opens SSE stream with artifact in snapshot.
            new_req = _send('finish')
            new_req.artifact_updates.append(update_new)
            status, ctype, events = await srv.call(
                binding, StreamRequest(request=new_req)
            )
            assert status == 200
            assert ctype.startswith('text/event-stream')
            first_new = _events(binding, events)[0]
            assert first_new.HasField('task')
            assert [
                (a.artifact_id, a.role) for a in first_new.task.artifacts
            ] == [('init-art', Role.ROLE_USER)]

            # 2b. Existing waiting task opened with message + artifact_updates.
            t_wait = await handler.on_message_send(
                _send('start'), ServerCallContext()
            )
            assert isinstance(t_wait, Task)
            existing_req = _send('finish', t_wait.id)
            existing_req.artifact_updates.append(
                TaskArtifactUpdateEvent(
                    task_id=t_wait.id,
                    artifact=Artifact(
                        artifact_id='ex-art', parts=[Part(text='v1')]
                    ),
                )
            )
            status, ctype, events = await srv.call(
                binding, StreamRequest(request=existing_req)
            )
            assert status == 200
            assert ctype.startswith('text/event-stream')
            parsed = _events(binding, events)
            assert parsed[0].task.id == t_wait.id
            assert [
                (a.artifact_id, a.role) for a in parsed[0].task.artifacts
            ] == [('ex-art', Role.ROLE_USER)]

            # 2c. Existing waiting task opened with ONLY artifact_updates (no message).
            t_wait2 = await handler.on_message_send(
                _send('start'), ServerCallContext()
            )
            assert isinstance(t_wait2, Task)
            art_only_req = SendMessageRequest(
                artifact_updates=[
                    TaskArtifactUpdateEvent(
                        task_id=t_wait2.id,
                        artifact=Artifact(
                            artifact_id='only-art', parts=[Part(text='v2')]
                        ),
                    )
                ]
            )
            # Open in background and finish the task once the opening snapshot is sent.
            handler.streaming.clear()
            open_call = asyncio.create_task(
                srv.call(binding, StreamRequest(request=art_only_req))
            )
            await asyncio.wait_for(handler.streaming.wait(), timeout=TIMEOUT)
            await handler.on_message_send(
                _send('finish', t_wait2.id), ServerCallContext()
            )
            status, ctype, events = await asyncio.wait_for(
                open_call, timeout=TIMEOUT
            )
            assert status == 200
            assert ctype.startswith('text/event-stream')
            parsed_only = _events(binding, events)
            assert parsed_only[0].task.id == t_wait2.id
            assert [
                (a.artifact_id, a.role) for a in parsed_only[0].task.artifacts
            ] == [('only-art', Role.ROLE_USER)]

            # 2d. Invalid artifact update (append=True on nonexistent artifact) fails with no stream.
            t_wait3 = await handler.on_message_send(
                _send('start'), ServerCallContext()
            )
            assert isinstance(t_wait3, Task)
            bad_append = SendMessageRequest(
                artifact_updates=[
                    TaskArtifactUpdateEvent(
                        task_id=t_wait3.id,
                        append=True,
                        artifact=Artifact(
                            artifact_id='missing', parts=[Part(text='x')]
                        ),
                    )
                ]
            )
            code, error = await srv.fails(
                binding, StreamRequest(request=bad_append)
            )
            if binding == 'rest':
                assert code == 400
                assert _rest_reason(error) == 'INVALID_PARAMS'
            else:
                assert code == -32602
    finally:
        await handler.aclose()
