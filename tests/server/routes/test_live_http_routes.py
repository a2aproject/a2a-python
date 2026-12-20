"""SendLiveMessage over REST and JSON-RPC, against `DefaultRequestHandlerV2`."""

import asyncio
import json

from collections.abc import AsyncGenerator
from typing import Any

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
from a2a.server.cluster.work_queue import Admission, Outcome, WorkItem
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
)
from a2a.utils import constants
from a2a.utils._httpx_compat import httpx_lib
from a2a.utils.errors import InvalidParamsError, UnavailableError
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


class Server:
    def __init__(
        self, agent: _Agent, handler: DefaultRequestHandlerV2, http: Any
    ) -> None:
        self.agent = agent
        self.handler = handler
        self.http = http

    async def call_raw(
        self,
        binding: str,
        payload: dict[str, Any],
        *,
        tenant: str = '',
    ) -> tuple[int, str, Any]:
        """Posts a raw JSON payload; returns `(status, content type, body)`."""
        if binding == 'rest':
            path = f'/{tenant}/message:live' if tenant else '/message:live'
            response = await self.http.post(path, json=payload)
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
        self, binding: str, request: StreamRequest, *, tenant: str = ''
    ) -> tuple[int, str, Any]:
        """Posts one `StreamRequest`; returns `(status, content type, body)`.

        A stream body is the list of its event payloads.
        """
        return await self.call_raw(
            binding, MessageToDict(request), tenant=tenant
        )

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


async def _serve(
    handler_type: type[DefaultRequestHandlerV2] = _Handler,
    live_input: bool = True,
    *,
    server_plugins: Any = None,
    enable_tenant: bool = False,
) -> AsyncGenerator[Server, None]:
    agent: _Agent = _LiveAgent() if live_input else _Agent()
    handler = handler_type(
        agent_executor=agent,
        task_store=InMemoryTaskStore(),
        agent_card=_card(),
        plugins=server_plugins,
    )
    app = Starlette(
        routes=[
            *create_jsonrpc_routes(request_handler=handler, rpc_url='/jsonrpc'),
            *create_rest_routes(
                request_handler=handler,
                path_prefix='/{tenant}' if enable_tenant else '',
            ),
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
@pytest.mark.parametrize('binding', BINDINGS)
async def test_opening_request_to_a_running_task_opens_a_stream(
    live: Server, binding: str
) -> None:
    task = await live.handler.on_message_send(
        _started('read'), ServerCallContext()
    )
    await asyncio.wait_for(live.agent.reading.wait(), TIMEOUT)

    status, content_type, body = await asyncio.wait_for(
        live.call(binding, StreamRequest(request=_send('done', task.id))),
        TIMEOUT,
    )

    assert status == 200
    assert content_type.startswith('text/event-stream')
    events = _events(binding, body)
    assert events[0].HasField('task')
    assert events[0].task.id == task.id
    assert 'done' in [m.parts[0].text for m in events[0].task.history]
    assert events[-1].status_update.status.state == (
        TaskState.TASK_STATE_COMPLETED
    )
    assert not [e for e in events if e.HasField('error')]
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
@pytest.mark.parametrize('binding', BINDINGS)
async def test_opening_request_when_inbox_is_full_fails(
    live: Server, binding: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(live_inbox_mod, '_MAX_UNREAD_INPUTS', 1)
    task = await live.handler.on_message_send(
        _started('hold'), ServerCallContext()
    )
    await asyncio.wait_for(live.agent.holding.wait(), TIMEOUT)

    # First opening input fills the inbox of capacity 1 while the turn holds.
    first_call = asyncio.create_task(
        live.call(
            binding, StreamRequest(request=_send('first-unread', task.id))
        )
    )
    await asyncio.wait_for(live.handler.streaming.wait(), TIMEOUT)  # type: ignore[attr-defined]

    # Second opening input is declined with RESOURCE_EXHAUSTED -> UnavailableError.
    status, error = await asyncio.wait_for(
        live.fails(binding, StreamRequest(request=_send('overflow', task.id))),
        TIMEOUT,
    )

    if binding == 'rest':
        assert status == 503
        assert _rest_reason(error) == 'UNAVAILABLE'
    else:
        assert status == -32603

    live.agent.gate.set()
    first_call.cancel()
    await asyncio.gather(first_call, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize('binding', BINDINGS)
async def test_opening_request_before_task_created_fails(
    binding: str,
) -> None:
    class _UncreatedTaskHandler(DefaultRequestHandlerV2):
        async def _admit_input(
            self,
            item: WorkItem,
            active_task: Any,
            request_context: RequestContext,
            guard: Any,
        ) -> Admission:
            active_task._task_created.clear()  # noqa: SLF001
            return await super()._admit_input(
                item, active_task, request_context, guard
            )

    async for server in _serve(_UncreatedTaskHandler):
        task = await server.handler.on_message_send(
            _started('hold'), ServerCallContext()
        )
        await asyncio.wait_for(server.agent.holding.wait(), TIMEOUT)

        status, error = await asyncio.wait_for(
            server.fails(
                binding, StreamRequest(request=_send('early', task.id))
            ),
            TIMEOUT,
        )

        if binding == 'rest':
            assert status == 503
            assert _rest_reason(error) == 'UNAVAILABLE'
        else:
            assert status == -32603


@pytest.mark.asyncio
@pytest.mark.parametrize('binding', BINDINGS)
async def test_opening_request_to_a_terminal_task_fails_the_call(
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
async def test_opening_request_declined_terminal_by_consumer_fails(
    binding: str,
) -> None:
    """When the task reaches a terminal state after admission, downlink closes and no stream opens."""

    class _TrackedDownlink:
        def __init__(self, task_id: str, closed: asyncio.Event) -> None:
            self._task_id = task_id
            self._closed = closed

        def __aiter__(self) -> '_TrackedDownlink':
            return self

        async def __anext__(self) -> TaskEvent:
            return Task(id=self._task_id)

        async def aclose(self) -> None:
            self._closed.set()

    class _ConsumerTerminalHandler(DefaultRequestHandlerV2):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(**kwargs)
            self.downlink_closed = asyncio.Event()

        async def _submit_work(
            self, item: WorkItem, prepared: RequestContext | None = None
        ) -> Admission:
            if not item.live:
                return await super()._submit_work(item, prepared)
            turn_start: asyncio.Future[TaskVersion] = (
                asyncio.get_running_loop().create_future()
            )
            turn_start.cancel()
            outcome: asyncio.Future[Outcome] = (
                asyncio.get_running_loop().create_future()
            )
            outcome.set_result(
                Outcome(
                    stream_error=StreamError(
                        code='FAILED_PRECONDITION',
                        message='Task ended before taking input',
                    )
                )
            )
            return Admission(
                events=_TrackedDownlink(item.task_id, self.downlink_closed),  # type: ignore[arg-type]
                outcome=outcome,
                turn_start=turn_start,
            )

    async for server in _serve(_ConsumerTerminalHandler):
        task = await server.handler.on_message_send(
            _send('first'), ServerCallContext()
        )
        assert isinstance(task, Task)

        status, error = await asyncio.wait_for(
            server.fails(
                binding, StreamRequest(request=_send('late', task.id))
            ),
            TIMEOUT,
        )

        if binding == 'rest':
            assert status == 400
            assert _rest_reason(error) == 'UNSUPPORTED_OPERATION'
        else:
            assert status == -32004
        assert error['message'] == 'Task ended before taking input'
        assert server.handler.downlink_closed.is_set()  # type: ignore[attr-defined]


@pytest.mark.asyncio
@pytest.mark.parametrize('binding', BINDINGS)
async def test_opening_request_forwarded_outcome_a2a_error_fails(
    binding: str,
) -> None:
    """An A2AError from a forwarded outcome surfaces as the ordinary error response."""

    class _ForwardedTimeoutHandler(DefaultRequestHandlerV2):
        async def _submit_work(
            self, item: WorkItem, prepared: RequestContext | None = None
        ) -> Admission:
            if not item.live:
                return await super()._submit_work(item, prepared)
            outcome: asyncio.Future[Outcome] = (
                asyncio.get_running_loop().create_future()
            )
            outcome.set_exception(
                UnavailableError(message='Owner replica did not answer in time')
            )
            turn_start: asyncio.Future[TaskVersion] = (
                asyncio.get_running_loop().create_future()
            )
            return Admission(
                events=None, outcome=outcome, turn_start=turn_start
            )

    async for server in _serve(_ForwardedTimeoutHandler):
        task = await server.handler.on_message_send(
            _send('first'), ServerCallContext()
        )
        assert isinstance(task, Task)

        status, error = await asyncio.wait_for(
            server.fails(binding, StreamRequest(request=_send('fwd', task.id))),
            TIMEOUT,
        )

        if binding == 'rest':
            assert status == 503
            assert _rest_reason(error) == 'UNAVAILABLE'
        else:
            assert status == -32603
        assert error['message'] == 'Owner replica did not answer in time'


@pytest.mark.asyncio
@pytest.mark.parametrize('binding', BINDINGS)
async def test_outcome_failure_after_save_writes_no_stream_error(
    binding: str,
) -> None:
    """Once the opening input is saved, a later outcome failure emits no StreamError."""

    class _PostSaveFailureHandler(DefaultRequestHandlerV2):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(**kwargs)
            self.outcome_cancelled = asyncio.Event()

        async def _submit_work(
            self, item: WorkItem, prepared: RequestContext | None = None
        ) -> Admission:
            if not item.live:
                return await super()._submit_work(item, prepared)
            turn_start: asyncio.Future[TaskVersion] = (
                asyncio.get_running_loop().create_future()
            )
            turn_start.set_result(TaskVersion(1))
            fail_outcome = asyncio.Event()
            outcome_error: asyncio.Future[Outcome] = (
                asyncio.get_running_loop().create_future()
            )

            async def _outcome() -> Outcome:
                try:
                    await fail_outcome.wait()
                    return await asyncio.shield(outcome_error)
                except asyncio.CancelledError:
                    self.outcome_cancelled.set()
                    raise

            async def _events_gen() -> AsyncGenerator[TaskEvent, None]:
                yield Task(id=item.task_id, context_id='ctx-1')
                await asyncio.wait_for(self.outcome_cancelled.wait(), TIMEOUT)
                outcome_error.set_result(
                    Outcome(
                        stream_error=StreamError(
                            code='UNAVAILABLE',
                            message='dropped after save',
                        )
                    )
                )
                fail_outcome.set()
                completed = Task(id=item.task_id, context_id='ctx-1')
                completed.status.state = TaskState.TASK_STATE_COMPLETED
                yield completed

            return Admission(
                events=_events_gen(),
                outcome=asyncio.create_task(_outcome()),
                turn_start=turn_start,
            )

    async for server in _serve(_PostSaveFailureHandler):
        task = await server.handler.on_message_send(
            _send('first'), ServerCallContext()
        )
        assert isinstance(task, Task)

        status, content_type, body = await asyncio.wait_for(
            server.call(
                binding, StreamRequest(request=_send('after-save', task.id))
            ),
            TIMEOUT,
        )

        assert status == 200
        assert content_type.startswith('text/event-stream')
        events = _events(binding, body)
        assert len(events) == 2
        assert events[0].HasField('task')
        assert events[1].task.status.state == TaskState.TASK_STATE_COMPLETED
        assert not [e for e in events if e.HasField('error')]
        assert server.handler.outcome_cancelled.is_set()  # type: ignore[attr-defined]


@pytest.mark.asyncio
@pytest.mark.parametrize('binding', BINDINGS)
async def test_unread_saved_input_when_turn_finishes_writes_no_stream_error(
    live: Server, binding: str
) -> None:
    """A real turn finishing without reading saved opening input emits no StreamError."""
    task = await live.handler.on_message_send(
        _started('hold finish'), ServerCallContext()
    )
    await asyncio.wait_for(live.agent.holding.wait(), TIMEOUT)

    call = asyncio.create_task(
        live.call(binding, StreamRequest(request=_send('unread', task.id)))
    )
    await asyncio.wait_for(live.handler.streaming.wait(), TIMEOUT)  # type: ignore[attr-defined]
    live.agent.gate.set()
    status, content_type, body = await asyncio.wait_for(call, TIMEOUT)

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
async def test_invalid_opening_request_fails_the_call(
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
async def test_opening_request_with_a_stale_generation_fails_the_call(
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
    status, error = await live.fails(
        binding, StreamRequest(request=_send('hello', 'missing'))
    )

    if binding == 'rest':
        assert status == 404
        assert _rest_reason(error) == 'TASK_NOT_FOUND'
        assert error['status'] == 'NOT_FOUND'
    else:
        assert status == -32001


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
@pytest.mark.parametrize('binding', BINDINGS)
@pytest.mark.parametrize(
    'request_',
    [
        StreamRequest(request=_send('hello')),
        StreamRequest(request=_send('hello', 'task-1')),
        StreamRequest(subscribe=SubscribeToTaskRequest(id='task-1')),
    ],
    ids=['new-task', 'existing-task', 'subscribe'],
)
async def test_handler_without_live_support_fails_the_call(
    binding: str, request_: StreamRequest
) -> None:
    async for server in _serve(_NoLiveHandler):
        status, error = await server.fails(binding, request_)

        if binding == 'rest':
            assert status == 400
            assert _rest_reason(error) == 'UNSUPPORTED_OPERATION'
        else:
            assert status == -32004


@pytest.mark.asyncio
@pytest.mark.parametrize('binding', BINDINGS)
async def test_open_live_stream_runs_plugin_hooks_after_tenant_binding(
    binding: str,
) -> None:
    recorded: list[tuple[str, str, str]] = []

    class _Recorder(plugins.ServerPlugin):
        async def before_handler_run(self, request: ServerRequest) -> None:
            recorded.append(('before', request.method, request.context.tenant))

        async def after_handler_run(self, response: ServerResponse) -> None:
            if response.is_final:
                recorded.append(
                    ('after_final', response.method, response.context.tenant)
                )

    async for server in _serve(
        server_plugins=plugins.sequential(_Recorder()),
        enable_tenant=True,
    ):
        req = StreamRequest(tenant='acme', request=_send('finish'))
        status, content_type, body = await asyncio.wait_for(
            server.call(binding, req, tenant='acme'), TIMEOUT
        )

        assert status == 200
        assert content_type.startswith('text/event-stream')
        events = _events(binding, body)
        assert events[-1].status_update.status.state == (
            TaskState.TASK_STATE_COMPLETED
        )

    assert recorded == [
        ('before', 'send_live_message', 'acme'),
        ('after_final', 'send_live_message', 'acme'),
    ]


@pytest.mark.asyncio
async def test_grpc_declined_opening_still_emits_stream_error() -> None:
    """Bidirectional on_send_live_message keeps emitting StreamError on decline."""
    agent = _Agent()
    handler = DefaultRequestHandlerV2(
        agent_executor=agent,
        task_store=InMemoryTaskStore(),
        agent_card=_card(),
    )
    context = ServerCallContext()
    try:
        task = await handler.on_message_send(_started('hold finish'), context)
        await asyncio.wait_for(agent.holding.wait(), TIMEOUT)

        async def _requests() -> AsyncGenerator[StreamRequest, None]:
            yield StreamRequest(request=_send('busy', task.id))

        seen: list[TaskEvent | StreamError] = []

        async def _consume() -> None:
            async for event in handler.on_send_live_message(
                _requests(), context
            ):
                seen.append(event)
                if isinstance(event, StreamError):
                    agent.gate.set()

        await asyncio.wait_for(_consume(), TIMEOUT)
    finally:
        agent.gate.set()
        await handler.aclose()

    assert isinstance(seen[0], Task)
    errors = [e for e in seen if isinstance(e, StreamError)]
    assert len(errors) == 1
    assert errors[0].code == 'UNAVAILABLE'


@pytest.mark.asyncio
async def test_open_live_stream_shapes_opening_task_and_validates_request() -> (
    None
):
    agent = _LiveAgent()
    handler = DefaultRequestHandlerV2(
        agent_executor=agent,
        task_store=InMemoryTaskStore(),
        agent_card=_card(),
    )
    context = ServerCallContext()
    try:
        task = await handler.on_message_send(_send('first'), context)
        assert isinstance(task, Task)

        with pytest.raises(InvalidParamsError):
            async for _ in handler.on_open_live_stream(
                StreamRequest(request=SendMessageRequest()), context
            ):
                pass

        request = _send('finish', task.id)
        request.configuration.history_length = 1
        events = [
            event
            async for event in handler.on_open_live_stream(
                StreamRequest(request=request), context
            )
        ]
    finally:
        await handler.aclose()

    assert isinstance(events[0], Task)
    assert events[0].id == task.id
    assert [m.parts[0].text for m in events[0].history] == ['finish']
    assert not [e for e in events if isinstance(e, StreamError)]
