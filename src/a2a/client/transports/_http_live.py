"""`SendLiveMessage` over the HTTP bindings (REST and JSON-RPC).

The opening `StreamRequest` opens an SSE stream via `SendLiveMessage` (A2A 1.1
sections 5.9, 9.4.9, 11.3.1, 11.7). Each later `send()` delivers a
`SendMessageRequest` via `SendMessage` with `returnImmediately: true` and
expects a `Task` response. A failed call answers with the binding's ordinary
error response, which the transport raises as its mapped error.
"""

import asyncio
import contextlib

from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from typing import Any

from a2a.client.errors import A2AClientError
from a2a.client.transports.base import LiveStream, stream_request_tenant
from a2a.types.a2a_pb2 import (
    SendMessageRequest,
    SendMessageResponse,
    StreamRequest,
    StreamResponse,
)
from a2a.utils.task import get_task_context_id


OpenStream = Callable[[StreamRequest], AsyncGenerator[StreamResponse]]
"""Sends the opening `StreamRequest` and yields the stream's responses."""

SendMessage = Callable[[SendMessageRequest], Awaitable[SendMessageResponse]]
"""Sends a later `SendMessageRequest` with `SendMessage` and returns its response."""

_END = object()


def _task_id(response: StreamResponse) -> str:
    """The task a stream response belongs to, or '' if it names none."""
    kind = response.WhichOneof('payload')
    if kind == 'task':
        return response.task.id
    if kind in ('status_update', 'artifact_update', 'message_update'):
        return getattr(response, kind).task_id
    return ''


class HttpLiveStream(LiveStream):
    """A live stream over HTTP: one opening SSE stream plus `SendMessage` sends.

    Every opening `StreamRequest` (new task, existing task, or subscription)
    opens an SSE stream in the background from construction on, and its
    responses are queued for `responses()`. A failed opening call is raised
    from `responses()` and from any waiting `send()`.

    `send()` serializes later messages, waits for the stream's first event
    (except for a `subscribe` carrying `last_seen_generation`, where the server
    may send no opening snapshot), and sends each message via `SendMessage`
    with `returnImmediately: true`, the session's tenant, and the session's
    task ID when omitted. If the call fails, `send()` raises the transport's
    mapped error. Nothing is queued into `responses()` for a `send()`, since
    the open stream carries the task's events.
    """

    def __init__(
        self,
        first: StreamRequest,
        open_stream: OpenStream,
        send_message: SendMessage,
    ) -> None:
        self._open_stream = open_stream
        self._send_message = send_message
        self._queue: asyncio.Queue[Any] = asyncio.Queue()
        self._closed = asyncio.Event()
        # Set once the opening call has produced a task event, ended, or closed
        # (or immediately for a subscribe resuming from last_seen_generation).
        self._opened = asyncio.Event()
        self._send_lock = asyncio.Lock()
        self._done_sending = False
        self._ended = False
        self._terminal_error: BaseException | None = None
        self._reading = False
        self._drained = False
        payload = first.WhichOneof('payload')
        if payload == 'subscribe':
            self._task_id = first.subscribe.id
            if (
                first.subscribe.HasField('last_seen_generation')
                and self._task_id
            ):
                self._opened.set()
        elif payload == 'request':
            self._task_id = get_task_context_id(first.request)[0]
        else:
            self._task_id = ''
        self._tenant = stream_request_tenant(first)
        self._pump = asyncio.ensure_future(self._run(first))

    async def _run(self, first: StreamRequest) -> None:
        try:
            async with contextlib.aclosing(self._open_stream(first)) as events:
                async for response in events:
                    kind = response.WhichOneof('payload')
                    if kind is None:
                        # Spec §3.2.3: ignore unrecognized StreamResponse
                        # payloads before marking the stream open.
                        continue
                    if kind == 'message':
                        # A direct Message reply creates no task and ends the
                        # session; break so `finally` marks `_ended` before
                        # waking any waiting `send()`.
                        self._queue.put_nowait(response)
                        break
                    self._task_id = self._task_id or _task_id(response)
                    self._queue.put_nowait(response)
                    self._opened.set()
        except Exception as e:  # noqa: BLE001
            self._terminal_error = e
            self._queue.put_nowait(e)
        finally:
            self._ended = True
            self._opened.set()
            self._queue.put_nowait(_END)

    def _raise_cannot_send(self) -> None:
        if self._done_sending:
            raise A2AClientError('Cannot send after done_sending()')
        if self._closed.is_set():
            raise A2AClientError('The live stream has ended')
        if self._ended:
            if self._terminal_error is not None:
                raise self._terminal_error
            raise A2AClientError('The live stream has ended')

    async def send(self, request: StreamRequest) -> None:
        async with self._send_lock:
            self._raise_cannot_send()
            await self._opened.wait()
            self._raise_cannot_send()
            message_request = self._build_send_request(request)
            response = await self._send_message(message_request)
            if response.WhichOneof('payload') != 'task':
                raise A2AClientError(
                    'The SendMessage call did not return a task'
                )

    def _build_send_request(self, request: StreamRequest) -> SendMessageRequest:
        """Validates `request` and builds a fresh `SendMessageRequest` for it."""
        if request.WhichOneof('payload') != 'request':
            raise A2AClientError(
                "send() needs a message or artifact update for the stream's task"
            )
        inner = request.request
        if not inner.HasField('message') and not inner.artifact_updates:
            raise A2AClientError(
                "send() needs a message or artifact update for the stream's task"
            )
        if request.tenant and inner.tenant and request.tenant != inner.tenant:
            raise A2AClientError(
                'The request and its payload name different tenants'
            )
        tenant = request.tenant or inner.tenant
        if tenant and tenant != self._tenant:
            if self._tenant:
                raise A2AClientError(
                    f'The live stream is bound to tenant {self._tenant!r}, '
                    f'not {tenant!r}'
                )
            raise A2AClientError(
                f'The live stream has no tenant; cannot send for tenant '
                f'{tenant!r}'
            )
        named_tasks = {
            tid
            for tid in (
                inner.message.task_id if inner.HasField('message') else '',
                *(u.task_id for u in inner.artifact_updates),
            )
            if tid
        }
        if self._task_id and any(tid != self._task_id for tid in named_tasks):
            raise A2AClientError(
                f'The live stream is bound to task {self._task_id!r}'
            )
        if len(named_tasks) > 1:
            raise A2AClientError('The request names more than one task')
        resolved_task_id = self._task_id or get_task_context_id(inner)[0]
        if not resolved_task_id:
            raise A2AClientError(
                "send() needs a message or artifact update for the stream's task"
            )
        bound = SendMessageRequest()
        bound.CopyFrom(inner)
        bound.configuration.return_immediately = True
        resolved_tenant = tenant or self._tenant
        if resolved_tenant:
            bound.tenant = resolved_tenant
        if bound.HasField('message') and not bound.message.task_id:
            bound.message.task_id = resolved_task_id
        for update in bound.artifact_updates:
            update.task_id = update.task_id or resolved_task_id
        return bound

    async def done_sending(self) -> None:
        if self._closed.is_set():
            raise A2AClientError('The live stream has ended')
        self._done_sending = True

    async def responses(self) -> AsyncIterator[StreamResponse]:
        if self._reading:
            raise A2AClientError('Live stream responses are already being read')
        if self._drained:
            return
        self._reading = True
        try:
            while True:
                item = await self._queue.get()
                if item is _END or self._closed.is_set():
                    self._drained = True
                    return
                if isinstance(item, BaseException):
                    self._drained = True
                    raise item
                yield item
        finally:
            self._reading = False

    async def close(self) -> None:
        if self._closed.is_set():
            return
        self._closed.set()
        self._opened.set()
        # Wakes a reader waiting in responses().
        self._queue.put_nowait(_END)
        self._pump.cancel()
        await asyncio.gather(self._pump, return_exceptions=True)
