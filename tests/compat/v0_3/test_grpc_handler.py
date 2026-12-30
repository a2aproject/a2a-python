from unittest.mock import ANY, AsyncMock, MagicMock

import grpc
import grpc.aio
import pytest

from a2a.compat.v0_3 import (
    a2a_v0_3_pb2,
    grpc_handler as compat_grpc_handler,
)
from a2a.server.request_handlers import RequestHandler
from a2a.types import a2a_pb2
from a2a.utils.errors import InvalidParamsError


@pytest.fixture
def mock_request_handler() -> AsyncMock:
    return AsyncMock(spec=RequestHandler)


@pytest.fixture
def mock_grpc_context() -> AsyncMock:
    context = AsyncMock(spec=grpc.aio.ServicerContext)
    context.abort = AsyncMock()
    context.set_trailing_metadata = MagicMock()
    context.invocation_metadata = MagicMock(return_value=grpc.aio.Metadata())
    return context


@pytest.fixture
def sample_agent_card() -> a2a_pb2.AgentCard:
    return a2a_pb2.AgentCard(
        name='Test Agent',
        description='A test agent',
        version='1.0.0',
        capabilities=a2a_pb2.AgentCapabilities(
            streaming=True,
            push_notifications=True,
            extended_agent_card=True,
        ),
        supported_interfaces=[
            a2a_pb2.AgentInterface(
                url='http://jsonrpc.v03.com',
                protocol_binding='JSONRPC',
                protocol_version='0.3',
            ),
        ],
    )


@pytest.fixture
def handler(
    mock_request_handler: AsyncMock, sample_agent_card: a2a_pb2.AgentCard
) -> compat_grpc_handler.CompatGrpcHandler:
    return compat_grpc_handler.CompatGrpcHandler(
        request_handler=mock_request_handler,
    )


@pytest.mark.asyncio
async def test_send_message_success_task(
    handler: compat_grpc_handler.CompatGrpcHandler,
    mock_request_handler: AsyncMock,
    mock_grpc_context: AsyncMock,
) -> None:
    request = a2a_v0_3_pb2.SendMessageRequest(
        request=a2a_v0_3_pb2.Message(
            message_id='msg-1', role=a2a_v0_3_pb2.Role.ROLE_USER
        )
    )
    mock_request_handler.on_message_send.return_value = a2a_pb2.Task(
        id='task-1', context_id='ctx-1'
    )

    response = await handler.SendMessage(request, mock_grpc_context)

    expected_req = a2a_pb2.SendMessageRequest(
        message=a2a_pb2.Message(
            message_id='msg-1', role=a2a_pb2.Role.ROLE_USER
        ),
    )
    mock_request_handler.on_message_send.assert_called_once_with(
        expected_req, ANY
    )

    expected_res = a2a_v0_3_pb2.SendMessageResponse(
        task=a2a_v0_3_pb2.Task(
            id='task-1', context_id='ctx-1', status=a2a_v0_3_pb2.TaskStatus()
        )
    )
    assert response == expected_res


@pytest.mark.asyncio
async def test_send_message_success_message(
    handler: compat_grpc_handler.CompatGrpcHandler,
    mock_request_handler: AsyncMock,
    mock_grpc_context: AsyncMock,
) -> None:
    request = a2a_v0_3_pb2.SendMessageRequest(
        request=a2a_v0_3_pb2.Message(
            message_id='msg-1', role=a2a_v0_3_pb2.Role.ROLE_USER
        )
    )
    mock_request_handler.on_message_send.return_value = a2a_pb2.Message(
        message_id='msg-2', role=a2a_pb2.Role.ROLE_AGENT
    )

    response = await handler.SendMessage(request, mock_grpc_context)

    expected_req = a2a_pb2.SendMessageRequest(
        message=a2a_pb2.Message(
            message_id='msg-1', role=a2a_pb2.Role.ROLE_USER
        ),
    )
    mock_request_handler.on_message_send.assert_called_once_with(
        expected_req, ANY
    )

    expected_res = a2a_v0_3_pb2.SendMessageResponse(
        msg=a2a_v0_3_pb2.Message(
            message_id='msg-2', role=a2a_v0_3_pb2.Role.ROLE_AGENT
        )
    )
    assert response == expected_res


@pytest.mark.asyncio
async def test_send_streaming_message_success(
    handler: compat_grpc_handler.CompatGrpcHandler,
    mock_request_handler: AsyncMock,
    mock_grpc_context: AsyncMock,
) -> None:
    async def mock_stream(*args, **kwargs):
        yield a2a_pb2.Task(id='task-1', context_id='ctx-1')
        yield a2a_pb2.Message(message_id='msg-2', role=a2a_pb2.Role.ROLE_AGENT)
        yield a2a_pb2.TaskStatusUpdateEvent(
            task_id='task-1',
            context_id='ctx-1',
            status=a2a_pb2.TaskStatus(
                state=a2a_pb2.TaskState.TASK_STATE_WORKING
            ),
        )
        yield a2a_pb2.TaskArtifactUpdateEvent(
            task_id='task-1',
            context_id='ctx-1',
            artifact=a2a_pb2.Artifact(artifact_id='art-1'),
        )

    mock_request_handler.on_message_send_stream.side_effect = mock_stream
    request = a2a_v0_3_pb2.SendMessageRequest(
        request=a2a_v0_3_pb2.Message(
            message_id='msg-1', role=a2a_v0_3_pb2.Role.ROLE_USER
        )
    )

    responses = []
    async for res in handler.SendStreamingMessage(request, mock_grpc_context):
        responses.append(res)

    expected_req = a2a_pb2.SendMessageRequest(
        message=a2a_pb2.Message(
            message_id='msg-1', role=a2a_pb2.Role.ROLE_USER
        ),
    )
    mock_request_handler.on_message_send_stream.assert_called_once_with(
        expected_req, ANY
    )

    expected_responses = [
        a2a_v0_3_pb2.StreamResponse(
            task=a2a_v0_3_pb2.Task(
                id='task-1',
                context_id='ctx-1',
                status=a2a_v0_3_pb2.TaskStatus(),
            )
        ),
        a2a_v0_3_pb2.StreamResponse(
            msg=a2a_v0_3_pb2.Message(
                message_id='msg-2', role=a2a_v0_3_pb2.Role.ROLE_AGENT
            )
        ),
        a2a_v0_3_pb2.StreamResponse(
            status_update=a2a_v0_3_pb2.TaskStatusUpdateEvent(
                task_id='task-1',
                context_id='ctx-1',
                status=a2a_v0_3_pb2.TaskStatus(
                    state=a2a_v0_3_pb2.TaskState.TASK_STATE_WORKING
                ),
            )
        ),
        a2a_v0_3_pb2.StreamResponse(
            artifact_update=a2a_v0_3_pb2.TaskArtifactUpdateEvent(
                task_id='task-1',
                context_id='ctx-1',
                artifact=a2a_v0_3_pb2.Artifact(artifact_id='art-1'),
            )
        ),
    ]
    assert responses == expected_responses


@pytest.mark.asyncio
async def test_get_task_success(
    handler: compat_grpc_handler.CompatGrpcHandler,
    mock_request_handler: AsyncMock,
    mock_grpc_context: AsyncMock,
) -> None:
    request = a2a_v0_3_pb2.GetTaskRequest(name='tasks/task-1')
    mock_request_handler.on_get_task.return_value = a2a_pb2.Task(
        id='task-1', context_id='ctx-1'
    )

    response = await handler.GetTask(request, mock_grpc_context)

    expected_req = a2a_pb2.GetTaskRequest(id='task-1')
    mock_request_handler.on_get_task.assert_called_once_with(expected_req, ANY)

    expected_res = a2a_v0_3_pb2.Task(
        id='task-1', context_id='ctx-1', status=a2a_v0_3_pb2.TaskStatus()
    )
    assert response == expected_res


@pytest.mark.asyncio
async def test_get_task_not_found(
    handler: compat_grpc_handler.CompatGrpcHandler,
    mock_request_handler: AsyncMock,
    mock_grpc_context: AsyncMock,
) -> None:
    request = a2a_v0_3_pb2.GetTaskRequest(name='tasks/task-1')
    mock_request_handler.on_get_task.return_value = None

    await handler.GetTask(request, mock_grpc_context)

    expected_req = a2a_pb2.GetTaskRequest(id='task-1')
    mock_request_handler.on_get_task.assert_called_once_with(expected_req, ANY)
    mock_grpc_context.abort.assert_called()
    assert mock_grpc_context.abort.call_args[0][0] == grpc.StatusCode.NOT_FOUND


@pytest.mark.asyncio
async def test_cancel_task_rejects_extra_path_segment(
    handler: compat_grpc_handler.CompatGrpcHandler,
    mock_request_handler: AsyncMock,
    mock_grpc_context: AsyncMock,
) -> None:
    request = a2a_v0_3_pb2.CancelTaskRequest(name='tasks/task-1/extra')
    mock_request_handler.on_cancel_task.return_value = a2a_pb2.Task(
        id='task-1', context_id='ctx-1'
    )

    await handler.CancelTask(request, mock_grpc_context)

    mock_request_handler.on_cancel_task.assert_not_called()
    mock_grpc_context.abort.assert_awaited_once_with(
        grpc.StatusCode.INVALID_ARGUMENT, ANY
    )


@pytest.mark.asyncio
async def test_cancel_task_success(
    handler: compat_grpc_handler.CompatGrpcHandler,
    mock_request_handler: AsyncMock,
    mock_grpc_context: AsyncMock,
) -> None:
    request = a2a_v0_3_pb2.CancelTaskRequest(name='tasks/task-1')
    mock_request_handler.on_cancel_task.return_value = a2a_pb2.Task(
        id='task-1', context_id='ctx-1'
    )

    response = await handler.CancelTask(request, mock_grpc_context)

    expected_req = a2a_pb2.CancelTaskRequest(id='task-1')
    mock_request_handler.on_cancel_task.assert_called_once_with(
        expected_req, ANY
    )

    expected_res = a2a_v0_3_pb2.Task(
        id='task-1', context_id='ctx-1', status=a2a_v0_3_pb2.TaskStatus()
    )
    assert response == expected_res


@pytest.mark.asyncio
async def test_task_subscription_success(
    handler: compat_grpc_handler.CompatGrpcHandler,
    mock_request_handler: AsyncMock,
    mock_grpc_context: AsyncMock,
) -> None:
    async def mock_stream(*args, **kwargs):
        yield a2a_pb2.TaskStatusUpdateEvent(
            task_id='task-1',
            context_id='ctx-1',
            status=a2a_pb2.TaskStatus(
                state=a2a_pb2.TaskState.TASK_STATE_WORKING
            ),
        )

    mock_request_handler.on_subscribe_to_task.side_effect = mock_stream
    request = a2a_v0_3_pb2.TaskSubscriptionRequest(name='tasks/task-1')

    responses = []
    async for res in handler.TaskSubscription(request, mock_grpc_context):
        responses.append(res)

    expected_req = a2a_pb2.SubscribeToTaskRequest(id='task-1')
    mock_request_handler.on_subscribe_to_task.assert_called_once_with(
        expected_req, ANY
    )

    expected_responses = [
        a2a_v0_3_pb2.StreamResponse(
            status_update=a2a_v0_3_pb2.TaskStatusUpdateEvent(
                task_id='task-1',
                context_id='ctx-1',
                status=a2a_v0_3_pb2.TaskStatus(
                    state=a2a_v0_3_pb2.TaskState.TASK_STATE_WORKING
                ),
            )
        )
    ]
    assert responses == expected_responses


@pytest.mark.asyncio
async def test_create_push_config_rejects_config_name_as_parent(
    handler: compat_grpc_handler.CompatGrpcHandler,
    mock_request_handler: AsyncMock,
    mock_grpc_context: AsyncMock,
) -> None:
    request = a2a_v0_3_pb2.CreateTaskPushNotificationConfigRequest(
        parent='tasks/task-1/pushNotificationConfigs/cfg-1',
        config=a2a_v0_3_pb2.TaskPushNotificationConfig(
            push_notification_config=a2a_v0_3_pb2.PushNotificationConfig(
                url='http://example.com'
            )
        ),
    )

    await handler.CreateTaskPushNotificationConfig(request, mock_grpc_context)

    mock_request_handler.on_create_task_push_notification_config.assert_not_called()
    mock_grpc_context.abort.assert_awaited_once_with(
        grpc.StatusCode.INVALID_ARGUMENT, ANY
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'parent', ['tasks/task-1', 'tasks/task-1/pushNotificationConfigs']
)
async def test_create_push_config_success(
    handler: compat_grpc_handler.CompatGrpcHandler,
    mock_request_handler: AsyncMock,
    mock_grpc_context: AsyncMock,
    parent: str,
) -> None:
    request = a2a_v0_3_pb2.CreateTaskPushNotificationConfigRequest(
        parent=parent,
        config=a2a_v0_3_pb2.TaskPushNotificationConfig(
            push_notification_config=a2a_v0_3_pb2.PushNotificationConfig(
                url='http://example.com'
            )
        ),
    )
    mock_request_handler.on_create_task_push_notification_config.return_value = a2a_pb2.TaskPushNotificationConfig(
        task_id='task-1',
        url='http://example.com',
        id='cfg-1',
    )

    response = await handler.CreateTaskPushNotificationConfig(
        request, mock_grpc_context
    )

    expected_req = a2a_pb2.TaskPushNotificationConfig(
        task_id='task-1',
        url='http://example.com',
    )
    mock_request_handler.on_create_task_push_notification_config.assert_called_once_with(
        expected_req, ANY
    )

    expected_res = a2a_v0_3_pb2.TaskPushNotificationConfig(
        name='tasks/task-1/pushNotificationConfigs/cfg-1',
        push_notification_config=a2a_v0_3_pb2.PushNotificationConfig(
            url='http://example.com', id='cfg-1'
        ),
    )
    assert response == expected_res


@pytest.mark.asyncio
async def test_create_push_config_preserves_request_config_id(
    handler: compat_grpc_handler.CompatGrpcHandler,
    mock_request_handler: AsyncMock,
    mock_grpc_context: AsyncMock,
) -> None:
    request = a2a_v0_3_pb2.CreateTaskPushNotificationConfigRequest(
        parent='tasks/task-1',
        config_id='cfg-A',
        config=a2a_v0_3_pb2.TaskPushNotificationConfig(
            push_notification_config=a2a_v0_3_pb2.PushNotificationConfig(
                url='https://callback.example/notify'
            )
        ),
    )
    original = request.SerializeToString()
    create = mock_request_handler.on_create_task_push_notification_config
    create.return_value = a2a_pb2.TaskPushNotificationConfig(
        task_id='task-1', id='cfg-A', url='https://callback.example/notify'
    )

    await handler.CreateTaskPushNotificationConfig(request, mock_grpc_context)

    create.assert_awaited_once()
    forwarded = create.await_args.args[0]
    assert forwarded.id == 'cfg-A'
    assert forwarded.task_id == 'task-1'
    assert forwarded.url == 'https://callback.example/notify'
    assert request.SerializeToString() == original


@pytest.mark.asyncio
@pytest.mark.parametrize('config_id', ['', 'nested-B', 'other-A'])
async def test_create_push_config_keeps_nested_id(
    handler: compat_grpc_handler.CompatGrpcHandler,
    mock_request_handler: AsyncMock,
    mock_grpc_context: AsyncMock,
    config_id: str,
) -> None:
    request = a2a_v0_3_pb2.CreateTaskPushNotificationConfigRequest(
        parent='tasks/task-1',
        config_id=config_id,
        config=a2a_v0_3_pb2.TaskPushNotificationConfig(
            push_notification_config=a2a_v0_3_pb2.PushNotificationConfig(
                id='nested-B', url='https://callback.example/notify'
            )
        ),
    )
    create = mock_request_handler.on_create_task_push_notification_config
    expected = a2a_pb2.TaskPushNotificationConfig(
        task_id='task-1', id='nested-B', url='https://callback.example/notify'
    )
    create.return_value = expected

    await handler.CreateTaskPushNotificationConfig(request, mock_grpc_context)

    create.assert_awaited_once_with(expected, ANY)


@pytest.mark.asyncio
async def test_get_push_config_success(
    handler: compat_grpc_handler.CompatGrpcHandler,
    mock_request_handler: AsyncMock,
    mock_grpc_context: AsyncMock,
) -> None:
    request = a2a_v0_3_pb2.GetTaskPushNotificationConfigRequest(
        name='tasks/task-1/pushNotificationConfigs/cfg-1'
    )
    mock_request_handler.on_get_task_push_notification_config.return_value = (
        a2a_pb2.TaskPushNotificationConfig(
            task_id='task-1',
            url='http://example.com',
            id='cfg-1',
        )
    )

    response = await handler.GetTaskPushNotificationConfig(
        request, mock_grpc_context
    )

    expected_req = a2a_pb2.GetTaskPushNotificationConfigRequest(
        task_id='task-1', id='cfg-1'
    )
    mock_request_handler.on_get_task_push_notification_config.assert_called_once_with(
        expected_req, ANY
    )

    expected_res = a2a_v0_3_pb2.TaskPushNotificationConfig(
        name='tasks/task-1/pushNotificationConfigs/cfg-1',
        push_notification_config=a2a_v0_3_pb2.PushNotificationConfig(
            url='http://example.com', id='cfg-1'
        ),
    )
    assert response == expected_res


@pytest.mark.asyncio
async def test_list_push_config_success(
    handler: compat_grpc_handler.CompatGrpcHandler,
    mock_request_handler: AsyncMock,
    mock_grpc_context: AsyncMock,
) -> None:
    request = a2a_v0_3_pb2.ListTaskPushNotificationConfigRequest(
        parent='tasks/task-1'
    )
    mock_request_handler.on_list_task_push_notification_configs.return_value = (
        a2a_pb2.ListTaskPushNotificationConfigsResponse(
            configs=[
                a2a_pb2.TaskPushNotificationConfig(
                    task_id='task-1', url='http://example.com', id='cfg-1'
                )
            ]
        )
    )

    response = await handler.ListTaskPushNotificationConfig(
        request, mock_grpc_context
    )

    expected_req = a2a_pb2.ListTaskPushNotificationConfigsRequest(
        task_id='task-1'
    )
    mock_request_handler.on_list_task_push_notification_configs.assert_called_once_with(
        expected_req, ANY
    )

    expected_res = a2a_v0_3_pb2.ListTaskPushNotificationConfigResponse(
        configs=[
            a2a_v0_3_pb2.TaskPushNotificationConfig(
                name='tasks/task-1/pushNotificationConfigs/cfg-1',
                push_notification_config=a2a_v0_3_pb2.PushNotificationConfig(
                    url='http://example.com', id='cfg-1'
                ),
            )
        ]
    )
    assert response == expected_res


@pytest.mark.asyncio
async def test_get_agent_card_success(
    handler: compat_grpc_handler.CompatGrpcHandler,
    mock_request_handler: AsyncMock,
    mock_grpc_context: AsyncMock,
    sample_agent_card: a2a_pb2.AgentCard,
) -> None:
    request = a2a_v0_3_pb2.GetAgentCardRequest()
    mock_request_handler.on_get_extended_agent_card.return_value = (
        sample_agent_card
    )

    response = await handler.GetAgentCard(request, mock_grpc_context)

    expected_res = a2a_v0_3_pb2.AgentCard(
        name='Test Agent',
        description='A test agent',
        url='http://jsonrpc.v03.com',
        version='1.0.0',
        protocol_version='0.3',
        supports_authenticated_extended_card=True,
        preferred_transport='JSONRPC',
        capabilities=a2a_v0_3_pb2.AgentCapabilities(
            streaming=True,
            push_notifications=True,
        ),
    )
    assert response == expected_res


@pytest.mark.asyncio
async def test_delete_push_config_rejects_extra_path_segment(
    handler: compat_grpc_handler.CompatGrpcHandler,
    mock_request_handler: AsyncMock,
    mock_grpc_context: AsyncMock,
) -> None:
    request = a2a_v0_3_pb2.DeleteTaskPushNotificationConfigRequest(
        name='tasks/task-1/pushNotificationConfigs/config-1/extra'
    )

    await handler.DeleteTaskPushNotificationConfig(request, mock_grpc_context)

    mock_request_handler.on_delete_task_push_notification_config.assert_not_called()
    mock_grpc_context.abort.assert_awaited_once_with(
        grpc.StatusCode.INVALID_ARGUMENT, ANY
    )


@pytest.mark.asyncio
async def test_delete_push_config_success(
    handler: compat_grpc_handler.CompatGrpcHandler,
    mock_request_handler: AsyncMock,
    mock_grpc_context: AsyncMock,
) -> None:
    request = a2a_v0_3_pb2.DeleteTaskPushNotificationConfigRequest(
        name='tasks/task-1/pushNotificationConfigs/cfg-1'
    )
    mock_request_handler.on_delete_task_push_notification_config.return_value = None

    from google.protobuf import empty_pb2

    response = await handler.DeleteTaskPushNotificationConfig(
        request, mock_grpc_context
    )

    expected_req = a2a_pb2.DeleteTaskPushNotificationConfigRequest(
        task_id='task-1', id='cfg-1'
    )
    mock_request_handler.on_delete_task_push_notification_config.assert_called_once_with(
        expected_req, ANY
    )

    assert isinstance(response, empty_pb2.Empty)


@pytest.mark.asyncio
async def test_extract_task_id_invalid(
    handler: compat_grpc_handler.CompatGrpcHandler,
):
    with pytest.raises(InvalidParamsError):
        handler._extract_task_id('invalid-name')


@pytest.mark.asyncio
async def test_extract_task_and_config_id_invalid(
    handler: compat_grpc_handler.CompatGrpcHandler,
):
    with pytest.raises(InvalidParamsError):
        handler._extract_task_and_config_id('invalid-name')


@pytest.mark.asyncio
async def test_get_agent_card_with_device_code_oauth_flow(
    handler: compat_grpc_handler.CompatGrpcHandler,
    mock_request_handler: AsyncMock,
    mock_grpc_context: AsyncMock,
    sample_agent_card: a2a_pb2.AgentCard,
) -> None:
    """A v1.0 device code flow, which v0.3 lacks, is sent with no flows."""
    sample_agent_card.security_schemes['device'].CopyFrom(
        a2a_pb2.SecurityScheme(
            oauth2_security_scheme=a2a_pb2.OAuth2SecurityScheme(
                description='Device code',
                flows=a2a_pb2.OAuthFlows(
                    device_code=a2a_pb2.DeviceCodeOAuthFlow(
                        device_authorization_url='https://auth.example.com/device',
                        token_url='https://auth.example.com/token',
                        scopes={'read': 'Read access'},
                    )
                ),
            )
        )
    )
    mock_request_handler.on_get_extended_agent_card.return_value = (
        sample_agent_card
    )

    response = await handler.GetAgentCard(
        a2a_v0_3_pb2.GetAgentCardRequest(), mock_grpc_context
    )

    mock_grpc_context.abort.assert_not_called()
    assert response.security_schemes['device'] == a2a_v0_3_pb2.SecurityScheme(
        oauth2_security_scheme=a2a_v0_3_pb2.OAuth2SecurityScheme(
            description='Device code',
            flows=a2a_v0_3_pb2.OAuthFlows(),
        )
    )
