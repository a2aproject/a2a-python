from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from a2a.client.base_client import BaseClient
from a2a.client.client import ClientConfig
from a2a.client.errors import A2AClientError
from a2a.client.interceptors import ClientCallInterceptor
from a2a.client.transports.base import ClientTransport
from a2a.types.a2a_pb2 import (
    AgentCapabilities,
    AgentCard,
    AgentInterface,
    GetTaskRequest,
    Message,
    Part,
    Role,
    SendMessageConfiguration,
    SendMessageRequest,
    SendMessageResponse,
    StreamResponse,
    SubscribeToTaskRequest,
    Task,
    TaskArtifactUpdateEvent,
    TaskPushNotificationConfig,
    TaskState,
    TaskStatus,
    TaskStatusUpdateEvent,
)


pytestmark = pytest.mark.httpx2


@pytest.fixture
def mock_transport() -> AsyncMock:
    return AsyncMock(spec=ClientTransport)


@pytest.fixture
def sample_agent_card() -> AgentCard:
    return AgentCard(
        name='Test Agent',
        description='An agent for testing',
        supported_interfaces=[
            AgentInterface(url='http://test.com', protocol_binding='HTTP+JSON')
        ],
        version='1.0',
        capabilities=AgentCapabilities(streaming=True),
        default_input_modes=['text/plain'],
        default_output_modes=['text/plain'],
        skills=[],
    )


@pytest.fixture
def sample_message() -> Message:
    return Message(
        role=Role.ROLE_USER,
        message_id='msg-1',
        parts=[Part(text='Hello')],
    )


@pytest.fixture
def base_client(
    sample_agent_card: AgentCard, mock_transport: AsyncMock
) -> BaseClient:
    config = ClientConfig(streaming=True)
    return BaseClient(
        card=sample_agent_card,
        config=config,
        transport=mock_transport,
        interceptors=[],
    )


@pytest.fixture
def v1_0_client(
    sample_agent_card: AgentCard, mock_transport: AsyncMock
) -> BaseClient:
    return BaseClient(
        card=sample_agent_card,
        config=ClientConfig(streaming=True),
        transport=mock_transport,
        interceptors=[],
        protocol_version='1.0',
    )


def _request_with_if_generation_match(message: Message) -> SendMessageRequest:
    return SendMessageRequest(
        message=message,
        configuration=SendMessageConfiguration(if_generation_match=1),
    )


def _request_with_artifact_updates(message: Message) -> SendMessageRequest:
    return SendMessageRequest(
        message=message,
        artifact_updates=[TaskArtifactUpdateEvent(task_id='t')],
    )


async def _stream_of_task(*args, **kwargs):
    yield StreamResponse(task=Task(id='task-1'))


async def _stream_with_unknown_payload(*args, **kwargs):
    yield StreamResponse(task=Task(id='task-1'))
    # A payload kind this client does not know arrives with no field set.
    yield StreamResponse()
    yield StreamResponse(
        status_update=TaskStatusUpdateEvent(
            task_id='task-1',
            status=TaskStatus(state=TaskState.TASK_STATE_COMPLETED),
        )
    )


def _open_stream(
    client: BaseClient,
    mock_transport: AsyncMock,
    method: str,
    sample_message: Message,
    source_stream,
):
    if method == 'send_message':
        mock_transport.send_message_streaming.return_value = source_stream
        return client.send_message(SendMessageRequest(message=sample_message))
    mock_transport.subscribe.return_value = source_stream
    return client.subscribe(SubscribeToTaskRequest(id='task-1'))


class TestClientTransport:
    @pytest.mark.asyncio
    async def test_transport_async_context_manager(self) -> None:
        with (
            patch.object(ClientTransport, '__abstractmethods__', set()),
            patch.object(ClientTransport, 'close', new_callable=AsyncMock),
        ):
            transport = ClientTransport()
            async with transport as t:
                assert t is transport
                transport.close.assert_not_awaited()
            transport.close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_transport_async_context_manager_on_exception(self) -> None:
        with (
            patch.object(ClientTransport, '__abstractmethods__', set()),
            patch.object(ClientTransport, 'close', new_callable=AsyncMock),
        ):
            transport = ClientTransport()
            with pytest.raises(RuntimeError, match='boom'):
                async with transport:
                    raise RuntimeError('boom')
            transport.close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_base_client_async_context_manager(
        self, base_client: BaseClient, mock_transport: AsyncMock
    ) -> None:
        async with base_client as client:
            assert client is base_client
            mock_transport.close.assert_not_awaited()
        mock_transport.close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_base_client_async_context_manager_on_exception(
        self, base_client: BaseClient, mock_transport: AsyncMock
    ) -> None:
        with pytest.raises(RuntimeError, match='boom'):
            async with base_client:
                raise RuntimeError('boom')
        mock_transport.close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_send_message_streaming(
        self,
        base_client: BaseClient,
        mock_transport: MagicMock,
        sample_message: Message,
    ) -> None:
        async def create_stream(*args, **kwargs):
            task = Task(
                id='task-123',
                context_id='ctx-456',
                status=TaskStatus(state=TaskState.TASK_STATE_COMPLETED),
            )
            stream_response = StreamResponse()
            stream_response.task.CopyFrom(task)
            yield stream_response

        mock_transport.send_message_streaming.return_value = create_stream()

        meta = {'test': 1}
        request = SendMessageRequest(message=sample_message, metadata=meta)
        stream = base_client.send_message(request)
        events = [event async for event in stream]

        mock_transport.send_message_streaming.assert_called_once()
        assert (
            mock_transport.send_message_streaming.call_args[0][0].metadata
            == meta
        )
        assert not mock_transport.send_message.called
        assert len(events) == 1
        response = events[0]
        assert response.task.id == 'task-123'

    @pytest.mark.asyncio
    async def test_send_message_non_streaming(
        self,
        base_client: BaseClient,
        mock_transport: MagicMock,
        sample_message: Message,
    ) -> None:
        base_client._config.streaming = False
        task = Task(
            id='task-456',
            context_id='ctx-789',
            status=TaskStatus(state=TaskState.TASK_STATE_COMPLETED),
        )
        response = SendMessageResponse()
        response.task.CopyFrom(task)
        mock_transport.send_message.return_value = response

        meta = {'test': 1}
        request = SendMessageRequest(message=sample_message, metadata=meta)
        stream = base_client.send_message(request)
        events = [event async for event in stream]

        mock_transport.send_message.assert_called_once()
        assert mock_transport.send_message.call_args[0][0].metadata == meta
        assert not mock_transport.send_message_streaming.called
        assert len(events) == 1
        response = events[0]
        assert response.task.id == 'task-456'

    @pytest.mark.asyncio
    async def test_send_message_non_streaming_agent_capability_false(
        self,
        base_client: BaseClient,
        mock_transport: MagicMock,
        sample_message: Message,
    ) -> None:
        base_client._card.capabilities.streaming = False
        task = Task(
            id='task-789',
            context_id='ctx-101',
            status=TaskStatus(state=TaskState.TASK_STATE_COMPLETED),
        )
        response = SendMessageResponse()
        response.task.CopyFrom(task)
        mock_transport.send_message.return_value = response

        request = SendMessageRequest(message=sample_message)
        events = [event async for event in base_client.send_message(request)]

        mock_transport.send_message.assert_called_once()
        assert not mock_transport.send_message_streaming.called
        assert len(events) == 1
        response = events[0]
        assert response.task.id == 'task-789'

    @pytest.mark.asyncio
    async def test_send_message_callsite_config_overrides_non_streaming(
        self,
        base_client: BaseClient,
        mock_transport: MagicMock,
        sample_message: Message,
    ):
        base_client._config.streaming = False
        task = Task(
            id='task-cfg-ns-1',
            context_id='ctx-cfg-ns-1',
            status=TaskStatus(state=TaskState.TASK_STATE_COMPLETED),
        )
        response = SendMessageResponse()
        response.task.CopyFrom(task)
        mock_transport.send_message.return_value = response

        cfg = SendMessageConfiguration(
            history_length=2,
            return_immediately=True,
            accepted_output_modes=['application/json'],
        )
        request = SendMessageRequest(message=sample_message, configuration=cfg)
        events = [event async for event in base_client.send_message(request)]

        mock_transport.send_message.assert_called_once()
        assert not mock_transport.send_message_streaming.called
        assert len(events) == 1
        response = events[0]
        assert response.task.id == 'task-cfg-ns-1'

        params = mock_transport.send_message.call_args[0][0]
        assert params.configuration.history_length == 2
        assert params.configuration.return_immediately is True
        assert params.configuration.accepted_output_modes == [
            'application/json'
        ]

    @pytest.mark.asyncio
    async def test_send_message_defaults_are_isolated_to_each_client(
        self,
        sample_agent_card: AgentCard,
        mock_transport: AsyncMock,
        sample_message: Message,
    ) -> None:
        mock_transport.send_message.return_value = SendMessageResponse(
            message=sample_message
        )
        request = SendMessageRequest(message=sample_message)
        for polling, mode in (
            (True, 'text/plain'),
            (False, 'application/json'),
        ):
            client = BaseClient(
                card=sample_agent_card,
                config=ClientConfig(
                    streaming=False,
                    polling=polling,
                    accepted_output_modes=[mode],
                ),
                transport=mock_transport,
                interceptors=[],
            )
            async for _ in client.send_message(request):
                pass

        first, second = (
            call.args[0].configuration
            for call in mock_transport.send_message.await_args_list
        )
        assert first.return_immediately
        assert first.accepted_output_modes == ['text/plain']
        assert not second.return_immediately
        assert second.accepted_output_modes == ['application/json']
        assert not request.HasField('configuration')

    @pytest.mark.asyncio
    async def test_send_message_callsite_config_overrides_streaming(
        self,
        base_client: BaseClient,
        mock_transport: MagicMock,
        sample_message: Message,
    ):
        base_client._config.streaming = True
        base_client._card.capabilities.streaming = True

        async def create_stream(*args, **kwargs):
            task = Task(
                id='task-cfg-s-1',
                context_id='ctx-cfg-s-1',
                status=TaskStatus(state=TaskState.TASK_STATE_COMPLETED),
            )
            stream_response = StreamResponse()
            stream_response.task.CopyFrom(task)
            yield stream_response

        mock_transport.send_message_streaming.return_value = create_stream()

        cfg = SendMessageConfiguration(
            history_length=0,
            accepted_output_modes=['text/plain'],
        )
        request = SendMessageRequest(message=sample_message, configuration=cfg)
        events = [event async for event in base_client.send_message(request)]

        mock_transport.send_message_streaming.assert_called_once()
        assert not mock_transport.send_message.called
        assert len(events) == 1
        response = events[0]
        assert response.task.id == 'task-cfg-s-1'

        params = mock_transport.send_message_streaming.call_args[0][0]
        assert params.configuration.history_length == 0
        assert params.configuration.return_immediately is False
        assert params.configuration.accepted_output_modes == ['text/plain']


class TestFeatureGuard:
    @pytest.mark.asyncio
    @pytest.mark.parametrize('streaming', [False, True])
    @pytest.mark.parametrize(
        'make_request',
        [_request_with_if_generation_match, _request_with_artifact_updates],
        ids=['if_generation_match', 'artifact_updates'],
    )
    async def test_1_0_client_rejects_1_1_features(
        self,
        v1_0_client: BaseClient,
        mock_transport: AsyncMock,
        sample_message: Message,
        make_request,
        streaming: bool,
    ) -> None:
        v1_0_client._config.streaming = streaming

        with pytest.raises(A2AClientError, match='requires A2A 1.1'):
            async for _ in v1_0_client.send_message(
                make_request(sample_message)
            ):
                pass

        mock_transport.send_message.assert_not_called()
        mock_transport.send_message_streaming.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize('streaming', [False, True])
    async def test_rejects_artifact_updates_without_user_artifacts(
        self,
        base_client: BaseClient,
        mock_transport: AsyncMock,
        sample_message: Message,
        streaming: bool,
    ) -> None:
        base_client._config.streaming = streaming

        with pytest.raises(A2AClientError, match='userArtifacts'):
            async for _ in base_client.send_message(
                _request_with_artifact_updates(sample_message)
            ):
                pass

        mock_transport.send_message.assert_not_called()
        mock_transport.send_message_streaming.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize('streaming', [False, True])
    async def test_1_0_client_sends_plain_message(
        self,
        v1_0_client: BaseClient,
        mock_transport: AsyncMock,
        sample_message: Message,
        streaming: bool,
    ) -> None:
        v1_0_client._config.streaming = streaming
        mock_transport.send_message.return_value = SendMessageResponse(
            task=Task(id='task-1')
        )
        mock_transport.send_message_streaming.return_value = _stream_of_task()

        events = [
            event
            async for event in v1_0_client.send_message(
                SendMessageRequest(message=sample_message)
            )
        ]

        assert len(events) == 1
        assert events[0].task.id == 'task-1'
        sent = (
            mock_transport.send_message_streaming
            if streaming
            else mock_transport.send_message
        )
        sent.assert_called_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize('streaming', [False, True])
    async def test_default_client_sends_1_1_features(
        self,
        base_client: BaseClient,
        mock_transport: AsyncMock,
        sample_message: Message,
        streaming: bool,
    ) -> None:
        base_client._config.streaming = streaming
        base_client._card.capabilities.user_artifacts = True
        mock_transport.send_message.return_value = SendMessageResponse(
            task=Task(id='task-1')
        )
        mock_transport.send_message_streaming.return_value = _stream_of_task()
        request = _request_with_if_generation_match(sample_message)
        request.artifact_updates.add(task_id='t')

        events = [event async for event in base_client.send_message(request)]

        assert len(events) == 1
        sent = (
            mock_transport.send_message_streaming
            if streaming
            else mock_transport.send_message
        )
        sent.assert_called_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize('streaming', [False, True])
    async def test_interceptor_not_called_when_guard_raises(
        self,
        sample_agent_card: AgentCard,
        mock_transport: AsyncMock,
        sample_message: Message,
        streaming: bool,
    ) -> None:
        interceptor = AsyncMock(spec=ClientCallInterceptor)
        client = BaseClient(
            card=sample_agent_card,
            config=ClientConfig(streaming=streaming),
            transport=mock_transport,
            interceptors=[interceptor],
            protocol_version='1.0',
        )

        with pytest.raises(A2AClientError):
            async for _ in client.send_message(
                _request_with_if_generation_match(sample_message)
            ):
                pass

        interceptor.before.assert_not_called()
        interceptor.after.assert_not_called()

    @pytest.mark.asyncio
    async def test_1_0_client_get_task_reaches_transport(
        self, v1_0_client: BaseClient, mock_transport: AsyncMock
    ) -> None:
        mock_transport.get_task.return_value = Task(id='task-1')

        task = await v1_0_client.get_task(GetTaskRequest(id='task-1'))

        assert task.id == 'task-1'
        mock_transport.get_task.assert_called_once()

    @pytest.mark.asyncio
    async def test_1_0_client_rejects_current_generation(
        self, v1_0_client: BaseClient, mock_transport: AsyncMock
    ) -> None:
        with pytest.raises(A2AClientError, match='requires A2A 1.1'):
            await v1_0_client.get_task(
                GetTaskRequest(id='task-1', current_generation=3)
            )

        mock_transport.get_task.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ('client_fixture', 'subscribe_kwargs'),
        [
            ('v1_0_client', {}),
            ('base_client', {'last_seen_generation': 3}),
        ],
    )
    async def test_subscribe_allowed_reaches_transport(
        self,
        request: pytest.FixtureRequest,
        mock_transport: AsyncMock,
        client_fixture: str,
        subscribe_kwargs: dict[str, int],
    ) -> None:
        client: BaseClient = request.getfixturevalue(client_fixture)
        mock_transport.subscribe.return_value = _stream_of_task()

        events = [
            event
            async for event in client.subscribe(
                SubscribeToTaskRequest(id='task-1', **subscribe_kwargs)
            )
        ]

        assert len(events) == 1
        assert events[0].task.id == 'task-1'
        mock_transport.subscribe.assert_called_once()

    @pytest.mark.asyncio
    async def test_1_0_client_rejects_last_seen_generation(
        self, v1_0_client: BaseClient, mock_transport: AsyncMock
    ) -> None:
        with pytest.raises(A2AClientError, match='requires A2A 1.1'):
            async for _ in v1_0_client.subscribe(
                SubscribeToTaskRequest(id='task-1', last_seen_generation=3)
            ):
                pass

        mock_transport.subscribe.assert_not_called()

    @pytest.mark.asyncio
    async def test_1_0_client_rejects_push_protocol_version(
        self, v1_0_client: BaseClient, mock_transport: AsyncMock
    ) -> None:
        with pytest.raises(A2AClientError, match='requires A2A 1.1'):
            await v1_0_client.create_task_push_notification_config(
                TaskPushNotificationConfig(
                    task_id='task-1',
                    url='https://example.com/hook',
                    protocol_version='1.1',
                )
            )

        mock_transport.create_task_push_notification_config.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize('method', ['send_message', 'subscribe'])
async def test_stream_skips_unknown_payload(
    base_client: BaseClient,
    mock_transport: AsyncMock,
    sample_message: Message,
    method: str,
) -> None:
    interceptor = AsyncMock(spec=ClientCallInterceptor)
    base_client._interceptors.append(interceptor)
    stream = _open_stream(
        base_client,
        mock_transport,
        method,
        sample_message,
        _stream_with_unknown_payload(),
    )

    events = [event async for event in stream]

    assert [e.WhichOneof('payload') for e in events] == [
        'task',
        'status_update',
    ]
    seen = [
        call.args[0].result.WhichOneof('payload')
        for call in interceptor.after.call_args_list
    ]
    assert seen == ['task', 'status_update']


class _InterruptedStream:
    """A transport stream that pauses at INPUT_REQUIRED, then completes.

    Records whether it was closed and how far it was read.
    """

    def __init__(self, state: TaskState.ValueType) -> None:
        self.closed = False
        self.read_past_interrupt = False
        self._state = state

    async def stream(self, *args, **kwargs):
        try:
            yield StreamResponse(
                task=Task(
                    id='task-1',
                    status=TaskStatus(state=TaskState.TASK_STATE_SUBMITTED),
                )
            )
            yield StreamResponse(
                status_update=TaskStatusUpdateEvent(
                    task_id='task-1', status=TaskStatus(state=self._state)
                )
            )
            self.read_past_interrupt = True
            yield StreamResponse(
                status_update=TaskStatusUpdateEvent(
                    task_id='task-1',
                    status=TaskStatus(state=TaskState.TASK_STATE_COMPLETED),
                )
            )
        finally:
            self.closed = True


def _states(events: list[StreamResponse]) -> list[TaskState.ValueType]:
    return [
        e.task.status.state
        if e.HasField('task')
        else e.status_update.status.state
        for e in events
    ]


class TestStopOnInterrupted:
    @pytest.mark.asyncio
    @pytest.mark.parametrize('method', ['send_message', 'subscribe'])
    @pytest.mark.parametrize(
        'state',
        [
            TaskState.TASK_STATE_INPUT_REQUIRED,
            TaskState.TASK_STATE_AUTH_REQUIRED,
        ],
    )
    async def test_stream_ends_after_the_interrupted_event(
        self,
        base_client: BaseClient,
        sample_message: Message,
        mock_transport: AsyncMock,
        method: str,
        state: TaskState.ValueType,
    ) -> None:
        base_client._config.stop_on_interrupted = True
        source = _InterruptedStream(state)
        stream = _open_stream(
            base_client, mock_transport, method, sample_message, source.stream()
        )

        events = [event async for event in stream]

        assert _states(events) == [TaskState.TASK_STATE_SUBMITTED, state]
        assert source.closed
        assert not source.read_past_interrupt

    @pytest.mark.asyncio
    async def test_stream_goes_on_by_default(
        self,
        base_client: BaseClient,
        sample_message: Message,
        mock_transport: AsyncMock,
    ) -> None:
        source = _InterruptedStream(TaskState.TASK_STATE_INPUT_REQUIRED)
        stream = _open_stream(
            base_client,
            mock_transport,
            'send_message',
            sample_message,
            source.stream(),
        )

        events = [event async for event in stream]

        assert _states(events) == [
            TaskState.TASK_STATE_SUBMITTED,
            TaskState.TASK_STATE_INPUT_REQUIRED,
            TaskState.TASK_STATE_COMPLETED,
        ]

    @pytest.mark.asyncio
    @pytest.mark.parametrize('method', ['send_message', 'subscribe'])
    async def test_closing_stream_early_closes_transport_stream(
        self,
        base_client: BaseClient,
        sample_message: Message,
        mock_transport: AsyncMock,
        method: str,
    ) -> None:
        source = _InterruptedStream(TaskState.TASK_STATE_INPUT_REQUIRED)
        stream = _open_stream(
            base_client, mock_transport, method, sample_message, source.stream()
        )

        await anext(stream)
        assert not source.closed
        await stream.aclose()  # type: ignore[attr-defined]
        assert source.closed
        assert not source.read_past_interrupt
