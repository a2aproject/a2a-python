"""SendLiveMessage over real gRPC, REST and JSON-RPC, against `DefaultRequestHandlerV2`."""

import asyncio
import contextlib
import functools
import os
import socket
import sys

from collections.abc import (
    AsyncGenerator,
    AsyncIterable,
    AsyncIterator,
    Callable,
)
from typing import Any

import grpc
import pytest
import pytest_asyncio

from a2a import plugins
from a2a.client import Client, ClientCallContext, ClientConfig
from a2a.client.client_factory import ClientFactory
from a2a.client.errors import A2AClientError
from a2a.client.transports.grpc import _map_grpc_error
from a2a.helpers.proto_helpers import (
    get_stream_response_text,
    new_task_from_user_message,
)
from a2a.plugins import ServerRequest, ServerResponse
from a2a.plugins.base import TaskObserverPlugin
from a2a.plugins.types import TaskEventInfo
from a2a.server.agent_execution import (
    AgentExecutor,
    RequestContext,
    SimpleRequestContextBuilder,
    _live_inbox,
    active_task as active_task_module,
)
from a2a.server.cluster.work_queue import WorkItem
from a2a.server.context import ServerCallContext
from a2a.server.events import EventQueue, TaskEvent
from a2a.server.events.event_queue_v2 import EventQueueSource
from a2a.server.owner_resolver import OwnerResolver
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
    AgentExtension,
    AgentInterface,
    Artifact,
    CancelTaskRequest,
    GetTaskRequest,
    ListTasksRequest,
    Message,
    Part,
    Role,
    SendMessageRequest,
    StreamError,
    StreamRequest,
    StreamResponse,
    SubscribeToTaskRequest,
    Task,
    TaskArtifactUpdateEvent,
    TaskMessageUpdateEvent,
    TaskPushNotificationConfig,
    TaskState,
    TaskStatus,
    TaskStatusUpdateEvent,
    a2a_pb2_grpc,
)
from a2a.types.a2a_pb2 import TaskView
from a2a.utils import TransportProtocol
from a2a.utils._httpx_compat import AsyncClient, httpx_lib
from a2a.utils.constants import VERSION_HEADER
from a2a.utils.errors import (
    ExtensionSupportRequiredError,
    InvalidAgentResponseError,
    InvalidParamsError,
    InvalidRequestError,
    PushNotificationNotSupportedError,
    TaskGenerationMismatchError,
    TaskNotFoundError,
    UnavailableError,
    UnsupportedOperationError,
    VersionNotSupportedError,
)
from google.protobuf.json_format import MessageToDict
from google.protobuf.struct_pb2 import Struct
from starlette.applications import Starlette


TIMEOUT = 10


def _text(message: Message) -> str:
    return message.parts[0].text


class LiveAgent(AgentExecutor):
    """Acts on the words of each message.

    `crash` raises. `reply` answers with a Message. `defer` pauses before
    `start_work()`. `finish` completes the task (`finish linger` waits for
    `gate` after `complete()`; `finish peek` also checks pending inputs).
    `hold` waits for `gate`. `read` reads input until `done`. `interrupt`
    waits in an interrupt scope. Any turn that does not finish asks for input.
    """

    def __init__(self) -> None:
        self.seen: list[str] = []
        self.executions: list[str] = []
        self.tenants: list[str] = []
        self.protocol_versions: list[str] = []
        self.input_metadata: list[dict[str, object]] = []
        self.input_tenants: list[str] = []
        self.gate = asyncio.Event()
        self.holding = asyncio.Event()

    async def execute(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        text = context.get_user_input()
        self.seen.append(text)
        self.executions.append(text)
        if context.call_context is not None:
            self.tenants.append(context.call_context.tenant)
            self.protocol_versions.append(context.call_context.protocol_version)
        if text == 'crash':
            raise RuntimeError('agent bug')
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
        words = text.split()
        if 'defer' in words:
            self.holding.set()
            await self.gate.wait()
        await updater.start_work()
        if 'hold' in words:
            self.holding.set()
            await self.gate.wait()
        if 'read' in words:
            self.holding.set()
            async for item in context.inputs:
                got = (
                    _text(item.message)
                    if item.message is not None
                    else ','.join(
                        u.artifact.artifact_id for u in item.artifact_updates
                    )
                )
                self.seen.append(got)
                self.input_metadata.append(item.metadata)
                self.input_tenants.append(item.call_context.tenant)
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
            if 'peek' in words or 'linger' in words:
                self.holding.set()
                await self.gate.wait()
            if 'peek' in words:
                self.seen.extend(
                    _text(i.message) for i in context.inputs.pending()
                )
                self.seen.append('peeked')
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


def _card(streaming: bool = True, user_artifacts: bool = False) -> AgentCard:
    return AgentCard(
        name='Live Agent',
        description='SendLiveMessage tests.',
        version='1.0.0',
        capabilities=AgentCapabilities(
            streaming=streaming, user_artifacts=user_artifacts
        ),
        default_input_modes=['text/plain'],
        default_output_modes=['text/plain'],
        supported_interfaces=[
            AgentInterface(
                protocol_binding=TransportProtocol.GRPC,
                protocol_version='1.1',
                url='localhost:0',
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
        url: str = '',
    ) -> None:
        self.agent = agent
        self.client = client
        self.store = store
        self.agent_handler = handler
        self.url = url


async def _serve(
    live_input: bool,
    streaming: bool = True,
    plugin_manager: plugins.PluginManager | None = None,
    owner_resolver: OwnerResolver | None = None,
    user_artifacts: bool = False,
) -> AsyncGenerator[Server, None]:
    agent = LiveAgent()
    store = (
        InMemoryTaskStore(owner_resolver=owner_resolver)
        if owner_resolver is not None
        else InMemoryTaskStore()
    )
    card = _card(streaming, user_artifacts)
    server = grpc.aio.server()
    port = server.add_insecure_port('[::]:0')
    url = f'localhost:{port}'
    card.supported_interfaces[0].url = url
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
        yield Server(agent, client, store, handler, url)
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


def _event_generations(events: list[StreamResponse]) -> list[int]:
    gens: list[int] = []
    for event in events:
        kind = event.WhichOneof('payload')
        if kind in {
            'task',
            'status_update',
            'artifact_update',
            'message_update',
        }:
            gens.append(getattr(event, kind).generation)
    return gens


# A 1.0 client: no TaskMessageUpdateEvent on its streams.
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
async def test_client_artifact_updates_on_a_live_stream() -> None:
    """Artifacts are saved on opening and on later uplinks; a bad one is declined."""

    def update(
        task_id: str, artifact_id: str, **kwargs: bool
    ) -> SendMessageRequest:
        return SendMessageRequest(
            artifact_updates=[
                TaskArtifactUpdateEvent(
                    task_id=task_id,
                    context_id=context_id,
                    artifact=Artifact(
                        artifact_id=artifact_id, parts=[Part(text='x')]
                    ),
                    **kwargs,
                )
            ]
        )

    async for server in _serve(live_input=True, user_artifacts=True):
        opening = _send('start')
        opening.artifact_updates.add().artifact.CopyFrom(
            Artifact(artifact_id='a0', parts=[Part(text='x')])
        )
        async with await server.client.send_live_message(opening) as session:
            reader = Reader(session)
            await reader.until(_state(TaskState.TASK_STATE_INPUT_REQUIRED))
            first = reader.events[0].task
            task_id, context_id = first.id, first.context_id
            # The opening snapshot already has the opening artifact.
            assert [a.artifact_id for a in first.artifacts] == ['a0']
            # An update without IDs applies to the bound task.
            no_ids = update('', 'a1')
            no_ids.artifact_updates[0].context_id = ''
            await session.send(no_ids)
            await reader.until(
                lambda e: (
                    e.HasField('artifact_update')
                    and e.artifact_update.artifact.artifact_id == 'a1'
                )
            )
            before = await server.client.get_task(GetTaskRequest(id=task_id))
            # A declined request changes nothing, even its valid message.
            rejected = update(task_id, 'nope', append=True)
            rejected.message.CopyFrom(_message('ignored', task_id))
            await session.send(rejected)
            await reader.until(lambda e: e.HasField('error'))
            after = await server.client.get_task(GetTaskRequest(id=task_id))
            assert after.generation == before.generation
            await session.send(_send('finish'))
            await reader.end()

        [error] = reader.errors()
        assert error.error.code == 'INVALID_ARGUMENT'
        assert error.error.reference_id == 'msg-ignored'
        task = await server.client.get_task(GetTaskRequest(id=task_id))
        assert [(a.artifact_id, a.role) for a in task.artifacts] == [
            ('a0', Role.ROLE_USER),
            ('a1', Role.ROLE_USER),
        ]
        assert 'ignored' not in await _history(server, task_id)

        # An artifacts-only opening on an existing task: the first snapshot
        # already has the artifact.
        waiting = await _waiting_task(server)
        task_id, context_id = waiting, ''
        async with await server.client.send_live_message(
            update(waiting, 'a2')
        ) as session:
            first = await Reader(session).until(lambda e: True)
            await session.close()
        assert first.task.id == waiting
        assert [a.artifact_id for a in first.task.artifacts] == ['a2']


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
async def test_live_errors_reach_only_sender_while_message_updates_reach_plain_subscribe(
    live: Server,
) -> None:
    """Live errors reach only the sender; message updates reach live and plain 1.1 SubscribeToTask streams."""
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
    # The client speaks A2A 1.1, so it gets message updates; live errors
    # stay on the live stream.
    assert not any(e.HasField('error') for e in plain_events)
    assert any(_update_for('finish')(e) for e in plain_events)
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


async def _queued_requests(
    queue: asyncio.Queue[StreamRequest | None],
) -> AsyncIterator[StreamRequest]:
    while (request := await queue.get()) is not None:
        yield request


async def _until(ready: Callable[[], bool], timeout: float = TIMEOUT) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not ready():
        assert asyncio.get_running_loop().time() < deadline
        await asyncio.sleep(0.01)


async def _wait_until_task_released(
    handler: DefaultRequestHandlerV2, task_id: str
) -> None:
    deadline = asyncio.get_running_loop().time() + TIMEOUT
    while True:
        if await handler._active_task_registry.get(task_id) is None:
            return
        if asyncio.get_running_loop().time() >= deadline:
            raise AssertionError(
                f'ActiveTask {task_id} still pinned after stream ended'
            )
        await asyncio.sleep(0.02)


def _direct_handler(
    agent: AgentExecutor | None = None,
    *,
    store: InMemoryTaskStore | None = None,
    live_input: bool = True,
    streaming: bool = True,
    plugin_manager: plugins.PluginManager | None = None,
) -> DefaultRequestHandlerV2:
    executor: AgentExecutor = agent or LiveAgent()
    if live_input:
        executor = _LiveInputExecutor(executor)
    return DefaultRequestHandlerV2(
        agent_executor=executor,
        task_store=store or InMemoryTaskStore(),
        agent_card=_card(streaming=streaming),
        plugins=plugin_manager,
    )


class _GatedSaveStore(InMemoryTaskStore):
    """Holds `save()` whenever `hold_when(task)` is true until `release` is set."""

    def __init__(self, hold_when: Callable[[Task], bool]) -> None:
        super().__init__()
        self._hold_when = hold_when
        self.saving = asyncio.Event()
        self.release = asyncio.Event()

    async def save(self, task: Task, context: ServerCallContext) -> None:
        if self._hold_when(task):
            self.saving.set()
            await self.release.wait()
        await super().save(task, context)


@pytest.mark.asyncio
async def test_unread_input_without_a_stream_attached_still_runs() -> None:
    """Nothing follows the task, so only the waiting input keeps it alive."""
    agent = LiveAgent()
    handler = _direct_handler(agent)
    context = ServerCallContext()
    try:
        request = _send('hold')
        request.configuration.return_immediately = True
        task = await handler.on_message_send(request, context)
        await asyncio.wait_for(agent.holding.wait(), TIMEOUT)

        stream = handler.on_send_live_message(
            _requests(StreamRequest(request=_send('next', task.id))), context
        )
        await asyncio.wait_for(anext(stream), TIMEOUT)
        await stream.aclose()

        agent.gate.set()
        await _wait_until_task_released(handler, task.id)
        assert agent.seen == ['hold', 'next']
    finally:
        agent.gate.set()
        await handler.aclose()


@pytest.mark.asyncio
async def test_agent_never_gets_input_that_was_not_saved() -> None:
    """Input arriving while the task is being completed is declined."""
    agent = LiveAgent()
    store = _GatedSaveStore(
        lambda t: t.status.state == TaskState.TASK_STATE_COMPLETED
    )
    handler = _direct_handler(agent, store=store)
    context = ServerCallContext()
    uplink: asyncio.Queue[StreamRequest | None] = asyncio.Queue()
    events: list[object] = []
    try:
        task = await handler.on_message_send(_send('start'), context)
        uplink.put_nowait(
            StreamRequest(subscribe=SubscribeToTaskRequest(id=task.id))
        )
        opened = asyncio.Event()

        async def consume() -> None:
            async for event in handler.on_send_live_message(
                _queued_requests(uplink), context
            ):
                events.append(event)
                opened.set()

        stream_task = asyncio.create_task(consume())
        await asyncio.wait_for(opened.wait(), TIMEOUT)
        uplink.put_nowait(StreamRequest(request=_send('finish peek')))
        await asyncio.wait_for(agent.holding.wait(), TIMEOUT)
        await asyncio.wait_for(store.saving.wait(), TIMEOUT)

        active = await handler._active_task_registry.get(task.id)
        assert active is not None
        uplink.put_nowait(StreamRequest(request=_send('late')))
        await _until(lambda: active._live.has_unread)

        agent.gate.set()
        await _until(lambda: 'peeked' in agent.seen)
        store.release.set()
        uplink.put_nowait(None)
        await asyncio.wait_for(stream_task, TIMEOUT)

        errors = [e for e in events if isinstance(e, StreamError)]
        assert [e.code for e in errors] == ['FAILED_PRECONDITION']
        assert agent.seen == ['start', 'finish peek', 'peeked']
        stored = await store.get(task.id, context)
        assert stored is not None
        assert 'late' not in [_text(m) for m in stored.history]
    finally:
        agent.gate.set()
        store.release.set()
        uplink.put_nowait(None)
        await handler.aclose()


class _FailingSaveStore(InMemoryTaskStore):
    async def save(self, task: Task, context: ServerCallContext) -> None:
        last = task.history[-1] if task.history else None
        if (
            last is not None
            and _text(last) == 'boom'
            and task.status.state != TaskState.TASK_STATE_FAILED
        ):
            raise RuntimeError('db write failed')
        await super().save(task, context)


@pytest.mark.asyncio
async def test_input_whose_save_fails_runs_no_turn() -> None:
    agent = LiveAgent()
    handler = _direct_handler(agent, store=_FailingSaveStore())
    context = ServerCallContext()
    try:
        task = await handler.on_message_send(_send('sleep'), context)
        admission = await handler._work_queue.submit(
            WorkItem(
                task_id=task.id,
                request=_send('boom', task.id),
                call_context=context,
                live=True,
            )
        )
        outcome = await asyncio.wait_for(admission.outcome, TIMEOUT)
        await _wait_until_task_released(handler, task.id)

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
async def test_unknown_first_payload_emits_stream_error_and_stays_open() -> (
    None
):
    """Spec §3.2.3: unrecognized first StreamRequest emits StreamError without closing stream."""
    handler = _direct_handler()
    try:
        events = [
            e
            async for e in handler.on_send_live_message(
                _requests(
                    StreamRequest(), StreamRequest(request=_send('reply'))
                ),
                ServerCallContext(),
            )
        ]
    finally:
        await handler.aclose()

    assert [type(e).__name__ for e in events] == ['StreamError', 'Message']
    assert events[0].task_id == ''
    assert events[0].code == 'INVALID_ARGUMENT'


@pytest.mark.asyncio
async def test_agent_failure_ends_the_stream_with_failed() -> None:
    handler = _direct_handler()
    context = ServerCallContext()
    try:
        task = await handler.on_message_send(_send('start'), context)
        uplink: asyncio.Queue[StreamRequest | None] = asyncio.Queue()
        uplink.put_nowait(
            StreamRequest(subscribe=SubscribeToTaskRequest(id=task.id))
        )
        events = []
        async for event in handler.on_send_live_message(
            _queued_requests(uplink), context
        ):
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

    async def cancel(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        pass


@pytest.mark.asyncio
async def test_agent_with_no_reply_ends_the_call_with_an_error() -> None:
    handler = _direct_handler(_SilentAgent(), live_input=False)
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

    async def cancel(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        pass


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
    store = _GatedSaveStore(
        lambda t: (
            t.status.state == TaskState.TASK_STATE_WORKING and not t.artifacts
        )
    )
    handler = _direct_handler(agent, store=store)
    context = ServerCallContext()

    def live(text: str, task_id: str) -> WorkItem:
        return WorkItem(
            task_id=task_id,
            request=_send(text, task_id),
            call_context=context,
            live=True,
        )

    try:
        task = await handler.on_message_send(_send('start'), context)
        work = _send('work', task.id)
        work.configuration.return_immediately = True
        # Returns only once WORKING is saved, so it runs alongside.
        work_sent = asyncio.ensure_future(
            handler.on_message_send(work, context)
        )
        await asyncio.wait_for(store.saving.wait(), TIMEOUT)
        active = await handler._active_task_registry.get(task.id)
        assert active is not None
        agent_queue = active._event_queue_agent._incoming_queue
        queue = handler._work_queue
        first = asyncio.ensure_future(queue.submit(live('x0', task.id)))
        await _until(first.done)
        flood.set()
        await _until(agent_queue.full)
        second = asyncio.ensure_future(queue.submit(live('x1', task.id)))
        # x1 is admitted and waits for room in the full agent queue.
        await _until(lambda: len(active._live._unread) == 2)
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


@pytest.mark.asyncio
async def test_input_queued_when_the_claim_is_lost_is_declined() -> None:
    """The new owner never sees it, so the sender must send it again."""
    agent = LiveAgent()
    store = _GatedSaveStore(
        lambda t: (
            t.status.state == TaskState.TASK_STATE_WORKING
            and len(t.history) == 2
        )
    )
    handler = _direct_handler(agent, store=store)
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
        active = await handler._active_task_registry.get(task.id)
        assert active is not None
        admission = await handler._work_queue.submit(
            WorkItem(
                task_id=task.id,
                request=_send('x', task.id),
                call_context=context,
                live=True,
            )
        )
        active._on_claim_lost()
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
    agent = LiveAgent()
    handler = _direct_handler(agent, store=_FailingSaveStore())
    context = ServerCallContext()
    try:
        uplink: asyncio.Queue[StreamRequest | None] = asyncio.Queue()
        uplink.put_nowait(StreamRequest(request=_send('read')))
        events = []

        async def consume() -> None:
            async for event in handler.on_send_live_message(
                _queued_requests(uplink), context
            ):
                events.append(event)
                if len(events) == 1:
                    await asyncio.wait_for(agent.holding.wait(), TIMEOUT)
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
    agent = LiveAgent()
    handler = _direct_handler(agent)
    context = ServerCallContext()
    try:
        t = await handler.on_message_send(_send('m1'), context)
        assert isinstance(t, Task)
        turn2 = asyncio.create_task(
            handler.on_message_send(_send('m2 defer finish', t.id), context)
        )
        await asyncio.wait_for(agent.holding.wait(), TIMEOUT)
        admission = await handler._submit_work(
            WorkItem(
                task_id=t.id,
                request=_send('m3', t.id),
                call_context=context,
                live=True,
            )
        )
        assert admission.turn_start is not None
        await asyncio.wait_for(admission.turn_start, TIMEOUT)
        agent.gate.set()
        final = await asyncio.wait_for(turn2, TIMEOUT)
        assert isinstance(final, Task)
        assert final.status.state == TaskState.TASK_STATE_COMPLETED
        assert [
            _text(m) for m in final.history if m.role == Role.ROLE_USER
        ] == [
            'm1',
            'm2 defer finish',
            'm3',
        ]
    finally:
        agent.gate.set()
        await handler.aclose()


@pytest.mark.asyncio
async def test_live_input_false_declines_back_to_back_inputs(
    queued: Server,
) -> None:
    """With live_input=False, two back-to-back live inputs decline the second with UNAVAILABLE."""
    task_id = await _waiting_task(queued)
    async with await queued.client.send_live_message(
        SubscribeToTaskRequest(id=task_id)
    ) as session:
        reader = Reader(session)
        await reader.until(lambda e: True)
        await session.send(_send('hold', message_id='msg-1'))
        await session.send(_send('second', message_id='msg-2'))
        error = (await reader.until(_error)).error
        queued.agent.gate.set()
        await reader.until(_state(TaskState.TASK_STATE_INPUT_REQUIRED))

    assert error.code == 'UNAVAILABLE'
    assert error.reference_id == 'msg-2'
    assert 'second' not in await _history(queued, task_id)


@pytest.mark.asyncio
async def test_spec_push_notification_config_rejected_when_unsupported() -> (
    None
):
    """Spec §3.1.12 / §3.3.4: taskPushNotificationConfig returns PushNotificationNotSupportedError."""
    handler = _direct_handler()
    req = _send('start')
    req.configuration.task_push_notification_config.CopyFrom(
        TaskPushNotificationConfig(url='https://example.com/hook')
    )
    try:
        with pytest.raises(PushNotificationNotSupportedError):
            async for _ in handler.on_send_live_message(
                _requests(StreamRequest(request=req)), ServerCallContext()
            ):
                pass
    finally:
        await handler.aclose()


@pytest.mark.asyncio
async def test_spec_if_generation_match_ignored_on_new_task_and_enforced_on_live(
    live: Server,
) -> None:
    """Spec §§3.1.12, 3.2.2: ifGenerationMatch ignored on new task, enforced with ABORTED StreamError on live follow-up."""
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
    gens = _event_generations(reader.events)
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
    agent = LiveAgent()
    handler = _direct_handler(agent)
    uplink: asyncio.Queue[StreamRequest | None] = asyncio.Queue()
    uplink.put_nowait(
        StreamRequest(tenant='acme', request=_send('read finish'))
    )
    sent = False
    try:
        async for event in handler.on_send_live_message(
            _queued_requests(uplink), ServerCallContext()
        ):
            if (
                not sent
                and isinstance(event, TaskStatusUpdateEvent)
                and event.status.state == TaskState.TASK_STATE_WORKING
            ):
                sent = True
                follow = _send('done')
                meta = Struct()
                meta.update({'source': 'voice', 'priority': 2})
                follow.metadata.CopyFrom(meta)
                # Leave tenant empty: must inherit bound tenant 'acme'.
                uplink.put_nowait(StreamRequest(request=follow))
        uplink.put_nowait(None)
    finally:
        await handler.aclose()

    assert agent.input_metadata == [{'source': 'voice', 'priority': 2.0}]
    assert agent.input_tenants == ['acme']


@pytest.mark.asyncio
async def test_local_live_stream_ends_immediately_on_terminal_event() -> None:
    """A live stream ends as soon as a terminal event is yielded, even if execute() lingers."""
    agent = LiveAgent()
    handler = _direct_handler(agent)
    uplink: asyncio.Queue[StreamRequest | None] = asyncio.Queue()
    uplink.put_nowait(StreamRequest(request=_send('finish linger')))
    try:
        events: list[object] = []

        async def drain() -> None:
            async for event in handler.on_send_live_message(
                _queued_requests(uplink), ServerCallContext()
            ):
                events.append(event)

        await asyncio.wait_for(drain(), timeout=2.0)
        assert isinstance(events[-1], TaskStatusUpdateEvent)
        assert events[-1].status.state == TaskState.TASK_STATE_COMPLETED
    finally:
        agent.gate.set()
        uplink.put_nowait(None)
        await handler.aclose()


@pytest.mark.asyncio
async def test_unread_live_inputs_capped_with_resource_exhausted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Flooding unread live inputs past the cap declines excess with RESOURCE_EXHAUSTED."""
    monkeypatch.setattr(_live_inbox, '_MAX_UNREAD_INPUTS', 1)
    agent = LiveAgent()
    handler = _direct_handler(agent)
    uplink: asyncio.Queue[StreamRequest | None] = asyncio.Queue()
    uplink.put_nowait(StreamRequest(request=_send('hold finish')))
    errors: list[StreamError] = []
    try:
        async for event in handler.on_send_live_message(
            _queued_requests(uplink), ServerCallContext()
        ):
            if (
                isinstance(event, TaskStatusUpdateEvent)
                and event.status.state == TaskState.TASK_STATE_WORKING
            ):
                for i in range(3):
                    uplink.put_nowait(
                        StreamRequest(
                            request=_send(f'flood-{i}', message_id=f'f-{i}')
                        )
                    )
            elif isinstance(event, StreamError):
                errors.append(event)
                agent.gate.set()
                uplink.put_nowait(None)
    finally:
        agent.gate.set()
        uplink.put_nowait(None)
        await handler.aclose()

    assert any(e.code == 'RESOURCE_EXHAUSTED' for e in errors)


@pytest.mark.asyncio
async def test_opening_tenant_preserves_context_tenant_and_rejects_mismatch() -> (
    None
):
    """Pre-populated call_context.tenant is preserved on empty frame tenant and rejected on mismatch."""
    agent = LiveAgent()
    handler = _direct_handler(agent)
    try:
        ctx_preserve = ServerCallContext(tenant='pre-bound')
        events = [
            e
            async for e in handler.on_send_live_message(
                _requests(StreamRequest(request=_send('finish'))), ctx_preserve
            )
        ]
        assert events
        assert agent.tenants == ['pre-bound']
        assert ctx_preserve.tenant == 'pre-bound'

        with pytest.raises(InvalidParamsError):
            async for _ in handler.on_send_live_message(
                _requests(
                    StreamRequest(tenant='other', request=_send('finish'))
                ),
                ServerCallContext(tenant='pre-bound'),
            ):
                pass
    finally:
        await handler.aclose()


@pytest.mark.asyncio
async def test_declined_aborted_live_input_releases_idle_active_task() -> None:
    """A declined ABORTED live input on an idle task releases ActiveTask cleanly."""
    handler = _direct_handler()
    ctx = ServerCallContext()
    try:
        task = await handler.on_message_send(_send('start'), ctx)
        assert isinstance(task, Task)
        stale = _send('stale', task.id, message_id='m-stale')
        stale.configuration.if_generation_match = task.generation + 99
        admission = await handler._submit_work(
            WorkItem(
                task_id=task.id, request=stale, call_context=ctx, live=True
            )
        )
        assert admission.outcome is not None
        outcome = await asyncio.wait_for(admission.outcome, TIMEOUT)
        assert outcome.stream_error is not None
        assert outcome.stream_error.code == 'ABORTED'
        await _wait_until_task_released(handler, task.id)
    finally:
        await handler.aclose()


@pytest.mark.asyncio
async def test_live_input_save_attributes_sender_call_context() -> None:
    """TaskEventInfo.context for a live input carries the sender's ServerCallContext."""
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

    handler = _direct_handler(
        plugin_manager=plugins.sequential(RecordingTaskPlugin())
    )
    try:
        task = await handler.on_message_send(
            _send('start'), ServerCallContext(state={'caller': 'turn1'})
        )
        assert isinstance(task, Task)
        admission = await handler._submit_work(
            WorkItem(
                task_id=task.id,
                request=_send('finish', task.id, message_id='m-live'),
                call_context=ServerCallContext(state={'caller': 'live-sender'}),
                live=True,
            )
        )
        assert admission.outcome is not None
        await asyncio.wait_for(admission.outcome, TIMEOUT)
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

    updates = [
        e.message_update.message.message_id
        for e in reader.events
        if e.HasField('message_update')
    ]
    gens = _event_generations(reader.events)
    assert updates.count('dup-id') == 1
    assert updates.count('done-id') == 1
    # Every emitted event advances generation by +1 with no gap from the duplicate message_id.
    assert gens == list(range(gens[0], gens[0] + len(gens)))
    assert live.agent.seen == ['read', 'once', 'done']


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('streaming', 'validate', 'requested', 'expected_error'),
    [
        (False, True, set(), UnsupportedOperationError),
        (True, False, set(), None),
        (True, True, set(), ExtensionSupportRequiredError),
        (True, True, {'https://example.com/ext/required'}, None),
    ],
)
async def test_live_message_enforces_required_extensions_after_streaming_check(
    streaming: bool,
    validate: bool,
    requested: set[str],
    expected_error: type[Exception] | None,
) -> None:
    """SendLiveMessage checks required extensions after streaming capability when enabled."""
    card = _card(streaming=streaming)
    card.capabilities.extensions.append(
        AgentExtension(uri='https://example.com/ext/required', required=True)
    )
    handler = DefaultRequestHandlerV2(
        agent_executor=_LiveInputExecutor(LiveAgent()),
        task_store=InMemoryTaskStore(),
        agent_card=card,
        validate_required_extensions=validate,
    )
    context = ServerCallContext(requested_extensions=requested)
    try:
        if expected_error is not None:
            with pytest.raises(expected_error):
                await _collect_live(handler, _requests(), context)
        else:
            assert await _collect_live(handler, _requests(), context) == []
    finally:
        await handler.aclose()


@pytest.mark.asyncio
async def test_grpc_send_live_message_validates_version_metadata(
    live: Server,
) -> None:
    """GrpcHandler.SendLiveMessage validates A2A-Version metadata and sets protocol_version."""
    with pytest.raises(VersionNotSupportedError):
        async with await live.client.send_live_message(
            _send('finish'),
            context=ClientCallContext(
                service_parameters={'A2A-Version': '2.0'}
            ),
        ) as session:
            async for _ in session:
                pass
    assert live.agent.protocol_versions == []

    async with grpc.aio.insecure_channel(live.url) as channel:
        stub = a2a_pb2_grpc.A2AServiceStub(channel)
        call = stub.SendLiveMessage(
            metadata=[('a2a-version', '1.1'), ('a2a-version', '1.0')]
        )
        # The server rejects the call from its metadata alone, so the error
        # can reach the client at the write as well as at the read.
        with pytest.raises(grpc.aio.AioRpcError) as exc_info:
            await call.write(StreamRequest(request=_send('dup-ver')))
            await call.done_writing()
            await call.read()
        with pytest.raises(InvalidRequestError):
            _map_grpc_error(exc_info.value)
    assert live.agent.protocol_versions == []

    async with await live.client.send_live_message(
        _send('finish'),
        context=ClientCallContext(service_parameters={'A2A-Version': '1.1'}),
    ) as session:
        events = [e async for e in session]
    assert events
    assert live.agent.protocol_versions == ['1.1']


@pytest.mark.asyncio
async def test_minimal_custom_request_handler_subclass_still_works() -> None:
    """A custom RequestHandler subclass without on_send_live_message still instantiates and runs."""

    async def _stub(self: RequestHandler, *args: object) -> object:
        del self, args
        raise UnsupportedOperationError

    async def _on_get_task(
        self: RequestHandler,
        params: GetTaskRequest,
        context: ServerCallContext,
    ) -> Task | None:
        del self, context
        return Task(
            id=params.id,
            context_id='ctx',
            status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
        )

    methods: dict[str, object] = {
        name: _stub for name in RequestHandler.__abstractmethods__
    }
    methods['on_get_task'] = _on_get_task
    minimal_cls = type('MinimalHandler', (RequestHandler,), methods)

    handler: RequestHandler = minimal_cls()
    got = await handler.on_get_task(
        GetTaskRequest(id='t-min'), ServerCallContext()
    )
    assert got is not None
    assert got.id == 't-min'

    with pytest.raises(UnsupportedOperationError):
        async for _ in handler.on_send_live_message(
            _requests(), ServerCallContext()
        ):
            pass


@pytest.mark.asyncio
async def test_send_streaming_message_never_delivers_live_error(
    live: Server,
) -> None:
    """SendStreamingMessage on the running replica never delivers live error payloads."""
    plain = Reader(live.client.send_message(_send('read')))
    task_id = (await plain.until(lambda e: True)).task.id
    await plain.until(_state(TaskState.TASK_STATE_WORKING))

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
        await plain.until(_state(TaskState.TASK_STATE_INPUT_REQUIRED))
        await session.send(_send('finish'))
        await reader.until(_state(TaskState.TASK_STATE_COMPLETED))

    streaming_events = await plain.end()
    assert streaming_events
    assert not any(e.HasField('error') for e in streaming_events)
    assert [
        _text(e.message_update.message)
        for e in streaming_events
        if e.HasField('message_update')
    ] == ['note', 'done', 'finish']
    assert (
        streaming_events[-1].status_update.status.state
        == TaskState.TASK_STATE_COMPLETED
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
    context = ServerCallContext()
    requests: asyncio.Queue[StreamRequest | None] = asyncio.Queue()
    requests.put_nowait(StreamRequest(request=_send('start')))
    events: list[object] = []

    async def run() -> None:
        async for event in handler.on_send_live_message(
            _queued_requests(requests), context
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
        assert handler._prepared_contexts == {}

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
        assert handler._prepared_contexts == {}
    finally:
        await handler.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_live_opening_declined_by_a_task_ending_in_flight_fails_the_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An opening message the task ended before taking fails the call."""
    agent = LiveAgent()
    handler = _direct_handler(agent)
    context = ServerCallContext()
    late: asyncio.Task[list[object]] | None = None
    try:
        request = _send('hold finish')
        request.configuration.return_immediately = True
        task = await handler.on_message_send(request, context)
        assert isinstance(task, Task)
        await asyncio.wait_for(agent.holding.wait(), TIMEOUT)
        active = await handler._active_task_registry.get(task.id)
        assert active is not None
        admit_input = active.admit_input
        admitting = asyncio.Event()
        admit_gate = asyncio.Event()

        async def gated_admit_input(
            queued: _live_inbox.QueuedInput,
        ) -> TaskMessageUpdateEvent:
            if queued.input.message.message_id == 'm-late':
                admitting.set()
                await admit_gate.wait()
            return await admit_input(queued)

        monkeypatch.setattr(active, 'admit_input', gated_admit_input)
        late = asyncio.create_task(
            _collect_live(
                handler,
                _requests(
                    StreamRequest(request=_send('late', task.id, 'm-late'))
                ),
                context,
            )
        )
        await asyncio.wait_for(admitting.wait(), TIMEOUT)
        # The task completes after the late opening passed validation.
        agent.gate.set()
        await asyncio.wait_for(active._is_finished.wait(), TIMEOUT)
        admit_gate.set()

        with pytest.raises(UnsupportedOperationError):
            await asyncio.wait_for(late, TIMEOUT)
        assert agent.seen == ['hold finish']
        stored = await handler.on_get_task(GetTaskRequest(id=task.id), context)
        assert stored is not None
        assert [m.message_id for m in stored.history] == ['msg-hold finish']
    finally:
        agent.gate.set()
        if late is not None and not late.done():
            late.cancel()
        if late is not None:
            await asyncio.gather(late, return_exceptions=True)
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
        self,
        streaming: bool = True,
        http: AsyncClient | None = None,
        *,
        stop_on_interrupted: bool = False,
    ) -> Client:
        """A real client on this binding, closed with the server."""
        card = AgentCard()
        card.CopyFrom(self.server.agent_handler.agent_card)
        del card.supported_interfaces[:]
        card.supported_interfaces.append(
            AgentInterface(
                protocol_binding=self.binding,
                protocol_version='1.1',
                url=self.url,
            )
        )
        http = http or httpx_lib.AsyncClient(timeout=TIMEOUT)
        client = ClientFactory(
            config=ClientConfig(
                httpx_client=http,
                streaming=streaming,
                supported_protocol_bindings=[self.binding],
                stop_on_interrupted=stop_on_interrupted,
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
    owner_resolver: OwnerResolver | None = None,
    user_artifacts: bool = False,
) -> AsyncGenerator[HttpServer, None]:
    async for server in _serve(
        live_input=live_input,
        plugin_manager=plugin_manager,
        owner_resolver=owner_resolver,
        user_artifacts=user_artifacts,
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


async def _send_immediate(
    client: Client, request: SendMessageRequest
) -> StreamResponse:
    """Sends `request` with `returnImmediately=True`; returns its only response."""
    copy = SendMessageRequest()
    copy.CopyFrom(request)
    copy.configuration.return_immediately = True
    responses = await asyncio.wait_for(
        _collect(client.send_message(copy)), TIMEOUT
    )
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


ALL_BINDINGS = [
    pytest.param(TransportProtocol.GRPC, id='gRPC'),
    pytest.param(TransportProtocol.HTTP_JSON, id='REST'),
    pytest.param(TransportProtocol.JSONRPC, id='JSON-RPC'),
]


class BoundServer:
    """One real server (gRPC, REST, or JSON-RPC) with a client factory."""

    def __init__(
        self,
        server: Server,
        binding: str,
        make_client: Callable[..., Client],
    ) -> None:
        self.server = server
        self.agent = server.agent
        self.binding = binding
        self._make_client = make_client

    def client(
        self,
        streaming: bool = True,
        *,
        stop_on_interrupted: bool = False,
    ) -> Client:
        return self._make_client(
            streaming=streaming,
            stop_on_interrupted=stop_on_interrupted,
        )


@contextlib.asynccontextmanager
async def _bound_server(
    binding: str,
    *,
    live_input: bool = True,
    user_artifacts: bool = False,
) -> AsyncIterator[BoundServer]:
    if binding == TransportProtocol.GRPC:
        async for server in _serve(
            live_input=live_input, user_artifacts=user_artifacts
        ):
            clients: list[Client] = []
            card = server.agent_handler.agent_card

            def make_grpc(
                streaming: bool = True,
                *,
                stop_on_interrupted: bool = False,
            ) -> Client:
                c = ClientFactory(
                    config=ClientConfig(
                        grpc_channel_factory=grpc.aio.insecure_channel,
                        streaming=streaming,
                        supported_protocol_bindings=[TransportProtocol.GRPC],
                        stop_on_interrupted=stop_on_interrupted,
                    )
                ).create(card)
                clients.append(c)
                return c

            try:
                yield BoundServer(server, binding, make_grpc)
            finally:
                for c in clients:
                    await c.close()
    else:
        async for http in _serve_http(
            binding, live_input=live_input, user_artifacts=user_artifacts
        ):
            yield BoundServer(http.server, binding, http.client)


@pytest_asyncio.fixture(params=ALL_BINDINGS)
async def any_live(
    request: pytest.FixtureRequest,
) -> AsyncGenerator[BoundServer, None]:
    async with _bound_server(
        request.param, live_input=True, user_artifacts=True
    ) as bound:
        yield bound


@pytest_asyncio.fixture(params=ALL_BINDINGS)
async def any_queued(
    request: pytest.FixtureRequest,
) -> AsyncGenerator[BoundServer, None]:
    async with _bound_server(request.param, live_input=False) as bound:
        yield bound


@pytest.mark.asyncio
@pytest.mark.parametrize('binding', HTTP_BINDINGS)
async def test_http_live_session_sends_input_to_the_running_agent(
    binding: str,
) -> None:
    recorder = ServerRecorder()
    async for http in _serve_http(
        binding, live_input=True, plugin_manager=plugins.sequential(recorder)
    ):
        client = http.client()
        async with await client.send_live_message(
            _send('read finish')
        ) as session:
            reader = Reader(session)
            await reader.until(_state(TaskState.TASK_STATE_WORKING))
            for text in ('a', 'b', 'done'):
                await session.send(_send(text))
            events = await reader.end()
        agent = http.agent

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
    assert agent.executions == ['read finish']
    assert agent.seen == ['read finish', 'a', 'b', 'done']

    task_id = events[0].task.id
    before = [
        (method, payload)
        for method, payload in recorder.calls
        if method != 'after'
    ]
    assert [method for method, _ in before] == [
        'send_live_message',
        'send_message',
        'send_message',
        'send_message',
    ]
    assert isinstance(before[0][1], StreamRequest)
    assert before[0][1].request.message.message_id == 'msg-read finish'
    send_payloads = [
        payload
        for _, payload in before[1:]
        if isinstance(payload, SendMessageRequest)
    ]
    assert [
        (
            payload.message.task_id,
            payload.message.message_id,
            payload.configuration.return_immediately,
        )
        for payload in send_payloads
    ] == [
        (task_id, 'msg-a', True),
        (task_id, 'msg-b', True),
        (task_id, 'msg-done', True),
    ]


@pytest.mark.asyncio
async def test_subscribe_opens_with_a_snapshot_and_takes_input(
    any_live: BoundServer,
) -> None:
    client = any_live.client()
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
    assert any_live.agent.executions == ['start', 'finish']


@pytest.mark.asyncio
async def test_http_send_on_non_live_agent_queues_next_turn_and_stream_goes_on() -> (
    None
):
    """Over HTTP, send() uses SendMessage and queues behind a non-live turn."""
    async for http in _serve_http(
        TransportProtocol.HTTP_JSON, live_input=False
    ):
        agent = http.agent
        client = http.client()
        async with await client.send_live_message(_send('hold')) as session:
            reader = Reader(session)
            await reader.until(lambda e: True)
            await asyncio.wait_for(agent.holding.wait(), TIMEOUT)
            await session.send(_send('queued'))
            assert agent.executions == ['hold']
            agent.gate.set()
            await reader.until(
                lambda _e: (
                    sum(
                        _state(TaskState.TASK_STATE_INPUT_REQUIRED)(ev)
                        for ev in reader.events
                    )
                    >= 2
                )
            )
            await session.send(_send('finish'))
            events = await reader.end()

    assert not reader.errors()
    assert events[-1].status_update.status.state == (
        TaskState.TASK_STATE_COMPLETED
    )
    assert agent.executions == ['hold', 'queued', 'finish']


@pytest.mark.asyncio
async def test_http_declined_send_raises_and_the_stream_goes_on(
    http_live: HttpServer,
) -> None:
    """A declined later send() raises the mapped error without closing the stream."""
    agent = http_live.agent
    client = http_live.client()
    async with await client.send_live_message(_send('read finish')) as session:
        reader = Reader(session)
        working = await reader.until(_state(TaskState.TASK_STATE_WORKING))
        current_gen = working.status_update.generation
        stale = _send('stale', message_id='msg-stale-send')
        stale.configuration.if_generation_match = current_gen + 99
        with pytest.raises(TaskGenerationMismatchError) as exc_info:
            await session.send(stale)
        assert exc_info.value.data is not None
        assert exc_info.value.data['expectedGeneration'] == str(
            current_gen + 99
        )
        await session.send(_send('done'))
        events = await reader.end()

    assert not reader.errors()
    assert events[-1].status_update.status.state == (
        TaskState.TASK_STATE_COMPLETED
    )
    assert agent.executions == ['read finish']
    assert agent.seen == ['read finish', 'done']


@pytest.mark.asyncio
@pytest.mark.parametrize('start_mode', ['immediate', 'streaming'])
async def test_live_input_reaches_a_task_started_by_streaming_send(
    start_mode: str,
) -> None:
    async for http in _serve_http(TransportProtocol.HTTP_JSON, live_input=True):
        agent = http.agent
        client = http.client()
        sender = http.client(streaming=False)
        stream_reader: Reader | None = None
        if start_mode == 'immediate':
            task_id = (
                await _send_immediate(sender, _send('hold read'))
            ).task.id
        else:
            stream_reader = Reader(client.send_message(_send('hold read')))
            task_id = (await stream_reader.until(lambda e: True)).task.id
        try:
            await asyncio.wait_for(agent.holding.wait(), TIMEOUT)

            async with (
                await client.send_live_message(
                    _send('live', task_id)
                ) as http_session,
                await http.server.client.send_live_message(
                    SubscribeToTaskRequest(id=task_id)
                ) as grpc_session,
            ):
                http_reader = Reader(http_session)
                grpc_reader = Reader(grpc_session)
                live = await http_reader.until(lambda e: True)
                await grpc_reader.until(lambda e: True)
                joined = await _send_immediate(sender, _send('plain', task_id))
                await grpc_session.send(_send('grpc'))
                await grpc_reader.until(_update_for('grpc'))
                agent.gate.set()
                await http_session.send(_send('done'))
                await http_reader.until(
                    _state(TaskState.TASK_STATE_INPUT_REQUIRED)
                )
                if stream_reader is not None:
                    await stream_reader.until(
                        _state(TaskState.TASK_STATE_INPUT_REQUIRED)
                    )
        finally:
            if stream_reader is not None:
                await stream_reader.close()

    assert live.task.id == task_id
    assert joined.task.id == task_id
    assert 'plain' in [_text(m) for m in joined.task.history]
    assert not http_reader.errors()
    assert not grpc_reader.errors()
    if stream_reader is not None:
        assert stream_reader.events[-1].status_update.status.state == (
            TaskState.TASK_STATE_INPUT_REQUIRED
        )
    assert agent.executions == ['hold read']
    assert agent.seen == ['hold read', 'live', 'plain', 'grpc', 'done']


@pytest.mark.asyncio
@pytest.mark.parametrize('binding', HTTP_BINDINGS)
async def test_http_live_session_carries_opening_tenant_to_followup(
    binding: str,
) -> None:
    async for http in _serve_http(
        binding, live_input=True, owner_resolver=lambda ctx: ctx.tenant
    ):
        client = http.client()
        opening = SendMessageRequest(
            tenant='acme', message=_message('read finish')
        )
        async with await client.send_live_message(opening) as session:
            reader = Reader(session)
            first = await reader.until(lambda e: True)
            assert first.HasField('task')
            await reader.until(_state(TaskState.TASK_STATE_WORKING))
            await session.send(_send('done'))
            events = await reader.end()
        agent = http.agent

    assert events[-1].status_update.status.state == (
        TaskState.TASK_STATE_COMPLETED
    )
    assert not reader.errors()
    assert agent.seen == ['read finish', 'done']


@pytest.mark.asyncio
async def test_opening_existing_waiting_task_streams_snapshot_to_completion(
    any_live: BoundServer,
) -> None:
    """Opening SendLiveMessage on a waiting task streams snapshot through completion on all bindings."""
    client = any_live.client()
    task_id = await _http_waiting_task(client)

    async with await client.send_live_message(
        _send('next', task_id)
    ) as session:
        reader = Reader(session)
        first = await reader.until(lambda e: True)
        assert first.HasField('task')
        assert first.task.id == task_id
        assert [
            _text(m) for m in first.task.history if m.role == Role.ROLE_USER
        ] == [
            'start',
            'next',
        ]
        # The task keeps waiting for input, so the stream stays open for more input.
        await reader.until(
            lambda e: (
                e.HasField('status_update')
                and e.status_update.status.state
                == TaskState.TASK_STATE_INPUT_REQUIRED
            )
        )
        assert not any(e.HasField('message_update') for e in reader.events)
        await session.send(_send('finish'))
        events = await reader.end()

    assert events[-1].HasField('status_update')
    assert events[-1].status_update.status.state == (
        TaskState.TASK_STATE_COMPLETED
    )
    assert not any(e.HasField('error') for e in events)
    assert [
        _text(e.message_update.message)
        for e in events
        if e.HasField('message_update')
    ] == ['finish']
    assert any_live.agent.executions == ['start', 'next', 'finish']


@pytest.mark.asyncio
async def test_send_message_modes_join_running_turn(
    any_live: BoundServer,
) -> None:
    """returnImmediately, blocking, and streaming SendMessage all join a running live-input turn."""
    streamer = any_live.client(streaming=True)
    sender = any_live.client(streaming=False)

    # Start a live-input turn that reads inputs until 'done' and completes.
    opening = Reader(streamer.send_message(_send('read finish')))
    task_id = (await opening.until(lambda e: True)).task.id
    current_gen = (
        await opening.until(_state(TaskState.TASK_STATE_WORKING))
    ).status_update.generation

    # 1. returnImmediately unary returns the saved snapshot shaped by history_length while running.
    imm_req = _send('imm', task_id)
    imm_req.configuration.history_length = 1
    imm = await _send_immediate(sender, imm_req)
    assert imm.HasField('task')
    assert imm.task.id == task_id
    assert imm.task.status.state == TaskState.TASK_STATE_WORKING
    assert [_text(m) for m in imm.task.history] == ['imm']

    # 2. Declined joined sends fail before any event without mutating history.
    stale_unary = _send('stale-unary', task_id)
    stale_unary.configuration.if_generation_match = current_gen + 99
    with pytest.raises(TaskGenerationMismatchError):
        await asyncio.wait_for(
            _collect(sender.send_message(stale_unary)), TIMEOUT
        )

    stale_stream = _send('stale-stream', task_id)
    stale_stream.configuration.if_generation_match = current_gen + 99
    stale_events: list[StreamResponse] = []
    with pytest.raises(TaskGenerationMismatchError):
        async for ev in streamer.send_message(stale_stream):
            stale_events.append(ev)
    assert stale_events == []

    # 3. Streaming send joins the running turn: opening snapshot shaped, then events (1.1 gets message updates, never live errors).
    stream_req = _send('stream-in', task_id)
    stream_req.configuration.history_length = 1
    joined_stream = Reader(streamer.send_message(stream_req))
    stream_first = await joined_stream.until(lambda e: True)
    assert stream_first.HasField('task')
    assert stream_first.task.id == task_id
    assert [_text(m) for m in stream_first.task.history] == ['stream-in']
    await joined_stream.until(
        lambda e: (
            e.HasField('status_update')
            and e.status_update.status.HasField('message')
            and _text(e.status_update.status.message) == 'got stream-in'
        )
    )

    # 4. Blocking unary send waits until the turn that took 'done' completes.
    done_req = _send('done', task_id)
    done_req.configuration.history_length = 2
    blocking = await asyncio.wait_for(
        _collect(sender.send_message(done_req)), TIMEOUT
    )
    assert len(blocking) == 1
    assert blocking[0].HasField('task')
    assert blocking[0].task.status.state == TaskState.TASK_STATE_COMPLETED
    assert len(blocking[0].task.history) == 2

    stream_events = await joined_stream.end()
    await opening.end()

    # The client speaks A2A 1.1, so it gets message updates; live errors stay on the live stream.
    assert not any(e.HasField('error') for e in stream_events)
    assert [
        _text(e.message_update.message)
        for e in stream_events
        if e.HasField('message_update')
    ] == ['done']
    assert stream_events[-1].status_update.status.state == (
        TaskState.TASK_STATE_COMPLETED
    )
    assert any_live.agent.executions == ['read finish']
    assert any_live.agent.seen == ['read finish', 'imm', 'stream-in', 'done']


@pytest.mark.asyncio
async def test_http_rejected_opening_raises_without_stream_error(
    http_live: HttpServer,
) -> None:
    """Unknown task and stale generation HTTP openings raise mapped errors and yield no events."""
    client = http_live.client()

    # 1. Unknown task (both request and subscribe payloads).
    for opening in (
        _send('hi', 'missing-task'),
        SubscribeToTaskRequest(id='missing-task'),
    ):
        received: list[StreamResponse] = []
        with pytest.raises(TaskNotFoundError):
            async with await client.send_live_message(opening) as session:
                async for event in session:
                    received.append(event)
        assert received == []

    # 2. Stale if_generation_match on an existing task.
    task_id = await _http_waiting_task(client)
    task = await client.get_task(GetTaskRequest(id=task_id))
    stale = _send('stale-open', task_id, message_id='msg-stale-open')
    stale.configuration.if_generation_match = task.generation + 7

    received_stale: list[StreamResponse] = []
    with pytest.raises(TaskGenerationMismatchError) as exc_info:
        async with await client.send_live_message(stale) as session:
            async for event in session:
                received_stale.append(event)
    assert received_stale == []
    assert exc_info.value.data is not None
    assert exc_info.value.data['expectedGeneration'] == str(task.generation + 7)
    assert exc_info.value.data['currentGeneration'] == str(task.generation)
    after = await client.get_task(GetTaskRequest(id=task_id))
    assert 'stale-open' not in [_text(m) for m in after.history]


@pytest.mark.asyncio
async def test_http_unavailable_error_wire_format_and_client_mapping(
    http_queued: HttpServer,
) -> None:
    """Busy non-live HTTP opening travels as 503/UNAVAILABLE (REST) or -32603/UNAVAILABLE (JSON-RPC) and raises UnavailableError."""
    agent = http_queued.agent
    client = http_queued.client()

    captured: list[tuple[int, dict[str, object]]] = []

    async def capture_error(response: httpx_lib.Response) -> None:
        if 'text/event-stream' not in response.headers.get('content-type', ''):
            await response.aread()
            captured.append((response.status_code, response.json()))

    observing_http = httpx_lib.AsyncClient(
        timeout=TIMEOUT, event_hooks={'response': [capture_error]}
    )
    observer = http_queued.client(http=observing_http)

    async with await client.send_live_message(_send('hold finish')) as session:
        reader = Reader(session)
        task_id = (await reader.until(lambda e: True)).task.id
        await asyncio.wait_for(agent.holding.wait(), TIMEOUT)

        received: list[StreamResponse] = []
        with pytest.raises(UnavailableError):
            async with await observer.send_live_message(
                _send('busy', task_id)
            ) as rejected:
                async for event in rejected:
                    received.append(event)

        agent.gate.set()
        events = await reader.end()

    assert received == []
    assert events[-1].status_update.status.state == (
        TaskState.TASK_STATE_COMPLETED
    )
    after = await client.get_task(GetTaskRequest(id=task_id))
    assert 'busy' not in [_text(m) for m in after.history]

    assert len(captured) == 1
    status_code, body = captured[0]
    error = body['error']
    assert isinstance(error, dict)
    if http_queued.binding == TransportProtocol.HTTP_JSON:
        assert status_code == 503
        assert error['code'] == 503
        assert error['status'] == 'UNAVAILABLE'
        details = error['details']
    else:
        assert status_code == 200
        assert error['code'] == -32603
        details = error['data']
    assert isinstance(details, list)
    assert details[0]['@type'] == 'type.googleapis.com/google.rpc.ErrorInfo'
    assert details[0]['reason'] == 'UNAVAILABLE'


class _ClientRecorder(plugins.ClientPlugin):
    def __init__(self) -> None:
        self.stream_events: list[StreamResponse] = []

    async def after_client_request(
        self, response: plugins.ClientResponse
    ) -> None:
        if response.is_stream_event:
            self.stream_events.append(response.payload)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('context', 'stays_open'),
    [pytest.param(None, True, id='1.1'), pytest.param(_V1_0, False, id='1.0')],
)
async def test_streaming_send_follows_the_task_past_input_required(
    any_queued: BoundServer,
    context: ClientCallContext | None,
    stays_open: bool,
) -> None:
    """Over every transport, a 1.1 SendStreamingMessage stays open at
    INPUT_REQUIRED and ends when another request completes the task, passing
    messageUpdate through client plugins; a 1.0 stream ends at INPUT_REQUIRED."""
    recorder = _ClientRecorder()
    previous = plugins.get_global()
    plugins.set_global(plugins.sequential(recorder))
    try:
        followed = await _follow_task(
            any_queued.client(),
            any_queued.client(streaming=False),
            context,
            stays_open,
        )
    finally:
        plugins.set_global(previous)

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
    updates = [
        e for e in recorder.stream_events if e.HasField('message_update')
    ]
    assert len(updates) == (1 if stays_open else 0)
    # The text helper knows no messageUpdate payload and returns ''.
    assert all(get_stream_response_text(e) == '' for e in updates)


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
async def test_stop_on_interrupted_ends_client_streams(
    any_queued: BoundServer,
) -> None:
    """With `stop_on_interrupted`, a 1.1 client's streams end after the
    INPUT_REQUIRED event, on every transport, and the task stays usable."""
    client = any_queued.client(stop_on_interrupted=True)
    sent, subscribed = await _stop_at_input_required(
        client, any_queued.server.agent_handler
    )

    assert sent[-1].status_update.status.state == (
        TaskState.TASK_STATE_INPUT_REQUIRED
    )
    assert len(subscribed) == 1
    assert subscribed[0].task.status.state == (
        TaskState.TASK_STATE_INPUT_REQUIRED
    )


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


async def _close_send_message_early(
    client: Client,
    agent: LiveAgent,
    stream_ended: asyncio.Event,
) -> None:
    orig_hooks = sys.get_asyncgen_hooks()
    client_dir = os.path.dirname(sys.modules[Client.__module__].__file__ or '')
    deferred: list[AsyncGenerator[Any, Any]] = []

    def hold_client_finalizer(agen: AsyncGenerator[Any, Any]) -> None:
        if agen.ag_code.co_filename.startswith(client_dir):
            deferred.append(agen)
        elif orig_hooks.finalizer is not None:
            orig_hooks.finalizer(agen)

    # Hold the finalization of the client's generators, so the test observes
    # what `aclose()` itself closes rather than garbage collection on a later
    # loop turn. The server runs in this process: a call cancelled while it
    # writes a response leaves its generators to the event loop's finalizer,
    # which therefore stays in place for everything but the client.
    sys.set_asyncgen_hooks(
        firstiter=orig_hooks.firstiter, finalizer=hold_client_finalizer
    )
    try:
        stream = client.send_message(_send('hold'))
        try:
            first = await asyncio.wait_for(anext(stream), TIMEOUT)
            assert first.HasField('task')
            await asyncio.wait_for(agent.holding.wait(), TIMEOUT)
            assert not stream_ended.is_set()
        finally:
            await stream.aclose()  # type: ignore[attr-defined]
        # The client closed every one of its generators itself.
        assert not deferred
        await asyncio.wait_for(stream_ended.wait(), timeout=2.0)
    finally:
        sys.set_asyncgen_hooks(
            firstiter=orig_hooks.firstiter, finalizer=orig_hooks.finalizer
        )
        for agen in deferred:
            with contextlib.suppress(Exception):
                await agen.aclose()


@pytest.mark.asyncio
async def test_closing_send_message_stream_early_ends_server_call(
    any_queued: BoundServer,
) -> None:
    """Closing a `send_message()` stream early ends the server call on every transport."""
    stream_ended = asyncio.Event()
    handler = any_queued.server.agent_handler
    original = handler.on_message_send_stream

    async def observed_stream(
        params: SendMessageRequest,
        context: ServerCallContext,
    ) -> AsyncGenerator[TaskEvent, None]:
        try:
            async with contextlib.aclosing(original(params, context)) as events:
                async for event in events:
                    yield event
        finally:
            stream_ended.set()

    handler.on_message_send_stream = observed_stream
    try:
        await _close_send_message_early(
            any_queued.client(), any_queued.agent, stream_ended
        )
    finally:
        any_queued.agent.gate.set()


@pytest.mark.asyncio
async def test_live_session_with_artifact_updates_across_bindings(
    any_live: BoundServer,
) -> None:
    """Opening and follow-up live requests with artifact updates work across REST, JSON-RPC, and gRPC."""

    def _art_req(
        artifact_id: str,
        text: str,
        *,
        task_id: str = '',
        msg: str | None = None,
    ) -> SendMessageRequest:
        req = _send(msg) if msg is not None else SendMessageRequest()
        req.artifact_updates.append(
            TaskArtifactUpdateEvent(
                task_id=task_id,
                artifact=Artifact(
                    artifact_id=artifact_id, parts=[Part(text=text)]
                ),
            )
        )
        return req

    def _art_seen(artifact_id: str) -> Callable[[StreamResponse], bool]:
        return lambda e: (
            e.HasField('artifact_update')
            and e.artifact_update.artifact.artifact_id == artifact_id
        )

    client = any_live.client()
    # 1. Opening a new task with message + artifact_updates learns the task ID
    # and includes the client artifact in the opening Task.
    async with await client.send_live_message(
        _art_req('init-art', 'v0', msg='read finish')
    ) as session:
        reader = Reader(session)
        first = await reader.until(lambda e: e.HasField('task'))
        task_id = first.task.id
        assert [(a.artifact_id, a.role) for a in first.task.artifacts] == [
            ('init-art', Role.ROLE_USER)
        ]
        await reader.until(_state(TaskState.TASK_STATE_WORKING))

        # 2. Later send() with message + artifact_updates (no task_id).
        await session.send(_art_req('mid-art', 'v1', msg='with-art'))
        await reader.until(_art_seen('mid-art'))

        # 3. Later send() with ONLY artifact_updates (no task_id, no message).
        await session.send(_art_req('only-art', 'v2'))
        await reader.until(_art_seen('only-art'))

        # 4. Later send() naming another task via artifact_updates is rejected.
        wrong_task = _art_req('bad-art', 'nope', task_id='other-task')
        if any_live.binding == TransportProtocol.GRPC:
            await session.send(wrong_task)
            err = await reader.until(lambda e: e.HasField('error'))
            assert err.error.code == 'INVALID_ARGUMENT'
        else:
            with pytest.raises(A2AClientError, match='bound to task'):
                await session.send(wrong_task)

        await session.send(_send('done'))
        events = await reader.end()

    assert events[-1].status_update.status.state == (
        TaskState.TASK_STATE_COMPLETED
    )
    final = await client.get_task(GetTaskRequest(id=task_id))
    assert [(a.artifact_id, a.role) for a in final.artifacts] == [
        ('init-art', Role.ROLE_USER),
        ('mid-art', Role.ROLE_USER),
        ('only-art', Role.ROLE_USER),
    ]
    assert any_live.agent.executions == ['read finish']
    assert any_live.agent.seen == [
        'read finish',
        'with-art',
        'only-art',
        'done',
    ]

    # 5. Artifacts-only live opening on an existing waiting task.
    waiting_id = await _http_waiting_task(client)
    async with await client.send_live_message(
        _art_req('open-art', 'hello', task_id=waiting_id)
    ) as existing_session:
        existing_reader = Reader(existing_session)
        snap = await existing_reader.until(lambda e: e.HasField('task'))
        assert snap.task.id == waiting_id
        assert [(a.artifact_id, a.role) for a in snap.task.artifacts] == [
            ('open-art', Role.ROLE_USER)
        ]
        await existing_reader.until(_state(TaskState.TASK_STATE_INPUT_REQUIRED))
        await existing_session.send(_send('finish'))
        existing_events = await existing_reader.end()
    assert existing_events[-1].status_update.status.state == (
        TaskState.TASK_STATE_COMPLETED
    )


@pytest.mark.asyncio
async def test_joined_send_and_live_opening_apply_task_view_across_bindings(
    any_live: BoundServer,
) -> None:
    """Joined SendMessage/SendStreamingMessage and SendLiveMessage openings apply `TASK_VIEW_SUMMARY` across all 3 bindings."""

    def _art(artifact_id: str, text: str) -> TaskArtifactUpdateEvent:
        return TaskArtifactUpdateEvent(
            artifact=Artifact(artifact_id=artifact_id, parts=[Part(text=text)])
        )

    def _assert_summary(task: Task, task_id: str) -> None:
        assert task.id == task_id
        assert not task.history
        assert not task.artifacts
        assert not task.timeline

    streamer = any_live.client()
    unary_client = any_live.client(streaming=False)

    # 1. Joined unary & streaming SendMessage with TASK_VIEW_SUMMARY.
    open_req = _send('read finish')
    open_req.artifact_updates.append(_art('seed-1', 'v0'))
    opening = Reader(streamer.send_message(open_req))
    try:
        first = await opening.until(lambda e: e.HasField('task'))
        task_id = first.task.id
        await opening.until(_state(TaskState.TASK_STATE_WORKING))

        imm_req = _send('imm', task_id)
        imm_req.configuration.task_view = TaskView.TASK_VIEW_SUMMARY
        imm_res = await _send_immediate(unary_client, imm_req)
        assert imm_res.HasField('task')
        _assert_summary(imm_res.task, task_id)

        stream_req = _send('mid', task_id)
        stream_req.configuration.task_view = TaskView.TASK_VIEW_SUMMARY
        joined = Reader(streamer.send_message(stream_req))
        try:
            j_first = await joined.until(lambda e: e.HasField('task'))
            _assert_summary(j_first.task, task_id)

            await asyncio.wait_for(
                _collect(unary_client.send_message(_send('done', task_id))),
                TIMEOUT,
            )
            j_events = await joined.end()
            await opening.end()
        finally:
            await joined.close()
        assert j_events[-1].status_update.status.state == (
            TaskState.TASK_STATE_COMPLETED
        )
    finally:
        await opening.close()

    # 2. Live opening (`SendLiveMessage`) with TASK_VIEW_SUMMARY.
    wait_req = _send('start')
    wait_req.artifact_updates.append(_art('seed-2', 'v0'))
    wait_res = await asyncio.wait_for(
        _collect(unary_client.send_message(wait_req)), TIMEOUT
    )
    waiting_id = wait_res[0].task.id

    live_open_req = _send('finish', waiting_id)
    live_open_req.configuration.task_view = TaskView.TASK_VIEW_SUMMARY
    async with await streamer.send_live_message(live_open_req) as session:
        reader = Reader(session)
        snap = await reader.until(lambda e: e.HasField('task'))
        _assert_summary(snap.task, waiting_id)
        live_events = await reader.end()
    assert live_events[-1].status_update.status.state == (
        TaskState.TASK_STATE_COMPLETED
    )
