"""Differential and regression tests for DatabasePushNotificationConfigStore serialization."""

from unittest.mock import MagicMock

import pytest

from a2a.auth.user import User
from a2a.server.context import ServerCallContext
from a2a.types.a2a_pb2 import AuthenticationInfo, TaskPushNotificationConfig
from cryptography.fernet import Fernet
from google.protobuf.json_format import MessageToJson, Parse, ParseError
from sqlalchemy.ext.asyncio import create_async_engine


pytest.importorskip(
    'sqlalchemy', reason='Database tests require SQLAlchemy and aiosqlite'
)
pytest.importorskip('aiosqlite', reason='SQLite async tests require aiosqlite')
pytest.importorskip(
    'cryptography', reason='Encryption tests require cryptography'
)

from a2a.server.tasks import (  # noqa: E402
    DatabasePushNotificationConfigStore,
    database_push_notification_config_store as store_mod,
)


class _TestUser(User):
    def __init__(self, name: str):
        self._name = name

    @property
    def is_authenticated(self) -> bool:
        return True

    @property
    def user_name(self) -> str:
        return self._name


@pytest.mark.parametrize(
    'config',
    [
        pytest.param(TaskPushNotificationConfig(), id='empty'),
        pytest.param(
            TaskPushNotificationConfig(tenant='tenant-1'), id='tenant-only'
        ),
        pytest.param(
            TaskPushNotificationConfig(
                id='cfg-1',
                task_id='task-1',
                url='https://example.com/hook?a=1&b=2',
                token='tok-123',
            ),
            id='basic-ascii',
        ),
        pytest.param(
            TaskPushNotificationConfig(
                tenant='t1',
                id='cfg-special',
                task_id='task-special',
                url='https://example.com/path',
                token='quote"slash\\line\n\r\t\b\f\x00\x1f/café🤖\u2028\u2029',
            ),
            id='escapes-and-unicode',
        ),
        pytest.param(
            TaskPushNotificationConfig(
                id='cfg-empty-auth',
                authentication=AuthenticationInfo(),
            ),
            id='empty-auth',
        ),
        pytest.param(
            TaskPushNotificationConfig(
                id='cfg-scheme-only',
                authentication=AuthenticationInfo(scheme='Bearer'),
            ),
            id='scheme-only',
        ),
        pytest.param(
            TaskPushNotificationConfig(
                id='cfg-creds-only',
                authentication=AuthenticationInfo(credentials='secret-token'),
            ),
            id='credentials-only',
        ),
        pytest.param(
            TaskPushNotificationConfig(
                tenant='tenant-prod',
                id='cfg-full',
                task_id='task-prod',
                url='https://hooks.example.com/notify',
                token='tok-full',
                authentication=AuthenticationInfo(
                    scheme='Bearer',
                    credentials='cred"\\n\t/café🤖',
                ),
            ),
            id='all-fields',
        ),
    ],
)
def test_serialize_matches_message_to_json_byte_for_byte(
    config: TaskPushNotificationConfig,
):
    """Direct serializer matches MessageToJson byte-for-byte across all field shapes."""
    expected = MessageToJson(config)
    actual = store_mod._serialize_push_config_v1(config)
    assert actual == expected
    assert actual.encode('utf-8') == expected.encode('utf-8')


@pytest.mark.parametrize(
    'raw_json',
    [
        pytest.param('{}', id='empty-object'),
        pytest.param('{"id": ""}', id='empty-string'),
        pytest.param(
            '{"id": null, "url": null, "token": null, "tenant": null, "taskId": null, "authentication": null}',
            id='all-nulls',
        ),
        pytest.param(
            '{"tenant": "t1", "id": "c1", "taskId": "task-1", "url": "https://a.com", "token": "tok", "authentication": {"scheme": "Bearer", "credentials": "cred"}}',
            id='camel-case-all',
        ),
        pytest.param(
            '{"tenant": "t1", "id": "c1", "task_id": "task-1", "url": "https://a.com", "token": "tok", "authentication": {"scheme": "Bearer", "credentials": "cred"}}',
            id='snake-case-task-id',
        ),
        pytest.param(
            '{"taskId": "first", "task_id": "second"}',
            id='both-task-id-aliases-last-wins',
        ),
        pytest.param('{"authentication": {}}', id='empty-auth-object'),
        pytest.param(
            '{"authentication": {"scheme": null, "credentials": null}}',
            id='auth-null-fields',
        ),
        pytest.param(
            '{"id": "cfg-u", "url": "https://example.com", "token": "café\\u00e9\\ud83e\\udd16\\u0000\\n\\"\\\\"}',
            id='unicode-and-escapes',
        ),
    ],
)
def test_parse_matches_protobuf_parse(raw_json: str):
    """Direct deserializer matches google.protobuf.json_format.Parse."""
    expected = Parse(raw_json, TaskPushNotificationConfig())
    actual = store_mod._parse_push_config_v1(raw_json)
    assert actual == expected
    assert actual.HasField('authentication') == expected.HasField(
        'authentication'
    )


@pytest.mark.parametrize(
    'invalid_json',
    [
        pytest.param('{not json', id='malformed-json'),
        pytest.param('', id='empty-payload'),
        pytest.param('null', id='top-level-null'),
        pytest.param('123', id='top-level-int'),
        pytest.param('true', id='top-level-bool'),
        pytest.param('"str"', id='top-level-str'),
        pytest.param('{"id": "a", "id": "b"}', id='duplicate-top-level-key'),
        pytest.param(
            '{"authentication": {"scheme": "a", "scheme": "b"}}',
            id='duplicate-auth-key',
        ),
        pytest.param('{"unknown_field": "x"}', id='unknown-top-level-field'),
        pytest.param(
            '{"authentication": {"unknown_auth": "x"}}',
            id='unknown-auth-field',
        ),
        pytest.param('{"id": 123}', id='int-for-string-field'),
        pytest.param('{"url": true}', id='bool-for-string-field'),
        pytest.param('{"token": []}', id='list-for-string-field'),
        pytest.param('{"tenant": {}}', id='dict-for-string-field'),
        pytest.param('{"authentication": "Bearer"}', id='str-for-auth'),
        pytest.param('{"authentication": 42}', id='int-for-auth'),
        pytest.param(
            '{"authentication": {"scheme": 123}}',
            id='int-for-auth-scheme',
        ),
        pytest.param(
            '{"authentication": {"credentials": []}}',
            id='list-for-auth-credentials',
        ),
        pytest.param('{"id": "\\uD800"}', id='unpaired-surrogate'),
        pytest.param(
            '{"authentication": {"scheme": "\\uD800"}}',
            id='unpaired-surrogate-in-auth',
        ),
    ],
)
def test_parse_rejects_invalid_inputs_like_protobuf_parse(invalid_json: str):
    """Invalid JSON/fields/types raise ParseError matching json_format.Parse."""
    with pytest.raises(ParseError):
        Parse(invalid_json, TaskPushNotificationConfig())
    with pytest.raises(ParseError):
        store_mod._parse_push_config_v1(invalid_json)


def test_parse_rejects_top_level_list():
    """Top-level JSON arrays are rejected with ParseError."""
    with pytest.raises(ParseError):
        store_mod._parse_push_config_v1('[]')


def test_fallback_when_schema_guard_disabled(
    monkeypatch: pytest.MonkeyPatch,
):
    """Store falls back cleanly to MessageToJson and Parse when guard is False."""
    store = DatabasePushNotificationConfigStore(engine=MagicMock())
    config = TaskPushNotificationConfig(
        tenant='t1',
        id='c1',
        task_id='task-1',
        url='https://example.com/hook',
        token='tok',
        authentication=AuthenticationInfo(
            scheme='Bearer', credentials='secret'
        ),
    )

    fast_model = store._to_orm('task-1', config, 'alice')
    fast_parsed = store._parse_config(
        fast_model.config_data.decode('utf-8'), 'task-1', '1.0'
    )
    assert fast_parsed == config

    monkeypatch.setattr(store_mod, '_FAST_CONFIG_SCHEMA', False)
    fallback_model = store._to_orm('task-1', config, 'alice')
    assert fallback_model.config_data == fast_model.config_data
    fallback_parsed = store._parse_config(
        fallback_model.config_data.decode('utf-8'), 'task-1', '1.0'
    )
    assert fallback_parsed == config
    assert store_mod._FAST_CONFIG_SCHEMA is False


@pytest.mark.asyncio
async def test_sqlite_end_to_end_plain_encrypted_and_error_wrapping():
    """End-to-end SQLite set/get/dispatch/delete for plain and encrypted stores."""
    engine = create_async_engine('sqlite+aiosqlite:///:memory:')
    try:
        key = Fernet.generate_key()
        encrypted_store = DatabasePushNotificationConfigStore(
            engine=engine,
            create_table=True,
            encryption_key=key.decode('ascii'),
        )
        plain_store = DatabasePushNotificationConfigStore(
            engine=engine,
            create_table=False,
        )
        wrong_key_store = DatabasePushNotificationConfigStore(
            engine=engine,
            create_table=False,
            encryption_key=Fernet.generate_key(),
        )

        ctx_alice = ServerCallContext(user=_TestUser('alice'))
        ctx_bob = ServerCallContext(user=_TestUser('bob'))
        cfg_alice = TaskPushNotificationConfig(
            tenant='t1',
            id='c1',
            task_id='task-e2e',
            url='https://example.com/alice',
            token='tok-alice',
            authentication=AuthenticationInfo(
                scheme='Bearer', credentials='secret'
            ),
        )
        cfg_bob = TaskPushNotificationConfig(
            id='c2',
            task_id='task-e2e',
            url='https://example.com/bob',
        )

        await encrypted_store.set_info('task-e2e', cfg_alice, ctx_alice)
        await plain_store.set_info('task-e2e', cfg_bob, ctx_bob)

        # Encrypted store reads both encrypted row and plaintext fallback row.
        all_for_dispatch = await encrypted_store.get_info_for_dispatch(
            'task-e2e'
        )
        assert {c.id for c in all_for_dispatch} == {'c1', 'c2'}
        by_id = {c.id: c for c in all_for_dispatch}
        assert by_id['c1'] == cfg_alice
        assert by_id['c2'] == cfg_bob

        # Owner-scoped read returns only Alice's config.
        alice_only = await encrypted_store.get_info('task-e2e', ctx_alice)
        assert alice_only == [cfg_alice]

        # Wrong key skips unreadable row in get_info and raises ValueError in _from_orm.
        assert await wrong_key_store.get_info('task-e2e', ctx_alice) == []
        encrypted_models = await wrong_key_store._select_configs(
            wrong_key_store.config_model.task_id == 'task-e2e',
            wrong_key_store.config_model.config_id == 'c1',
        )
        assert encrypted_models == []

        raw_model = MagicMock(
            task_id='task-e2e',
            config_id='c1',
            owner='alice',
            protocol_version='1.0',
            config_data=encrypted_store._to_orm(
                'task-e2e', cfg_alice, 'alice'
            ).config_data,
        )
        with pytest.raises(ValueError, match='Failed to parse push'):
            wrong_key_store._from_orm(raw_model)

        # Cleanup delete_info.
        await encrypted_store.delete_info('task-e2e', ctx_alice)
        assert await encrypted_store.get_info('task-e2e', ctx_alice) == []
    finally:
        await engine.dispose()
