"""The client side of a `SendLiveMessage` stream."""

from __future__ import annotations

import contextlib

from typing import TYPE_CHECKING

from a2a.client.errors import A2AClientError
from a2a.types.a2a_pb2 import StreamRequest


if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable
    from types import TracebackType

    from typing_extensions import Self

    from a2a.client.transports.base import LiveStream
    from a2a.types.a2a_pb2 import SendMessageRequest, StreamResponse


class LiveSession:
    """An open `SendLiveMessage` stream, returned by `await client.send_live_message(...)`.

    Send messages with `send()` at any time, including while the agent
    works, and read what the agent sends with `async for`. The stream ends
    when the task reaches a terminal state. Over gRPC a declined message
    comes back as a `StreamResponse` whose `error` is set; over JSON-RPC and
    REST `send()` raises instead. The stream stays open either way.

    Use the session as an async context manager so that it is closed::

        async with await client.send_live_message(request) as session:
            async for response in session:
                ...
    """

    def __init__(
        self,
        stream: LiveStream,
        *,
        to_request: Callable[[SendMessageRequest], StreamRequest] = (
            lambda request: StreamRequest(request=request)
        ),
    ) -> None:
        self._stream = stream
        self._to_request = to_request
        self._closed = False
        self._active_iter: AsyncIterator[StreamResponse] | None = None
        self._task_id: str | None = None
        self._context_id: str | None = None

    @property
    def task_id(self) -> str | None:
        """The bound task ID once observed on the stream, else `None`."""
        return self._task_id

    @property
    def context_id(self) -> str | None:
        """The bound context ID once observed on the stream, else `None`."""
        return self._context_id

    async def send(self, request: SendMessageRequest) -> None:
        """Sends a message to the task the stream is bound to.

        The message's `task_id` may be left empty.

        Over JSON-RPC and REST each call sends a `SendMessage` request with
        `returnImmediately: true`, reuses the opening call's context without
        running client interceptors or plugins of its own, and raises if the
        call fails. Known differences from gRPC on those bindings:

        - When no turn is running on the task, `SendMessage` with
          `returnImmediately: true` answers at the agent's first event, so
          `send()` returns at that event.
        - When a turn is running on an agent that does not accept live input,
          `send()` is handled as `SendMessage` and queued as the next turn
          rather than declined with a `StreamError`.
        - A push notification config on a later `send()` follows the
          `SendMessage` rule (ignored when push notifications are unsupported)
          rather than the live stream's strict check.
        """
        if self._closed:
            raise A2AClientError('The live session is closed')
        await self._stream.send(self._to_request(request))

    async def done_sending(self) -> None:
        """Tells the agent no more messages follow; responses keep coming."""
        if self._closed:
            raise A2AClientError('The live session is closed')
        await self._stream.done_sending()

    async def __aiter__(self) -> AsyncIterator[StreamResponse]:
        """Yields what the agent sends until the stream ends."""
        if self._closed:
            return
        iterator = aiter(self._stream.responses())
        self._active_iter = iterator
        try:
            async for response in iterator:
                if response.WhichOneof('payload') is None:
                    # Spec §3.2.3: ignore unrecognized StreamResponse payloads.
                    continue
                self._record_ids(response)
                yield response
        finally:
            self._active_iter = None
            aclose = getattr(iterator, 'aclose', None)
            if aclose is not None:
                await aclose()

    def _record_ids(self, response: StreamResponse) -> None:
        kind = response.WhichOneof('payload')
        if kind == 'task':
            self._task_id = self._task_id or response.task.id or None
            self._context_id = (
                self._context_id or response.task.context_id or None
            )
        elif kind == 'message':
            self._task_id = self._task_id or response.message.task_id or None
            self._context_id = (
                self._context_id or response.message.context_id or None
            )
        elif kind in ('status_update', 'artifact_update', 'message_update'):
            event = getattr(response, kind)
            self._task_id = self._task_id or event.task_id or None
            self._context_id = self._context_id or event.context_id or None

    async def close(self) -> None:
        """Ends the stream. The A2A task keeps running.

        Safe to call multiple times; a reader in another asyncio task sees
        the stream end.
        """
        if self._closed:
            return
        self._closed = True
        try:
            await self._stream.close()
        finally:
            if self._active_iter is not None:
                aclose = getattr(self._active_iter, 'aclose', None)
                if aclose is not None:
                    # Another task may be actively advancing the generator;
                    # `_stream.close()` above ends that read cleanly.
                    with contextlib.suppress(RuntimeError):
                        await aclose()

    async def __aenter__(self) -> Self:
        """Returns the open session."""
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        """Closes the stream."""
        await self.close()
