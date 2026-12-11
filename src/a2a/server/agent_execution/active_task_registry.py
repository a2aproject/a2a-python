from __future__ import annotations

import asyncio
import logging
import threading

from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from a2a.plugins.manager import PluginManager
    from a2a.server.agent_execution.agent_executor import AgentExecutor
    from a2a.server.cluster.event_stream import TaskEventStream
    from a2a.server.cluster.work_queue import TaskClaim
    from a2a.server.context import ServerCallContext
    from a2a.server.tasks.push_notification_sender import PushNotificationSender
    from a2a.server.tasks.task_change_notifier import TaskChangeNotifier
    from a2a.server.tasks.task_store import TaskStore
    from a2a.types.a2a_pb2 import Message

from a2a.server.agent_execution.active_task import ActiveTask
from a2a.server.cluster.work_queue import LOCAL_CLAIM, ClaimLostError
from a2a.server.tasks.task_manager import TaskManager
from a2a.utils.errors import TaskNotFoundError


logger = logging.getLogger(__name__)


class ActiveTaskRegistry:
    """A registry for active ActiveTask instances."""

    def __init__(  # noqa: PLR0913
        self,
        agent_executor: AgentExecutor,
        task_store: TaskStore,
        push_sender: PushNotificationSender | None = None,
        event_stream: TaskEventStream | None = None,
        plugins: PluginManager | None = None,
        change_notifier: TaskChangeNotifier | None = None,
        live_input: bool = False,
        allow_artifact_collaboration: bool = True,
    ):
        self._agent_executor = agent_executor
        self._change_notifier = change_notifier
        self._plugins = plugins
        self._task_store = task_store
        self._push_sender = push_sender
        self._event_stream = event_stream
        self._live_input = live_input
        self._allow_artifact_collaboration = allow_artifact_collaboration
        self._active_tasks: dict[str, ActiveTask] = {}
        self._lock = threading.RLock()
        self._cleanup_tasks: set[asyncio.Task[None]] = set()
        self._closed = False

    async def get_or_create(  # noqa: PLR0913
        self,
        task_id: str,
        call_context: ServerCallContext,
        context_id: str | None = None,
        create_task_if_missing: bool = False,
        initial_message: Message | None = None,
        claim: TaskClaim = LOCAL_CLAIM,
    ) -> ActiveTask:
        """Retrieves an existing ActiveTask or creates a new one.

        The ActiveTask is returned in use (see `ActiveTask.try_use`), so it
        is not released while idle before the caller works with it. The
        caller must call `stop_using()` once it has subscribed or is done.

        `claim` is this replica's ownership of the task; a new ActiveTask
        holds it until it is cleaned up.
        """
        with self._lock:
            if self._closed:
                raise RuntimeError('ActiveTaskRegistry is closed')
            existing = self._active_tasks.get(task_id)
            if existing is not None and (
                existing._claim is not claim  # noqa: SLF001
                or not existing.try_use()
            ):
                # Finished, released, or created under a different claim;
                # replace it instead.
                existing = None
            if existing is None:
                task_manager = TaskManager(
                    task_id=task_id,
                    context_id=context_id,
                    task_store=self._task_store,
                    initial_message=initial_message,
                    context=call_context,
                    plugins=self._plugins,
                    change_notifier=self._change_notifier,
                    allow_artifact_collaboration=(
                        self._allow_artifact_collaboration
                    ),
                )

                active_task = ActiveTask(
                    agent_executor=self._agent_executor,
                    task_id=task_id,
                    task_manager=task_manager,
                    push_sender=self._push_sender,
                    on_cleanup=self._on_active_task_cleanup,
                    event_stream=self._event_stream,
                    claim=claim,
                    live_input=self._live_input,
                )
                # Held before it is visible to others, so it is never idle.
                # If `claim` was already inactive, hold() fired _on_claim_lost().
                if not active_task.try_use():
                    raise ClaimLostError(task_id)
                self._active_tasks[task_id] = active_task

        if existing is not None:
            try:
                if not create_task_if_missing:
                    await self._check_owner(task_id, call_context)
            except BaseException:
                existing.stop_using()
                await existing.release_if_idle()
                raise
            return existing

        try:
            await active_task.start(
                call_context=call_context,
                create_task_if_missing=create_task_if_missing,
            )
        except BaseException:
            active_task.stop_using()
            await active_task.release_if_idle()
            raise
        return active_task

    async def _check_owner(
        self, task_id: str, call_context: ServerCallContext
    ) -> None:
        """Raises TaskNotFoundError unless the caller owns the task.

        A new ActiveTask is owner-scoped by `ActiveTask.start()`, which reads
        through the task store with `call_context`. A cache hit skips that
        read, so it is checked here instead (issue #1159, CWE-639). Masked
        as not-found so existence is not leaked.
        """
        if await self._task_store.get(task_id, call_context) is None:
            raise TaskNotFoundError

    def _on_active_task_cleanup(self, active_task: ActiveTask) -> None:
        """Called by ActiveTask when it's finished and has no subscribers."""
        logger.debug('Active task %s cleanup scheduled', active_task.task_id)
        task = asyncio.create_task(self._remove_task(active_task))
        self._cleanup_tasks.add(task)
        task.add_done_callback(self._cleanup_tasks.discard)

    async def _remove_task(self, active_task: ActiveTask) -> None:
        task_id = active_task.task_id
        with self._lock:
            # Only remove this instance; it may already have been replaced.
            if self._active_tasks.get(task_id) is active_task:
                del self._active_tasks[task_id]
                logger.debug(
                    'Removed active task for %s from registry', task_id
                )

    async def get(self, task_id: str) -> ActiveTask | None:
        """Retrieves an existing task."""
        with self._lock:
            return self._active_tasks.get(task_id)

    async def aclose(self) -> None:
        """Closes the registry and drains all active tasks.

        Marks the registry closed so ``get_or_create`` refuses new work, then
        force-closes every registered ``ActiveTask`` and awaits the in-flight
        ``_remove_task`` cleanup tasks they schedule, so no SDK-owned
        ``asyncio.Task`` is left pending at event-loop shutdown. Safe to call
        multiple times.

        The close flag is set and the active-task snapshot is taken under
        ``_lock``, then the lock is released before awaiting the drain. Marking
        closed under the same lock prevents a concurrent ``get_or_create`` from
        registering a task that the drain would miss.
        """
        with self._lock:
            self._closed = True
            active_tasks = list(self._active_tasks.values())

        if active_tasks:
            results = await asyncio.gather(
                *(task.aclose() for task in active_tasks),
                return_exceptions=True,
            )
            for result in results:
                if isinstance(result, Exception):
                    logger.error('Error draining active task', exc_info=result)

        cleanup_tasks = list(self._cleanup_tasks)
        if cleanup_tasks:
            await asyncio.gather(*cleanup_tasks, return_exceptions=True)

        with self._lock:
            self._active_tasks.clear()
