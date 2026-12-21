"""End-to-end tests for LegacyRequestHandler A2A 1.1 feature warnings.

Served through real in-process gRPC, REST, and JSON-RPC servers and real
`ClientFactory` clients against both `LegacyRequestHandler` and
`DefaultRequestHandlerV2`.
"""

import asyncio
import contextlib
import logging
import socket
import warnings

from collections.abc import AsyncGenerator, AsyncIterator
from dataclasses import dataclass

import grpc
import pytest
import uvicorn

from a2a.client import Client, ClientConfig
from a2a.client.client_factory import ClientFactory
from a2a.helpers.proto_helpers import (
    new_task_from_user_message,
    new_text_message,
)
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events import EventQueue, EventQueueLegacy, InMemoryQueueManager
from a2a.server.request_handlers import (
    DefaultRequestHandlerV2,
    GrpcHandler,
    LegacyRequestHandler,
    RequestHandler,
)
from a2a.server.routes import (
    create_agent_card_routes,
    create_jsonrpc_routes,
    create_rest_routes,
)
from a2a.server.tasks import (
    InMemoryPushNotificationConfigStore,
    InMemoryTaskStore,
    TaskUpdater,
)
from a2a.types import a2a_pb2_grpc
from a2a.types.a2a_pb2 import (
    AgentCapabilities,
    AgentCard,
    AgentInterface,
    AgentSkill,
    GetTaskRequest,
    Role,
    SendMessageConfiguration,
    SendMessageRequest,
    StreamResponse,
    SubscribeToTaskRequest,
    Task,
    TaskArtifactUpdateEvent,
    TaskPushNotificationConfig,
    TaskState,
)
from a2a.utils._httpx_compat import httpx_lib
from a2a.utils.constants import PROTOCOL_VERSION_1_1, TransportProtocol
from a2a.utils.errors import UnsupportedOperationError
from starlette.applications import Starlette


TIMEOUT = 10
_LEGACY_HANDLER_LOGGER = 'a2a.server.request_handlers.default_request_handler'
_BINDINGS = (
    TransportProtocol.GRPC,
    TransportProtocol.HTTP_JSON,
    TransportProtocol.JSONRPC,
)


def _expected_warning(feature_name: str) -> str:
    return (
        f'{feature_name} is an A2A 1.1 feature. '
        'LegacyRequestHandler does not guarantee A2A 1.1 support; '
        'use DefaultRequestHandlerV2.'
    )


def _legacy_warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == _LEGACY_HANDLER_LOGGER
        and record.levelno == logging.WARNING
    ]


def _deprecation_messages(
    caught: list[warnings.WarningMessage],
) -> list[str]:
    return [
        str(w.message)
        for w in caught
        if issubclass(w.category, DeprecationWarning)
    ]


class _ControlledAgent(AgentExecutor):
    """Completes immediately unless the message is 'hold', which waits on gate."""

    def __init__(self) -> None:
        self.holding = asyncio.Event()
        self.gate = asyncio.Event()

    async def execute(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        assert context.message is not None
        task = context.current_task or new_task_from_user_message(
            context.message
        )
        await event_queue.enqueue_event(task)
        updater = TaskUpdater(event_queue, task.id, task.context_id)
        if context.get_user_input() == 'hold':
            await updater.start_work()
            self.holding.set()
            await self.gate.wait()
        await updater.complete()

    async def cancel(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        raise NotImplementedError


class _SignalingQueueManager(InMemoryQueueManager):
    """Signals when `tap` attaches a subscriber queue."""

    def __init__(self) -> None:
        super().__init__()
        self.tapped = asyncio.Event()

    async def tap(self, task_id: str) -> EventQueueLegacy | None:
        queue = await super().tap(task_id)
        self.tapped.set()
        return queue


class _SignalingUvicornServer(uvicorn.Server):
    """In-process uvicorn server that signals readiness via an asyncio.Event."""

    def __init__(self, config: uvicorn.Config) -> None:
        super().__init__(config)
        self.ready = asyncio.Event()

    def install_signal_handlers(self) -> None:
        pass

    @contextlib.contextmanager
    def capture_signals(self) -> contextlib.AbstractContextManager[None]:
        yield

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        await super().startup(sockets=sockets)
        self.ready.set()


@dataclass
class _ServedHandler:
    """A real handler served over one transport with streaming and unary clients."""

    streaming_client: Client
    unary_client: Client
    agent: _ControlledAgent
    queue_manager: _SignalingQueueManager | None
    is_legacy: bool


def _agent_card(binding: TransportProtocol, url: str) -> AgentCard:
    return AgentCard(
        name='Feature Warning Test Agent',
        description='Integration test agent for LegacyRequestHandler warnings.',
        version='1.0.0',
        capabilities=AgentCapabilities(
            streaming=True,
            push_notifications=True,
        ),
        skills=[
            AgentSkill(
                id='test',
                name='Test Skill',
                description='Test skill for feature warning checks.',
                tags=['test'],
            )
        ],
        default_input_modes=['text/plain'],
        default_output_modes=['text/plain'],
        supported_interfaces=[
            AgentInterface(
                protocol_binding=binding,
                url=url,
                protocol_version=PROTOCOL_VERSION_1_1,
            )
        ],
    )


def _build_handler(
    card: AgentCard,
    agent: _ControlledAgent,
    *,
    is_legacy: bool,
) -> tuple[RequestHandler, _SignalingQueueManager | None]:
    task_store = InMemoryTaskStore()
    push_store = InMemoryPushNotificationConfigStore()
    if is_legacy:
        queue_manager = _SignalingQueueManager()
        handler: RequestHandler = LegacyRequestHandler(
            agent_executor=agent,
            task_store=task_store,
            agent_card=card,
            queue_manager=queue_manager,
            push_config_store=push_store,
        )
        return handler, queue_manager
    handler = DefaultRequestHandlerV2(
        agent_executor=agent,
        task_store=task_store,
        agent_card=card,
        push_config_store=push_store,
    )
    return handler, None


@contextlib.asynccontextmanager
async def _serve_handler(
    binding: TransportProtocol,
    *,
    is_legacy: bool,
) -> AsyncGenerator[_ServedHandler, None]:
    agent = _ControlledAgent()
    if binding == TransportProtocol.GRPC:
        grpc_server = grpc.aio.server()
        port = grpc_server.add_insecure_port('[::]:0')
        card = _agent_card(binding, f'localhost:{port}')
        handler, queue_manager = _build_handler(
            card, agent, is_legacy=is_legacy
        )
        a2a_pb2_grpc.add_A2AServiceServicer_to_server(
            GrpcHandler(request_handler=handler), grpc_server
        )
        await grpc_server.start()
        streaming_client = ClientFactory(
            config=ClientConfig(
                grpc_channel_factory=grpc.aio.insecure_channel,
                streaming=True,
                supported_protocol_bindings=[binding],
            )
        ).create(card)
        unary_client = ClientFactory(
            config=ClientConfig(
                grpc_channel_factory=grpc.aio.insecure_channel,
                streaming=False,
                supported_protocol_bindings=[binding],
            )
        ).create(card)
        try:
            yield _ServedHandler(
                streaming_client=streaming_client,
                unary_client=unary_client,
                agent=agent,
                queue_manager=queue_manager,
                is_legacy=is_legacy,
            )
        finally:
            await streaming_client.close()
            await unary_client.close()
            if isinstance(handler, DefaultRequestHandlerV2):
                await handler.aclose()
            await grpc_server.stop(0)
        return

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(('127.0.0.1', 0))
    sock.listen(128)
    port = sock.getsockname()[1]
    base_url = f'http://127.0.0.1:{port}'
    card = _agent_card(binding, base_url)
    handler, queue_manager = _build_handler(card, agent, is_legacy=is_legacy)
    routes = [*create_agent_card_routes(agent_card=card, card_url='/card')]
    if binding == TransportProtocol.JSONRPC:
        routes.extend(
            create_jsonrpc_routes(request_handler=handler, rpc_url='/')
        )
    else:
        routes.extend(create_rest_routes(request_handler=handler))
    http_server = _SignalingUvicornServer(
        uvicorn.Config(
            app=Starlette(routes=routes),
            log_level='error',
            lifespan='off',
            timeout_graceful_shutdown=5,
        )
    )
    serving = asyncio.create_task(http_server.serve(sockets=[sock]))
    await asyncio.wait_for(http_server.ready.wait(), timeout=TIMEOUT)

    stream_http = httpx_lib.AsyncClient(timeout=TIMEOUT)
    unary_http = httpx_lib.AsyncClient(timeout=TIMEOUT)
    streaming_client = ClientFactory(
        config=ClientConfig(
            httpx_client=stream_http,
            streaming=True,
            supported_protocol_bindings=[binding],
        )
    ).create(card)
    unary_client = ClientFactory(
        config=ClientConfig(
            httpx_client=unary_http,
            streaming=False,
            supported_protocol_bindings=[binding],
        )
    ).create(card)
    try:
        yield _ServedHandler(
            streaming_client=streaming_client,
            unary_client=unary_client,
            agent=agent,
            queue_manager=queue_manager,
            is_legacy=is_legacy,
        )
    finally:
        await streaming_client.close()
        await unary_client.close()
        await stream_http.aclose()
        await unary_http.aclose()
        if isinstance(handler, DefaultRequestHandlerV2):
            await handler.aclose()
        http_server.should_exit = True
        await asyncio.wait_for(serving, timeout=TIMEOUT)
        sock.close()


async def _collect_stream(
    stream: AsyncIterator[StreamResponse],
) -> list[StreamResponse]:
    return [event async for event in stream]


async def _create_completed_task(served: _ServedHandler) -> Task:
    events = await _collect_stream(
        served.unary_client.send_message(
            SendMessageRequest(
                message=new_text_message('complete', role=Role.ROLE_USER)
            )
        )
    )
    assert len(events) == 1
    assert events[0].HasField('task')
    assert events[0].task.status.state == TaskState.TASK_STATE_COMPLETED
    return events[0].task


async def _run_subscribe_flow(
    served: _ServedHandler,
    *,
    last_seen_generation: int | None,
) -> list[StreamResponse]:
    served.agent.holding.clear()
    served.agent.gate.clear()
    if served.queue_manager is not None:
        served.queue_manager.tapped.clear()

    started = await _collect_stream(
        served.unary_client.send_message(
            SendMessageRequest(
                message=new_text_message('hold', role=Role.ROLE_USER),
                configuration=SendMessageConfiguration(return_immediately=True),
            )
        )
    )
    assert len(started) == 1
    assert started[0].HasField('task')
    task_id = started[0].task.id
    await asyncio.wait_for(served.agent.holding.wait(), timeout=TIMEOUT)

    sub_request = (
        SubscribeToTaskRequest(
            id=task_id, last_seen_generation=last_seen_generation
        )
        if last_seen_generation is not None
        else SubscribeToTaskRequest(id=task_id)
    )
    subscription = served.streaming_client.subscribe(sub_request)
    first = await asyncio.wait_for(anext(subscription), timeout=TIMEOUT)
    rest_task = asyncio.create_task(_collect_stream(subscription))
    if served.queue_manager is not None:
        await asyncio.wait_for(
            served.queue_manager.tapped.wait(), timeout=TIMEOUT
        )
    served.agent.gate.set()
    rest = await asyncio.wait_for(rest_task, timeout=TIMEOUT)
    return [first, *rest]


def _assert_completed_stream(events: list[StreamResponse]) -> None:
    assert len(events) >= 2
    assert events[0].HasField('task')
    assert events[-1].HasField('status_update')
    assert (
        events[-1].status_update.status.state == TaskState.TASK_STATE_COMPLETED
    )


async def _exercise_feature(
    served: _ServedHandler,
    feature_name: str,
    completed_task: Task,
) -> None:
    """Sends a real client request using `feature_name` and checks its outcome."""
    if feature_name == 'configuration.ifGenerationMatch':
        # Both non-streaming and streaming send_message paths.
        unary_events = await _collect_stream(
            served.unary_client.send_message(
                SendMessageRequest(
                    message=new_text_message('complete', role=Role.ROLE_USER),
                    configuration=SendMessageConfiguration(
                        if_generation_match=1
                    ),
                )
            )
        )
        assert len(unary_events) == 1
        assert unary_events[0].HasField('task')
        assert (
            unary_events[0].task.status.state == TaskState.TASK_STATE_COMPLETED
        )

        stream_events = await _collect_stream(
            served.streaming_client.send_message(
                SendMessageRequest(
                    message=new_text_message('complete', role=Role.ROLE_USER),
                    configuration=SendMessageConfiguration(
                        if_generation_match=1
                    ),
                )
            )
        )
        _assert_completed_stream(stream_events)
        return

    if feature_name == 'artifactUpdates':
        request = SendMessageRequest(
            message=new_text_message('complete', role=Role.ROLE_USER),
            artifact_updates=[TaskArtifactUpdateEvent(task_id='t')],
        )
        with pytest.raises(UnsupportedOperationError):
            await _collect_stream(served.unary_client.send_message(request))
        with pytest.raises(UnsupportedOperationError):
            await _collect_stream(served.streaming_client.send_message(request))
        return

    if (
        feature_name
        == 'configuration.taskPushNotificationConfig.protocolVersion'
    ):
        config = SendMessageConfiguration(
            task_push_notification_config=TaskPushNotificationConfig(
                url='https://example.com/hook',
                protocol_version=PROTOCOL_VERSION_1_1,
            )
        )
        unary_events = await _collect_stream(
            served.unary_client.send_message(
                SendMessageRequest(
                    message=new_text_message('complete', role=Role.ROLE_USER),
                    configuration=config,
                )
            )
        )
        assert len(unary_events) == 1
        assert (
            unary_events[0].task.status.state == TaskState.TASK_STATE_COMPLETED
        )

        stream_events = await _collect_stream(
            served.streaming_client.send_message(
                SendMessageRequest(
                    message=new_text_message('complete', role=Role.ROLE_USER),
                    configuration=config,
                )
            )
        )
        _assert_completed_stream(stream_events)
        return

    if feature_name == 'currentGeneration':
        got = await served.unary_client.get_task(
            GetTaskRequest(id=completed_task.id, current_generation=0)
        )
        assert got.id == completed_task.id
        assert got.status.state == TaskState.TASK_STATE_COMPLETED
        return

    if feature_name == 'lastSeenGeneration':
        events = await _run_subscribe_flow(served, last_seen_generation=1)
        _assert_completed_stream(events)
        return

    if feature_name == 'protocolVersion':
        stored = await served.unary_client.create_task_push_notification_config(
            TaskPushNotificationConfig(
                task_id=completed_task.id,
                id='cfg-1',
                url='https://example.com/hook',
                protocol_version=PROTOCOL_VERSION_1_1,
            )
        )
        assert stored.task_id == completed_task.id
        assert stored.url == 'https://example.com/hook'
        assert stored.protocol_version == PROTOCOL_VERSION_1_1
        return

    if feature_name == 'SendLiveMessage':
        session = await served.streaming_client.send_live_message(
            SendMessageRequest(
                message=new_text_message('complete', role=Role.ROLE_USER)
            )
        )
        async with session:
            if served.is_legacy:
                with pytest.raises(UnsupportedOperationError):
                    await _collect_stream(session)
            else:
                events = await _collect_stream(session)
                _assert_completed_stream(events)
        return

    raise AssertionError(f'Unexpected feature: {feature_name}')


_ALL_SEVEN_FEATURES = (
    'configuration.ifGenerationMatch',
    'artifactUpdates',
    'configuration.taskPushNotificationConfig.protocolVersion',
    'currentGeneration',
    'lastSeenGeneration',
    'protocolVersion',
    'SendLiveMessage',
)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize('binding', _BINDINGS, ids=lambda b: b.value)
async def test_legacy_handler_warns_once_per_1_1_feature_end_to_end(
    binding: TransportProtocol,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Every 1.1 feature warns once through LegacyRequestHandler over all transports."""
    async with _serve_handler(binding, is_legacy=True) as served:
        completed_task = await _create_completed_task(served)

        # Plain 1.0-style requests across all five decorated methods warn nothing.
        caplog.clear()
        with (
            caplog.at_level(logging.WARNING, logger=_LEGACY_HANDLER_LOGGER),
            warnings.catch_warnings(record=True) as plain_caught,
        ):
            warnings.simplefilter('always')
            await _create_completed_task(served)
            stream_events = await _collect_stream(
                served.streaming_client.send_message(
                    SendMessageRequest(
                        message=new_text_message(
                            'complete', role=Role.ROLE_USER
                        )
                    )
                )
            )
            _assert_completed_stream(stream_events)
            got = await served.unary_client.get_task(
                GetTaskRequest(id=completed_task.id)
            )
            assert got.id == completed_task.id
            sub_events = await _run_subscribe_flow(
                served, last_seen_generation=None
            )
            _assert_completed_stream(sub_events)
            push = (
                await served.unary_client.create_task_push_notification_config(
                    TaskPushNotificationConfig(
                        task_id=completed_task.id,
                        id='cfg-plain',
                        url='https://example.com/hook',
                    )
                )
            )
            assert push.task_id == completed_task.id
        assert _legacy_warnings(caplog) == []
        assert _deprecation_messages(plain_caught) == []

        # Each of the seven 1.1 features warns once on first use and not again.
        for feature_name in _ALL_SEVEN_FEATURES:
            expected = _expected_warning(feature_name)
            caplog.clear()
            with (
                caplog.at_level(logging.WARNING, logger=_LEGACY_HANDLER_LOGGER),
                warnings.catch_warnings(record=True) as first_caught,
            ):
                warnings.simplefilter('always')
                await _exercise_feature(served, feature_name, completed_task)
            assert _legacy_warnings(caplog) == [expected]
            assert _deprecation_messages(first_caught) == [expected]

            # Repeating the same feature on the same handler instance is silent.
            caplog.clear()
            with (
                caplog.at_level(logging.WARNING, logger=_LEGACY_HANDLER_LOGGER),
                warnings.catch_warnings(record=True) as repeat_caught,
            ):
                warnings.simplefilter('always')
                await _exercise_feature(served, feature_name, completed_task)
            assert _legacy_warnings(caplog) == []
            assert _deprecation_messages(repeat_caught) == []


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize('binding', _BINDINGS, ids=lambda b: b.value)
async def test_v2_handler_emits_no_legacy_feature_warnings_end_to_end(
    binding: TransportProtocol,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The same seven 1.1 requests against DefaultRequestHandlerV2 emit no legacy warning."""
    async with _serve_handler(binding, is_legacy=False) as served:
        completed_task = await _create_completed_task(served)

        caplog.clear()
        with (
            caplog.at_level(logging.WARNING, logger=_LEGACY_HANDLER_LOGGER),
            warnings.catch_warnings(record=True) as caught,
        ):
            warnings.simplefilter('always')
            for feature_name in _ALL_SEVEN_FEATURES:
                await _exercise_feature(served, feature_name, completed_task)

        assert _legacy_warnings(caplog) == []
        assert _deprecation_messages(caught) == []
