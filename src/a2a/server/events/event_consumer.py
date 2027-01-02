import asyncio
import functools
import logging

from collections.abc import AsyncGenerator
from types import TracebackType
from typing import Any

from pydantic import ValidationError
from typing_extensions import Self

from a2a.server.events.event_queue import Event, EventQueueLegacy, QueueShutDown
from a2a.types.a2a_pb2 import (
    Message,
    Task,
    TaskState,
    TaskStatusUpdateEvent,
)
from a2a.utils.telemetry import SpanKind, trace_class


logger = logging.getLogger(__name__)

_DEBUG = logging.DEBUG
_FINAL_TASK_STATES: frozenset[int] = frozenset(
    (
        TaskState.TASK_STATE_COMPLETED,
        TaskState.TASK_STATE_CANCELED,
        TaskState.TASK_STATE_FAILED,
        TaskState.TASK_STATE_REJECTED,
        TaskState.TASK_STATE_UNSPECIFIED,
        TaskState.TASK_STATE_INPUT_REQUIRED,
    )
)
_TASK_STATUS_EVENT_TYPES = (Task, TaskStatusUpdateEvent)
_TASK_CANCEL_COUNT: Any = getattr(asyncio.Task, 'cancelling', None)
_TASK_REVERT_CANCEL: Any = getattr(asyncio.Task, 'uncancel', None)


def _resolve_waiter(
    waiter: asyncio.Future[None], _fut: asyncio.Future[Any]
) -> None:
    if not waiter.done():
        waiter.set_result(None)


def _make_mark_done(queue: EventQueueLegacy, debug_enabled: bool) -> Any:
    if not debug_enabled:
        task_done = queue.task_done

        def _done(event: Event) -> None:
            del event
            task_done()

        return _done

    def _log_and_mark_done(event: Event) -> None:
        logger.debug('Dequeued event of type: %s in consume_all.', type(event))
        queue.task_done()
        logger.debug('Marked task as done in event queue in consume_all')

    return _log_and_mark_done


def _is_final_event(event: Event) -> bool:
    if isinstance(event, Message):
        return True
    return (
        isinstance(event, _TASK_STATUS_EVENT_TYPES)
        and event.status.state in _FINAL_TASK_STATES
    )


async def _close_final(queue: EventQueueLegacy, debug_enabled: bool) -> None:
    if debug_enabled:
        logger.debug('Stopping event consumption in consume_all.')
    await queue.close(True)


class _ConsumerTimeout:
    """Reusable single-timer deadline guard for EventConsumer.consume_all."""

    __slots__ = (
        '_child',
        '_handle',
        '_loop',
        '_timed_out_child',
        '_use_task_uncancel',
        '_waiter',
        'armed',
        'cancel_depth',
        'expired',
        'task',
        'waiting',
    )

    def __init__(
        self,
        loop: asyncio.AbstractEventLoop,
        task: asyncio.Task[Any] | None,
    ) -> None:
        self._loop = loop
        self.task = task
        self._handle: asyncio.TimerHandle | None = None
        self._child: asyncio.Task[Event] | None = None
        self._waiter: asyncio.Future[None] | None = None
        self.armed = False
        self.waiting = False
        self.expired = False
        self._timed_out_child = False
        self.cancel_depth = 0
        self._use_task_uncancel = (
            _TASK_CANCEL_COUNT is not None
            and _TASK_REVERT_CANCEL is not None
            and task is not None
        )

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        del exc_type, exc_val, exc_tb
        self.close()

    def _on_timeout(self) -> None:
        self.armed = False
        self._handle = None
        if not self.waiting:
            self.expired = True
            return
        if self._use_task_uncancel:
            self.expired = True
            if self.task is not None:
                self.task.cancel()
            return
        child = self._child
        if child is not None and not child.done():
            self._timed_out_child = True
            child.cancel()

    def ensure_armed(self, timeout: float | None) -> None:
        if not self.armed:
            self.arm(timeout)

    def arm(self, timeout: float | None) -> None:
        self.armed = True
        self.expired = False
        if timeout is None or self.task is None:
            return
        delay = timeout if timeout > 0 else 0.0
        self._handle = self._loop.call_later(delay, self._on_timeout)

    def start_legacy_wait(self, dequeue_coro: Any) -> asyncio.Future[None]:
        waiter: asyncio.Future[None] = self._loop.create_future()
        child: asyncio.Task[Event] = self._loop.create_task(dequeue_coro)
        self._child = child
        self._waiter = waiter
        self.waiting = True
        self._timed_out_child = False
        child.add_done_callback(functools.partial(_resolve_waiter, waiter))
        return waiter

    def finish_legacy_wait(self) -> Event:
        child = self._child
        self.reset_wait()
        if child is None:
            raise asyncio.CancelledError
        if child.cancelled():
            if self._timed_out_child:
                self._timed_out_child = False
                raise TimeoutError
            raise asyncio.CancelledError
        return child.result()

    async def cancel_legacy_child(self) -> None:
        child = self._child
        self.reset_wait()
        if child is not None and not child.done():
            child.cancel()
            await asyncio.gather(child, return_exceptions=True)

    def reset_wait(self) -> None:
        self.waiting = False
        self._child = None
        self._waiter = None

    def consume_timeout(self) -> bool:
        if not self.expired:
            return False
        self.expired = False
        task = self.task
        if (
            self._use_task_uncancel
            and _TASK_REVERT_CANCEL is not None
            and task is not None
        ):
            return _TASK_REVERT_CANCEL(task) <= self.cancel_depth
        return True

    def close(self) -> None:
        self.reset_wait()
        self.expired = False
        if self._handle is not None:
            self._handle.cancel()
            self._handle = None


@trace_class(kind=SpanKind.SERVER)
class EventConsumer:
    """Consumer to read events from the agent event queue."""

    def __init__(self, queue: EventQueueLegacy):
        """Initializes the EventConsumer.

        Args:
            queue: The `EventQueue` instance to consume events from.
        """
        self.queue = queue
        self._timeout = 0.5
        self._exception: BaseException | None = None
        logger.debug('EventConsumer initialized')

    async def consume_all(self) -> AsyncGenerator[Event]:
        """Consume all the generated streaming events from the agent.

        This method yields events as they become available from the queue
        until a final event is received or the queue is closed. It also
        monitors for exceptions set by the `agent_task_callback`.

        Yields:
            Events dequeued from the queue.

        Raises:
            BaseException: If an exception was set by the `agent_task_callback`.
        """
        logger.debug('Starting to consume all events from the queue.')
        debug_enabled = bool(logger.isEnabledFor(_DEBUG))
        queue = self.queue
        mark_done = _make_mark_done(queue, debug_enabled)
        task = asyncio.current_task()
        use_direct = _TASK_REVERT_CANCEL is not None and task is not None
        with _ConsumerTimeout(
            asyncio.get_running_loop(), task
        ) as timeout_guard:
            while True:
                if self._exception:
                    raise self._exception
                timeout_guard.ensure_armed(self._timeout)
                try:
                    # Reuse a single deadline timer across the stream so burst
                    # reads avoid per-event wait_for coroutine/task and timer
                    # churn while still waking within _timeout to check
                    # self._exception from agent_task_callback.
                    if use_direct:
                        timeout_guard.waiting = True
                        timeout_guard.cancel_depth = _TASK_CANCEL_COUNT(task)
                        event = await queue.dequeue_event()
                        timeout_guard.waiting = False
                    else:
                        await timeout_guard.start_legacy_wait(
                            queue.dequeue_event()
                        )
                        event = timeout_guard.finish_legacy_wait()
                    mark_done(event)

                    # Make sure the yield is after the close events, otherwise
                    # the caller may end up in a blocked state where this
                    # generator isn't called again to close things out and the
                    # other part is waiting for an event or a closed queue.
                    if _is_final_event(event):
                        await _close_final(queue, debug_enabled)
                        yield event
                        break
                    yield event
                except asyncio.CancelledError:
                    if timeout_guard.consume_timeout():
                        timeout_guard.reset_wait()
                        continue
                    await timeout_guard.cancel_legacy_child()
                    raise
                except (TimeoutError, asyncio.TimeoutError):
                    timeout_guard.reset_wait()
                    continue
                except (QueueShutDown, asyncio.QueueEmpty):
                    timeout_guard.reset_wait()
                    if queue.is_closed():
                        break
                except ValidationError:
                    timeout_guard.reset_wait()
                    logger.exception('Invalid event format received')
                    continue
                except Exception as e:
                    timeout_guard.reset_wait()
                    logger.exception(
                        'Stopping event consumption due to exception'
                    )
                    self._exception = e
                    continue

    def agent_task_callback(self, agent_task: asyncio.Task[None]) -> None:
        """Callback to handle exceptions from the agent's execution task.

        If the agent's asyncio task raises an exception, this callback is
        invoked, and the exception is stored to be re-raised by the consumer loop.

        Args:
            agent_task: The asyncio.Task that completed.
        """
        logger.debug('Agent task callback triggered.')
        if not agent_task.cancelled() and agent_task.done():
            self._exception = agent_task.exception()
