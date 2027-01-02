import math
import random

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from a2a.client.transports._rest_serializers import (
    serialize_cancel_task_request,
    serialize_get_task_params,
    serialize_list_push_notification_configs_params,
    serialize_list_tasks_params,
    serialize_push_notification_config,
    serialize_send_message_request,
)
from a2a.client.transports.rest import RestTransport
from a2a.types.a2a_pb2 import (
    AuthenticationInfo,
    CancelTaskRequest,
    DeleteTaskPushNotificationConfigRequest,
    GetTaskPushNotificationConfigRequest,
    GetTaskRequest,
    ListTaskPushNotificationConfigsRequest,
    ListTasksRequest,
    Message,
    Part,
    Role,
    SendMessageConfiguration,
    SendMessageRequest,
    TaskPushNotificationConfig,
    TaskState,
)
from a2a.utils._httpx_compat import httpx_lib
from google.protobuf import struct_pb2, timestamp_pb2
from google.protobuf.json_format import MessageToDict, SerializeToJsonError


def _random_value(rng: random.Random, depth: int = 0) -> struct_pb2.Value:
    choices = ['null', 'unset', 'bool', 'number', 'string']
    if depth < 3:
        choices.extend(['struct', 'list'])
    kind = rng.choice(choices)
    if kind == 'null':
        return struct_pb2.Value(null_value=struct_pb2.NULL_VALUE)
    if kind == 'unset':
        return struct_pb2.Value()
    if kind == 'bool':
        return struct_pb2.Value(bool_value=rng.choice([True, False]))
    if kind == 'number':
        return struct_pb2.Value(
            number_value=rng.choice([0.0, -2.5, 42.0, 3.14159])
        )
    if kind == 'string':
        return struct_pb2.Value(
            string_value=rng.choice(['', 'value', 'utf8-\u00e9'])
        )
    if kind == 'struct':
        return struct_pb2.Value(
            struct_value=struct_pb2.Struct(
                fields={
                    f'k{i}': _random_value(rng, depth + 1)
                    for i in range(rng.randint(0, 3))
                }
            )
        )
    return struct_pb2.Value(
        list_value=struct_pb2.ListValue(
            values=[
                _random_value(rng, depth + 1) for _ in range(rng.randint(0, 3))
            ]
        )
    )


def _random_struct(rng: random.Random) -> struct_pb2.Struct:
    if rng.random() < 0.25:
        return struct_pb2.Struct()
    return struct_pb2.Struct(
        fields={
            f'f{i}': _random_value(rng, 1) for i in range(rng.randint(1, 3))
        }
    )


def _random_part(rng: random.Random) -> Part:
    variant = rng.choice(['empty', 'text', 'raw', 'url', 'data'])
    kwargs: dict = {}
    if variant == 'text':
        kwargs['text'] = rng.choice(['', 'hello'])
    elif variant == 'raw':
        kwargs['raw'] = rng.choice([b'', b'\x00\xffraw'])
    elif variant == 'url':
        kwargs['url'] = rng.choice(['', 'https://example.com/f'])
    elif variant == 'data':
        kwargs['data'] = _random_value(rng)
    if rng.random() < 0.35:
        kwargs['metadata'] = _random_struct(rng)
    if rng.random() < 0.35:
        kwargs['filename'] = rng.choice(['', 'doc.txt'])
    if rng.random() < 0.35:
        kwargs['media_type'] = rng.choice(['', 'text/plain'])
    return Part(**kwargs)


def _random_message(rng: random.Random, idx: int) -> Message:
    kwargs: dict = {}
    if rng.random() < 0.85:
        kwargs['message_id'] = f'msg-{idx}'
    if rng.random() < 0.7:
        kwargs['context_id'] = f'ctx-{idx}'
    if rng.random() < 0.7:
        kwargs['task_id'] = f'task-{idx}'
    if rng.random() < 0.85:
        kwargs['role'] = rng.choice(
            [Role.ROLE_UNSPECIFIED, Role.ROLE_USER, Role.ROLE_AGENT, 99]
        )
    if rng.random() < 0.8:
        kwargs['parts'] = [_random_part(rng) for _ in range(rng.randint(0, 3))]
    if rng.random() < 0.35:
        kwargs['metadata'] = _random_struct(rng)
    if rng.random() < 0.3:
        kwargs['extensions'] = ['ext-1']
    if rng.random() < 0.3:
        kwargs['reference_task_ids'] = ['ref-1', 'ref-2']
    return Message(**kwargs)


def _random_push_config(
    rng: random.Random, idx: int
) -> TaskPushNotificationConfig:
    kwargs: dict = {}
    if rng.random() < 0.5:
        kwargs['tenant'] = f'tenant-{idx}'
    if rng.random() < 0.85:
        kwargs['id'] = f'cfg-{idx}'
    if rng.random() < 0.85:
        kwargs['task_id'] = f'task-{idx}'
    if rng.random() < 0.85:
        kwargs['url'] = f'https://example.com/hook/{idx}'
    if rng.random() < 0.5:
        kwargs['token'] = f'tok-{idx}'
    if rng.random() < 0.6:
        kwargs['authentication'] = AuthenticationInfo(
            scheme=rng.choice(['', 'Bearer']),
            credentials=rng.choice(['', 'secret-token']),
        )
    return TaskPushNotificationConfig(**kwargs)


def _random_timestamp(rng: random.Random) -> timestamp_pb2.Timestamp:
    return timestamp_pb2.Timestamp(
        seconds=rng.choice([-62135596800, -1, 0, 1, 1700000000, 253402300799]),
        nanos=rng.choice(
            [0, 1, 1_000, 1_000_000, 123_000_000, 123_456_000, 123_456_789]
        ),
    )


def _ref_params(request: Any, *drop_keys: str) -> dict:
    data = MessageToDict(request)
    for key in drop_keys:
        data.pop(key, None)
    return data


def test_serialize_send_message_request_matches_message_to_dict() -> None:
    rng = random.Random(20270102)
    for i in range(60):
        cfg_kwargs: dict = {}
        if rng.random() < 0.5:
            cfg_kwargs['accepted_output_modes'] = [
                'text/plain',
                'application/json',
            ]
        if rng.random() < 0.5:
            cfg_kwargs['task_push_notification_config'] = _random_push_config(
                rng, i
            )
        if rng.random() < 0.5:
            cfg_kwargs['history_length'] = rng.choice([0, 5, 10])
        if rng.random() < 0.5:
            cfg_kwargs['return_immediately'] = rng.choice([True, False])

        req_kwargs: dict = {}
        if rng.random() < 0.5:
            req_kwargs['tenant'] = f'tenant-{i}'
        if rng.random() < 0.85:
            req_kwargs['message'] = _random_message(rng, i)
        if rng.random() < 0.7:
            req_kwargs['configuration'] = SendMessageConfiguration(**cfg_kwargs)
        if rng.random() < 0.4:
            req_kwargs['metadata'] = _random_struct(rng)

        req = SendMessageRequest(**req_kwargs)
        assert serialize_send_message_request(req) == MessageToDict(req)


def test_serialize_get_task_params_matches_message_to_dict() -> None:
    rng = random.Random(20270102)
    for i in range(40):
        kwargs: dict = {
            'id': f'task-{i}',
            'tenant': rng.choice(['', 'acme']),
        }
        if rng.random() < 0.6:
            kwargs['history_length'] = rng.choice([0, 1, 10])
        req = GetTaskRequest(**kwargs)
        assert serialize_get_task_params(req) == _ref_params(
            req, 'id', 'tenant'
        )


def test_serialize_list_tasks_params_matches_message_to_dict() -> None:
    rng = random.Random(20270102)
    for i in range(60):
        kwargs: dict = {}
        if rng.random() < 0.5:
            kwargs['tenant'] = 'acme'
        if rng.random() < 0.5:
            kwargs['context_id'] = f'ctx-{i}'
        if rng.random() < 0.6:
            kwargs['status'] = rng.choice(list(TaskState.values()) + [99])
        if rng.random() < 0.5:
            kwargs['page_size'] = rng.choice([0, 10, 50])
        if rng.random() < 0.5:
            kwargs['page_token'] = rng.choice(['', f'tok-{i}'])
        if rng.random() < 0.5:
            kwargs['history_length'] = rng.choice([0, 3])
        if rng.random() < 0.5:
            kwargs['status_timestamp_after'] = _random_timestamp(rng)
        if rng.random() < 0.5:
            kwargs['include_artifacts'] = rng.choice([True, False])
        req = ListTasksRequest(**kwargs)
        assert serialize_list_tasks_params(req) == _ref_params(req, 'tenant')


def test_serialize_cancel_task_request_matches_message_to_dict() -> None:
    rng = random.Random(20270102)
    for i in range(40):
        kwargs: dict = {
            'id': rng.choice(['', f'task-{i}']),
            'tenant': rng.choice(['', 'acme']),
        }
        if rng.random() < 0.5:
            kwargs['metadata'] = _random_struct(rng)
        req = CancelTaskRequest(**kwargs)
        assert serialize_cancel_task_request(req) == MessageToDict(req)


def test_serialize_push_notification_config_matches_message_to_dict() -> None:
    rng = random.Random(20270102)
    for i in range(40):
        req = _random_push_config(rng, i)
        assert serialize_push_notification_config(req) == MessageToDict(req)


def test_serialize_list_push_configs_params_matches_message_to_dict() -> None:
    rng = random.Random(20270102)
    for i in range(40):
        req = ListTaskPushNotificationConfigsRequest(
            tenant=rng.choice(['', 'acme']),
            task_id=f'task-{i}',
            page_size=rng.choice([0, 5, 20]),
            page_token=rng.choice(['', f'tok-{i}']),
        )
        assert serialize_list_push_notification_configs_params(
            req
        ) == _ref_params(req, 'taskId', 'tenant')


def test_serialize_error_semantics_match_message_to_dict() -> None:
    bad_list_req = ListTasksRequest(
        status_timestamp_after=timestamp_pb2.Timestamp(seconds=253402300800)
    )
    with pytest.raises(SerializeToJsonError):
        serialize_list_tasks_params(bad_list_req)

    for bad_number in (math.nan, math.inf, -math.inf):
        cancel_req = CancelTaskRequest(
            id='t1',
            metadata=struct_pb2.Struct(
                fields={'x': struct_pb2.Value(number_value=bad_number)}
            ),
        )
        with pytest.raises(SerializeToJsonError):
            serialize_cancel_task_request(cancel_req)


@pytest.mark.asyncio
async def test_push_config_get_and_delete_skip_message_to_dict() -> None:
    httpx_client = AsyncMock(spec=httpx_lib.AsyncClient)
    httpx_client.is_closed = False
    build_request = MagicMock(return_value=AsyncMock(spec=httpx_lib.Request))
    httpx_client.build_request = build_request

    ok_response = AsyncMock(spec=httpx_lib.Response)
    ok_response.status_code = 200
    ok_response.raise_for_status.return_value = None
    ok_response.json.return_value = {'id': 'p1', 'taskId': 't1'}
    httpx_client.send.return_value = ok_response

    agent_card = MagicMock(spec=['url'])
    agent_card.url = 'http://agent.example.com/api'

    transport = RestTransport(
        httpx_client=httpx_client,
        agent_card=agent_card,
        url='http://agent.example.com/api',
    )

    with patch(
        'google.protobuf.json_format.MessageToDict',
        side_effect=AssertionError('MessageToDict should not be called'),
    ):
        await transport.get_task_push_notification_config(
            GetTaskPushNotificationConfigRequest(
                tenant='acme', task_id='t1', id='p1'
            )
        )
        await transport.delete_task_push_notification_config(
            DeleteTaskPushNotificationConfigRequest(
                tenant='acme', task_id='t1', id='p1'
            )
        )
        await transport.get_task(GetTaskRequest(tenant='acme', id='t1'))
        await transport.list_tasks(ListTasksRequest(tenant='acme', page_size=5))
        await transport.cancel_task(CancelTaskRequest(tenant='acme', id='t1'))

    assert build_request.call_count == 5

    assert build_request.call_count == 5
    assert build_request.call_args_list[0].args == (
        'GET',
        'http://agent.example.com/api/acme/tasks/t1/pushNotificationConfigs/p1',
    )
    assert build_request.call_args_list[1].args == (
        'DELETE',
        'http://agent.example.com/api/acme/tasks/t1/pushNotificationConfigs/p1',
    )
