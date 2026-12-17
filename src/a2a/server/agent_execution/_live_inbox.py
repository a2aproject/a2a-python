"""Live-input coordinator owned by `ActiveTask`.

Tracks the running turn's inbox, inputs waiting for the next turn, and
admitted inputs whose outcome has not resolved yet.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import contextvars
import uuid

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from google.protobuf.struct_pb2 import Struct

from a2a.server._stream_errors import StreamErrorCode
from a2a.server.agent_execution.inputs import TaskInputs
from a2a.types.a2a_pb2 import StreamError, TaskMessageUpdateEvent


if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from a2a.server.agent_execution.context import RequestContext
    from a2a.server.agent_execution.inputs import ClientInput
    from a2a.server.cluster.version import TaskVersion


BUSY_MESSAGE = 'The agent is not accepting input while it works'
NOT_CREATED_MESSAGE = 'The task does not exist yet'
ENDED_MESSAGE = 'The task ended before the agent read this input'
NO_TURN_MESSAGE = 'No turn will read this input; send it again'
TOO_MANY_UNREAD_MESSAGE = 'Too many unread live inputs for this task'
STREAM_INTERRUPTED_MESSAGE = 'Task stream interrupted; reconnect to continue'
UNTRACKED_GENERATION_MESSAGE = (
    'ifGenerationMatch is not supported because task generation is not '
    'tracked until the database migration is run'
)
_MAX_UNREAD_INPUTS = 64


class InputRejectedError(Exception):
    """Live input was declined before anything was saved."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.stream_error = StreamError(code=code, message=message)

    @classmethod
    def from_stream_error(cls, error: StreamError) -> InputRejectedError:
        """Wraps an existing `StreamError`, preserving any metadata."""
        rejected = cls(error.code, error.message)
        rejected.stream_error = error
        return rejected


def _future() -> asyncio.Future[Any]:
    return asyncio.get_running_loop().create_future()


@dataclass(eq=False)
class QueuedInput:
    """Live input on its way to the agent."""

    input: ClientInput
    # The turn this input starts if no running turn takes it.
    request_context: RequestContext
    sender_context: contextvars.Context = field(
        default_factory=contextvars.copy_context
    )
    # Optional optimistic concurrency guard (`SendMessageConfiguration.if_generation_match`).
    if_generation_match: int | None = None
    # Runs once the message is saved, for the request's other effects.
    on_saved: Callable[[], Awaitable[None]] | None = None
    # The task version once the message is saved, or None if it never is.
    saved: asyncio.Future[TaskVersion | None] = field(default_factory=_future)
    # None once the agent has the input, or the reason it never will.
    outcome: asyncio.Future[StreamError | None] = field(default_factory=_future)
    # True once `LiveInbox.deliver` handed this input to an inbox or pending
    # queue. An input that was saved but never delivered (for example, a
    # duplicate message_id already in the history) ends its sender's wait at
    # once.
    delivered: bool = False
    # True once the agent took this input via `take()`.
    taken: bool = False

    def mark_saved(self, version: TaskVersion) -> None:
        """Records the task `version` once this input has been saved."""
        if not self.saved.done():
            self.saved.set_result(version)

    def take(self) -> ClientInput:
        """Hands the input to the agent."""
        self.taken = True
        if not self.outcome.done():
            self.outcome.set_result(None)
        return self.input

    def drop(
        self,
        code: str,
        message: str,
        *,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        """Records that the agent will never get the input."""
        if not self.saved.done():
            self.saved.set_result(None)
        if not self.outcome.done():
            error = StreamError(code=code, message=message)
            if metadata:
                meta = Struct()
                meta.update(metadata)
                error.metadata.CopyFrom(meta)
            self.outcome.set_result(error)

    def settle(self) -> None:
        """Ends the wait for an input that was saved but never read."""
        if not self.outcome.done():
            self.outcome.set_result(None)


class LiveInbox:
    """Coordinates live client inputs for one `ActiveTask`."""

    def __init__(
        self,
        task_id: str,
        *,
        live_input: bool,
        enqueue_live_turn: Callable[[], bool],
    ) -> None:
        self._task_id = task_id
        self._live_input = live_input
        self._enqueue_live_turn = enqueue_live_turn
        # Created on first use, inside the running event loop.
        self._admission_lock: asyncio.Lock | None = None
        # Running turn's inbox; None between turns.
        self._inbox: TaskInputs | None = None
        # Accepted inputs waiting for the next turn, oldest first.
        self._pending: collections.deque[QueuedInput] = collections.deque()
        self._live_turn_queued = False
        # Admitted inputs whose outcome has not resolved yet.
        self._unread: set[QueuedInput] = set()
        # Delivered inputs whose in-band taken marker has not been emitted yet.
        self._delivered: list[QueuedInput] = []

    @property
    def admission_lock(self) -> asyncio.Lock:
        """Serializes concurrent admissions; the consumer never acquires it."""
        if self._admission_lock is None:
            self._admission_lock = asyncio.Lock()
        return self._admission_lock

    @property
    def has_open_inbox(self) -> bool:
        """Whether a running turn holds an inbox (even if `is_closed`)."""
        return self._inbox is not None

    @property
    def has_unread(self) -> bool:
        """Whether any admitted input has not been read, settled, or dropped."""
        return any(not q.outcome.done() for q in self._unread)

    @property
    def has_active_state(self) -> bool:
        """Whether an inbox, pending turn/input, or unread input is held."""
        return (
            self._inbox is not None
            or self._live_turn_queued
            or bool(self._pending)
            or self.has_unread
        )

    def check_admissible(
        self,
        *,
        finished: bool,
        task_created: bool,
        turn_busy: bool,
    ) -> None:
        """Validates whether a new live input can be admitted now."""
        if finished:
            raise InputRejectedError(
                StreamErrorCode.FAILED_PRECONDITION,
                f'Task {self._task_id} has ended',
            )
        if not task_created:
            raise InputRejectedError(
                StreamErrorCode.UNAVAILABLE, NOT_CREATED_MESSAGE
            )
        if not self._live_input and (turn_busy or self.has_active_state):
            raise InputRejectedError(StreamErrorCode.UNAVAILABLE, BUSY_MESSAGE)
        if len(self._unread) >= _MAX_UNREAD_INPUTS:
            raise InputRejectedError(
                StreamErrorCode.RESOURCE_EXHAUSTED, TOO_MANY_UNREAD_MESSAGE
            )

    def track(self, queued: QueuedInput) -> TaskMessageUpdateEvent:
        """Registers `queued` as unread and builds its `TaskMessageUpdateEvent`."""
        self._unread.add(queued)
        queued.outcome.add_done_callback(lambda _: self._unread.discard(queued))
        return TaskMessageUpdateEvent(
            task_id=self._task_id,
            context_id=queued.request_context.context_id or '',
            message=queued.input.message,
        )

    def untrack(self, queued: QueuedInput) -> None:
        self._unread.discard(queued)

    def deliver(self, queued: QueuedInput, *, finished: bool) -> bool:
        """Delivers a saved input to the running turn or queues a new turn.

        Returns True if the input reached an open inbox or a turn is queued to
        read it, False if no turn will run (task finished or queue closed).
        """
        if finished:
            return False
        queued.delivered = True
        self._delivered.append(queued)
        if self._inbox is not None and self._inbox._put(queued):  # noqa: SLF001
            return True
        self._pending.append(queued)
        if self._inbox is None:
            self._queue_live_turn()
            return self._live_turn_queued
        # Inbox closed while the current turn is still finishing;
        # close_turn() will queue the next turn for pending inputs.
        return True

    def pop_next_taken(self) -> QueuedInput | None:
        """Pops the oldest delivered input that the agent has taken."""
        for index, queued in enumerate(self._delivered):
            if queued.taken:
                return self._delivered.pop(index)
        return None

    def requeue_taken(self, queued: QueuedInput) -> None:
        """Restores a popped taken input when emitting its marker did not finish."""
        self._delivered.insert(0, queued)

    def _queue_live_turn(self) -> None:
        if self._live_turn_queued or not self._pending:
            return
        if self._enqueue_live_turn():
            self._live_turn_queued = True

    def next_turn(
        self, *, finished: bool
    ) -> tuple[RequestContext, uuid.UUID, contextvars.Context] | None:
        """Peeks the oldest pending live input to start a turn for."""
        self._live_turn_queued = False
        if not self._pending or finished:
            return None
        first = self._pending[0]
        return first.request_context, uuid.uuid4(), first.sender_context

    def open_turn(
        self,
        request_context: RequestContext,
        *,
        live_turn: bool,
        finished: bool,
    ) -> bool:
        """Attaches a fresh `TaskInputs` to `request_context` for this turn."""
        if live_turn and finished:
            return False
        if live_turn and self._pending:
            self._pending.popleft().take()
        inbox = TaskInputs(closed=not self._live_input or finished)
        while self._pending and inbox._put(self._pending[0]):  # noqa: SLF001
            self._pending.popleft()
        request_context._set_inputs(inbox)  # noqa: SLF001
        self._inbox = inbox
        return True

    def close_turn(self) -> None:
        """Ends the turn's inbox; unread inputs move to the next turn."""
        if self._inbox is None:
            return
        unread = self._inbox._close_and_drain()  # noqa: SLF001
        self._pending.extendleft(reversed(unread))
        self._inbox = None
        self._queue_live_turn()

    def close_active_inbox(self) -> None:
        """Closes any open inbox immediately so `async for context.inputs` exits."""
        if self._inbox is not None:
            self._inbox.close()

    def settle_all(self, *, terminal: bool) -> None:
        """Settles or declines all unread inputs when the `ActiveTask` ends.

        Per A2A 1.1 §3.1.12, a `StreamError` MUST NOT mutate task state. Any
        input already saved to task history (`saved` resolved to a version)
        is settled cleanly without emitting a `StreamError`, whether the task
        ended terminally, lost its claim, or shut down. Unsaved inputs get
        `FAILED_PRECONDITION` (if terminal) or `UNAVAILABLE` (retryable).
        """
        self._pending.clear()
        self._delivered.clear()
        if self._inbox is not None:
            with contextlib.suppress(Exception):
                self._inbox._close_and_drain()  # noqa: SLF001
            self._inbox = None
        for queued in list(self._unread):
            if queued.outcome.done():
                continue
            saved = (
                queued.saved.done()
                and not queued.saved.cancelled()
                and queued.saved.exception() is None
                and queued.saved.result() is not None
            )
            if saved:
                queued.settle()
            elif terminal:
                queued.drop(StreamErrorCode.FAILED_PRECONDITION, ENDED_MESSAGE)
            else:
                queued.drop(StreamErrorCode.UNAVAILABLE, NO_TURN_MESSAGE)
