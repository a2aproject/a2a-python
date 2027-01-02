"""A request handler that runs a repeated message only once."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
import weakref

from contextlib import aclosing
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, TypeVar

from a2a.server.events.event_queue import DEFAULT_MAX_QUEUE_SIZE
from a2a.server.owner_resolver import OwnerResolver, resolve_user_scope
from a2a.server.request_handlers._plugin_hooks import server_plugin_hooks
from a2a.server.request_handlers.default_request_handler_v2 import (
    DefaultRequestHandlerV2,
)
from a2a.server.request_handlers.request_handler import (
    check_required_extensions,
    validate,
    validate_request_params,
)
from a2a.types.a2a_pb2 import Message, SendMessageRequest, Task
from a2a.utils.constants import (
    INTERRUPTED_TASK_STATES,
    TERMINAL_TASK_STATES,
)
from a2a.utils.errors import (
    A2AError,
    InternalError,
    InvalidParamsError,
    TaskNotFoundError,
    UnsupportedOperationError,
)
from a2a.utils.task import apply_history_length, validate_history_length


if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Coroutine

    from a2a.server.agent_execution import RequestContext
    from a2a.server.agent_execution.active_task import ActiveTask
    from a2a.server.context import ServerCallContext
    from a2a.server.events import Event


logger = logging.getLogger(__name__)

_SETTLED_TASK_STATES = TERMINAL_TASK_STATES | INTERRUPTED_TASK_STATES

# How long `aclose` waits for first sends once all tasks are drained.
_CLOSE_TIMEOUT = 1.0

_T = TypeVar('_T')


def _new_event() -> asyncio.Future[None]:
    return asyncio.get_running_loop().create_future()


@dataclass(eq=False)
class _SendRecord:
    """The first send of a message, kept to answer its repeats.

    It holds neither the message nor the task, so that it stays small.
    """

    digest: bytes
    # Set, together with `accepted`, once the message reaches the agent.
    task_id: str | None = None
    active_task: weakref.ref[ActiveTask] | None = None
    request: weakref.ref[RequestContext] | None = None
    accepted: asyncio.Future[None] = field(default_factory=_new_event)
    # Done when the first send has returned. One of these is set if the send
    # ended without a task.
    ended: asyncio.Future[None] = field(default_factory=_new_event)
    message: Message | None = None
    error: A2AError | None = None
    # When the agent was done with the message, which starts the window.
    finished_at: float | None = None

    def open_request(self) -> tuple[ActiveTask, RequestContext] | None:
        """Returns where the message is running, or None if it is not."""
        if self.active_task is None or self.request is None:
            return None
        active_task, request = self.active_task(), self.request()
        if active_task is None or request is None:
            return None
        if not active_task.is_request_open(request):
            return None
        return active_task, request


# The send being set up, so `_setup_active_task` can complete its record.
_current_record: ContextVar[_SendRecord | None] = ContextVar(
    'a2a_dedup_current_record', default=None
)


class DedupRequestHandler(DefaultRequestHandlerV2):
    """A `DefaultRequestHandlerV2` that makes retries of a send safe.

    While the agent works on a message and for ``dedup_window`` seconds after
    that, a repeat of the message (same owner, tenant and ``messageId``) gets
    the original message or task, in its current state, instead of running the
    agent again. This covers ``SendMessage`` and ``SendStreamingMessage``, also
    when the repeat uses the other one. Reusing the ``messageId`` for different
    content is rejected with `InvalidParamsError`. A push notification config
    is only taken from the first send.

    ``owner_resolver`` tells callers apart and must match the one of the task
    store. Callers it maps to an empty owner, which by default are the
    unauthenticated ones, cannot be told apart, so their messages always run.

    Messages are remembered in memory: a repeat that reaches another replica
    or arrives after a restart is not recognized and runs again.

    Takes the arguments of `DefaultRequestHandlerV2` plus ``dedup_window``,
    which must be greater than 0, and ``owner_resolver``.
    """

    def __init__(
        self,
        *args: Any,
        dedup_window: float = 3600,
        owner_resolver: OwnerResolver = resolve_user_scope,
        **kwargs: Any,
    ) -> None:
        if dedup_window <= 0:
            raise ValueError('dedup_window must be greater than 0.')
        super().__init__(*args, **kwargs)
        self._dedup_window = dedup_window
        self._owner_resolver = owner_resolver
        # Finished records are in the order in which they finished.
        self._records: dict[tuple[str, str, str], _SendRecord] = {}
        self._sends: set[asyncio.Task[Any]] = set()

    async def aclose(self) -> None:  # noqa: D102
        await super().aclose()
        if self._sends:
            # Bounded, as a plugin hook may hang.
            _, pending = await asyncio.wait(self._sends, timeout=_CLOSE_TIMEOUT)
            for send in pending:
                send.cancel()
            await asyncio.gather(*pending, return_exceptions=True)

    async def on_message_send(  # noqa: D102
        self, params: SendMessageRequest, context: ServerCallContext
    ) -> Message | Task:
        key = self._key(params, context)
        if key is None:
            return await super().on_message_send(params, context)
        record = self._records.get(key)
        if record is not None:
            return await self._answer_repeat(params, context, record)
        send = self._start_first_send(
            key, params, context, super().on_message_send(params, context)
        )
        return await asyncio.shield(send)

    async def on_message_send_stream(  # noqa: D102
        self, params: SendMessageRequest, context: ServerCallContext
    ) -> AsyncGenerator[Event, None]:
        key = self._key(params, context)
        record = self._records.get(key) if key is not None else None
        if key is None:
            events = super().on_message_send_stream(params, context)
        elif record is not None:
            events = self._stream_repeat(params, context, record)
        else:
            events = self._stream_first_send(key, params, context)
        async with aclosing(events):
            async for event in events:
                yield event

    async def _stream_first_send(
        self,
        key: tuple[str, str, str],
        params: SendMessageRequest,
        context: ServerCallContext,
    ) -> AsyncGenerator[Event, None]:
        # Never blocks the send, or repeats would wait for this client to read.
        queue: asyncio.Queue[Event | None] = asyncio.Queue()
        client_reads = True
        source = super().on_message_send_stream(params, context)

        async def pump() -> Message | None:
            nonlocal client_reads
            message = None
            async with aclosing(source):
                async for event in source:
                    if isinstance(event, Message):
                        message = event
                    if not client_reads:
                        continue
                    if queue.qsize() < DEFAULT_MAX_QUEUE_SIZE:
                        queue.put_nowait(event)
                    else:
                        # As for any subscriber, its stream ends early.
                        logger.warning('Client is too slow, ending its stream')
                        client_reads = False
                        queue.put_nowait(None)
            return message

        send = self._start_first_send(key, params, context, pump())
        send.add_done_callback(lambda _: queue.put_nowait(None))
        try:
            while (event := await queue.get()) is not None:
                yield event
            if send.done():
                await send
        finally:
            client_reads = False
            while not queue.empty():
                queue.get_nowait()

    def _start_first_send(
        self,
        key: tuple[str, str, str],
        params: SendMessageRequest,
        context: ServerCallContext,
        send: Coroutine[Any, Any, _T],
    ) -> asyncio.Task[_T]:
        """Runs the first send of a message, even if its caller goes away."""
        record = _SendRecord(_digest(params.message, context))
        self._records[key] = record
        task = asyncio.create_task(self._run_first_send(key, record, send))
        self._track(task)
        self._track(asyncio.create_task(self._finish(key, record)))
        return task

    def _track(self, task: asyncio.Task[Any]) -> None:
        self._sends.add(task)
        task.add_done_callback(self._on_done)

    def _on_done(self, task: asyncio.Task[Any]) -> None:
        self._sends.discard(task)
        if not task.cancelled():
            # Mark as retrieved: the caller may be gone.
            task.exception()

    async def _finish(
        self, key: tuple[str, str, str], record: _SendRecord
    ) -> None:
        """Starts the window of a message once the agent is done with it."""
        await _wait_for_any(record.ended)
        # The send may have returned while the agent was working.
        if running := record.open_request():
            active_task, request = running
            await active_task.wait_request_closed(request)
        if self._records.get(key) is record:
            record.finished_at = time.monotonic()
            self._records[key] = self._records.pop(key)

    async def _run_first_send(
        self,
        key: tuple[str, str, str],
        record: _SendRecord,
        send: Coroutine[Any, Any, _T],
    ) -> _T:
        _current_record.set(record)
        try:
            result = await send
        except BaseException as e:
            if record.task_id is None:
                # It never reached the agent, so it can be sent again.
                self._records.pop(key, None)
            record.error = (
                _copy_error(e)
                if isinstance(e, A2AError)
                else InternalError(message='The first send failed')
            )
            raise
        else:
            if isinstance(result, Message):
                record.message = result
            return result
        finally:
            record.ended.set_result(None)

    async def _setup_active_task(
        self, params: SendMessageRequest, call_context: ServerCallContext
    ) -> tuple[ActiveTask, RequestContext]:
        active_task, request = await super()._setup_active_task(
            params, call_context
        )
        record = _current_record.get()
        # The agent inherits the variable, so only the first setup counts.
        if record is not None and record.task_id is None:
            record.task_id = active_task.task_id
            record.active_task = weakref.ref(active_task)
            record.request = weakref.ref(request)
            record.accepted.set_result(None)
        return active_task, request

    # Plugins and validation see a repeat like any other send.
    @server_plugin_hooks('send_message')
    @validate_request_params
    @check_required_extensions
    async def _answer_repeat(
        self,
        params: SendMessageRequest,
        context: ServerCallContext,
        record: _SendRecord,
    ) -> Message | Task:
        """Answers a repeated SendMessage from the first send."""
        _validate_repeat(params, context, record)
        result = await self._follow_first_send(params, record)
        if result is None:
            result = await self._first_result(context, record)
        if isinstance(result, Task):
            result = apply_history_length(result, params.configuration)
        return result

    @server_plugin_hooks('send_message_streaming')
    @validate_request_params
    @validate(
        lambda self: self._agent_card.capabilities.streaming,
        'Streaming is not supported by the agent',
    )
    @check_required_extensions
    async def _stream_repeat(
        self,
        params: SendMessageRequest,
        context: ServerCallContext,
        record: _SendRecord,
    ) -> AsyncGenerator[Event, None]:
        """Answers a repeated SendStreamingMessage from the first send.

        Yields the current task and, while the message is still running, the
        events that follow.
        """
        _validate_repeat(params, context, record)
        await _wait_for_any(record.accepted, record.ended)
        produced_event = False
        if running := record.open_request():
            active_task, request = running
            try:
                async with aclosing(
                    active_task.subscribe(
                        follow=request, include_initial_task=True
                    )
                ) as events:
                    async for event in events:
                        produced_event = True
                        yield (
                            apply_history_length(event, params.configuration)
                            if isinstance(event, Task)
                            else event
                        )
            except UnsupportedOperationError:
                if produced_event:
                    raise
                logger.debug('Task %s finished already', record.task_id)
        if not produced_event:
            result = await self._first_result(context, record)
            yield (
                apply_history_length(result, params.configuration)
                if isinstance(result, Task)
                else result
            )

    async def _follow_first_send(
        self, params: SendMessageRequest, record: _SendRecord
    ) -> Message | Task | None:
        """Waits for the answer to a message that is still running.

        Returns None if it is not running or ended without such an answer.
        """
        await _wait_for_any(record.accepted, record.ended)
        running = record.open_request()
        if running is None:
            return None
        active_task, request = running
        try:
            async with aclosing(
                active_task.subscribe(
                    follow=request,
                    include_initial_task=True,
                    replace_status_update_with_task=True,
                )
            ) as events:
                async for event in events:
                    if isinstance(event, Message):
                        return event
                    if (
                        isinstance(event, Task)
                        and _has_taken_up(event, params.message, request)
                        and (
                            params.configuration.return_immediately
                            or event.status.state in _SETTLED_TASK_STATES
                        )
                    ):
                        return event
        except Exception as e:  # noqa: BLE001
            # The first caller gets the error; a repeat gets the failed task.
            logger.debug('Task %s ended: %r', record.task_id, e)
        return None

    async def _first_result(
        self, context: ServerCallContext, record: _SendRecord
    ) -> Message | Task:
        """Returns the message or the current task of a send that ended."""
        await _wait_for_any(record.ended)
        if record.message is not None:
            return record.message
        if record.task_id is not None:
            stored = await self._versioned_store.get(record.task_id, context)
            if stored is not None:
                return stored.task
        raise _copy_error(record.error or TaskNotFoundError())

    def _key(
        self, params: SendMessageRequest, context: ServerCallContext
    ) -> tuple[str, str, str] | None:
        """Returns what identifies a message, or None to always run it."""
        self._drop_expired()
        owner = self._owner_resolver(context)
        if not owner:
            return None
        return owner, context.tenant, params.message.message_id

    def _drop_expired(self) -> None:
        oldest_kept = time.monotonic() - self._dedup_window
        expired = []
        for key, record in self._records.items():
            if record.finished_at is None:
                continue
            if record.finished_at > oldest_kept:
                break
            expired.append(key)
        for key in expired:
            del self._records[key]


async def _wait_for_any(*futures: asyncio.Future[None]) -> None:
    # Unlike awaiting a future, this does not cancel it with the caller.
    await asyncio.wait(futures, return_when=asyncio.FIRST_COMPLETED)


def _copy_error(error: A2AError) -> A2AError:
    """Copies an error without its traceback, which keeps the message alive."""
    # Not by calling the class, as a subclass may take other arguments.
    copied = type(error).__new__(type(error), *error.args)
    copied.__dict__.update(error.__dict__)
    return copied


def _has_taken_up(
    task: Task, message: Message, request: RequestContext
) -> bool:
    """Whether the status of a task is from after the message arrived.

    A follow-up is saved to the history before the status that answers it, so
    until the status changes it is still the one the follow-up responds to.
    """
    if not message.task_id:
        return True
    before = request.current_task
    return (
        before is not None
        and task.status != before.status
        and any(
            saved.message_id == message.message_id for saved in task.history
        )
    )


def _validate_repeat(
    params: SendMessageRequest, context: ServerCallContext, record: _SendRecord
) -> None:
    validate_history_length(params.configuration)
    if record.digest != _digest(params.message, context):
        raise InvalidParamsError(
            message=(
                f'messageId {params.message.message_id} was already used '
                'for a message with different content'
            )
        )


def _digest(message: Message, context: ServerCallContext) -> bytes:
    """Hashes all that can change execution; metadata may differ on a retry."""
    compared = Message(
        parts=message.parts,
        task_id=message.task_id,
        context_id=message.context_id,
        reference_task_ids=message.reference_task_ids,
        extensions=sorted(message.extensions),
    )
    digest = hashlib.sha256(compared.SerializeToString(deterministic=True))
    digest.update(repr(sorted(context.requested_extensions)).encode())
    return digest.digest()
