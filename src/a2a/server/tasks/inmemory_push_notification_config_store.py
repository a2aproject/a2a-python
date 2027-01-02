import logging
import threading

from collections.abc import Iterable

from a2a.server.context import ServerCallContext
from a2a.server.owner_resolver import OwnerResolver, resolve_user_scope
from a2a.server.tasks.push_notification_config_store import (
    PushNotificationConfigStore,
    normalize_push_notification_config,
)
from a2a.types.a2a_pb2 import TaskPushNotificationConfig


logger = logging.getLogger(__name__)


class InMemoryPushNotificationConfigStore(PushNotificationConfigStore):
    """In-memory implementation of PushNotificationConfigStore interface.

    Stores push notification configurations in a nested dictionary in memory,
    keyed by owner then task_id.
    """

    def __init__(
        self,
        owner_resolver: OwnerResolver = resolve_user_scope,
    ) -> None:
        """Initializes the InMemoryPushNotificationConfigStore."""
        self.lock = threading.RLock()
        self._push_notification_infos: dict[
            str, dict[str, list[TaskPushNotificationConfig]]
        ] = {}
        # Cross-owner secondary index keyed by task_id -> {(owner, config_id): config}
        # so push dispatch lookup is O(1) for tasks without configs and O(K_task)
        # rather than O(num_owners) on every streaming event.
        self._configs_by_task_id: dict[
            str, dict[tuple[str, str], TaskPushNotificationConfig]
        ] = {}
        self.owner_resolver = owner_resolver

    def _get_owner_push_notification_infos(
        self, owner: str
    ) -> dict[str, list[TaskPushNotificationConfig]]:
        return self._push_notification_infos.get(owner, {})

    async def set_info(
        self,
        task_id: str,
        notification_config: TaskPushNotificationConfig,
        context: ServerCallContext,
    ) -> TaskPushNotificationConfig:
        """Sets or updates the push notification configuration for a task in memory."""
        owner = self.owner_resolver(context)
        stored = normalize_push_notification_config(
            task_id, notification_config
        )

        with self.lock:
            owner_infos = self._push_notification_infos.setdefault(owner, {})
            configurations = owner_infos.get(task_id)
            if configurations is None:
                configurations = []
                owner_infos[task_id] = configurations

            # Update existing config with the same ID in place without mutating
            # the list while iterating.
            for idx, existing in enumerate(configurations):
                if existing.id == stored.id:
                    configurations[idx] = stored
                    break
            else:
                configurations.append(stored)

            task_bucket = self._configs_by_task_id.get(task_id)
            if task_bucket is None:
                self._configs_by_task_id[task_id] = {(owner, stored.id): stored}
            else:
                task_bucket[(owner, stored.id)] = stored

            logger.debug(
                'Push notification config for task %s with config id %s for owner %s saved/updated.',
                task_id,
                stored.id,
                owner,
            )

        result = TaskPushNotificationConfig()
        result.CopyFrom(stored)
        return result

    async def get_info(
        self,
        task_id: str,
        context: ServerCallContext,
    ) -> list[TaskPushNotificationConfig]:
        """Retrieves all push notification configurations for a task from memory, for the given owner.

        Used by the user-callable read endpoints.
        """
        owner = self.owner_resolver(context)
        with self.lock:
            owner_infos = self._get_owner_push_notification_infos(owner)
            return list(owner_infos.get(task_id, []))

    async def get_info_for_dispatch(
        self,
        task_id: str,
    ) -> list[TaskPushNotificationConfig]:
        """Retrieves all push notification configurations for a task across all owners.

        Used by the push-notification dispatch path.
        """
        with self.lock:
            task_bucket = self._configs_by_task_id.get(task_id)
            return list(task_bucket.values()) if task_bucket else []

    def _remove_from_dispatch_index(
        self, task_id: str, owner: str, config_ids: Iterable[str]
    ) -> None:
        task_bucket = self._configs_by_task_id.get(task_id)
        if task_bucket is None:
            return
        for cid in config_ids:
            task_bucket.pop((owner, cid), None)
        if not task_bucket:
            del self._configs_by_task_id[task_id]

    async def delete_info(
        self,
        task_id: str,
        context: ServerCallContext,
        config_id: str | None = None,
    ) -> None:
        """Deletes push notification configurations for a task from memory.

        If config_id is provided, only that specific configuration is deleted.
        If config_id is None, all configurations for the task for the owner are deleted.
        """
        owner = self.owner_resolver(context)
        with self.lock:
            owner_infos = self._get_owner_push_notification_infos(owner)
            configurations = owner_infos.get(task_id)
            if configurations is None:
                logger.warning(
                    'Attempted to delete push notification config for task %s, owner %s that does not exist.',
                    task_id,
                    owner,
                )
                return

            if config_id is None:
                removed = owner_infos.pop(task_id)
                self._remove_from_dispatch_index(
                    task_id, owner, (cfg.id for cfg in removed)
                )
                logger.info(
                    'Deleted all push notification configs for task %s, owner %s.',
                    task_id,
                    owner,
                )
            else:
                removed_id: str | None = None
                for idx, config in enumerate(configurations):
                    if config.id == config_id:
                        del configurations[idx]
                        removed_id = config_id
                        break
                if removed_id is not None:
                    self._remove_from_dispatch_index(
                        task_id, owner, (removed_id,)
                    )
                    logger.info(
                        'Deleted push notification config %s for task %s, owner %s.',
                        config_id,
                        task_id,
                        owner,
                    )
                    if not configurations:
                        del owner_infos[task_id]
                else:
                    logger.warning(
                        'Attempted to delete push notification config %s for task %s, owner %s that does not exist.',
                        config_id,
                        task_id,
                        owner,
                    )

            if not owner_infos:
                del self._push_notification_infos[owner]
