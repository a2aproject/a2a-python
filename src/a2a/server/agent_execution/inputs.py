"""Client input that reaches an agent while its turn is running."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from google.protobuf.struct_pb2 import Struct

from a2a.types.a2a_pb2 import StreamError


if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

    from a2a.server.agent_execution.context import RequestContext
    from a2a.server.cluster.version import TaskVersion
    from a2a.server.context import ServerCallContext
    from a2a.types.a2a_pb2 import Message, TaskArtifactUpdateEvent


@dataclass(frozen=True, eq=False)
class ClientInput:
    """A message and/or client-written artifact updates sent on a live stream."""

    message: Message | None
    # The identity of the request that sent it.
    call_context: ServerCallContext
    # Per-request metadata carried on the SendMessageRequest, if any.
    metadata: dict[str, Any] = field(default_factory=dict)
    artifact_updates: tuple[TaskArtifactUpdateEvent, ...] = ()


@dataclass
class InputInterrupt:
    """Reports whether `TaskInputs.interrupt_on_input` cut its block short."""

    interrupted: bool = False


class InputRejectedError(Exception):
    """Live input was declined before anything was saved."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.stream_error = StreamError(code=code, message=message)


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

    def mark_saved(self, version: TaskVersion) -> None:
        """Records that the message is in the task history."""
        if not self.saved.done():
            self.saved.set_result(version)

    def take(self) -> ClientInput:
        """Hands the input to the agent."""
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


class TaskInputs:
    """`RequestContext.inputs`: client input accepted while this turn runs.

    Input arrives only when the request handler is created with
    `live_input=True`. Otherwise the inbox is closed and stays empty, so an
    agent can use it either way. Input the agent does not read before the
    turn ends starts the next turn.
    """

    def __init__(self, *, closed: bool = False) -> None:
        self._items: list[QueuedInput] = []
        self._closed = closed
        self._waiters: list[asyncio.Future[None]] = []
        # Open interrupt_on_input stacks keyed by task so sibling tasks inside
        # execute() are each interrupted independently.
        self._scopes: dict[asyncio.Task[Any], list[_Scope]] = {}

    @property
    def is_closed(self) -> bool:
        """Whether the inbox has stopped taking input."""
        return self._closed

    def pending(self) -> list[ClientInput]:
        """Takes every input that has already arrived, without waiting."""
        items, self._items = self._items, []
        return [item.take() for item in items]

    async def __aiter__(self) -> AsyncIterator[ClientInput]:
        """`async for item in context.inputs` waits for each new input.

        The loop ends when the inbox closes. Cancelling it loses nothing.
        """
        while await self._wait_for_input():
            yield self._items.pop(0).take()

    @contextlib.asynccontextmanager
    async def interrupt_on_input(self) -> AsyncIterator[InputInterrupt]:
        """Cancels the block when input is in the inbox.

        Input that arrived before the block counts too. The input stays in
        the inbox, to be read with `pending()` or `async for`. When blocks
        are nested, input cancels only the innermost one. A cancellation from
        outside, such as a task cancel, passes through. On Python 3.10,
        which cannot tell two cancellations apart, one that lands together
        with an interrupt is taken for the interrupt.
        """
        interrupt = InputInterrupt()
        if self._closed:
            yield interrupt
            return
        body = asyncio.current_task()
        assert body is not None  # noqa: S101
        initial_cancelling = _cancelling(body)
        scope = _Scope(body)
        stack = self._scopes.setdefault(body, [])
        stack.append(scope)
        if self._items:
            # Schedule via call_soon rather than cancelling synchronously so a
            # block that returns or raises before awaiting never leaves a stale
            # pending cancel on `body`.
            scope.schedule()
        withdrawn = False
        try:
            yield interrupt
        except asyncio.CancelledError:
            scope.cancel_scheduled()
            if not scope.fired:
                raise
            # Withdraw our single cancel; if someone else cancelled the task
            # too, let that cancellation propagate without withdrawing twice.
            withdrawn = True
            if _uncancel(body) > initial_cancelling:
                raise
            interrupt.interrupted = True
        finally:
            was_scheduled = scope.cancel_scheduled()
            stack.remove(scope)
            if not stack:
                self._scopes.pop(body, None)
            if (
                not withdrawn
                and (scope.fired or was_scheduled)
                and not interrupt.interrupted
            ):
                # The block ended (normally, via non-CancelledError, or by
                # catching CancelledError) while an interrupt was pending.
                interrupt.interrupted = True
                if scope.fired and (
                    _cancelling(body) > initial_cancelling
                    or not _has_cancelling(body)
                ):
                    await _take_pending_cancel(body, initial_cancelling)

    def close(self) -> None:
        """Stops delivery for this turn; later input starts the next turn."""
        self._closed = True
        self._wake_waiters()

    async def _wait_for_input(self) -> bool:
        """Waits for unread input; False once the inbox is closed and empty."""
        while not self._items:
            if self._closed:
                return False
            waiter = asyncio.get_running_loop().create_future()
            self._waiters.append(waiter)
            try:
                await waiter
            finally:
                with contextlib.suppress(ValueError):
                    self._waiters.remove(waiter)
        return True

    def _put(self, item: QueuedInput) -> bool:
        """Adds input. Returns False if the inbox is closed."""
        if self._closed:
            return False
        self._items.append(item)
        self._wake()
        return True

    def _close_and_drain(self) -> list[QueuedInput]:
        """Closes the inbox and returns the input nobody read."""
        self._closed = True
        self._wake_waiters()
        items, self._items = self._items, []
        return items

    def _wake_waiters(self) -> None:
        waiters, self._waiters = self._waiters, []
        for waiter in waiters:
            if not waiter.done():
                waiter.set_result(None)

    def _wake(self) -> None:
        self._wake_waiters()
        self._wake_scopes()

    def _wake_scopes(self) -> None:
        """Interrupts the innermost open block of each task if input waits."""
        if not self._items:
            return
        for stack in list(self._scopes.values()):
            if stack and not stack[-1].fired:
                stack[-1].fire()


class _Scope:
    def __init__(self, body: asyncio.Task[Any]) -> None:
        self.body = body
        self.fired = False
        self._handle: asyncio.Handle | None = None

    def schedule(self) -> None:
        if self.fired or self._handle is not None:
            return
        self._handle = asyncio.get_running_loop().call_soon(self.fire)

    def cancel_scheduled(self) -> bool:
        if self._handle is not None:
            self._handle.cancel()
            self._handle = None
            return True
        return False

    def fire(self) -> None:
        self._handle = None
        if self.fired:
            return
        self.fired = True
        self.body.cancel()


async def _take_pending_cancel(
    body: asyncio.Task[Any], initial_cancelling: int
) -> None:
    """Delivers and withdraws the interrupt's single cancellation of `body`.

    Re-raises `CancelledError` if an external cancellation is also present.
    """
    try:
        await asyncio.sleep(0)
    except asyncio.CancelledError:
        if _uncancel(body) > initial_cancelling:
            raise
    else:
        # Our cancel was already consumed inside the body; still withdraw our
        # count on 3.11+ so `cancelling()` does not leak.
        if _cancelling(body) > initial_cancelling:
            remaining = _uncancel(body)
            if remaining > initial_cancelling:
                raise asyncio.CancelledError


def _has_cancelling(task: asyncio.Task[Any]) -> bool:
    return hasattr(task, 'cancelling')


def _cancelling(task: asyncio.Task[Any]) -> int:
    cancelling = getattr(task, 'cancelling', None)
    return cancelling() if cancelling is not None else 0


def _uncancel(task: asyncio.Task[Any]) -> int:
    """Withdraws one cancellation request; returns how many remain.

    Python 3.10 does not count cancellations, so it reports 0.
    """
    uncancel = getattr(task, 'uncancel', None)
    return uncancel() if uncancel is not None else 0
