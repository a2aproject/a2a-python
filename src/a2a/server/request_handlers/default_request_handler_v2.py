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
from a2a.server._feature_rules import (
    MESSAGE_UPDATE,
    OPEN_STREAM,
    server_feature_guard,
)
from a2a.server.agent_execution import (
    AgentExecutor,
    RequestContext,
    RequestContextBuilder,
    SimpleRequestContextBuilder,
)
from a2a.server.agent_execution.active_task import (
    ActiveTaskReleasedError,
    QueuedBehindTurnError,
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
from a2a.server.cluster.event_stream import (
    VersionedEvent,
    _stream_accepts_context,
)
from a2a.server.cluster.recovery import fail_task
from a2a.server.cluster.task_store import (
    ConcurrentTaskModificationError,
    LegacyTaskStoreAdapter,
    StoredTask,
    VersionedTaskStore,
)
from a2a.server.cluster.version import TaskVersion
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
    _refuse_unsupported_send_fields,
    validate,
    validate_request_params,
)
from a2a.server.tasks.push_notification_config_store import (
    normalize_push_notification_config,
)
from a2a.server.tasks.push_notification_sender import send_push_notification
from a2a.server.tasks.task_change_notifier import TaskChangeNotifier
from a2a.server.tasks.task_manager import (
    _cleaned_for,
    _record_status_change,
)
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
    TaskStatus,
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
    is_final_event,
    validate_history_length,
    validate_page_size,
    validate_supported_send_fields,
)
from a2a.utils.telemetry import SpanKind, trace_class


if TYPE_CHECKING:
    from collections.abc import (
        AsyncIterator,
        Awaitable,
        Callable,
        Coroutine,
    )

    from a2a.plugins.manager import PluginManager
    from a2a.server.agent_execution.active_task import ActiveTask
    from a2a.server.cluster.event_stream import TaskEventStream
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


@trace_class(kind=SpanKind.SERVER)
class DefaultRequestHandlerV2(RequestHandler):
    """Default request handler for all incoming requests.

    The ``queue_manager`` parameter is accepted for signature compatibility
    with `DefaultRequestHandler` but is not used. Passing a non-``None`` value
    emits a `DeprecationWarning` and logs a warning.

    ``interrupted_task_timeout`` is deprecated and ignored: idle tasks are now
    released immediately once no turn or subscriber holds them, and a follow-up
    resumes the task from the store. ``None`` (default) emits no warning; a
    positive value emits a `DeprecationWarning` and logs a warning; a value
    ``<= 0`` still raises `ValueError`.

    ``work_queue`` decides which replica runs a task and delivers every
    message and cancel for it there. The default, `InMemoryWorkQueue`, runs
    everything in this process. Several replicas sharing a
    `VersionedTaskStore` and an ``event_stream`` need a `WorkQueue` that all
    of them share, or two replicas can run the same task at once.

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
        work_queue: WorkQueue | None = None,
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
                'is not used, so custom or distributed QueueManager '
                'implementations are ignored. For several replicas, pass a '
                'shared event_stream and work_queue instead.'
            )
            warnings.warn(message, DeprecationWarning, stacklevel=2)
            logger.warning(message)
        if interrupted_task_timeout is not None:
            message = (
                'interrupted_task_timeout is deprecated and ignored in '
                'DefaultRequestHandlerV2: idle tasks are now released '
                'immediately once no turn or subscriber holds them.'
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
        if (
            work_queue is not None
            and not isinstance(work_queue, InMemoryWorkQueue)
            and event_stream is None
        ):
            raise ValueError(
                'A shared work_queue requires an event_stream for cross-replica '
                'streaming and fencing'
            )
        if isinstance(task_store, VersionedTaskStore) and event_stream is None:
            message = (
                'A VersionedTaskStore was configured without an event_stream, '
                'so cross-replica streaming is disabled'
            )
            warnings.warn(message, stacklevel=2)
            logger.warning(message)
        elif (
            isinstance(task_store, VersionedTaskStore)
            and event_stream is not None
            and work_queue is None
        ):
            message = (
                'A VersionedTaskStore and event_stream were configured '
                'without a shared work_queue; single-replica InMemoryWorkQueue '
                'will be used, which is unsafe across multiple replicas.'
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
        # Require exact True (keeps mocks off); default False for duck-typed/stub executors.
        live_input = (
            getattr(agent_executor, 'supports_live_input', False) is True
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
            plugins=self._plugins,
            change_notifier=self._change_notifier,
            live_input=live_input,
        )
        self._task_streams = TaskStreams(
            self._active_task_registry,
            self._versioned_store,
            self._event_stream,
        )
        self._background_tasks = set()
        self._prepared_contexts: dict[int, RequestContext] = {}
        self._uses_default_work_queue = work_queue is None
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
        return await self._submit_work(item)

    async def _submit_work(
        self, item: WorkItem, prepared: RequestContext | None = None
    ) -> Admission:
        """Submits `item`; a new task's turn runs with `prepared`, if given.

        `prepared` is the `RequestContext` that `_validate_send_request`
        returned for the same request.
        """
        if prepared is None:
            return await self._work_queue.submit(item)
        self._prepared_contexts[id(item.request)] = prepared
        try:
            return await self._work_queue.submit(item)
        finally:
            self._prepared_contexts.pop(id(item.request), None)

    async def _reject_unsafe_push_url(self, url: str) -> None:
        """Apply the configured push-URL policy, if any."""
        if self._push_url_validator is None:
            return
        if not await self._push_url_validator(url):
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
            self._versioned_store,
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
        # Owner-scoped read of the current state
        stored = await self._versioned_store.get(params.id, context)
        if stored is None:
            raise TaskNotFoundError
        # Terminal tasks, including already cancelled ones, are not cancelable.
        if stored.task.status.state in TERMINAL_TASK_STATES:
            raise TaskNotCancelableError

        # Default queue with a shared event stream (no shared WorkQueue):
        # if this replica has a turn running or queued, cancel locally;
        # if the task is parked in an interrupted state, also cancel locally so
        # AgentExecutor.cancel() runs; otherwise another replica is running it,
        # so cancel via the store's locking update() to win against a busy
        # writer without running AgentExecutor.cancel() on the wrong replica.
        if (
            self._event_stream is not None
            and self._uses_default_work_queue
            and stored.task.status.state not in INTERRUPTED_TASK_STATES
        ):
            local = await self._active_task_registry.get(params.id)
            if local is None or not local.has_active_turn:
                return await self._cancel_remote(params.id, context)

        admission = await self._work_queue.submit(
            WorkItem(task_id=params.id, request=params, call_context=context)
        )
        outcome = await cast('Awaitable[Outcome]', admission.outcome)
        return cast('Task', outcome.result)

    async def _handle(self, item: WorkItem, claim: TaskClaim) -> Admission:
        """Runs one work item on the replica that owns its task.

        Returns once the item is queued on its `ActiveTask`, so an item
        handled later cannot overtake it.
        """
        loop = asyncio.get_running_loop()
        queued: asyncio.Future[None] = loop.create_future()
        if isinstance(item.request, CancelTaskRequest):
            try:
                active_task = await self._active_task_registry.get_or_create(
                    item.task_id,
                    call_context=item.call_context,
                    claim=claim,
                    in_use=True,
                )
            except UnsupportedOperationError as e:
                raise TaskNotCancelableError from e
            except ClaimLostError as e:
                raise InternalError(
                    message='Task ownership was lost during cancellation'
                ) from e
            guard = _UseGuard(active_task)
            return Admission(
                outcome=await self._admit(
                    self._cancel(active_task, item, guard, queued),
                    guard,
                    queued,
                )
            )
        try:
            active_task, request_context, saved = await self._activate(
                item, claim
            )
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
            started: list[TaskVersion] = []
            try:
                subscription: AsyncGenerator[Any, None] = (
                    await active_task.attach_follow(
                        request=request_context, in_use=guard.take()
                    )
                    if item.live
                    else await active_task.attach(
                        request=request_context,
                        include_initial_task=False,
                        in_use=guard.take(),
                        on_turn_start=started.append,
                        context=item.call_context,
                        follow_task=True,
                    )
                )
            except BaseException as e:
                guard.release()
                await active_task.release_if_idle()
                if isinstance(e, ClaimLostError):
                    raise InternalError(
                        message='Task ownership was lost during execution'
                    ) from e
                raise
            inner: AsyncGenerator[Any, None] = (
                self._live_events(
                    active_task, request_context, guard, subscription
                )
                if item.live
                else self._send_events(
                    active_task,
                    request_context,
                    item.request,
                    guard,
                    subscription,
                    started,
                )
            )
            return Admission(events=_GuardedStream(guard, inner, subscription))
        if not item.streaming:
            return Admission(
                outcome=await self._admit(
                    self._send_outcome(
                        active_task, request_context, item, guard, queued, saved
                    ),
                    guard,
                    queued,
                )
            )
        turn_start = loop.create_future()
        return Admission(
            outcome=await self._admit(
                self._stream_bounds(
                    active_task,
                    request_context,
                    item.call_context,
                    turn_start,
                    guard,
                    queued,
                ),
                guard,
                queued,
            ),
            turn_start=turn_start,
        )

    async def _admit(
        self,
        coro: Coroutine[Any, Any, Outcome],
        guard: _UseGuard,
        queued: asyncio.Future[None],
    ) -> asyncio.Task:
        """Runs `coro` in the background once it has queued its item.

        Returns when `coro` resolves `queued` or ends, whichever is first; an
        error stays in the returned task, which is the item's outcome.
        """
        task = self._as_future(coro, guard)
        try:
            await asyncio.wait(
                {task, queued}, return_when=asyncio.FIRST_COMPLETED
            )
        except BaseException:
            task.cancel()
            raise
        return task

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
            try:
                subscription = await active_task.attach_follow(
                    opening=queued, in_use=guard.take()
                )
            except BaseException as e:
                queued.drop('CANCELLED', 'The input was not taken')
                guard.release()
                await active_task.release_if_idle()
                if isinstance(e, ClaimLostError):
                    raise InternalError(
                        message='Task ownership was lost during execution'
                    ) from e
                raise
            return Admission(
                events=_GuardedStream(
                    guard,
                    self._live_events(
                        active_task, request_context, guard, subscription
                    ),
                    subscription,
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
        self,
        active_task: ActiveTask,
        item: WorkItem,
        guard: _UseGuard,
        queued: asyncio.Future[None],
    ) -> Outcome:
        request = cast('CancelTaskRequest', item.request)
        # `ActiveTask.cancel()` waits for the task's lock before it first
        # suspends, ahead of any send attached later; `_handle` resumes only
        # after this step.
        queued.set_result(None)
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

    async def _cancel_remote(
        self, task_id: str, context: ServerCallContext
    ) -> Task:
        """Writes CANCELED for a task this replica does not run.

        Used when no shared `WorkQueue` is configured to forward the cancel to
        the owning replica. The cancel is applied to the task as stored at
        write time through the store's locking `update()`, so it wins against
        a busy writer, never overwrites a change it has not seen, and takes
        the next generation (or 0 when generation tracking is disabled). The
        replica running the task sees the new version on its next save and
        stops.
        """
        written: list[tuple[TaskState, TaskStatusUpdateEvent]] = []

        def cancel(current: Task) -> TaskStatusUpdateEvent | None:
            written.clear()
            if current.status.state in TERMINAL_TASK_STATES:
                return None
            from_state = current.status.state
            if current.status.HasField('message'):
                current.history.append(current.status.message)
            status = TaskStatus(state=TaskState.TASK_STATE_CANCELED)
            generation, ts = _record_status_change(
                current,
                status,
                tracks_generations=self._versioned_store.tracks_generations,
                tracks_timeline=self._versioned_store.tracks_timeline,
            )
            event = TaskStatusUpdateEvent(
                task_id=task_id,
                context_id=current.context_id,
                status=current.status,
                generation=generation,
                timestamp=ts,
            )
            written.append((from_state, event))
            return event

        try:
            stored = await self._versioned_store.update(
                task_id, cancel, context=context
            )
        except ConcurrentTaskModificationError as e:
            raise InternalError(
                message=(
                    f'Task {task_id} could not be cancelled due to concurrent '
                    'modifications'
                )
            ) from e
        if stored is None:
            raise TaskNotFoundError
        if not written:
            local = await self._active_task_registry.get(task_id)
            if local is not None:
                await local.finish_from_remote(stored.task, stored.task)
            if stored.task.status.state == TaskState.TASK_STATE_CANCELED:
                return stored.task
            raise TaskNotCancelableError
        from_state, event = written[0]
        await self._publish_remote_write(stored, from_state, event, context)
        local = await self._active_task_registry.get(task_id)
        if local is not None:
            await local.finish_from_remote(event, stored.task)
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

    async def validate_send_request(
        self,
        params: SendMessageRequest,
        call_context: ServerCallContext,
        *,
        strict_push_config: bool = False,
    ) -> str:
        """Checks a send request and returns the ID of the task it targets.

        For a new task, `params` is left as the routing request: an empty
        `message.task_id` and the generated `message.context_id`.
        """
        task_id, _ = await self._validate_send_request(
            params, call_context, strict_push_config=strict_push_config
        )
        return task_id

    async def _validate_send_request(
        self,
        params: SendMessageRequest,
        call_context: ServerCallContext,
        *,
        strict_push_config: bool = False,
        live: bool = False,
    ) -> tuple[str, RequestContext | None]:
        """Like `validate_send_request`, also returning a new task's context.

        Pass the context to `_submit_work` with the same `params` object so
        the agent sees it; it is `None` for an existing task. With `live`,
        also rejects live input this replica cannot deliver to the task.
        """
        # The context built for a new task refers to the request it was
        # built from, which must keep the generated `message.task_id`.
        checked = SendMessageRequest()
        checked.CopyFrom(params)
        task_id, prepared, wire_request, _ = await self._validate_send(
            checked,
            call_context,
            strict_push_config=strict_push_config,
            live=live,
        )
        params.CopyFrom(wire_request)
        return task_id, prepared

    async def _validate_send(
        self,
        params: SendMessageRequest,
        call_context: ServerCallContext,
        *,
        strict_push_config: bool = False,
        live: bool = False,
    ) -> tuple[str, RequestContext | None, SendMessageRequest, TaskVersion]:
        """Checks a send request and returns its task ID and routing payload.

        Also returns the version of the task read here (`TaskVersion.MISSING`
        for a new task), so a forwarded stream reads the log from before the
        owner could write.

        A new task builds its `RequestContext` here, on the replica that
        received the request, so the queue can route it before any agent runs.
        The returned routing request keeps `message.task_id` empty for a new
        task (so `_activate` distinguishes new tasks from follow-ups) while
        carrying the generated `context_id` in case the item is forwarded.
        """
        validate_history_length(params.configuration)
        validate_supported_send_fields(params)
        if strict_push_config and (
            params.configuration.HasField('task_push_notification_config')
            and (
                not self._agent_card.capabilities.push_notifications
                or self._push_config_store is None
            )
        ):
            raise PushNotificationNotSupportedError(
                message='Push notifications are not supported by the agent'
            )
        if self._validate_input_modes:
            validate_input_modes(params.message, self._agent_card)
        if self._validate_required_extensions:
            validate_required_extensions(
                call_context.requested_extensions, self._agent_card
            )

        task_id = params.message.task_id
        if task_id:
            stored = await self._versioned_store.get(task_id, call_context)
            if stored is None:
                raise TaskNotFoundError(f'Task {task_id} not found')
            task = stored.task
            # Agents must reject a message whose contextId differs from that
            # of the task it names.
            context_id = params.message.context_id
            if context_id and task.context_id != context_id:
                raise InvalidParamsError(
                    message=(
                        f'Context {context_id} does not match '
                        f'context {task.context_id} of task {task_id}'
                    )
                )
            # Agents must infer the contextId from the task when the message
            # names only a taskId.
            params.message.context_id = task.context_id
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
            await self._reject_unsafe_send_push_url(params)
            if task.status.state in TERMINAL_TASK_STATES:
                raise UnsupportedOperationError(
                    message=f'Task {task_id} is in terminal state: '
                    f'{TaskState.Name(task.status.state)}'
                )
            if live and await self._runs_on_another_replica(
                task_id, task.status.state
            ):
                raise UnsupportedOperationError(
                    message=(
                        f'Task {task_id} is running on another replica; live '
                        'sessions across replicas need a shared work queue '
                        'such as DatabaseWorkQueue'
                    )
                )
            return task_id, None, params, stored.version

        request_context = await self._request_context_builder.build(
            params=params,
            task_id=None,
            context_id=params.message.context_id or None,
            # We will get the task when we have to process the request to avoid concurrent read/write issues.
            task=None,
            context=call_context,
        )
        await self._reject_unsafe_send_push_url(params)
        new_task_id = cast('str', request_context.task_id)
        # Keep `message.task_id` empty on the queued copy so `_activate`
        # distinguishes new tasks from follow-ups, while carrying the generated
        # `context_id` so a remote owner does not regenerate it.
        wire_request = SendMessageRequest()
        wire_request.CopyFrom(params)
        wire_request.message.task_id = ''
        if (
            isinstance(request_context.context_id, str)
            and request_context.context_id
        ):
            wire_request.message.context_id = request_context.context_id
        return new_task_id, request_context, wire_request, TaskVersion.MISSING

    async def _runs_on_another_replica(
        self, task_id: str, state: TaskState
    ) -> bool:
        """Whether another replica runs the task, with no queue shared with it.

        Uses the test of `on_cancel_task`: with the default queue and a shared
        event stream, a working task with no turn here runs elsewhere.
        """
        if (
            self._event_stream is None
            or not self._uses_default_work_queue
            or state
            not in (
                TaskState.TASK_STATE_WORKING,
                TaskState.TASK_STATE_SUBMITTED,
            )
        ):
            return False
        local = await self._active_task_registry.get(task_id)
        return local is None or not local.has_active_turn

    async def _reject_unsafe_send_push_url(
        self, params: SendMessageRequest
    ) -> None:
        """Applies the push-URL policy to the config of a send, if any."""
        if self._push_config_store and params.configuration.HasField(
            'task_push_notification_config'
        ):
            await self._reject_unsafe_push_url(
                params.configuration.task_push_notification_config.url
            )

    async def _activate(
        self, item: WorkItem, claim: TaskClaim
    ) -> tuple[ActiveTask, RequestContext, Task | None]:
        """Builds the turn's request context and the task's `ActiveTask`.

        Also returns a copy of the task as saved with a follow-up message,
        or None when no message was saved here.
        """
        params = cast('SendMessageRequest', item.request)
        is_followup = bool(params.message.task_id)
        request_context = (
            self._prepared_contexts.pop(id(params), None)
            if not item.forwarded
            else None
        )
        if request_context is None:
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
            in_use=True,
        )

        saved: Task | None = None
        try:
            if is_followup and not item.live:
                # A follow-up is saved before its turn starts, so the
                # precondition and the terminal check see the task as it is now,
                # and a rejected message changes nothing. ifGenerationMatch is
                # ignored for a new task. Live inputs are checked and saved
                # atomically by EventConsumer._save_client_message (so declined
                # inputs never mutate task history or generation).
                config = params.configuration
                saved = Task()
                saved.CopyFrom(
                    await active_task.append_client_message(
                        params.message,
                        config.if_generation_match
                        if config.HasField('if_generation_match')
                        else None,
                        item.call_context,
                    )
                )

            if (
                not item.live
                and self._push_config_store is not None
                and params.configuration.HasField(
                    'task_push_notification_config'
                )
            ):
                # Saved after append so a rejected follow-up leaves push
                # configs untouched. The two stores are not atomic: if
                # saving the push config fails, the follow-up is already
                # part of the task, no turn starts, and the caller gets
                # the error.
                await self._push_config_store.set_info(
                    item.task_id,
                    params.configuration.task_push_notification_config,
                    item.call_context,
                )
        except BaseException:
            active_task.stop_using()
            await active_task.release_if_idle()
            raise

        return active_task, request_context, saved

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
    @_refuse_unsupported_send_fields
    @validate_request_params
    async def on_message_send(  # noqa: D102
        self,
        params: SendMessageRequest,
        context: ServerCallContext,
    ) -> Message | Task:
        task_id, prepared, wire_request, _ = await self._validate_send(
            params, context
        )
        if prepared is not None:
            self._prepared_contexts[id(wire_request)] = prepared
        try:
            admission = await self._work_queue.submit(
                WorkItem(
                    task_id=task_id,
                    request=wire_request,
                    call_context=context,
                )
            )
        finally:
            if prepared is not None:
                self._prepared_contexts.pop(id(wire_request), None)
        outcome = await cast('Awaitable[Outcome]', admission.outcome)
        return cast('Message | Task', outcome.result)

    async def _send_outcome(  # noqa: PLR0912, PLR0913
        self,
        active_task: ActiveTask,
        request_context: RequestContext,
        item: WorkItem,
        guard: _UseGuard,
        queued: asyncio.Future[None],
        saved: Task | None = None,
    ) -> Outcome:
        """Runs a unary send on the owner and returns its result.

        With `returnImmediately`, a follow-up whose turn waits behind another
        turn returns `saved`, the task as saved with its message.
        """
        params = cast('SendMessageRequest', item.request)
        task_id = item.task_id
        result: Message | Task | None = None
        started: list[TaskVersion] = []
        ended: list[TaskVersion] = []

        try:
            events = await active_task.attach(
                request=request_context,
                include_initial_task=False,
                replace_status_update_with_task=True,
                in_use=guard.take(),
                on_turn_start=started.append,
                on_turn_end=ended.append,
                context=item.call_context,
                queue_behind_turn=(
                    saved is not None
                    and params.configuration.return_immediately
                ),
            )
            queued.set_result(None)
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
        except QueuedBehindTurnError:
            queued.set_result(None)
            return Outcome(
                result=apply_history_length(
                    cast('Task', saved), params.configuration
                )
            )
        except ClaimLostError as e:
            raise InternalError(
                message='Task ownership was lost during execution'
            ) from e
        finally:
            if guard.release():
                await active_task.release_if_idle()

        if not started:
            result = await self._ended_task(task_id, item.call_context)
        elif result is None:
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

    async def _ended_task(
        self, task_id: str, call_context: ServerCallContext
    ) -> Task:
        """Returns the task that ended before a unary send's turn ran.

        The message was saved before the task ended, so the caller gets the
        task in its final state.
        """
        stored = await self._versioned_store.get(task_id, call_context)
        if (
            stored is None
            or stored.task.status.state not in TERMINAL_TASK_STATES
        ):
            raise _ended_before_turn(task_id)
        return stored.task

    async def _stream_bounds(  # noqa: PLR0913
        self,
        active_task: ActiveTask,
        request_context: RequestContext,
        call_context: ServerCallContext,
        turn_start: asyncio.Future[TaskVersion],
        guard: _UseGuard,
        queued: asyncio.Future[None],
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
            events = await active_task.attach(
                request=request_context,
                include_initial_task=False,
                in_use=guard.take(),
                on_turn_start=started,
                on_turn_end=end_versions.append,
                context=call_context,
            )
            queued.set_result(None)
            async with aclosing(events):
                async for event in events:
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
    @_refuse_unsupported_send_fields
    @validate_request_params
    @validate(
        lambda self: self._agent_card.capabilities.streaming,
        'Streaming is not supported by the agent',
    )
    async def on_message_send_stream(  # noqa: D102
        self,
        params: SendMessageRequest,
        context: ServerCallContext,
    ) -> AsyncGenerator[TaskEvent, None]:
        (
            task_id,
            prepared,
            wire_request,
            snapshot_version,
        ) = await self._validate_send(params, context)
        if prepared is not None:
            self._prepared_contexts[id(wire_request)] = prepared
        try:
            admission = await self._work_queue.submit(
                WorkItem(
                    task_id=task_id,
                    request=wire_request,
                    call_context=context,
                    streaming=True,
                )
            )
        finally:
            if prepared is not None:
                self._prepared_contexts.pop(id(wire_request), None)
        if admission.events is not None:
            async with aclosing(admission.events) as events:
                async for event in events:
                    yield event
            return

        async for event in self._forwarded_events(
            task_id, snapshot_version, admission, params, context
        ):
            yield event

    async def _send_events(  # noqa: PLR0913
        self,
        active_task: ActiveTask,
        request_context: RequestContext,
        params: SendMessageRequest,
        guard: _UseGuard,
        subscription: AsyncGenerator[TaskEvent, None],
        started: list[TaskVersion],
    ) -> AsyncGenerator[TaskEvent, None]:
        """Streams the turn of `subscription`, attached by `_handle`."""
        task_id = cast('str', request_context.task_id)

        produced_event = False
        try:
            async with aclosing(subscription):
                async for event in subscription:
                    produced_event = True
                    # Do NOT break here as we rely on AgentExecutor to yield
                    # control. ActiveTask consumer (see active_task.py)
                    # validates the event stream and raises
                    # InvalidAgentResponseError on misbehaving agents:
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
        subscription: AsyncGenerator[TaskEvent, None],
    ) -> AsyncGenerator[TaskEvent, None]:
        """Streams a live stream on its owner, attached by `_handle`."""
        task_id = cast('str', request_context.task_id)
        opened = False
        try:
            async with aclosing(subscription) as events:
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

    async def on_send_live_input(
        self,
        params: StreamRequest,
        context: ServerCallContext,
    ) -> Task:
        """Serves one follow-up call; see `LiveStreamHandler.send_input`."""
        return await LiveStreamHandler(self, context).send_input(params)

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
        await self._initialize_builtin_store()
        subscription = self._task_streams.subscribe_raw(
            task_id, TaskVersion.MISSING, context
        )
        async with aclosing(
            _turn_events(subscription, admission, context=context, live=True)
        ) as events:
            async for raw_event in events:
                event = _cleaned_for(raw_event, self._versioned_store)
                if isinstance(event, Task):
                    self._validate_task_id_match(task_id, event.id)
                    yield apply_history_length(event, params.configuration)
                else:
                    yield event

    async def _initialize_builtin_store(self) -> None:
        """Initializes the handler's store if it is a built-in lazy store.

        A new task is forwarded to its owner without a store read, so on a
        fresh replica the database stores may not know yet whether the table
        tracks generations and timelines. Only the SDK's own database stores
        are initialized (after unwrapping the SDK's adapters); a store of any
        other type is left as it is.
        """
        try:
            from a2a.server.cluster.database_task_store import (  # noqa: PLC0415
                VersionedDatabaseTaskStore,
            )
            from a2a.server.tasks.database_task_store import (  # noqa: PLC0415
                DatabaseTaskStore,
            )
        except ImportError:
            return
        from a2a.server.tasks.copying_task_store import (  # noqa: PLC0415
            CopyingTaskStoreAdapter,
        )
        from a2a.server.tasks.inmemory_task_store import (  # noqa: PLC0415
            InMemoryTaskStore,
        )

        store: object = self._versioned_store
        while True:
            if isinstance(store, LegacyTaskStoreAdapter):
                store = store.store
            elif isinstance(store, CopyingTaskStoreAdapter | InMemoryTaskStore):
                store = store._store  # noqa: SLF001
            else:
                break
        if isinstance(store, DatabaseTaskStore | VersionedDatabaseTaskStore):
            await store.initialize()

    async def _forwarded_events(
        self,
        task_id: str,
        snapshot_version: TaskVersion,
        admission: Admission,
        params: SendMessageRequest,
        context: ServerCallContext,
    ) -> AsyncGenerator[TaskEvent, None]:
        """Streams a turn that runs on another replica.

        The log is read from the version seen before the item was submitted,
        so nothing the owner writes is missed. Events of turns queued before
        this one are skipped once the owner reports where this turn starts.
        """
        if self._event_stream is None:
            raise UnsupportedOperationError(
                message='Streaming a task run by another replica needs an '
                'event_stream'
            )
        await self._initialize_builtin_store()
        subscription = self._stream_subscribe(
            self._event_stream, task_id, snapshot_version, context
        )
        async with aclosing(
            _turn_events(
                subscription,
                admission,
                context=context,
            )
        ) as events:
            async for raw_event in events:
                event = _cleaned_for(raw_event, self._versioned_store)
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
    async def on_subscribe_to_task(  # noqa: D102, PLR0912
        self,
        params: SubscribeToTaskRequest,
        context: ServerCallContext,
    ) -> AsyncGenerator[TaskEvent, None]:
        task_id = params.id
        # A terminal task cannot be resubscribed to (nothing further to stream),
        # including when `last_seen_generation` is set; a resuming client reads
        # the final state with `GetTask`.
        task, snapshot_version = await self._reload_non_terminal_task(
            task_id, context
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
                    context=context,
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
                task_id, call_context=context, in_use=True
            )
            async for event in self._subscribe_with_guard(active, context):
                yield event
            return

        # Shared-stream mode. Fast path: this replica runs the agent -> tap it.
        local = await self._active_task_registry.get(task_id)
        if local is not None and local.try_use():
            yielded_any = False
            try:
                async for event in self._subscribe_with_guard(local, context):
                    yielded_any = True
                    yield event
            except (ActiveTaskReleasedError, UnsupportedOperationError):
                if yielded_any:
                    raise
                task, snapshot_version = await self._reload_non_terminal_task(
                    task_id, context
                )
            else:
                return

        # Not running here: serve the snapshot and tail the remote stream.
        async for event in self._subscribe_remote(
            task_id, task, snapshot_version, stream, context
        ):
            yield event

    async def _subscribe_with_guard(
        self, active_task: ActiveTask, context: ServerCallContext
    ) -> AsyncGenerator[TaskEvent, None]:
        guard = _UseGuard(active_task)
        try:
            async for event in active_task.subscribe(
                include_initial_task=True,
                in_use=guard.take(),
                context=context,
            ):
                yield event
        finally:
            if guard.release():
                await active_task.release_if_idle()

    async def _reload_non_terminal_task(
        self, task_id: str, context: ServerCallContext
    ) -> tuple[Task, TaskVersion]:
        stored = await self._versioned_store.get(task_id, context)
        if stored is None:
            raise TaskNotFoundError
        if stored.task.status.state in TERMINAL_TASK_STATES:
            raise UnsupportedOperationError(
                message=f'Task {task_id} is in terminal state: '
                f'{TaskState.Name(stored.task.status.state)}'
            )
        return stored.task, stored.version

    async def _subscribe_remote(
        self,
        task_id: str,
        task: Task,
        snapshot_version: TaskVersion,
        stream: TaskEventStream,
        context: ServerCallContext,
    ) -> AsyncGenerator[TaskEvent, None]:
        """Serves a resubscription for a task running on another replica."""
        yield task
        subscription_gen = self._stream_subscribe(
            stream, task_id, snapshot_version, context
        )
        async for event in self._tail_events(
            subscription_gen,
            after=snapshot_version,
            current_generation=task.generation,
            context=context,
        ):
            yield event

    async def _tail_events(
        self,
        subscription: AsyncGenerator[VersionedEvent, None],
        *,
        current_generation: int,
        context: ServerCallContext,
        after: TaskVersion | None = None,
    ) -> AsyncGenerator[TaskEvent, None]:
        """Yields events from the shared stream until the task stops.

        The stream ends on a Message, or on a status in a terminal or
        interrupted state; for a caller on protocol 1.1 or later, only on a
        terminal state (A2A 1.1 section 3.1.2). When replaying by generation
        (`after` is `None`), an interrupted state with a positive generation
        that the task had already moved past when the subscription started
        is part of the replay and does not end it.

        Payloads newer than the client's protocol version in `context` are
        withheld.
        """
        feature_guard = server_feature_guard(context)
        open_stream = feature_guard.allows(OPEN_STREAM, None)
        async with aclosing(subscription):
            async for versioned in subscription:
                if after is not None and not versioned.version.is_after(after):
                    continue
                if not feature_guard.allows(MESSAGE_UPDATE, versioned.event):
                    continue
                event = _cleaned_for(versioned.event, self._versioned_store)
                yield event
                if isinstance(event, Message):
                    return
                if isinstance(event, TaskStatusUpdateEvent | Task):
                    state = event.status.state
                    if state in TERMINAL_TASK_STATES or (
                        not open_stream
                        and state in INTERRUPTED_TASK_STATES
                        and (
                            after is not None
                            or event.generation == 0
                            or event.generation >= current_generation
                        )
                    ):
                        return

    def _stream_subscribe(
        self,
        stream: TaskEventStream,
        task_id: str,
        after: TaskVersion,
        context: ServerCallContext,
    ) -> AsyncGenerator[VersionedEvent, None]:
        if _stream_accepts_context(stream, 'subscribe'):
            # TODO(ISSUE #1374): remove this check once ServerCallContext is a required parameter on TaskEventStream.
            return stream.subscribe(
                task_id,
                after=after,
                context=context,  # ty:ignore[unknown-argument]
            )
        return stream.subscribe(task_id, after=after)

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


def _outcome_end_version(
    outcome: asyncio.Future[Outcome],
) -> TaskVersion | None:
    if (
        not outcome.done()
        or outcome.cancelled()
        or outcome.exception() is not None
    ):
        return None
    return outcome.result().end_version


def _reached_end(outcome: asyncio.Future[Outcome], last: TaskVersion) -> bool:
    end_version = _outcome_end_version(outcome)
    return end_version is not None and (
        end_version == last or not end_version.is_after(last)
    )


def _past_end(outcome: asyncio.Future[Outcome], version: TaskVersion) -> bool:
    end_version = _outcome_end_version(outcome)
    return (
        end_version is not None
        and version != end_version
        and version.is_after(end_version)
    )


def _is_failed(event: TaskEvent) -> bool:
    return (
        isinstance(event, TaskStatusUpdateEvent | Task)
        and event.status.state == TaskState.TASK_STATE_FAILED
    )


async def _turn_events(  # noqa: PLR0912, PLR0915
    subscription: AsyncGenerator[VersionedEvent, None],
    admission: Admission,
    *,
    context: ServerCallContext,
    live: bool = False,
) -> AsyncGenerator[TaskEvent, None]:
    """Yields the log events of a turn (or full live task) on another replica.

    Nothing is yielded until the owner reports where the turn starts: until
    then the log holds turns queued before this one. Events are then passed
    on as they arrive, up to the version where the turn ended. A turn that
    did not end on its own, e.g. because it was cancelled, is read up to a
    final or interrupted state.

    Log entries carry no turn identifier. A turn that ends in a non-final,
    non-interrupted state (e.g. WORKING) cannot tell its own events from
    those of the next turn until the owner reports `end_version`: an event
    of the next turn read before that report is passed on. Once the end is
    known, nothing past it is yielded.

    When `live=False`, withholds payloads newer than the client's protocol
    version in `context`. When `live=True`, keeps
    the same subscription open across turns until a terminal event or
    direct `Message`, passing `TaskMessageUpdateEvent` on, so no mid-stream
    `Task` snapshot is duplicated and no events between turns are dropped.
    A caller on protocol 1.1 or later gets the stream end of `live=True`
    (A2A 1.1 section 3.1.2) with the payloads of `live=False`.
    """
    feature_guard = server_feature_guard(context)
    # Whether the stream ends at a terminal event, not at the turn's end.
    open_stream = live or feature_guard.allows(OPEN_STREAM, None)
    log = _LogReader(subscription)
    outcome: asyncio.Future[Outcome] = asyncio.ensure_future(
        cast('Awaitable[Outcome]', admission.outcome)
    )
    try:
        start = await log.hold_until(
            cast('Awaitable[TaskVersion]', admission.turn_start), outcome
        )
        if start is None:
            # The turn ended before its start was reported. Raises if it
            # never started.
            end = await outcome
            if end.start_version is None:
                # The agent replied with a Message, which never reaches the log.
                if end.result is not None:
                    yield end.result
                return
            start = end.start_version
        log.drop_through(start)
        last = start
        while True:
            if not open_stream and _reached_end(outcome, last):
                break
            versioned = await log.next_or(outcome)
            if versioned is None:
                end = outcome.result()
                if end.result is not None and end.end_version is None:
                    # The agent replied with a direct Message after turn_start.
                    yield end.result
                    break
                if not open_stream and _reached_end(outcome, last):
                    break
                versioned = await log.next()
            if not versioned.version.is_after(start):
                # From an earlier turn, read after this turn's start was known.
                continue
            if not open_stream and _past_end(outcome, versioned.version):
                break
            last = versioned.version
            if not live and not feature_guard.allows(
                MESSAGE_UPDATE, versioned.event
            ):
                # Client message updates are not sent on 1.0 streams.
                if _reached_end(outcome, last):
                    break
                continue
            if _is_failed(versioned.event):
                # A FAILED event in the log may be the status written when the
                # agent raised. Wait for `outcome` before yielding so any agent
                # exception reaches the caller even when the event log arrives
                # before the mailbox reply.
                await outcome
                if not open_stream and _past_end(outcome, versioned.version):
                    break
            yield versioned.event
            if _ends_stream(versioned.event, live=open_stream):
                if (
                    outcome.done()
                    and not outcome.cancelled()
                    and outcome.exception() is not None
                ):
                    outcome.result()
                break
            if not open_stream and _reached_end(outcome, last):
                break
    finally:
        outcome.cancel()
        await asyncio.gather(outcome, return_exceptions=True)
        await log.aclose()


def _ends_stream(event: TaskEvent, *, live: bool) -> bool:
    if live:
        return is_final_event(event)
    return _is_final(event)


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


def _is_final(event: TaskEvent) -> bool:
    return isinstance(event, Message) or (
        isinstance(event, TaskStatusUpdateEvent | Task)
        and event.status.state
        in (TERMINAL_TASK_STATES | INTERRUPTED_TASK_STATES)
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
    """Releases `_UseGuard` and closes `subscription` on `aclose()`.

    Both happen even if iteration never started.
    """

    def __init__(
        self,
        guard: _UseGuard,
        inner: AsyncGenerator[_StreamT, None],
        subscription: AsyncGenerator[Any, None] | None = None,
    ) -> None:
        self._guard = guard
        self._inner = inner
        self._subscription = subscription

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
            try:
                await self._inner.aclose()
            finally:
                if self._subscription is not None:
                    await self._subscription.aclose()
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
    """Lets the work queue run items on a `DefaultRequestHandlerV2`."""

    def __init__(self, handler: DefaultRequestHandlerV2) -> None:
        self._handler = handler

    async def handle(self, item: WorkItem, claim: TaskClaim) -> Admission:
        return await self._handler._handle(item, claim)  # noqa: SLF001

    async def recover(
        self, task_id: str, context: ServerCallContext, reason: str
    ) -> None:
        await self._handler._recover(task_id, context, reason)  # noqa: SLF001
