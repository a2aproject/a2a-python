"""A request handler that runs a repeated message only once."""

from __future__ import annotations

import asyncio
import logging
import time

from contextlib import aclosing
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from a2a.server.owner_resolver import resolve_user_scope
from a2a.server.request_handlers._plugin_hooks import server_plugin_hooks
from a2a.server.request_handlers.default_request_handler_v2 import (
    DefaultRequestHandlerV2,
)
from a2a.server.request_handlers.request_handler import (
    check_required_extensions,
    validate_request_params,
)
from a2a.types.a2a_pb2 import Message, SendMessageRequest, Task
from a2a.utils.constants import (
    INTERRUPTED_TASK_STATES,
    TERMINAL_TASK_STATES,
)
from a2a.utils.errors import (
    InvalidParamsError,
    TaskNotFoundError,
    UnsupportedOperationError,
)
from a2a.utils.task import apply_history_length, validate_history_length


if TYPE_CHECKING:
    from a2a.server.agent_execution import RequestContext
    from a2a.server.agent_execution.active_task import ActiveTask
    from a2a.server.context import ServerCallContext


logger = logging.getLogger(__name__)

_SETTLED_TASK_STATES = TERMINAL_TASK_STATES | INTERRUPTED_TASK_STATES


@dataclass(eq=False)
class _SendRecord:
    """The first send of a message, kept to answer its repeats."""

    content: tuple[bytes, frozenset[str]]
    accepted_at: float
    # Set once the message is about to reach the agent.
    task_id: str | None = None
    outcome: asyncio.Future[Message | Task] = field(
        default_factory=lambda: asyncio.get_running_loop().create_future()
    )


# The send being set up, so `_setup_active_task` can note its task id.
_current_record: ContextVar[_SendRecord | None] = ContextVar(
    'a2a_dedup_current_record', default=None
)


class DedupRequestHandler(DefaultRequestHandlerV2):
    """A `DefaultRequestHandlerV2` that makes retries of SendMessage safe.

    For ``dedup_window`` seconds, a repeat of a message (same caller, tenant
    and ``messageId``) gets the original task or message instead of running
    the agent again. Reusing the ``messageId`` for different content is
    rejected with `InvalidParamsError`.

    Messages are remembered in memory: a repeat that reaches another replica
    or arrives after a restart is not recognized and runs again. Streaming
    sends are not covered.

    Takes the arguments of `DefaultRequestHandlerV2` plus ``dedup_window``,
    which must be greater than 0.
    """

    def __init__(
        self, *args: Any, dedup_window: float = 3600, **kwargs: Any
    ) -> None:
        if dedup_window <= 0:
            raise ValueError('dedup_window must be greater than 0.')
        super().__init__(*args, **kwargs)
        self._dedup_window = dedup_window
        # Insertion order is acceptance order, so the oldest come first.
        self._records: dict[tuple[str, str, str], _SendRecord] = {}
        self._sends: set[asyncio.Task[None]] = set()

    async def aclose(self) -> None:  # noqa: D102
        await super().aclose()
        await asyncio.gather(*self._sends, return_exceptions=True)

    async def on_message_send(  # noqa: D102
        self, params: SendMessageRequest, context: ServerCallContext
    ) -> Message | Task:
        self._drop_expired()
        key = (
            resolve_user_scope(context),
            context.tenant,
            params.message.message_id,
        )
        record = self._records.get(key)
        if record is not None:
            return await self._answer_repeat(params, context, record)

        record = _SendRecord(
            _content(params.message, context), time.monotonic()
        )
        self._records[key] = record
        # Detached, so the outcome is recorded even if this caller goes away.
        send = asyncio.create_task(
            self._send_and_record(key, record, params, context)
        )
        self._sends.add(send)
        send.add_done_callback(self._sends.discard)
        return await asyncio.shield(record.outcome)

    async def _send_and_record(
        self,
        key: tuple[str, str, str],
        record: _SendRecord,
        params: SendMessageRequest,
        context: ServerCallContext,
    ) -> None:
        """Runs the first send of a message and records how it ended."""
        _current_record.set(record)
        try:
            result = await super().on_message_send(params, context)
        except BaseException as e:
            if record.task_id is None:
                # It never reached the agent, so it can be sent again.
                del self._records[key]
            if not isinstance(e, Exception):
                record.outcome.cancel()
                raise
            record.outcome.set_exception(e)
            # Mark as retrieved: the caller may be gone.
            record.outcome.exception()
        else:
            record.outcome.set_result(result)

    async def _setup_active_task(
        self, params: SendMessageRequest, call_context: ServerCallContext
    ) -> tuple[ActiveTask, RequestContext]:
        active_task, request_context = await super()._setup_active_task(
            params, call_context
        )
        record = _current_record.get()
        # The agent inherits the variable, so keep the id of the first send.
        if record is not None and record.task_id is None:
            record.task_id = active_task.task_id
        return active_task, request_context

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
        """Answers a repeated message from its first send."""
        validate_history_length(params.configuration)
        if record.content != _content(params.message, context):
            raise InvalidParamsError(
                message=(
                    f'messageId {params.message.message_id} was already used '
                    'for a message with different content'
                )
            )
        return_immediately = params.configuration.return_immediately
        stored = None
        if return_immediately and record.task_id is not None:
            stored = await self._versioned_store.get(record.task_id, context)
        if stored is None:
            first = await asyncio.shield(record.outcome)
            if isinstance(first, Message):
                return first
            stored = await self._versioned_store.get(first.id, context)
            if stored is None:
                raise TaskNotFoundError
        task = stored.task
        if not return_immediately:
            # The first send may have returned while the agent was working.
            task = await self._wait_until_settled(task, context)
        return apply_history_length(task, params.configuration)

    async def _wait_until_settled(
        self, task: Task, context: ServerCallContext
    ) -> Task:
        """Waits until a task running here is terminal or interrupted."""
        active = await self._active_task_registry.get(task.id)
        if task.status.state in _SETTLED_TASK_STATES or active is None:
            return task
        try:
            async with aclosing(
                active.subscribe(
                    include_initial_task=True,
                    replace_status_update_with_task=True,
                )
            ) as events:
                async for event in events:
                    if (
                        isinstance(event, Task)
                        and event.status.state in _SETTLED_TASK_STATES
                    ):
                        return event
        except UnsupportedOperationError:
            logger.debug('Task %s finished before the repeat', task.id)
        stored = await self._versioned_store.get(task.id, context)
        return stored.task if stored is not None else task

    def _drop_expired(self) -> None:
        oldest_kept = time.monotonic() - self._dedup_window
        expired = []
        for key, record in self._records.items():
            if record.accepted_at > oldest_kept:
                break
            # A repeat must never run next to a send that is still running.
            if record.outcome.done():
                expired.append(key)
        for key in expired:
            del self._records[key]


def _content(
    message: Message, context: ServerCallContext
) -> tuple[bytes, frozenset[str]]:
    """Everything that can change execution; metadata may differ on a retry."""
    compared = Message(
        parts=message.parts,
        task_id=message.task_id,
        context_id=message.context_id,
        reference_task_ids=message.reference_task_ids,
        extensions=sorted(message.extensions),
    )
    return (
        compared.SerializeToString(deterministic=True),
        frozenset(context.requested_extensions),
    )
