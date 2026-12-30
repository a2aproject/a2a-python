from collections.abc import AsyncGenerator, Callable
from unittest.mock import AsyncMock, MagicMock

import grpc
import pytest

from a2a.client.client import ClientCallContext
from a2a.client.errors import A2AClientError
from a2a.client.optionals import Channel
from a2a.compat.v0_3 import a2a_v0_3_pb2
from a2a.compat.v0_3.grpc_transport import CompatGrpcTransport
from a2a.types.a2a_pb2 import (
    CancelTaskRequest,
    DeleteTaskPushNotificationConfigRequest,
    GetExtendedAgentCardRequest,
    GetTaskPushNotificationConfigRequest,
    GetTaskRequest,
    ListTaskPushNotificationConfigsRequest,
    Message,
    Role,
    SendMessageConfiguration,
    SendMessageRequest,
    SendMessageResponse,
    StreamResponse,
    SubscribeToTaskRequest,
    TaskPushNotificationConfig,
)
from a2a.utils.errors import TaskNotFoundError, UnsupportedOperationError
from google.protobuf import any_pb2, empty_pb2
from google.rpc import error_details_pb2, status_pb2


def _rpc_error(
    code: grpc.StatusCode, message: str, reason: str | None = None
) -> grpc.aio.AioRpcError:
    trailing = grpc.aio.Metadata()
    if reason:
        status = status_pb2.Status(code=code.value[0], message=message)
        detail = any_pb2.Any()
        detail.Pack(
            error_details_pb2.ErrorInfo(
                reason=reason, domain='a2a-protocol.org'
            )
        )
        status.details.append(detail)
        trailing = grpc.aio.Metadata(
            ('grpc-status-details-bin', status.SerializeToString()),
        )
    return grpc.aio.AioRpcError(
        code=code,
        initial_metadata=grpc.aio.Metadata(),
        trailing_metadata=trailing,
        details=message,
    )


def _transport_raising(error: grpc.aio.AioRpcError) -> CompatGrpcTransport:
    transport = CompatGrpcTransport(
        channel=AsyncMock(spec=Channel), agent_card=None
    )
    transport.stub = MagicMock()
    transport.stub.GetTask = AsyncMock(side_effect=error)
    return transport


@pytest.mark.asyncio
async def test_compat_grpc_error_mapped_from_error_info_reason():
    """A v0.3 server that is not a2a-python (a2a-go) names the error in
    ErrorInfo.reason, not in a "ClassName: message" status message."""
    transport = _transport_raising(
        _rpc_error(
            grpc.StatusCode.NOT_FOUND,
            'failed to get task: task not found',
            reason='TASK_NOT_FOUND',
        )
    )

    with pytest.raises(TaskNotFoundError) as excinfo:
        await transport.get_task(GetTaskRequest(id='missing'))

    assert str(excinfo.value) == 'failed to get task: task not found'


@pytest.mark.asyncio
async def test_compat_grpc_error_mapped_from_class_name_message():
    transport = _transport_raising(
        _rpc_error(
            grpc.StatusCode.FAILED_PRECONDITION,
            'UnsupportedOperationError: not supported',
        )
    )

    with pytest.raises(UnsupportedOperationError) as excinfo:
        await transport.get_task(GetTaskRequest(id='t1'))

    assert str(excinfo.value) == 'not supported'


@pytest.mark.asyncio
async def test_compat_grpc_error_unmapped_stays_client_error():
    transport = _transport_raising(
        _rpc_error(grpc.StatusCode.UNAVAILABLE, 'connection refused')
    )

    with pytest.raises(A2AClientError) as excinfo:
        await transport.get_task(GetTaskRequest(id='t1'))

    assert type(excinfo.value) is A2AClientError


@pytest.mark.parametrize(
    'status_bin',
    [
        pytest.param(
            status_pb2.Status(
                code=grpc.StatusCode.NOT_FOUND.value[0],
                message='task not found',
            ).SerializeToString(),
            id='mismatched-code',
        ),
        pytest.param(
            status_pb2.Status(
                code=grpc.StatusCode.UNAVAILABLE.value[0],
                message='original message',
            ).SerializeToString(),
            id='mismatched-message',
        ),
        pytest.param(b'\xff\xff\xff', id='malformed'),
    ],
)
@pytest.mark.asyncio
async def test_compat_grpc_error_invalid_status_details_stays_client_error(
    status_bin: bytes,
):
    rpc_error = grpc.aio.AioRpcError(
        code=grpc.StatusCode.UNAVAILABLE,
        initial_metadata=grpc.aio.Metadata(),
        trailing_metadata=grpc.aio.Metadata(
            ('grpc-status-details-bin', status_bin),
        ),
        details='task not found',
    )
    transport = _transport_raising(rpc_error)

    with pytest.raises(A2AClientError) as excinfo:
        await transport.get_task(GetTaskRequest(id='t1'))

    assert type(excinfo.value) is A2AClientError
    assert excinfo.value.__cause__ is rpc_error


@pytest.mark.asyncio
async def test_compat_grpc_transport_send_message_response_msg_parsing():
    mock_channel = AsyncMock(spec=Channel)
    transport = CompatGrpcTransport(channel=mock_channel, agent_card=None)

    mock_stub = MagicMock()

    expected_resp = a2a_v0_3_pb2.SendMessageResponse(
        msg=a2a_v0_3_pb2.Message(
            message_id='msg-123', role=a2a_v0_3_pb2.Role.ROLE_AGENT
        )
    )

    mock_stub.SendMessage = AsyncMock(return_value=expected_resp)
    transport.stub = mock_stub

    req = SendMessageRequest(
        message=Message(message_id='msg-1', role=Role.ROLE_USER)
    )

    response = await transport.send_message(req)

    assert isinstance(response, SendMessageResponse)
    assert response.HasField('message')
    assert response.message.message_id == 'msg-123'

    sent = mock_stub.SendMessage.call_args.args[0]
    assert not sent.HasField('configuration')


def test_compat_grpc_transport_mirrors_extension_metadata():
    """Compat gRPC client must also emit the legacy x-a2a-extensions metadata
    so that v0.3 servers (which only know that name) understand the request."""
    transport = CompatGrpcTransport(
        channel=AsyncMock(spec=Channel), agent_card=None
    )
    context = ClientCallContext(
        service_parameters={'A2A-Extensions': 'foo,bar'}
    )

    metadata = dict(transport._get_grpc_metadata(context))

    assert metadata['a2a-extensions'] == 'foo,bar'
    assert metadata['x-a2a-extensions'] == 'foo,bar'


def test_compat_grpc_transport_no_extension_metadata():
    transport = CompatGrpcTransport(
        channel=AsyncMock(spec=Channel), agent_card=None
    )

    metadata = dict(transport._get_grpc_metadata(None))

    assert 'a2a-extensions' not in metadata
    assert 'x-a2a-extensions' not in metadata


def _unary(response: object) -> AsyncMock:
    return AsyncMock(return_value=response)


def _stream() -> MagicMock:
    call = MagicMock()
    call.read = AsyncMock(return_value=grpc.aio.EOF)
    return MagicMock(return_value=call)


_PUSH_CONFIG_NAME = 'tasks/t1/pushNotificationConfigs/c1'


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('page_size', 'page_token', 'next_page_token'),
    [(0, '', ''), (2, '', 'next+/='), (2, 'next+/=', '')],
    ids=['unpaginated', 'first-page', 'last-page'],
)
async def test_compat_grpc_transport_list_push_config_pagination(
    page_size: int, page_token: str, next_page_token: str
) -> None:
    transport = CompatGrpcTransport(
        channel=AsyncMock(spec=Channel), agent_card=None
    )
    transport.stub = MagicMock()
    transport.stub.ListTaskPushNotificationConfig = AsyncMock(
        return_value=a2a_v0_3_pb2.ListTaskPushNotificationConfigResponse(
            configs=[
                a2a_v0_3_pb2.TaskPushNotificationConfig(
                    name=_PUSH_CONFIG_NAME,
                    push_notification_config=a2a_v0_3_pb2.PushNotificationConfig(
                        id='c1', url='https://example.com/hook'
                    ),
                ),
            ],
            next_page_token=next_page_token,
        )
    )

    response = await transport.list_task_push_notification_configs(
        ListTaskPushNotificationConfigsRequest(
            task_id='t1', page_size=page_size, page_token=page_token
        )
    )

    assert response.next_page_token == next_page_token
    sent = transport.stub.ListTaskPushNotificationConfig.call_args.args[0]
    assert sent == a2a_v0_3_pb2.ListTaskPushNotificationConfigRequest(
        parent='tasks/t1', page_size=page_size, page_token=page_token
    )
    assert list(response.configs) == [
        TaskPushNotificationConfig(
            task_id='t1', id='c1', url='https://example.com/hook'
        ),
    ]


@pytest.mark.parametrize(
    ('method', 'stub_method', 'stub', 'request_obj'),
    [
        (
            'send_message',
            'SendMessage',
            lambda: _unary(a2a_v0_3_pb2.SendMessageResponse()),
            SendMessageRequest(message=Message(message_id='m1')),
        ),
        (
            'send_message_streaming',
            'SendStreamingMessage',
            _stream,
            SendMessageRequest(message=Message(message_id='m1')),
        ),
        (
            'subscribe',
            'TaskSubscription',
            _stream,
            SubscribeToTaskRequest(id='t1'),
        ),
        (
            'get_task',
            'GetTask',
            lambda: _unary(a2a_v0_3_pb2.Task(id='t1')),
            GetTaskRequest(id='t1'),
        ),
        (
            'cancel_task',
            'CancelTask',
            lambda: _unary(a2a_v0_3_pb2.Task(id='t1')),
            CancelTaskRequest(id='t1'),
        ),
        (
            'create_task_push_notification_config',
            'CreateTaskPushNotificationConfig',
            lambda: _unary(
                a2a_v0_3_pb2.TaskPushNotificationConfig(name=_PUSH_CONFIG_NAME)
            ),
            TaskPushNotificationConfig(
                task_id='t1', id='c1', url='https://example.com/hook'
            ),
        ),
        (
            'get_task_push_notification_config',
            'GetTaskPushNotificationConfig',
            lambda: _unary(
                a2a_v0_3_pb2.TaskPushNotificationConfig(name=_PUSH_CONFIG_NAME)
            ),
            GetTaskPushNotificationConfigRequest(task_id='t1', id='c1'),
        ),
        (
            'list_task_push_notification_configs',
            'ListTaskPushNotificationConfig',
            lambda: _unary(
                a2a_v0_3_pb2.ListTaskPushNotificationConfigResponse()
            ),
            ListTaskPushNotificationConfigsRequest(task_id='t1'),
        ),
        (
            'delete_task_push_notification_config',
            'DeleteTaskPushNotificationConfig',
            lambda: _unary(empty_pb2.Empty()),
            DeleteTaskPushNotificationConfigRequest(task_id='t1', id='c1'),
        ),
        (
            'get_extended_agent_card',
            'GetAgentCard',
            lambda: _unary(
                a2a_v0_3_pb2.AgentCard(name='agent', url='http://agent')
            ),
            GetExtendedAgentCardRequest(),
        ),
    ],
)
@pytest.mark.asyncio
async def test_compat_grpc_transport_passes_context_timeout(
    method: str,
    stub_method: str,
    stub: Callable[[], MagicMock],
    request_obj: object,
) -> None:
    """The per-call timeout in ClientCallContext must reach the gRPC stub,
    as it does for the v1.0 GrpcTransport, or a call to a slow v0.3 server
    never times out."""
    transport = CompatGrpcTransport(
        channel=AsyncMock(spec=Channel), agent_card=None
    )
    transport.stub = MagicMock()
    stub_mock = stub()
    setattr(transport.stub, stub_method, stub_mock)
    context = ClientCallContext(timeout=12.5)

    result = getattr(transport, method)(request_obj, context=context)
    if hasattr(result, '__aiter__'):
        async for _ in result:
            pass
    else:
        await result

    stub_mock.assert_called_once()
    assert stub_mock.call_args.kwargs['timeout'] == 12.5


# v0.3 reads history_length=0 as unlimited, so the agent sends the whole
# history back. A v1.0 caller asking for 0 still has to get none.
_HISTORY_CASES = [
    (None, ['m0', 'm1', 'm2']),
    (0, []),
    (1, ['m2']),
    (3, ['m0', 'm1', 'm2']),
    (5, ['m0', 'm1', 'm2']),
]


def _v03_task_with_history() -> a2a_v0_3_pb2.Task:
    task = a2a_v0_3_pb2.Task(id='t1', context_id='ctx-1')
    for i in range(3):
        task.history.add(message_id=f'm{i}', role=a2a_v0_3_pb2.ROLE_USER)
    return task


def _grpc_transport() -> CompatGrpcTransport:
    transport = CompatGrpcTransport(
        channel=AsyncMock(spec=Channel), agent_card=None
    )
    transport.stub = MagicMock()
    return transport


@pytest.mark.asyncio
@pytest.mark.parametrize(('history_length', 'expected_ids'), _HISTORY_CASES)
async def test_compat_grpc_transport_get_task_history_length(
    history_length: int | None, expected_ids: list[str]
) -> None:
    transport = _grpc_transport()
    transport.stub.GetTask = _unary(_v03_task_with_history())

    response = await transport.get_task(
        GetTaskRequest(id='t1', history_length=history_length)
    )

    sent = transport.stub.GetTask.call_args.args[0]
    assert sent.history_length == (history_length or 0)
    assert [m.message_id for m in response.history] == expected_ids


@pytest.mark.asyncio
@pytest.mark.parametrize(('history_length', 'expected_ids'), _HISTORY_CASES)
async def test_compat_grpc_transport_send_message_history_length(
    history_length: int | None, expected_ids: list[str]
) -> None:
    transport = _grpc_transport()
    transport.stub.SendMessage = _unary(
        a2a_v0_3_pb2.SendMessageResponse(task=_v03_task_with_history())
    )

    response = await transport.send_message(
        SendMessageRequest(
            message=Message(message_id='m1', role=Role.ROLE_USER),
            configuration=SendMessageConfiguration(
                history_length=history_length
            ),
        )
    )

    assert [m.message_id for m in response.task.history] == expected_ids


@pytest.mark.asyncio
@pytest.mark.parametrize(('history_length', 'expected_ids'), _HISTORY_CASES)
async def test_compat_grpc_transport_send_message_streaming_history_length(
    history_length: int | None, expected_ids: list[str]
) -> None:
    transport = _grpc_transport()
    call = MagicMock()
    call.read = AsyncMock(
        side_effect=[
            a2a_v0_3_pb2.StreamResponse(task=_v03_task_with_history()),
            a2a_v0_3_pb2.StreamResponse(
                msg=a2a_v0_3_pb2.Message(
                    message_id='reply', role=a2a_v0_3_pb2.ROLE_AGENT
                )
            ),
            grpc.aio.EOF,
        ]
    )
    transport.stub.SendStreamingMessage = MagicMock(return_value=call)

    events = [
        event
        async for event in transport.send_message_streaming(
            SendMessageRequest(
                message=Message(message_id='m1', role=Role.ROLE_USER),
                configuration=SendMessageConfiguration(
                    history_length=history_length
                ),
            )
        )
    ]

    assert [m.message_id for m in events[0].task.history] == expected_ids
    assert events[1].message.message_id == 'reply'


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('rpc', 'call'),
    [
        (
            'SendStreamingMessage',
            lambda transport: transport.send_message_streaming(
                SendMessageRequest(
                    message=Message(message_id='m1', role=Role.ROLE_USER)
                )
            ),
        ),
        (
            'TaskSubscription',
            lambda transport: transport.subscribe(
                SubscribeToTaskRequest(id='task-1')
            ),
        ),
    ],
)
async def test_compat_grpc_stream_closed_by_caller_cancels_rpc(
    rpc: str,
    call: Callable[[CompatGrpcTransport], AsyncGenerator[StreamResponse]],
) -> None:
    transport = CompatGrpcTransport(
        channel=AsyncMock(spec=Channel), agent_card=None
    )
    transport.stub = MagicMock()
    stream = MagicMock()
    stream.read = AsyncMock(
        return_value=a2a_v0_3_pb2.StreamResponse(
            msg=a2a_v0_3_pb2.Message(
                message_id='reply', role=a2a_v0_3_pb2.Role.ROLE_AGENT
            )
        )
    )
    getattr(transport.stub, rpc).return_value = stream

    responses = call(transport)
    await anext(responses)
    stream.cancel.assert_not_called()
    await responses.aclose()

    stream.cancel.assert_called_once_with()
