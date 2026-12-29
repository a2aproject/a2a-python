from collections.abc import AsyncIterator
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from a2a.client.base_client import BaseClient
from a2a.client.client import ClientConfig
from a2a.client.transports.base import ClientTransport
from a2a.types.a2a_pb2 import (
    AgentCapabilities,
    AgentCard,
    AgentInterface,
    GetTaskRequest,
    ListTasksRequest,
    ListTasksResponse,
    Message,
    Part,
    Role,
    SendMessageConfiguration,
    SendMessageRequest,
    SendMessageResponse,
    StreamResponse,
    Task,
    TaskArtifactUpdateEvent,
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
    async def test_get_task_warns_without_rejecting_incomplete_task(
        self,
        base_client: BaseClient,
        mock_transport: AsyncMock,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        task = Task(id='t')
        mock_transport.get_task.return_value = task

        assert await base_client.get_task(GetTaskRequest(id='t')) is task
        assert 'get_task' in caplog.text
        assert 'REQUIRED fields missing or empty: status.' in caplog.text

    @pytest.mark.asyncio
    async def test_send_message_warns_for_missing_task_id_without_streaming(
        self,
        base_client: BaseClient,
        mock_transport: AsyncMock,
        sample_message: Message,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        base_client._config.streaming = False
        task = Task(status=TaskStatus(state=TaskState.TASK_STATE_WORKING))
        mock_transport.send_message.return_value = SendMessageResponse(
            task=task
        )

        request = SendMessageRequest(message=sample_message)
        [event] = [e async for e in base_client.send_message(request)]

        assert event.task == task
        assert 'task.id' in caplog.text

    @pytest.mark.asyncio
    async def test_send_message_warns_for_incomplete_stream_events(
        self,
        base_client: BaseClient,
        mock_transport: AsyncMock,
        sample_message: Message,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        events = [
            StreamResponse(
                status_update=TaskStatusUpdateEvent(task_id='t', context_id='c')
            ),
            StreamResponse(
                artifact_update=TaskArtifactUpdateEvent(
                    task_id='t', context_id='c'
                )
            ),
            StreamResponse(message=Message(message_id='m')),
        ]

        async def stream() -> AsyncIterator[StreamResponse]:
            for event in events:
                yield event

        mock_transport.send_message_streaming.return_value = stream()
        request = SendMessageRequest(message=sample_message)
        assert [
            event async for event in base_client.send_message(request)
        ] == events
        assert 'status_update.status' in caplog.text
        assert 'artifact_update.artifact' in caplog.text
        assert 'message.role' in caplog.text
        assert 'message.parts' in caplog.text

    @pytest.mark.asyncio
    async def test_empty_list_tasks_page_does_not_warn(
        self,
        base_client: BaseClient,
        mock_transport: AsyncMock,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        page = ListTasksResponse(page_size=10)
        mock_transport.list_tasks.return_value = page

        assert await base_client.list_tasks(ListTasksRequest()) is page
        assert 'REQUIRED fields' not in caplog.text

    @pytest.mark.asyncio
    async def test_send_message_streaming(
        self,
        base_client: BaseClient,
        mock_transport: MagicMock,
        sample_message: Message,
        caplog: pytest.LogCaptureFixture,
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
        assert 'REQUIRED fields' not in caplog.text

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
