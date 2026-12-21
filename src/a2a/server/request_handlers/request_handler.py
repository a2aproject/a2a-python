import functools
import inspect
import logging

from abc import ABC, abstractmethod
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from typing import Any

from google.protobuf.message import Message as ProtoMessage

from a2a.server.context import ServerCallContext
from a2a.server.events.event_queue import TaskEvent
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
    Message,
    SendMessageRequest,
    StreamError,
    StreamRequest,
    SubscribeToTaskRequest,
    Task,
    TaskPushNotificationConfig,
)
from a2a.utils.errors import UnsupportedOperationError
from a2a.utils.extension_validator import validate_required_extensions
from a2a.utils.proto_utils import validate_proto_required_fields
from a2a.utils.task import validate_supported_send_fields


class RequestHandler(ABC):
    """A2A request handler interface.

    This interface defines the methods that an A2A server implementation must
    provide to handle incoming A2A requests from any transport (gRPC, REST, JSON-RPC).
    """

    @abstractmethod
    async def on_get_task(
        self,
        params: GetTaskRequest,
        context: ServerCallContext,
    ) -> Task | None:
        """Handles the 'tasks/get' method.

        Retrieves the state and history of a specific task.

        Args:
            params: Parameters specifying the task ID and optionally history length.
            context: Context provided by the server.

        Returns:
            The `Task` object if found, otherwise `None`.
        """

    @abstractmethod
    async def on_list_tasks(
        self, params: ListTasksRequest, context: ServerCallContext
    ) -> ListTasksResponse:
        """Handles the tasks/list method.

        Retrieves all tasks for an agent. Supports filtering, pagination,
        ordering, limiting the history length, excluding artifacts, etc.

        Args:
            params: Parameters with filtering criteria.
            context: Context provided by the server.

        Returns:
            The `ListTasksResponse` containing the tasks.
        """

    @abstractmethod
    async def on_cancel_task(
        self,
        params: CancelTaskRequest,
        context: ServerCallContext,
    ) -> Task | None:
        """Handles the 'tasks/cancel' method.

        Requests the agent to cancel an ongoing task.

        Args:
            params: Parameters specifying the task ID.
            context: Context provided by the server.

        Returns:
            The `Task` object with its status updated to canceled, or `None` if the task was not found.
        """

    @abstractmethod
    async def on_message_send(
        self,
        params: SendMessageRequest,
        context: ServerCallContext,
    ) -> Task | Message:
        """Handles the 'message/send' method (non-streaming).

        Sends a message to the agent to create, continue, or restart a task,
        and waits for the final result (Task or Message).

        Args:
            params: Parameters including the message and configuration.
            context: Context provided by the server.

        Returns:
            The final `Task` object or a final `Message` object.
        """

    @abstractmethod
    async def on_message_send_stream(
        self,
        params: SendMessageRequest,
        context: ServerCallContext,
    ) -> AsyncGenerator[TaskEvent]:
        """Handles the 'message/stream' method (streaming).

        Sends a message to the agent and yields stream events as they are
        produced (Task updates, Message chunks, Artifact updates).

        Args:
            params: Parameters including the message and configuration.
            context: Context provided by the server.

        Yields:
            `Event` objects from the agent's execution.
        """
        # This is needed for typechecker to recognise this method as an async generator.
        raise UnsupportedOperationError
        yield

    async def on_send_live_message(
        self,
        requests: AsyncIterator[StreamRequest],
        context: ServerCallContext,
    ) -> AsyncGenerator[TaskEvent | StreamError]:
        """Handles the 'SendLiveMessage' method (bidirectional streaming).

        The first request binds the stream to a task; later requests send
        messages to it. Not supported unless a handler overrides it.

        Args:
            requests: The client's requests, in the order they arrive.
            context: Context provided by the server.

        Yields:
            Task events, and a `StreamError` for each declined request.
        """
        raise UnsupportedOperationError
        yield

    async def on_open_live_stream(
        self,
        params: StreamRequest,
        context: ServerCallContext,
    ) -> AsyncGenerator[TaskEvent, None]:
        """Handles a single-request 'SendLiveMessage' call (A2A 1.1 sections 5.9, 9.4.9, 11.3.1, 11.7).

        Used by the HTTP bindings (REST and JSON-RPC), where each call carries
        one `StreamRequest` and opens a server-sent event stream for the task
        it creates, continues, or subscribes to. Unlike `on_send_live_message`,
        this stream never yields `StreamError`; any rejection or failure to
        admit or save the opening request raises before the first event is
        yielded so the binding can return its ordinary error response without
        opening a stream. Not supported unless a handler overrides it.

        Args:
            params: The single `StreamRequest` opening the stream.
            context: Context provided by the server.

        Yields:
            `TaskEvent` objects for the bound task until it reaches a terminal
            state (or a direct `Message` reply).

        Raises:
            InvalidParamsError: If the request payload is missing, unknown,
                malformed, or fails validation.
            TaskNotFoundError: If the named task does not exist.
            TaskGenerationMismatchError: If `if_generation_match` does not
                match the task's current generation.
            UnavailableError: If the task cannot accept the opening input right
                now (for example, the agent does not support live input while a
                turn is running, the inbox is full, or the task is not created
                yet).
            UnsupportedOperationError: If the handler or agent does not support
                streaming or live messages, or the task is in a terminal state.
            A2AError: For any other protocol error raised while opening the
                stream (including forwarded replica failures).
        """
        raise UnsupportedOperationError
        yield

    @abstractmethod
    async def on_create_task_push_notification_config(
        self,
        params: TaskPushNotificationConfig,
        context: ServerCallContext,
    ) -> TaskPushNotificationConfig:
        """Handles the 'tasks/pushNotificationConfig/create' method.

        Sets or updates the push notification configuration for a task.

        Args:
            params: Parameters including the task ID and push notification configuration.
            context: Context provided by the server.

        Returns:
            The provided `TaskPushNotificationConfig` upon success.
        """

    @abstractmethod
    async def on_get_task_push_notification_config(
        self,
        params: GetTaskPushNotificationConfigRequest,
        context: ServerCallContext,
    ) -> TaskPushNotificationConfig:
        """Handles the 'tasks/pushNotificationConfig/get' method.

        Retrieves the current push notification configuration for a task.

        Args:
            params: Parameters including the task ID.
            context: Context provided by the server.

        Returns:
            The `TaskPushNotificationConfig` for the task.
        """

    @abstractmethod
    async def on_subscribe_to_task(
        self,
        params: SubscribeToTaskRequest,
        context: ServerCallContext,
    ) -> AsyncGenerator[TaskEvent]:
        """Handles the 'SubscribeToTask' method.

        Allows a client to subscribe to a running streaming task's event stream.

        Args:
            params: Parameters including the task ID.
            context: Context provided by the server.

        Yields:
             `Event` objects from the agent's ongoing execution for the specified task.
        """
        raise UnsupportedOperationError
        yield

    @abstractmethod
    async def on_list_task_push_notification_configs(
        self,
        params: ListTaskPushNotificationConfigsRequest,
        context: ServerCallContext,
    ) -> ListTaskPushNotificationConfigsResponse:
        """Handles the 'ListTaskPushNotificationConfigs' method.

        Retrieves the current push notification configurations for a task.

        Args:
            params: Parameters including the task ID.
            context: Context provided by the server.

        Returns:
            The `list[TaskPushNotificationConfig]` for the task.
        """

    @abstractmethod
    async def on_delete_task_push_notification_config(
        self,
        params: DeleteTaskPushNotificationConfigRequest,
        context: ServerCallContext,
    ) -> None:
        """Handles the 'tasks/pushNotificationConfig/delete' method.

        Deletes a push notification configuration associated with a task.

        Args:
            params: Parameters including the task ID.
            context: Context provided by the server.

        Returns:
            None
        """

    @abstractmethod
    async def on_get_extended_agent_card(
        self,
        params: GetExtendedAgentCardRequest,
        context: ServerCallContext,
    ) -> AgentCard:
        """Handles the 'GetExtendedAgentCard' method.

        Retrieves the extended agent card for the agent.

        Args:
            params: Parameters for the request.
            context: Context provided by the server.

        Returns:
            The `AgentCard` object representing the extended properties of the agent.

        """


def _check_request_params(
    check: Callable[[Any, Any], None],
) -> Callable[[Callable], Callable]:
    """Returns a decorator that runs `check(self, params)` before the method.

    Works for coroutine methods and async-generator methods. A check meant
    to run before the required-field check goes outside
    `validate_request_params`.
    """

    def decorator(method: Callable) -> Callable:
        if inspect.isasyncgenfunction(method):

            @functools.wraps(method)
            async def async_gen_wrapper(
                self: RequestHandler,
                params: Any,
                context: ServerCallContext,
                *args: Any,
                **kwargs: Any,
            ) -> Any:
                if params is not None:
                    check(self, params)
                # Ensure the inner async generator is closed explicitly;
                # bare async-for does not call aclose() on GeneratorExit,
                # which on Python 3.12+ prevents the except/finally blocks
                # in on_message_send_stream from running on client disconnect
                # (background_consume and cleanup_producer tasks are never created).
                inner = method(self, params, context, *args, **kwargs)
                try:
                    async for item in inner:
                        yield item
                finally:
                    await inner.aclose()

            return async_gen_wrapper

        @functools.wraps(method)
        async def async_wrapper(
            self: RequestHandler,
            params: Any,
            context: ServerCallContext,
            *args: Any,
            **kwargs: Any,
        ) -> Any:
            if params is not None:
                check(self, params)
            return await method(self, params, context, *args, **kwargs)

        return async_wrapper

    return decorator


def _refuse_unsupported_send_fields(method: Callable) -> Callable:
    """Rejects `artifact_updates` for handlers that do not accept them.

    Used by `LegacyRequestHandler`; apply outside `validate_request_params`
    so a request with `artifact_updates` gets `UnsupportedOperationError`
    even when an update omits the IDs the required-field check requires.
    Custom handlers using `validate_request_params` are not affected.
    """
    return _check_request_params(
        lambda _self, params: validate_supported_send_fields(params)
    )(method)


def validate_request_params(method: Callable) -> Callable:
    """Decorator for RequestHandler methods to validate required fields on incoming requests."""
    return _check_request_params(
        lambda _self, params: validate_proto_required_fields(params)
    )(method)


def check_required_extensions(method: Callable) -> Callable:
    """Rejects a call missing a required extension when the handler enables the check."""

    def _check(self: Any, context: ServerCallContext) -> None:
        if getattr(self, '_validate_required_extensions', False):
            validate_required_extensions(
                context.requested_extensions, self._agent_card
            )

    if inspect.isasyncgenfunction(method):

        @functools.wraps(method)
        async def async_gen_wrapper(
            self: Any,
            params: ProtoMessage,
            context: ServerCallContext,
            *args: Any,
            **kwargs: Any,
        ) -> Any:
            _check(self, context)
            inner = method(self, params, context, *args, **kwargs)
            try:
                async for item in inner:
                    yield item
            finally:
                await inner.aclose()

        return async_gen_wrapper

    @functools.wraps(method)
    async def async_wrapper(
        self: Any,
        params: ProtoMessage,
        context: ServerCallContext,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        _check(self, context)
        return await method(self, params, context, *args, **kwargs)

    return async_wrapper


def validate(
    expression: Callable[[Any], bool],
    error_message: str | None = None,
    error_type: type[Exception] = UnsupportedOperationError,
) -> Callable:
    """Decorator that validates if a given expression evaluates to True.

    Typically used on class methods to check capabilities or configuration
    before executing the method's logic. If the expression is False,
    the specified `error_type` (defaults to `UnsupportedOperationError`) is raised.

    Args:
        expression: A callable that takes the instance (`self`) as its argument
                    and returns a boolean.
        error_message: An optional custom error message for the error raised.
                       If None, the string representation of the expression will be used.
        error_type: The exception class to raise on validation failure.
                   Must take a `message` keyword argument (inherited from A2AError).

    Examples:
        Demonstrating with an async method:
        >>> import asyncio
        >>> from a2a.utils.errors import UnsupportedOperationError
        >>>
        >>> class MyAgent:
        ...     def __init__(self, streaming_enabled: bool):
        ...         self.streaming_enabled = streaming_enabled
        ...
        ...     @validate(
        ...         lambda self: self.streaming_enabled,
        ...         'Streaming is not enabled for this agent',
        ...     )
        ...     async def stream_response(self, message: str):
        ...         return f'Streaming: {message}'
        >>>
        >>> async def run_async_test():
        ...     # Successful call
        ...     agent_ok = MyAgent(streaming_enabled=True)
        ...     result = await agent_ok.stream_response('hello')
        ...     print(result)
        ...
        ...     # Call that fails validation
        ...     agent_fail = MyAgent(streaming_enabled=False)
        ...     try:
        ...         await agent_fail.stream_response('world')
        ...     except UnsupportedOperationError as e:
        ...         print(e.message)
        >>>
        >>> asyncio.run(run_async_test())
        Streaming: hello
        Streaming is not enabled for this agent

        Demonstrating with a sync method:
        >>> class SecureAgent:
        ...     def __init__(self):
        ...         self.auth_enabled = False
        ...
        ...     @validate(
        ...         lambda self: self.auth_enabled,
        ...         'Authentication must be enabled for this operation',
        ...     )
        ...     def secure_operation(self, data: str):
        ...         return f'Processing secure data: {data}'
        >>>
        >>> # Error case example
        >>> agent = SecureAgent()
        >>> try:
        ...     agent.secure_operation('secret')
        ... except UnsupportedOperationError as e:
        ...     print(e.message)
        Authentication must be enabled for this operation

    Note:
        This decorator works with both sync and async methods automatically.
    """

    def decorator(function: Callable) -> Callable:
        if inspect.isasyncgenfunction(function):

            @functools.wraps(function)
            async def async_gen_wrapper(self: Any, *args, **kwargs) -> Any:
                if not expression(self):
                    final_message = error_message or str(expression)
                    logging.getLogger(__name__).error(
                        'Validation failure: %s', final_message
                    )
                    raise error_type(final_message)
                inner = function(self, *args, **kwargs)
                try:
                    async for item in inner:
                        yield item
                finally:
                    await inner.aclose()

            return async_gen_wrapper

        if inspect.iscoroutinefunction(function):

            @functools.wraps(function)
            async def async_wrapper(self: Any, *args, **kwargs) -> Any:
                if not expression(self):
                    final_message = error_message or str(expression)
                    logging.getLogger(__name__).error(
                        'Validation failure: %s', final_message
                    )
                    raise error_type(final_message)
                return await function(self, *args, **kwargs)

            return async_wrapper

        @functools.wraps(function)
        def sync_wrapper(self: Any, *args, **kwargs) -> Any:
            if not expression(self):
                final_message = error_message or str(expression)
                logging.getLogger(__name__).error(
                    'Validation failure: %s', final_message
                )
                raise error_type(final_message)
            return function(self, *args, **kwargs)

        return sync_wrapper

    return decorator
