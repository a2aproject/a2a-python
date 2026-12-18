"""`SendLiveMessage` over the HTTP bindings (REST and JSON-RPC).

Each HTTP call carries one `StreamRequest`. A `subscribe`, or a `request`
whose message has no task ID, opens an SSE stream of the task's events. A
`request` whose message has a task ID is a follow-up call: the message is
delivered to that task and the answer is one `StreamResponse` holding the
task. A failed call answers with the binding's ordinary error response,
which the transport raises as its mapped error.
"""

import asyncio
import contextlib

from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from typing import Any

from a2a.client.errors import A2AClientError
from a2a.client.transports.base import LiveStream, stream_request_tenant
from a2a.types.a2a_pb2 import StreamRequest, StreamResponse


OpenStream = Callable[[StreamRequest], AsyncGenerator[StreamResponse]]
"""Sends a request that opens a stream and yields the stream's responses."""

SendFollowUp = Callable[[StreamRequest], Awaitable[StreamResponse]]
"""Makes a follow-up call and returns its one response."""

_END = object()


def _is_follow_up(request: StreamRequest) -> bool:
    """Whether an HTTP call carrying `request` is a follow-up call.

    A follow-up is a `request` whose message has a task ID. Every other call
    is sent on the stream path.
    """
    return request.WhichOneof('payload') == 'request' and bool(
        request.request.message.task_id
    )


def _task_id(response: StreamResponse) -> str:
    """The task a stream response belongs to, or '' if it names none."""
    kind = response.WhichOneof('payload')
    if kind == 'task':
        return response.task.id
    if kind in ('status_update', 'artifact_update', 'message_update'):
        return getattr(response, kind).task_id
    return ''


class HttpLiveStream(LiveStream):
    """A live stream made of separate HTTP calls.

    The opening call runs in the background from construction on, and its
    responses are queued for `responses()`. An opening message with a task ID
    is a follow-up call: its single answer, the task, is the only response
    and the stream then ends; a failed call is raised from `responses()`.

    `send()` makes one follow-up call per message and waits for its answer,
    so messages are delivered in the order they were sent. It first waits
    for the stream's first response, so the opening request is applied
    first, and a message without a task ID is sent to the stream's task. If
    the call fails, `send()` raises the transport's mapped error. Nothing is
    queued into `responses()` for a follow-up, since the open stream carries
    the task's events.
    """

    def __init__(
        self,
        first: StreamRequest,
        open_stream: OpenStream,
        send_follow_up: SendFollowUp,
    ) -> None:
        self._open_stream = open_stream
        self._send_follow_up = send_follow_up
        self._queue: asyncio.Queue[Any] = asyncio.Queue()
        self._closed = asyncio.Event()
        # Set once the opening call has answered, ended or the stream closed.
        self._opened = asyncio.Event()
        self._send_lock = asyncio.Lock()
        self._done_sending = False
        self._ended = False
        self._terminal_error: BaseException | None = None
        self._reading = False
        self._drained = False
        # The task the stream is bound to, once known.
        self._task_id = (
            first.subscribe.id
            if first.WhichOneof('payload') == 'subscribe'
            else ''
        )
        self._tenant = stream_request_tenant(first)
        self._pump = asyncio.ensure_future(self._run(first))

    async def _run(self, first: StreamRequest) -> None:
        try:
            if not _is_follow_up(first):
                async with contextlib.aclosing(
                    self._open_stream(first)
                ) as events:
                    async for response in events:
                        if response.WhichOneof('payload') is None:
                            # Spec §3.2.3: ignore unrecognized StreamResponse
                            # payloads before marking the stream open.
                            continue
                        self._task_id = self._task_id or _task_id(response)
                        self._queue.put_nowait(response)
                        self._opened.set()
            else:
                self._queue.put_nowait(await self._follow_up(first))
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
            request = self._for_task(request)
            if not _is_follow_up(request):
                raise A2AClientError(
                    "send() needs a message for the stream's task"
                )
            await self._follow_up(request)

    async def _follow_up(self, request: StreamRequest) -> StreamResponse:
        """Makes a follow-up call and returns its answer, which holds the task."""
        response = await self._send_follow_up(request)
        if response.WhichOneof('payload') != 'task':
            raise A2AClientError('The follow-up call did not return a task')
        return response

    def _for_task(self, request: StreamRequest) -> StreamRequest:
        """Returns `request` with the stream's task ID and tenant when omitted.

        Over HTTP a message without a task ID would create a new task, and a
        follow-up without the opening tenant would not reach a tenant-scoped
        task.
        """
        if request.WhichOneof('payload') != 'request':
            return request
        needs_task = bool(
            self._task_id
            and request.request.HasField('message')
            and not request.request.message.task_id
        )
        needs_tenant = bool(self._tenant and not stream_request_tenant(request))
        if not needs_task and not needs_tenant:
            return request
        bound = StreamRequest()
        bound.CopyFrom(request)
        if needs_task:
            bound.request.message.task_id = self._task_id
        if needs_tenant:
            bound.tenant = self._tenant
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
