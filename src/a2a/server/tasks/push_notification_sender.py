import logging

from abc import ABC, abstractmethod

from a2a.types.a2a_pb2 import (
    Task,
    TaskArtifactUpdateEvent,
    TaskStatusUpdateEvent,
)


PushNotificationEvent = Task | TaskStatusUpdateEvent | TaskArtifactUpdateEvent

logger = logging.getLogger(__name__)


class PushNotificationSender(ABC):
    """Interface for sending push notifications for tasks."""

    @abstractmethod
    async def send_notification(
        self, task_id: str, event: PushNotificationEvent
    ) -> None:
        """Sends a push notification containing the latest task state.

        Implementations are treated as best-effort: the framework catches
        and logs any exception raised here, so a failure never affects the
        task lifecycle or the event stream.
        """


async def send_push_notification(
    push_sender: PushNotificationSender | None,
    task_id: str,
    event: PushNotificationEvent,
) -> None:
    """Sends a push notification for `event`; failures are logged, not raised."""
    if push_sender is None or not task_id:
        return
    logger.debug('Sending push notification for task %s', task_id)
    try:
        await push_sender.send_notification(task_id, event)
    except Exception:
        # Push delivery is best-effort: a sender failure must not fail the
        # task or disturb the event stream. This guard is defense-in-depth on
        # top of the boundary inside BasePushNotificationSender, and also
        # protects against custom PushNotificationSender implementations.
        logger.exception(
            'Push notification sender raised for task %s; ignoring the '
            'failure.',
            task_id,
        )
