import unittest

from base64 import b64encode, urlsafe_b64encode

import pytest

from a2a.helpers.proto_helpers import new_task
from a2a.types.a2a_pb2 import (
    Artifact,
    GetTaskRequest,
    Message,
    Part,
    Role,
    SendMessageConfiguration,
    TaskState,
)
from a2a.utils.task import (
    _MAX_PAGE_TOKEN_LENGTH,
    ListTasksCursor,
    apply_history_length,
    decode_list_tasks_cursor,
    encode_list_tasks_cursor,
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


def test_legacy_task_id_token_is_rejected() -> None:
    assert (
        decode_list_tasks_cursor(b64encode(b'task-1').decode('utf-8')) is None
    )
    assert (
        decode_list_tasks_cursor(b64encode(b'{"ts":1}').decode('utf-8')) is None
    )
    assert decode_list_tasks_cursor('invalid') is None


def test_deeply_nested_and_oversized_tokens_return_none() -> None:
    """#1513: deeply nested JSON and oversized tokens return None without RecursionError."""
    nested_arr = (
        urlsafe_b64encode(b'[' * 2000 + b']' * 2000).decode().rstrip('=')
    )
    nested_obj = (
        urlsafe_b64encode(b'{"a":' * 1000 + b'1' + b'}' * 1000)
        .decode()
        .rstrip('=')
    )
    assert decode_list_tasks_cursor(nested_arr) is None
    assert decode_list_tasks_cursor(nested_obj) is None
    assert decode_list_tasks_cursor('a' * (_MAX_PAGE_TOKEN_LENGTH + 1)) is None


@pytest.mark.parametrize(
    'payload',
    [
        b'{"ts":1}',
        b'{"id":"t"}',
        b'{"ts":1,"id":"t","extra":0}',
        b'{"ts":1,"id":""}',
        b'{"ts":1,"id":"bad\\u0000id"}',
        b'{"ts":1,"id":"\\ud800"}',
        b'{"ts":"1","id":"t"}',
        b'{"ts":true,"id":"t"}',
        b'{"ts":1.5,"id":"t"}',
        b'null',
        b'[]',
        b'{"ts":' + b'9' * 5000 + b',"id":"t"}',
    ],
)
def test_incomplete_cursor_token_is_not_a_cursor(payload: bytes) -> None:
    """Malformed, invalid UTF-8/NUL, or incomplete cursor payloads decode to None."""
    token = urlsafe_b64encode(payload).decode().rstrip('=')

    assert decode_list_tasks_cursor(token) is None


def test_non_canonical_base64_and_non_utf8_cursor_rejected() -> None:
    """Standard +/- chars outside URL-safe base64 and non-UTF-8 bytes return None."""
    assert decode_list_tasks_cursor('not!valid!base64') is None
    assert (
        decode_list_tasks_cursor(
            urlsafe_b64encode(b'\xff\xfe{"ts":1,"id":"t"}').decode().rstrip('=')
        )
        is None
    )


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


def test_validate_supported_send_fields() -> None:
    from a2a.types.a2a_pb2 import (
        SendMessageRequest,
        TaskArtifactUpdateEvent,
    )
    from a2a.utils.errors import UnsupportedOperationError
    from a2a.utils.task import validate_supported_send_fields

    # artifact_updates rejected with UnsupportedOperationError.
    with pytest.raises(UnsupportedOperationError, match='artifact'):
        validate_supported_send_fields(
            SendMessageRequest(
                artifact_updates=[TaskArtifactUpdateEvent(task_id='t1')]
            )
        )

    # ifGenerationMatch is supported for both new and existing tasks.
    validate_supported_send_fields(
        SendMessageRequest(
            message=Message(message_id='m1'),
            configuration=SendMessageConfiguration(if_generation_match=3),
        )
    )
    validate_supported_send_fields(
        SendMessageRequest(
            message=Message(message_id='m1', task_id='t1'),
            configuration=SendMessageConfiguration(if_generation_match=3),
        )
    )


if __name__ == '__main__':
    unittest.main()
