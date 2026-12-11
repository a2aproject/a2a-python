from __future__ import annotations

import asyncio
import functools
import logging
import warnings

from collections.abc import AsyncGenerator
from contextlib import aclosing, asynccontextmanager
from typing import TYPE_CHECKING, Any, TypeVar, cast

from google.protobuf.json_format import MessageToDict

from a2a.plugins.manager import get_global
from a2a.plugins.types import TaskEventInfo
from a2a.server._feature_rules import MESSAGE_UPDATE, SERVER_RULES
from a2a.server.agent_execution import (
    AgentExecutor,
    RequestContext,
    RequestContextBuilder,
    SimpleRequestContextBuilder,
)
from a2a.server.agent_execution.active_task_registry import ActiveTaskRegistry
from a2a.server.agent_execution.inputs import (
    ClientInput,
    InputRejectedError,
    QueuedInput,
)
from a2a.server.agent_execution.plugin_agent_executor import (
    PluginAgentExecutor,
)
from a2a.server.cluster.recovery import fail_task
from a2a.server.cluster.work_queue import (
    Admission,
    ClaimLostError,
    InMemoryWorkQueue,
    Outcome,
    TaskClaim,
    WorkItem,
    WorkQueue,
)
from a2a.server.request_handlers._plugin_hooks import server_plugin_hooks
from a2a.server.request_handlers._task_streams import TaskStreams
from a2a.server.request_handlers.live_session import LiveStreamHandler
from a2a.server.request_handlers.request_handler import (
    RequestHandler,
    check_required_extensions,
    validate,
    validate_request_params,
)
from a2a.server.tasks.inmemory_task_store import InMemoryTaskStore
from a2a.server.tasks.push_notification_config_store import (
    normalize_push_notification_config,
)
from a2a.server.tasks.task_change_notifier import TaskChangeNotifier
from a2a.server.tasks.version import TaskVersion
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
from a2a.utils.feature_guard import FeatureGuard
from a2a.utils.input_mode_validator import validate_input_modes
from a2a.utils.proto_utils import validate_agent_card
from a2a.utils.push_url_validator import validate_push_notification_url
from a2a.utils.task import (
    apply_history_length,
    get_task_context_id,
    is_final_event,
    validate_history_length,
    validate_page_size,
)


if TYPE_CHECKING:
    from collections.abc import (
        AsyncIterator,
        Awaitable,
        Callable,
        Coroutine,
    )

    from a2a.plugins.manager import PluginManager
    from a2a.server.agent_execution.active_task import ActiveTask
    from a2a.server.cluster.event_stream import TaskEventStream, VersionedEvent
    from a2a.server.context import ServerCallContext
    from a2a.server.events import TaskEvent
    from a2a.server.tasks import (
        PushNotificationConfigStore,
        PushNotificationSender,
        TaskStore,
    )


logger = logging.getLogger(__name__)
_StreamT = TypeVar('_StreamT')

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


class DefaultRequestHandler(RequestHandler):
    """Default request handler for all incoming requests.

    ``work_queue`` decides which replica runs a task and delivers every
    message and cancel for it there. The default, `InMemoryWorkQueue`, runs
    everything in this process. Several replicas sharing a `TaskStore` and an
    ``event_stream`` need a shared queue such as `DatabaseWorkQueue`, or two
    replicas can run the same task at once.

    ``plugins`` selects the plugin manager whose hooks run for this handler.
    It defaults to the global manager (`a2a.plugins.get_global()`) at
    construction time.

    ``validate_required_extensions`` defaults to ``True``: any extension marked
    ``required=True`` on ``agent_card`` must be requested by the caller on all
    12 handler methods (including ``on_send_live_message``), or
    ``ExtensionSupportRequiredError`` is raised. Only
    the public ``agent_card`` is checked (not ``extended_agent_card``). Pass
    ``validate_required_extensions=False`` to disable enforcement.

    ``push_url_validator`` defaults to ``validate_push_notification_url`` to
    screen client-supplied push URLs against SSRF (blocking non-HTTP(S),
    loopback, private, link-local, RFC 6598, and unresolvable hosts). Pass
    ``push_url_validator=None`` (here and on ``BasePushNotificationSender``)
    to disable screening in local/private-network deployments.

    ``long_poll_timeout`` caps how many seconds a `GetTask` with
    ``current_generation`` waits for the task to change before it returns
    the current state; it must be greater than 0. HTTP clients have their
    own read timeout, which a long-polling caller has to raise above it.

    ``allow_artifact_collaboration`` defaults to ``True``: an artifact update
    may target an artifact created by the other party (an agent updating a
    client artifact, or the reverse). The artifact keeps the ``role`` it was
    created with. Pass ``False`` to reject such updates, as A2A 1.1 section
    3.2.1 allows: the agent decides whether an artifact may be worked on
    collaboratively.

    Parameters after ``agent_card`` are keyword-only.
    """

    def __init__(  # noqa: PLR0913
        self,
        agent_executor: AgentExecutor,
        task_store: TaskStore,
        agent_card: AgentCard,
        *,
        push_config_store: PushNotificationConfigStore | None = None,
        push_sender: PushNotificationSender | None = None,
        request_context_builder: RequestContextBuilder | None = None,
        extended_agent_card: AgentCard | None = None,
        extended_card_modifier: Callable[
            [AgentCard, ServerCallContext], Awaitable[AgentCard]
        ]
        | None = None,
        push_url_validator: Callable[[str], Awaitable[bool]]
        | None = validate_push_notification_url,
        validate_input_modes: bool = False,
        event_stream: TaskEventStream | None = None,
        plugins: PluginManager | None = None,
        validate_required_extensions: bool = True,
        long_poll_timeout: float = DEFAULT_LONG_POLL_TIMEOUT_S,
        work_queue: WorkQueue | None = None,
        interrupted_task_timeout: float | None = None,
        live_input: bool = False,
        allow_artifact_collaboration: bool = True,
    ) -> None:
        if long_poll_timeout <= 0:
            raise ValueError('long_poll_timeout must be greater than 0.')
        self._long_poll_timeout = long_poll_timeout
        self._change_notifier = TaskChangeNotifier()
        if interrupted_task_timeout is not None:
            message = (
                'interrupted_task_timeout is deprecated and ignored in '
                'DefaultRequestHandler: idle tasks are now released '
                'immediately once no turn or subscriber holds them.'
            )
            warnings.warn(message, DeprecationWarning, stacklevel=2)
            logger.warning(message)
        self._plugins: PluginManager = (
            plugins if plugins is not None else get_global()
        )
        self.agent_executor = agent_executor
        self.task_store: TaskStore = task_store
        self._agent_card = agent_card
        self._push_config_store = push_config_store
        self._push_sender = push_sender
        self._push_url_validator = push_url_validator
        self._validate_input_modes = validate_input_modes
        self._validate_required_extensions = validate_required_extensions
        self.extended_agent_card = extended_agent_card
        self.extended_card_modifier = extended_card_modifier
        self._event_stream = event_stream
        if (
            work_queue is not None
            and not isinstance(work_queue, InMemoryWorkQueue)
            and event_stream is None
        ):
            raise ValueError(
                'A shared work_queue requires an event_stream for cross-replica '
                'streaming and fencing'
            )
        if (
            not isinstance(task_store, InMemoryTaskStore)
            and event_stream is not None
            and work_queue is None
        ):
            message = (
                'An event_stream was configured without a shared work_queue; '
                'single-replica InMemoryWorkQueue will be used, which is '
                'unsafe across multiple replicas.'
            )
            warnings.warn(message, stacklevel=2)
            logger.warning(message)
        validate_agent_card(
            agent_card, 'agent_card passed to DefaultRequestHandler:'
        )
        if extended_agent_card is not None:
            validate_agent_card(
                extended_agent_card,
                'extended_agent_card passed to DefaultRequestHandler:',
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
            task_store=self.task_store,
            push_sender=self._push_sender,
            event_stream=self._event_stream,
            plugins=self._plugins,
            change_notifier=self._change_notifier,
            live_input=live_input,
            allow_artifact_collaboration=allow_artifact_collaboration,
        )
        self._task_streams = TaskStreams(
            self._active_task_registry,
            self.task_store,
            self._event_stream,
        )
        self._background_tasks: set[asyncio.Task] = set()
        self._work_queue = work_queue or InMemoryWorkQueue()
        self._work_queue.register(_Worker(self))

    @property
    def plugins(self) -> PluginManager:
        """The plugin manager whose hooks run for this handler."""
        return self._plugins

    @property
    def agent_card(self) -> AgentCard:
        """The agent card served by this handler."""
        return self._agent_card

    @property
    def task_streams(self) -> TaskStreams:
        """Internal task stream helper shared with `LiveStreamHandler`."""
        return self._task_streams

    async def submit_work(self, item: WorkItem) -> Admission:
        """Submits one work item to the configured work queue."""
        return await self._work_queue.submit(item)

    async def _reject_unsafe_push_url(self, url: str) -> None:
        """Apply the configured push-URL policy, failing closed on errors."""
        if self._push_url_validator is None:
            return
        try:
            accepted = await self._push_url_validator(url)
        except Exception as e:
            logger.exception(
                'Push URL validator raised for URL %s; failing closed.', url
            )
            raise InvalidParamsError(
                message='Invalid push notification URL'
            ) from e
        if not accepted:
            raise InvalidParamsError(message='Invalid push notification URL')

    async def aclose(self) -> None:
        """Shuts down the handler, draining all active tasks.

        Closes the work queue first: a shared queue fails the turns still
        running here and hands this replica's tasks to the others. Then
        drains the ``ActiveTaskRegistry`` so a server shutdown leaves no
        pending ``asyncio.Task``. Intended to be wired into an ASGI
        ``lifespan`` / ``on_shutdown`` hook. Safe to call multiple times.
        """
        try:
            await self._work_queue.aclose()
        finally:
            try:
                await self._active_task_registry.aclose()
            finally:
                background = list(self._background_tasks)
                for task in background:
                    task.cancel()
                await asyncio.gather(*background, return_exceptions=True)

    async def _recover(
        self, task_id: str, context: ServerCallContext, reason: str
    ) -> None:
        """Fails a task whose turn stopped before it ended."""
        failed = await fail_task(
            self.task_store,
            task_id,
            context,
            reason=reason,
            push_sender=self._push_sender,
            event_stream=self._event_stream,
        )
        if failed is not None:
            self._change_notifier.notify(task_id)
            if self._plugins.has_task_hooks:
                await self._plugins.on_task_event(
                    TaskEventInfo(
                        task_id=task_id,
                        from_state=failed.previous_state,
                        to_state=TaskState.TASK_STATE_FAILED,
                        event=failed.event,
                        task=failed.task,
                        context=context,
                    )
                )

    @server_plugin_hooks('get_task')
    @validate_request_params
    @check_required_extensions
    async def on_get_task(  # noqa: D102
        self,
        params: GetTaskRequest,
        context: ServerCallContext,
    ) -> Task | None:
        validate_history_length(params)

        if not params.HasField('current_generation'):
            stored = await self.task_store.get(params.id, context)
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
        if _long_poll_done(task, generation):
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
        stored = await self.task_store.get(task_id, context)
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
            events = stream.subscribe_after_generation(
                task_id, after_generation=generation, context=context
            )
            async with aclosing(events):
                async for _ in events:
                    changed.set()

        watcher = asyncio.create_task(_watch())
        try:
            yield changed
        finally:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)

    @server_plugin_hooks('list_tasks')
    @validate_request_params
    @check_required_extensions
    async def on_list_tasks(  # noqa: D102
        self,
        params: ListTasksRequest,
        context: ServerCallContext,
    ) -> ListTasksResponse:
        validate_history_length(params)
        if params.HasField('page_size'):
            validate_page_size(params.page_size)

        page = await self.task_store.list(params, context)
        for task in page.tasks:
            if not params.include_artifacts:
                task.ClearField('artifacts')

            updated_task = apply_history_length(task, params)
            if updated_task is not task:
                task.CopyFrom(updated_task)

        return page

    @server_plugin_hooks('cancel_task')
    @validate_request_params
    @check_required_extensions
    async def on_cancel_task(  # noqa: D102
        self,
        params: CancelTaskRequest,
        context: ServerCallContext,
    ) -> Task | None:
        # Owner-scoped read of the current state
        stored = await self.task_store.get(params.id, context)
        if stored is None:
            raise TaskNotFoundError
        # Terminal tasks, including already cancelled ones, are not cancelable.
        if stored.task.status.state in TERMINAL_TASK_STATES:
            raise TaskNotCancelableError

        admission = await self._work_queue.submit(
            WorkItem(task_id=params.id, request=params, call_context=context)
        )
        outcome = await cast('Awaitable[Outcome]', admission.outcome)
        return cast('Task', outcome.result)

    async def _handle(self, item: WorkItem, claim: TaskClaim) -> Admission:
        """Runs one work item on the replica that owns its task."""
        if isinstance(item.request, CancelTaskRequest):
            try:
                active_task = await self._active_task_registry.get_or_create(
                    item.task_id, call_context=item.call_context, claim=claim
                )
            except UnsupportedOperationError as e:
                raise TaskNotCancelableError from e
            except ClaimLostError as e:
                raise InternalError(
                    message='Task ownership was lost during cancellation'
                ) from e
            guard = _UseGuard(active_task)
            return Admission(
                outcome=self._as_future(
                    self._cancel(active_task, item, guard), guard
                )
            )
        try:
            active_task, request_context = await self._activate(item, claim)
        except ClaimLostError as e:
            raise InternalError(
                message='Task ownership was lost during execution'
            ) from e
        guard = _UseGuard(active_task)
        # Live input to an existing task; a new task gets an opening turn instead.
        is_input = item.live and (
            not item.streaming or active_task.task_created
        )
        if is_input:
            return await self._admit_input(
                item, active_task, request_context, guard
            )
        if item.live:
            await self._save_push_config(
                item.task_id,
                item.request,
                item.call_context,
            )
        if item.streaming and not item.forwarded:
            inner: AsyncGenerator[Any, None] = (
                self._live_events(active_task, request_context, guard)
                if item.live
                else self._send_events(
                    active_task, request_context, item.request, guard
                )
            )
            return Admission(events=_GuardedStream(guard, inner))
        if not item.streaming:
            return Admission(
                outcome=self._as_future(
                    self._send_outcome(
                        active_task, request_context, item, guard
                    ),
                    guard,
                )
            )
        turn_start = asyncio.get_running_loop().create_future()
        return Admission(
            outcome=self._as_future(
                self._stream_bounds(
                    active_task, request_context, turn_start, guard
                ),
                guard,
            ),
            turn_start=turn_start,
        )

    async def _admit_input(
        self,
        item: WorkItem,
        active_task: ActiveTask,
        request_context: RequestContext,
        guard: _UseGuard,
    ) -> Admission:
        """Takes live input for an existing task, on the task's owner."""
        params = cast('SendMessageRequest', item.request)
        metadata = (
            MessageToDict(params.metadata)
            if params.HasField('metadata')
            else {}
        )
        config = params.configuration
        queued = QueuedInput(
            ClientInput(params.message, item.call_context, metadata=metadata),
            request_context,
            if_generation_match=(
                config.if_generation_match
                if config.HasField('if_generation_match')
                else None
            ),
            # Saved only with the message, so a declined input changes nothing.
            on_saved=functools.partial(
                self._save_push_config,
                item.task_id,
                params,
                item.call_context,
            ),
        )
        outcome = self._as_future(_input_outcome(queued))
        if item.streaming and not item.forwarded:
            return Admission(
                events=_GuardedStream(
                    guard,
                    self._live_events(
                        active_task, request_context, guard, opening=queued
                    ),
                ),
                outcome=outcome,
            )
        try:
            await active_task.admit_input(queued)
        except InputRejectedError as e:
            queued.drop(e.stream_error.code, e.stream_error.message)
            return Admission(outcome=outcome)
        except BaseException:
            queued.drop('CANCELLED', 'The input was not taken')
            raise
        finally:
            if guard.release():
                await active_task.release_if_idle()
        return Admission(outcome=outcome, turn_start=_saved_version(queued))

    def _as_future(
        self,
        coro: Coroutine[Any, Any, Outcome],
        guard: _UseGuard | None = None,
    ) -> asyncio.Task:
        """Runs `coro` in the background, so a forwarded item can be acked."""
        task = asyncio.create_task(coro)
        self._background_tasks.add(task)

        def on_done(done: asyncio.Task) -> None:
            self._background_tasks.discard(done)
            if guard is not None and guard.release():
                release = asyncio.create_task(
                    guard.active_task.release_if_idle()
                )
                self._background_tasks.add(release)
                release.add_done_callback(self._background_tasks.discard)

        task.add_done_callback(on_done)
        return task

    async def _cancel(
        self, active_task: ActiveTask, item: WorkItem, guard: _UseGuard
    ) -> Outcome:
        request = cast('CancelTaskRequest', item.request)
        try:
            result = await active_task.cancel(
                item.call_context, request=request
            )
        except UnsupportedOperationError as e:
            raise TaskNotCancelableError from e
        except ClaimLostError as e:
            raise InternalError(
                message='Task ownership was lost during cancellation'
            ) from e
        finally:
            guard.release()
            # A failed cancel can leave a task that waits for input idle.
            await active_task.release_if_idle()
        return Outcome(result=result)

    async def validate_send_request(
        self,
        params: SendMessageRequest,
        call_context: ServerCallContext,
        *,
        strict_push_config: bool = False,
    ) -> str:
        """Checks a send request and returns the ID of the task it targets.

        A new task gets its ID here, on the replica that received the
        request, so the queue can route it before any agent runs.
        """
        validate_history_length(params.configuration)
        self._validate_artifact_updates(params)
        if params.configuration.HasField('task_push_notification_config'):
            if strict_push_config and (
                not self._agent_card.capabilities.push_notifications
                or self._push_config_store is None
            ):
                raise PushNotificationNotSupportedError(
                    message='Push notifications are not supported by the agent'
                )
            if self._push_config_store:
                await self._reject_unsafe_push_url(
                    params.configuration.task_push_notification_config.url
                )
        if self._validate_input_modes:
            validate_input_modes(params.message, self._agent_card)

        task_id, context_id = get_task_context_id(params)
        if task_id:
            stored = await self.task_store.get(task_id, call_context)
            if stored is None:
                raise TaskNotFoundError(f'Task {task_id} not found')
            task = stored.task
            # Agents must reject a message whose contextId differs from that
            # of the task it names.
            if context_id and task.context_id != context_id:
                raise InvalidParamsError(
                    message=(
                        f'Context {context_id} does not match '
                        f'context {task.context_id} of task {task_id}'
                    )
                )
            # Agents must infer the contextId from the task when the message
            # names only a taskId.
            if params.HasField('message'):
                params.message.context_id = task.context_id
            if task.status.state in TERMINAL_TASK_STATES:
                raise UnsupportedOperationError(
                    message=f'Task {task_id} is in terminal state: '
                    f'{TaskState.Name(task.status.state)}'
                )
            return task_id

        # Resolves the IDs the same way the request context of the turn will.
        # Pass a copy so `params.message.task_id` stays empty for new tasks;
        # `_activate` uses that to distinguish new tasks from follow-ups.
        probe = SendMessageRequest()
        probe.CopyFrom(params)
        request_context = await self._request_context_builder.build(
            params=probe, context=call_context
        )
        return cast('str', request_context.task_id)

    async def _validate_send(
        self, params: SendMessageRequest, call_context: ServerCallContext
    ) -> str:
        return await self.validate_send_request(params, call_context)

    def _validate_artifact_updates(self, req: SendMessageRequest) -> None:
        """Checks `artifact_updates`.

        They need `capabilities.user_artifacts` on the agent card, a request
        that creates a task needs a `message`, and every update names the
        request's task and, if set, its context.
        """
        if not req.artifact_updates:
            return
        if not self._agent_card.capabilities.user_artifacts:
            raise UnsupportedOperationError(
                message='The agent does not accept client-written artifacts'
            )
        task_id, context_id = get_task_context_id(req)
        if not task_id and not req.HasField('message'):
            # message MUST be present when creating a new task.
            raise InvalidParamsError(
                message='message is required to create a task'
            )
        for update in req.artifact_updates:
            if update.task_id != task_id or (
                context_id
                and update.context_id
                and update.context_id != context_id
            ):
                raise InvalidParamsError(
                    message='Every artifact update must name the task and '
                    'context of the request'
                )

    async def _activate(
        self, item: WorkItem, claim: TaskClaim
    ) -> tuple[ActiveTask, RequestContext]:
        """Builds the turn's request context and the task's `ActiveTask`."""
        params = cast('SendMessageRequest', item.request)
        is_followup = bool(params.message.task_id)
        request_context = await self._request_context_builder.build(
            params=params,
            task_id=item.task_id,
            context_id=params.message.context_id or None,
            # We will get the task when we have to process the request to avoid concurrent read/write issues.
            task=None,
            context=item.call_context,
        )

        active_task = await self._active_task_registry.get_or_create(
            item.task_id,
            context_id=request_context.context_id,
            call_context=item.call_context,
            create_task_if_missing=True,
            initial_message=request_context.message,
            claim=claim,
        )

        try:
            if is_followup and not item.live:
                # A regular SendMessage follow-up is saved before its turn starts,
                # so the precondition and the terminal check see the task as it is
                # now, and a rejected message changes nothing. Live inputs are
                # checked and saved atomically by EventConsumer._save_client_message
                # (so declined inputs never mutate task history or generation).
                config = params.configuration
                await active_task.append_client_message(
                    params.message,
                    config.if_generation_match
                    if config.HasField('if_generation_match')
                    else None,
                    item.call_context,
                )

            if not item.live:
                await self._save_push_config(
                    item.task_id, params, item.call_context
                )
        except BaseException:
            active_task.stop_using()
            await active_task.release_if_idle()
            raise

        return active_task, request_context

    async def _save_push_config(
        self,
        task_id: str,
        params: SendMessageRequest,
        call_context: ServerCallContext,
    ) -> None:
        if self._push_config_store and params.configuration.HasField(
            'task_push_notification_config'
        ):
            await self._push_config_store.set_info(
                task_id,
                params.configuration.task_push_notification_config,
                call_context,
            )

    @server_plugin_hooks('send_message')
    @validate_request_params
    @check_required_extensions
    async def on_message_send(  # noqa: D102
        self,
        params: SendMessageRequest,
        context: ServerCallContext,
    ) -> Message | Task:
        task_id = await self._validate_send(params, context)
        admission = await self._work_queue.submit(
            WorkItem(task_id=task_id, request=params, call_context=context)
        )
        outcome = await cast('Awaitable[Outcome]', admission.outcome)
        return cast('Message | Task', outcome.result)

    async def _send_outcome(
        self,
        active_task: ActiveTask,
        request_context: RequestContext,
        item: WorkItem,
        guard: _UseGuard,
    ) -> Outcome:
        """Runs a unary send on the owner and returns its result."""
        params = cast('SendMessageRequest', item.request)
        task_id = item.task_id
        result: Message | Task | None = None
        started: list[TaskVersion] = []
        ended: list[TaskVersion] = []

        try:
            events = active_task.subscribe(
                request=request_context,
                context=request_context.call_context,
                include_initial_task=False,
                replace_status_update_with_task=True,
                in_use=guard.take(),
                on_turn_start=started.append,
                on_turn_end=ended.append,
            )
            async with aclosing(events):
                async for event in events:
                    logger.debug(
                        'Processing[%s] event [%s] %s',
                        task_id,
                        type(event).__name__,
                        event,
                    )
                    if isinstance(event, Message):
                        result = event
                        # Do NOT break here as Message is supposed to be the only
                        # event in "Message-only" interaction.
                        # ActiveTask consumer (see active_task.py) validates the event
                        # stream and raises InvalidAgentResponseError if more events
                        # are pushed after a Message.
                    elif isinstance(event, Task) and (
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
        except ClaimLostError as e:
            raise InternalError(
                message='Task ownership was lost during execution'
            ) from e
        finally:
            if guard.release():
                await active_task.release_if_idle()

        if not started:
            raise _ended_before_turn(task_id)
        if result is None:
            if not active_task.task_created:
                # A silent executor means get_task() would block forever.
                raise InvalidAgentResponseError(
                    message='Agent execution produced no events'
                )
            task = await active_task.get_task()
            if not ended and task.status.state not in (
                TERMINAL_TASK_STATES | INTERRUPTED_TASK_STATES
            ):
                raise InternalError(
                    message='Task stream ended before the turn completed'
                )
            logger.debug('Missing result for task %s', task_id)
            result = task

        if isinstance(result, Task):
            result = apply_history_length(result, params.configuration)

        logger.debug('Returning result for task %s: %s', task_id, result)
        return Outcome(result=result)

    async def _stream_bounds(
        self,
        active_task: ActiveTask,
        request_context: RequestContext,
        turn_start: asyncio.Future[TaskVersion],
        guard: _UseGuard,
    ) -> Outcome:
        """Runs a streaming send forwarded from another replica.

        Reports where the turn starts in `turn_start` as soon as it starts,
        and returns where it ends, so that replica streams the shared log.
        """
        reply: Message | None = None
        produced_event = False
        start_versions: list[TaskVersion] = []
        end_versions: list[TaskVersion] = []

        def started(version: TaskVersion) -> None:
            start_versions.append(version)
            if not turn_start.done():
                turn_start.set_result(version)

        try:
            async for event in active_task.subscribe(
                request=request_context,
                context=request_context.call_context,
                include_initial_task=False,
                in_use=guard.take(),
                on_turn_start=started,
                on_turn_end=end_versions.append,
            ):
                produced_event = True
                if isinstance(event, Message):
                    reply = event
        except ClaimLostError as e:
            raise InternalError(
                message='Task ownership was lost during execution'
            ) from e
        finally:
            if not turn_start.done():
                turn_start.cancel()
            if guard.release():
                await active_task.release_if_idle()

        if not start_versions:
            raise _ended_before_turn(request_context.task_id or '')
        if reply is not None:
            return Outcome(result=reply)
        if not produced_event and not active_task.task_created:
            raise InvalidAgentResponseError(
                message='Agent execution produced no events'
            )
        return Outcome(
            start_version=start_versions[0],
            end_version=end_versions[0] if end_versions else None,
        )

    @server_plugin_hooks('send_message_streaming')
    @validate_request_params
    @validate(
        lambda self: self._agent_card.capabilities.streaming,
        'Streaming is not supported by the agent',
    )
    @check_required_extensions
    async def on_message_send_stream(  # noqa: D102
        self,
        params: SendMessageRequest,
        context: ServerCallContext,
    ) -> AsyncGenerator[TaskEvent, None]:
        task_id = await self._validate_send(params, context)
        # Read before the owner can write, so a forwarded turn is not missed.
        stored = await self.task_store.get(task_id, context)
        snapshot_version = stored.version if stored else TaskVersion.MISSING
        admission = await self._work_queue.submit(
            WorkItem(
                task_id=task_id,
                request=params,
                call_context=context,
                streaming=True,
            )
        )
        if admission.events is not None:
            async with aclosing(admission.events) as events:
                async for event in events:
                    yield event
            return

        async for event in self._forwarded_events(
            task_id, snapshot_version, admission, params, context
        ):
            yield event

    async def _send_events(
        self,
        active_task: ActiveTask,
        request_context: RequestContext,
        params: SendMessageRequest,
        guard: _UseGuard,
    ) -> AsyncGenerator[TaskEvent, None]:
        task_id = cast('str', request_context.task_id)

        produced_event = False
        started: list[TaskVersion] = []
        try:
            async for event in active_task.subscribe(
                request=request_context,
                context=request_context.call_context,
                include_initial_task=False,
                in_use=guard.take(),
                on_turn_start=started.append,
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
        except ClaimLostError as e:
            raise InternalError(
                message='Task ownership was lost during execution'
            ) from e
        finally:
            guard.release()
            await active_task.release_if_idle()

        if not started:
            raise _ended_before_turn(task_id)
        if not produced_event and not active_task.task_created:
            # A silent executor would otherwise end the stream without the
            # Task or Message it must start with.
            raise InvalidAgentResponseError(
                message='Agent execution produced no events'
            )

    async def _live_events(
        self,
        active_task: ActiveTask,
        request_context: RequestContext,
        guard: _UseGuard,
        opening: QueuedInput | None = None,
    ) -> AsyncGenerator[TaskEvent, None]:
        """Opens a live stream on its owner, then follows the task."""
        task_id = cast('str', request_context.task_id)
        opened = False
        follow = (
            active_task.follow(opening=opening, in_use=guard.take())
            if opening is not None
            else active_task.follow(
                request=request_context, in_use=guard.take()
            )
        )
        try:
            async with aclosing(follow) as events:
                async for event in events:
                    if isinstance(event, Task):
                        self._validate_task_id_match(task_id, event.id)
                    opened = True
                    yield event
        finally:
            if guard.release():
                await active_task.release_if_idle()
        if not opened:
            if not active_task.task_created:
                raise InvalidAgentResponseError(
                    message='Agent execution produced no events'
                )
            raise _ended_before_turn(task_id)

    async def on_send_live_message(
        self,
        requests: AsyncIterator[StreamRequest],
        context: ServerCallContext,
    ) -> AsyncGenerator[TaskEvent | StreamError, None]:
        """Serves a `SendLiveMessage` stream; see `LiveStreamHandler`."""
        stream = LiveStreamHandler(self, context)
        async with aclosing(stream.run(requests)) as events:
            async for event in events:
                yield event

    async def forwarded_live_new_task_events(
        self,
        task_id: str,
        admission: Admission,
        params: SendMessageRequest,
        context: ServerCallContext,
    ) -> AsyncGenerator[TaskEvent, None]:
        """Streams a forwarded live new task continuously across all turns.

        Uses one `TaskEventStream` subscription from `TaskVersion.MISSING` so
        there is never a duplicate mid-stream `Task` snapshot or a gap between
        Turn 1 and subsequent turns.
        """
        subscription = self._task_streams.subscribe_raw(
            task_id, TaskVersion.MISSING, context
        )
        async with aclosing(
            _turn_events(subscription, admission, context=context, live=True)
        ) as events:
            async for event in events:
                if isinstance(event, Task):
                    self._validate_task_id_match(task_id, event.id)
                    yield apply_history_length(event, params.configuration)
                else:
                    yield event

    async def _forwarded_events(
        self,
        task_id: str,
        snapshot_version: TaskVersion,
        admission: Admission,
        params: SendMessageRequest,
        context: ServerCallContext,
    ) -> AsyncGenerator[TaskEvent, None]:
        """Streams a turn that runs on another replica."""
        subscription = self._task_streams.subscribe_raw(
            task_id, snapshot_version, context
        )
        async with aclosing(
            _turn_events(
                subscription,
                admission,
                live=False,
                context=context,
            )
        ) as events:
            async for event in events:
                if isinstance(event, Task):
                    self._validate_task_id_match(task_id, event.id)
                    yield apply_history_length(event, params.configuration)
                else:
                    yield event

    @server_plugin_hooks('create_task_push_notification_config')
    @validate_request_params
    @validate(
        lambda self: self._agent_card.capabilities.push_notifications,
        error_message='Push notifications are not supported by the agent',
        error_type=PushNotificationNotSupportedError,
    )
    @check_required_extensions
    async def on_create_task_push_notification_config(  # noqa: D102
        self,
        params: TaskPushNotificationConfig,
        context: ServerCallContext,
    ) -> TaskPushNotificationConfig:
        if not self._push_config_store:
            raise PushNotificationNotSupportedError

        task_id = params.task_id
        if await self.task_store.get(task_id, context) is None:
            raise TaskNotFoundError

        await self._reject_unsafe_push_url(params.url)

        stored = await self._push_config_store.set_info(
            task_id,
            params,
            context,
        )
        if stored is not None:
            return stored
        # Custom stores written before set_info returned the stored config.
        return normalize_push_notification_config(task_id, params)

    @server_plugin_hooks('get_task_push_notification_config')
    @validate_request_params
    @validate(
        lambda self: self._agent_card.capabilities.push_notifications,
        error_message='Push notifications are not supported by the agent',
        error_type=PushNotificationNotSupportedError,
    )
    @check_required_extensions
    async def on_get_task_push_notification_config(  # noqa: D102
        self,
        params: GetTaskPushNotificationConfigRequest,
        context: ServerCallContext,
    ) -> TaskPushNotificationConfig:
        if not self._push_config_store:
            raise PushNotificationNotSupportedError

        task_id = params.task_id
        config_id = params.id
        if await self.task_store.get(task_id, context) is None:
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
    @check_required_extensions
    async def on_subscribe_to_task(  # noqa: D102
        self,
        params: SubscribeToTaskRequest,
        context: ServerCallContext,
    ) -> AsyncGenerator[TaskEvent, None]:
        last_seen = (
            params.last_seen_generation
            if params.HasField('last_seen_generation')
            else None
        )
        async for event in self._task_streams.subscribe_plain(
            params.id, context, last_seen_generation=last_seen
        ):
            yield event

    def _validate_task_id_match(self, task_id: str, event_task_id: str) -> None:
        if task_id != event_task_id:
            logger.error(
                'Agent generated task_id=%s does not match the RequestContext task_id=%s.',
                event_task_id,
                task_id,
            )
            raise InternalError(message='Task ID mismatch in agent response')

    @server_plugin_hooks('list_task_push_notification_configs')
    @validate_request_params
    @validate(
        lambda self: self._agent_card.capabilities.push_notifications,
        error_message='Push notifications are not supported by the agent',
        error_type=PushNotificationNotSupportedError,
    )
    @check_required_extensions
    async def on_list_task_push_notification_configs(  # noqa: D102
        self,
        params: ListTaskPushNotificationConfigsRequest,
        context: ServerCallContext,
    ) -> ListTaskPushNotificationConfigsResponse:
        if not self._push_config_store:
            raise PushNotificationNotSupportedError

        task_id = params.task_id
        if await self.task_store.get(task_id, context) is None:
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
    @check_required_extensions
    async def on_delete_task_push_notification_config(  # noqa: D102
        self,
        params: DeleteTaskPushNotificationConfigRequest,
        context: ServerCallContext,
    ) -> None:
        if not self._push_config_store:
            raise PushNotificationNotSupportedError

        task_id = params.task_id
        config_id = params.id
        if await self.task_store.get(task_id, context) is None:
            raise TaskNotFoundError

        await self._push_config_store.delete_info(task_id, context, config_id)

    @server_plugin_hooks('get_extended_agent_card')
    @validate_request_params
    @validate(
        lambda self: self._agent_card.capabilities.extended_agent_card,
        error_message='The agent does not support authenticated extended cards',
    )
    @check_required_extensions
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
            validate_agent_card(
                extended_card,
                'extended_agent_card returned by extended_card_modifier:',
            )

        return extended_card


def _reached_end(outcome: asyncio.Future[Outcome], last: TaskVersion) -> bool:
    if (
        not outcome.done()
        or outcome.cancelled()
        or outcome.exception() is not None
    ):
        return False
    end_version = outcome.result().end_version
    return end_version is not None and (
        end_version == last or not end_version.is_after(last)
    )


async def _turn_events(  # noqa: PLR0912
    subscription: AsyncGenerator[VersionedEvent, None],
    admission: Admission,
    *,
    context: ServerCallContext,
    live: bool = False,
) -> AsyncGenerator[TaskEvent, None]:
    """Yields the log events of a turn (or full live task) on another replica.

    When `live=False`, stops at the turn's `end_version` or an interrupted /
    terminal state, and withholds payloads newer than the client's protocol
    version in `context`. When `live=True`, keeps
    the same subscription open across turns until a terminal event or direct
    `Message`, so no mid-stream `Task` snapshot is duplicated and no events
    between turns are dropped.
    """
    feature_guard = FeatureGuard(context.protocol_version, SERVER_RULES)
    log = _LogReader(subscription)
    outcome: asyncio.Future[Outcome] = asyncio.ensure_future(
        cast('Awaitable[Outcome]', admission.outcome)
    )
    try:
        start = await log.hold_until(
            cast('Awaitable[TaskVersion]', admission.turn_start), outcome
        )
        if start is None:
            end = await outcome
            if end.start_version is None:
                if end.result is not None:
                    yield end.result
                return
            start = end.start_version
        log.drop_through(start)
        last = start
        outcome_checked = False
        while True:
            if not outcome_checked:
                versioned = await log.next_or(outcome)
                if versioned is None:
                    outcome_checked = True
                    end = outcome.result()
                    if end.result is not None and end.end_version is None:
                        yield end.result
                        return
                    if not live and _reached_end(outcome, last):
                        return
                    versioned = await log.next()
            else:
                versioned = await log.next()
            if not versioned.version.is_after(start):
                continue
            last = versioned.version
            if not live and not feature_guard.allows(
                MESSAGE_UPDATE, versioned.event
            ):
                continue
            yield versioned.event
            if _ends_stream(versioned.event, live=live):
                if (
                    outcome.done()
                    and not outcome.cancelled()
                    and outcome.exception() is not None
                ):
                    outcome.result()
                return
            if not live and _reached_end(outcome, last):
                return
    finally:
        outcome.cancel()
        await asyncio.gather(outcome, return_exceptions=True)
        await log.aclose()


def _ends_stream(event: TaskEvent, *, live: bool) -> bool:
    if live:
        return is_final_event(event)
    return is_final_event(event) or (
        isinstance(event, TaskStatusUpdateEvent | Task)
        and event.status.state in INTERRUPTED_TASK_STATES
    )


async def _input_outcome(queued: QueuedInput) -> Outcome:
    return Outcome(stream_error=await asyncio.shield(queued.outcome))


def _saved_version(queued: QueuedInput) -> asyncio.Future[TaskVersion]:
    """Resolves once the input is saved; cancelled if it never is."""
    saved_version: asyncio.Future[TaskVersion] = (
        asyncio.get_running_loop().create_future()
    )

    def resolve(saved: asyncio.Future[TaskVersion | None]) -> None:
        if saved_version.done():
            return
        if saved.cancelled() or saved.exception() is not None:
            saved_version.cancel()
            return
        version = saved.result()
        if version is None:
            saved_version.cancel()
        else:
            saved_version.set_result(version)

    queued.saved.add_done_callback(resolve)
    return saved_version


def _ended_before_turn(task_id: str) -> UnsupportedOperationError:
    return UnsupportedOperationError(
        message=f'Task {task_id} ended before this message was processed'
    )


class _UseGuard:
    """Releases an `ActiveTask.try_use()` hold at most once."""

    def __init__(self, active_task: ActiveTask) -> None:
        self.active_task = active_task
        self._held = True

    def take(self) -> bool:
        """Transfers the hold to `ActiveTask.subscribe(..., in_use=True)`."""
        if not self._held:
            return False
        self._held = False
        return True

    def release(self) -> bool:
        """Releases the hold if still owned. Returns True if released now."""
        if not self._held:
            return False
        self._held = False
        self.active_task.stop_using()
        return True


class _GuardedStream(AsyncGenerator[_StreamT, None]):
    """Releases `_UseGuard` on `aclose()` even if iteration never started."""

    def __init__(
        self, guard: _UseGuard, inner: AsyncGenerator[_StreamT, None]
    ) -> None:
        self._guard = guard
        self._inner = inner

    async def asend(self, value: None) -> _StreamT:
        return await self._inner.asend(value)

    async def athrow(
        self,
        typ: Any,
        val: Any = None,
        tb: Any = None,
    ) -> _StreamT:
        if val is None and tb is None:
            return await self._inner.athrow(typ)
        return await self._inner.athrow(typ, val, tb)

    async def aclose(self) -> None:
        try:
            await self._inner.aclose()
        finally:
            if self._guard.release():
                await self._guard.active_task.release_if_idle()


class _LogReader:
    """Reads a log subscription while waiting for other results."""

    def __init__(
        self, subscription: AsyncGenerator[VersionedEvent, None]
    ) -> None:
        self._subscription = subscription
        self._held: list[VersionedEvent] = []
        self._pending: asyncio.Future | None = None

    async def hold_until(
        self, signal: Awaitable[TaskVersion], outcome: asyncio.Future
    ) -> TaskVersion | None:
        """Holds events back until `signal` resolves, or the item is done.

        Returns `signal`'s value, or None if it never resolved.
        """
        signal_task = asyncio.ensure_future(signal)
        try:
            while not signal_task.done() and not outcome.done():
                await asyncio.wait(
                    {self._read(), signal_task, outcome},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                self._collect()
            if signal_task.done() and not signal_task.cancelled():
                return signal_task.result()
            return None
        finally:
            signal_task.cancel()
            await asyncio.gather(signal_task, return_exceptions=True)

    async def next_or(self, outcome: asyncio.Future) -> VersionedEvent | None:
        """Returns the next event, or None once `outcome` is done first."""
        while not self._held:
            if outcome.done():
                return None
            await asyncio.wait(
                {self._read(), outcome}, return_when=asyncio.FIRST_COMPLETED
            )
            self._collect()
        return self._held.pop(0)

    async def next(self) -> VersionedEvent:
        """Returns the next event."""
        if not self._held:
            await self._read()
            self._collect()
        return self._held.pop(0)

    def drop_through(self, version: TaskVersion) -> None:
        """Drops the held events up to and including `version`."""
        self._held = [e for e in self._held if e.version.is_after(version)]

    def _read(self) -> asyncio.Future:
        if self._pending is None:
            self._pending = asyncio.ensure_future(anext(self._subscription))
        return self._pending

    def _collect(self) -> None:
        if self._pending is not None and self._pending.done():
            try:
                self._held.append(self._pending.result())
            except StopAsyncIteration:
                raise InternalError(
                    message='The task event stream ended early'
                ) from None
            finally:
                self._pending = None

    async def aclose(self) -> None:
        if self._pending is not None:
            self._pending.cancel()
            await asyncio.gather(self._pending, return_exceptions=True)
        await self._subscription.aclose()


class _Worker:
    """Lets the work queue run items on a `DefaultRequestHandler`."""

    def __init__(self, handler: DefaultRequestHandler) -> None:
        self._handler = handler

    async def handle(self, item: WorkItem, claim: TaskClaim) -> Admission:
        return await self._handler._handle(item, claim)  # noqa: SLF001

    async def recover(
        self, task_id: str, context: ServerCallContext, reason: str
    ) -> None:
        await self._handler._recover(task_id, context, reason)  # noqa: SLF001
