# ruff: noqa: PLC0415
import json
import logging

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from google.protobuf.json_format import MessageToJson, Parse, ParseError


try:
    from sqlalchemy import ColumnElement, Table, delete, select
    from sqlalchemy.ext.asyncio import (
        AsyncEngine,
        AsyncSession,
        async_sessionmaker,
    )
    from sqlalchemy.orm import class_mapper
except ImportError as e:
    raise ImportError(
        'DatabasePushNotificationConfigStore requires SQLAlchemy and a database driver. '
        'Install with one of: '
        "'pip install a2a-sdk[postgresql]', "
        "'pip install a2a-sdk[mysql]', "
        "'pip install a2a-sdk[sqlite]', "
        "or 'pip install a2a-sdk[sql]'"
    ) from e

from a2a.compat.v0_3.model_conversions import (
    compat_push_notification_config_model_to_core,
)
from a2a.server.context import ServerCallContext
from a2a.server.models import (
    PushNotificationConfigModel,
    _create_tables,
    as_model,
    create_push_notification_config_model,
)
from a2a.server.owner_resolver import OwnerResolver, resolve_user_scope
from a2a.server.tasks.push_notification_config_store import (
    PushNotificationConfigStore,
    normalize_push_notification_config,
)
from a2a.types.a2a_pb2 import AuthenticationInfo, TaskPushNotificationConfig


if TYPE_CHECKING:
    from cryptography.fernet import Fernet

logger = logging.getLogger(__name__)

_CONFIG_STRING_FIELDS = frozenset(
    {'tenant', 'id', 'taskId', 'task_id', 'url', 'token'}
)
_AUTH_STRING_FIELDS = frozenset({'scheme', 'credentials'})
_EXPECTED_CONFIG_FIELD_COUNT = 6
_EXPECTED_AUTH_FIELD_COUNT = 2
_FAST_CONFIG_SCHEMA = (
    len(TaskPushNotificationConfig.DESCRIPTOR.fields)
    == _EXPECTED_CONFIG_FIELD_COUNT
    and len(AuthenticationInfo.DESCRIPTOR.fields) == _EXPECTED_AUTH_FIELD_COUNT
)
_encode_json_string: Callable[[str], str] = json.JSONEncoder(
    ensure_ascii=True
).encode


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Builds a dict from JSON object pairs, rejecting duplicate keys like Parse."""
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ParseError(f'Failed to load JSON: duplicate key {key}.')
        result[key] = value
    return result


def _serialize_push_config_v1(config: TaskPushNotificationConfig) -> str:
    """Serializes TaskPushNotificationConfig identically to MessageToJson."""
    parts: list[str] = []
    if config.tenant:
        parts.append(f'"tenant": {_encode_json_string(config.tenant)}')
    if config.id:
        parts.append(f'"id": {_encode_json_string(config.id)}')
    if config.task_id:
        parts.append(f'"taskId": {_encode_json_string(config.task_id)}')
    if config.url:
        parts.append(f'"url": {_encode_json_string(config.url)}')
    if config.token:
        parts.append(f'"token": {_encode_json_string(config.token)}')
    if config.HasField('authentication'):
        auth = config.authentication
        auth_parts: list[str] = []
        if auth.scheme:
            auth_parts.append(f'"scheme": {_encode_json_string(auth.scheme)}')
        if auth.credentials:
            auth_parts.append(
                f'"credentials": {_encode_json_string(auth.credentials)}'
            )
        if auth_parts:
            parts.append(
                '"authentication": {\n    '
                + ',\n    '.join(auth_parts)
                + '\n  }'
            )
        else:
            parts.append('"authentication": {}')
    if not parts:
        return '{}'
    return '{\n  ' + ',\n  '.join(parts) + '\n}'


def _assign_string_field(
    target: Any,
    attr_name: str,
    key_name: str,
    value: Any,
) -> None:
    """Assigns a validated string value to a proto field, raising ParseError on failure."""
    if value is None:
        return
    if not isinstance(value, str):
        raise ParseError(f'Failed to parse {key_name} field: expected string.')
    try:
        setattr(target, attr_name, value)
    except (TypeError, ValueError, UnicodeEncodeError) as e:
        raise ParseError(f'Failed to parse {key_name} field: {e}') from e


def _populate_authentication(
    auth: AuthenticationInfo, data: dict[str, Any]
) -> None:
    """Populates AuthenticationInfo fields from a decoded JSON object."""
    for auth_key, auth_val in data.items():
        if auth_key not in _AUTH_STRING_FIELDS:
            raise ParseError(
                'Message type "lf.a2a.v1.AuthenticationInfo" has no '
                f'field named "{auth_key}".'
            )
        _assign_string_field(auth, auth_key, auth_key, auth_val)


def _parse_push_config_v1(json_payload: str) -> TaskPushNotificationConfig:
    """Parses ProtoJSON directly into TaskPushNotificationConfig."""
    try:
        data = json.loads(
            json_payload, object_pairs_hook=_reject_duplicate_keys
        )
    except json.JSONDecodeError as e:
        raise ParseError(f'Failed to load JSON: {e}') from e

    if not isinstance(data, dict):
        raise ParseError(
            'Expected a JSON object for TaskPushNotificationConfig, '
            f'got {type(data).__name__}.'
        )

    config = TaskPushNotificationConfig()
    for key, value in data.items():
        if key == 'authentication':
            if value is None:
                continue
            if not isinstance(value, dict):
                raise ParseError(
                    'Failed to parse authentication field: expected JSON object.'
                )
            config.authentication.SetInParent()
            _populate_authentication(config.authentication, value)
        elif key in _CONFIG_STRING_FIELDS:
            attr_name = 'task_id' if key == 'taskId' else key
            _assign_string_field(config, attr_name, key, value)
        else:
            raise ParseError(
                'Message type "lf.a2a.v1.TaskPushNotificationConfig" has no '
                f'field named "{key}".'
            )

    return config


class DatabasePushNotificationConfigStore(PushNotificationConfigStore):
    """SQLAlchemy-based implementation of PushNotificationConfigStore.

    Stores push notification configurations in a database supported by SQLAlchemy.
    """

    engine: AsyncEngine
    async_session_maker: async_sessionmaker[AsyncSession]
    create_table: bool
    _initialized: bool
    config_model: type[PushNotificationConfigModel]
    _fernet: 'Fernet | None'
    _invalid_token_error: type[Exception] | None
    owner_resolver: OwnerResolver
    core_to_model_conversion: (
        Callable[
            [str, TaskPushNotificationConfig, str, 'Fernet | None'],
            PushNotificationConfigModel,
        ]
        | None
    )
    model_to_core_conversion: (
        Callable[[PushNotificationConfigModel], TaskPushNotificationConfig]
        | None
    )

    def __init__(  # noqa: PLR0913
        self,
        engine: AsyncEngine,
        create_table: bool = True,
        table_name: str = 'push_notification_configs',
        encryption_key: str | bytes | None = None,
        owner_resolver: OwnerResolver = resolve_user_scope,
        core_to_model_conversion: Callable[
            [str, TaskPushNotificationConfig, str, 'Fernet | None'],
            PushNotificationConfigModel,
        ]
        | None = None,
        model_to_core_conversion: Callable[
            [PushNotificationConfigModel], TaskPushNotificationConfig
        ]
        | None = None,
    ) -> None:
        """Initializes the DatabasePushNotificationConfigStore.

        Args:
            engine: An existing SQLAlchemy AsyncEngine to be used by the store.
            create_table: If true, create the table on initialization.
            table_name: Name of the database table. Defaults to 'push_notification_configs'.
            encryption_key: A key for encrypting sensitive configuration data.
                If provided, `config_data` will be encrypted in the database.
                The key must be a URL-safe base64-encoded 32-byte key.
            owner_resolver: Function to resolve the owner from the context.
            core_to_model_conversion: Optional function to convert a TaskPushNotificationConfig to a TaskPushNotificationConfigModel.
            model_to_core_conversion: Optional function to convert a TaskPushNotificationConfigModel to a TaskPushNotificationConfig.
        """
        logger.debug(
            'Initializing DatabasePushNotificationConfigStore with existing engine, table: %s',
            table_name,
        )
        self.engine = engine
        self.async_session_maker = async_sessionmaker(
            self.engine, expire_on_commit=False
        )
        self.create_table = create_table
        self._initialized = False
        self.owner_resolver = owner_resolver
        self.config_model = (  # ty:ignore[invalid-assignment]
            PushNotificationConfigModel
            if table_name == 'push_notification_configs'
            else create_push_notification_config_model(table_name)
        )
        self._fernet = None
        self._invalid_token_error = None
        self.core_to_model_conversion = core_to_model_conversion
        self.model_to_core_conversion = model_to_core_conversion

        if encryption_key:
            try:
                from cryptography.fernet import (
                    Fernet,
                    InvalidToken,
                )
            except ImportError as e:
                raise ImportError(
                    "DatabasePushNotificationConfigStore with encryption requires the 'cryptography' "
                    'library. Install with: '
                    "'pip install a2a-sdk[encryption]'"
                ) from e

            if isinstance(encryption_key, str):
                encryption_key = encryption_key.encode('utf-8')
            self._fernet = Fernet(encryption_key)
            self._invalid_token_error = InvalidToken
            logger.debug(
                'Encryption enabled for push notification config store.'
            )

    async def initialize(self) -> None:
        """Initialize the database and create the table if needed."""
        if self._initialized:
            return

        logger.debug(
            'Initializing database schema for push notification configs...'
        )
        if self.create_table:
            mapper = class_mapper(self.config_model)
            tables_to_create = [
                table for table in mapper.tables if isinstance(table, Table)
            ]
            await _create_tables(self.engine, tables_to_create)
        self._initialized = True
        logger.debug(
            'Database schema for push notification configs initialized.'
        )

    async def _ensure_initialized(self) -> None:
        """Ensure the database connection is initialized."""
        if not self._initialized:
            await self.initialize()

    def _to_orm(
        self, task_id: str, config: TaskPushNotificationConfig, owner: str
    ) -> PushNotificationConfigModel:
        """Maps a TaskPushNotificationConfig proto to a SQLAlchemy model instance.

        The config data is serialized to JSON bytes, and encrypted if a key is configured.
        """
        if self.core_to_model_conversion:
            # The conversion may return the default model; re-map it to a custom table.
            return as_model(
                self.core_to_model_conversion(
                    task_id, config, owner, self._fernet
                ),
                self.config_model,
            )

        if _FAST_CONFIG_SCHEMA and type(config) is TaskPushNotificationConfig:
            json_payload = _serialize_push_config_v1(config).encode('utf-8')
        else:
            json_payload = MessageToJson(config).encode('utf-8')

        if self._fernet:
            data_to_store = self._fernet.encrypt(json_payload)
        else:
            data_to_store = json_payload

        return self.config_model(
            task_id=task_id,
            config_id=config.id,
            owner=owner,
            config_data=data_to_store,
            protocol_version='1.0',
        )

    def _from_orm(
        self, model_instance: PushNotificationConfigModel
    ) -> TaskPushNotificationConfig:
        """Maps a SQLAlchemy model instance to a TaskPushNotificationConfig proto.

        Handles decryption if a key is configured, with a fallback to plain JSON.
        """
        if self.model_to_core_conversion:
            return self.model_to_core_conversion(model_instance)

        payload = model_instance.config_data

        if self._fernet:
            invalid_token_error = self._invalid_token_error
            try:
                decrypted_payload = self._fernet.decrypt(payload)
                return self._parse_config(
                    decrypted_payload.decode('utf-8'),
                    model_instance.task_id,
                    model_instance.protocol_version,
                )
            except Exception as e:
                if invalid_token_error is not None and isinstance(
                    e, invalid_token_error
                ):
                    # Decryption failed. This could be because the data is not encrypted.
                    # We'll log a warning and try to parse it as plain JSON as a fallback.
                    logger.warning(
                        'Failed to decrypt push notification config for task %s, config %s. '
                        'Attempting to parse as unencrypted JSON. '
                        'This may indicate an incorrect encryption key or unencrypted data in the database.',
                        model_instance.task_id,
                        model_instance.config_id,
                    )
                    # Fall through to the unencrypted parsing logic below.
                else:
                    logger.exception(
                        'Failed to parse decrypted push notification config for task %s, config %s. '
                        'Data is corrupted or not valid JSON after decryption.',
                        model_instance.task_id,
                        model_instance.config_id,
                    )
                    raise ValueError(
                        'Failed to parse decrypted push notification config data'
                    ) from e

        # Try to parse as plain JSON.
        try:
            payload_str = (
                payload.decode('utf-8')
                if isinstance(payload, bytes)
                else payload
            )
            return self._parse_config(
                payload_str,
                model_instance.task_id,
                model_instance.protocol_version,
            )

        except Exception as e:
            if self._fernet:
                logger.exception(
                    'Failed to parse push notification config for task %s, config %s. '
                    'Decryption failed and the data is not valid JSON. '
                    'This likely indicates the data is corrupted or encrypted with a different key.',
                    model_instance.task_id,
                    model_instance.config_id,
                )
            else:
                # if no key is configured and the payload is not valid JSON.
                logger.exception(
                    'Failed to parse push notification config for task %s, config %s. '
                    'Data is not valid JSON and no encryption key is configured.',
                    model_instance.task_id,
                    model_instance.config_id,
                )
            raise ValueError(
                'Failed to parse push notification config data. '
                'Data is not valid JSON, or it is encrypted with the wrong key.'
            ) from e

    async def set_info(
        self,
        task_id: str,
        notification_config: TaskPushNotificationConfig,
        context: ServerCallContext,
    ) -> TaskPushNotificationConfig:
        """Sets or updates the push notification configuration for a task."""
        await self._ensure_initialized()
        owner = self.owner_resolver(context)

        config_to_save = normalize_push_notification_config(
            task_id, notification_config
        )

        db_config = self._to_orm(task_id, config_to_save, owner)
        async with self.async_session_maker.begin() as session:
            await session.merge(db_config)
            logger.debug(
                'Push notification config for task %s with config id %s for owner %s saved/updated.',
                task_id,
                config_to_save.id,
                owner,
            )
        return config_to_save

    async def _select_configs(
        self,
        *predicates: 'ColumnElement[bool]',
    ) -> list[TaskPushNotificationConfig]:
        """Loads configs matching the given predicates and decodes them."""
        await self._ensure_initialized()
        async with self.async_session_maker() as session:
            stmt = select(self.config_model)
            for predicate in predicates:
                stmt = stmt.where(predicate)
            result = await session.execute(stmt)
            models = result.scalars().all()

            configs = []
            for model in models:
                try:
                    configs.append(self._from_orm(model))
                except ValueError:  # noqa: PERF203
                    logger.exception(
                        'Could not deserialize push notification config for task %s, config %s, owner %s',
                        model.task_id,
                        model.config_id,
                        model.owner,
                    )
            return configs

    async def get_info(
        self,
        task_id: str,
        context: ServerCallContext,
    ) -> list[TaskPushNotificationConfig]:
        """Retrieves all push notification configurations for a task, for the given owner.

        Used by the user-callable read endpoints.
        """
        owner = self.owner_resolver(context)
        return await self._select_configs(
            self.config_model.task_id == task_id,
            self.config_model.owner == owner,
        )

    async def get_info_for_dispatch(
        self,
        task_id: str,
    ) -> list[TaskPushNotificationConfig]:
        """Retrieves all push notification configurations for a task, across all owners.

        Used by the push-notification dispatch path.
        """
        return await self._select_configs(
            self.config_model.task_id == task_id,
        )

    async def delete_info(
        self,
        task_id: str,
        context: ServerCallContext,
        config_id: str | None = None,
    ) -> None:
        """Deletes push notification configurations for a task.

        If config_id is provided, only that specific configuration is deleted.
        If config_id is None, all configurations for the task for the owner are deleted.
        """
        await self._ensure_initialized()
        owner = self.owner_resolver(context)
        async with self.async_session_maker.begin() as session:
            stmt = delete(self.config_model).where(
                self.config_model.task_id == task_id,
                self.config_model.owner == owner,
            )
            if config_id is not None:
                stmt = stmt.where(self.config_model.config_id == config_id)

            result = await session.execute(stmt)

            if result.rowcount > 0:  # ty:ignore[unresolved-attribute]
                logger.info(
                    'Deleted %s push notification config(s) for task %s, owner %s.',
                    result.rowcount,  # ty:ignore[unresolved-attribute]
                    task_id,
                    owner,
                )
            else:
                logger.warning(
                    'Attempted to delete push notification config for task %s, owner %s with config_id: %s that does not exist.',
                    task_id,
                    owner,
                    config_id,
                )

    def _parse_config(
        self,
        json_payload: str,
        task_id: str | None = None,
        protocol_version: str | None = None,
    ) -> TaskPushNotificationConfig:
        """Parses a JSON payload into a TaskPushNotificationConfig proto.

        Args:
            json_payload: The JSON payload to parse.
            task_id: The unique identifier of the task. Only required for legacy
                (0.3) protocol versions.
            protocol_version: The protocol version used for serialization.
        """
        if protocol_version == '1.0':
            if _FAST_CONFIG_SCHEMA:
                return _parse_push_config_v1(json_payload)
            return Parse(json_payload, TaskPushNotificationConfig())

        return compat_push_notification_config_model_to_core(
            json_payload, task_id or ''
        )
