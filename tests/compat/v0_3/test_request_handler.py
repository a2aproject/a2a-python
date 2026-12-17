import asyncio

from unittest.mock import AsyncMock, MagicMock

import pytest

from a2a.auth.user import UnauthenticatedUser
from a2a.compat.v0_3 import types as types_v03
from a2a.compat.v0_3.request_handler import RequestHandler03
from a2a.helpers.proto_helpers import new_task_from_user_message
from a2a.server.agent_execution import AgentExecutor
from a2a.server.context import ServerCallContext
from a2a.server.request_handlers import DefaultRequestHandlerV2
from a2a.server.request_handlers.request_handler import RequestHandler
from a2a.server.tasks import (
    InMemoryPushNotificationConfigStore,
    TaskStore,
    TaskUpdater,
)
from a2a.types.a2a_pb2 import (
    AgentCapabilities,
    AgentCard,
    AgentInterface,
    ListTaskPushNotificationConfigsResponse as V10ListPushConfigsResp,
    Message as V10Message,
    Part as V10Part,
    SendMessageRequest as V10SendMessageRequest,
    Task as V10Task,
    TaskPushNotificationConfig as V10PushConfig,
    TaskState as V10TaskState,
    TaskStatus as V10TaskStatus,
)
from a2a.utils.errors import TaskNotFoundError


@pytest.fixture
def mock_core_handler():
    handler = AsyncMock(spec=RequestHandler)

    handler.agent_card = AgentCard(
        capabilities=AgentCapabilities(
            streaming=True,
            push_notifications=True,
            extended_agent_card=True,
        )
    )
    return handler


@pytest.fixture
def v03_handler(mock_core_handler):
    return RequestHandler03(request_handler=mock_core_handler)


@pytest.fixture
def mock_context():
    return MagicMock(spec=ServerCallContext)


@pytest.mark.anyio
async def test_on_message_send_returns_message(
    v03_handler, mock_core_handler, mock_context
):
    v03_req = types_v03.SendMessageRequest(
        id='req-1',
        method='message/send',
        params=types_v03.MessageSendParams(
            message=types_v03.Message(
                message_id='msg-1',
                role='user',
                parts=[types_v03.TextPart(text='Hello')],
            )
        ),
    )

    mock_core_handler.on_message_send.return_value = V10Message(
        message_id='msg-2', role=2, parts=[V10Part(text='Hi there')]
    )

    result = await v03_handler.on_message_send(v03_req, mock_context)

    assert isinstance(result, types_v03.Message)
    assert result.message_id == 'msg-2'
    assert result.role == 'agent'
    assert len(result.parts) == 1
    assert result.parts[0].root.text == 'Hi there'


@pytest.mark.anyio
async def test_on_message_send_returns_task(
    v03_handler, mock_core_handler, mock_context
):
    v03_req = types_v03.SendMessageRequest(
        id='req-1',
        method='message/send',
        params=types_v03.MessageSendParams(
            message=types_v03.Message(
                message_id='msg-1',
                role='user',
                parts=[types_v03.TextPart(text='Hello')],
            )
        ),
    )

    mock_core_handler.on_message_send.return_value = V10Task(
        id='task-1',
        context_id='ctx-1',
        status=V10TaskStatus(state=V10TaskState.TASK_STATE_WORKING),
    )

    result = await v03_handler.on_message_send(v03_req, mock_context)

    assert isinstance(result, types_v03.Task)
    assert result.id == 'task-1'
    assert result.context_id == 'ctx-1'
    assert result.status.state == 'working'


@pytest.mark.anyio
async def test_on_message_send_stream(
    v03_handler, mock_core_handler, mock_context
):
    v03_req = types_v03.SendMessageRequest(
        id='req-1',
        method='message/send',
        params=types_v03.MessageSendParams(
            message=types_v03.Message(
                message_id='msg-1',
                role='user',
                parts=[types_v03.TextPart(text='Hello')],
            )
        ),
    )

    async def mock_stream(*args, **kwargs):
        yield V10Message(
            message_id='msg-2',
            role=2,
            parts=[V10Part(text='Chunk 1')],
        )
        yield V10Message(
            message_id='msg-2',
            role=2,
            parts=[V10Part(text='Chunk 2')],
        )

    mock_core_handler.on_message_send_stream.side_effect = mock_stream

    results = [
        chunk
        async for chunk in v03_handler.on_message_send_stream(
            v03_req, mock_context
        )
    ]

    assert len(results) == 2
    assert all(
        isinstance(r, types_v03.SendStreamingMessageSuccessResponse)
        for r in results
    )
    assert results[0].result.parts[0].root.text == 'Chunk 1'
    assert results[1].result.parts[0].root.text == 'Chunk 2'


@pytest.mark.anyio
async def test_on_cancel_task(v03_handler, mock_core_handler, mock_context):
    v03_req = types_v03.CancelTaskRequest(
        id='req-1',
        method='tasks/cancel',
        params=types_v03.TaskIdParams(id='task-1'),
    )

    mock_core_handler.on_cancel_task.return_value = V10Task(
        id='task-1',
        status=V10TaskStatus(state=V10TaskState.TASK_STATE_CANCELED),
    )

    result = await v03_handler.on_cancel_task(v03_req, mock_context)

    assert isinstance(result, types_v03.Task)
    assert result.id == 'task-1'
    assert result.status.state == 'canceled'


@pytest.mark.anyio
async def test_on_cancel_task_not_found(
    v03_handler, mock_core_handler, mock_context
):
    v03_req = types_v03.CancelTaskRequest(
        id='req-1',
        method='tasks/cancel',
        params=types_v03.TaskIdParams(id='task-1'),
    )

    mock_core_handler.on_cancel_task.return_value = None

    with pytest.raises(TaskNotFoundError):
        await v03_handler.on_cancel_task(v03_req, mock_context)


@pytest.mark.anyio
async def test_on_subscribe_to_task(
    v03_handler, mock_core_handler, mock_context
):
    v03_req = types_v03.TaskResubscriptionRequest(
        id='req-1',
        method='tasks/resubscribe',
        params=types_v03.TaskIdParams(id='task-1'),
    )

    async def mock_stream(*args, **kwargs):
        yield V10Message(
            message_id='msg-2',
            role=2,
            parts=[V10Part(text='Update 1')],
        )

    mock_core_handler.on_subscribe_to_task.side_effect = mock_stream

    results = [
        chunk
        async for chunk in v03_handler.on_subscribe_to_task(
            v03_req, mock_context
        )
    ]

    assert len(results) == 1
    assert results[0].result.parts[0].root.text == 'Update 1'


@pytest.mark.anyio
async def test_on_get_task_push_notification_config(
    v03_handler, mock_core_handler, mock_context
):
    v03_req = types_v03.GetTaskPushNotificationConfigRequest(
        id='req-1',
        method='tasks/pushNotificationConfig/get',
        params=types_v03.GetTaskPushNotificationConfigParams(
            id='task-1', push_notification_config_id='push-1'
        ),
    )

    mock_core_handler.on_get_task_push_notification_config.return_value = (
        V10PushConfig(id='push-1', url='http://example.com')
    )

    result = await v03_handler.on_get_task_push_notification_config(
        v03_req, mock_context
    )

    assert isinstance(result, types_v03.TaskPushNotificationConfig)
    assert result.push_notification_config.id == 'push-1'
    assert result.push_notification_config.url == 'http://example.com'


@pytest.fixture
def v03_handler_with_push_store():
    task_store = AsyncMock(spec=TaskStore)
    task_store.get.return_value = V10Task(id='task-1', context_id='ctx-1')
    core_handler = DefaultRequestHandlerV2(
        agent_executor=MagicMock(spec=AgentExecutor),
        task_store=task_store,
        push_config_store=InMemoryPushNotificationConfigStore(),
        agent_card=AgentCard(
            capabilities=AgentCapabilities(push_notifications=True)
        ),
    )
    return RequestHandler03(request_handler=core_handler)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ('config_ids', 'expected_id'),
    [
        ([None], 'task-1'),
        (['cfg-1'], 'cfg-1'),
        (['cfg-1', None], 'task-1'),
    ],
)
async def test_on_get_task_push_notification_config_by_task_id(
    v03_handler_with_push_store, config_ids, expected_id
):
    """Without a config id, prefer the config stored under the task id."""
    context = ServerCallContext(user=UnauthenticatedUser())
    for config_id in config_ids:
        await v03_handler_with_push_store.on_create_task_push_notification_config(
            types_v03.SetTaskPushNotificationConfigRequest(
                id='req-1',
                method='tasks/pushNotificationConfig/set',
                params=types_v03.TaskPushNotificationConfig(
                    task_id='task-1',
                    push_notification_config=types_v03.PushNotificationConfig(
                        id=config_id, url='http://example.com'
                    ),
                ),
            ),
            context,
        )

    result = (
        await v03_handler_with_push_store.on_get_task_push_notification_config(
            types_v03.GetTaskPushNotificationConfigRequest(
                id='req-2',
                method='tasks/pushNotificationConfig/get',
                params=types_v03.TaskIdParams(id='task-1'),
            ),
            context,
        )
    )

    assert result.push_notification_config.id == expected_id


@pytest.mark.anyio
async def test_on_get_task_push_notification_config_by_task_id_none_set(
    v03_handler_with_push_store,
):
    with pytest.raises(TaskNotFoundError):
        await v03_handler_with_push_store.on_get_task_push_notification_config(
            types_v03.GetTaskPushNotificationConfigRequest(
                id='req-1',
                method='tasks/pushNotificationConfig/get',
                params=types_v03.TaskIdParams(id='task-1'),
            ),
            ServerCallContext(user=UnauthenticatedUser()),
        )


@pytest.mark.anyio
async def test_on_create_task_push_notification_config(
    v03_handler, mock_core_handler, mock_context
):
    v03_req = types_v03.SetTaskPushNotificationConfigRequest(
        id='req-1',
        method='tasks/pushNotificationConfig/set',
        params=types_v03.TaskPushNotificationConfig(
            task_id='task-1',
            push_notification_config=types_v03.PushNotificationConfig(
                url='http://example.com'
            ),
        ),
    )

    mock_core_handler.on_create_task_push_notification_config.return_value = (
        V10PushConfig(id='push-1', url='http://example.com')
    )

    result = await v03_handler.on_create_task_push_notification_config(
        v03_req, mock_context
    )

    assert isinstance(result, types_v03.TaskPushNotificationConfig)
    assert result.push_notification_config.id == 'push-1'
    assert result.push_notification_config.url == 'http://example.com'


@pytest.mark.anyio
async def test_on_get_task(v03_handler, mock_core_handler, mock_context):
    v03_req = types_v03.GetTaskRequest(
        id='req-1',
        method='tasks/get',
        params=types_v03.TaskQueryParams(id='task-1'),
    )

    mock_core_handler.on_get_task.return_value = V10Task(
        id='task-1', status=V10TaskStatus(state=V10TaskState.TASK_STATE_WORKING)
    )

    result = await v03_handler.on_get_task(v03_req, mock_context)

    assert isinstance(result, types_v03.Task)
    assert result.id == 'task-1'
    assert result.status.state == 'working'


@pytest.mark.anyio
async def test_on_get_task_not_found(
    v03_handler, mock_core_handler, mock_context
):
    v03_req = types_v03.GetTaskRequest(
        id='req-1',
        method='tasks/get',
        params=types_v03.TaskQueryParams(id='task-1'),
    )

    mock_core_handler.on_get_task.return_value = None

    with pytest.raises(TaskNotFoundError):
        await v03_handler.on_get_task(v03_req, mock_context)


@pytest.mark.anyio
async def test_on_list_task_push_notification_configs(
    v03_handler, mock_core_handler, mock_context
):
    v03_req = types_v03.ListTaskPushNotificationConfigRequest(
        id='req-1',
        method='tasks/pushNotificationConfig/list',
        params=types_v03.ListTaskPushNotificationConfigParams(id='task-1'),
    )

    mock_core_handler.on_list_task_push_notification_configs.return_value = (
        V10ListPushConfigsResp(
            configs=[
                V10PushConfig(id='push-1', url='http://example1.com'),
                V10PushConfig(id='push-2', url='http://example2.com'),
            ]
        )
    )

    result = await v03_handler.on_list_task_push_notification_configs(
        v03_req, mock_context
    )

    assert isinstance(result, list)
    assert len(result) == 2
    assert result[0].push_notification_config.id == 'push-1'
    assert result[1].push_notification_config.id == 'push-2'


@pytest.mark.anyio
async def test_on_delete_task_push_notification_config(
    v03_handler, mock_core_handler, mock_context
):
    v03_req = types_v03.DeleteTaskPushNotificationConfigRequest(
        id='req-1',
        method='tasks/pushNotificationConfig/delete',
        params=types_v03.DeleteTaskPushNotificationConfigParams(
            id='task-1', push_notification_config_id='push-1'
        ),
    )

    mock_core_handler.on_delete_task_push_notification_config.return_value = (
        None
    )

    result = await v03_handler.on_delete_task_push_notification_config(
        v03_req, mock_context
    )

    assert result is None
    mock_core_handler.on_delete_task_push_notification_config.assert_called_once()


@pytest.mark.anyio
async def test_on_get_extended_agent_card_success(
    v03_handler, mock_core_handler, mock_context
):
    v03_req = types_v03.GetAuthenticatedExtendedCardRequest(id=0)

    mock_core_handler.on_get_extended_agent_card.return_value = AgentCard(
        name='Extended Agent',
        description='An extended test agent',
        version='1.0.0',
        supported_interfaces=[
            AgentInterface(
                url='http://jsonrpc.v03.com',
                protocol_version='0.3',
            )
        ],
        capabilities=AgentCapabilities(
            streaming=True,
            push_notifications=True,
            extended_agent_card=True,
        ),
    )

    result = await v03_handler.on_get_extended_agent_card(v03_req, mock_context)

    assert isinstance(result, types_v03.AgentCard)
    assert result.name == 'Extended Agent'
    assert result.capabilities.streaming is True
    assert result.capabilities.push_notifications is True
    mock_core_handler.on_get_extended_agent_card.assert_called_once()


class _FollowUpGatedAgent(AgentExecutor):
    """Asks for input on a new task; a follow-up waits for `gate`."""

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.gate = asyncio.Event()

    async def execute(self, context, event_queue) -> None:
        task = context.current_task
        if task is None:
            task = new_task_from_user_message(context.message)
            await event_queue.enqueue_event(task)
            await TaskUpdater(
                event_queue, task.id, task.context_id
            ).requires_input()
            return
        updater = TaskUpdater(event_queue, task.id, task.context_id)
        await updater.start_work()
        self.started.set()
        await self.gate.wait()
        await updater.complete()

    async def cancel(self, context, event_queue) -> None:
        pass


def _v03_contexts() -> dict[str, ServerCallContext]:
    """Contexts as each 0.3 adapter builds them for a request."""
    import a2a.server.routes  # noqa: F401  # Loads the adapters in order.

    from a2a.compat.v0_3.context_builders import (
        V03GrpcServerCallContextBuilder,
    )
    from a2a.compat.v0_3.jsonrpc_adapter import JSONRPC03Adapter
    from a2a.compat.v0_3.rest_adapter import REST03Adapter
    from a2a.server.request_handlers.grpc_handler import (
        DefaultGrpcServerCallContextBuilder,
    )
    from starlette.datastructures import Headers

    handler = MagicMock(spec=RequestHandler)
    request = MagicMock()
    request.scope = {}
    request.path_params = {}
    request.headers = Headers({})
    grpc_context = MagicMock()
    grpc_context.invocation_metadata.return_value = None
    return {
        'jsonrpc': JSONRPC03Adapter(handler)._build_call_context(request),
        'rest': REST03Adapter(handler)._build_call_context(request),
        'grpc': V03GrpcServerCallContextBuilder(
            DefaultGrpcServerCallContextBuilder()
        ).build(grpc_context),
    }


@pytest.mark.asyncio
@pytest.mark.timeout(10)
@pytest.mark.parametrize('adapter', ['jsonrpc', 'rest', 'grpc'])
async def test_v03_streams_never_receive_message_updates(adapter: str) -> None:
    """A message added during a turn does not reach a 0.3 stream."""
    from a2a.server.tasks import InMemoryTaskStore

    context = _v03_contexts()[adapter]
    assert context.protocol_version == '0.3'
    agent = _FollowUpGatedAgent()
    core = DefaultRequestHandlerV2(
        agent_executor=agent,
        task_store=InMemoryTaskStore(),
        agent_card=AgentCard(capabilities=AgentCapabilities(streaming=True)),
    )
    handler = RequestHandler03(request_handler=core)
    try:
        task = await core.on_message_send(
            V10SendMessageRequest(
                message=V10Message(
                    message_id='m-1', role=1, parts=[V10Part(text='start')]
                )
            ),
            context,
        )
        assert isinstance(task, V10Task)
        follow_up = types_v03.SendStreamingMessageRequest(
            id='req-1',
            params=types_v03.MessageSendParams(
                message=types_v03.Message(
                    message_id='m-2',
                    role='user',
                    parts=[types_v03.TextPart(text='next')],
                    task_id=task.id,
                    context_id=task.context_id,
                )
            ),
        )
        stream = handler.on_message_send_stream(follow_up, context)
        streamed = [await anext(stream)]
        await asyncio.wait_for(agent.started.wait(), timeout=5)
        subscription = handler.on_subscribe_to_task(
            types_v03.TaskResubscriptionRequest(
                id='req-2', params=types_v03.TaskIdParams(id=task.id)
            ),
            context,
        )
        subscribed = [await anext(subscription)]
        # Saved while the turn runs: a TaskMessageUpdateEvent on 1.1.
        second = asyncio.create_task(
            core.on_message_send(
                V10SendMessageRequest(
                    message=V10Message(
                        message_id='m-3',
                        role=1,
                        parts=[V10Part(text='later')],
                        task_id=task.id,
                        context_id=task.context_id,
                    )
                ),
                context,
            )
        )
        while True:
            stored = await core.task_store.get(task.id, context)
            if stored is not None and len(stored.history) >= 3:
                break
            await asyncio.sleep(0.01)

        async def rest(agen, into: list) -> None:  # noqa: ANN001
            async for event in agen:
                into.append(event)
                if getattr(event.result, 'final', False):
                    return

        readers = asyncio.gather(
            rest(stream, streamed), rest(subscription, subscribed)
        )
        agent.gate.set()
        await asyncio.wait_for(readers, timeout=5)
        await stream.aclose()
        await subscription.aclose()
        second.cancel()
        await asyncio.gather(second, return_exceptions=True)
    finally:
        await core.aclose()

    for events in (streamed, subscribed):
        assert all(
            isinstance(e, types_v03.SendStreamingMessageSuccessResponse)
            for e in events
        )
        assert isinstance(events[-1].result, types_v03.TaskStatusUpdateEvent)
        assert events[-1].result.status.state == 'completed'
