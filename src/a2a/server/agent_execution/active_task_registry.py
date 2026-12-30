from __future__ import annotations

import asyncio
import logging
import threading

from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from a2a.plugins.manager import PluginManager
    from a2a.server.agent_execution.agent_executor import AgentExecutor
    from a2a.server.cluster.event_stream import TaskEventStream
    from a2a.server.cluster.task_store import VersionedTaskStore
    from a2a.server.context import ServerCallContext
    from a2a.server.tasks.push_notification_sender import PushNotificationSender
    from a2a.server.tasks.task_store import TaskStore
    from a2a.types.a2a_pb2 import Message

from a2a.server.agent_execution.active_task import ActiveTask
from a2a.server.cluster.task_store import StoredTask
from a2a.server.tasks.task_manager import TaskManager
from a2a.utils.errors import TaskNotFoundError


logger = logging.getLogger(__name__)


class ActiveTaskRegistry:
    """A registry for active ActiveTask instances."""

    def __init__(  # noqa: PLR0913
        self,
        agent_executor: AgentExecutor,
        task_store: TaskStore | VersionedTaskStore,
        push_sender: PushNotificationSender | None = None,
        event_stream: TaskEventStream | None = None,
        interrupted_task_timeout: float | None = None,
        plugins: PluginManager | None = None,
    ):
        self._agent_executor = agent_executor
        self._plugins = plugins
        self._task_store = task_store
        self._push_sender = push_sender
        self._interrupted_task_timeout = interrupted_task_timeout
        self._event_stream = event_stream
        self._active_tasks: dict[str, ActiveTask] = {}
        # Finished tasks replaced by a new request before their cleanup ran.
        # They may still be delivering push notifications.
        self._draining_tasks: set[ActiveTask] = set()
        self._lock = threading.RLock()
        self._cleanup_tasks: set[asyncio.Task[None]] = set()
        self._closed = False

    async def get_or_create(
        self,
        task_id: str,
        call_context: ServerCallContext,
        context_id: str | None = None,
        create_task_if_missing: bool = False,
        initial_message: Message | None = None,
    ) -> ActiveTask:
        """Retrieves an existing ActiveTask or creates a new one."""
        with self._lock:
            if self._closed:
                raise RuntimeError('ActiveTaskRegistry is closed')
            existing = self._active_tasks.get(task_id)
            if existing is not None and existing.is_finished:
                # Its removal runs asynchronously, so replace it instead.
                self._draining_tasks.add(existing)
                existing = None
            if existing is not None:
                # A request is about to use it, so it must not be released.
                existing.cancel_idle_release()
            if existing is None:
                task_manager = TaskManager(
                    task_id=task_id,
                    context_id=context_id,
                    task_store=self._task_store,
                    initial_message=initial_message,
                    context=call_context,
                    plugins=self._plugins,
                )

                active_task = ActiveTask(
                    agent_executor=self._agent_executor,
                    task_id=task_id,
                    task_manager=task_manager,
                    push_sender=self._push_sender,
                    on_cleanup=self._on_active_task_cleanup,
                    event_stream=self._event_stream,
                    interrupted_task_timeout=self._interrupted_task_timeout,
                )
                self._active_tasks[task_id] = active_task

        if existing is not None:
            # Owner-aware guard on the cache-hit path. The miss path below is
            # owner-scoped by ActiveTask.start(), which reads through the task
            # store with call_context and raises TaskNotFoundError when the
            # task is not owned and create_task_if_missing is false. A cache
            # hit returned before that check, so resolving a live task by id
            # was an unauthenticated lookup (issue #1159, CWE-639): every
            # call site had to guard first. Enforce it here instead, so the
            # hit path is symmetric with the miss path and no future caller
            # can reintroduce the gap. Skipped when create_task_if_missing is
            # set, which is the on_message_send create path establishing
            # ownership. Masked as not-found so existence is not leaked. Done
            # outside _lock because the store read is I/O and the miss-path
            # check runs outside the lock too.
            if not create_task_if_missing:
                existing_task = await self._task_store.get(
                    task_id, call_context
                )
                # A VersionedTaskStore returns a StoredTask; a plain store
                # returns the task (or None). Normalize before the check.
                if isinstance(existing_task, StoredTask):
                    existing_task = existing_task.task
                if not existing_task:
                    existing.schedule_idle_release()
                    raise TaskNotFoundError
            return existing

        try:
            await active_task.start(
                call_context=call_context,
                create_task_if_missing=create_task_if_missing,
            )
        except Exception:
            # Remove the entry synchronously instead of relying on the
            # fire-and-forget _on_active_task_cleanup path scheduled by
            # ActiveTask.start() on failure. That cleanup runs in a separate
            # task and may not execute before another request checks the
            # registry, leaving a zombie entry for a task that never started.
            # The pop itself is non-blocking, so holding the (sync) RLock
            # briefly inside the async path is safe.
            with self._lock:
                self._active_tasks.pop(task_id, None)
                logger.debug(
                    'Removed failed active task for %s from registry',
                    task_id,
                )
            raise
        return active_task

    def _on_active_task_cleanup(self, active_task: ActiveTask) -> None:
        """Called by ActiveTask when it's finished and has no subscribers."""
        logger.debug('Active task %s cleanup scheduled', active_task.task_id)
        task = asyncio.create_task(self._remove_task(active_task))
        self._cleanup_tasks.add(task)
        task.add_done_callback(self._cleanup_tasks.discard)

    async def _remove_task(self, active_task: ActiveTask) -> None:
        task_id = active_task.task_id
        with self._lock:
            self._draining_tasks.discard(active_task)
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
        force-closes every registered or replaced ``ActiveTask`` and awaits the in-flight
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
            active_tasks = [*self._active_tasks.values(), *self._draining_tasks]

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
            self._draining_tasks.clear()
