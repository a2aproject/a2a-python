import asyncio

from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from contextlib import aclosing
from typing import Any

from a2a.client._feature_guard import ClientFeatureGuard
from a2a.client.client import (
    Client,
    ClientCallContext,
    ClientConfig,
)
from a2a.client.errors import A2AClientError
from a2a.client.live_session import LiveSession
from a2a.client.transports.base import ClientTransport, LiveStream
from a2a.plugins._sentinels import STREAM_END, StreamEnd
from a2a.plugins.manager import PluginManager, get_global
from a2a.plugins.types import ClientRequest, ClientResponse
from a2a.types.a2a_pb2 import (
    AgentCard,
    AgentInterface,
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
    StreamRequest,
    StreamResponse,
    SubscribeToTaskRequest,
    Task,
    TaskPushNotificationConfig,
)
from a2a.utils.constants import PROTOCOL_VERSION_CURRENT


_LIVE = 'send_live_message'


class BaseClient(Client):
    """Base implementation of the A2A client, containing transport-independent logic.

    Client plugin hooks run around every call: ``before_client_request`` before
    the transport call, ``wrap_client_call`` around each call or stream step,
    and ``after_client_request`` after the result or on error.
    """

    def __init__(
        self,
        card: AgentCard,
        config: ClientConfig,
        transport: ClientTransport,
        *,
        interface: AgentInterface | None = None,
        plugins: PluginManager | None = None,
        protocol_version: str = PROTOCOL_VERSION_CURRENT,
    ):
        """Initializes the client.

        Args:
            card: The card of the agent to call.
            config: The client configuration.
            transport: The transport used for calls.
            interface: The card interface this client talks to.
            plugins: Plugin manager whose client hooks run for every call.
                Defaults to the global manager at construction time.
            protocol_version: The A2A version negotiated with `interface`
        """
        self._card = card
        self._config = config
        self._transport = transport
        self._interface = interface
        self._plugins = plugins if plugins is not None else get_global()
        self._feature_guard = ClientFeatureGuard(protocol_version)

    async def send_message(
        self,
        request: SendMessageRequest,
        *,
        context: ClientCallContext | None = None,
    ) -> AsyncIterator[StreamResponse]:
        """Sends a message to the agent.

        This method handles both streaming and non-streaming (polling) interactions
        based on the client configuration and agent capabilities. It will yield
        events as they are received from the agent.

        Args:
            request: The message to send to the agent.
            context: Optional client call context.

        Yields:
            An async iterator of `StreamResponse`
        """
        self._apply_client_config(request)
        self._check_user_artifacts(request)
        if not self._config.streaming or not self._card.capabilities.streaming:
            response = await self._execute(
                input_data=request,
                method='send_message',
                context=context,
                transport_call=lambda req, ctx: self._transport.send_message(
                    req, context=ctx
                ),
            )

            # In non-streaming case we convert to a StreamResponse so that the
            # client always sees the same iterator.
            stream_response = StreamResponse()
            if response.HasField('task'):
                stream_response.task.CopyFrom(response.task)
            elif response.HasField('message'):
                stream_response.message.CopyFrom(response.message)
            else:
                raise ValueError('Response has neither task nor message')

            yield stream_response
            return

        # aclosing() closes the inner stream (and the transport stream) as
        # soon as the caller stops iterating.
        async with aclosing(
            self._execute_stream(
                input_data=request,
                method='send_message_streaming',
                context=context,
                transport_call=lambda req, ctx: (
                    self._transport.send_message_streaming(req, context=ctx)
                ),
                stop_on_message=True,
            )
        ) as events:
            async for event in events:
                yield event

    def _apply_client_config(
        self, request: SendMessageRequest, *, apply_polling: bool = True
    ) -> None:
        if apply_polling:
            request.configuration.return_immediately |= self._config.polling
        if (
            not request.configuration.HasField('task_push_notification_config')
            and self._config.push_notification_config
        ):
            request.configuration.task_push_notification_config.CopyFrom(
                self._config.push_notification_config
            )
        if (
            not request.configuration.accepted_output_modes
            and self._config.accepted_output_modes
        ):
            request.configuration.accepted_output_modes.extend(
                self._config.accepted_output_modes
            )

    async def get_task(
        self,
        request: GetTaskRequest,
        *,
        context: ClientCallContext | None = None,
    ) -> Task:
        """Retrieves the current state and history of a specific task.

        Args:
            request: The `GetTaskRequest` object specifying the task ID.
            context: Optional client call context.

        Returns:
            A `Task` object representing the current state of the task.
        """
        return await self._execute(
            input_data=request,
            method='get_task',
            context=context,
            transport_call=lambda req, ctx: self._transport.get_task(
                req, context=ctx
            ),
        )

    async def list_tasks(
        self,
        request: ListTasksRequest,
        *,
        context: ClientCallContext | None = None,
    ) -> ListTasksResponse:
        """Retrieves tasks for an agent."""
        return await self._execute(
            input_data=request,
            method='list_tasks',
            context=context,
            transport_call=lambda req, ctx: self._transport.list_tasks(
                req, context=ctx
            ),
        )

    async def cancel_task(
        self,
        request: CancelTaskRequest,
        *,
        context: ClientCallContext | None = None,
    ) -> Task:
        """Requests the agent to cancel a specific task.

        Args:
            request: The `CancelTaskRequest` object specifying the task ID.
            context: Optional client call context.

        Returns:
            A `Task` object containing the updated task status.
        """
        return await self._execute(
            input_data=request,
            method='cancel_task',
            context=context,
            transport_call=lambda req, ctx: self._transport.cancel_task(
                req, context=ctx
            ),
        )

    async def create_task_push_notification_config(
        self,
        request: TaskPushNotificationConfig,
        *,
        context: ClientCallContext | None = None,
    ) -> TaskPushNotificationConfig:
        """Sets or updates the push notification configuration for a specific task.

        Args:
            request: The `TaskPushNotificationConfig` object with the new configuration.
            context: Optional client call context.

        Returns:
            The created or updated `TaskPushNotificationConfig` object.
        """
        return await self._execute(
            input_data=request,
            method='create_task_push_notification_config',
            context=context,
            transport_call=lambda req, ctx: (
                self._transport.create_task_push_notification_config(
                    req, context=ctx
                )
            ),
        )

    async def get_task_push_notification_config(
        self,
        request: GetTaskPushNotificationConfigRequest,
        *,
        context: ClientCallContext | None = None,
    ) -> TaskPushNotificationConfig:
        """Retrieves the push notification configuration for a specific task.

        Args:
            request: The `GetTaskPushNotificationConfigParams` object specifying the task.
            context: Optional client call context.

        Returns:
            A `TaskPushNotificationConfig` object containing the configuration.
        """
        return await self._execute(
            input_data=request,
            method='get_task_push_notification_config',
            context=context,
            transport_call=lambda req, ctx: (
                self._transport.get_task_push_notification_config(
                    req, context=ctx
                )
            ),
        )

    async def list_task_push_notification_configs(
        self,
        request: ListTaskPushNotificationConfigsRequest,
        *,
        context: ClientCallContext | None = None,
    ) -> ListTaskPushNotificationConfigsResponse:
        """Lists push notification configurations for a specific task.

        Args:
            request: The `ListTaskPushNotificationConfigsRequest` object specifying the request.
            context: Optional client call context.

        Returns:
            A `ListTaskPushNotificationConfigsResponse` object.
        """
        return await self._execute(
            input_data=request,
            method='list_task_push_notification_configs',
            context=context,
            transport_call=lambda req, ctx: (
                self._transport.list_task_push_notification_configs(
                    req, context=ctx
                )
            ),
        )

    async def delete_task_push_notification_config(
        self,
        request: DeleteTaskPushNotificationConfigRequest,
        *,
        context: ClientCallContext | None = None,
    ) -> None:
        """Deletes the push notification configuration for a specific task.

        Args:
            request: The `DeleteTaskPushNotificationConfigRequest` object specifying the request.
            context: Optional client call context.
        """
        return await self._execute(
            input_data=request,
            method='delete_task_push_notification_config',
            context=context,
            transport_call=lambda req, ctx: (
                self._transport.delete_task_push_notification_config(
                    req, context=ctx
                )
            ),
        )

    async def subscribe(
        self,
        request: SubscribeToTaskRequest,
        *,
        context: ClientCallContext | None = None,
    ) -> AsyncIterator[StreamResponse]:
        """Resubscribes to a task's event stream.

        This is only available if both the client and server support streaming.

        Args:
            request: Parameters to identify the task to resubscribe to.
            context: Optional client call context.

        Yields:
            An async iterator of `StreamResponse` objects.

        Raises:
            NotImplementedError: If streaming is not supported by the client or server.
        """
        if not self._config.streaming or not self._card.capabilities.streaming:
            raise NotImplementedError(
                'client and/or server do not support resubscription.'
            )

        async with aclosing(
            self._execute_stream(
                input_data=request,
                method='subscribe',
                context=context,
                transport_call=lambda req, ctx: self._transport.subscribe(
                    req, context=ctx
                ),
                stop_on_message=True,
            )
        ) as events:
            async for event in events:
                yield event

    async def send_live_message(
        self,
        request: SendMessageRequest | SubscribeToTaskRequest,
        *,
        context: ClientCallContext | None = None,
    ) -> LiveSession:
        """Opens a `SendLiveMessage` stream, bound to one task.

        Needs streaming on both sides and a transport that supports
        `SendLiveMessage` (gRPC). Client plugin hooks run around the stream:
        ``before_client_request`` when the stream opens, ``wrap_client_call``
        around opening and each response step, and ``after_client_request``
        for each response and when the stream ends.

        Args:
            request: The first request: a message that starts or continues
                a task, or a subscription to an existing task.
            context: Optional client call context, used for the whole stream.

        Returns:
            An open `LiveSession`. Server-side rejections during stream open
            (such as `TaskNotFoundError` or `UnsupportedOperationError`)
            surface when iterating the returned session.

        Raises:
            NotImplementedError: If the client, agent, or transport does not
                support live streaming.
        """
        if not self._config.streaming or not self._card.capabilities.streaming:
            raise NotImplementedError(
                'client and/or server do not support streaming.'
            )
        first = StreamRequest()
        if isinstance(request, SubscribeToTaskRequest):
            first.subscribe.CopyFrom(request)
        else:
            self._check_user_artifacts(request)
            first.request.CopyFrom(request)
            self._apply_client_config(first.request, apply_polling=False)
        stream, responses = await self._open_live(first, context)
        return LiveSession(
            stream,
            responses=responses,
            to_request=self._live_request,
        )

    def _check_user_artifacts(self, request: SendMessageRequest) -> None:
        """Checks if card accepts user artifacts updates."""
        if (
            request.artifact_updates
            and not self._card.capabilities.user_artifacts
        ):
            raise A2AClientError(
                'artifactUpdates requires the agent card to set '
                'capabilities.userArtifacts.'
            )

    def _live_request(self, request: SendMessageRequest) -> StreamRequest:
        """A later request on a live stream.

        Only `accepted_output_modes` defaults apply to follow-up live inputs;
        `polling` and `push_notification_config` belong to the opening request.
        """
        self._check_user_artifacts(request)
        live = StreamRequest()
        live.request.CopyFrom(request)
        if (
            not live.request.configuration.accepted_output_modes
            and self._config.accepted_output_modes
        ):
            live.request.configuration.accepted_output_modes.extend(
                self._config.accepted_output_modes
            )
        return live

    async def _open_live(
        self, first: StreamRequest, context: ClientCallContext | None
    ) -> tuple[LiveStream, 'LiveResponses']:
        plugins = self._plugins
        request = self._client_request(first, _LIVE, context)
        if not plugins.has_client_hooks:
            stream = await self._transport.send_live_message(
                first, context=context
            )
            return stream, LiveResponses(self, stream, request)
        await plugins.before_client_request(request)
        try:
            stream = await plugins.wrap_client_call(
                request,
                lambda: self._transport.send_live_message(
                    request.payload, context=request.context
                ),
            )
        except (Exception, asyncio.CancelledError) as e:
            await plugins.after_client_request(
                ClientResponse(_LIVE, None, request.context, error=e)
            )
            raise
        return stream, LiveResponses(self, stream, request)

    async def get_extended_agent_card(
        self,
        request: GetExtendedAgentCardRequest,
        *,
        context: ClientCallContext | None = None,
        signature_verifier: Callable[[AgentCard], None] | None = None,
    ) -> AgentCard:
        """Retrieves the agent's card.

        This will fetch the authenticated card if necessary and update the
        client's internal state with the new card.

        Args:
            request: The `GetExtendedAgentCardRequest` object specifying the request.
            context: Optional client call context.
            signature_verifier: A callable used to verify the agent card's signatures.

        Returns:
            The `AgentCard` for the agent.
        """
        card = await self._execute(
            input_data=request,
            method='get_extended_agent_card',
            context=context,
            transport_call=lambda req, ctx: (
                self._transport.get_extended_agent_card(req, context=ctx)
            ),
        )
        if signature_verifier:
            signature_verifier(card)

        self._card = card
        return card

    async def close(self) -> None:
        """Closes the underlying transport."""
        await self._transport.close()

    def _client_request(
        self,
        input_data: Any,
        method: str,
        context: ClientCallContext | None,
    ) -> ClientRequest:
        return ClientRequest(
            method=method,
            payload=input_data,
            agent_card=self._card,
            context=context if context is not None else ClientCallContext(),
            interface=self._interface,
        )

    async def _execute(
        self,
        input_data: Any,
        method: str,
        context: ClientCallContext | None,
        transport_call: Callable[
            [Any, ClientCallContext | None], Awaitable[Any]
        ],
    ) -> Any:
        """Runs a unary call through plugins and the transport."""
        self._feature_guard.check(method, input_data)
        plugins = self._plugins
        if not plugins.has_client_hooks:
            return await transport_call(input_data, context)

        request = self._client_request(input_data, method, context)
        await plugins.before_client_request(request)
        try:
            result = await plugins.wrap_client_call(
                request,
                lambda: transport_call(request.payload, request.context),
            )
        except (Exception, asyncio.CancelledError) as e:
            await plugins.after_client_request(
                ClientResponse(request.method, None, request.context, error=e)
            )
            raise
        await plugins.after_client_request(
            ClientResponse(request.method, result, request.context)
        )
        return result

    async def _stream(
        self,
        transport_call: Callable[
            [Any, ClientCallContext | None], AsyncIterator[StreamResponse]
        ],
        payload: Any,
        context: ClientCallContext | None,
        *,
        stop_on_message: bool,
    ) -> AsyncGenerator[StreamResponse, None]:
        """Lazily opens the transport stream and closes it on exit."""
        stream = transport_call(payload, context)
        try:
            async for event in stream:
                yield event
                if stop_on_message and event.HasField('message'):
                    return
        finally:
            aclose = getattr(stream, 'aclose', None)
            if aclose is not None:
                await aclose()

    async def _execute_stream(
        self,
        input_data: Any,
        method: str,
        context: ClientCallContext | None,
        transport_call: Callable[
            [Any, ClientCallContext | None], AsyncIterator[StreamResponse]
        ],
        *,
        stop_on_message: bool,
    ) -> AsyncGenerator[StreamResponse, None]:
        """Runs a streaming call through plugins and the transport."""
        self._feature_guard.check(method, input_data)
        plugins = self._plugins
        if not plugins.has_client_hooks:
            async with aclosing(
                self._stream(
                    transport_call,
                    input_data,
                    context,
                    stop_on_message=stop_on_message,
                )
            ) as events:
                async for event in events:
                    yield event
            return

        request = self._client_request(input_data, method, context)
        await plugins.before_client_request(request)
        error: BaseException | None = None
        try:
            async with aclosing(
                self._stream(
                    transport_call,
                    request.payload,
                    request.context,
                    stop_on_message=stop_on_message,
                )
            ) as events:
                while True:
                    event = await plugins.wrap_client_call(
                        request, lambda: anext(events, STREAM_END)
                    )
                    if isinstance(event, StreamEnd):
                        break
                    await plugins.after_client_request(
                        ClientResponse(
                            request.method,
                            event,
                            request.context,
                            is_stream_event=True,
                            is_final=False,
                        )
                    )
                    yield event
        except (Exception, asyncio.CancelledError) as e:
            error = e
            raise
        finally:
            # Also runs when the caller stops iterating early.
            await plugins.after_client_request(
                ClientResponse(
                    request.method, None, request.context, error=error
                )
            )


class LiveResponses:
    """The responses of a live stream, passed through client plugins.

    `finish` runs the plugins' end-of-stream hook exactly once, also for a
    stream closed before anything was read.
    """

    def __init__(
        self,
        client: BaseClient,
        stream: LiveStream,
        request: ClientRequest,
    ) -> None:
        self._client = client
        self._stream = stream
        self._request = request
        self._reading = False
        self._finished = False

    async def __aiter__(self) -> AsyncIterator[StreamResponse]:
        """Yields the responses until the stream ends."""
        self._reading = True
        plugins = self._client._plugins  # noqa: SLF001
        responses = aiter(self._stream.responses())
        error: BaseException | None = None
        try:
            if not plugins.has_client_hooks:
                async for response in responses:
                    if response.WhichOneof('payload') is None:
                        # Spec §3.2.3: ignore unrecognized StreamResponse payloads.
                        continue
                    yield response
                return
            while True:
                response = await plugins.wrap_client_call(
                    self._request, lambda: anext(responses, STREAM_END)
                )
                if isinstance(response, StreamEnd):
                    break
                if response.WhichOneof('payload') is None:
                    # Spec §3.2.3: ignore unrecognized StreamResponse payloads.
                    continue
                await plugins.after_client_request(
                    ClientResponse(
                        _LIVE,
                        response,
                        self._request.context,
                        is_stream_event=True,
                        is_final=False,
                    )
                )
                yield response
        except (Exception, asyncio.CancelledError) as e:
            error = e
            raise
        finally:
            aclose = getattr(responses, 'aclose', None)
            if aclose is not None:
                await aclose()
            await self.finish(error)

    async def finish_unread(self) -> None:
        """Ends a stream nobody read; a reader ends it itself."""
        if not self._reading:
            await self.finish()

    async def finish(self, error: BaseException | None = None) -> None:
        """Runs the end-of-stream plugin hook, once."""
        if self._finished:
            return
        self._finished = True
        plugins = self._client._plugins  # noqa: SLF001
        if plugins.has_client_hooks:
            await plugins.after_client_request(
                ClientResponse(_LIVE, None, self._request.context, error=error)
            )
