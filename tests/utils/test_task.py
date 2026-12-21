import unittest

from base64 import urlsafe_b64encode
from typing import cast

import pytest

from a2a.helpers.proto_helpers import new_task
from a2a.types.a2a_pb2 import (
    Artifact,
    GetTaskRequest,
    ListTasksRequest,
    Message,
    Part,
    Role,
    SendMessageConfiguration,
    SendMessageRequest,
    Task,
    TaskArtifactUpdateEvent,
    TaskState,
    TaskStatus,
    TaskView,
)
from a2a.utils.errors import InvalidParamsError, UnsupportedOperationError
from a2a.utils.task import (
    ListTasksCursor,
    apply_get_task_view,
    apply_history_length,
    apply_list_tasks_view,
    apply_send_configuration,
    apply_task_view,
    decode_list_tasks_cursor,
    decode_page_token,
    encode_list_tasks_cursor,
    encode_page_token,
    list_tasks_include_artifacts,
    validate_supported_send_fields,
)
from google.protobuf.timestamp_pb2 import Timestamp


class TestTask(unittest.TestCase):
    page_token = 'd47a95ba-0f39-4459-965b-3923cdd2ff58'
    encoded_page_token = 'ZDQ3YTk1YmEtMGYzOS00NDU5LTk2NWItMzkyM2NkZDJmZjU4'  # base64 for 'd47a95ba-0f39-4459-965b-3923cdd2ff58'

    def test_encode_page_token(self):
        assert encode_page_token(self.page_token) == self.encoded_page_token

    def test_decode_page_token_succeeds(self):
        assert decode_page_token(self.encoded_page_token) == self.page_token

    def test_decode_page_token_fails(self):
        with pytest.raises(InvalidParamsError) as excinfo:
            decode_page_token('invalid')

        assert 'Token is not a valid base64-encoded cursor.' in str(
            excinfo.value
        )


@pytest.mark.parametrize(
    'cursor',
    [
        ListTasksCursor(timestamp_ns=1_735_689_600_123_000_001, task_id='t-1'),
        ListTasksCursor(timestamp_ns=-1, task_id='before-epoch'),
        ListTasksCursor(timestamp_ns=None, task_id='no-timestamp'),
        ListTasksCursor(timestamp_ns=0, task_id='ünïcode/+='),
        ListTasksCursor(timestamp_ns=1, task_id='x' * 1_000),
    ],
)
def test_list_tasks_cursor_round_trips(cursor: ListTasksCursor) -> None:
    token = encode_list_tasks_cursor(cursor)

    assert decode_list_tasks_cursor(token) == cursor
    # Safe to put in a query string without escaping.
    assert not set(token) & set('+/=')


def test_legacy_task_id_token_is_not_a_cursor() -> None:
    assert decode_list_tasks_cursor(encode_page_token('task-1')) is None
    assert decode_list_tasks_cursor(encode_page_token('{"ts":1}')) is None
    assert decode_list_tasks_cursor('invalid') is None


@pytest.mark.parametrize(
    'payload',
    [
        b'{"ts":1}',
        b'{"id":"t"}',
        b'{"ts":1,"id":"t","extra":0}',
        b'{"ts":1,"id":""}',
        b'{"ts":"1","id":"t"}',
        b'{"ts":true,"id":"t"}',
        b'{"ts":1.5,"id":"t"}',
        pytest.param(
            b'[' * 2_000 + b'0' + b']' * 2_000,
            id='deep-array',
        ),
        pytest.param(
            b'{"ts":' + b'[' * 2_000 + b'0' + b']' * 2_000 + b',"id":"t"}',
            id='deep-object',
        ),
    ],
)
def test_incomplete_cursor_token_is_not_a_cursor(payload: bytes) -> None:
    """Falls back to the legacy path, which rejects it as an unknown task."""
    token = urlsafe_b64encode(payload).decode().rstrip('=')

    assert decode_list_tasks_cursor(token) is None


def test_cursor_sort_key_orders_missing_timestamps_last() -> None:
    dated = ListTasksCursor(timestamp_ns=0, task_id='a')
    undated = ListTasksCursor(timestamp_ns=None, task_id='z')

    assert undated.sort_key() < dated.sort_key()


class TestApplyHistoryLength(unittest.TestCase):
    def setUp(self):
        self.history = [
            Message(
                message_id=str(i),
                role=Role.ROLE_USER,
                parts=[Part(text=f'msg {i}')],
            )
            for i in range(5)
        ]
        artifacts = [Artifact(artifact_id='a1', parts=[Part(text='a')])]
        self.task = new_task(
            task_id='t1',
            context_id='c1',
            state=TaskState.TASK_STATE_COMPLETED,
            artifacts=artifacts,
            history=self.history,
        )

    def test_none_config_returns_full_history(self):
        result = apply_history_length(self.task, None)
        self.assertEqual(len(result.history), 5)
        self.assertEqual(result.history, self.history)

    def test_unset_history_length_returns_full_history(self):
        result = apply_history_length(self.task, GetTaskRequest())
        self.assertEqual(len(result.history), 5)
        self.assertEqual(result.history, self.history)

    def test_positive_history_length_truncates(self):
        result = apply_history_length(
            self.task, GetTaskRequest(history_length=2)
        )
        self.assertEqual(len(result.history), 2)
        self.assertEqual(result.history, self.history[-2:])

    def test_large_history_length_returns_full_history(self):
        result = apply_history_length(
            self.task, GetTaskRequest(history_length=10)
        )
        self.assertEqual(len(result.history), 5)
        self.assertEqual(result.history, self.history)

    def test_zero_history_length_returns_empty_history(self):
        result = apply_history_length(
            self.task, SendMessageConfiguration(history_length=0)
        )
        self.assertEqual(len(result.history), 0)


def _full_task() -> Task:
    task = new_task(
        task_id='t1',
        context_id='c1',
        state=TaskState.TASK_STATE_COMPLETED,
        artifacts=[Artifact(artifact_id='a1', parts=[Part(text='a')])],
        history=[
            Message(message_id=str(i), role=Role.ROLE_USER) for i in range(3)
        ],
    )
    task.timeline.add(
        status=TaskStatus(state=TaskState.TASK_STATE_COMPLETED), generation=1
    )
    task.generation = 1
    return task


_UNKNOWN_VIEW = 99


@pytest.mark.parametrize(
    'view',
    [TaskView.TASK_VIEW_UNSPECIFIED, TaskView.TASK_VIEW_FULL, _UNKNOWN_VIEW],
)
def test_apply_task_view_keeps_full_task(view: TaskView) -> None:
    task = _full_task()

    assert apply_task_view(task, view) is task


def test_apply_task_view_summary_drops_large_fields() -> None:
    task = _full_task()

    result = apply_task_view(task, TaskView.TASK_VIEW_SUMMARY)

    assert result is not task
    assert not result.artifacts
    assert not result.history
    assert not result.timeline
    assert result.id == 't1'
    assert result.status.state == TaskState.TASK_STATE_COMPLETED
    assert result.generation == 1
    assert task.artifacts and task.history and task.timeline


def test_apply_task_view_summary_without_large_fields_is_noop() -> None:
    task = Task(id='t1', status=TaskStatus(state=TaskState.TASK_STATE_WORKING))

    assert apply_task_view(task, TaskView.TASK_VIEW_SUMMARY) is task


def test_apply_send_configuration() -> None:
    task = _full_task()

    assert apply_send_configuration(task, None) is task
    limited = apply_send_configuration(
        task,
        SendMessageConfiguration(
            history_length=1, task_view=TaskView.TASK_VIEW_FULL
        ),
    )
    assert len(limited.history) == 1
    assert limited.artifacts and limited.timeline
    summary = apply_send_configuration(
        task, SendMessageConfiguration(task_view=TaskView.TASK_VIEW_SUMMARY)
    )
    assert not summary.history and not summary.artifacts


@pytest.mark.parametrize(
    ('params', 'expected'),
    [
        (ListTasksRequest(), False),
        (ListTasksRequest(include_artifacts=True), True),
        (ListTasksRequest(view=TaskView.TASK_VIEW_FULL), True),
        (
            ListTasksRequest(
                view=TaskView.TASK_VIEW_SUMMARY, include_artifacts=True
            ),
            False,
        ),
        (ListTasksRequest(view=_UNKNOWN_VIEW, include_artifacts=True), True),
    ],
)
def test_list_tasks_include_artifacts(
    params: ListTasksRequest, expected: bool
) -> None:
    assert list_tasks_include_artifacts(params) is expected


def test_apply_list_tasks_view_unset_leaves_out_timeline() -> None:
    task = _full_task()

    assert apply_list_tasks_view(task, ListTasksRequest()) is None

    assert not task.timeline
    assert not task.artifacts
    assert len(task.history) == 3


def test_apply_list_tasks_view_unset_honors_include_artifacts() -> None:
    task = _full_task()

    assert (
        apply_list_tasks_view(
            task, ListTasksRequest(include_artifacts=True, history_length=1)
        )
        is None
    )

    assert not task.timeline
    assert len(task.artifacts) == 1
    assert len(task.history) == 1


def test_apply_list_tasks_view_unset_without_fields_to_drop_is_noop() -> None:
    task = Task(id='t1', artifacts=[Artifact(artifact_id='a1')])
    before = Task()
    before.CopyFrom(task)

    assert (
        apply_list_tasks_view(task, ListTasksRequest(include_artifacts=True))
        is None
    )
    assert task == before


def test_apply_list_tasks_view_full_ignores_include_artifacts() -> None:
    task = _full_task()

    assert (
        apply_list_tasks_view(
            task,
            ListTasksRequest(
                view=TaskView.TASK_VIEW_FULL,
                include_artifacts=False,
                history_length=2,
            ),
        )
        is None
    )

    assert len(task.artifacts) == 1
    assert len(task.timeline) == 1
    assert len(task.history) == 2


def test_apply_list_tasks_view_summary_ignores_include_artifacts() -> None:
    task = _full_task()

    assert (
        apply_list_tasks_view(
            task,
            ListTasksRequest(
                view=TaskView.TASK_VIEW_SUMMARY, include_artifacts=True
            ),
        )
        is None
    )

    assert not task.artifacts
    assert not task.history
    assert not task.timeline


def _rich_task() -> Task:
    history = [
        Message(
            message_id=f'm{i}',
            role=Role.ROLE_USER,
            parts=[Part(text=f'msg {i}')],
        )
        for i in range(4)
    ]
    status_message = Message(
        message_id='status-m',
        role=Role.ROLE_AGENT,
        parts=[Part(text='done')],
    )
    task = Task(
        id='t1',
        context_id='c1',
        status=TaskStatus(
            state=TaskState.TASK_STATE_COMPLETED,
            message=status_message,
            timestamp=Timestamp(seconds=1_700_000_001, nanos=50),
        ),
        artifacts=[
            Artifact(artifact_id='a1', parts=[Part(text='a')]),
            Artifact(artifact_id='a2', parts=[Part(text='b')]),
        ],
        history=history,
        generation=7,
        created_at=Timestamp(seconds=1_700_000_000, nanos=123),
        updated_at=Timestamp(seconds=1_700_000_002, nanos=456),
    )
    task.metadata.update({'key': 'value', 'count': 3})
    task.timeline.add(message=history[0], generation=1)
    task.timeline.add(status=task.status, generation=2)
    return task


_ALL_VIEWS: list[TaskView] = [
    TaskView.TASK_VIEW_UNSPECIFIED,
    TaskView.TASK_VIEW_FULL,
    TaskView.TASK_VIEW_SUMMARY,
    cast('TaskView', _UNKNOWN_VIEW),
]
_ALL_HISTORY_LENGTHS: list[int | None] = [None, 0, 2, 10]
_VIEW_MATRIX_CASES: list[tuple[str, TaskView, int | None, bool | None]] = [
    *[
        (op, view, history_length, None)
        for op in ('get_task', 'send_message')
        for view in _ALL_VIEWS
        for history_length in _ALL_HISTORY_LENGTHS
    ],
    *[
        ('list_tasks', view, history_length, include_artifacts)
        for view in _ALL_VIEWS
        for history_length in _ALL_HISTORY_LENGTHS
        for include_artifacts in (None, False, True)
    ],
]


@pytest.mark.parametrize(
    ('operation', 'view', 'history_length', 'include_artifacts'),
    _VIEW_MATRIX_CASES,
)
def test_task_view_helpers_matrix(
    operation: str,
    view: TaskView,
    history_length: int | None,
    include_artifacts: bool | None,
) -> None:
    task = _rich_task()
    original = Task()
    original.CopyFrom(task)

    expected = _rich_task()
    if view == TaskView.TASK_VIEW_SUMMARY:
        expected.ClearField('artifacts')
        expected.ClearField('history')
        expected.ClearField('timeline')
    else:
        if operation == 'list_tasks' and view != TaskView.TASK_VIEW_FULL:
            expected.ClearField('timeline')
            if include_artifacts is not True:
                expected.ClearField('artifacts')
        if history_length == 0:
            expected.ClearField('history')
        elif history_length is not None and history_length < len(
            expected.history
        ):
            del expected.history[:-history_length]

    if operation == 'get_task':
        params = GetTaskRequest(view=view)
        if history_length is not None:
            params.history_length = history_length
        actual = apply_get_task_view(task, params)
        assert task == original
    elif operation == 'send_message':
        config = SendMessageConfiguration(task_view=view)
        if history_length is not None:
            config.history_length = history_length
        actual = apply_send_configuration(task, config)
        assert task == original
    else:
        list_params = ListTasksRequest(view=view)
        if history_length is not None:
            list_params.history_length = history_length
        if include_artifacts is not None:
            list_params.include_artifacts = include_artifacts
        assert apply_list_tasks_view(task, list_params) is None
        actual = task

    assert actual == expected


def test_summary_view_keeps_all_other_fields_and_does_not_mutate_input() -> (
    None
):
    task = _rich_task()
    original = Task()
    original.CopyFrom(task)
    expected = _rich_task()
    for field in ('artifacts', 'history', 'timeline'):
        expected.ClearField(field)

    results = [
        apply_task_view(task, TaskView.TASK_VIEW_SUMMARY),
        apply_get_task_view(
            task,
            GetTaskRequest(view=TaskView.TASK_VIEW_SUMMARY, history_length=1),
        ),
        apply_send_configuration(
            task,
            SendMessageConfiguration(
                task_view=TaskView.TASK_VIEW_SUMMARY, history_length=0
            ),
        ),
    ]

    assert task == original
    for summary in results:
        assert summary is not task
        assert summary == expected

        # Returned message fields are independent copies, not aliased to input.
        summary.status.message.parts[0].text = 'mutated'
        summary.metadata.update({'extra': 1})
    assert task == original


def test_validate_supported_send_fields() -> None:
    with pytest.raises(UnsupportedOperationError, match='artifact'):
        validate_supported_send_fields(
            SendMessageRequest(
                artifact_updates=[TaskArtifactUpdateEvent(task_id='t1')]
            )
        )

    validate_supported_send_fields(
        SendMessageRequest(
            message=Message(message_id='m1'),
            configuration=SendMessageConfiguration(if_generation_match=3),
        )
    )


if __name__ == '__main__':
    unittest.main()
