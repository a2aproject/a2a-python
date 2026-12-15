import copy

from collections.abc import AsyncGenerator, AsyncIterator, Callable
from contextlib import aclosing

from a2a.client.client import ClientCallContext
from a2a.client.transports.base import ClientTransport, LiveStream
from a2a.types.a2a_pb2 import (
    AgentCard,
    CancelTaskRequest,
    DeleteTaskPushNotificationConfigRequest,
    GetExtendedAgentCardRequest,
    GetTaskPushNotificationConfigRequest,
    GetTaskRequest,
    ListTaskPushNotificationConfigsRequest,
    ListTaskPushNotificationConfigsResponse,
    ListTasksRequest,
    ListTasksResponse,
    SendMessageRequest,
    SendMessageResponse,
    StreamRequest,
    StreamResponse,
    SubscribeToTaskRequest,
    Task,
    TaskPushNotificationConfig,
)


class TenantTransportDecorator(ClientTransport):
    """A transport decorator that attaches a tenant to all requests."""

    def __init__(self, base: ClientTransport, tenant: str):
        self._base = base
        self._tenant = tenant

    def _resolve_tenant(self, tenant: str) -> str:
        """If tenant is not provided, use the default tenant.

        Returns:
            The tenant used for the request.
        """
        return tenant or self._tenant

    async def send_message(
        self,
        request: SendMessageRequest,
        *,
        context: ClientCallContext | None = None,
    ) -> SendMessageResponse:
        """Sends a streaming message request to the agent and yields responses as they arrive."""
        request = copy.deepcopy(request)
        request.tenant = self._resolve_tenant(request.tenant)
        return await self._base.send_message(request, context=context)

    async def send_message_streaming(
        self,
        request: SendMessageRequest,
        *,
        context: ClientCallContext | None = None,
    ) -> AsyncGenerator[StreamResponse]:
        """Sends a streaming message request to the agent and yields responses."""
        request = copy.deepcopy(request)
        request.tenant = self._resolve_tenant(request.tenant)
        async with aclosing(
            self._base.send_message_streaming(request, context=context)
        ) as stream:
            async for event in stream:
                yield event

    async def get_task(
        self,
        request: GetTaskRequest,
        *,
        context: ClientCallContext | None = None,
    ) -> Task:
        """Retrieves the current state and history of a specific task."""
        request = copy.deepcopy(request)
        request.tenant = self._resolve_tenant(request.tenant)
        return await self._base.get_task(request, context=context)

    async def list_tasks(
        self,
        request: ListTasksRequest,
        *,
        context: ClientCallContext | None = None,
    ) -> ListTasksResponse:
        """Retrieves tasks for an agent."""
        request = copy.deepcopy(request)
        request.tenant = self._resolve_tenant(request.tenant)
        return await self._base.list_tasks(request, context=context)

    async def cancel_task(
        self,
        request: CancelTaskRequest,
        *,
        context: ClientCallContext | None = None,
    ) -> Task:
        """Requests the agent to cancel a specific task."""
        request = copy.deepcopy(request)
        request.tenant = self._resolve_tenant(request.tenant)
        return await self._base.cancel_task(request, context=context)

    async def create_task_push_notification_config(
        self,
        request: TaskPushNotificationConfig,
        *,
        context: ClientCallContext | None = None,
    ) -> TaskPushNotificationConfig:
        """Sets or updates the push notification configuration for a specific task."""
        request = copy.deepcopy(request)
        request.tenant = self._resolve_tenant(request.tenant)
        return await self._base.create_task_push_notification_config(
            request, context=context
        )

    async def get_task_push_notification_config(
        self,
        request: GetTaskPushNotificationConfigRequest,
        *,
        context: ClientCallContext | None = None,
    ) -> TaskPushNotificationConfig:
        """Retrieves the push notification configuration for a specific task."""
        request = copy.deepcopy(request)
        request.tenant = self._resolve_tenant(request.tenant)
        return await self._base.get_task_push_notification_config(
            request, context=context
        )

    async def list_task_push_notification_configs(
        self,
        request: ListTaskPushNotificationConfigsRequest,
        *,
        context: ClientCallContext | None = None,
    ) -> ListTaskPushNotificationConfigsResponse:
        """Lists push notification configurations for a specific task."""
        request = copy.deepcopy(request)
        request.tenant = self._resolve_tenant(request.tenant)
        return await self._base.list_task_push_notification_configs(
            request, context=context
        )

    async def delete_task_push_notification_config(
        self,
        request: DeleteTaskPushNotificationConfigRequest,
        *,
        context: ClientCallContext | None = None,
    ) -> None:
        """Deletes the push notification configuration for a specific task."""
        request = copy.deepcopy(request)
        request.tenant = self._resolve_tenant(request.tenant)
        await self._base.delete_task_push_notification_config(
            request, context=context
        )

    async def subscribe(
        self,
        request: SubscribeToTaskRequest,
        *,
        context: ClientCallContext | None = None,
    ) -> AsyncGenerator[StreamResponse]:
        """Reconnects to get task updates."""
        request = copy.deepcopy(request)
        request.tenant = self._resolve_tenant(request.tenant)
        async with aclosing(
            self._base.subscribe(request, context=context)
        ) as stream:
            async for event in stream:
                yield event

    async def send_live_message(
        self,
        request: StreamRequest,
        *,
        context: ClientCallContext | None = None,
    ) -> LiveStream:
        """Opens a live stream; every request on it names the tenant."""
        request = copy.deepcopy(request)
        request.tenant = self._resolve_tenant(_stream_request_tenant(request))
        base = await self._base.send_live_message(request, context=context)
        return _TenantLiveStream(base, self._resolve_tenant)

    async def get_extended_agent_card(
        self,
        request: GetExtendedAgentCardRequest,
        *,
        context: ClientCallContext | None = None,
    ) -> AgentCard:
        """Retrieves the Extended AgentCard."""
        request = copy.deepcopy(request)
        request.tenant = self._resolve_tenant(request.tenant)
        return await self._base.get_extended_agent_card(
            request,
            context=context,
        )

    async def close(self) -> None:
        """Closes the transport."""
        await self._base.close()


def _stream_request_tenant(request: StreamRequest) -> str:
    """Returns the outer tenant, or the inner payload's tenant if outer is empty."""
    if request.tenant:
        return request.tenant
    payload = request.WhichOneof('payload')
    if payload == 'request':
        return request.request.tenant
    if payload == 'subscribe':
        return request.subscribe.tenant
    return ''


class _TenantLiveStream(LiveStream):
    def __init__(self, base: LiveStream, resolve: Callable[[str], str]):
        self._base = base
        self._resolve = resolve

    async def send(self, request: StreamRequest) -> None:
        request = copy.deepcopy(request)
        request.tenant = self._resolve(_stream_request_tenant(request))
        await self._base.send(request)

    async def done_sending(self) -> None:
        await self._base.done_sending()

    def responses(self) -> AsyncIterator[StreamResponse]:
        return self._base.responses()

    async def close(self) -> None:
        await self._base.close()
