from abc import ABC, abstractmethod
from collections.abc import AsyncGenerator, AsyncIterator
from types import TracebackType

from typing_extensions import Self

from a2a.client.client import ClientCallContext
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


class LiveStream(ABC):
    """The transport side of an open `SendLiveMessage` call."""

    @abstractmethod
    async def send(self, request: StreamRequest) -> None:
        """Sends a request to the agent."""

    @abstractmethod
    async def done_sending(self) -> None:
        """Tells the agent no more requests follow; responses keep coming."""

    @abstractmethod
    def responses(self) -> AsyncIterator[StreamResponse]:
        """Yields what the agent sends until the stream ends."""

    @abstractmethod
    async def close(self) -> None:
        """Ends the call."""


def stream_request_tenant(request: StreamRequest) -> str:
    """Returns the outer tenant, or the inner payload's tenant if outer is empty."""
    if request.tenant:
        return request.tenant
    payload = request.WhichOneof('payload')
    if payload == 'request':
        return request.request.tenant
    if payload == 'subscribe':
        return request.subscribe.tenant
    return ''


class ClientTransport(ABC):
    """Abstract base class for a client transport."""

    async def __aenter__(self) -> Self:
        """Enters the async context manager, returning the transport itself."""
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        """Exits the async context manager, ensuring close() is called."""
        await self.close()

    @abstractmethod
    async def send_message(
        self,
        request: SendMessageRequest,
        *,
        context: ClientCallContext | None = None,
    ) -> SendMessageResponse:
        """Sends a non-streaming message request to the agent."""

    @abstractmethod
    async def send_message_streaming(
        self,
        request: SendMessageRequest,
        *,
        context: ClientCallContext | None = None,
    ) -> AsyncGenerator[StreamResponse]:
        """Sends a streaming message request to the agent and yields responses as they arrive."""
        return
        yield

    async def send_live_message(
        self,
        request: StreamRequest,
        *,
        context: ClientCallContext | None = None,
    ) -> LiveStream:
        """Opens a `SendLiveMessage` stream with its first request.

        The built-in gRPC, JSON-RPC and REST transports implement it; a
        custom transport that does not raises `NotImplementedError`. On
        JSON-RPC and REST the opening request opens an SSE stream and each
        later `LiveStream.send()` makes a `SendMessage` call with
        `returnImmediately: true`, raising if that call fails; over gRPC a
        declined message arrives as a `StreamResponse` with `error` set.
        """
        raise NotImplementedError(
            f'{type(self).__name__} does not support SendLiveMessage'
        )

    @abstractmethod
    async def get_task(
        self,
        request: GetTaskRequest,
        *,
        context: ClientCallContext | None = None,
    ) -> Task:
        """Retrieves the current state and history of a specific task."""

    @abstractmethod
    async def list_tasks(
        self,
        request: ListTasksRequest,
        *,
        context: ClientCallContext | None = None,
    ) -> ListTasksResponse:
        """Retrieves tasks for an agent."""

    @abstractmethod
    async def cancel_task(
        self,
        request: CancelTaskRequest,
        *,
        context: ClientCallContext | None = None,
    ) -> Task:
        """Requests the agent to cancel a specific task."""

    @abstractmethod
    async def create_task_push_notification_config(
        self,
        request: TaskPushNotificationConfig,
        *,
        context: ClientCallContext | None = None,
    ) -> TaskPushNotificationConfig:
        """Sets or updates the push notification configuration for a specific task."""

    @abstractmethod
    async def get_task_push_notification_config(
        self,
        request: GetTaskPushNotificationConfigRequest,
        *,
        context: ClientCallContext | None = None,
    ) -> TaskPushNotificationConfig:
        """Retrieves the push notification configuration for a specific task."""

    @abstractmethod
    async def list_task_push_notification_configs(
        self,
        request: ListTaskPushNotificationConfigsRequest,
        *,
        context: ClientCallContext | None = None,
    ) -> ListTaskPushNotificationConfigsResponse:
        """Lists push notification configurations for a specific task."""

    @abstractmethod
    async def delete_task_push_notification_config(
        self,
        request: DeleteTaskPushNotificationConfigRequest,
        *,
        context: ClientCallContext | None = None,
    ) -> None:
        """Deletes the push notification configuration for a specific task."""

    @abstractmethod
    async def subscribe(
        self,
        request: SubscribeToTaskRequest,
        *,
        context: ClientCallContext | None = None,
    ) -> AsyncGenerator[StreamResponse]:
        """Reconnects to get task updates."""
        return
        yield

    @abstractmethod
    async def get_extended_agent_card(
        self,
        request: GetExtendedAgentCardRequest,
        *,
        context: ClientCallContext | None = None,
    ) -> AgentCard:
        """Retrieves the Extended AgentCard."""

    @abstractmethod
    async def close(self) -> None:
        """Closes the transport."""
