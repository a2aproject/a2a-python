"""Differential and boundary tests for BasePushNotificationSender optimizations."""

import asyncio

from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from a2a import plugins
from a2a.plugins import PushPlugin, PushRequest, PushResult
from a2a.server.tasks import base_push_notification_sender as push_mod
from a2a.server.tasks.base_push_notification_sender import (
    BasePushNotificationSender,
)
from a2a.types.a2a_pb2 import (
    Artifact,
    Message,
    Part,
    Role,
    StreamResponse,
    Task,
    TaskArtifactUpdateEvent,
    TaskPushNotificationConfig,
    TaskState,
    TaskStatus,
    TaskStatusUpdateEvent,
)
from a2a.utils._httpx_compat import httpx_lib
from a2a.utils.proto_utils import to_stream_response
from google.protobuf import struct_pb2, timestamp_pb2
from google.protobuf.json_format import MessageToDict, SerializeToJsonError


pytestmark = pytest.mark.httpx2


def _make_value(v) -> struct_pb2.Value:
    val = struct_pb2.Value()
    if v is None:
        val.null_value = struct_pb2.NULL_VALUE
    elif isinstance(v, bool):
        val.bool_value = v
    elif isinstance(v, (int, float)):
        val.number_value = float(v)
    elif isinstance(v, str):
        val.string_value = v
    elif isinstance(v, list):
        val.list_value.values.extend(_make_value(x) for x in v)
    elif isinstance(v, dict):
        for k, item in v.items():
            val.struct_value.fields[k].CopyFrom(_make_value(item))
    return val


def _make_struct(d: dict) -> struct_pb2.Struct:
    s = struct_pb2.Struct()
    for k, v in d.items():
        s.fields[k].CopyFrom(_make_value(v))
    return s


def _sample_events() -> list:
    empty_meta_msg = Message(message_id='m-empty-meta')
    empty_meta_msg.metadata.CopyFrom(struct_pb2.Struct())

    rich_task = Task(
        id='task-rich',
        context_id='ctx-rich',
        status=TaskStatus(
            state=TaskState.TASK_STATE_COMPLETED,
            timestamp=timestamp_pb2.Timestamp(seconds=1_700_000_000, nanos=0),
            message=Message(
                message_id='status-msg',
                role=Role.ROLE_AGENT,
                parts=[Part(text='All done.')],
            ),
        ),
        artifacts=[
            Artifact(
                artifact_id='art-1',
                name='output.txt',
                description='Primary output',
                parts=[
                    Part(text='hello'),
                    Part(raw=b'\x00\x01\xfe\xff'),
                    Part(
                        url='https://example.com/file.bin',
                        media_type='application/octet-stream',
                        filename='file.bin',
                    ),
                    Part(
                        data=_make_value(
                            {
                                's': 'val',
                                'n': 42.5,
                                'b': True,
                                'f': False,
                                'z': 0,
                                'null': None,
                                'arr': [1, 'two', None, {'nested': 'ok'}],
                            }
                        )
                    ),
                ],
                metadata=_make_struct({'k': 'v', 'empty_list': []}),
                extensions=['https://ext.example/a'],
            ),
            Artifact(),
        ],
        history=[
            Message(
                message_id='m-1',
                context_id='ctx-rich',
                task_id='task-rich',
                role=Role.ROLE_USER,
                parts=[
                    Part(text=''),
                    Part(raw=b''),
                    Part(url=''),
                    Part(),
                    Part(data=struct_pb2.Value()),
                    Part(data=_make_value(None)),
                ],
                extensions=['ext-1', 'ext-2'],
                reference_task_ids=['ref-1', 'ref-2'],
                metadata=_make_struct({'turn': 1}),
            ),
            Message(role=Role.ROLE_AGENT),
            empty_meta_msg,
        ],
        metadata=_make_struct({'env': 'test', 'nested': {'a': [1, 2]}}),
    )

    empty_status_task = Task(
        id='task-unspec',
        status=TaskStatus(state=TaskState.TASK_STATE_UNSPECIFIED),
    )

    empty_task = Task()

    status_events = [
        TaskStatusUpdateEvent(task_id=f't-{st}', status=TaskStatus(state=st))
        for st in (
            TaskState.TASK_STATE_UNSPECIFIED,
            TaskState.TASK_STATE_SUBMITTED,
            TaskState.TASK_STATE_WORKING,
            TaskState.TASK_STATE_INPUT_REQUIRED,
            TaskState.TASK_STATE_AUTH_REQUIRED,
            TaskState.TASK_STATE_COMPLETED,
            TaskState.TASK_STATE_FAILED,
            TaskState.TASK_STATE_CANCELED,
            TaskState.TASK_STATE_REJECTED,
        )
    ]
    status_events.append(
        TaskStatusUpdateEvent(
            task_id='t-ts-ms',
            context_id='ctx-1',
            status=TaskStatus(
                state=TaskState.TASK_STATE_WORKING,
                timestamp=timestamp_pb2.Timestamp(
                    seconds=1_700_000_000, nanos=123_000_000
                ),
            ),
            metadata=_make_struct({'progress': 0.5}),
        )
    )
    status_events.append(
        TaskStatusUpdateEvent(
            task_id='t-ts-us',
            status=TaskStatus(
                state=TaskState.TASK_STATE_WORKING,
                timestamp=timestamp_pb2.Timestamp(
                    seconds=-1, nanos=123_456_000
                ),
            ),
        )
    )
    status_events.append(
        TaskStatusUpdateEvent(
            task_id='t-ts-ns',
            status=TaskStatus(
                state=TaskState.TASK_STATE_WORKING,
                timestamp=timestamp_pb2.Timestamp(seconds=0, nanos=123_456_789),
            ),
        )
    )

    artifact_events = [
        TaskArtifactUpdateEvent(task_id='t-a1'),
        TaskArtifactUpdateEvent(
            task_id='t-a2',
            context_id='ctx-a2',
            artifact=Artifact(
                artifact_id='art-chunk',
                parts=[Part(text='chunk', media_type='text/plain')],
            ),
            append=True,
            last_chunk=True,
            metadata=_make_struct({'seq': 3}),
        ),
    ]

    messages = [
        Message(),
        Message(
            message_id='m-direct',
            context_id='c-1',
            task_id='t-1',
            role=Role.ROLE_AGENT,
            parts=[Part(text='reply')],
            metadata=_make_struct({'ok': True}),
            extensions=['e1'],
            reference_task_ids=['r1'],
        ),
    ]

    return [
        rich_task,
        empty_status_task,
        empty_task,
        *status_events,
        *artifact_events,
        *messages,
    ]


@pytest.mark.parametrize('event', _sample_events())
def test_serialize_event_matches_message_to_dict_exactly(event) -> None:
    expected = MessageToDict(to_stream_response(event))
    actual = push_mod._serialize_event(event)
    assert actual == expected


@pytest.mark.parametrize(
    'bad_number',
    [float('nan'), float('inf'), float('-inf')],
    ids=['nan', 'pos-inf', 'neg-inf'],
)
def test_serialize_event_rejects_non_finite_value_numbers_like_message_to_dict(
    bad_number: float,
) -> None:
    part = Part(data=struct_pb2.Value(number_value=bad_number))
    event = Task(id='t-nan', metadata=_make_struct({'x': bad_number}))
    with pytest.raises(SerializeToJsonError):
        MessageToDict(to_stream_response(event))
    with pytest.raises(SerializeToJsonError):
        push_mod._serialize_event(event)

    msg_event = Message(message_id='m', parts=[part])
    with pytest.raises(SerializeToJsonError):
        MessageToDict(to_stream_response(msg_event))
    with pytest.raises(SerializeToJsonError):
        push_mod._serialize_event(msg_event)


def test_serialize_event_fallback_for_unknown_type() -> None:
    fallback_stream = StreamResponse(task=Task(id='fallback-1'))
    sentinel = MagicMock()
    with patch.object(
        push_mod,
        'MessageToDict',
        return_value={'task': {'id': 'fallback-1'}},
    ) as mtd_mock:
        assert push_mod._serialize_event(sentinel) == {
            'task': {'id': 'fallback-1'}
        }
    mtd_mock.assert_called_once()
    assert mtd_mock.call_args.args[0] == StreamResponse()
    assert fallback_stream.task.id == 'fallback-1'


class _FakeResponse:
    def __init__(self, status_code: int = 200) -> None:
        self.status_code = status_code

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f'HTTP {self.status_code}')


@pytest.mark.asyncio
async def test_multi_subscriber_fanout_serializes_event_once() -> None:
    ts = datetime(2026, 1, 2, tzinfo=timezone.utc)
    event = Task(
        id='t-fanout',
        context_id='c-fanout',
        status=TaskStatus(state=TaskState.TASK_STATE_COMPLETED, timestamp=ts),
    )
    configs = [
        TaskPushNotificationConfig(
            id=f'cfg-{i}', url=f'http://hook.example/{i}', token=f'tok-{i}'
        )
        for i in range(5)
    ]
    store = AsyncMock()
    store.get_info_for_dispatch.return_value = configs
    client = AsyncMock(spec=httpx_lib.AsyncClient)
    client.post.return_value = _FakeResponse(200)
    sender = BasePushNotificationSender(client, store)

    with patch.object(
        push_mod, '_serialize_event', wraps=push_mod._serialize_event
    ) as spy:
        await sender.send_notification(event.id, event)

    assert spy.call_count == 1
    assert client.post.await_count == 5
    expected_payload = MessageToDict(to_stream_response(event))
    for i, cfg in enumerate(configs):
        client.post.assert_any_call(
            cfg.url,
            json=expected_payload,
            headers={'X-A2A-Notification-Token': f'tok-{i}'},
        )


@pytest.mark.asyncio
async def test_rejected_or_skipped_notifications_do_not_serialize_event() -> (
    None
):
    event = Task(
        id='t-skip', status=TaskStatus(state=TaskState.TASK_STATE_WORKING)
    )
    configs = [
        TaskPushNotificationConfig(id='c1', url='http://rejected.example/hook'),
        TaskPushNotificationConfig(id='c2', url='http://skipped.example/hook'),
    ]
    store = AsyncMock()
    store.get_info_for_dispatch.return_value = configs
    client = AsyncMock(spec=httpx_lib.AsyncClient)

    class SkipPlugin(PushPlugin):
        async def before_push_send(self, request: PushRequest) -> None:
            request.skip = True

    async def allow_only_second(url: str) -> bool:
        return url == 'http://skipped.example/hook'

    sender = BasePushNotificationSender(
        client,
        store,
        push_url_validator=allow_only_second,
        plugins=plugins.sequential(SkipPlugin()),
    )

    with patch.object(
        push_mod, '_serialize_event', wraps=push_mod._serialize_event
    ) as spy:
        await sender.send_notification(event.id, event)

    assert spy.call_count == 0
    client.post.assert_not_called()


@pytest.mark.asyncio
async def test_single_subscriber_skips_asyncio_gather_and_preserves_warning() -> (
    None
):
    event = Task(
        id='t-single', status=TaskStatus(state=TaskState.TASK_STATE_COMPLETED)
    )
    config = TaskPushNotificationConfig(id='c1', url='http://hook.example/one')
    store = AsyncMock()
    store.get_info_for_dispatch.return_value = [config]
    client = AsyncMock(spec=httpx_lib.AsyncClient)
    client.post.return_value = _FakeResponse(500)
    sender = BasePushNotificationSender(client, store)

    with (
        patch.object(asyncio, 'gather', wraps=asyncio.gather) as gather_spy,
        patch.object(push_mod.logger, 'warning') as warn_mock,
    ):
        await sender.send_notification(event.id, event)

    gather_spy.assert_not_called()
    warn_mock.assert_called_once()
    client.post.assert_awaited_once_with(
        config.url,
        json=MessageToDict(to_stream_response(event)),
        headers={},
    )


@pytest.mark.asyncio
async def test_direct_three_arg_dispatch_remains_compatible_and_plugin_timing_works() -> (
    None
):
    event = Task(
        id='t-3arg', status=TaskStatus(state=TaskState.TASK_STATE_COMPLETED)
    )
    config = TaskPushNotificationConfig(
        id='c1', url='http://hook.example/direct'
    )
    store = AsyncMock()
    client = AsyncMock(spec=httpx_lib.AsyncClient)
    client.post.return_value = _FakeResponse(200)

    seen_results: list[PushResult] = []

    class CapturePushPlugin(PushPlugin):
        async def on_push_sent(self, result: PushResult) -> None:
            seen_results.append(result)

    sender = BasePushNotificationSender(
        client, store, plugins=plugins.sequential(CapturePushPlugin())
    )
    ok = await sender._dispatch_notification(event, config, event.id)

    assert ok is True
    assert len(seen_results) == 1
    assert seen_results[0].status_code == 200
    assert seen_results[0].error is None
    assert seen_results[0].duration_s >= 0.0


@pytest.mark.asyncio
async def test_serialization_error_is_caught_logged_and_reported() -> None:
    bad_event = Task(id='t-bad', metadata=_make_struct({'v': float('nan')}))
    config = TaskPushNotificationConfig(id='c1', url='http://hook.example/bad')
    store = AsyncMock()
    store.get_info_for_dispatch.return_value = [config]
    client = AsyncMock(spec=httpx_lib.AsyncClient)

    reported: list[PushResult] = []

    class Capture(PushPlugin):
        async def on_push_sent(self, result: PushResult) -> None:
            reported.append(result)

    sender = BasePushNotificationSender(
        client, store, plugins=plugins.sequential(Capture())
    )

    with patch.object(push_mod.logger, 'exception') as exc_mock:
        await sender.send_notification(bad_event.id, bad_event)

    client.post.assert_not_called()
    exc_mock.assert_called_once()
    assert len(reported) == 1
    assert isinstance(reported[0].error, SerializeToJsonError)


def test_serialize_event_invalid_timestamp_raises_serialize_to_json_error() -> (
    None
):
    for bad_ts in (
        timestamp_pb2.Timestamp(seconds=-62_135_596_801, nanos=0),
        timestamp_pb2.Timestamp(seconds=0, nanos=1_000_000_000),
    ):
        event = Task(
            id='t-bad-ts',
            status=TaskStatus(
                state=TaskState.TASK_STATE_WORKING, timestamp=bad_ts
            ),
        )
        with pytest.raises(SerializeToJsonError):
            push_mod._serialize_event(event)
        with pytest.raises(SerializeToJsonError):
            MessageToDict(to_stream_response(event))
