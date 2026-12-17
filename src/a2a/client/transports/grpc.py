import asyncio
import logging

from collections.abc import AsyncGenerator, AsyncIterator, Callable
from contextlib import aclosing
from functools import wraps
from typing import Any, NoReturn, cast

from a2a.client.client import ClientCallContext
from a2a.client.errors import A2AClientError, A2AClientTimeoutError


try:
    import grpc  # type: ignore[reportMissingModuleSource]
except ImportError as e:
    raise ImportError(
        'A2AGrpcClient requires grpcio and grpcio-tools to be installed. '
        'Install with: '
        "'pip install a2a-sdk[grpc]'"
    ) from e


from google.rpc import (  # type: ignore[reportMissingModuleSource]
    error_details_pb2,
)

from a2a.client.client import ClientConfig
from a2a.client.optionals import Channel
from a2a.client.transports.base import ClientTransport, LiveStream
from a2a.types import a2a_pb2_grpc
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
from a2a.utils.constants import PROTOCOL_VERSION_CURRENT, VERSION_HEADER
from a2a.utils.errors import (
    A2A_REASON_TO_ERROR,
    A2AError,
    UnsupportedOperationError,
)
from a2a.utils.grpc_status import status_from_call
from a2a.utils.proto_utils import bad_request_to_validation_errors
from a2a.utils.telemetry import SpanKind, trace_class


logger = logging.getLogger(__name__)


def _map_grpc_error(
    e: grpc.aio.AioRpcError, *, unimplemented_unsupported: bool = False
) -> NoReturn:
    if e.code() == grpc.StatusCode.DEADLINE_EXCEEDED:
        raise A2AClientTimeoutError('Client Request timed out') from e

    status = status_from_call(cast('grpc.Call', e))
    data = None

    if status is not None:
        exception_cls: type[A2AError] | None = None
        metadata: dict[str, Any] = {}
        for detail in status.details:
            # `.DESCRIPTOR` is typed as a py/C union; `.Is` wants a Descriptor.
            if detail.Is(error_details_pb2.ErrorInfo.DESCRIPTOR):  # ty: ignore[invalid-argument-type]
                error_info = error_details_pb2.ErrorInfo()
                detail.Unpack(error_info)
                if error_info.domain == 'a2a-protocol.org':
                    exception_cls = A2A_REASON_TO_ERROR.get(error_info.reason)
                    metadata.update(error_info.metadata)
            elif detail.Is(error_details_pb2.BadRequest.DESCRIPTOR):  # ty: ignore[invalid-argument-type]
                bad_request = error_details_pb2.BadRequest()
                detail.Unpack(bad_request)
                data = {'errors': bad_request_to_validation_errors(bad_request)}

        if exception_cls:
            if metadata:
                data = {**metadata, **(data or {})}
            raise exception_cls(status.message, data=data) from e

    if unimplemented_unsupported and e.code() == grpc.StatusCode.UNIMPLEMENTED:
        # Only the live stream: a server without SendLiveMessage answers
        # with a bare UNIMPLEMENTED. Other methods keep A2AClientError.
        raise UnsupportedOperationError(
            e.details() or 'Operation is not supported'
        ) from e

    raise A2AClientError(f'gRPC Error {e.code().name}: {e.details()}') from e


def _handle_grpc_exception(func: Callable[..., Any]) -> Callable[..., Any]:
    @wraps(func)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return await func(*args, **kwargs)
        except grpc.aio.AioRpcError as e:
            _map_grpc_error(e)

    return wrapper


def _handle_grpc_stream_exception(
    func: Callable[..., Any],
) -> Callable[..., Any]:
    @wraps(func)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            async with aclosing(func(*args, **kwargs)) as stream:
                async for item in stream:
                    yield item
        except grpc.aio.AioRpcError as e:
            _map_grpc_error(e)

    return wrapper


@trace_class(kind=SpanKind.CLIENT)
class GrpcTransport(ClientTransport):
    """A gRPC transport for the A2A client."""

    def __init__(
        self,
        channel: Channel,
        agent_card: AgentCard | None,
        protocol_version: str = PROTOCOL_VERSION_CURRENT,
    ):
        """Initializes the GrpcTransport."""
        self.agent_card = agent_card
        self.channel = channel
        self.stub = a2a_pb2_grpc.A2AServiceStub(channel)
        self.protocol_version = protocol_version

    @classmethod
    def create(
        cls,
        card: AgentCard,
        url: str,
        config: ClientConfig,
        protocol_version: str = PROTOCOL_VERSION_CURRENT,
    ) -> 'GrpcTransport':
        """Creates a gRPC transport for the A2A client."""
        if config.grpc_channel_factory is None:
            raise ValueError('grpc_channel_factory is required when using gRPC')
        return cls(config.grpc_channel_factory(url), card, protocol_version)

    @_handle_grpc_exception
    async def send_message(
        self,
        request: SendMessageRequest,
        *,
        context: ClientCallContext | None = None,
    ) -> SendMessageResponse:
        """Sends a non-streaming message request to the agent."""
        return await self._call_grpc(
            self.stub.SendMessage,
            request,
            context,
        )

    @_handle_grpc_stream_exception
    async def send_message_streaming(
        self,
        request: SendMessageRequest,
        *,
        context: ClientCallContext | None = None,
    ) -> AsyncGenerator[StreamResponse]:
        """Sends a streaming message request to the agent and yields responses as they arrive."""
        async with aclosing(
            self._call_grpc_stream(
                self.stub.SendStreamingMessage,
                request,
                context,
            )
        ) as stream:
            async for response in stream:
                yield response

    @_handle_grpc_stream_exception
    async def subscribe(
        self,
        request: SubscribeToTaskRequest,
        *,
        context: ClientCallContext | None = None,
    ) -> AsyncGenerator[StreamResponse]:
        """Reconnects to get task updates."""
        async with aclosing(
            self._call_grpc_stream(
                self.stub.SubscribeToTask,
                request,
                context,
            )
        ) as stream:
            async for response in stream:
                yield response

    async def send_live_message(
        self,
        request: StreamRequest,
        *,
        context: ClientCallContext | None = None,
    ) -> LiveStream:
        """Opens a `SendLiveMessage` stream with its first request."""
        call = self.stub.SendLiveMessage(
            metadata=self._get_grpc_metadata(context),
            timeout=self._get_grpc_timeout(context),
        )
        stream = _GrpcLiveStream(call)
        try:
            await stream.send(request)
        except BaseException:
            await stream.close()
            raise
        return stream

    @_handle_grpc_exception
    async def get_task(
        self,
        request: GetTaskRequest,
        *,
        context: ClientCallContext | None = None,
    ) -> Task:
        """Retrieves the current state and history of a specific task."""
        return await self._call_grpc(
            self.stub.GetTask,
            request,
            context,
        )

    @_handle_grpc_exception
    async def list_tasks(
        self,
        request: ListTasksRequest,
        *,
        context: ClientCallContext | None = None,
    ) -> ListTasksResponse:
        """Retrieves tasks for an agent."""
        return await self._call_grpc(
            self.stub.ListTasks,
            request,
            context,
        )

    @_handle_grpc_exception
    async def cancel_task(
        self,
        request: CancelTaskRequest,
        *,
        context: ClientCallContext | None = None,
    ) -> Task:
        """Requests the agent to cancel a specific task."""
        return await self._call_grpc(
            self.stub.CancelTask,
            request,
            context,
        )

    @_handle_grpc_exception
    async def create_task_push_notification_config(
        self,
        request: TaskPushNotificationConfig,
        *,
        context: ClientCallContext | None = None,
    ) -> TaskPushNotificationConfig:
        """Sets or updates the push notification configuration for a specific task."""
        return await self._call_grpc(
            self.stub.CreateTaskPushNotificationConfig,
            request,
            context,
        )

    @_handle_grpc_exception
    async def get_task_push_notification_config(
        self,
        request: GetTaskPushNotificationConfigRequest,
        *,
        context: ClientCallContext | None = None,
    ) -> TaskPushNotificationConfig:
        """Retrieves the push notification configuration for a specific task."""
        return await self._call_grpc(
            self.stub.GetTaskPushNotificationConfig,
            request,
            context,
        )

    @_handle_grpc_exception
    async def list_task_push_notification_configs(
        self,
        request: ListTaskPushNotificationConfigsRequest,
        *,
        context: ClientCallContext | None = None,
    ) -> ListTaskPushNotificationConfigsResponse:
        """Lists push notification configurations for a specific task."""
        return await self._call_grpc(
            self.stub.ListTaskPushNotificationConfigs,
            request,
            context,
        )

    @_handle_grpc_exception
    async def delete_task_push_notification_config(
        self,
        request: DeleteTaskPushNotificationConfigRequest,
        *,
        context: ClientCallContext | None = None,
    ) -> None:
        """Deletes the push notification configuration for a specific task."""
        await self._call_grpc(
            self.stub.DeleteTaskPushNotificationConfig,
            request,
            context,
        )

    @_handle_grpc_exception
    async def get_extended_agent_card(
        self,
        request: GetExtendedAgentCardRequest,
        *,
        context: ClientCallContext | None = None,
    ) -> AgentCard:
        """Retrieves the agent's card."""
        card = self.agent_card
        if card and not card.capabilities.extended_agent_card:
            return card

        return await self._call_grpc(
            self.stub.GetExtendedAgentCard,
            request,
            context,
        )

    async def close(self) -> None:
        """Closes the gRPC channel."""
        await self.channel.close()

    def _get_grpc_metadata(
        self, context: ClientCallContext | None
    ) -> list[tuple[str, str]]:
        metadata: list[tuple[str, str]] = []
        if context and context.service_parameters:
            for key, value in context.service_parameters.items():
                metadata.append((key.lower(), value))
        if all(key != VERSION_HEADER.lower() for key, _ in metadata):
            metadata.insert(0, (VERSION_HEADER.lower(), self.protocol_version))
        return metadata

    def _get_grpc_timeout(
        self, context: ClientCallContext | None
    ) -> float | None:
        return context.timeout if context else None

    async def _call_grpc(
        self,
        method: Callable[..., Any],
        request: Any,
        context: ClientCallContext | None,
        **kwargs: Any,
    ) -> Any:
        return await method(
            request,
            metadata=self._get_grpc_metadata(context),
            timeout=self._get_grpc_timeout(context),
            **kwargs,
        )

    async def _call_grpc_stream(
        self,
        method: Callable[..., Any],
        request: Any,
        context: ClientCallContext | None,
        **kwargs: Any,
    ) -> AsyncGenerator[StreamResponse]:
        stream = method(
            request,
            metadata=self._get_grpc_metadata(context),
            timeout=self._get_grpc_timeout(context),
            **kwargs,
        )
        completed = False
        try:
            while True:
                response = await stream.read()
                if response == grpc.aio.EOF:  # pyright: ignore[reportAttributeAccessIssue]
                    completed = True
                    break
                yield response
        finally:
            if not completed:
                stream.cancel()


def _is_task_cancelled() -> bool:
    # grpc.aio raises CancelledError from write()/done_writing() when
    # close() cancels the call, without canceling the caller's task.
    task = asyncio.current_task()
    cancelling = getattr(task, 'cancelling', None)
    return cancelling is not None and cancelling() > 0


class _GrpcLiveStream(LiveStream):
    def __init__(self, call: Any) -> None:
        self._call = call
        # Set by close(): the pending read is then told to stop.
        self._closed = asyncio.Event()
        # grpc.aio.StreamStreamCall.write() / done_writing() cannot overlap.
        self._write_lock = asyncio.Lock()
        self._done_writing = False
        self._reading = False
        self._terminal_error: BaseException | None = None

    def _raise_write_closed(
        self, cause: BaseException | None = None
    ) -> NoReturn:
        if self._terminal_error is not None:
            raise self._terminal_error from cause
        if self._done_writing:
            raise A2AClientError('Cannot send after done_sending()') from cause
        raise A2AClientError('The live stream has ended') from cause

    async def send(self, request: StreamRequest) -> None:
        async with self._write_lock:
            if self._closed.is_set() or self._done_writing:
                self._raise_write_closed()
            try:
                await self._call.write(request)
            except grpc.aio.AioRpcError as e:
                _map_grpc_error(e, unimplemented_unsupported=True)
            except asyncio.InvalidStateError as e:
                self._raise_write_closed(e)
            except asyncio.CancelledError as e:
                if self._closed.is_set() and not _is_task_cancelled():
                    self._raise_write_closed(e)
                if not self._closed.is_set():
                    await self.close()
                raise

    async def done_sending(self) -> None:
        async with self._write_lock:
            if self._closed.is_set():
                self._raise_write_closed()
            if self._done_writing:
                return
            try:
                await self._call.done_writing()
                self._done_writing = True
            except grpc.aio.AioRpcError as e:
                _map_grpc_error(e, unimplemented_unsupported=True)
            except asyncio.InvalidStateError as e:
                self._raise_write_closed(e)
            except asyncio.CancelledError as e:
                if self._closed.is_set() and not _is_task_cancelled():
                    self._raise_write_closed(e)
                if not self._closed.is_set():
                    await self.close()
                raise

    async def responses(self) -> AsyncIterator[StreamResponse]:
        if self._reading:
            raise A2AClientError('Live stream responses are already being read')
        self._reading = True
        closed = asyncio.ensure_future(self._closed.wait())
        read: asyncio.Future[Any] | None = None
        try:
            while True:
                read = asyncio.ensure_future(self._call.read())
                await asyncio.wait(
                    {read, closed}, return_when=asyncio.FIRST_COMPLETED
                )
                if closed.done():
                    # close() ends iteration cleanly rather than raising from
                    # the canceled call.
                    return
                response = read.result()
                if response == grpc.aio.EOF:  # pyright: ignore[reportAttributeAccessIssue]
                    return
                if response.WhichOneof('payload') is None:
                    # Spec §3.2.3: ignore unrecognized StreamResponse payloads.
                    continue
                yield response
        except grpc.aio.AioRpcError as e:
            if self._closed.is_set():
                return
            try:
                _map_grpc_error(e, unimplemented_unsupported=True)
            except BaseException as mapped:
                self._terminal_error = mapped
                raise
        finally:
            self._reading = False
            pending = [f for f in (read, closed) if f is not None]
            for future in pending:
                future.cancel()
            await asyncio.gather(*pending, return_exceptions=True)

    async def close(self) -> None:
        self._closed.set()
        self._call.cancel()
