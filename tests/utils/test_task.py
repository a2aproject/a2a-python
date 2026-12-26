import unittest

from base64 import urlsafe_b64encode

import pytest

from a2a.helpers.proto_helpers import new_task
from a2a.types.a2a_pb2 import (
    Artifact,
    GetTaskRequest,
    Message,
    Part,
    Role,
    SendMessageConfiguration,
    TaskPushNotificationConfig,
    TaskState,
)
from a2a.utils.errors import InvalidParamsError
from a2a.utils.task import (
    ListTasksCursor,
    apply_history_length,
    decode_list_tasks_cursor,
    decode_page_token,
    encode_list_tasks_cursor,
    encode_page_token,
    paginate_push_notification_configs,
)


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
    'token',
    ['!!!!', '====', 'YQ==!!', 'YQ!!==', 'ab-_', 'a b c d'],
)
def test_decode_page_token_rejects_non_base64_characters(token: str) -> None:
    with pytest.raises(InvalidParamsError, match='not a valid base64'):
        decode_page_token(token)


@pytest.mark.parametrize('cursor', ['a', 'task-1', 'ünïcode-ïd', 'x' * 100])
def test_decode_page_token_round_trips_encoded_tokens(cursor: str) -> None:
    assert decode_page_token(encode_page_token(cursor)) == cursor


def test_decode_page_token_accepts_unpadded_token() -> None:
    assert decode_page_token(encode_page_token('a').rstrip('=')) == 'a'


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


def _configs(*ids: str) -> list[TaskPushNotificationConfig]:
    return [
        TaskPushNotificationConfig(task_id='t', id=i, url='http://x')
        for i in ids
    ]


def _ids(configs: list[TaskPushNotificationConfig]) -> list[str]:
    return [c.id for c in configs]


def test_paginate_push_configs_without_paging_returns_everything() -> None:
    page, next_token = paginate_push_notification_configs(
        _configs('b', 'a', 'c'), page_size=0, page_token=''
    )

    assert _ids(page) == ['b', 'a', 'c']
    assert next_token == ''


def test_paginate_push_configs_walks_all_pages_in_id_order() -> None:
    configs = _configs('e', 'b', 'd', 'a', 'c')
    seen: list[str] = []
    token = ''

    for expected_size in (2, 2, 1):
        page, token = paginate_push_notification_configs(
            configs, page_size=2, page_token=token
        )
        assert len(page) == expected_size
        seen.extend(_ids(page))

    assert seen == ['a', 'b', 'c', 'd', 'e']
    assert token == ''


def test_paginate_push_configs_exact_multiple_has_no_empty_last_page() -> None:
    configs = _configs('a', 'b', 'c', 'd')

    page, token = paginate_push_notification_configs(configs, 2, '')
    assert _ids(page) == ['a', 'b']
    assert token != ''

    page, token = paginate_push_notification_configs(configs, 2, token)
    assert _ids(page) == ['c', 'd']
    assert token == ''


def test_paginate_push_configs_token_survives_deleting_its_config() -> None:
    _, token = paginate_push_notification_configs(
        _configs('a', 'b', 'c'), page_size=2, page_token=''
    )

    page, next_token = paginate_push_notification_configs(
        _configs('a', 'c'), page_size=2, page_token=token
    )

    assert _ids(page) == ['c']
    assert next_token == ''


def test_paginate_push_configs_token_without_page_size_returns_rest() -> None:
    token = encode_page_token('b')

    page, next_token = paginate_push_notification_configs(
        _configs('a', 'b', 'c', 'd'), page_size=0, page_token=token
    )

    assert _ids(page) == ['c', 'd']
    assert next_token == ''


def test_paginate_push_configs_rejects_an_undecodable_token() -> None:
    with pytest.raises(InvalidParamsError):
        paginate_push_notification_configs(
            _configs('a'), page_size=1, page_token='!!not-base64!!'
        )


@pytest.mark.parametrize('page_size', [-1, 101])
def test_paginate_push_configs_rejects_page_size_out_of_range(
    page_size: int,
) -> None:
    with pytest.raises(InvalidParamsError):
        paginate_push_notification_configs(
            _configs('a'), page_size=page_size, page_token=''
        )


if __name__ == '__main__':
    unittest.main()
