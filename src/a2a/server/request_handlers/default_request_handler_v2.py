from __future__ import annotations

import asyncio
import logging
import warnings

from contextlib import aclosing, asynccontextmanager
from typing import TYPE_CHECKING, Any, cast

from a2a.plugins.manager import get_global
from a2a.plugins.types import TaskEventInfo
from a2a.server.agent_execution import (
    AgentExecutor,
    RequestContext,
    RequestContextBuilder,
    SimpleRequestContextBuilder,
)
from a2a.server.agent_execution.active_task import send_push_notification
from a2a.server.agent_execution.active_task_registry import ActiveTaskRegistry
from a2a.server.agent_execution.plugin_agent_executor import (
    PluginAgentExecutor,
)
from a2a.server.cluster.event_stream import (
    VersionedEvent,
    _stream_accepts_context,
)
from a2a.server.cluster.task_store import (
    LegacyTaskStoreAdapter,
    StoredTask,
    VersionedTaskStore,
)
from a2a.server.request_handlers._plugin_hooks import server_plugin_hooks
from a2a.server.request_handlers.request_handler import (
    RequestHandler,
    validate,
    validate_request_params,
)
from a2a.server.tasks.push_notification_config_store import (
    normalize_push_notification_config,
)
from a2a.server.tasks.task_change_notifier import TaskChangeNotifier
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
    SubscribeToTaskRequest,
    Task,
    TaskMessageUpdateEvent,
    TaskPushNotificationConfig,
    TaskState,
    TaskStatusUpdateEvent,
)
from a2a.utils.constants import (
    INTERRUPTED_TASK_STATES,
    TERMINAL_TASK_STATES,
)
from a2a.utils.errors import (
    ExtendedAgentCardNotConfiguredError,
    InternalError,
    InvalidAgentResponseError,
    InvalidParamsError,
    PushNotificationNotSupportedError,
    TaskNotCancelableError,
    TaskNotFoundError,
    UnsupportedOperationError,
)
from a2a.utils.extension_validator import validate_required_extensions
from a2a.utils.input_mode_validator import validate_input_modes
from a2a.utils.proto_utils import warn_on_missing_required_fields
from a2a.utils.task import (
    apply_history_length,
    validate_history_length,
    validate_page_size,
)
from a2a.utils.telemetry import SpanKind, trace_class


if TYPE_CHECKING:
    from collections.abc import (
        AsyncGenerator,
        AsyncIterator,
        Awaitable,
        Callable,
    )

    from a2a.plugins.manager import PluginManager
    from a2a.server.agent_execution.active_task import ActiveTask
    from a2a.server.cluster.event_stream import TaskEventStream
    from a2a.server.cluster.version import TaskVersion
    from a2a.server.context import ServerCallContext
    from a2a.server.events import Event
    from a2a.server.tasks import (
        PushNotificationConfigStore,
        PushNotificationSender,
        TaskStore,
    )


logger = logging.getLogger(__name__)

DEFAULT_LONG_POLL_TIMEOUT_S = 30.0
# A held GetTask answers this long before the caller's gRPC deadline, so the
# caller gets the task instead of DEADLINE_EXCEEDED.
_DEADLINE_MARGIN_S = 0.5


def _long_poll_done(task: Task, generation: int) -> bool:
    # Terminal tasks never advance, so they are never held.
    return (
        task.generation > generation
        or task.status.state in TERMINAL_TASK_STATES
    )


@trace_class(kind=SpanKind.SERVER)
class DefaultRequestHandlerV2(RequestHandler):
    """Default request handler for all incoming requests.

    The ``queue_manager`` parameter is accepted for signature compatibility
    with `DefaultRequestHandler` but is not used: v2 delegates event streaming
    to an in-memory `ActiveTaskRegistry`. Passing a non-``None`` value emits a
    `DeprecationWarning` and logs a warning.

    ``interrupted_task_timeout`` releases the `ActiveTask` of a task idle in
    ``input-required`` or ``auth-required`` after that many seconds; a
    follow-up recreates it from the store. ``None`` (default) never releases;
    any other value must be greater than 0.

    ``plugins`` selects the plugin manager whose hooks run for this handler.
    It defaults to the global manager (`a2a.plugins.get_global()`) at
    construction time.

    ``long_poll_timeout`` caps how many seconds a `GetTask` with
    ``current_generation`` waits for the task to change before it returns
    the current state; it must be greater than 0. HTTP clients have their
    own read timeout, which a long-polling caller has to raise above it.
    """

    _background_tasks: set[asyncio.Task]

    def __init__(  # noqa: PLR0913
        self,
        agent_executor: AgentExecutor,
        task_store: TaskStore | VersionedTaskStore,
        agent_card: AgentCard,
        queue_manager: Any
        | None = None,  # Accepted for signature compat; ignored in v2 (warns)
        push_config_store: PushNotificationConfigStore | None = None,
        push_sender: PushNotificationSender | None = None,
        request_context_builder: RequestContextBuilder | None = None,
        extended_agent_card: AgentCard | None = None,
        extended_card_modifier: Callable[
            [AgentCard, ServerCallContext], Awaitable[AgentCard]
        ]
        | None = None,
        push_url_validator: Callable[[str], Awaitable[bool]] | None = None,
        validate_input_modes: bool = False,
        event_stream: TaskEventStream | None = None,
        interrupted_task_timeout: float | None = None,
        plugins: PluginManager | None = None,
        validate_required_extensions: bool = False,
        long_poll_timeout: float = DEFAULT_LONG_POLL_TIMEOUT_S,
    ) -> None:
        if (
            interrupted_task_timeout is not None
            and interrupted_task_timeout <= 0
        ):
            raise ValueError('interrupted_task_timeout must be greater than 0.')
        if long_poll_timeout <= 0:
            raise ValueError('long_poll_timeout must be greater than 0.')
        self._long_poll_timeout = long_poll_timeout
        self._change_notifier = TaskChangeNotifier()
        if queue_manager is not None:
            message = (
                'A queue_manager was passed to DefaultRequestHandlerV2, but it '
                'is not used: v2 delegates event streaming to an in-memory '
                'ActiveTaskRegistry, so custom or distributed QueueManager '
                'implementations are ignored. For multi-replica event '
                'streaming, either use LegacyRequestHandler or route '
                'subscription requests to the replica holding the task.'
            )
            warnings.warn(message, DeprecationWarning, stacklevel=2)
            logger.warning(message)
        self._plugins: PluginManager = (
            plugins if plugins is not None else get_global()
        )
        self.agent_executor = agent_executor
        self.task_store: TaskStore | VersionedTaskStore = task_store
        self._versioned_store: VersionedTaskStore = (
            task_store
            if isinstance(task_store, VersionedTaskStore)
            else LegacyTaskStoreAdapter(task_store)
        )
        self._agent_card = agent_card
        self._push_config_store = push_config_store
        self._push_sender = push_sender
        self._push_url_validator = push_url_validator
        self._validate_input_modes = validate_input_modes
        self._validate_required_extensions = validate_required_extensions
        self.extended_agent_card = extended_agent_card
        self.extended_card_modifier = extended_card_modifier
        self._event_stream = event_stream
        if isinstance(task_store, VersionedTaskStore) and event_stream is None:
            message = (
                'A VersionedTaskStore was configured without an event_stream, '
                'so cross-replica streaming is disabled'
            )
            warnings.warn(message, stacklevel=2)
            logger.warning(message)
        warn_on_missing_required_fields(
            agent_card, 'agent_card passed to DefaultRequestHandlerV2:'
        )
        if extended_agent_card is not None:
            warn_on_missing_required_fields(
                extended_agent_card,
                'extended_agent_card passed to DefaultRequestHandlerV2:',
            )
        self._request_context_builder = (
            request_context_builder
            or SimpleRequestContextBuilder(
                should_populate_referred_tasks=False,
                task_store=None,
            )
        )
        self._active_task_registry = ActiveTaskRegistry(
            agent_executor=(
                PluginAgentExecutor(agent_executor, self._plugins)
                if self._plugins.has_execution_hooks
                else agent_executor
            ),
            task_store=self._versioned_store,
            push_sender=self._push_sender,
            event_stream=self._event_stream,
            interrupted_task_timeout=interrupted_task_timeout,
            plugins=self._plugins,
            change_notifier=self._change_notifier,
        )
        self._background_tasks = set()

    @property
    def plugins(self) -> PluginManager:
        """The plugin manager whose hooks run for this handler."""
        return self._plugins

    @property
    def agent_card(self) -> AgentCard:
        """The agent card served by this handler."""
        return self._agent_card

    async def _reject_unsafe_push_url(self, url: str) -> None:
        """Apply the configured push-URL policy, if any."""
        if self._push_url_validator is None:
            return
        if not await self._push_url_validator(url):
            raise InvalidParamsError(message='Invalid push notification URL')

    async def aclose(self) -> None:
        """Shuts down the handler, draining all active tasks.

        Drains the ``ActiveTaskRegistry`` so a server shutdown leaves no
        pending ``asyncio.Task``. Intended to be wired into an ASGI
        ``lifespan`` / ``on_shutdown`` hook. Safe to call multiple times.
        """
        await self._active_task_registry.aclose()

    @server_plugin_hooks('get_task')
    @validate_request_params
    async def on_get_task(  # noqa: D102
        self,
        params: GetTaskRequest,
        context: ServerCallContext,
    ) -> Task | None:
        validate_history_length(params)

        if not params.HasField('current_generation'):
            stored = await self._versioned_store.get(params.id, context)
            if stored is None:
                raise TaskNotFoundError
            return apply_history_length(stored.task, params)

        # Long-polling: return once the task moves past current_generation,
        # or with the current state when the wait times out.
        task = await self._wait_for_generation(
            params.id, params.current_generation, context
        )
        return apply_history_length(task, params)

    async def _wait_for_generation(
        self, task_id: str, generation: int, context: ServerCallContext
    ) -> Task:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._hold_timeout(context)
        task = await self._read_task(task_id, context)
        if not self._versioned_store.tracks_generations or _long_poll_done(
            task, generation
        ):
            return task
        with self._change_notifier.watch(task_id) as changed:
            async with self._remote_change_watch(
                task_id, generation, context
            ) as remote_changed:
                signals = [changed]
                if remote_changed is not None:
                    signals.append(remote_changed)
                while True:
                    # Re-armed before each read, so a write that lands
                    # between the read and the wait still wakes us.
                    for signal in signals:
                        signal.clear()
                    task = await self._read_task(task_id, context)
                    remaining = deadline - loop.time()
                    if _long_poll_done(task, generation) or remaining <= 0:
                        return task
                    waits = [
                        asyncio.ensure_future(signal.wait())
                        for signal in signals
                    ]
                    try:
                        await asyncio.wait(
                            waits,
                            timeout=remaining,
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                    finally:
                        for waiter in waits:
                            waiter.cancel()

    async def _read_task(
        self, task_id: str, context: ServerCallContext
    ) -> Task:
        stored = await self._versioned_store.get(task_id, context)
        if stored is None:
            raise TaskNotFoundError
        return stored.task

    def _hold_timeout(self, context: ServerCallContext) -> float:
        """Long-poll hold, ending before the caller's gRPC deadline."""
        grpc_context = context.state.get('grpc_context')
        remaining = (
            grpc_context.time_remaining() if grpc_context is not None else None
        )
        if remaining is None:
            return self._long_poll_timeout
        return max(
            0.0,
            min(self._long_poll_timeout, remaining - _DEADLINE_MARGIN_S),
        )

    @asynccontextmanager
    async def _remote_change_watch(
        self, task_id: str, generation: int, context: ServerCallContext
    ) -> AsyncIterator[asyncio.Event | None]:
        """Watches the event stream for writes made by other replicas."""
        stream = self._event_stream
        if stream is None or not stream.tracks_generations:
            yield None
            return
        changed = asyncio.Event()

        async def _watch() -> None:
            try:
                events = stream.subscribe_after_generation(
                    task_id, after_generation=generation, context=context
                )
                async with aclosing(events):
                    async for _ in events:
                        changed.set()
            except NotImplementedError:
                return
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning(
                    'Remote change watch failed for task %s',
                    task_id,
                    exc_info=True,
                )

        watcher = asyncio.create_task(_watch())
        try:
            yield changed
        finally:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)

    @server_plugin_hooks('list_tasks')
    @validate_request_params
    async def on_list_tasks(  # noqa: D102
        self,
        params: ListTasksRequest,
        context: ServerCallContext,
    ) -> ListTasksResponse:
        validate_history_length(params)
        if params.HasField('page_size'):
            validate_page_size(params.page_size)

        page = await self._versioned_store.list(params, context)
        for task in page.tasks:
            if not params.include_artifacts:
                task.ClearField('artifacts')

            updated_task = apply_history_length(task, params)
            if updated_task is not task:
                task.CopyFrom(updated_task)

        return page

    @server_plugin_hooks('cancel_task')
    @validate_request_params
    async def on_cancel_task(  # noqa: D102
        self,
        params: CancelTaskRequest,
        context: ServerCallContext,
    ) -> Task | None:
        task_id = params.id

        # Owner-scoped read of the current state
        stored = await self._versioned_store.get(task_id, context)
        if stored is None:
            raise TaskNotFoundError

        # Terminal tasks, including already cancelled ones, are not cancelable.
        if stored.task.status.state in TERMINAL_TASK_STATES:
            raise TaskNotCancelableError

        # This replica holds the task, running or waiting for input.
        if await self._active_task_registry.get(task_id) is not None:
            return await self._cancel_local(params, context)

        # Running on another replica (or nowhere): record CANCELED in shared
        # state; the owner sees the version bump on its next save and aborts.
        return await self._cancel_remote(task_id, context)

    async def _cancel_local(
        self, params: CancelTaskRequest, context: ServerCallContext
    ) -> Task:
        try:
            active_task = await self._active_task_registry.get_or_create(
                params.id, call_context=context, create_task_if_missing=False
            )
            try:
                result = await active_task.cancel(context, request=params)
            finally:
                # get_or_create stopped the timer; a failed cancel leaves the task parked.
                active_task.schedule_idle_release()
        except UnsupportedOperationError as e:
            raise TaskNotCancelableError from e

        if isinstance(result, Message):
            raise InternalError(
                message='Cancellation returned a message instead of a task.'
            )

        return result

    async def _cancel_remote(
        self, task_id: str, context: ServerCallContext
    ) -> Task:
        """Writes CANCELED for a task this replica does not run.

        The cancel is applied to the task as stored at write time, so it
        never overwrites a change it has not seen and takes the next
        generation. The replica running the task sees the new version on its
        next save and stops.
        """
        written: list[tuple[TaskState, TaskStatusUpdateEvent]] = []

        def cancel(current: Task) -> TaskStatusUpdateEvent | None:
            written.clear()
            if current.status.state in TERMINAL_TASK_STATES:
                return None
            from_state = current.status.state
            current.status.state = TaskState.TASK_STATE_CANCELED
            if self._versioned_store.tracks_generations:
                current.generation += 1
            else:
                current.generation = 0
            event = TaskStatusUpdateEvent(
                task_id=task_id,
                context_id=current.context_id,
                status=current.status,
                generation=current.generation,
            )
            written.append((from_state, event))
            return event

        stored = await self._versioned_store.update(
            task_id, cancel, context=context
        )
        if stored is None:
            raise TaskNotFoundError
        if not written:
            if stored.task.status.state == TaskState.TASK_STATE_CANCELED:
                return stored.task
            raise TaskNotCancelableError
        from_state, event = written[0]
        await self._publish_remote_write(stored, from_state, event, context)
        return stored.task

    async def _publish_remote_write(
        self,
        stored: StoredTask,
        from_state: TaskState,
        event: TaskStatusUpdateEvent,
        context: ServerCallContext,
    ) -> None:
        """Notifies everything TaskManager would after a write it did not make."""
        task_id = stored.task.id
        self._change_notifier.notify(task_id)
        if self._plugins.has_task_hooks:
            await self._plugins.on_task_event(
                TaskEventInfo(
                    task_id=task_id,
                    from_state=from_state,
                    to_state=stored.task.status.state,
                    event=event,
                    task=stored.task,
                    context=context,
                )
            )
        if self._event_stream is not None:
            versioned_event = VersionedEvent(
                event=event, version=stored.version
            )
            if _stream_accepts_context(self._event_stream, 'publish'):
                # TODO(ISSUE #1374): remove this check once ServerCallContext is a required parameter on TaskEventStream.
                await self._event_stream.publish(
                    task_id,
                    versioned_event,
                    context=context,  # ty:ignore[unknown-argument]
                )
            else:
                await self._event_stream.publish(task_id, versioned_event)
        await send_push_notification(self._push_sender, task_id, event)

    def _validate_task_id_match(self, task_id: str, event_task_id: str) -> None:
        if task_id != event_task_id:
            logger.error(
                'Agent generated task_id=%s does not match the RequestContext task_id=%s.',
                event_task_id,
                task_id,
            )
            raise InternalError(message='Task ID mismatch in agent response')

    async def _setup_active_task(
        self,
        params: SendMessageRequest,
        call_context: ServerCallContext,
    ) -> tuple[ActiveTask, RequestContext]:
        validate_history_length(params.configuration)
        if self._validate_input_modes:
            validate_input_modes(params.message, self._agent_card)
        if self._validate_required_extensions:
            validate_required_extensions(
                call_context.requested_extensions, self._agent_card
            )

        original_task_id = params.message.task_id or None
        original_context_id = params.message.context_id or None

        if original_task_id:
            stored = await self._versioned_store.get(
                original_task_id, call_context
            )
            if stored is None:
                raise TaskNotFoundError(f'Task {original_task_id} not found')
            task = stored.task
            # Agents must reject a message whose contextId differs from that
            # of the task it names.
            if original_context_id and task.context_id != original_context_id:
                raise InvalidParamsError(
                    message=(
                        f'Context {original_context_id} does not match '
                        f'context {task.context_id} of task {original_task_id}'
                    )
                )
            # Agents must infer the contextId from the task when the message
            # names only a taskId.
            original_context_id = original_context_id or task.context_id
            if (
                params.configuration.HasField('if_generation_match')
                and not self._versioned_store.tracks_generations
            ):
                raise UnsupportedOperationError(
                    message=(
                        'ifGenerationMatch is not supported because task '
                        'generation is not tracked until the database '
                        'migration is run'
                    )
                )

        # Build context to resolve or generate missing IDs
        request_context = await self._request_context_builder.build(
            params=params,
            task_id=original_task_id,
            context_id=original_context_id,
            # We will get the task when we have to process the request to avoid concurrent read/write issues.
            task=None,
            context=call_context,
        )

        task_id = cast('str', request_context.task_id)
        context_id = cast('str', request_context.context_id)

        push_config = (
            params.configuration.task_push_notification_config
            if self._push_config_store is not None
            and params.configuration.HasField('task_push_notification_config')
            else None
        )
        if self._push_config_store is not None and push_config is not None:
            await self._reject_unsafe_push_url(push_config.url)
            if not original_task_id:
                await self._push_config_store.set_info(
                    task_id,
                    push_config,
                    call_context,
                )

        active_task = await self._active_task_registry.get_or_create(
            task_id,
            context_id=context_id,
            call_context=call_context,
            create_task_if_missing=True,
            initial_message=request_context.message,
        )

        if original_task_id:
            # A follow-up is saved before its turn starts, so the
            # precondition and the terminal check see the task as it is now,
            # and a rejected message changes nothing. ifGenerationMatch is
            # ignored for a new task.
            config = params.configuration
            try:
                await active_task.append_client_message(
                    params.message,
                    config.if_generation_match
                    if config.HasField('if_generation_match')
                    else None,
                    call_context,
                )
                if (
                    self._push_config_store is not None
                    and push_config is not None
                ):
                    # Saved after append so a rejected follow-up leaves push
                    # configs untouched. The two stores are not atomic: if
                    # saving the push config fails, the follow-up is already
                    # part of the task, no turn starts, and the caller gets
                    # the error.
                    await self._push_config_store.set_info(
                        task_id,
                        push_config,
                        call_context,
                    )
            except BaseException:
                # get_or_create stopped the idle timer and no turn follows.
                active_task.schedule_idle_release()
                raise

        return active_task, request_context

    @server_plugin_hooks('send_message')
    @validate_request_params
    async def on_message_send(  # noqa: D102
        self,
        params: SendMessageRequest,
        context: ServerCallContext,
    ) -> Message | Task:
        active_task, request_context = await self._setup_active_task(
            params, context
        )
        task_id = cast('str', request_context.task_id)

        result: Message | Task | None = None

        async for raw_event in active_task.subscribe(
            request=request_context,
            include_initial_task=False,
            replace_status_update_with_task=True,
        ):
            event = raw_event
            logger.debug(
                'Processing[%s] event [%s] %s',
                params.message.task_id,
                type(event).__name__,
                event,
            )
            if isinstance(event, Task) and (
                params.configuration.return_immediately
                or event.status.state
                in (TERMINAL_TASK_STATES | INTERRUPTED_TASK_STATES)
            ):
                self._validate_task_id_match(task_id, event.id)
                result = event
                # A FAILED task may be followed by a producer exception. Keep
                # the task as the fallback result, but let the subscription
                # surface that exception or finish the current request.
                if (
                    params.configuration.return_immediately
                    or event.status.state != TaskState.TASK_STATE_FAILED
                ):
                    # AgentExecutor will continue to run in the background
                    # when return_immediately is set.
                    break

            if isinstance(event, Message):
                result = event
                # Do NOT break here as Message is supposed to be the only
                # event in "Message-only" interaction.
                # ActiveTask consumer (see active_task.py) validates the event
                # stream and raises InvalidAgentResponseError if more events are
                # pushed after a Message.

        if result is None:
            if not active_task.task_created:
                # A silent executor means get_task() would block forever.
                raise InvalidAgentResponseError(
                    message='Agent execution produced no events'
                )
            logger.debug('Missing result for task %s', request_context.task_id)
            result = await active_task.get_task()

        if isinstance(result, Task):
            result = apply_history_length(result, params.configuration)

        logger.debug(
            'Returning result for task %s: %s',
            request_context.task_id,
            result,
        )
        return result

    @server_plugin_hooks('send_message_streaming')
    @validate_request_params
    @validate(
        lambda self: self._agent_card.capabilities.streaming,
        'Streaming is not supported by the agent',
    )
    async def on_message_send_stream(  # noqa: D102
        self,
        params: SendMessageRequest,
        context: ServerCallContext,
    ) -> AsyncGenerator[Event, None]:
        active_task, request_context = await self._setup_active_task(
            params, context
        )

        task_id = cast('str', request_context.task_id)

        produced_event = False
        async for event in active_task.subscribe(
            request=request_context,
            include_initial_task=False,
        ):
            produced_event = True
            # Do NOT break here as we rely on AgentExecutor to yield control.
            # ActiveTask consumer (see active_task.py) validates the event
            # stream and raises InvalidAgentResponseError on misbehaving agents:
            #   - an event after a Message
            #   - Message after entering task mode
            #   - an event after a terminal state
            if isinstance(event, Task):
                self._validate_task_id_match(task_id, event.id)
                yield apply_history_length(event, params.configuration)
            else:
                yield event

        if not produced_event and not active_task.task_created:
            # A silent executor would otherwise end the stream without the
            # Task or Message it must start with.
            raise InvalidAgentResponseError(
                message='Agent execution produced no events'
            )

    @server_plugin_hooks('create_task_push_notification_config')
    @validate_request_params
    @validate(
        lambda self: self._agent_card.capabilities.push_notifications,
        error_message='Push notifications are not supported by the agent',
        error_type=PushNotificationNotSupportedError,
    )
    async def on_create_task_push_notification_config(  # noqa: D102
        self,
        params: TaskPushNotificationConfig,
        context: ServerCallContext,
    ) -> TaskPushNotificationConfig:
        if not self._push_config_store:
            raise PushNotificationNotSupportedError

        task_id = params.task_id
        if await self._versioned_store.get(task_id, context) is None:
            raise TaskNotFoundError

        await self._reject_unsafe_push_url(params.url)

        normalized_config = normalize_push_notification_config(
            task_id, params, context.protocol_version
        )
        stored = await self._push_config_store.set_info(
            task_id,
            params,
            context,
        )
        if stored is not None:
            return stored
        # Custom stores written before set_info returned the stored config.
        return normalized_config

    @server_plugin_hooks('get_task_push_notification_config')
    @validate_request_params
    @validate(
        lambda self: self._agent_card.capabilities.push_notifications,
        error_message='Push notifications are not supported by the agent',
        error_type=PushNotificationNotSupportedError,
    )
    async def on_get_task_push_notification_config(  # noqa: D102
        self,
        params: GetTaskPushNotificationConfigRequest,
        context: ServerCallContext,
    ) -> TaskPushNotificationConfig:
        if not self._push_config_store:
            raise PushNotificationNotSupportedError

        task_id = params.task_id
        config_id = params.id
        if await self._versioned_store.get(task_id, context) is None:
            raise TaskNotFoundError

        push_notification_configs: list[TaskPushNotificationConfig] = (
            await self._push_config_store.get_info(task_id, context) or []
        )

        for config in push_notification_configs:
            if config.id == config_id:
                return config

        raise TaskNotFoundError

    @server_plugin_hooks('subscribe')
    @validate_request_params
    @validate(
        lambda self: self._agent_card.capabilities.streaming,
        'Streaming is not supported by the agent',
    )
    async def on_subscribe_to_task(  # noqa: D102
        self,
        params: SubscribeToTaskRequest,
        context: ServerCallContext,
    ) -> AsyncGenerator[Event, None]:
        task_id = params.id

        stored = await self._versioned_store.get(task_id, context)
        if stored is None:
            raise TaskNotFoundError
        task, snapshot_version = stored.task, stored.version

        # A terminal task cannot be resubscribed to (nothing further to stream),
        # including when `last_seen_generation` is set; a resuming client reads
        # the final state with `GetTask`.
        if task.status.state in TERMINAL_TASK_STATES:
            raise UnsupportedOperationError(
                message=f'Task {task_id} is in terminal state: '
                f'{TaskState.Name(task.status.state)}'
            )

        stream = self._event_stream
        if (
            params.HasField('last_seen_generation')
            and self._versioned_store.tracks_generations
            and stream is not None
            and stream.tracks_generations
            and 0 < params.last_seen_generation <= task.generation
        ):
            # Resume: replay what followed the client's generation, with no
            # snapshot first. Otherwise the stream opens with a snapshot,
            # which the spec allows whenever the server cannot replay.
            yielded = False
            try:
                resume_subscription = stream.subscribe_after_generation(
                    task_id,
                    after_generation=params.last_seen_generation,
                    context=context,
                )
                async for event in self._tail_events(
                    resume_subscription,
                    current_generation=task.generation,
                ):
                    yielded = True
                    yield event
            except NotImplementedError:
                if yielded:
                    raise
            else:
                return

        if stream is None:
            # Single-process mode
            active = await self._active_task_registry.get_or_create(
                task_id, call_context=context, create_task_if_missing=False
            )
            async for event in active.subscribe(include_initial_task=True):
                yield event
            return

        # Shared-stream mode. Fast path: this replica runs the agent -> tap it.
        local = await self._active_task_registry.get(task_id)
        if local is not None:
            async for event in local.subscribe(include_initial_task=True):
                yield event
            return

        # Not running here: serve the snapshot and tail the remote stream.
        async for event in self._subscribe_remote(
            task_id, task, snapshot_version, stream, context
        ):
            yield event

    async def _subscribe_remote(
        self,
        task_id: str,
        task: Task,
        snapshot_version: TaskVersion,
        stream: TaskEventStream,
        context: ServerCallContext,
    ) -> AsyncGenerator[Event, None]:
        """Serves a resubscription for a task running on another replica."""
        yield task
        if _stream_accepts_context(stream, 'subscribe'):
            # TODO(ISSUE #1374): remove this check once ServerCallContext is a required parameter on TaskEventStream.
            subscription = stream.subscribe(
                task_id,
                after=snapshot_version,
                context=context,  # ty:ignore[unknown-argument]
            )
        else:
            subscription = stream.subscribe(task_id, after=snapshot_version)
        async for event in self._tail_events(
            subscription,
            after=snapshot_version,
            current_generation=task.generation,
        ):
            yield event

    async def _tail_events(
        self,
        subscription: AsyncGenerator[VersionedEvent, None],
        *,
        current_generation: int,
        after: TaskVersion | None = None,
    ) -> AsyncGenerator[Event, None]:
        """Yields events from the shared stream until the task stops.

        The stream ends on a Message, or on a status in a terminal or
        interrupted state. When replaying by generation (`after` is `None`),
        an interrupted state with a positive generation that the task had
        already moved past when the subscription started is part of the
        replay and does not end it.
        """
        clear_generation = not self._versioned_store.tracks_generations
        async with aclosing(subscription):
            async for versioned in subscription:
                if after is not None and not versioned.version.is_after(after):
                    continue
                event = versioned.event
                if isinstance(event, TaskMessageUpdateEvent):
                    # Not sent to subscribers yet.
                    continue
                if clear_generation and not isinstance(event, Message):
                    event.generation = 0
                yield event
                if isinstance(event, Message):
                    return
                if isinstance(event, TaskStatusUpdateEvent | Task):
                    state = event.status.state
                    if state in TERMINAL_TASK_STATES or (
                        state in INTERRUPTED_TASK_STATES
                        and (
                            after is not None
                            or event.generation == 0
                            or event.generation >= current_generation
                        )
                    ):
                        return

    @server_plugin_hooks('list_task_push_notification_configs')
    @validate_request_params
    @validate(
        lambda self: self._agent_card.capabilities.push_notifications,
        error_message='Push notifications are not supported by the agent',
        error_type=PushNotificationNotSupportedError,
    )
    async def on_list_task_push_notification_configs(  # noqa: D102
        self,
        params: ListTaskPushNotificationConfigsRequest,
        context: ServerCallContext,
    ) -> ListTaskPushNotificationConfigsResponse:
        if not self._push_config_store:
            raise PushNotificationNotSupportedError

        task_id = params.task_id
        if await self._versioned_store.get(task_id, context) is None:
            raise TaskNotFoundError

        push_notification_config_list = await self._push_config_store.get_info(
            task_id, context
        )

        return ListTaskPushNotificationConfigsResponse(
            configs=push_notification_config_list
        )

    @server_plugin_hooks('delete_task_push_notification_config')
    @validate_request_params
    @validate(
        lambda self: self._agent_card.capabilities.push_notifications,
        error_message='Push notifications are not supported by the agent',
        error_type=PushNotificationNotSupportedError,
    )
    async def on_delete_task_push_notification_config(  # noqa: D102
        self,
        params: DeleteTaskPushNotificationConfigRequest,
        context: ServerCallContext,
    ) -> None:
        if not self._push_config_store:
            raise PushNotificationNotSupportedError

        task_id = params.task_id
        config_id = params.id
        if await self._versioned_store.get(task_id, context) is None:
            raise TaskNotFoundError

        await self._push_config_store.delete_info(task_id, context, config_id)

    @server_plugin_hooks('get_extended_agent_card')
    @validate_request_params
    @validate(
        lambda self: self._agent_card.capabilities.extended_agent_card,
        error_message='The agent does not support authenticated extended cards',
    )
    async def on_get_extended_agent_card(
        self,
        params: GetExtendedAgentCardRequest,
        context: ServerCallContext,
    ) -> AgentCard:
        """Default handler for 'GetExtendedAgentCard'.

        Requires `capabilities.extended_agent_card` to be true.
        """
        extended_card = self.extended_agent_card
        if not extended_card:
            raise ExtendedAgentCardNotConfiguredError

        if self.extended_card_modifier:
            extended_card = await self.extended_card_modifier(
                extended_card, context
            )

        return extended_card
