import math
import random

from unittest.mock import patch

import pytest

from a2a.server.routes.common import serialize_list_tasks_response
from a2a.types.a2a_pb2 import (
    Artifact,
    ListTasksResponse,
    Message,
    Part,
    Role,
    Task,
    TaskState,
    TaskStatus,
)
from google.protobuf import struct_pb2, timestamp_pb2
from google.protobuf.json_format import MessageToDict, SerializeToJsonError


def _reference_serialize_list_tasks(
    response: ListTasksResponse, include_artifacts: bool
) -> dict:
    page = ListTasksResponse()
    page.CopyFrom(response)
    del page.tasks[:]
    page_fields = MessageToDict(
        page,
        preserving_proto_field_name=False,
        always_print_fields_with_no_presence=True,
    )
    page_fields.pop('tasks', None)
    result = {
        'tasks': [
            MessageToDict(task, preserving_proto_field_name=False)
            for task in response.tasks
        ],
        **page_fields,
    }
    for task in result['tasks']:
        if include_artifacts:
            task.setdefault('artifacts', [])
        else:
            task.pop('artifacts', None)
    return result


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
            number_value=rng.choice([0.0, -1.5, 42.0, 3.14159, 1e10])
        )
    if kind == 'string':
        return struct_pb2.Value(
            string_value=rng.choice(['', 'hello', 'unicode-\u00e9', 'a"b\\c'])
        )
    if kind == 'struct':
        size = rng.randint(0, 4)
        return struct_pb2.Value(
            struct_value=struct_pb2.Struct(
                fields={
                    f'k{i}': _random_value(rng, depth + 1) for i in range(size)
                }
            )
        )
    size = rng.randint(0, 4)
    return struct_pb2.Value(
        list_value=struct_pb2.ListValue(
            values=[_random_value(rng, depth + 1) for _ in range(size)]
        )
    )


def _random_struct(
    rng: random.Random, allow_empty: bool = True
) -> struct_pb2.Struct:
    if allow_empty and rng.random() < 0.25:
        return struct_pb2.Struct()
    size = rng.randint(1, 4)
    return struct_pb2.Struct(
        fields={f'f{i}': _random_value(rng, 1) for i in range(size)}
    )


def _random_part(rng: random.Random) -> Part:
    variant = rng.choice(['empty', 'text', 'raw', 'url', 'data'])
    kwargs: dict = {}
    if variant == 'text':
        kwargs['text'] = rng.choice(['', 'hello world', 'line1\nline2'])
    elif variant == 'raw':
        kwargs['raw'] = rng.choice([b'', b'\x00\xff\xfe', b'binary payload'])
    elif variant == 'url':
        kwargs['url'] = rng.choice(['', 'https://example.com/a.bin'])
    elif variant == 'data':
        kwargs['data'] = _random_value(rng)

    if rng.random() < 0.4:
        kwargs['metadata'] = _random_struct(rng)
    if rng.random() < 0.4:
        kwargs['filename'] = rng.choice(['', 'report.pdf'])
    if rng.random() < 0.4:
        kwargs['media_type'] = rng.choice(['', 'application/json'])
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
            [
                Role.ROLE_UNSPECIFIED,
                Role.ROLE_USER,
                Role.ROLE_AGENT,
                99,
            ]
        )
    if rng.random() < 0.8:
        kwargs['parts'] = [_random_part(rng) for _ in range(rng.randint(0, 3))]
    if rng.random() < 0.35:
        kwargs['metadata'] = _random_struct(rng)
    if rng.random() < 0.3:
        kwargs['extensions'] = ['ext-a', 'ext-b']
    if rng.random() < 0.3:
        kwargs['reference_task_ids'] = ['ref-1', 'ref-2']
    return Message(**kwargs)


def _random_timestamp(rng: random.Random) -> timestamp_pb2.Timestamp:
    seconds = rng.choice(
        [
            -62135596800,
            -86401,
            -1,
            0,
            1,
            1700000000,
            253402300799,
        ]
    )
    nanos = rng.choice(
        [0, 1, 1_000, 1_000_000, 123_000_000, 123_456_000, 123_456_789]
    )
    return timestamp_pb2.Timestamp(seconds=seconds, nanos=nanos)


def _random_task(rng: random.Random, idx: int) -> dict:
    kwargs: dict = {}
    if rng.random() < 0.9:
        kwargs['id'] = f'task-{idx}'
    if rng.random() < 0.9:
        kwargs['context_id'] = f'ctx-{idx}'
    if rng.random() < 0.85:
        status_kwargs: dict = {}
        if rng.random() < 0.85:
            status_kwargs['state'] = rng.choice(list(TaskState.values()) + [99])
        if rng.random() < 0.5:
            status_kwargs['message'] = _random_message(rng, idx * 10)
        if rng.random() < 0.75:
            status_kwargs['timestamp'] = _random_timestamp(rng)
        kwargs['status'] = TaskStatus(**status_kwargs)
    if rng.random() < 0.7:
        kwargs['artifacts'] = [
            Artifact(
                artifact_id=rng.choice(['', f'art-{idx}-{j}']),
                name=rng.choice(['', f'name-{j}']),
                description=rng.choice(['', 'desc']),
                parts=[_random_part(rng) for _ in range(rng.randint(0, 3))],
                metadata=_random_struct(rng) if rng.random() < 0.4 else None,
                extensions=['ext-1'] if rng.random() < 0.3 else [],
            )
            for j in range(rng.randint(0, 3))
        ]
    if rng.random() < 0.7:
        kwargs['history'] = [
            _random_message(rng, idx * 100 + k)
            for k in range(rng.randint(0, 3))
        ]
    if rng.random() < 0.4:
        kwargs['metadata'] = _random_struct(rng)
    return kwargs


def test_serialize_list_tasks_matches_reference_on_empty_and_minimal() -> None:
    empty = ListTasksResponse()
    for include_artifacts in (True, False):
        assert serialize_list_tasks_response(
            empty, include_artifacts
        ) == _reference_serialize_list_tasks(empty, include_artifacts)

    minimal_task = Task()
    resp = ListTasksResponse(tasks=[minimal_task])
    assert serialize_list_tasks_response(resp, True) == {
        'tasks': [{'artifacts': []}],
        'nextPageToken': '',
        'pageSize': 0,
        'totalSize': 0,
    }
    assert serialize_list_tasks_response(resp, False) == {
        'tasks': [{}],
        'nextPageToken': '',
        'pageSize': 0,
        'totalSize': 0,
    }


def test_serialize_list_tasks_preserves_empty_present_messages() -> None:
    task = Task(
        id='t1',
        status=TaskStatus(),
        metadata=struct_pb2.Struct(),
        artifacts=[
            Artifact(
                artifact_id='a1',
                metadata=struct_pb2.Struct(),
                parts=[
                    Part(text=''),
                    Part(raw=b''),
                    Part(url=''),
                    Part(data=struct_pb2.Value()),
                    Part(
                        data=struct_pb2.Value(struct_value=struct_pb2.Struct()),
                        metadata=struct_pb2.Struct(),
                    ),
                    Part(
                        data=struct_pb2.Value(list_value=struct_pb2.ListValue())
                    ),
                ],
            )
        ],
        history=[Message(metadata=struct_pb2.Struct())],
    )
    resp = ListTasksResponse(
        tasks=[task], next_page_token='tok', page_size=10, total_size=1
    )
    for include_artifacts in (True, False):
        assert serialize_list_tasks_response(
            resp, include_artifacts
        ) == _reference_serialize_list_tasks(resp, include_artifacts)


def test_serialize_list_tasks_randomized_differential_equivalence() -> None:
    rng = random.Random(20270102)
    for trial in range(60):
        num_tasks = rng.randint(0, 6)
        tasks = [Task(**_random_task(rng, i)) for i in range(num_tasks)]
        response = ListTasksResponse(
            tasks=tasks,
            next_page_token=rng.choice(['', f'token-{trial}']),
            page_size=rng.choice([0, 10, 50]),
            total_size=rng.choice([0, num_tasks, 42]),
        )
        for include_artifacts in (True, False):
            actual = serialize_list_tasks_response(response, include_artifacts)
            expected = _reference_serialize_list_tasks(
                response, include_artifacts
            )
            assert actual == expected


def test_serialize_list_tasks_does_not_copy_response_tasks() -> None:
    response = ListTasksResponse(
        tasks=[
            Task(id='t1', status=TaskStatus(state=TaskState.TASK_STATE_WORKING))
        ],
        next_page_token='next',
        page_size=1,
        total_size=1,
    )
    with patch.object(
        ListTasksResponse,
        'CopyFrom',
        side_effect=AssertionError('CopyFrom must not be called'),
    ):
        result = serialize_list_tasks_response(response, include_artifacts=True)
    assert result['nextPageToken'] == 'next'
    assert result['pageSize'] == 1
    assert result['totalSize'] == 1


@pytest.mark.parametrize('bad_number', [math.nan, math.inf, -math.inf])
def test_serialize_list_tasks_rejects_non_finite_value(
    bad_number: float,
) -> None:
    response = ListTasksResponse(
        tasks=[
            Task(
                id='t1',
                metadata=struct_pb2.Struct(
                    fields={'score': struct_pb2.Value(number_value=bad_number)}
                ),
            )
        ]
    )
    with pytest.raises(SerializeToJsonError):
        serialize_list_tasks_response(response, include_artifacts=False)


@pytest.mark.parametrize(
    'bad_ts',
    [
        timestamp_pb2.Timestamp(seconds=253402300800),
        timestamp_pb2.Timestamp(seconds=-62135596801),
        timestamp_pb2.Timestamp(seconds=0, nanos=-1),
        timestamp_pb2.Timestamp(seconds=0, nanos=1_000_000_000),
    ],
)
def test_serialize_list_tasks_rejects_out_of_range_timestamp(
    bad_ts: timestamp_pb2.Timestamp,
) -> None:
    response = ListTasksResponse(
        tasks=[Task(id='t1', status=TaskStatus(timestamp=bad_ts))]
    )
    with pytest.raises(SerializeToJsonError):
        serialize_list_tasks_response(response, include_artifacts=False)


def test_serialize_list_tasks_skips_artifacts_when_excluded() -> None:
    response = ListTasksResponse(
        tasks=[
            Task(
                id='t1',
                artifacts=[
                    Artifact(
                        artifact_id='a1',
                        metadata=struct_pb2.Struct(
                            fields={
                                'bad': struct_pb2.Value(number_value=math.nan)
                            }
                        ),
                    )
                ],
            )
        ]
    )
    result = serialize_list_tasks_response(response, include_artifacts=False)
    assert result['tasks'] == [{'id': 't1'}]
