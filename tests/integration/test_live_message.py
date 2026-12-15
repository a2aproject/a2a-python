"""SendLiveMessage over real gRPC, REST and JSON-RPC, against `DefaultRequestHandlerV2`."""

import asyncio
import contextlib
import functools
import gc
import socket
import weakref

from collections.abc import (
    AsyncGenerator,
    AsyncIterable,
    AsyncIterator,
    Callable,
)

import grpc
import pytest
import pytest_asyncio

from a2a import plugins
from a2a.client import Client, ClientCallContext, ClientConfig
from a2a.client.client_factory import ClientFactory
from a2a.helpers.proto_helpers import new_task_from_user_message
from a2a.plugins import ServerRequest, ServerResponse
from a2a.server.agent_execution import (
    AgentExecutor,
    RequestContext,
    SimpleRequestContextBuilder,
    active_task as active_task_module,
)
from a2a.server.cluster.work_queue import Admission, WorkItem
from a2a.server.context import ServerCallContext
from a2a.server.events import EventQueue
from a2a.server.events.event_queue_v2 import EventQueueSource
from a2a.server.request_handlers import (
    DefaultRequestHandlerV2,
    GrpcHandler,
    RequestHandler,
)
from a2a.server.routes import create_jsonrpc_routes
from a2a.server.routes.rest_routes import create_rest_routes
from a2a.server.tasks import TaskUpdater
from a2a.server.tasks.inmemory_task_store import InMemoryTaskStore
from a2a.types import (
    AgentCapabilities,
    AgentCard,
    AgentInterface,
    CancelTaskRequest,
    GetTaskRequest,
    ListTasksRequest,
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
    TaskMessageUpdateEvent,
    TaskState,
    TaskStatusUpdateEvent,
    a2a_pb2_grpc,
)
from a2a.utils import TransportProtocol
from a2a.utils._httpx_compat import AsyncClient, httpx_lib
from a2a.utils.constants import VERSION_HEADER
from a2a.utils.errors import (
    InvalidAgentResponseError,
    InvalidParamsError,
    TaskNotFoundError,
    UnsupportedOperationError,
)
from google.protobuf.json_format import MessageToDict
from starlette.applications import Starlette


TIMEOUT = 10


def _text(message: Message) -> str:
    return message.parts[0].text


class LiveAgent(AgentExecutor):
    """Acts on the first word of each message.

    `reply` answers with a Message. `finish` completes the task. `hold`
    waits for `gate`. `read` reads input until `done`. `interrupt` waits in
    an interrupt scope. Any turn that does not finish asks for input.
    """

    def __init__(self) -> None:
        self.seen: list[str] = []
        self.executions: list[str] = []
        self.gate = asyncio.Event()
        self.holding = asyncio.Event()

    async def execute(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        text = context.get_user_input()
        self.seen.append(text)
        self.executions.append(text)
        if text == 'reply':
            await event_queue.enqueue_event(
                Message(
                    role=Role.ROLE_AGENT,
                    message_id='reply-1',
                    parts=[Part(text='hello')],
                )
            )
            return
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
            async for item in context.inputs:
                got = _text(item.message)
                self.seen.append(got)
                await updater.start_work(
                    updater.new_agent_message([Part(text=f'got {got}')])
                )
                if got == 'done':
                    break
        if 'interrupt' in words:
            async with context.inputs.interrupt_on_input() as interrupt:
                self.holding.set()
                await asyncio.sleep(TIMEOUT)
            self.seen.append(f'interrupted={interrupt.interrupted}')
            self.seen.extend(_text(i.message) for i in context.inputs.pending())
        if 'finish' in words:
            await updater.complete()
        else:
            await updater.requires_input()

    async def cancel(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        updater = TaskUpdater(
            event_queue, context.task_id or '', context.context_id or ''
        )
        await updater.cancel()


class _LiveInputExecutor(AgentExecutor):
    """Wraps an executor to declare `supports_live_input = True`."""

    def __init__(self, inner: AgentExecutor) -> None:
        self._inner = inner

    @property
    def supports_live_input(self) -> bool:
        return True

    async def execute(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        await self._inner.execute(context, event_queue)

    async def cancel(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        await self._inner.cancel(context, event_queue)


def _card(streaming: bool = True) -> AgentCard:
    return AgentCard(
        name='Live Agent',
        description='SendLiveMessage tests.',
        version='1.0.0',
        capabilities=AgentCapabilities(streaming=streaming),
        default_input_modes=['text/plain'],
        default_output_modes=['text/plain'],
        supported_interfaces=[
            AgentInterface(
                protocol_binding=TransportProtocol.GRPC, url='localhost:0'
            )
        ],
    )


class Server:
    def __init__(
        self,
        agent: LiveAgent,
        client: Client,
        store,  # noqa: ANN001
        handler: DefaultRequestHandlerV2,
    ) -> None:
        self.agent = agent
        self.client = client
        self.store = store
        self.agent_handler = handler


async def _serve(
    live_input: bool,
    streaming: bool = True,
    plugin_manager: plugins.PluginManager | None = None,
) -> AsyncGenerator[Server, None]:
    agent = LiveAgent()
    store = InMemoryTaskStore()
    card = _card(streaming)
    server = grpc.aio.server()
    port = server.add_insecure_port('[::]:0')
    card.supported_interfaces[0].url = f'localhost:{port}'
    executor: AgentExecutor = _LiveInputExecutor(agent) if live_input else agent
    handler = DefaultRequestHandlerV2(
        agent_executor=executor,
        task_store=store,
        agent_card=card,
        plugins=plugin_manager,
    )
    a2a_pb2_grpc.add_A2AServiceServicer_to_server(GrpcHandler(handler), server)
    await server.start()
    client = ClientFactory(
        config=ClientConfig(
            grpc_channel_factory=grpc.aio.insecure_channel,
            supported_protocol_bindings=[TransportProtocol.GRPC],
        )
    ).create(card)
    try:
        yield Server(agent, client, store, handler)
    finally:
        await client.close()
        await handler.aclose()
        await server.stop(0)


@pytest_asyncio.fixture
async def live() -> AsyncGenerator[Server, None]:
    async for server in _serve(live_input=True):
        yield server


@pytest_asyncio.fixture
async def queued() -> AsyncGenerator[Server, None]:
    async for server in _serve(live_input=False):
        yield server


def _message(text: str, task_id: str = '', message_id: str = '') -> Message:
    return Message(
        role=Role.ROLE_USER,
        message_id=message_id or f'msg-{text}',
        task_id=task_id,
        parts=[Part(text=text)],
    )


def _send(
    text: str, task_id: str = '', message_id: str = ''
) -> SendMessageRequest:
    return SendMessageRequest(message=_message(text, task_id, message_id))


class Reader:
    """Reads a live session in the background, so tests can wait for events."""

    def __init__(self, session: AsyncIterable[StreamResponse]) -> None:
        self.events: list[StreamResponse] = []
        self._changed = asyncio.Event()
        self._task = asyncio.create_task(self._read(session))

    async def _read(self, session: AsyncIterable[StreamResponse]) -> None:
        async for response in session:
            self.events.append(response)
            self._changed.set()
        self._changed.set()

    async def until(
        self, check: Callable[[StreamResponse], bool]
    ) -> StreamResponse:
        async def wait() -> StreamResponse:
            seen = 0
            while True:
                for event in self.events[seen:]:
                    if check(event):
                        return event
                seen = len(self.events)
                if self._task.done():
                    raise AssertionError(f'Stream ended: {self.kinds()}')
                self._changed.clear()
                await self._changed.wait()

        return await asyncio.wait_for(wait(), TIMEOUT)

    async def end(self) -> list[StreamResponse]:
        await asyncio.wait_for(self._task, TIMEOUT)
        return self.events

    async def close(self) -> None:
        """Stops reading, which closes the stream."""
        self._task.cancel()
        await asyncio.gather(self._task, return_exceptions=True)

    async def still_open(self) -> bool:
        """Whether the stream is still open after a short wait."""
        await asyncio.wait({self._task}, timeout=0.2)
        return not self._task.done()

    def kinds(self) -> list[str]:
        return [str(e.WhichOneof('payload')) for e in self.events]

    def errors(self) -> list[StreamResponse]:
        return [e for e in self.events if e.HasField('error')]


def _state(state: TaskState) -> Callable[[StreamResponse], bool]:
    def check(event: StreamResponse) -> bool:
        if event.HasField('status_update'):
            return event.status_update.status.state == state
        return event.HasField('task') and event.task.status.state == state

    return check


def _update_for(text: str) -> Callable[[StreamResponse], bool]:
    return lambda e: (
        e.HasField('message_update')
        and (_text(e.message_update.message) == text)
    )


def _error(event: StreamResponse) -> bool:
    return event.HasField('error')


# A released 1.0 client: no TaskMessageUpdateEvent on its streams.
_V1_0 = ClientCallContext(service_parameters={VERSION_HEADER: '1.0'})


async def _waiting_task(server: Server, text: str = 'start') -> str:
    """Creates a task that waits for input."""
    async for response in server.client.send_message(_send(text)):
        if response.HasField('task'):
            task = response.task
        elif response.HasField('status_update'):
            task_id = response.status_update.task_id
            if response.status_update.status.state == (
                TaskState.TASK_STATE_INPUT_REQUIRED
            ):
                return task_id
    return task.id


async def _history(server: Server, task_id: str) -> list[str]:
    task = await server.client.get_task(GetTaskRequest(id=task_id))
    return [_text(m) for m in task.history if m.role == Role.ROLE_USER]


@pytest.mark.asyncio
async def test_opening_a_new_task_streams_until_it_ends(live: Server) -> None:
    async with await live.client.send_live_message(_send('start')) as session:
        reader = Reader(session)
        await reader.until(_state(TaskState.TASK_STATE_INPUT_REQUIRED))
        task_id = reader.events[0].task.id
        await session.send(_send('finish'))
        events = await reader.end()

    assert events[0].HasField('task')
    assert reader.kinds()[-1] == 'status_update'
    assert events[-1].status_update.status.state == (
        TaskState.TASK_STATE_COMPLETED
    )
    assert any(_update_for('finish')(e) for e in events)
    assert await _history(live, task_id) == ['start', 'finish']
    assert live.agent.seen == ['start', 'finish']


@pytest.mark.asyncio
async def test_a_message_reply_closes_the_stream(live: Server) -> None:
    async with await live.client.send_live_message(_send('reply')) as session:
        events = [e async for e in session]

    assert len(events) == 1
    assert _text(events[0].message) == 'hello'
    assert not (await live.client.list_tasks(ListTasksRequest())).tasks


@pytest.mark.asyncio
async def test_opening_an_existing_task_snapshot_has_the_message(
    live: Server,
) -> None:
    task_id = await _waiting_task(live)

    async with await live.client.send_live_message(
        _send('finish', task_id)
    ) as session:
        events = [e async for e in session]

    snapshot = events[0].task
    assert [_text(m) for m in snapshot.history if m.role == Role.ROLE_USER] == [
        'start',
        'finish',
    ]
    assert events[-1].status_update.status.state == (
        TaskState.TASK_STATE_COMPLETED
    )
    assert not any(e.HasField('message_update') for e in events)


@pytest.mark.asyncio
async def test_subscribe_opens_with_a_snapshot_and_takes_input(
    live: Server,
) -> None:
    task_id = await _waiting_task(live)

    async with await live.client.send_live_message(
        SubscribeToTaskRequest(id=task_id)
    ) as session:
        reader = Reader(session)
        first = await reader.until(lambda e: True)
        await session.send(_send('finish'))
        events = await reader.end()

    assert first.task.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
    assert any(_update_for('finish')(e) for e in events)
    assert events[-1].status_update.status.state == (
        TaskState.TASK_STATE_COMPLETED
    )


@pytest.mark.asyncio
async def test_input_during_a_turn_reaches_the_agent_in_order(
    live: Server,
) -> None:
    inputs = [f'in-{i}' for i in range(20)]
    async with await live.client.send_live_message(_send('read')) as session:
        reader = Reader(session)
        await reader.until(_state(TaskState.TASK_STATE_WORKING))
        for text in [*inputs, 'done']:
            await session.send(_send(text))
        await reader.until(_state(TaskState.TASK_STATE_INPUT_REQUIRED))
        task_id = reader.events[0].task.id
        await session.close()

    assert live.agent.seen == ['read', *inputs, 'done']
    assert not reader.errors()
    updates = [
        _text(e.message_update.message)
        for e in reader.events
        if e.HasField('message_update')
    ]
    assert updates == [*inputs, 'done']
    # Each input is announced before the agent's reply to it.
    kinds = [
        ('update', _text(e.message_update.message))
        if e.HasField('message_update')
        else ('status', _text(e.status_update.status.message))
        for e in reader.events
        if e.HasField('message_update')
        or (
            e.HasField('status_update')
            and e.status_update.status.HasField('message')
        )
    ]
    for text in inputs:
        assert kinds.index(('update', text)) < kinds.index(
            ('status', f'got {text}')
        )
    assert await _history(live, task_id) == ['read', *inputs, 'done']


@pytest.mark.asyncio
async def test_interrupt_on_input_stops_the_block(live: Server) -> None:
    async with await live.client.send_live_message(
        _send('interrupt')
    ) as session:
        reader = Reader(session)
        await asyncio.wait_for(live.agent.holding.wait(), TIMEOUT)
        await session.send(_send('stop'))
        await reader.until(_state(TaskState.TASK_STATE_INPUT_REQUIRED))

    assert live.agent.seen == ['interrupt', 'interrupted=True', 'stop']


@pytest.mark.asyncio
async def test_input_during_a_turn_is_declined_without_live_input(
    queued: Server,
) -> None:
    async with await queued.client.send_live_message(_send('hold')) as session:
        reader = Reader(session)
        await asyncio.wait_for(queued.agent.holding.wait(), TIMEOUT)
        await session.send(_send('busy'))
        error = (await reader.until(_error)).error
        queued.agent.gate.set()
        await reader.until(_state(TaskState.TASK_STATE_INPUT_REQUIRED))
        task_id = reader.events[0].task.id
        assert 'busy' not in await _history(queued, task_id)

        await session.send(_send('finish'))
        await reader.end()

    assert error.code == 'UNAVAILABLE'
    assert error.reference_id == 'msg-busy'
    assert error.task_id == task_id
    assert queued.agent.seen == ['hold', 'finish']
    assert await _history(queued, task_id) == ['hold', 'finish']


@pytest.mark.asyncio
async def test_unread_input_starts_the_next_turn(live: Server) -> None:
    async with await live.client.send_live_message(_send('hold')) as session:
        reader = Reader(session)
        await asyncio.wait_for(live.agent.holding.wait(), TIMEOUT)
        await session.send(_send('next'))
        await reader.until(_update_for('next'))
        live.agent.gate.set()
        await session.send(_send('finish'))
        await reader.end()

    assert not reader.errors()
    assert live.agent.seen == ['hold', 'next', 'finish']


@pytest.mark.asyncio
async def test_input_saved_but_unread_when_the_task_ends_is_not_an_error(
    live: Server,
) -> None:
    """The message is in the history, so no StreamError says otherwise."""
    async with await live.client.send_live_message(
        _send('hold finish')
    ) as session:
        reader = Reader(session)
        task_id = (await reader.until(lambda e: True)).task.id
        await asyncio.wait_for(live.agent.holding.wait(), TIMEOUT)
        await session.send(_send('late'))
        await reader.until(_update_for('late'))
        live.agent.gate.set()
        events = await reader.end()

    assert not reader.errors()
    assert events[-1].status_update.status.state == (
        TaskState.TASK_STATE_COMPLETED
    )
    assert live.agent.seen == ['hold finish']
    assert await _history(live, task_id) == ['hold finish', 'late']


@pytest.mark.asyncio
async def test_invalid_requests_are_declined_and_the_stream_stays_open(
    live: Server,
) -> None:
    other = await _waiting_task(live, 'other')
    async with await live.client.send_live_message(_send('start')) as session:
        reader = Reader(session)
        await reader.until(_state(TaskState.TASK_STATE_INPUT_REQUIRED))
        stream = session._stream  # noqa: SLF001
        assert stream is not None
        await stream.send(
            StreamRequest(subscribe=SubscribeToTaskRequest(id=other))
        )
        await session.send(_send('wrong', other, 'msg-wrong'))
        await session.send(SendMessageRequest())
        await stream.send(StreamRequest())
        await session.send(_send('finish'))
        await reader.end()

    codes = [e.error.code for e in reader.errors()]
    assert codes == ['INVALID_ARGUMENT'] * 4
    assert reader.errors()[1].error.reference_id == 'msg-wrong'
    assert live.agent.seen[-1] == 'finish'
    assert 'wrong' not in await _history(live, other)


@pytest.mark.asyncio
async def test_errors_and_message_updates_reach_only_live_streams(
    live: Server,
) -> None:
    task_id = await _waiting_task(live)
    async with (
        await live.client.send_live_message(
            SubscribeToTaskRequest(id=task_id)
        ) as a,
        await live.client.send_live_message(
            SubscribeToTaskRequest(id=task_id)
        ) as b,
    ):
        reader_a, reader_b = Reader(a), Reader(b)
        await reader_a.until(lambda e: True)
        await reader_b.until(lambda e: True)
        plain = Reader(
            live.client.subscribe(SubscribeToTaskRequest(id=task_id))
        )
        plain_1_0 = Reader(
            live.client.subscribe(
                SubscribeToTaskRequest(id=task_id), context=_V1_0
            )
        )
        # Attached once it has the task.
        await plain.until(lambda e: True)
        await plain_1_0.until(lambda e: True)
        await a.send(SendMessageRequest())
        await reader_a.until(_error)
        await b.send(_send('finish'))
        await reader_a.end()
        await reader_b.end()
        plain_events = await plain.end()
        plain_1_0_events = await plain_1_0.end()

    assert len(reader_a.errors()) == 1
    assert not reader_b.errors()
    assert any(_update_for('finish')(e) for e in reader_a.events)
    assert any(_update_for('finish')(e) for e in reader_b.events)
    # The client speaks 1.1: a plain stream carries the message update.
    assert any(_update_for('finish')(e) for e in plain_events)
    assert not any(e.HasField('error') for e in plain_events)
    assert not any(
        e.HasField('error') or e.HasField('message_update')
        for e in plain_1_0_events
    )
    for events in (plain_events, plain_1_0_events):
        assert events[-1].status_update.status.state == (
            TaskState.TASK_STATE_COMPLETED
        )


@pytest.mark.asyncio
async def test_cancel_ends_the_live_stream(live: Server) -> None:
    async with await live.client.send_live_message(_send('hold')) as session:
        reader = Reader(session)
        task_id = (await reader.until(lambda e: True)).task.id
        await asyncio.wait_for(live.agent.holding.wait(), TIMEOUT)
        await live.client.cancel_task(CancelTaskRequest(id=task_id))
        events = await reader.end()

    assert events[-1].status_update.status.state == (
        TaskState.TASK_STATE_CANCELED
    )


@pytest.mark.asyncio
async def test_closing_the_stream_leaves_the_task_running(
    live: Server,
) -> None:
    session = await live.client.send_live_message(_send('hold finish'))
    reader = Reader(session)
    task_id = (await reader.until(lambda e: True)).task.id
    await asyncio.wait_for(live.agent.holding.wait(), TIMEOUT)
    await session.close()
    # The reader in its own task sees the stream end, without an error.
    await reader.end()
    live.agent.gate.set()

    async def completed() -> None:
        while True:
            task = await live.client.get_task(GetTaskRequest(id=task_id))
            if task.status.state == TaskState.TASK_STATE_COMPLETED:
                return
            await asyncio.sleep(0.05)

    await asyncio.wait_for(completed(), TIMEOUT)


@pytest.mark.asyncio
async def test_half_closed_stream_still_receives_events(live: Server) -> None:
    async with await live.client.send_live_message(_send('start')) as session:
        reader = Reader(session)
        await reader.until(_state(TaskState.TASK_STATE_INPUT_REQUIRED))
        await session.send(_send('finish'))
        await session.done_sending()
        events = await reader.end()

    assert events[-1].status_update.status.state == (
        TaskState.TASK_STATE_COMPLETED
    )


@pytest.mark.asyncio
async def test_unknown_task_ends_the_call() -> None:
    async for server in _serve(live_input=True):
        with pytest.raises(TaskNotFoundError):
            async with await server.client.send_live_message(
                SubscribeToTaskRequest(id='missing')
            ) as session:
                [e async for e in session]


@pytest.mark.asyncio
async def test_streaming_capability_off_is_refused() -> None:
    async for server in _serve(live_input=True, streaming=False):
        with pytest.raises(NotImplementedError):
            await server.client.send_live_message(_send('start'))


class ServerRecorder(plugins.ServerPlugin):
    def __init__(self, refuse: bool = False) -> None:
        self.calls: list[tuple[str, object]] = []
        self._refuse = refuse

    async def before_handler_run(self, request: ServerRequest) -> None:
        self.calls.append((request.method, request.payload))
        if self._refuse:
            raise UnsupportedOperationError(message='not today')

    async def after_handler_run(self, response: ServerResponse) -> None:
        self.calls.append(('after', response.payload))


@pytest.mark.asyncio
async def test_server_plugins_see_the_opening_request_and_each_event() -> None:
    recorder = ServerRecorder()
    async for server in _serve(
        live_input=True, plugin_manager=plugins.sequential(recorder)
    ):
        async with await server.client.send_live_message(
            _send('start')
        ) as session:
            reader = Reader(session)
            await reader.until(_state(TaskState.TASK_STATE_INPUT_REQUIRED))
            await session.send(_send('finish'))
            events = await reader.end()

    method, payload = recorder.calls[0]
    assert method == 'send_live_message'
    assert isinstance(payload, StreamRequest)
    assert payload.request.message.message_id == 'msg-start'
    # One after-call per event the client got, then the end of the call.
    assert len(recorder.calls) == 1 + len(events) + 1
    assert recorder.calls[-1] == ('after', None)


@pytest.mark.asyncio
async def test_server_plugin_refusing_the_opening_request_ends_the_call() -> (
    None
):
    recorder = ServerRecorder(refuse=True)
    async for server in _serve(
        live_input=True, plugin_manager=plugins.sequential(recorder)
    ):
        with pytest.raises(UnsupportedOperationError, match='not today'):
            async with await server.client.send_live_message(
                _send('reply')
            ) as session:
                [e async for e in session]
        assert server.agent.seen == []


async def _requests(*requests: StreamRequest) -> AsyncIterator[StreamRequest]:
    for request in requests:
        yield request


@pytest.mark.asyncio
async def test_handler_refuses_live_streams_without_streaming() -> None:
    handler = DefaultRequestHandlerV2(
        agent_executor=LiveAgent(),
        task_store=InMemoryTaskStore(),
        agent_card=_card(streaming=False),
    )

    with pytest.raises(UnsupportedOperationError):
        async for _ in handler.on_send_live_message(
            _requests(StreamRequest(request=_send('a'))), ServerCallContext()
        ):
            pass


@pytest.mark.asyncio
async def test_request_handlers_do_not_support_live_streams_by_default() -> (
    None
):
    with pytest.raises(UnsupportedOperationError):
        async for _ in RequestHandler.on_send_live_message(
            None,  # type: ignore[arg-type]
            _requests(),
            ServerCallContext(),
        ):
            pass


@pytest.mark.asyncio
async def test_unread_input_without_a_stream_attached_still_runs() -> None:
    """Nothing follows the task, so only the waiting input keeps it alive."""
    agent = LiveAgent()
    handler = DefaultRequestHandlerV2(
        agent_executor=_LiveInputExecutor(agent),
        task_store=InMemoryTaskStore(),
        agent_card=_card(),
    )
    context = ServerCallContext()
    request = _send('hold')
    request.configuration.CopyFrom(
        SendMessageConfiguration(return_immediately=True)
    )
    task = await handler.on_message_send(request, context)
    await asyncio.wait_for(agent.holding.wait(), TIMEOUT)

    admission = await handler._work_queue.submit(  # noqa: SLF001
        WorkItem(
            task_id=task.id,
            request=_send('next', task.id),
            call_context=context,
            live=True,
        )
    )
    agent.gate.set()
    outcome = await asyncio.wait_for(admission.outcome, TIMEOUT)

    assert outcome.stream_error is None
    assert agent.seen == ['hold', 'next']
    await handler.aclose()


class _SlowCompleteStore(InMemoryTaskStore):
    """Holds the save of COMPLETED, so input can arrive in between."""

    def __init__(self) -> None:
        super().__init__()
        self.saving = asyncio.Event()
        self.release = asyncio.Event()

    async def save(self, task, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN201
        if task.status.state == TaskState.TASK_STATE_COMPLETED:
            self.saving.set()
            await self.release.wait()
        return await super().save(task, *args, **kwargs)


class _FinishThenRead(AgentExecutor):
    def __init__(self) -> None:
        self.finished = asyncio.Event()
        self.may_read = asyncio.Event()
        self.done_reading = asyncio.Event()
        self.read: list[str] = []

    async def execute(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        task = context.current_task or new_task_from_user_message(
            context.message
        )
        if context.current_task is None:
            await event_queue.enqueue_event(task)
        updater = TaskUpdater(event_queue, task.id, task.context_id)
        if context.get_user_input() != 'go':
            await updater.requires_input()
            return
        await updater.complete()
        self.finished.set()
        # Reads while COMPLETED is still being saved.
        await self.may_read.wait()
        self.read.extend(_text(i.message) for i in context.inputs.pending())
        self.done_reading.set()

    async def cancel(self, context: RequestContext, event_queue: EventQueue):  # noqa: ANN201
        pass


@pytest.mark.asyncio
async def test_agent_never_gets_input_that_was_not_saved() -> None:
    """Input arriving while the task is being completed is declined."""
    agent = _FinishThenRead()
    store = _SlowCompleteStore()
    handler = DefaultRequestHandlerV2(
        agent_executor=_LiveInputExecutor(agent),
        task_store=store,
        agent_card=_card(),
    )
    context = ServerCallContext()
    try:
        task = await handler.on_message_send(_send('start'), context)
        go = _send('go', task.id)
        go.configuration.return_immediately = True
        # Returns only once COMPLETED is saved, so it runs alongside.
        go_sent = asyncio.ensure_future(handler.on_message_send(go, context))
        await asyncio.wait_for(agent.finished.wait(), TIMEOUT)
        await asyncio.wait_for(store.saving.wait(), TIMEOUT)

        admission = await handler._work_queue.submit(  # noqa: SLF001
            WorkItem(
                task_id=task.id,
                request=_send('late', task.id),
                call_context=context,
                live=True,
            )
        )
        agent.may_read.set()
        await asyncio.wait_for(agent.done_reading.wait(), TIMEOUT)
        store.release.set()
        outcome = await asyncio.wait_for(admission.outcome, TIMEOUT)
        code = outcome.stream_error.code if outcome.stream_error else ''
        await asyncio.wait_for(go_sent, TIMEOUT)

        assert code == 'FAILED_PRECONDITION'
        assert agent.read == []
        stored = await handler._versioned_store.get(task.id, context)  # noqa: SLF001
        assert 'late' not in [_text(m) for m in stored.task.history]
    finally:
        agent.may_read.set()
        store.release.set()
        await handler.aclose()


class _FailingSaveStore(InMemoryTaskStore):
    async def save(self, task, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN201
        last = task.history[-1] if task.history else None
        if (
            last is not None
            and _text(last) == 'boom'
            and task.status.state != TaskState.TASK_STATE_FAILED
        ):
            raise RuntimeError('db write failed')
        return await super().save(task, *args, **kwargs)


@pytest.mark.asyncio
async def test_input_whose_save_fails_runs_no_turn() -> None:
    agent = LiveAgent()
    handler = DefaultRequestHandlerV2(
        agent_executor=_LiveInputExecutor(agent),
        task_store=_FailingSaveStore(),
        agent_card=_card(),
    )
    context = ServerCallContext()
    try:
        task = await handler.on_message_send(_send('sleep'), context)
        admission = await handler._work_queue.submit(  # noqa: SLF001
            WorkItem(
                task_id=task.id,
                request=_send('boom', task.id),
                call_context=context,
                live=True,
            )
        )
        outcome = await asyncio.wait_for(admission.outcome, TIMEOUT)
        await asyncio.sleep(0.2)

        assert outcome.stream_error is not None
        assert outcome.stream_error.code == 'INTERNAL'
        assert agent.seen == ['sleep']
    finally:
        await handler.aclose()


@pytest.mark.asyncio
async def test_opening_message_declined_by_a_busy_owner(queued: Server) -> None:
    """The stream still opens with the task, then the error."""
    async with await queued.client.send_live_message(_send('hold')) as first:
        reader = Reader(first)
        task_id = (await reader.until(lambda e: True)).task.id
        await asyncio.wait_for(queued.agent.holding.wait(), TIMEOUT)
        async with await queued.client.send_live_message(
            _send('busy', task_id)
        ) as second:
            other = Reader(second)
            error = (await other.until(_error)).error
            queued.agent.gate.set()
            await other.until(_state(TaskState.TASK_STATE_INPUT_REQUIRED))

    assert other.events[0].HasField('task')
    assert error.code == 'UNAVAILABLE'
    assert error.reference_id == 'msg-busy'
    assert 'busy' not in await _history(queued, task_id)


@pytest.mark.asyncio
async def test_tenant_mismatches(live: Server) -> None:
    mismatched = StreamRequest(tenant='a', request=_send('start'))
    mismatched.request.tenant = 'b'
    with pytest.raises(InvalidParamsError):
        async for _ in live.agent_handler.on_send_live_message(
            _requests(mismatched), ServerCallContext()
        ):
            pass

    async with await live.client.send_live_message(_send('start')) as session:
        reader = Reader(session)
        await reader.until(_state(TaskState.TASK_STATE_INPUT_REQUIRED))
        stream = session._stream  # noqa: SLF001
        assert stream is not None
        await stream.send(
            StreamRequest(tenant='other', request=_send('x', message_id='mx'))
        )
        error = (await reader.until(_error)).error
        await session.send(_send('finish'))
        await reader.end()

    assert error.code == 'INVALID_ARGUMENT'
    assert error.reference_id == 'mx'


@pytest.mark.asyncio
async def test_unknown_first_payload_emits_stream_error_and_stays_open(
    live: Server,
) -> None:
    """Spec §3.2.3: unrecognized first StreamRequest emits StreamError without closing stream."""
    events = [
        e
        async for e in live.agent_handler.on_send_live_message(
            _requests(StreamRequest(), StreamRequest(request=_send('reply'))),
            ServerCallContext(),
        )
    ]

    assert [type(e).__name__ for e in events] == ['StreamError', 'Message']
    assert events[0].task_id == ''
    assert events[0].code == 'INVALID_ARGUMENT'


class _FailingAgent(LiveAgent):
    async def execute(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        if context.get_user_input() == 'crash':
            raise RuntimeError('agent bug')
        await super().execute(context, event_queue)


@pytest.mark.asyncio
async def test_agent_failure_ends_the_stream_with_failed() -> None:
    handler = DefaultRequestHandlerV2(
        agent_executor=_LiveInputExecutor(_FailingAgent()),
        task_store=InMemoryTaskStore(),
        agent_card=_card(),
    )
    context = ServerCallContext()
    try:
        task = await handler.on_message_send(_send('start'), context)
        uplink: asyncio.Queue[StreamRequest | None] = asyncio.Queue()
        uplink.put_nowait(
            StreamRequest(subscribe=SubscribeToTaskRequest(id=task.id))
        )

        async def requests() -> AsyncIterator[StreamRequest]:
            while (request := await uplink.get()) is not None:
                yield request

        events = []
        async for event in handler.on_send_live_message(requests(), context):
            events.append(event)
            if len(events) == 1:
                uplink.put_nowait(StreamRequest(request=_send('crash')))
        uplink.put_nowait(None)
    finally:
        await handler.aclose()

    assert events[-1].status.state == TaskState.TASK_STATE_FAILED


class _SilentAgent(AgentExecutor):
    async def execute(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        return

    async def cancel(self, context: RequestContext, event_queue: EventQueue):  # noqa: ANN201
        pass


@pytest.mark.asyncio
async def test_agent_with_no_reply_ends_the_call_with_an_error() -> None:
    handler = DefaultRequestHandlerV2(
        agent_executor=_SilentAgent(),
        task_store=InMemoryTaskStore(),
        agent_card=_card(),
    )
    try:
        with pytest.raises(InvalidAgentResponseError):
            async for _ in handler.on_send_live_message(
                _requests(StreamRequest(request=_send('hi'))),
                ServerCallContext(),
            ):
                pass
    finally:
        await handler.aclose()


class _FloodAgent(AgentExecutor):
    """Fills the agent queue, then keeps running."""

    def __init__(self, flood: asyncio.Event) -> None:
        self.flood = flood
        self.release = asyncio.Event()

    async def execute(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        task = context.current_task or new_task_from_user_message(
            context.message
        )
        if context.current_task is None:
            await event_queue.enqueue_event(task)
        updater = TaskUpdater(event_queue, task.id, task.context_id)
        if context.get_user_input() != 'work':
            await updater.requires_input()
            return
        await updater.start_work()
        await self.flood.wait()
        for i in range(20):
            await updater.add_artifact([Part(text=str(i))], artifact_id='a')
        await self.release.wait()
        await updater.requires_input()

    async def cancel(self, context: RequestContext, event_queue: EventQueue):  # noqa: ANN201
        pass


class _SlowWorkingStore(InMemoryTaskStore):
    def __init__(self) -> None:
        super().__init__()
        self.saving = asyncio.Event()
        self.release = asyncio.Event()

    async def save(self, task, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN201
        if task.status.state == TaskState.TASK_STATE_WORKING and not (
            task.artifacts
        ):
            self.saving.set()
            await self.release.wait()
        return await super().save(task, *args, **kwargs)


@pytest.mark.asyncio
async def test_admissions_do_not_deadlock_with_a_full_agent_queue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A tiny agent queue stands in for a slow store behind a fast agent.
    monkeypatch.setattr(
        active_task_module,
        'EventQueueSource',
        functools.partial(EventQueueSource, max_queue_size=4),
    )
    flood = asyncio.Event()
    agent = _FloodAgent(flood)
    store = _SlowWorkingStore()
    handler = DefaultRequestHandlerV2(
        agent_executor=_LiveInputExecutor(agent),
        task_store=store,
        agent_card=_card(),
    )
    context = ServerCallContext()

    def live(text: str, task_id: str) -> WorkItem:
        return WorkItem(
            task_id=task_id,
            request=_send(text, task_id),
            call_context=context,
            live=True,
        )

    async def until(ready: Callable[[], bool]) -> None:
        deadline = asyncio.get_running_loop().time() + TIMEOUT
        while not ready():
            assert asyncio.get_running_loop().time() < deadline
            await asyncio.sleep(0.01)

    try:
        task = await handler.on_message_send(_send('start'), context)
        work = _send('work', task.id)
        work.configuration.return_immediately = True
        # Returns only once WORKING is saved, so it runs alongside.
        work_sent = asyncio.ensure_future(
            handler.on_message_send(work, context)
        )
        await asyncio.wait_for(store.saving.wait(), TIMEOUT)
        active = await handler._active_task_registry.get(task.id)  # noqa: SLF001
        assert active is not None
        agent_queue = active._event_queue_agent._incoming_queue  # noqa: SLF001
        queue = handler._work_queue  # noqa: SLF001
        first = asyncio.ensure_future(queue.submit(live('x0', task.id)))
        await until(first.done)
        flood.set()
        await until(agent_queue.full)
        second = asyncio.ensure_future(queue.submit(live('x1', task.id)))
        # x1 is admitted and waits for room in the full agent queue.
        await until(lambda: len(active._live._unread) == 2)  # noqa: SLF001
        assert not second.done()
        store.release.set()

        admissions = await asyncio.wait_for(
            asyncio.gather(first, second), TIMEOUT
        )
        agent.release.set()
        outcomes = await asyncio.wait_for(
            asyncio.gather(*(a.outcome for a in admissions)), TIMEOUT
        )
        assert [o.stream_error for o in outcomes] == [None, None]
        await asyncio.wait_for(work_sent, TIMEOUT)
    finally:
        store.release.set()
        agent.release.set()
        await handler.aclose()


class _SlowFirstWorkingStore(InMemoryTaskStore):
    def __init__(self) -> None:
        super().__init__()
        self.saving = asyncio.Event()
        self.release = asyncio.Event()

    async def save(self, task, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN201
        if (
            task.status.state == TaskState.TASK_STATE_WORKING
            and len(task.history) == 2
        ):
            self.saving.set()
            await self.release.wait()
        return await super().save(task, *args, **kwargs)


@pytest.mark.asyncio
async def test_input_queued_when_the_claim_is_lost_is_declined() -> None:
    """The new owner never sees it, so the sender must send it again."""
    agent = LiveAgent()
    store = _SlowFirstWorkingStore()
    handler = DefaultRequestHandlerV2(
        agent_executor=_LiveInputExecutor(agent),
        task_store=store,
        agent_card=_card(),
    )
    context = ServerCallContext()
    try:
        task = await handler.on_message_send(_send('start'), context)
        hold = _send('hold', task.id)
        hold.configuration.return_immediately = True
        # Returns only once WORKING is saved, so it runs alongside.
        hold_sent = asyncio.ensure_future(
            handler.on_message_send(hold, context)
        )
        await asyncio.wait_for(store.saving.wait(), TIMEOUT)
        active = await handler._active_task_registry.get(task.id)  # noqa: SLF001
        assert active is not None
        admission = await handler._work_queue.submit(  # noqa: SLF001
            WorkItem(
                task_id=task.id,
                request=_send('x', task.id),
                call_context=context,
                live=True,
            )
        )
        active._on_claim_lost()  # noqa: SLF001
        store.release.set()
        outcome = await asyncio.wait_for(admission.outcome, TIMEOUT)
        stored = await store.get(task.id, context)

        assert outcome.stream_error is not None
        assert outcome.stream_error.code == 'UNAVAILABLE'
        assert 'x' not in [_text(m) for m in stored.history]
        await asyncio.wait_for(
            asyncio.gather(hold_sent, return_exceptions=True), TIMEOUT
        )
    finally:
        store.release.set()
        agent.gate.set()
        await handler.aclose()


@pytest.mark.asyncio
async def test_concurrent_grpc_live_sends_and_done_sending_are_serialized(
    live: Server,
) -> None:
    """Real grpc.aio concurrent LiveSession.send() calls must not crash C-Core."""
    async with await live.client.send_live_message(_send('read')) as session:
        reader = Reader(session)
        await reader.until(_state(TaskState.TASK_STATE_WORKING))
        batch = [f'par-{i}' for i in range(15)]
        await asyncio.gather(*(session.send(_send(text)) for text in batch))
        await session.send(_send('done'))
        await session.done_sending()
        await reader.until(_state(TaskState.TASK_STATE_INPUT_REQUIRED))

    assert sorted(live.agent.seen[1:-1]) == sorted(batch)
    assert live.agent.seen[-1] == 'done'
    assert not reader.errors()


@pytest.mark.asyncio
async def test_consumer_failure_during_live_turn_does_not_deadlock() -> None:
    """EventConsumer failure while execute() awaits context.inputs must not deadlock."""
    in_loop = asyncio.Event()

    class WaitingInputsAgent(AgentExecutor):
        async def execute(self, context, event_queue) -> None:  # noqa: ANN001
            task = context.current_task or new_task_from_user_message(
                context.message
            )
            if context.current_task is None:
                await event_queue.enqueue_event(task)
            updater = TaskUpdater(event_queue, task.id, task.context_id)
            await updater.start_work()
            in_loop.set()
            async for _ in context.inputs:
                pass

        async def cancel(self, context, event_queue) -> None:  # noqa: ANN001
            pass

    handler = DefaultRequestHandlerV2(
        agent_executor=_LiveInputExecutor(WaitingInputsAgent()),
        task_store=_FailingSaveStore(),
        agent_card=_card(),
    )
    context = ServerCallContext()
    try:
        uplink: asyncio.Queue[StreamRequest | None] = asyncio.Queue()
        uplink.put_nowait(StreamRequest(request=_send('start')))

        async def requests() -> AsyncIterator[StreamRequest]:
            while (req := await uplink.get()) is not None:
                yield req

        events = []

        async def consume() -> None:
            async for event in handler.on_send_live_message(
                requests(), context
            ):
                events.append(event)
                if len(events) == 1:
                    await asyncio.wait_for(in_loop.wait(), TIMEOUT)
                    uplink.put_nowait(StreamRequest(request=_send('boom')))

        await asyncio.wait_for(consume(), TIMEOUT)
        uplink.put_nowait(None)
        # Spec §3.1.2: mid-stream failure emits TaskStatusUpdateEvent(FAILED),
        # not a mid-stream Task snapshot; the failed live input also receives its
        # StreamError on settlement.
        task_events = [e for e in events if not isinstance(e, StreamError)]
        assert isinstance(task_events[-1], TaskStatusUpdateEvent)
        assert task_events[-1].status.state == TaskState.TASK_STATE_FAILED
        assert not any(isinstance(e, Task) for e in task_events[1:])
    finally:
        await handler.aclose()


@pytest.mark.asyncio
async def test_live_input_before_regular_turn_first_event_preserves_causal_order() -> (
    None
):
    """Live input arriving before a regular turn's first event must save after the turn's message."""
    turn2_entered = asyncio.Event()
    proceed_turn2 = asyncio.Event()

    class DeferredFirstEventAgent(AgentExecutor):
        async def execute(self, context, event_queue) -> None:  # noqa: ANN001
            text = context.get_user_input()
            task = context.current_task or new_task_from_user_message(
                context.message
            )
            if context.current_task is None:
                await event_queue.enqueue_event(task)
            updater = TaskUpdater(event_queue, task.id, task.context_id)
            if text == 'm1':
                await updater.requires_input()
                return
            if text == 'm2':
                # Pause BEFORE enqueuing the turn's first event so m3 arrives
                # while m2 is still deferred in EventConsumer.message_to_save.
                turn2_entered.set()
                await proceed_turn2.wait()
                await updater.start_work()
                await updater.complete()

        async def cancel(self, context, event_queue) -> None:  # noqa: ANN001
            pass

    store = InMemoryTaskStore()
    handler = DefaultRequestHandlerV2(
        agent_executor=_LiveInputExecutor(DeferredFirstEventAgent()),
        task_store=store,
        agent_card=_card(),
    )
    context = ServerCallContext()
    try:
        t = await handler.on_message_send(_send('m1'), context)
        turn2 = asyncio.create_task(
            handler.on_message_send(_send('m2', t.id), context)
        )
        await asyncio.wait_for(turn2_entered.wait(), TIMEOUT)
        admission = await handler.submit_work(
            WorkItem(
                task_id=t.id,
                request=_send('m3', t.id),
                call_context=context,
                live=True,
            )
        )
        await asyncio.wait_for(admission.turn_start, TIMEOUT)  # type: ignore[arg-type]
        proceed_turn2.set()
        final = await asyncio.wait_for(turn2, TIMEOUT)
        assert final.status.state == TaskState.TASK_STATE_COMPLETED
        assert [
            _text(m) for m in final.history if m.role == Role.ROLE_USER
        ] == [
            'm1',
            'm2',
            'm3',
        ]
    finally:
        await handler.aclose()


@pytest.mark.asyncio
async def test_live_input_false_declines_back_to_back_inputs(
    queued: Server,
) -> None:
    """With live_input=False, two back-to-back live inputs decline the second with UNAVAILABLE."""
    task_id = await _waiting_task(queued)
    queued.agent.gate.clear()
    async with await queued.client.send_live_message(
        SubscribeToTaskRequest(id=task_id)
    ) as session:
        reader = Reader(session)
        await reader.until(lambda e: True)
        # Fire two inputs immediately back-to-back before the first turn starts.
        await asyncio.gather(
            session.send(_send('hold', message_id='msg-1')),
            session.send(_send('second', message_id='msg-2')),
        )
        error = (await reader.until(_error)).error
        queued.agent.gate.set()
        await reader.until(_state(TaskState.TASK_STATE_INPUT_REQUIRED))

    assert error.code == 'UNAVAILABLE'
    assert error.reference_id == 'msg-2'
    assert 'second' not in await _history(queued, task_id)


@pytest.mark.asyncio
async def test_spec_empty_stream_on_non_streaming_agent_raises_immediately() -> (
    None
):
    """Spec §3.3.4: capabilities.streaming=False raises before waiting for first request."""
    handler = DefaultRequestHandlerV2(
        agent_executor=LiveAgent(),
        task_store=InMemoryTaskStore(),
        agent_card=_card(streaming=False),
    )
    with pytest.raises(UnsupportedOperationError):
        async for _ in handler.on_send_live_message(
            _requests(), ServerCallContext()
        ):
            pass


@pytest.mark.asyncio
async def test_spec_push_notification_config_rejected_when_unsupported(
    live: Server,
) -> None:
    """Spec §3.1.12 / §3.3.4: taskPushNotificationConfig returns PushNotificationNotSupportedError."""
    from a2a.types.a2a_pb2 import TaskPushNotificationConfig
    from a2a.utils.errors import PushNotificationNotSupportedError

    req = _send('start')
    req.configuration.task_push_notification_config.CopyFrom(
        TaskPushNotificationConfig(url='https://example.com/hook')
    )
    with pytest.raises(PushNotificationNotSupportedError):
        async for _ in live.agent_handler.on_send_live_message(
            _requests(StreamRequest(request=req)), ServerCallContext()
        ):
            pass


@pytest.mark.asyncio
async def test_spec_if_generation_match_ignored_on_new_task_and_enforced_on_live(
    live: Server,
) -> None:
    """Spec §§3.1.12, 3.2.2: ifGenerationMatch ignored on new task, enforced with ABORTED StreamError on live follow-up."""
    from google.protobuf.json_format import MessageToDict

    req = _send('start')
    req.configuration.if_generation_match = 5
    async with await live.client.send_live_message(req) as session:
        reader = Reader(session)
        await reader.until(_state(TaskState.TASK_STATE_INPUT_REQUIRED))
        current_gen = reader.events[-1].status_update.generation
        assert current_gen > 0

        # Mismatched generation -> in-band ABORTED StreamError, no mutation, stream stays open.
        stale = _send('stale', message_id='msg-gen-stale')
        stale.configuration.if_generation_match = current_gen + 99
        await session.send(stale)
        error = (await reader.until(_error)).error
        assert error.code == 'ABORTED'
        assert error.reference_id == 'msg-gen-stale'
        meta = MessageToDict(error.metadata)
        assert meta['reason'] == 'TASK_GENERATION_MISMATCH'
        assert meta['expectedGeneration'] == str(current_gen + 99)
        assert meta['currentGeneration'] == str(current_gen)

        # Matching generation -> accepted, emits TaskMessageUpdateEvent with generation = current_gen + 1.
        matching = _send('finish', message_id='msg-gen-match')
        matching.configuration.if_generation_match = current_gen
        await session.send(matching)
        await reader.end()

    msg_updates = [
        e.message_update for e in reader.events if e.HasField('message_update')
    ]
    assert len(msg_updates) == 1
    assert msg_updates[0].message.message_id == 'msg-gen-match'
    assert msg_updates[0].generation == current_gen + 1
    # Verify monotonic generation across every non-error event on the stream.
    gens = [
        e.task.generation
        if e.HasField('task')
        else e.status_update.generation
        if e.HasField('status_update')
        else e.artifact_update.generation
        if e.HasField('artifact_update')
        else e.message_update.generation
        for e in reader.events
        if not e.HasField('error')
    ]
    assert gens == list(range(1, len(gens) + 1))


@pytest.mark.asyncio
async def test_live_opening_if_generation_match_mismatch_opens_with_snapshot_and_aborted_error(
    live: Server,
) -> None:
    """Opening SendLiveMessage on an existing task with mismatched ifGenerationMatch emits snapshot + ABORTED StreamError."""
    task_id = await _waiting_task(live)
    task = await live.agent_handler.on_get_task(
        GetTaskRequest(id=task_id), ServerCallContext()
    )
    assert task is not None

    stale = _send('stale-open', task_id, message_id='msg-open-stale')
    stale.configuration.if_generation_match = task.generation + 7
    async with await live.client.send_live_message(stale) as session:
        reader = Reader(session)
        error = (await reader.until(_error)).error
        assert reader.events[0].HasField('task')
        assert reader.events[0].task.generation == task.generation
        assert error.code == 'ABORTED'
        assert error.reference_id == 'msg-open-stale'
        assert 'stale-open' not in await _history(live, task_id)
        # Stream stays usable: client reconciles generation and sends matching turn.
        good = _send('finish', message_id='msg-open-good')
        good.configuration.if_generation_match = task.generation
        await session.send(good)
        await reader.end()


@pytest.mark.asyncio
async def test_regular_send_message_followup_emits_message_update_to_local_live_stream(
    live: Server,
) -> None:
    """A regular SendMessage follow-up emits TaskMessageUpdateEvent to an open local live stream."""
    task_id = await _waiting_task(live)
    async with await live.client.send_live_message(
        SubscribeToTaskRequest(id=task_id)
    ) as session:
        reader = Reader(session)
        await reader.until(lambda e: e.HasField('task'))
        opening_gen = reader.events[0].task.generation

        # Send a regular unary SendMessage follow-up on the same replica.
        done = await live.agent_handler.on_message_send(
            _send('finish', task_id, message_id='msg-unary'),
            ServerCallContext(),
        )
        assert isinstance(done, Task)
        await reader.end()

    msg_updates = [
        e.message_update for e in reader.events if e.HasField('message_update')
    ]
    assert len(msg_updates) == 1
    assert msg_updates[0].message.message_id == 'msg-unary'
    assert msg_updates[0].generation == opening_gen + 1


@pytest.mark.asyncio
async def test_client_input_carries_request_metadata_and_tenant_inheritance() -> (
    None
):
    """ClientInput.metadata carries SendMessageRequest.metadata, and empty follow-up tenant inherits bound tenant."""
    from google.protobuf.struct_pb2 import Struct

    seen_meta: list[dict[str, object]] = []
    seen_tenants: list[str] = []

    class MetaAgent(AgentExecutor):
        async def execute(self, context, event_queue) -> None:  # noqa: ANN001
            task = context.current_task or new_task_from_user_message(
                context.message
            )
            if context.current_task is None:
                await event_queue.enqueue_event(task)
            updater = TaskUpdater(event_queue, task.id, task.context_id)
            await updater.start_work()
            async for item in context.inputs:
                seen_meta.append(item.metadata)
                seen_tenants.append(item.call_context.tenant)
                await updater.complete()
                return

        async def cancel(self, context, event_queue) -> None:  # noqa: ANN001
            pass

    handler = DefaultRequestHandlerV2(
        agent_executor=_LiveInputExecutor(MetaAgent()),
        task_store=InMemoryTaskStore(),
        agent_card=_card(),
    )
    uplink: asyncio.Queue[StreamRequest | None] = asyncio.Queue()
    uplink.put_nowait(StreamRequest(tenant='acme', request=_send('open')))

    async def requests() -> AsyncIterator[StreamRequest]:
        while (req := await uplink.get()) is not None:
            yield req

    try:
        events = []
        async for event in handler.on_send_live_message(
            requests(), ServerCallContext()
        ):
            events.append(event)
            if (
                isinstance(event, TaskStatusUpdateEvent)
                and event.status.state == TaskState.TASK_STATE_WORKING
            ):
                follow = _send('with-meta')
                meta = Struct()
                meta.update({'source': 'voice', 'priority': 2})
                follow.metadata.CopyFrom(meta)
                # Leave tenant empty: must inherit bound tenant 'acme'.
                uplink.put_nowait(StreamRequest(request=follow))
        uplink.put_nowait(None)
    finally:
        await handler.aclose()

    assert seen_meta == [{'source': 'voice', 'priority': 2.0}]
    assert seen_tenants == ['acme']


@pytest.mark.asyncio
async def test_grpc_metadata_deduplicates_a2a_version() -> None:
    """Spec §3.6: GrpcTransport does not send duplicate a2a-version headers."""
    from unittest.mock import MagicMock

    from a2a.client.client import ClientCallContext
    from a2a.client.transports.grpc import GrpcTransport

    transport = GrpcTransport(
        channel=MagicMock(), agent_card=_card(), protocol_version='1.1'
    )
    meta_default = transport._get_grpc_metadata(None)  # noqa: SLF001
    assert meta_default == [('a2a-version', '1.1')]

    ctx = ClientCallContext(
        service_parameters={'A2A-Version': '1.2', 'x-custom': 'val'}
    )
    meta_override = transport._get_grpc_metadata(ctx)  # noqa: SLF001
    assert [k for k, _ in meta_override].count('a2a-version') == 1
    assert ('a2a-version', '1.2') in meta_override
    assert ('x-custom', 'val') in meta_override


@pytest.mark.asyncio
async def test_local_live_stream_ends_immediately_on_terminal_event() -> None:
    """A live stream ends as soon as a terminal event is yielded, even if execute() lingers."""
    release = asyncio.Event()

    class LingeringAgent(AgentExecutor):
        async def execute(self, context, event_queue) -> None:  # noqa: ANN001
            task = new_task_from_user_message(context.message)
            await event_queue.enqueue_event(task)
            updater = TaskUpdater(event_queue, task.id, task.context_id)
            await updater.complete()
            await release.wait()

        async def cancel(self, context, event_queue) -> None:  # noqa: ANN001
            pass

    handler = DefaultRequestHandlerV2(
        agent_executor=_LiveInputExecutor(LingeringAgent()),
        task_store=InMemoryTaskStore(),
        agent_card=_card(),
    )

    async def requests() -> AsyncIterator[StreamRequest]:
        yield StreamRequest(request=_send('go'))
        await asyncio.sleep(60)

    try:
        events = []

        async def drain() -> None:
            async for event in handler.on_send_live_message(
                requests(), ServerCallContext()
            ):
                events.append(event)

        await asyncio.wait_for(drain(), timeout=2.0)
        assert isinstance(events[-1], TaskStatusUpdateEvent)
        assert events[-1].status.state == TaskState.TASK_STATE_COMPLETED
    finally:
        release.set()
        await handler.aclose()


@pytest.mark.asyncio
async def test_unread_live_inputs_capped_with_resource_exhausted() -> None:
    """Flooding unread live inputs past the cap declines excess with RESOURCE_EXHAUSTED."""
    release = asyncio.Event()

    class SlowAgent(AgentExecutor):
        async def execute(self, context, event_queue) -> None:  # noqa: ANN001
            task = new_task_from_user_message(context.message)
            await event_queue.enqueue_event(task)
            updater = TaskUpdater(event_queue, task.id, task.context_id)
            await updater.start_work()
            await release.wait()
            await updater.complete()

        async def cancel(self, context, event_queue) -> None:  # noqa: ANN001
            pass

    handler = DefaultRequestHandlerV2(
        agent_executor=_LiveInputExecutor(SlowAgent()),
        task_store=InMemoryTaskStore(),
        agent_card=_card(),
    )
    uplink: asyncio.Queue[StreamRequest | None] = asyncio.Queue()
    uplink.put_nowait(StreamRequest(request=_send('open')))

    async def requests() -> AsyncIterator[StreamRequest]:
        while (req := await uplink.get()) is not None:
            yield req

    errors: list[StreamError] = []
    try:
        async for event in handler.on_send_live_message(
            requests(), ServerCallContext()
        ):
            if (
                isinstance(event, TaskStatusUpdateEvent)
                and event.status.state == TaskState.TASK_STATE_WORKING
            ):
                for i in range(66):
                    uplink.put_nowait(
                        StreamRequest(
                            request=_send(f'flood-{i}', message_id=f'f-{i}')
                        )
                    )
            elif isinstance(event, StreamError):
                errors.append(event)
                release.set()
                uplink.put_nowait(None)
    finally:
        release.set()
        await handler.aclose()

    assert any(e.code == 'RESOURCE_EXHAUSTED' for e in errors)


@pytest.mark.asyncio
async def test_opening_tenant_preserves_context_tenant_and_rejects_mismatch() -> (
    None
):
    """Pre-populated call_context.tenant is preserved on empty frame tenant and rejected on mismatch."""
    seen_tenants: list[str] = []

    class TenantAgent(AgentExecutor):
        async def execute(self, context, event_queue) -> None:  # noqa: ANN001
            seen_tenants.append(context.call_context.tenant)
            task = new_task_from_user_message(context.message)
            await event_queue.enqueue_event(task)
            await TaskUpdater(event_queue, task.id, task.context_id).complete()

        async def cancel(self, context, event_queue) -> None:  # noqa: ANN001
            pass

    handler = DefaultRequestHandlerV2(
        agent_executor=_LiveInputExecutor(TenantAgent()),
        task_store=InMemoryTaskStore(),
        agent_card=_card(),
    )

    async def one(req: StreamRequest) -> AsyncIterator[StreamRequest]:
        yield req

    try:
        ctx_preserve = ServerCallContext(tenant='pre-bound')
        events = [
            e
            async for e in handler.on_send_live_message(
                one(StreamRequest(request=_send('hi'))), ctx_preserve
            )
        ]
        assert events
        assert seen_tenants == ['pre-bound']
        assert ctx_preserve.tenant == 'pre-bound'

        with pytest.raises(InvalidParamsError):
            async for _ in handler.on_send_live_message(
                one(StreamRequest(tenant='other', request=_send('hi'))),
                ServerCallContext(tenant='pre-bound'),
            ):
                pass
    finally:
        await handler.aclose()


@pytest.mark.asyncio
async def test_declined_aborted_live_input_releases_idle_active_task() -> None:
    """A declined ABORTED live input on an idle task releases ActiveTask cleanly."""
    handler = DefaultRequestHandlerV2(
        agent_executor=_LiveInputExecutor(LiveAgent()),
        task_store=InMemoryTaskStore(),
        agent_card=_card(),
    )
    ctx = ServerCallContext()
    try:
        task = await handler.on_message_send(_send('start'), ctx)
        assert isinstance(task, Task)
        stale = _send('stale', task.id, message_id='m-stale')
        stale.configuration.if_generation_match = task.generation + 99
        admission = await handler.submit_work(
            WorkItem(
                task_id=task.id, request=stale, call_context=ctx, live=True
            )
        )
        outcome = await asyncio.wait_for(admission.outcome, TIMEOUT)  # type: ignore[arg-type]
        assert outcome.stream_error is not None
        assert outcome.stream_error.code == 'ABORTED'

        # Idle ActiveTask must be released rather than pinned in the registry.
        for _ in range(50):
            if await handler._active_task_registry.get(task.id) is None:  # noqa: SLF001
                break
            await asyncio.sleep(0.02)
        assert await handler._active_task_registry.get(task.id) is None  # noqa: SLF001
    finally:
        await handler.aclose()


@pytest.mark.asyncio
async def test_live_input_save_attributes_sender_call_context() -> None:
    """TaskEventInfo.context for a live input carries the sender's ServerCallContext."""
    from a2a.plugins.base import TaskObserverPlugin
    from a2a.plugins.manager import sequential
    from a2a.plugins.types import TaskEventInfo

    seen_contexts: list[tuple[str, object]] = []

    class RecordingTaskPlugin(TaskObserverPlugin):
        async def on_task_event(self, info: TaskEventInfo) -> None:
            if isinstance(info.event, TaskMessageUpdateEvent):
                seen_contexts.append(
                    (
                        info.event.message.message_id,
                        info.context.state.get('caller'),
                    )
                )

    plugins = sequential(RecordingTaskPlugin())
    handler = DefaultRequestHandlerV2(
        agent_executor=_LiveInputExecutor(LiveAgent()),
        task_store=InMemoryTaskStore(),
        agent_card=_card(),
        plugins=plugins,
    )
    try:
        task = await handler.on_message_send(
            _send('start'), ServerCallContext(state={'caller': 'turn1'})
        )
        assert isinstance(task, Task)
        admission = await handler.submit_work(
            WorkItem(
                task_id=task.id,
                request=_send('finish', task.id, message_id='m-live'),
                call_context=ServerCallContext(state={'caller': 'live-sender'}),
                live=True,
            )
        )
        await asyncio.wait_for(admission.outcome, TIMEOUT)  # type: ignore[arg-type]
        assert ('m-live', 'live-sender') in seen_contexts
    finally:
        await handler.aclose()


@pytest.mark.asyncio
async def test_duplicate_live_message_id_is_idempotent_and_does_not_bump_generation(
    live: Server,
) -> None:
    """Resending an already-persisted message_id does not bump generation or duplicate events."""
    async with await live.client.send_live_message(_send('read')) as session:
        reader = Reader(session)
        await reader.until(_state(TaskState.TASK_STATE_WORKING))
        await session.send(_send('once', message_id='dup-id'))
        await reader.until(
            lambda e: (
                e.HasField('message_update')
                and e.message_update.message.message_id == 'dup-id'
            )
        )
        # Resend the exact same message_id, then send 'done'.
        await session.send(_send('once', message_id='dup-id'))
        await session.send(_send('done', message_id='done-id'))
        await reader.until(_state(TaskState.TASK_STATE_INPUT_REQUIRED))
        await session.close()

    dup_updates = [
        e.message_update
        for e in reader.events
        if e.HasField('message_update')
        and e.message_update.message.message_id == 'dup-id'
    ]
    done_updates = [
        e.message_update
        for e in reader.events
        if e.HasField('message_update')
        and e.message_update.message.message_id == 'done-id'
    ]
    gens = [
        e.task.generation
        if e.HasField('task')
        else e.status_update.generation
        if e.HasField('status_update')
        else e.artifact_update.generation
        if e.HasField('artifact_update')
        else e.message_update.generation
        for e in reader.events
        if e.HasField('task')
        or e.HasField('status_update')
        or e.HasField('artifact_update')
        or e.HasField('message_update')
    ]
    assert len(dup_updates) == 1
    assert len(done_updates) == 1
    # Every emitted event advances generation by +1 with no gap from the duplicate message_id.
    assert gens == list(range(gens[0], gens[0] + len(gens)))
    assert live.agent.seen == ['read', 'once', 'done']


@pytest.mark.asyncio
async def test_live_message_enforces_required_extensions_after_streaming_check() -> (
    None
):
    """SendLiveMessage checks required extensions after streaming capability when enabled."""
    from a2a.types.a2a_pb2 import AgentExtension
    from a2a.utils.errors import ExtensionSupportRequiredError

    req_ext = 'https://example.com/ext/required'

    async def empty_requests() -> AsyncIterator[StreamRequest]:
        return
        yield  # pragma: no cover

    # Streaming disabled still takes precedence over missing required extension.
    no_stream_card = _card(streaming=False)
    no_stream_card.capabilities.extensions.append(
        AgentExtension(uri=req_ext, required=True)
    )
    handler_no_stream = DefaultRequestHandlerV2(
        agent_executor=_LiveInputExecutor(LiveAgent()),
        task_store=InMemoryTaskStore(),
        agent_card=no_stream_card,
        validate_required_extensions=True,
    )
    try:
        with pytest.raises(UnsupportedOperationError):
            async for _ in handler_no_stream.on_send_live_message(
                empty_requests(), ServerCallContext()
            ):
                pass
    finally:
        await handler_no_stream.aclose()

    # Streaming enabled, default validate_required_extensions=False does not reject.
    stream_card = _card(streaming=True)
    stream_card.capabilities.extensions.append(
        AgentExtension(uri=req_ext, required=True)
    )
    handler_default = DefaultRequestHandlerV2(
        agent_executor=_LiveInputExecutor(LiveAgent()),
        task_store=InMemoryTaskStore(),
        agent_card=stream_card,
    )
    try:
        events = [
            e
            async for e in handler_default.on_send_live_message(
                empty_requests(), ServerCallContext()
            )
        ]
        assert events == []
    finally:
        await handler_default.aclose()

    # Streaming enabled with validate_required_extensions=True rejects missing extension.
    handler = DefaultRequestHandlerV2(
        agent_executor=_LiveInputExecutor(LiveAgent()),
        task_store=InMemoryTaskStore(),
        agent_card=stream_card,
        validate_required_extensions=True,
    )
    try:
        with pytest.raises(ExtensionSupportRequiredError):
            async for _ in handler.on_send_live_message(
                empty_requests(), ServerCallContext()
            ):
                pass

        # Supplying the required extension passes validation cleanly.
        ctx_ok = ServerCallContext(requested_extensions={req_ext})
        events = [
            e
            async for e in handler.on_send_live_message(
                empty_requests(), ctx_ok
            )
        ]
        assert events == []
    finally:
        await handler.aclose()


@pytest.mark.asyncio
async def test_live_message_rejects_unsafe_push_notification_url() -> None:
    """SendLiveMessage enforces SSRF push URL validation on opening requests when configured."""
    from a2a.server.tasks.inmemory_push_notification_config_store import (
        InMemoryPushNotificationConfigStore,
    )
    from a2a.types.a2a_pb2 import TaskPushNotificationConfig
    from a2a.utils.push_url_validator import validate_push_notification_url

    card = _card(streaming=True)
    card.capabilities.push_notifications = True
    handler = DefaultRequestHandlerV2(
        agent_executor=_LiveInputExecutor(LiveAgent()),
        task_store=InMemoryTaskStore(),
        agent_card=card,
        push_config_store=InMemoryPushNotificationConfigStore(),
        push_url_validator=validate_push_notification_url,
    )

    async def opening_unsafe_push() -> AsyncIterator[StreamRequest]:
        req = _send('finish')
        req.configuration.task_push_notification_config.CopyFrom(
            TaskPushNotificationConfig(url='http://127.0.0.1:9999/hook')
        )
        yield StreamRequest(request=req)

    try:
        with pytest.raises(InvalidParamsError):
            async for _ in handler.on_send_live_message(
                opening_unsafe_push(), ServerCallContext()
            ):
                pass
    finally:
        await handler.aclose()


@pytest.mark.asyncio
async def test_grpc_send_live_message_validates_version_metadata() -> None:
    """GrpcHandler.SendLiveMessage validates A2A-Version metadata and sets protocol_version."""
    from a2a.client.client import ClientCallContext
    from a2a.client.transports.grpc import _map_grpc_error
    from a2a.utils.errors import InvalidRequestError, VersionNotSupportedError

    seen_versions: list[str] = []

    class VersionAgent(AgentExecutor):
        async def execute(self, context, event_queue) -> None:  # noqa: ANN001
            assert context.call_context is not None
            seen_versions.append(context.call_context.protocol_version)
            task = new_task_from_user_message(context.message)
            await event_queue.enqueue_event(task)
            updater = TaskUpdater(event_queue, task.id, task.context_id)
            await updater.complete()

        async def cancel(self, context, event_queue) -> None:  # noqa: ANN001
            pass

    card = _card()
    server = grpc.aio.server()
    port = server.add_insecure_port('[::]:0')
    card.supported_interfaces[0].url = f'localhost:{port}'
    handler = DefaultRequestHandlerV2(
        agent_executor=_LiveInputExecutor(VersionAgent()),
        task_store=InMemoryTaskStore(),
        agent_card=card,
    )
    a2a_pb2_grpc.add_A2AServiceServicer_to_server(GrpcHandler(handler), server)
    await server.start()
    client = ClientFactory(
        config=ClientConfig(
            grpc_channel_factory=grpc.aio.insecure_channel,
            supported_protocol_bindings=[TransportProtocol.GRPC],
        )
    ).create(card)
    try:
        # Unsupported major version is rejected by GrpcHandler before running the handler.
        with pytest.raises(VersionNotSupportedError):
            async with await client.send_live_message(
                _send('hi'),
                context=ClientCallContext(
                    service_parameters={'A2A-Version': '2.0'}
                ),
            ) as session:
                async for _ in session:
                    pass
        assert seen_versions == []

        # Duplicate a2a-version metadata headers fail with InvalidRequestError.
        channel = grpc.aio.insecure_channel(f'localhost:{port}')
        try:
            stub = a2a_pb2_grpc.A2AServiceStub(channel)
            call = stub.SendLiveMessage(
                metadata=[('a2a-version', '1.1'), ('a2a-version', '1.0')]
            )
            await call.write(StreamRequest(request=_send('dup-ver')))
            await call.done_writing()
            with pytest.raises(grpc.aio.AioRpcError) as exc_info:
                await call.read()
            with pytest.raises(InvalidRequestError):
                _map_grpc_error(exc_info.value)
        finally:
            await channel.close()
        assert seen_versions == []

        # Valid A2A-Version 1.1 succeeds and populates ServerCallContext.protocol_version.
        async with await client.send_live_message(
            _send('ok'),
            context=ClientCallContext(
                service_parameters={'A2A-Version': '1.1'}
            ),
        ) as session:
            events = [e async for e in session]
        assert events
        assert seen_versions == ['1.1']
    finally:
        await client.close()
        await handler.aclose()
        await server.stop(0)


@pytest.mark.asyncio
async def test_minimal_custom_request_handler_subclass_still_works() -> None:
    """A custom RequestHandler subclass without on_send_live_message still instantiates and runs."""
    from a2a.server.events.event_queue import Event
    from a2a.types.a2a_pb2 import (
        DeleteTaskPushNotificationConfigRequest,
        GetExtendedAgentCardRequest,
        GetTaskPushNotificationConfigRequest,
        ListTaskPushNotificationConfigsRequest,
        ListTaskPushNotificationConfigsResponse,
        ListTasksResponse,
        TaskPushNotificationConfig,
        TaskStatus,
    )

    class MinimalHandler(RequestHandler):
        async def on_get_task(
            self, params: GetTaskRequest, context: ServerCallContext
        ) -> Task | None:
            del context
            return Task(
                id=params.id,
                context_id='ctx',
                status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
            )

        async def on_cancel_task(
            self, params: CancelTaskRequest, context: ServerCallContext
        ) -> Task | None:
            del params, context
            return None

        async def on_message_send(
            self, params: SendMessageRequest, context: ServerCallContext
        ) -> Task | Message:
            del params, context
            raise UnsupportedOperationError

        async def on_message_send_stream(
            self, params: SendMessageRequest, context: ServerCallContext
        ) -> AsyncGenerator[Event, None]:
            del params, context
            raise UnsupportedOperationError
            yield  # pragma: no cover

        async def on_subscribe_to_task(
            self, params: SubscribeToTaskRequest, context: ServerCallContext
        ) -> AsyncGenerator[Event, None]:
            del params, context
            raise UnsupportedOperationError
            yield  # pragma: no cover

        async def on_create_task_push_notification_config(
            self,
            params: TaskPushNotificationConfig,
            context: ServerCallContext,
        ) -> TaskPushNotificationConfig:
            del params, context
            raise UnsupportedOperationError

        async def on_get_task_push_notification_config(
            self,
            params: GetTaskPushNotificationConfigRequest,
            context: ServerCallContext,
        ) -> TaskPushNotificationConfig:
            del params, context
            raise UnsupportedOperationError

        async def on_list_tasks(
            self, params: ListTasksRequest, context: ServerCallContext
        ) -> ListTasksResponse:
            del params, context
            return ListTasksResponse()

        async def on_list_task_push_notification_configs(
            self,
            params: ListTaskPushNotificationConfigsRequest,
            context: ServerCallContext,
        ) -> ListTaskPushNotificationConfigsResponse:
            del params, context
            return ListTaskPushNotificationConfigsResponse()

        async def on_delete_task_push_notification_config(
            self,
            params: DeleteTaskPushNotificationConfigRequest,
            context: ServerCallContext,
        ) -> None:
            del params, context

        async def on_get_extended_agent_card(
            self,
            params: GetExtendedAgentCardRequest,
            context: ServerCallContext,
        ) -> AgentCard:
            del params, context
            return _card()

    handler = MinimalHandler()
    got = await handler.on_get_task(
        GetTaskRequest(id='t-min'), ServerCallContext()
    )
    assert got is not None
    assert got.id == 't-min'

    async def empty_requests() -> AsyncIterator[StreamRequest]:
        return
        yield  # pragma: no cover

    with pytest.raises(UnsupportedOperationError):
        async for _ in handler.on_send_live_message(
            empty_requests(), ServerCallContext()
        ):
            pass


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('context', 'sees_update'),
    [pytest.param(None, True, id='1.1'), pytest.param(_V1_0, False, id='1.0')],
)
async def test_send_streaming_message_never_delivers_message_update_or_error(
    live: Server, context: ClientCallContext | None, sees_update: bool
) -> None:
    """SendStreamingMessage on the running replica never delivers error payloads, and messageUpdate only to 1.1 clients.

    A 1.0 stream ends at INPUT_REQUIRED; a 1.1 stream stays open and ends
    when the task completes.
    """
    streaming_events: list[StreamResponse] = []
    working = asyncio.Event()
    interrupted = asyncio.Event()

    async def run_plain_stream() -> None:
        async for resp in live.client.send_message(
            _send('read'), context=context
        ):
            streaming_events.append(resp)
            if (
                resp.HasField('status_update')
                and resp.status_update.status.state
                == TaskState.TASK_STATE_WORKING
            ):
                working.set()
            if _state(TaskState.TASK_STATE_INPUT_REQUIRED)(resp):
                interrupted.set()

    stream_task = asyncio.create_task(run_plain_stream())
    await asyncio.wait_for(working.wait(), TIMEOUT)
    task_id = streaming_events[0].task.id

    async with await live.client.send_live_message(
        SubscribeToTaskRequest(id=task_id)
    ) as session:
        reader = Reader(session)
        await reader.until(lambda e: True)
        await session.send(SendMessageRequest())
        await reader.until(_error)
        await session.send(_send('note'))
        await reader.until(_update_for('note'))
        await session.send(_send('done'))
        await reader.until(_state(TaskState.TASK_STATE_INPUT_REQUIRED))
        await asyncio.wait_for(interrupted.wait(), TIMEOUT)
        if sees_update:
            await asyncio.wait({stream_task}, timeout=0.2)
            assert not stream_task.done()
            await session.send(_send('finish'))
            await reader.until(_state(TaskState.TASK_STATE_COMPLETED))

    await asyncio.wait_for(stream_task, TIMEOUT)
    assert streaming_events
    assert not any(e.HasField('error') for e in streaming_events)
    updates = [
        _text(e.message_update.message)
        for e in streaming_events
        if e.HasField('message_update')
    ]
    assert updates == (['note', 'done', 'finish'] if sees_update else [])
    assert streaming_events[-1].status_update.status.state == (
        TaskState.TASK_STATE_COMPLETED
        if sees_update
        else TaskState.TASK_STATE_INPUT_REQUIRED
    )


class _CountingContextBuilder(SimpleRequestContextBuilder):
    def __init__(self) -> None:
        super().__init__()
        self.built: list[RequestContext] = []

    async def build(
        self,
        context: ServerCallContext,
        params: SendMessageRequest | None = None,
        task_id: str | None = None,
        context_id: str | None = None,
        task: Task | None = None,
    ) -> RequestContext:
        request_context = await super().build(
            context=context,
            params=params,
            task_id=task_id,
            context_id=context_id,
            task=task,
        )
        self.built.append(request_context)
        return request_context


class _ContextRecordingAgent(AgentExecutor):
    """Records each context; completes on 'done', else asks for input."""

    def __init__(self) -> None:
        self.seen: list[RequestContext] = []

    async def execute(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        self.seen.append(context)
        assert context.message is not None
        task = context.current_task
        if task is None:
            task = new_task_from_user_message(context.message)
            await event_queue.enqueue_event(task)
        updater = TaskUpdater(event_queue, task.id, task.context_id)
        if _text(context.message) == 'done':
            await updater.complete()
        else:
            await updater.requires_input()

    async def cancel(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        pass


async def _queued_requests(
    queue: 'asyncio.Queue[StreamRequest | None]',
) -> AsyncIterator[StreamRequest]:
    while (request := await queue.get()) is not None:
        yield request


async def _collect_live(
    handler: DefaultRequestHandlerV2,
    requests: AsyncIterator[StreamRequest],
    context: ServerCallContext,
) -> list[object]:
    return [
        event async for event in handler.on_send_live_message(requests, context)
    ]


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_live_requests_build_their_request_context_once() -> None:
    """Each live request that reaches the agent builds one RequestContext."""
    agent = _ContextRecordingAgent()
    builder = _CountingContextBuilder()
    handler = DefaultRequestHandlerV2(
        agent_executor=_LiveInputExecutor(agent),
        task_store=InMemoryTaskStore(),
        agent_card=_card(),
        request_context_builder=builder,
    )
    requests: asyncio.Queue[StreamRequest | None] = asyncio.Queue()
    requests.put_nowait(StreamRequest(request=_send('start')))
    events: list[object] = []

    async def run() -> None:
        async for event in handler.on_send_live_message(
            _queued_requests(requests), ServerCallContext()
        ):
            events.append(event)
            if (
                isinstance(event, TaskStatusUpdateEvent)
                and event.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
            ):
                requests.put_nowait(StreamRequest(request=_send('done')))
        requests.put_nowait(None)

    try:
        await asyncio.wait_for(run(), TIMEOUT)

        assert len(agent.seen) == 2
        assert len(builder.built) == 2
        assert agent.seen == builder.built
        first = events[0]
        assert isinstance(first, Task)
        assert agent.seen[0].context_id == first.context_id
        assert agent.seen[0].task_id == first.id
        assert handler._prepared_contexts == {}  # noqa: SLF001
    finally:
        await handler.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_live_opening_for_an_existing_task_builds_one_context() -> None:
    agent = _ContextRecordingAgent()
    builder = _CountingContextBuilder()
    handler = DefaultRequestHandlerV2(
        agent_executor=_LiveInputExecutor(agent),
        task_store=InMemoryTaskStore(),
        agent_card=_card(),
        request_context_builder=builder,
    )
    context = ServerCallContext()
    try:
        task = await handler.on_message_send(_send('start'), context)
        assert isinstance(task, Task)
        builder.built.clear()
        agent.seen.clear()
        await asyncio.wait_for(
            _collect_live(
                handler,
                _requests(StreamRequest(request=_send('done', task.id))),
                context,
            ),
            TIMEOUT,
        )

        assert len(agent.seen) == 1
        assert agent.seen == builder.built
        assert agent.seen[0].context_id == task.context_id
    finally:
        await handler.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_validated_requests_never_submitted_leave_nothing_behind() -> (
    None
):
    builder = _CountingContextBuilder()
    handler = DefaultRequestHandlerV2(
        agent_executor=_LiveInputExecutor(_ContextRecordingAgent()),
        task_store=InMemoryTaskStore(),
        agent_card=_card(),
        request_context_builder=builder,
    )
    try:
        for text in ('one', 'two', 'three'):
            params = _send(text)
            task_id = await handler.validate_send_request(
                params, ServerCallContext()
            )
            assert task_id
            assert not params.message.task_id
        built = [weakref.ref(context) for context in builder.built]
        builder.built.clear()
        gc.collect()

        assert len(built) == 3
        assert [ref() for ref in built] == [None, None, None]
        assert handler._prepared_contexts == {}  # noqa: SLF001
    finally:
        await handler.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_live_opening_declined_by_a_task_ending_in_flight_fails_the_call() -> (
    None
):
    """An opening message the task ended before taking fails the call."""
    agent = LiveAgent()
    handler = DefaultRequestHandlerV2(
        agent_executor=_LiveInputExecutor(agent),
        task_store=InMemoryTaskStore(),
        agent_card=_card(),
    )
    context = ServerCallContext()
    first: asyncio.Queue[StreamRequest | None] = asyncio.Queue()
    first.put_nowait(StreamRequest(request=_send('hold finish')))
    first_events: list[object] = []
    opened = asyncio.Event()

    async def run_first() -> None:
        async for event in handler.on_send_live_message(
            _queued_requests(first), context
        ):
            first_events.append(event)
            opened.set()

    owner = asyncio.create_task(run_first())
    late: asyncio.Task[list[object]] | None = None
    try:
        await asyncio.wait_for(opened.wait(), TIMEOUT)
        await asyncio.wait_for(agent.holding.wait(), TIMEOUT)
        task_id = first_events[0].id  # type: ignore[attr-defined]
        active = await handler._active_task_registry.get(task_id)  # noqa: SLF001
        assert active is not None
        admit_input = active.admit_input
        admitting = asyncio.Event()
        admit_gate = asyncio.Event()

        async def gated_admit_input(queued):  # noqa: ANN001, ANN202
            if queued.input.message.message_id == 'm-late':
                admitting.set()
                await admit_gate.wait()
            return await admit_input(queued)

        active.admit_input = gated_admit_input  # type: ignore[method-assign]
        late = asyncio.create_task(
            _collect_live(
                handler,
                _requests(
                    StreamRequest(request=_send('late', task_id, 'm-late'))
                ),
                context,
            )
        )
        await asyncio.wait_for(admitting.wait(), TIMEOUT)
        # The task completes after the late opening passed validation.
        agent.gate.set()
        await asyncio.wait_for(owner, TIMEOUT)
        await asyncio.wait_for(active._is_finished.wait(), TIMEOUT)  # noqa: SLF001
        admit_gate.set()

        with pytest.raises(UnsupportedOperationError):
            await asyncio.wait_for(late, TIMEOUT)
        assert agent.seen == ['hold finish']
        stored = await handler.on_get_task(GetTaskRequest(id=task_id), context)
        assert stored is not None
        assert [m.message_id for m in stored.history] == ['msg-hold finish']
    finally:
        agent.gate.set()
        for task in (owner, late):
            if task is not None and not task.done():
                task.cancel()
        await asyncio.gather(
            *(t for t in (owner, late) if t is not None),
            return_exceptions=True,
        )
        await handler.aclose()


HTTP_BINDINGS = [
    pytest.param(TransportProtocol.HTTP_JSON, id='REST'),
    pytest.param(TransportProtocol.JSONRPC, id='JSON-RPC'),
]


class HttpServer:
    """A `Server` whose handler is also served over REST and JSON-RPC."""

    def __init__(self, server: Server, binding: str, base_url: str) -> None:
        self.server = server
        self.agent = server.agent
        self.binding = binding
        self.base_url = base_url
        self._clients: list[tuple[Client, AsyncClient]] = []

    @property
    def url(self) -> str:
        if self.binding == TransportProtocol.JSONRPC:
            return f'{self.base_url}/jsonrpc'
        return self.base_url

    def client(
        self, streaming: bool = True, http: AsyncClient | None = None
    ) -> Client:
        """A real client on this binding, closed with the server."""
        card = AgentCard()
        card.CopyFrom(self.server.agent_handler.agent_card)
        del card.supported_interfaces[:]
        card.supported_interfaces.append(
            AgentInterface(protocol_binding=self.binding, url=self.url)
        )
        http = http or httpx_lib.AsyncClient(timeout=TIMEOUT)
        client = ClientFactory(
            config=ClientConfig(
                httpx_client=http,
                streaming=streaming,
                supported_protocol_bindings=[self.binding],
            )
        ).create(card)
        self._clients.append((client, http))
        return client

    def body(self, request: StreamRequest) -> object:
        """The HTTP body of a `SendLiveMessage` call carrying `request`."""
        payload = MessageToDict(request)
        if self.binding == TransportProtocol.JSONRPC:
            return {
                'jsonrpc': '2.0',
                'id': 1,
                'method': 'SendLiveMessage',
                'params': payload,
            }
        return payload

    def path(self) -> str:
        if self.binding == TransportProtocol.JSONRPC:
            return '/jsonrpc'
        return '/message:live'

    async def aclose(self) -> None:
        for client, http in self._clients:
            await client.close()
            await http.aclose()


@contextlib.asynccontextmanager
async def _http(server: Server, binding: str) -> AsyncIterator[HttpServer]:
    """Serves `server`'s handler over HTTP with uvicorn on a free port.

    A real server, since an in-process ASGI transport buffers each response
    whole and so cannot carry a stream that stays open.
    """
    uvicorn = pytest.importorskip('uvicorn')

    class NoSignalServer(uvicorn.Server):
        def install_signal_handlers(self) -> None:
            pass

        @contextlib.contextmanager
        def capture_signals(self):  # type: ignore[override]  # noqa: ANN202
            yield

    handler = server.agent_handler
    app = Starlette(
        routes=[
            *create_jsonrpc_routes(request_handler=handler, rpc_url='/jsonrpc'),
            *create_rest_routes(request_handler=handler),
        ]
    )
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(('127.0.0.1', 0))
    sock.listen(128)
    port = sock.getsockname()[1]
    http_server = NoSignalServer(
        uvicorn.Config(
            app=app,
            log_level='error',
            lifespan='off',
            timeout_graceful_shutdown=5,
        )
    )
    serving = asyncio.create_task(http_server.serve(sockets=[sock]))
    deadline = asyncio.get_running_loop().time() + TIMEOUT
    while not http_server.started:
        assert not serving.done(), serving
        assert asyncio.get_running_loop().time() < deadline
        await asyncio.sleep(0.01)
    served = HttpServer(server, binding, f'http://127.0.0.1:{port}')
    try:
        yield served
    finally:
        await served.aclose()
        http_server.should_exit = True
        await asyncio.wait_for(serving, TIMEOUT)
        sock.close()


async def _serve_http(
    binding: str,
    live_input: bool,
    plugin_manager: plugins.PluginManager | None = None,
) -> AsyncGenerator[HttpServer, None]:
    async for server in _serve(
        live_input=live_input, plugin_manager=plugin_manager
    ):
        async with _http(server, binding) as http:
            yield http


@pytest_asyncio.fixture(params=HTTP_BINDINGS)
async def http_live(
    request: pytest.FixtureRequest,
) -> AsyncGenerator[HttpServer, None]:
    async for http in _serve_http(request.param, live_input=True):
        yield http


@pytest_asyncio.fixture(params=HTTP_BINDINGS)
async def http_queued(
    request: pytest.FixtureRequest,
) -> AsyncGenerator[HttpServer, None]:
    async for http in _serve_http(request.param, live_input=False):
        yield http


async def _follow_up(
    client: Client, request: SendMessageRequest
) -> StreamResponse:
    """Sends `request` as one follow-up call; returns its only response."""
    async with await client.send_live_message(request) as session:
        responses = await asyncio.wait_for(_collect(session), TIMEOUT)
    assert len(responses) == 1, responses
    return responses[0]


async def _collect(
    session: AsyncIterable[StreamResponse],
) -> list[StreamResponse]:
    return [response async for response in session]


async def _http_waiting_task(client: Client, text: str = 'start') -> str:
    """Creates a task that waits for input, over `client`.

    Declares 1.0, whose stream ends at INPUT_REQUIRED.
    """
    async for response in client.send_message(_send(text), context=_V1_0):
        if response.HasField('task'):
            task_id = response.task.id
    return task_id


async def _until(ready: Callable[[], bool]) -> None:
    deadline = asyncio.get_running_loop().time() + TIMEOUT
    while not ready():
        assert asyncio.get_running_loop().time() < deadline
        await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_http_live_session_sends_input_to_the_running_agent(
    http_live: HttpServer,
) -> None:
    client = http_live.client()
    async with await client.send_live_message(_send('read finish')) as session:
        reader = Reader(session)
        await reader.until(_state(TaskState.TASK_STATE_WORKING))
        for text in ('a', 'b', 'done'):
            await session.send(_send(text))
        events = await reader.end()

    assert events[0].HasField('task')
    assert events[-1].status_update.status.state == (
        TaskState.TASK_STATE_COMPLETED
    )
    assert not reader.errors()
    assert [
        _text(e.message_update.message)
        for e in events
        if e.HasField('message_update')
    ] == ['a', 'b', 'done']
    assert http_live.agent.executions == ['read finish']
    assert http_live.agent.seen == ['read finish', 'a', 'b', 'done']


@pytest.mark.asyncio
async def test_http_subscribe_then_send_continues_a_task(
    http_live: HttpServer,
) -> None:
    client = http_live.client()
    task_id = await _http_waiting_task(client)

    async with await client.send_live_message(
        SubscribeToTaskRequest(id=task_id)
    ) as session:
        reader = Reader(session)
        first = await reader.until(lambda e: True)
        await session.send(_send('finish'))
        events = await reader.end()

    assert first.task.id == task_id
    assert first.task.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
    assert any(_update_for('finish')(e) for e in events)
    assert events[-1].status_update.status.state == (
        TaskState.TASK_STATE_COMPLETED
    )
    assert not reader.errors()
    assert http_live.agent.executions == ['start', 'finish']


@pytest.mark.asyncio
async def test_http_opening_message_for_a_task_is_one_follow_up(
    http_live: HttpServer,
) -> None:
    client = http_live.client()
    task_id = await _http_waiting_task(client)

    # The task keeps waiting for input, so an opened stream would not end.
    response = await _follow_up(client, _send('next', task_id))

    assert response.task.id == task_id
    assert [
        _text(m) for m in response.task.history if m.role == Role.ROLE_USER
    ] == ['start', 'next']
    await _until(lambda: http_live.agent.executions == ['start', 'next'])


@pytest.mark.asyncio
async def test_http_declined_follow_up_raises_and_the_stream_goes_on(
    http_queued: HttpServer,
) -> None:
    agent = http_queued.agent
    client = http_queued.client()
    async with await client.send_live_message(_send('hold')) as session:
        reader = Reader(session)
        await reader.until(lambda e: True)
        await asyncio.wait_for(agent.holding.wait(), TIMEOUT)
        with pytest.raises(UnsupportedOperationError):
            await session.send(_send('busy'))
        agent.gate.set()
        await reader.until(_state(TaskState.TASK_STATE_INPUT_REQUIRED))
        await session.send(_send('finish'))
        events = await reader.end()

    assert not reader.errors()
    assert events[-1].status_update.status.state == (
        TaskState.TASK_STATE_COMPLETED
    )
    assert agent.executions == ['hold', 'finish']


@pytest.mark.asyncio
@pytest.mark.parametrize('binding', HTTP_BINDINGS)
async def test_http_input_from_another_client_reaches_the_open_stream(
    binding: str,
) -> None:
    recorder = ServerRecorder()
    async for http in _serve_http(
        binding, live_input=True, plugin_manager=plugins.sequential(recorder)
    ):
        async with await http.client().send_live_message(
            _send('read finish')
        ) as session:
            reader = Reader(session)
            task_id = (await reader.until(lambda e: True)).task.id
            await reader.until(_state(TaskState.TASK_STATE_WORKING))
            other = http.client()
            hello = await _follow_up(other, _send('hello', task_id))
            await reader.until(_update_for('hello'))
            done = await _follow_up(other, _send('done', task_id))
            events = await reader.end()
        agent = http.agent

    assert hello.task.id == task_id
    assert done.task.id == task_id
    assert events[-1].status_update.status.state == (
        TaskState.TASK_STATE_COMPLETED
    )
    assert agent.executions == ['read finish']
    assert agent.seen == ['read finish', 'hello', 'done']
    # Plugins see follow-up calls under the same method as the stream.
    assert [
        (method, payload.request.message.message_id)  # type: ignore[attr-defined]
        for method, payload in recorder.calls
        if method != 'after'
    ] == [
        ('send_live_message', 'msg-read finish'),
        ('send_live_message', 'msg-hello'),
        ('send_live_message', 'msg-done'),
    ]


@pytest.mark.asyncio
async def test_live_input_reaches_a_task_started_by_send_message(
    http_live: HttpServer,
) -> None:
    agent = http_live.agent
    client = http_live.client()
    sender = http_live.client(streaming=False)
    queue = http_live.server.agent_handler._work_queue  # noqa: SLF001
    submit = queue.submit
    plain_queued = asyncio.Event()

    async def recording_submit(item: WorkItem) -> Admission:
        admission = await submit(item)
        if item.request.message.message_id == 'msg-plain':  # type: ignore[union-attr]
            plain_queued.set()
        return admission

    queue.submit = recording_submit  # type: ignore[method-assign]
    start = _send('hold read')
    start.configuration.return_immediately = True
    [started] = [r async for r in sender.send_message(start)]
    task_id = started.task.id
    await asyncio.wait_for(agent.holding.wait(), TIMEOUT)

    live = await _follow_up(client, _send('live', task_id))
    # An ordinary send made while execute() runs queues its own turn.
    plain = _send('plain', task_id)
    plain.configuration.return_immediately = True
    plain_sent = asyncio.ensure_future(_collect(sender.send_message(plain)))
    await asyncio.wait_for(plain_queued.wait(), TIMEOUT)
    agent.gate.set()
    await _follow_up(client, _send('done', task_id))
    [queued] = await asyncio.wait_for(plain_sent, TIMEOUT)
    await _until(lambda: len(agent.executions) == 2)

    assert live.task.id == task_id
    assert queued.task.id == task_id
    assert agent.executions == ['hold read', 'plain']
    assert agent.seen == ['hold read', 'live', 'done', 'plain']


@pytest.mark.asyncio
async def test_live_input_reaches_a_task_started_by_streaming_send(
    http_live: HttpServer,
) -> None:
    agent = http_live.agent
    client = http_live.client()
    reader = Reader(client.send_message(_send('hold read')))
    task_id = (await reader.until(lambda e: True)).task.id
    await asyncio.wait_for(agent.holding.wait(), TIMEOUT)

    response = await _follow_up(client, _send('http', task_id))
    async with await http_live.server.client.send_live_message(
        SubscribeToTaskRequest(id=task_id)
    ) as grpc_session:
        grpc_reader = Reader(grpc_session)
        await grpc_reader.until(lambda e: True)
        await grpc_session.send(_send('grpc'))
        await grpc_reader.until(_update_for('grpc'))
        agent.gate.set()
        await _follow_up(client, _send('done', task_id))
        await reader.until(_state(TaskState.TASK_STATE_INPUT_REQUIRED))
        # A 1.1 stream stays open at INPUT_REQUIRED.
        assert await reader.still_open()
        await reader.close()

    assert response.task.id == task_id
    assert not grpc_reader.errors()
    assert reader.events[-1].status_update.status.state == (
        TaskState.TASK_STATE_INPUT_REQUIRED
    )
    assert agent.executions == ['hold read']
    assert agent.seen == ['hold read', 'http', 'grpc', 'done']


class _ClientRecorder(plugins.ClientPlugin):
    def __init__(self) -> None:
        self.stream_events: list[StreamResponse] = []

    async def after_client_request(
        self, response: plugins.ClientResponse
    ) -> None:
        if response.is_stream_event:
            self.stream_events.append(response.payload)


@pytest.mark.asyncio
@pytest.mark.parametrize('binding', HTTP_BINDINGS)
@pytest.mark.parametrize(
    ('context', 'sees_update'),
    [pytest.param(None, True, id='1.1'), pytest.param(_V1_0, False, id='1.0')],
)
async def test_http_plain_streams_carry_message_update_only_for_1_1(
    binding: str, context: ClientCallContext | None, sees_update: bool
) -> None:
    """A follow-up stream and a subscription get messageUpdate over HTTP
    only for 1.1, and the client and its plugins pass it through. The 1.0
    follow-up stream ends at INPUT_REQUIRED; the 1.1 one follows the queued
    turn to COMPLETED."""
    from a2a.helpers.proto_helpers import get_stream_response_text

    recorder = _ClientRecorder()
    previous = plugins.get_global()
    plugins.set_global(plugins.sequential(recorder))
    try:
        async for http in _serve_http(binding, live_input=False):
            client = http.client()
            agent = http.agent
            task_id = await _http_waiting_task(client)
            follow_up = Reader(
                client.send_message(_send('hold', task_id), context=context)
            )
            await asyncio.wait_for(agent.holding.wait(), TIMEOUT)
            subscription = Reader(
                client.subscribe(
                    SubscribeToTaskRequest(id=task_id), context=context
                )
            )
            await subscription.until(lambda e: True)
            # Queued behind 'hold' and saved during its turn.
            finish = asyncio.ensure_future(
                _collect(
                    http.client(streaming=False).send_message(
                        _send('finish', task_id)
                    )
                )
            )
            deadline = asyncio.get_running_loop().time() + TIMEOUT
            while 'finish' not in [
                _text(m)
                for m in (
                    await client.get_task(GetTaskRequest(id=task_id))
                ).history
            ]:
                assert asyncio.get_running_loop().time() < deadline
                await asyncio.sleep(0.01)
            agent.gate.set()
            followed = await follow_up.end()
            subscribed = await subscription.end()
            await asyncio.wait_for(finish, TIMEOUT)
    finally:
        plugins.set_global(previous)

    for events in (followed, subscribed):
        assert not any(e.HasField('error') for e in events)
        assert any(_update_for('finish')(e) for e in events) is sees_update
    assert followed[-1].status_update.status.state == (
        TaskState.TASK_STATE_COMPLETED
        if sees_update
        else TaskState.TASK_STATE_INPUT_REQUIRED
    )
    assert subscribed[-1].status_update.status.state == (
        TaskState.TASK_STATE_COMPLETED
    )
    updates = [
        e for e in recorder.stream_events if e.HasField('message_update')
    ]
    assert len(updates) == (2 if sees_update else 0)
    # The text helper knows no messageUpdate payload and returns ''.
    assert all(get_stream_response_text(e) == '' for e in updates)


@pytest.mark.asyncio
@pytest.mark.parametrize('binding', ['gRPC', *HTTP_BINDINGS])
@pytest.mark.parametrize(
    ('context', 'stays_open'),
    [pytest.param(None, True, id='1.1'), pytest.param(_V1_0, False, id='1.0')],
)
async def test_streaming_send_follows_the_task_past_input_required(
    binding: str, context: ClientCallContext | None, stays_open: bool
) -> None:
    """Over every transport, a 1.1 SendStreamingMessage stays open at
    INPUT_REQUIRED and ends when another request completes the task; a 1.0
    stream ends at INPUT_REQUIRED."""
    async for server in _serve(live_input=False):
        if binding == 'gRPC':
            client = server.client
            other = server.client
            followed = await _follow_task(client, other, context, stays_open)
        else:
            async with _http(server, binding) as http:
                followed = await _follow_task(
                    http.client(),
                    http.client(streaming=False),
                    context,
                    stays_open,
                )

    assert not any(e.HasField('error') for e in followed)
    if stays_open:
        assert [
            _text(e.message_update.message)
            for e in followed
            if e.HasField('message_update')
        ] == ['finish']
        assert followed[-1].status_update.status.state == (
            TaskState.TASK_STATE_COMPLETED
        )
    else:
        assert followed[-1].status_update.status.state == (
            TaskState.TASK_STATE_INPUT_REQUIRED
        )


async def _follow_task(
    client: Client,
    other: Client,
    context: ClientCallContext | None,
    stays_open: bool,
) -> list[StreamResponse]:
    reader = Reader(client.send_message(_send('start'), context=context))
    await reader.until(_state(TaskState.TASK_STATE_INPUT_REQUIRED))
    if not stays_open:
        return await reader.end()
    assert await reader.still_open()
    task_id = reader.events[0].task.id
    await _collect(other.send_message(_send('finish', task_id)))
    return await reader.end()


@pytest.mark.asyncio
@pytest.mark.parametrize('binding', ['gRPC', *HTTP_BINDINGS])
async def test_stop_on_interrupted_ends_client_streams(binding: str) -> None:
    """With `stop_on_interrupted`, a 1.1 client's streams end after the
    INPUT_REQUIRED event, on every transport, and the task stays usable."""
    async for server in _serve(live_input=False):
        if binding == 'gRPC':
            card = server.agent_handler.agent_card
            config = ClientConfig(
                grpc_channel_factory=grpc.aio.insecure_channel,
                supported_protocol_bindings=[TransportProtocol.GRPC],
                stop_on_interrupted=True,
            )
            client = ClientFactory(config=config).create(card)
            try:
                sent, subscribed = await _stop_at_input_required(
                    client, server.agent_handler
                )
            finally:
                await client.close()
        else:
            async with _http(server, binding) as http:
                card = AgentCard()
                card.CopyFrom(server.agent_handler.agent_card)
                del card.supported_interfaces[:]
                card.supported_interfaces.append(
                    AgentInterface(protocol_binding=binding, url=http.url)
                )
                async with httpx_lib.AsyncClient(timeout=TIMEOUT) as httpx:
                    config = ClientConfig(
                        httpx_client=httpx,
                        supported_protocol_bindings=[binding],
                        stop_on_interrupted=True,
                    )
                    client = ClientFactory(config=config).create(card)
                    sent, subscribed = await _stop_at_input_required(
                        client, server.agent_handler
                    )

    assert sent[-1].status_update.status.state == (
        TaskState.TASK_STATE_INPUT_REQUIRED
    )
    assert len(subscribed) == 1
    assert subscribed[0].task.status.state == (
        TaskState.TASK_STATE_INPUT_REQUIRED
    )


async def _wait_until_task_released(
    handler: DefaultRequestHandlerV2, task_id: str
) -> None:
    deadline = asyncio.get_running_loop().time() + TIMEOUT
    while True:
        if await handler._active_task_registry.get(task_id) is None:  # noqa: SLF001
            return
        if asyncio.get_running_loop().time() >= deadline:
            raise AssertionError(
                f'ActiveTask {task_id} still pinned after stream ended'
            )
        await asyncio.sleep(0.02)


async def _stop_at_input_required(
    client: Client,
    handler: DefaultRequestHandlerV2,
) -> tuple[list[StreamResponse], list[StreamResponse]]:
    sent = await asyncio.wait_for(
        _collect(client.send_message(_send('start'))), TIMEOUT
    )
    task_id = sent[0].task.id
    await _wait_until_task_released(handler, task_id)
    subscribed = await asyncio.wait_for(
        _collect(client.subscribe(SubscribeToTaskRequest(id=task_id))),
        TIMEOUT,
    )
    await _wait_until_task_released(handler, task_id)
    return sent, subscribed
