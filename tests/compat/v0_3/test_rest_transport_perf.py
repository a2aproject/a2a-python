"""Tests for v0.3 CompatRestTransport direct serialization, parsing, and SSE fast paths."""

import base64
import binascii
import json
import random

from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import httpx
import pytest

from a2a.client.errors import A2AClientError
from a2a.compat.v0_3 import (
    a2a_v0_3_pb2,
    conversions,
    proto_utils,
    rest_transport as rt,
    types as types_v03,
)
from a2a.types import a2a_pb2 as core_pb2
from a2a.types.a2a_pb2 import (
    AuthenticationInfo,
    CancelTaskRequest,
    GetTaskPushNotificationConfigRequest,
    GetTaskRequest,
    ListTaskPushNotificationConfigsRequest,
    ListTaskPushNotificationConfigsResponse,
    Message,
    Part,
    SendMessageConfiguration,
    SendMessageRequest,
    SendMessageResponse,
    StreamResponse,
    SubscribeToTaskRequest,
    Task,
    TaskPushNotificationConfig,
)
from a2a.utils.errors import InvalidParamsError, TaskNotFoundError
from google.protobuf import struct_pb2
from google.protobuf.json_format import MessageToDict, ParseDict, ParseError


def _baseline_serialize_send_message_request(
    request: SendMessageRequest,
) -> dict[str, Any]:
    req_v03 = conversions.to_compat_send_message_request(request, request_id=0)
    req_proto = a2a_v0_3_pb2.SendMessageRequest(
        request=proto_utils.ToProto.message(req_v03.params.message),
        configuration=proto_utils.ToProto.message_send_configuration(
            req_v03.params.configuration
        ),
        metadata=proto_utils.ToProto.metadata(req_v03.params.metadata),
    )
    return MessageToDict(req_proto)


def _baseline_serialize_create_push_config(
    request: TaskPushNotificationConfig,
) -> dict[str, Any]:
    req_v03 = (
        conversions.to_compat_create_task_push_notification_config_request(
            request, request_id=0
        )
    )
    req_proto = a2a_v0_3_pb2.CreateTaskPushNotificationConfigRequest(
        parent=f'tasks/{request.task_id}',
        config_id=req_v03.params.push_notification_config.id,
        config=proto_utils.ToProto.task_push_notification_config(
            req_v03.params
        ),
    )
    return MessageToDict(req_proto)


def _baseline_parse_stream_response(data: Any) -> StreamResponse:
    proto = a2a_v0_3_pb2.StreamResponse()
    ParseDict(data, proto, ignore_unknown_fields=True)
    return conversions.to_core_stream_response(
        types_v03.SendStreamingMessageSuccessResponse(
            result=proto_utils.FromProto.stream_response(proto)
        )
    )


def _baseline_parse_send_message_response(data: Any) -> SendMessageResponse:
    proto = a2a_v0_3_pb2.SendMessageResponse()
    ParseDict(data, proto, ignore_unknown_fields=True)
    which = proto.WhichOneof('payload')
    if which == 'task':
        return SendMessageResponse(
            task=conversions.to_core_task(
                proto_utils.FromProto.task(proto.task)
            )
        )
    if which == 'msg':
        return SendMessageResponse(
            message=conversions.to_core_message(
                proto_utils.FromProto.message(proto.msg)
            )
        )
    return SendMessageResponse()


def _baseline_parse_task(data: Any) -> Task:
    proto = a2a_v0_3_pb2.Task()
    ParseDict(data, proto, ignore_unknown_fields=True)
    return conversions.to_core_task(proto_utils.FromProto.task(proto))


def _baseline_parse_push_config(data: Any) -> TaskPushNotificationConfig:
    proto = a2a_v0_3_pb2.TaskPushNotificationConfig()
    ParseDict(data, proto, ignore_unknown_fields=True)
    return conversions.to_core_task_push_notification_config(
        proto_utils.FromProto.task_push_notification_config(proto)
    )


def _baseline_parse_list_push_configs(
    data: Any,
) -> ListTaskPushNotificationConfigsResponse:
    proto = a2a_v0_3_pb2.ListTaskPushNotificationConfigResponse()
    ParseDict(data, proto, ignore_unknown_fields=True)
    response = conversions.to_core_list_task_push_notification_config_response(
        proto_utils.FromProto.list_task_push_notification_config_response(proto)
    )
    response.next_page_token = proto.next_page_token
    return response


def _make_transport(
    subscribe_method_override: str | None = None,
) -> rt.CompatRestTransport:
    client = MagicMock(spec=httpx.AsyncClient)
    client.build_request.side_effect = lambda method, url, **kwargs: (
        method,
        url,
        kwargs,
    )
    return rt.CompatRestTransport(
        client,
        None,
        'http://example.com',
        subscribe_method_override=subscribe_method_override,
    )


def _assert_proto_bytes_equal(actual: Any, expected: Any) -> None:
    assert actual.SerializeToString(
        deterministic=True
    ) == expected.SerializeToString(deterministic=True)
    assert actual.ByteSize() == expected.ByteSize()


def _capture_exc(fn: Any, *args: Any) -> tuple[str, Any]:
    try:
        return ('ok', fn(*args))
    except Exception as exc:
        return ('err', type(exc))


# ---------------------------------------------------------------------------
# Descriptor guard & fallback tests
# ---------------------------------------------------------------------------


def test_descriptor_guards_active_by_default() -> None:
    assert rt._FAST_V03_PROTO_SCHEMA is True
    assert rt._FAST_CORE_PROTO_SCHEMA is True
    assert rt._FAST_FULL_SCHEMA is True


def test_descriptor_guard_detects_mismatch() -> None:
    fake_field = SimpleNamespace(
        number=99,
        name='wrong',
        json_name='wrong',
        type=9,
        is_repeated=False,
        containing_oneof=None,
        message_type=None,
        enum_type=None,
    )
    fake_desc = SimpleNamespace(fields=[fake_field])
    expected = (
        (1, 'id', 'id', 9, False, None, None, None),
        (2, 'other', 'other', 9, False, None, None, None),
    )
    assert rt._matches_descriptor(fake_desc, expected) is False

    assert (
        rt._matches_descriptor(
            fake_desc,
            ((99, 'wrong', 'wrong', 9, False, None, None, None),),
        )
        is True
    )


def test_fallback_when_descriptor_guard_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    req = SendMessageRequest(
        message=Message(
            message_id='m-fallback',
            role=core_pb2.Role.ROLE_USER,
            parts=[
                Part(text='hello'),
                Part(
                    raw=b'\x01\x02\x03',
                    media_type='application/octet-stream',
                    filename='blob.bin',
                ),
                Part(
                    data=struct_pb2.Value(string_value='scalar'),
                    metadata=struct_pb2.Struct(
                        fields={'k': struct_pb2.Value(number_value=1)}
                    ),
                ),
            ],
        ),
        configuration=SendMessageConfiguration(
            accepted_output_modes=['text/plain'],
            history_length=3,
            task_push_notification_config=TaskPushNotificationConfig(
                id='p1',
                url='https://cb.example.com',
                token='tok',
            ),
        ),
    )
    push_req = TaskPushNotificationConfig(
        id='cfg-1',
        task_id='task-1',
        url='https://cb.example.com',
        token='tok',
    )
    task_dict = {
        'id': 'task-1',
        'contextId': 'ctx-1',
        'status': {
            'state': 'TASK_STATE_WORKING',
            'timestamp': '2026-07-15T14:22:33.123456Z',
        },
    }
    stream_dict = {
        'statusUpdate': {
            'taskId': 'task-1',
            'status': {'state': 'TASK_STATE_COMPLETED'},
            'final': True,
        }
    }
    send_resp_dict = {'task': task_dict}
    push_dict = {
        'name': 'tasks/task-1/pushNotificationConfigs/cfg-1',
        'pushNotificationConfig': {
            'id': 'cfg-1',
            'url': 'https://cb.example.com',
        },
    }
    list_push_dict = {
        'configs': [push_dict],
        'nextPageToken': 'next-tok',
    }

    fast_send = rt._serialize_send_message_request(req)
    fast_create = rt._serialize_create_push_config_request(push_req)
    fast_stream = rt._parse_v03_stream_response_to_core(stream_dict)
    fast_send_resp = rt._parse_v03_send_message_response_to_core(send_resp_dict)
    fast_task = rt._parse_v03_task_to_core(task_dict)
    fast_push = rt._parse_v03_task_push_config_to_core(push_dict)
    fast_list = rt._parse_v03_list_task_push_configs_to_core(list_push_dict)

    monkeypatch.setattr(rt, '_FAST_V03_PROTO_SCHEMA', False)
    monkeypatch.setattr(rt, '_FAST_FULL_SCHEMA', False)

    assert rt._serialize_send_message_request(req) == fast_send
    assert rt._serialize_create_push_config_request(push_req) == fast_create
    _assert_proto_bytes_equal(
        rt._parse_v03_stream_response_to_core(stream_dict), fast_stream
    )
    _assert_proto_bytes_equal(
        rt._parse_v03_send_message_response_to_core(send_resp_dict),
        fast_send_resp,
    )
    _assert_proto_bytes_equal(rt._parse_v03_task_to_core(task_dict), fast_task)
    _assert_proto_bytes_equal(
        rt._parse_v03_task_push_config_to_core(push_dict), fast_push
    )
    _assert_proto_bytes_equal(
        rt._parse_v03_list_task_push_configs_to_core(list_push_dict), fast_list
    )


# ---------------------------------------------------------------------------
# Outbound serialization parity tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    'send_request',
    [
        SendMessageRequest(
            message=Message(
                message_id='m1',
                context_id='c1',
                role=core_pb2.Role.ROLE_USER,
                parts=[Part(text='hello')],
            ),
            configuration=SendMessageConfiguration(
                accepted_output_modes=['text/plain'],
                history_length=5,
            ),
        ),
        SendMessageRequest(
            message=Message(
                message_id='m2',
                context_id='c2',
                task_id='t2',
                role=core_pb2.Role.ROLE_AGENT,
                parts=[
                    Part(
                        text='plain',
                        metadata=struct_pb2.Struct(
                            fields={'a': struct_pb2.Value(number_value=1)}
                        ),
                    ),
                    Part(
                        raw=b'\x00\x01\x02raw',
                        media_type='application/octet-stream',
                        filename='f.bin',
                    ),
                    Part(
                        url='https://example.com/a.png',
                        media_type='image/png',
                        filename='a.png',
                    ),
                    Part(
                        data=struct_pb2.Value(
                            struct_value=struct_pb2.Struct(
                                fields={
                                    'nested': struct_pb2.Value(
                                        list_value=struct_pb2.ListValue(
                                            values=[
                                                struct_pb2.Value(
                                                    number_value=1.5
                                                ),
                                                struct_pb2.Value(
                                                    string_value='ok'
                                                ),
                                                struct_pb2.Value(
                                                    bool_value=True
                                                ),
                                                struct_pb2.Value(
                                                    null_value=struct_pb2.NULL_VALUE
                                                ),
                                            ]
                                        )
                                    )
                                }
                            )
                        )
                    ),
                    Part(data=struct_pb2.Value(string_value='scalar-compat')),
                    Part(data=struct_pb2.Value(number_value=42.0)),
                    Part(data=struct_pb2.Value(bool_value=False)),
                ],
                extensions=['ext-1', 'ext-2'],
            ),
            configuration=SendMessageConfiguration(
                accepted_output_modes=['text/plain', 'application/json'],
                return_immediately=True,
                history_length=0,
                task_push_notification_config=TaskPushNotificationConfig(
                    id='push-1',
                    url='https://cb.example.com',
                    token='tok',
                    authentication=core_pb2.AuthenticationInfo(
                        scheme='Bearer', credentials='cred'
                    ),
                ),
            ),
        ),
        SendMessageRequest(
            message=Message(
                message_id='m3',
                role=core_pb2.Role.ROLE_UNSPECIFIED,
                parts=[Part(text='hi')],
                metadata=struct_pb2.Struct(),
            ),
            configuration=SendMessageConfiguration(),
            metadata=struct_pb2.Struct(),
        ),
        SendMessageRequest(
            message=Message(message_id='m4', role=core_pb2.Role.ROLE_USER),
            configuration=SendMessageConfiguration(
                task_push_notification_config=TaskPushNotificationConfig(
                    id='p4',
                    url='https://cb.example.com',
                    authentication=core_pb2.AuthenticationInfo(),
                )
            ),
        ),
    ],
)
def test_outbound_send_message_request_parity(
    send_request: SendMessageRequest,
) -> None:
    assert rt._serialize_send_message_request(
        send_request
    ) == _baseline_serialize_send_message_request(send_request)


def test_outbound_send_message_nonfinite_value_raises() -> None:
    for bad_num in (float('nan'), float('inf'), float('-inf')):
        req = SendMessageRequest(
            message=Message(
                message_id='m-bad',
                role=core_pb2.Role.ROLE_USER,
                parts=[Part(data=struct_pb2.Value(number_value=bad_num))],
            )
        )
        with pytest.raises(ValueError, match='Fail to serialize'):
            _baseline_serialize_send_message_request(req)
        with pytest.raises(ValueError, match='Fail to serialize'):
            rt._serialize_send_message_request(req)


@pytest.mark.parametrize(
    'push_req',
    [
        TaskPushNotificationConfig(
            id='cfg-1',
            task_id='task-123',
            url='https://cb.example.com',
            token='tok',
            authentication=core_pb2.AuthenticationInfo(
                scheme='Bearer', credentials='secret'
            ),
        ),
        TaskPushNotificationConfig(
            task_id='task-456', url='https://cb.example.com'
        ),
        TaskPushNotificationConfig(
            id='',
            task_id='task/with/slash',
            url='https://cb.example.com',
            authentication=core_pb2.AuthenticationInfo(),
        ),
    ],
)
def test_outbound_create_push_config_parity(
    push_req: TaskPushNotificationConfig,
) -> None:
    assert rt._serialize_create_push_config_request(
        push_req
    ) == _baseline_serialize_create_push_config(push_req)


def test_v03_proto_fallback_serializers_match_message_to_dict() -> None:
    send_proto = a2a_v0_3_pb2.SendMessageRequest(
        request=a2a_v0_3_pb2.Message(
            message_id='m1',
            context_id='c1',
            task_id='t1',
            role=a2a_v0_3_pb2.Role.ROLE_AGENT,
            content=[a2a_v0_3_pb2.Part(text='hi')],
        ),
    )
    core_req = conversions.to_core_send_message_request(
        types_v03.SendMessageRequest(
            id=0,
            params=types_v03.MessageSendParams(
                message=proto_utils.FromProto.message(send_proto.request)
            ),
        )
    )
    assert rt._serialize_send_message_request(core_req) == MessageToDict(
        send_proto
    )


# ---------------------------------------------------------------------------
# Single json.loads & SSE error / duplicate-key tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_send_stream_request_parses_json_once_per_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sse_lines = [
        json.dumps(
            {
                'statusUpdate': {
                    'taskId': 't1',
                    'contextId': 'c1',
                    'status': {
                        'state': 'TASK_STATE_WORKING',
                        'timestamp': '2026-07-15T14:22:33.123456Z',
                    },
                    'final': False,
                }
            }
        ),
        json.dumps(
            {
                'artifactUpdate': {
                    'taskId': 't1',
                    'artifact': {
                        'artifactId': 'a1',
                        'parts': [{'text': 'chunk'}],
                    },
                    'append': True,
                    'lastChunk': True,
                }
            }
        ),
        json.dumps(
            {
                'message': {
                    'messageId': 'm1',
                    'role': 'ROLE_AGENT',
                    'content': [{'text': 'done'}],
                }
            }
        ),
    ]

    async def fake_stream(*_args: Any, **_kwargs: Any):
        for line in sse_lines:
            yield line

    loads_calls = 0
    orig_loads = rt._json_loads

    def counting_loads(*args: Any, **kwargs: Any) -> Any:
        nonlocal loads_calls
        loads_calls += 1
        return orig_loads(*args, **kwargs)

    monkeypatch.setattr(rt, 'send_http_stream_request', fake_stream)
    monkeypatch.setattr(rt, '_json_loads', counting_loads)

    transport = _make_transport()
    events = [
        ev
        async for ev in transport._send_stream_request(
            'POST', '/v1/message:stream'
        )
    ]
    assert len(events) == 3
    assert loads_calls == len(sse_lines)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('sse_data', 'expected_exc'),
    [
        (
            '{"error": {"code": 404, "message": "missing", "details": [{"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": "TASK_NOT_FOUND"}]}}',
            TaskNotFoundError,
        ),
        (
            '{"error": {"code": 404, "message": "missing", "details": [{"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": "TASK_NOT_FOUND"}]}, "task": 999}',
            TaskNotFoundError,
        ),
        (
            '{"error": {"code": 404, "message": "dup1"}, "error": {"code": 404, "message": "dup2", "details": [{"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": "TASK_NOT_FOUND"}]}}',
            TaskNotFoundError,
        ),
        (
            '{"task": {"id": "t1"}, "task": {"id": "t2"}}',
            ParseError,
        ),
        (
            '{"statusUpdate": {"taskId": "t1", "metadata": {"a": 1, "a": 2}}}',
            ParseError,
        ),
        (
            '{not valid json',
            ParseError,
        ),
        (
            '[1, 2, 3]',
            ParseError,
        ),
        (
            '"not-an-object"',
            ValueError,
        ),
    ],
)
async def test_send_stream_request_error_and_duplicate_key_semantics(
    monkeypatch: pytest.MonkeyPatch,
    sse_data: str,
    expected_exc: type[Exception],
) -> None:
    async def fake_stream(*_args: Any, **_kwargs: Any):
        yield sse_data

    monkeypatch.setattr(rt, 'send_http_stream_request', fake_stream)
    transport = _make_transport()
    with pytest.raises(expected_exc):
        async for _ in transport._send_stream_request(
            'POST', '/v1/message:stream'
        ):
            pass


@pytest.mark.asyncio
async def test_send_stream_request_recursion_error_raises_parse_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_stream(*_args: Any, **_kwargs: Any):
        yield '[' * 2000 + ']' * 2000

    monkeypatch.setattr(rt, 'send_http_stream_request', fake_stream)
    transport = _make_transport()
    with pytest.raises(ParseError):
        async for _ in transport._send_stream_request(
            'POST', '/v1/message:stream'
        ):
            pass


# ---------------------------------------------------------------------------
# Inbound edge cases: timestamps, enums, oneofs, surrogates, depth, file/data
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    'timestamp',
    [
        '0001-01-01T00:00:00Z',
        '1970-01-01T00:00:00Z',
        '1970-01-01T00:00:00.000Z',
        '1970-01-01T00:00:00.123456Z',
        '1970-01-01T00:00:00.123456789Z',
        '2000-02-29T23:59:59.999999999Z',
        '2024-02-29T12:34:56.789Z',
        '9999-12-31T23:59:59.999999999Z',
        '2025-06-15T10:20:30+09:00',
        '2025-06-15T10:20:30-05:30',
        '2025-06-15t10:20:30z',
        '2025-06-15 10:20:30Z',
        '1900-02-29T00:00:00Z',
        '2023-02-29T12:34:56Z',
        '2025-04-31T00:00:00Z',
        '2025-04-30T24:00:00Z',
        '2025-04-30T00:00:60Z',
        '2025-06-15T10:20:30.1234Z',
        '2025-06-15T10:20:30.1234567890Z',
        'not-a-timestamp',
        '',
    ],
)
def test_timestamp_parsing_parity(timestamp: str) -> None:
    payload = {
        'statusUpdate': {'taskId': 't1', 'status': {'timestamp': timestamp}}
    }
    res_base = _capture_exc(_baseline_parse_stream_response, payload)
    res_opt = _capture_exc(rt._parse_v03_stream_response_to_core, payload)
    assert res_base[0] == res_opt[0]
    if res_base[0] == 'ok':
        _assert_proto_bytes_equal(res_opt[1], res_base[1])


@pytest.mark.parametrize(
    'enum_value',
    [
        'TASK_STATE_SUBMITTED',
        'TASK_STATE_CANCELLED',
        'TASK_STATE_COMPLETED',
        'TASK_STATE_UNKNOWN_FUTURE',
        '3',
        '99',
        2,
        99,
        True,
        False,
        None,
        '9999999999999999999999999',
        10**25,
        [],
        1.5,
    ],
)
def test_open_enum_parsing_parity(enum_value: Any) -> None:
    payload = {
        'task': {
            'id': 't1',
            'status': {'state': enum_value},
            'history': [{'messageId': 'm1', 'role': enum_value}],
        }
    }
    res_base = _capture_exc(_baseline_parse_task, payload)
    res_opt = _capture_exc(rt._parse_v03_task_to_core, payload)
    assert res_base[0] == res_opt[0]
    if res_base[0] == 'ok':
        _assert_proto_bytes_equal(res_opt[1], res_base[1])


@pytest.mark.parametrize(
    'payload',
    [
        {
            'message': {
                'messageId': 'm1',
                'role': 'ROLE_USER',
                'content': [{'text': 'ok', 'data': None}],
            }
        },
        {
            'message': {
                'messageId': 'm1',
                'role': 'ROLE_USER',
                'content': [{'file': {}}],
            }
        },
        {
            'message': {
                'messageId': 'm1',
                'role': 'ROLE_USER',
                'content': [{'data': {}}],
            }
        },
        {
            'message': {
                'messageId': 'm1',
                'role': 'ROLE_USER',
                'content': [
                    {
                        'data': {'data': {'value': 'compat-scalar'}},
                        'metadata': {'data_part_compat': True, 'keep': 1},
                    }
                ],
            }
        },
        {
            'message': {
                'messageId': 'm1',
                'role': 'ROLE_USER',
                'content': [
                    {
                        'data': {'data': {'value': [1, True, None]}},
                        'metadata': {'data_part_compat': True},
                    }
                ],
            }
        },
        {
            'message': {
                'messageId': 'm1',
                'role': 'ROLE_USER',
                'content': [
                    {
                        'data': {'data': {}},
                        'metadata': {'data_part_compat': True},
                    }
                ],
            }
        },
        {
            'message': {
                'messageId': 'm1',
                'role': 'ROLE_USER',
                'content': [{'text': 'a', 'data': {'data': {'k': 1}}}],
            }
        },
        {
            'message': {
                'messageId': 'm1',
                'role': 'ROLE_USER',
                'content': [
                    {'file': {'fileWithUri': 'u', 'fileWithBytes': 'YQ=='}}
                ],
            }
        },
        {
            'message': {
                'messageId': 'm1',
                'role': 'ROLE_USER',
                'content': [{'file': {'fileWithBytes': '!!!not-b64!!!'}}],
            }
        },
        {
            'message': {
                'messageId': 'm1',
                'role': 'ROLE_USER',
                'content': [{'file': {'fileWithBytes': '_w'}}],
            }
        },
        {
            'message': {
                'messageId': 'm1',
                'role': 'ROLE_USER',
                'content': [{'file': {'fileWithBytes': 'YQ'}}],
            }
        },
        {
            'message': {
                'messageId': 'm1',
                'role': 'ROLE_USER',
                'content': [{}],
            }
        },
        {
            'message': {
                'messageId': 'm1',
                'role': 'ROLE_USER',
                'content': [
                    {'file': {'fileWithBytes': 'YQ'}},
                    {},
                ],
            }
        },
        {'message': {'messageId': 'm1', 'metadata': {}}},
        {'message': {'messageId': 'm1', 'metadata': 'not-a-dict'}},
        {'message': {'messageId': 'm1', 'extensions': [None]}},
        {'message': {'messageId': 'm1', '[ext.field]': 'x'}},
        {'task': {'id': '\ud800'}},
        {'task': {'id': 'ok-\U0001f680'}},
        {'statusUpdate': {'taskId': 't1', 'final': 'true'}},
        {'statusUpdate': {'taskId': 't1', 'final': 1}},
        {'statusUpdate': {'taskId': 't1'}},
        {'artifactUpdate': {'taskId': 't1', 'lastChunk': 0}},
        {'artifactUpdate': {'taskId': 't1'}},
        {},
        {'task': None},
        {'task': {'id': 't1'}, 'message': {'messageId': 'm1'}},
        {'task': {'status': {'state': 'TASK_STATE_WORKING'}}, 'extra': 123},
    ],
)
def test_inbound_edge_case_parity(payload: Any) -> None:
    res_base = _capture_exc(_baseline_parse_stream_response, payload)
    res_opt = _capture_exc(rt._parse_v03_stream_response_to_core, payload)
    assert res_base == res_opt
    if res_base[0] == 'ok':
        _assert_proto_bytes_equal(res_opt[1], res_base[1])


def test_push_config_error_precedence_and_validation() -> None:
    bad_name = {'name': 'invalid-name', 'pushNotificationConfig': {'url': 123}}
    with pytest.raises(ParseError):
        _baseline_parse_push_config(bad_name)
    with pytest.raises(ParseError):
        rt._parse_v03_task_push_config_to_core(bad_name)

    bad_name_valid_body = {
        'name': 'invalid-name',
        'pushNotificationConfig': {'url': 'https://cb.example.com'},
    }
    with pytest.raises(InvalidParamsError):
        _baseline_parse_push_config(bad_name_valid_body)
    with pytest.raises(InvalidParamsError):
        rt._parse_v03_task_push_config_to_core(bad_name_valid_body)


def test_recursion_depth_boundary_parity() -> None:
    def make_nested(depth: int) -> dict[str, Any]:
        current: dict[str, Any] = {'leaf': 1}
        for _ in range(depth):
            current = {'n': current}
        return current

    for depth in (50, 96, 97, 105):
        payload = {
            'message': {
                'messageId': 'm1',
                'role': 'ROLE_USER',
                'metadata': make_nested(depth),
            }
        }
        res_base = _capture_exc(_baseline_parse_stream_response, payload)
        res_opt = _capture_exc(rt._parse_v03_stream_response_to_core, payload)
        assert res_base == res_opt
        if res_base[0] == 'ok':
            _assert_proto_bytes_equal(res_opt[1], res_base[1])


def test_non_dict_top_level_parity() -> None:
    for bad_input in ('not-a-dict', [], [1, 2, 3], 123, None):
        res_base = _capture_exc(_baseline_parse_stream_response, bad_input)
        res_opt = _capture_exc(rt._parse_v03_stream_response_to_core, bad_input)
        assert res_base == res_opt
        if res_base[0] == 'ok':
            _assert_proto_bytes_equal(res_opt[1], res_base[1])


def test_randomized_differential_equivalence_suite() -> None:
    rng = random.Random(20270102)

    def rand_meta() -> dict[str, Any]:
        return rng.choice(
            [
                {},
                {
                    'a': 1,
                    'b': 'str',
                    'c': True,
                    'd': None,
                    'e': [1, False, 'x'],
                },
                {'nested': {'k': 2.5}},
            ]
        )

    def rand_part() -> dict[str, Any]:
        kind = rng.choice(
            [
                'text',
                'file_uri',
                'file_bytes',
                'file_empty',
                'data_dict',
                'data_empty',
                'data_compat_str',
                'data_compat_list',
                'data_compat_missing',
                'empty',
            ]
        )
        meta = rand_meta()
        d: dict[str, Any]
        if kind == 'text':
            d = {'text': rng.choice(['hello', '', 'unicode-value'])}
        elif kind == 'file_uri':
            d = {
                'file': {
                    'fileWithUri': 'https://example.com/f',
                    'mimeType': 'text/plain',
                    'name': 'f.txt',
                    'unknown': 1,
                }
            }
        elif kind == 'file_bytes':
            raw = rng.choice([b'', b'hello', b'\x00\x01'])
            encoded = base64.b64encode(raw).decode('ascii').rstrip('=')
            d = {'file': {'file_with_bytes': encoded}}
        elif kind == 'file_empty':
            d = {'file': {}}
        elif kind == 'data_dict':
            d = {
                'data': {'data': rng.choice([{'x': 1, 'y': [True, None]}, {}])}
            }
        elif kind == 'data_empty':
            d = {'data': {}}
        elif kind == 'data_compat_str':
            meta = {**meta, 'data_part_compat': True}
            d = {'data': {'data': {'value': 'compat-val'}}}
        elif kind == 'data_compat_list':
            meta = {**meta, 'data_part_compat': True}
            d = {'data': {'data': {'value': [1, 'two']}}}
        elif kind == 'data_compat_missing':
            meta = {**meta, 'data_part_compat': True}
            d = {'data': {'data': {}}}
        else:
            d = {}
        if meta or rng.random() < 0.3:
            d['metadata'] = meta
        return d

    def rand_msg() -> dict[str, Any]:
        return {
            'messageId': f'm-{rng.randint(1, 5)}',
            'contextId': rng.choice(['c1', '']),
            'role': rng.choice(
                ['ROLE_USER', 'ROLE_AGENT', 'ROLE_UNSPECIFIED', '1', 2]
            ),
            'content': [rand_part() for _ in range(rng.randint(0, 2))],
            'metadata': rand_meta() if rng.random() < 0.5 else None,
            'extensions': rng.choice([[], ['e1'], None]),
            'extra': True,
        }

    def rand_task() -> dict[str, Any]:
        return {
            'id': f't-{rng.randint(1, 5)}',
            'contextId': rng.choice(['c1', '']),
            'status': {
                'state': rng.choice(
                    [
                        'TASK_STATE_SUBMITTED',
                        'TASK_STATE_WORKING',
                        'TASK_STATE_COMPLETED',
                        'TASK_STATE_CANCELLED',
                        'TASK_STATE_FAILED',
                        '3',
                    ]
                ),
                'timestamp': rng.choice(
                    [
                        '2026-07-15T14:22:33Z',
                        '2026-07-15T14:22:33.123456Z',
                        '2026-07-15T14:22:33+02:00',
                        None,
                    ]
                ),
                'message': rand_msg() if rng.random() < 0.5 else None,
            }
            if rng.random() < 0.7
            else None,
            'artifacts': [
                {
                    'artifactId': f'a-{rng.randint(1, 3)}',
                    'name': 'art',
                    'parts': [rand_part() for _ in range(rng.randint(0, 2))],
                    'metadata': rand_meta() if rng.random() < 0.4 else None,
                }
                for _ in range(rng.randint(0, 2))
            ],
            'history': [rand_msg() for _ in range(rng.randint(0, 2))],
            'metadata': rand_meta() if rng.random() < 0.4 else None,
        }

    for _ in range(60):
        t = rand_task()
        for base_fn, opt_fn, data in (
            (
                _baseline_parse_stream_response,
                rt._parse_v03_stream_response_to_core,
                {'task': t},
            ),
            (
                _baseline_parse_send_message_response,
                rt._parse_v03_send_message_response_to_core,
                {'task': t},
            ),
            (_baseline_parse_task, rt._parse_v03_task_to_core, t),
        ):
            rb = _capture_exc(base_fn, data)
            ro = _capture_exc(opt_fn, data)
            assert rb == ro
            if rb[0] == 'ok':
                _assert_proto_bytes_equal(ro[1], rb[1])

    # Verify binascii.Error is preserved on unpadded raw bytes
    bad_inner_b64 = {
        'message': {
            'messageId': 'm1',
            'role': 'ROLE_USER',
            'content': [{'file': {'fileWithBytes': 'YQ'}}],
        }
    }
    with pytest.raises(binascii.Error):
        rt._parse_v03_stream_response_to_core(bad_inner_b64)


# ---------------------------------------------------------------------------
# Transport method parity: apply_history_length & subscribe 405 fallback
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_apply_history_length_preserved_across_transport_methods(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    task_json = {
        'id': 't1',
        'contextId': 'c1',
        'status': {'state': 'TASK_STATE_COMPLETED'},
        'history': [
            {
                'messageId': f'm{i}',
                'role': 'ROLE_USER',
                'content': [{'text': f'msg {i}'}],
            }
            for i in range(4)
        ],
    }

    async def fake_send_message_http(
        *_args: Any, **_kwargs: Any
    ) -> dict[str, Any]:
        return {'task': task_json}

    monkeypatch.setattr(rt, 'send_http_request', fake_send_message_http)
    transport = _make_transport()

    send_resp = await transport.send_message(
        SendMessageRequest(
            message=Message(
                message_id='req-1',
                role=core_pb2.Role.ROLE_USER,
                parts=[Part(text='hi')],
            ),
            configuration=SendMessageConfiguration(history_length=2),
        )
    )
    assert [m.message_id for m in send_resp.task.history] == ['m2', 'm3']

    async def fake_send_task_http(
        *_args: Any, **_kwargs: Any
    ) -> dict[str, Any]:
        return task_json

    monkeypatch.setattr(rt, 'send_http_request', fake_send_task_http)

    got_zero = await transport.get_task(
        GetTaskRequest(id='t1', history_length=0)
    )
    assert list(got_zero.history) == []

    got_one = await transport.get_task(
        GetTaskRequest(id='t1', history_length=1)
    )
    assert [m.message_id for m in got_one.history] == ['m3']

    cancelled = await transport.cancel_task(CancelTaskRequest(id='t1'))
    assert len(cancelled.history) == 4


@pytest.mark.asyncio
async def test_subscribe_405_fallback_and_push_config_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_methods: list[str] = []

    async def fake_stream(
        _client: Any, method: str, _url: str, *_a: Any, **_kw: Any
    ):
        seen_methods.append(method)
        if method == 'POST':
            req = httpx.Request(
                'POST', 'http://example.com/v1/tasks/t1:subscribe'
            )
            resp = httpx.Response(405, request=req)
            err = A2AClientError('Method Not Allowed')
            err.__cause__ = httpx.HTTPStatusError(
                '405', request=req, response=resp
            )
            raise err
        yield json.dumps(
            {
                'statusUpdate': {
                    'taskId': 't1',
                    'status': {'state': 'TASK_STATE_COMPLETED'},
                    'final': True,
                }
            }
        )

    monkeypatch.setattr(rt, 'send_http_stream_request', fake_stream)
    transport = _make_transport()
    events_1 = [
        e async for e in transport.subscribe(SubscribeToTaskRequest(id='t1'))
    ]
    events_2 = [
        e async for e in transport.subscribe(SubscribeToTaskRequest(id='t1'))
    ]
    assert seen_methods == ['POST', 'GET', 'GET']
    assert len(events_1) == 1
    assert len(events_2) == 1

    async def fake_send_http(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {
            'configs': [
                {
                    'name': 'tasks/t1/pushNotificationConfigs/cfg-1',
                    'pushNotificationConfig': {
                        'id': 'cfg-1',
                        'url': 'https://cb.example.com',
                    },
                }
            ],
            'nextPageToken': 'tok-2',
        }

    monkeypatch.setattr(rt, 'send_http_request', fake_send_http)
    listed = await transport.list_task_push_notification_configs(
        ListTaskPushNotificationConfigsRequest(task_id='t1', page_size=10)
    )
    assert len(listed.configs) == 1
    assert listed.configs[0].task_id == 't1'
    assert listed.next_page_token == 'tok-2'


def test_lead_regression_empty_request_sse_scalars_and_status_overwrite() -> (
    None
):
    # 1. SendMessageRequest without message set must match baseline {'message': {'role': 'ROLE_AGENT'}}
    empty_req = SendMessageRequest()
    assert rt._serialize_send_message_request(
        empty_req
    ) == _baseline_serialize_send_message_request(empty_req)

    # 2. TaskStatus containing both 'message' and 'update' must replace, not append
    both_status = {
        'task': {
            'id': 't1',
            'status': {
                'state': 'TASK_STATE_COMPLETED',
                'message': {
                    'messageId': 'm1',
                    'role': 'ROLE_USER',
                    'content': [{'file': {'fileWithBytes': '!!!'}}],
                },
                'update': {
                    'messageId': 'm2',
                    'role': 'ROLE_AGENT',
                    'content': [{'text': 'ok'}],
                },
            },
        }
    }
    _assert_proto_bytes_equal(
        rt._parse_v03_send_message_response_to_core(both_status),
        _baseline_parse_send_message_response(both_status),
    )

    # 3. ListTaskPushNotificationConfigResponse raises ParseError over deferred InvalidParamsError
    mixed_configs = {
        'configs': [
            {'name': 'invalid-name'},
            {
                'name': 'tasks/t1/pushNotificationConfigs/c1',
                'pushNotificationConfig': {'id': 12345},
            },
        ]
    }
    with pytest.raises(ParseError):
        rt._parse_v03_list_task_push_configs_to_core(mixed_configs)


@pytest.mark.asyncio
async def test_lead_regression_sse_non_dict_json_raises_parse_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for raw in ('123', 'null', 'true'):

        async def fake_stream(*_a: Any, s: str = raw, **_kw: Any):
            yield s

        monkeypatch.setattr(rt, 'send_http_stream_request', fake_stream)
        transport = _make_transport()
        with pytest.raises(ParseError):
            _ = [
                e
                async for e in transport._send_stream_request(
                    'POST', '/v1/message:stream'
                )
            ]


def test_edge_branch_validation_and_parity() -> None:
    # Non-UTC timestamp fallback (offset, leap year 2000, invalid 1900)
    for ts in (
        '2000-02-29T12:00:00.123456Z',
        '2025-01-01T00:00:00+02:00',
        '0001-01-01T00:00:00Z',
        '9999-12-31T23:59:59.999999999Z',
    ):
        payload = {
            'task': {
                'id': 't1',
                'status': {'state': 'TASK_STATE_SUBMITTED', 'timestamp': ts},
            }
        }
        _assert_proto_bytes_equal(
            rt._parse_v03_send_message_response_to_core(payload),
            _baseline_parse_send_message_response(payload),
        )

    for bad_ts in (
        '1900-02-29T12:00:00Z',
        '2025-01-01t00:00:00z',
        '2025-01-01 00:00:00Z',
        12345,
    ):
        payload = {'task': {'id': 't1', 'status': {'timestamp': bad_ts}}}
        assert _capture_exc(
            rt._parse_v03_send_message_response_to_core, payload
        ) == _capture_exc(_baseline_parse_send_message_response, payload)

    # Non-finite floats, deep nesting, bad enums, bad bools, extension keys, bad bytes
    nan_req = SendMessageRequest(
        message=Message(
            message_id='m1',
            role=core_pb2.Role.ROLE_USER,
            parts=[
                Part(
                    data=struct_pb2.Value(number_value=float('inf')),
                    metadata=struct_pb2.Struct(
                        fields={
                            'x': struct_pb2.Value(number_value=float('nan'))
                        }
                    ),
                )
            ],
        )
    )
    assert _capture_exc(
        rt._serialize_send_message_request, nan_req
    ) == _capture_exc(_baseline_serialize_send_message_request, nan_req)

    # Create push config with empty id and authentication
    push_empty = TaskPushNotificationConfig(
        task_id='t1',
        url='https://cb.example.com',
        authentication=AuthenticationInfo(scheme='', credentials='cred'),
    )
    assert rt._serialize_create_push_config_request(
        push_empty
    ) == _baseline_serialize_create_push_config(push_empty)

    # Bad scalar / enum / extension / depth cases
    bad_payloads: list[dict[str, Any]] = [
        {'message': {'messageId': 'm1', 'role': -99999999999}},
        {'message': {'messageId': 'm1', 'role': []}},
        {'message': {'messageId': 'm1', 'extensions': 'not-a-list'}},
        {'message': {'messageId': 'm1', 'extensions': [None]}},
        {'message': {'messageId': 'm1', '[ext]': 'x'}},
        {
            'message': {
                'messageId': 'm1',
                'content': [{'file': {'fileWithBytes': 123}}],
            }
        },
        {
            'message': {
                'messageId': 'm1',
                'content': [{'text': 'ok', 'metadata': {'k': 'v'}}],
            }
        },
        {
            'statusUpdate': {
                'taskId': 't1',
                'final': 'not-bool',
                'status': {'state': 'TASK_STATE_COMPLETED'},
            }
        },
        {
            'artifactUpdate': {
                'taskId': 't1',
                'append': True,
                'lastChunk': False,
                'artifact': {'artifactId': 'a1', 'parts': [{'text': 'x'}]},
            }
        },
        {
            'statusUpdate': {
                'status': {
                    'state': 'TASK_STATE_COMPLETED',
                }
            }
        },
        {
            'artifactUpdate': {},
        },
        {
            'configs': [
                {
                    'name': 'tasks/t1/pushNotificationConfigs/c1',
                    'pushNotificationConfig': {
                        'url': 'https://cb.example.com',
                        'token': 'tk',
                        'authentication': {
                            'schemes': ['Bearer'],
                            'credentials': 'c',
                        },
                    },
                }
            ]
        },
    ]
    for payload in bad_payloads:
        if 'statusUpdate' in payload or 'artifactUpdate' in payload:
            res_opt = _capture_exc(
                rt._parse_v03_stream_response_to_core, payload
            )
            res_base = _capture_exc(_baseline_parse_stream_response, payload)
        elif 'configs' in payload:
            res_opt = _capture_exc(
                rt._parse_v03_list_task_push_configs_to_core, payload
            )
            res_base = _capture_exc(_baseline_parse_list_push_configs, payload)
        else:
            res_opt = _capture_exc(
                rt._parse_v03_send_message_response_to_core, payload
            )
            res_base = _capture_exc(
                _baseline_parse_send_message_response, payload
            )
        assert res_opt == res_base

    # Verify _raise_in_band_error helper preserves error behavior
    transport = _make_transport()
    transport._raise_in_band_error('not-json')
    with pytest.raises(A2AClientError):
        transport._raise_in_band_error(
            json.dumps({'error': {'code': -32602, 'message': 'bad'}})
        )


@pytest.mark.asyncio
async def test_push_config_roundtrip_endpoints(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = {
        'name': 'tasks/t1/pushNotificationConfigs/cfg-1',
        'pushNotificationConfig': {
            'id': 'cfg-1',
            'url': 'https://cb.example.com',
            'token': 'tok',
            'authentication': {'schemes': ['Bearer'], 'credentials': 'sec'},
        },
    }

    async def fake_send_http(*_a: Any, **_kw: Any) -> dict[str, Any]:
        return payload

    monkeypatch.setattr(rt, 'send_http_request', fake_send_http)
    transport = _make_transport()
    created = await transport.create_task_push_notification_config(
        TaskPushNotificationConfig(
            id='cfg-1',
            task_id='t1',
            url='https://cb.example.com',
            token='tok',
            authentication=AuthenticationInfo(
                scheme='Bearer', credentials='sec'
            ),
        )
    )
    fetched = await transport.get_task_push_notification_config(
        GetTaskPushNotificationConfigRequest(task_id='t1', id='cfg-1')
    )
    _assert_proto_bytes_equal(created, fetched)
    assert created.task_id == 't1'
    assert created.id == 'cfg-1'
    assert created.authentication.scheme == 'Bearer'
