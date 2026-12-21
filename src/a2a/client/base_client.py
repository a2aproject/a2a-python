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
from a2a.client.interceptors import (
    AfterArgs,
    BeforeArgs,
    ClientCallInterceptor,
)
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
from a2a.utils.constants import (
    INTERRUPTED_TASK_STATES,
    PROTOCOL_VERSION_CURRENT,
)


_LIVE = 'send_live_message'


class BaseClient(Client):
    """Base implementation of the A2A client, containing transport-independent logic.

    Client plugin hooks run around every call: ``before_client_request`` before
    the interceptors, ``after_client_request`` after them, and
    ``wrap_client_call``
    """

    def __init__(  # noqa: PLR0913
        self,
        card: AgentCard,
        config: ClientConfig,
        transport: ClientTransport,
        interceptors: list[ClientCallInterceptor],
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
            interceptors: Interceptors applied to every call.
            interface: The card interface this client talks to.
            plugins: Plugin manager whose client hooks run for every call.
                Defaults to the global manager at construction time.
            protocol_version: The A2A version negotiated with `interface`
        """
        super().__init__(interceptors)
        self._card = card
        self._config = config
        self._transport = transport
        self._interceptors = interceptors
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
        configured_request = SendMessageRequest()
        configured_request.CopyFrom(request)
        self._apply_client_config(configured_request)
        # Check protocol version before `user_artifacts` so a 1.0 interface
        # fails with the version error instead of the capability error.
        self._feature_guard.check('send_message', configured_request)
        self._check_user_artifacts(configured_request)
        if not self._config.streaming or not self._card.capabilities.streaming:
            response = await self._execute_with_interceptors(
                input_data=configured_request,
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
            self._execute_stream_with_interceptors(
                input_data=configured_request,
                method='send_message_streaming',
                context=context,
                transport_call=lambda req, ctx: (
                    self._transport.send_message_streaming(req, context=ctx)
                ),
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

    async def _process_stream(
        self,
        stream: AsyncIterator[StreamResponse],
        before_args: BeforeArgs,
    ) -> AsyncGenerator[StreamResponse, None]:
        async for stream_response in stream:
            if stream_response.WhichOneof('payload') is None:
                # Spec §3.2.3: ignore unrecognized StreamResponse payloads.
                continue
            after_args = AfterArgs(
                result=stream_response,
                method=before_args.method,
                agent_card=self._card,
                context=before_args.context,
            )
            await self._intercept_after(after_args)
            yield after_args.result
            if after_args.result.HasField('message'):
                return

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
        return await self._execute_with_interceptors(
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
        return await self._execute_with_interceptors(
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
        return await self._execute_with_interceptors(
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
        return await self._execute_with_interceptors(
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
        return await self._execute_with_interceptors(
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
        return await self._execute_with_interceptors(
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
        return await self._execute_with_interceptors(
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
            self._execute_stream_with_interceptors(
                input_data=request,
                method='subscribe',
                context=context,
                transport_call=lambda req, ctx: self._transport.subscribe(
                    req, context=ctx
                ),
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
        `SendLiveMessage` (gRPC, JSON-RPC or REST).
        `ClientCallInterceptor.before` and `before_client_request` run once
        when the stream opens; `ClientCallInterceptor.after` and
        `after_client_request` run on each response.

        On JSON-RPC and REST the opening request always opens an SSE stream
        (whether creating a task, continuing an existing task, or subscribing
        to one). Each later `LiveSession.send()` sends a `SendMessage` call
        with `returnImmediately: true` using the opening call's context, and
        raises if that call fails; over gRPC a declined message arrives as a
        `StreamResponse` whose `error` is set.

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
                support live streaming, or an interceptor returns early.
            A2AClientError: If the negotiated agent interface uses a protocol
                version older than 1.1, or `artifact_updates` is set without
                `capabilities.user_artifacts` on the agent card.
        """
        if not self._config.streaming or not self._card.capabilities.streaming:
            raise NotImplementedError(
                'client and/or server do not support streaming.'
            )
        self._feature_guard.check(_LIVE, request)
        first = StreamRequest()
        if isinstance(request, SubscribeToTaskRequest):
            first.subscribe.CopyFrom(request)
        else:
            self._check_user_artifacts(request)
            first.request.CopyFrom(request)
            self._apply_client_config(first.request, apply_polling=False)
        stream = await self._open_live(first, context)
        return LiveSession(
            stream,
            to_request=self._live_request,
        )

    def _check_user_artifacts(self, request: SendMessageRequest) -> None:
        """Raises `A2AClientError` if `artifact_updates` lacks card support."""
        if (
            request.artifact_updates
            and not self._card.capabilities.user_artifacts
        ):
            raise A2AClientError(
                'artifactUpdates requires the agent card to set '
                'capabilities.userArtifacts.'
            )

    def _live_request(self, request: SendMessageRequest) -> StreamRequest:
        """Wraps a later `SendMessageRequest` as a `StreamRequest`.

        Only `accepted_output_modes` defaults apply here.
        `push_notification_config` applies only to the opening request, and
        `polling` does not apply to live streams.
        """
        self._feature_guard.check(_LIVE, request)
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
    ) -> LiveStream:
        plugins = self._plugins
        request = self._client_request(first, _LIVE, context)
        if plugins.has_client_hooks:
            await plugins.before_client_request(request)
        before_args = BeforeArgs(
            input=request.payload,
            method=_LIVE,
            agent_card=self._card,
            context=request.context,
        )
        try:
            stream = await plugins.wrap_client_call(
                request, lambda: self._connect_live(before_args)
            )
        except (Exception, asyncio.CancelledError) as e:
            if plugins.has_client_hooks:
                await plugins.after_client_request(
                    ClientResponse(_LIVE, None, request.context, error=e)
                )
            raise

        async def intercept_after(response: StreamResponse) -> StreamResponse:
            after_args = AfterArgs(
                result=response,
                method=_LIVE,
                agent_card=self._card,
                context=before_args.context,
            )
            await self._intercept_after(after_args)
            return after_args.result

        return _InterceptedLiveStream(
            stream,
            plugins=plugins,
            intercept_after=intercept_after,
            request=request,
        )

    async def _connect_live(self, before_args: BeforeArgs) -> LiveStream:
        if await self._intercept_before(before_args) is not None:
            raise NotImplementedError(
                'An interceptor cannot answer a live stream itself'
            )
        return await self._transport.send_live_message(
            before_args.input, context=before_args.context
        )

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
        card = await self._execute_with_interceptors(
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

    async def _execute_with_interceptors(
        self,
        input_data: Any,
        method: str,
        context: ClientCallContext | None,
        transport_call: Callable[
            [Any, ClientCallContext | None], Awaitable[Any]
        ],
    ) -> Any:
        """Runs a unary call through plugins, interceptors and the transport.

        ``method`` is reported to both plugins and interceptors.
        """
        self._feature_guard.check(method, input_data)
        plugins = self._plugins
        if not plugins.has_client_hooks:
            return await self._call_through_interceptors(
                input_data, method, context, transport_call
            )

        request = self._client_request(input_data, method, context)
        await plugins.before_client_request(request)
        result: Any = None
        error: BaseException | None = None
        try:
            result = await plugins.wrap_client_call(
                request,
                lambda: self._call_through_interceptors(
                    request.payload, method, request.context, transport_call
                ),
            )
        except (Exception, asyncio.CancelledError) as e:
            error = e
            raise
        finally:
            await plugins.after_client_request(
                ClientResponse(
                    request.method, result, request.context, error=error
                )
            )
        return result

    async def _call_through_interceptors(
        self,
        input_data: Any,
        method: str,
        context: ClientCallContext | None,
        transport_call: Callable[
            [Any, ClientCallContext | None], Awaitable[Any]
        ],
    ) -> Any:
        before_args = BeforeArgs(
            input=input_data,
            method=method,
            agent_card=self._card,
            context=context,
        )
        before_result = await self._intercept_before(before_args)

        if before_result is not None:
            early_after_args = AfterArgs(
                result=before_result['early_return'],
                method=method,
                agent_card=self._card,
                context=before_args.context,
            )
            await self._intercept_after(
                early_after_args,
                before_result['executed'],
            )
            return early_after_args.result

        result = await transport_call(before_args.input, before_args.context)

        after_args = AfterArgs(
            result=result,
            method=method,
            agent_card=self._card,
            context=before_args.context,
        )
        await self._intercept_after(after_args)

        return after_args.result

    async def _execute_stream_with_interceptors(
        self,
        input_data: Any,
        method: str,
        context: ClientCallContext | None,
        transport_call: Callable[
            [Any, ClientCallContext | None], AsyncIterator[StreamResponse]
        ],
    ) -> AsyncGenerator[StreamResponse, None]:
        """Runs a streaming call through plugins, interceptors and the transport.

        ``method`` is reported to both plugins and interceptors.
        """
        self._feature_guard.check(method, input_data)
        plugins = self._plugins
        if not plugins.has_client_hooks:
            async with aclosing(
                self._stream_through_interceptors(
                    input_data, method, context, transport_call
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
                self._stream_through_interceptors(
                    request.payload, method, request.context, transport_call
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

    async def _stream_through_interceptors(
        self,
        input_data: Any,
        method: str,
        context: ClientCallContext | None,
        transport_call: Callable[
            [Any, ClientCallContext | None], AsyncIterator[StreamResponse]
        ],
    ) -> AsyncGenerator[StreamResponse, None]:
        before_args = BeforeArgs(
            input=input_data,
            method=method,
            agent_card=self._card,
            context=context,
        )
        before_result = await self._intercept_before(before_args)

        if before_result is not None:
            after_args = AfterArgs(
                result=before_result['early_return'],
                method=method,
                agent_card=self._card,
                context=before_args.context,
            )
            await self._intercept_after(after_args, before_result['executed'])

            yield after_args.result
            return

        stream = transport_call(before_args.input, before_args.context)
        stop_on_interrupted = self._config.stop_on_interrupted
        try:
            async with aclosing(
                self._process_stream(stream, before_args)
            ) as events:
                async for client_event in events:
                    yield client_event
                    if stop_on_interrupted and _is_interrupted(client_event):
                        return
        finally:
            # Ends the call on the transport, not only this generator.
            close = getattr(stream, 'aclose', None)
            if close is not None:
                await close()

    async def _intercept_before(
        self,
        args: BeforeArgs,
    ) -> dict[str, Any] | None:
        if not self._interceptors:
            return None
        executed: list[ClientCallInterceptor] = []
        for interceptor in self._interceptors:
            await interceptor.before(args)
            executed.append(interceptor)
            if args.early_return:
                return {
                    'early_return': args.early_return,
                    'executed': executed,
                }
        return None

    async def _intercept_after(
        self,
        args: AfterArgs,
        interceptors: list[ClientCallInterceptor] | None = None,
    ) -> None:
        interceptors_to_use = (
            interceptors if interceptors is not None else self._interceptors
        )

        reversed_interceptors = list(reversed(interceptors_to_use))
        for interceptor in reversed_interceptors:
            await interceptor.after(args)
            if args.early_return:
                return


def _is_interrupted(response: StreamResponse) -> bool:
    """Whether `response` puts its task in an interrupted state."""
    if response.HasField('task'):
        state = response.task.status.state
    elif response.HasField('status_update'):
        state = response.status_update.status.state
    else:
        return False
    return state in INTERRUPTED_TASK_STATES


class _InterceptedLiveStream(LiveStream):
    """A `LiveStream` whose responses pass through client interceptors and plugins."""

    def __init__(
        self,
        stream: LiveStream,
        *,
        plugins: PluginManager,
        intercept_after: Callable[[StreamResponse], Awaitable[StreamResponse]],
        request: ClientRequest,
    ) -> None:
        self._stream = stream
        self._plugins = plugins
        self._intercept_after = intercept_after
        self._request = request
        self._reading = False
        self._finished = False

    async def send(self, request: StreamRequest) -> None:
        await self._stream.send(request)

    async def done_sending(self) -> None:
        await self._stream.done_sending()

    async def responses(self) -> AsyncIterator[StreamResponse]:
        self._reading = True
        plugins = self._plugins
        responses = aiter(self._stream.responses())
        error: BaseException | None = None
        try:
            while True:
                response = await plugins.wrap_client_call(
                    self._request, lambda: anext(responses, STREAM_END)
                )
                if isinstance(response, StreamEnd):
                    break
                if response.WhichOneof('payload') is None:
                    # Spec §3.2.3: ignore unrecognized StreamResponse payloads.
                    continue
                result = await self._intercept_after(response)
                if plugins.has_client_hooks:
                    await plugins.after_client_request(
                        ClientResponse(
                            _LIVE,
                            result,
                            self._request.context,
                            is_stream_event=True,
                            is_final=False,
                        )
                    )
                yield result
        except (Exception, asyncio.CancelledError) as e:
            error = e
            raise
        finally:
            aclose = getattr(responses, 'aclose', None)
            if aclose is not None:
                await aclose()
            await self._finish(error)

    async def close(self) -> None:
        try:
            await self._stream.close()
        finally:
            if not self._reading:
                await self._finish()

    async def _finish(self, error: BaseException | None = None) -> None:
        if self._finished:
            return
        self._finished = True
        if self._plugins.has_client_hooks:
            await self._plugins.after_client_request(
                ClientResponse(_LIVE, None, self._request.context, error=error)
            )
