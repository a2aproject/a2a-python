"""Serves one `SendLiveMessage` stream for `DefaultRequestHandlerV2`."""

from __future__ import annotations

import asyncio
import logging

from contextlib import aclosing
from typing import TYPE_CHECKING, Any, NoReturn, cast

from google.protobuf.json_format import MessageToDict
from google.protobuf.struct_pb2 import Struct

from a2a.plugins._sentinels import STREAM_END, StreamEnd
from a2a.plugins.types import ServerRequest, ServerResponse
from a2a.server.cluster.work_queue import WorkItem
from a2a.types.a2a_pb2 import (
    SendMessageRequest,
    StreamError,
    StreamRequest,
    Task,
)
from a2a.utils.errors import (
    A2A_ERROR_MAPPING,
    A2AError,
    InternalError,
    InvalidParamsError,
    TaskGenerationMismatchError,
    UnsupportedOperationError,
)
from a2a.utils.extension_validator import validate_required_extensions
from a2a.utils.proto_utils import validate_proto_required_fields
from a2a.utils.task import (
    apply_send_configuration,
    get_task_context_id,
    is_final_event,
)


if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterator, Awaitable

    from a2a.server.agent_execution import RequestContext
    from a2a.server.cluster.version import TaskVersion
    from a2a.server.cluster.work_queue import Admission, Outcome
    from a2a.server.context import ServerCallContext
    from a2a.server.events import TaskEvent
    from a2a.server.request_handlers.default_request_handler_v2 import (
        DefaultRequestHandlerV2,
    )
    from a2a.types.a2a_pb2 import SendMessageConfiguration


logger = logging.getLogger(__name__)

_METHOD = 'send_live_message'
_END = object()
# Task events buffered for a slow client. Past that the stream stops reading
# the task, whose subscriber queue then drops the stream with an error.
_BUFFER = 64
# Bounds queued StreamError responses to prevent unbounded memory growth if a
# slow client floods invalid requests without reading responses.
_ERROR_BUFFER = 128
# Decline codes a follow-up call reports as `UnsupportedOperationError`.
_UNSUPPORTED_CODES = frozenset(
    {'FAILED_PRECONDITION', 'UNAVAILABLE', 'RESOURCE_EXHAUSTED'}
)
# Seconds a stream whose task ended waits to report input still on its way.
_SETTLE_TIMEOUT = 10.0


class LiveStreamHandler:
    """One `SendLiveMessage` call.

    The first recognized request binds the stream to one task: a `request`
    sends the first message, and a `subscribe` attaches without one. Every
    later request is a message for that task. The stream carries the task's
    events (visible to every stream of the task) and `StreamError`s for this
    connection's own requests (visible only here). It ends when the task
    reaches a terminal state.

    Per A2A 1.1 §3.3.4, streaming capability and required-extension validation
    run before reading the first request, and opening tenant binding runs
    before ``before_handler_run`` plugin hooks so plugins observe the resolved
    tenant on ``context``.
    """

    def __init__(
        self, handler: DefaultRequestHandlerV2, context: ServerCallContext
    ) -> None:
        self._handler = handler
        self._context = context
        self._task_id = ''
        self._tenant = ''
        # Task events, this connection's errors, then _END or what ended it.
        self._out: asyncio.Queue[Any] = asyncio.Queue()
        self._room = asyncio.Semaphore(_BUFFER)
        self._error_room = asyncio.Semaphore(_ERROR_BUFFER)
        self._reports: set[asyncio.Task[Any]] = set()
        self._accepting: asyncio.Task[Any] | None = None
        self._opening_admission: tuple[Admission, str] | None = None
        self._opening_error: StreamError | None = None

    async def run(
        self, requests: AsyncIterator[StreamRequest]
    ) -> AsyncGenerator[TaskEvent | StreamError, None]:
        """Yields what the stream sends, reading `requests` as they come."""
        # Spec §3.3.4: check streaming capability before waiting for requests.
        self._check_call()
        requests = aiter(requests)
        first: StreamRequest | None = None
        async for request in requests:
            if request.WhichOneof('payload') in ('request', 'subscribe'):
                first = request
                break
            # Spec §3.2.3: emit StreamError on unrecognized payload without
            # terminating the stream.
            yield StreamError(
                task_id='',
                code='INVALID_ARGUMENT',
                message='Unknown request payload',
            )
        if first is None:
            return

        # Bind the opening request's tenant before plugin hooks run so
        # plugins observe the resolved tenant on `self._context`.
        self._bind_opening_tenant(first)

        plugins = self._handler.plugins
        if not plugins.has_server_hooks:
            async with aclosing(self._serve(first, requests)) as items:
                async for item in items:
                    yield item
            return
        request = ServerRequest(
            _METHOD, first, self._context, self._handler.agent_card
        )
        await plugins.before_handler_run(request)
        error: BaseException | None = None
        try:
            async with aclosing(self._serve(first, requests)) as items:
                while True:
                    item = await plugins.wrap_server_call(
                        request, lambda: anext(items, STREAM_END)
                    )
                    if isinstance(item, StreamEnd):
                        break
                    await plugins.after_handler_run(
                        ServerResponse(
                            _METHOD,
                            item,
                            self._context,
                            is_stream_event=True,
                            is_final=False,
                        )
                    )
                    yield item
        except (Exception, asyncio.CancelledError) as e:
            error = e
            raise
        finally:
            await plugins.after_handler_run(
                ServerResponse(_METHOD, None, self._context, error=error)
            )

    async def send_input(self, request: StreamRequest) -> Task:
        """Serves one follow-up call: a message for an existing task.

        No stream is bound: the task is the one the message names, and the
        message is checked and submitted exactly as a later request of a
        stream would be. Returns the stored task once the message is saved;
        raises on every failure.
        """
        self._check_call()
        self._bind_input(request)
        plugins = self._handler.plugins
        if not plugins.has_server_hooks:
            return await self._serve_input(request)
        server_request = ServerRequest(
            _METHOD, request, self._context, self._handler.agent_card
        )
        await plugins.before_handler_run(server_request)
        try:
            result = await plugins.wrap_server_call(
                server_request, lambda: self._serve_input(request)
            )
        except (Exception, asyncio.CancelledError) as e:
            await plugins.after_handler_run(
                ServerResponse(_METHOD, None, self._context, error=e)
            )
            raise
        await plugins.after_handler_run(
            ServerResponse(_METHOD, result, self._context)
        )
        return result

    def _check_call(self) -> None:
        """Refuses the call if the agent cannot serve live messages."""
        if not self._handler.agent_card.capabilities.streaming:
            raise UnsupportedOperationError(
                message='Streaming is not supported by the agent'
            )
        if getattr(self._handler, '_validate_required_extensions', False):
            validate_required_extensions(
                self._context.requested_extensions, self._handler.agent_card
            )

    def _bind_input(self, request: StreamRequest) -> None:
        """Binds a follow-up call to the task and tenant its request names."""
        params = request.request
        task_id = get_task_context_id(params)[0]
        if request.WhichOneof('payload') != 'request' or not task_id:
            raise InvalidParamsError(
                message='A follow-up call needs a message or artifact update '
                'with a task ID'
            )
        self._task_id = task_id
        tenant = _request_tenant(request, params.tenant)
        if tenant is None:
            raise InvalidParamsError(
                message='The request and its payload name different tenants'
            )
        existing = self._context.tenant
        if existing and tenant and tenant != existing:
            raise InvalidParamsError(
                message='The request tenant does not match the call context tenant'
            )
        self._tenant = existing or tenant
        self._context.tenant = self._tenant

    async def _serve_input(self, request: StreamRequest) -> Task:
        validated = self._validate_followup(request)
        if isinstance(validated, StreamError):
            _raise_decline(validated)
        params, reference = validated
        admission = await self._submit_followup(params)
        error, _ = await self._until_saved(admission, reference, follow_up=True)
        if error is not None:
            _raise_decline(error)
        task = await self._handler.task_streams.get(
            self._task_id, self._context
        )
        return apply_send_configuration(task, params.configuration)

    def _bind_opening_tenant(self, first: StreamRequest) -> None:
        payload_tenant = (
            first.subscribe.tenant
            if first.WhichOneof('payload') == 'subscribe'
            else first.request.tenant
        )
        tenant = _request_tenant(first, payload_tenant)
        if tenant is None:
            raise InvalidParamsError(
                message='The request and its payload name different tenants'
            )
        existing = self._context.tenant
        if existing and tenant and tenant != existing:
            raise InvalidParamsError(
                message='The request tenant does not match the call context tenant'
            )
        resolved = existing or tenant
        self._tenant = resolved
        self._context.tenant = resolved

    async def _serve(
        self, first: StreamRequest, requests: AsyncIterator[StreamRequest]
    ) -> AsyncGenerator[TaskEvent | StreamError, None]:
        downlink, config, expects_opening = await self._open(first)
        pump: asyncio.Task[None] | None = None
        uplink: asyncio.Task[None] | None = None
        try:
            if expects_opening:
                opening = await self._opening_event(downlink, config)
                if opening is None:
                    return
                yield opening
                if is_final_event(opening):
                    # Direct reply or already-terminal task: nothing further
                    # runs, but the opening message may still be declined.
                    self._report_opening()
                    async for error in self._settle(None):
                        yield error
                    return
            pump = asyncio.create_task(self._pump(downlink))
            uplink = self._start_uplink(requests)
            while (item := await self._out.get()) is not _END:
                if isinstance(item, BaseException):
                    raise item
                if isinstance(item, StreamError):
                    self._error_room.release()
                else:
                    self._room.release()
                yield item
            async for error in self._settle(uplink):
                yield error
        finally:
            if self._opening_admission is not None:
                _cancel(self._opening_admission[0].outcome)
            tasks = [
                task
                for task in (pump, uplink, self._accepting, *self._reports)
                if task is not None
            ]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await downlink.aclose()

    async def _opening_event(
        self,
        downlink: AsyncGenerator[TaskEvent, None],
        config: SendMessageConfiguration | None,
    ) -> TaskEvent | None:
        """The stream's first event, or None if the task sent none."""
        opening = await anext(downlink, None)
        if opening is None:
            return None
        if is_final_event(opening):
            rejected = await self._opening_rejection()
            if rejected is not None and rejected.code == 'FAILED_PRECONDITION':
                # The task ended before it took the opening message.
                raise UnsupportedOperationError(message=rejected.message)
        if isinstance(opening, Task):
            # The opening request's historyLength and taskView apply to it alone.
            opening = apply_send_configuration(opening, config)
        return opening

    async def _pump(self, downlink: AsyncGenerator[TaskEvent, None]) -> None:
        end: Any = _END
        try:
            async for event in downlink:
                await self._room.acquire()
                self._out.put_nowait(event)
        except asyncio.CancelledError:
            raise
        except BaseException as e:  # noqa: BLE001
            end = e
        self._out.put_nowait(end)

    async def _put_error(self, error: StreamError) -> None:
        await self._error_room.acquire()
        self._out.put_nowait(error)

    def _start_uplink(
        self, requests: AsyncIterator[StreamRequest]
    ) -> asyncio.Task[None]:
        """Starts reading later requests, once the client has the snapshot."""
        self._report_opening()
        return asyncio.create_task(self._read_uplink(requests))

    def _report_opening(self) -> None:
        """Reports the opening message's error, if it has or gets one."""
        if self._opening_error is not None:
            self._spawn_error_put(self._opening_error)
            self._opening_error = None
        if self._opening_admission is not None:
            self._report_unread(*self._opening_admission)
            self._opening_admission = None

    async def _opening_rejection(self) -> StreamError | None:
        """Why the opening message was declined, if it was.

        Waits, up to the settle timeout, for the outcome of an opening that
        this replica admitted.
        """
        if self._opening_error is not None:
            return self._opening_error
        if self._opening_admission is None:
            return None
        admission, reference = self._opening_admission
        outcome = admission.outcome
        if not isinstance(outcome, asyncio.Future):
            return None
        await asyncio.wait({outcome}, timeout=_SETTLE_TIMEOUT)
        if not outcome.done():
            return None
        return self._outcome_error(outcome, reference)

    def _spawn_error_put(self, error: StreamError) -> None:
        task = asyncio.create_task(self._put_error(error))
        self._reports.add(task)
        task.add_done_callback(self._reports.discard)

    async def _settle(
        self, uplink: asyncio.Task[None] | None
    ) -> AsyncGenerator[StreamError, None]:
        """Yields the errors for input still on its way when the task ended."""
        if uplink is not None:
            uplink.cancel()
            await asyncio.gather(uplink, return_exceptions=True)
        deadline = asyncio.get_running_loop().time() + _SETTLE_TIMEOUT
        while True:
            while not self._out.empty():
                item = self._out.get_nowait()
                if isinstance(item, StreamError):
                    self._error_room.release()
                    yield item
            pending = {
                t
                for t in (self._accepting, *self._reports)
                if t is not None and not t.done()
            }
            if not pending:
                break
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                break
            # Drain `_out` whenever a task finishes or an error is queued so a
            # report waiting on `_error_room` can never deadlock against `_out`.
            await asyncio.wait(
                pending,
                timeout=min(remaining, 0.05),
                return_when=asyncio.FIRST_COMPLETED,
            )
        while not self._out.empty():
            item = self._out.get_nowait()
            if isinstance(item, StreamError):
                self._error_room.release()
                yield item

    # --- Opening ------------------------------------------------------------

    async def _open(
        self, first: StreamRequest
    ) -> tuple[
        AsyncGenerator[TaskEvent, None],
        SendMessageConfiguration | None,
        bool,
    ]:
        """Binds the stream to a task; returns `(downlink, config, expects_opening)`."""
        if first.WhichOneof('payload') == 'subscribe':
            downlink, expects_opening = await self._open_subscribe(first)
            return downlink, None, expects_opening
        params = first.request
        validate_proto_required_fields(params)
        new_task = not get_task_context_id(params)[0]
        (
            self._task_id,
            prepared,
        ) = await self._handler._validate_send_request(  # noqa: SLF001
            params, self._context, strict_push_config=True, live=True
        )
        admission = await self._submit(
            params, streaming=True, prepared=prepared
        )
        config = params.configuration
        if new_task:
            return self._open_new_task(admission, params), config, True
        reference = _reference(params)
        if admission.events is not None:
            # This replica owns the task and opens the stream itself.
            self._opening_admission = (admission, reference)
            return admission.events, config, True
        self._opening_error, saved_version = await self._until_saved(
            admission, reference
        )
        return (
            self._handler.task_streams.attach_live(
                self._task_id, self._context, after=saved_version
            ),
            config,
            True,
        )

    async def _open_subscribe(
        self, first: StreamRequest
    ) -> tuple[AsyncGenerator[TaskEvent, None], bool]:
        params = first.subscribe
        validate_proto_required_fields(params)
        task, _ = await self._handler.task_streams.get_non_terminal(
            params.id, self._context
        )
        self._task_id = params.id
        if (
            params.HasField('last_seen_generation')
            and await self._handler.task_streams.can_resume_from_generation()
            and 0 < params.last_seen_generation <= task.generation
        ):
            # Resume after last_seen_generation with no initial snapshot.
            return (
                self._handler.task_streams.resume_live_from_generation(
                    self._task_id, params.last_seen_generation, self._context
                ),
                False,
            )
        return (
            self._handler.task_streams.attach_live(
                self._task_id, self._context
            ),
            True,
        )

    async def _open_new_task(
        self, admission: Admission, params: SendMessageRequest
    ) -> AsyncGenerator[TaskEvent, None]:
        if admission.events is not None:
            async with aclosing(admission.events) as events:
                async for event in events:
                    yield event
            return
        # Another replica runs the new task: keep one continuous event-stream
        # subscription open across turns so no mid-stream Task snapshot is
        # duplicated and no events between Turn 1 and Turn 2 are dropped.
        async with aclosing(
            self._handler.forwarded_live_new_task_events(
                self._task_id, admission, params, self._context
            )
        ) as events:
            async for event in events:
                yield event

    # --- Uplink -------------------------------------------------------------

    async def _read_uplink(
        self, requests: AsyncIterator[StreamRequest]
    ) -> None:
        try:
            async for request in requests:
                # Shielded: the end of the stream waits for it rather than
                # cancelling a request that was already read.
                accepting = asyncio.ensure_future(
                    self._accept_and_report(request)
                )
                self._accepting = accepting
                await asyncio.shield(accepting)
                self._accepting = None
        except asyncio.CancelledError:
            raise
        except BaseException as e:  # noqa: BLE001
            # Surface transport/iterator failures to _serve instead of hanging.
            self._out.put_nowait(e)

    async def _accept_and_report(self, request: StreamRequest) -> None:
        error = await self._accept(request)
        if error is not None:
            await self._put_error(error)

    def _validate_followup(
        self, request: StreamRequest
    ) -> tuple[SendMessageRequest, str] | StreamError:
        """Validates a later StreamRequest; returns `(params, ref)` or a `StreamError`."""
        kind = request.WhichOneof('payload')
        if kind == 'subscribe':
            return self._error(
                'INVALID_ARGUMENT',
                'subscribe is only valid as the first request of a stream',
            )
        if kind != 'request':
            return self._error('INVALID_ARGUMENT', 'Unknown request payload')
        params = SendMessageRequest()
        params.CopyFrom(request.request)
        reference = _reference(params)
        error = self._check_followup_fields(request, params, reference)
        if error is not None:
            return error
        return params, reference

    def _check_followup_fields(
        self,
        request: StreamRequest,
        params: SendMessageRequest,
        reference: str,
    ) -> StreamError | None:
        tenant = _request_tenant(request, params.tenant)
        if tenant is None:
            return self._error(
                'INVALID_ARGUMENT',
                'The request and its payload name different tenants',
                reference,
            )
        # Empty tenant on a later message inherits the stream's bound tenant.
        if tenant and tenant != self._tenant:
            return self._error(
                'INVALID_ARGUMENT',
                f'This stream is bound to tenant {self._tenant!r}',
                reference,
            )
        if not params.HasField('message') and not params.artifact_updates:
            return self._error(
                'INVALID_ARGUMENT', 'Message is required', reference
            )
        task_id = get_task_context_id(params)[0]
        if task_id and task_id != self._task_id:
            return self._error(
                'INVALID_ARGUMENT',
                f'This stream is bound to task {self._task_id}',
                reference,
            )
        return None

    async def _accept(self, request: StreamRequest) -> StreamError | None:
        """Sends one later request to the task; returns why it was declined."""
        validated = self._validate_followup(request)
        if isinstance(validated, StreamError):
            return validated
        params, reference = validated
        try:
            admission = await self._submit_followup(params)
        except Exception as e:  # noqa: BLE001
            return self._error_for(e, reference)
        self._report_unread(admission, reference)
        return None

    async def _submit_followup(self, params: SendMessageRequest) -> Admission:
        """Checks a validated later message for the task and submits it."""
        if params.HasField('message'):
            params.message.task_id = self._task_id
        # Updates that omit the task ID apply to the bound task, like messages.
        for update in params.artifact_updates:
            update.task_id = update.task_id or self._task_id
        validate_proto_required_fields(params)
        await self._handler._validate_send_request(  # noqa: SLF001
            params, self._context, strict_push_config=True, live=True
        )
        return await self._submit(params)

    async def _submit(
        self,
        params: SendMessageRequest,
        *,
        streaming: bool = False,
        prepared: RequestContext | None = None,
    ) -> Admission:
        return await self._handler._submit_work(  # noqa: SLF001
            WorkItem(
                task_id=self._task_id,
                request=params,
                call_context=self._context,
                streaming=streaming,
                live=True,
            ),
            prepared,
        )

    async def _until_saved(
        self,
        admission: Admission,
        reference: str,
        *,
        follow_up: bool = False,
    ) -> tuple[StreamError | None, TaskVersion | None]:
        """Waits until the message is saved; returns `(error, saved_version)`.

        On a stream, an input saved but never read is reported on the stream
        later. For a follow-up call nothing is reported after the save, and
        an `A2AError` the outcome raises is raised as it is.
        """
        outcome = asyncio.ensure_future(_await_present(admission.outcome))
        saved = asyncio.ensure_future(_await_present(admission.turn_start))
        saved_version: TaskVersion | None = None
        try:
            await asyncio.wait(
                {outcome, saved}, return_when=asyncio.FIRST_COMPLETED
            )
            if saved.done() and not saved.cancelled() and not saved.exception():
                saved_version = saved.result()
            elif saved.done() and (saved.cancelled() or saved.exception()):
                # Never saved: the outcome says why.
                await asyncio.wait({outcome})
            if outcome.done():
                if follow_up:
                    _raise_a2a_error(outcome)
                error = self._outcome_error(outcome, reference)
                if error is not None:
                    return error, None
        except BaseException:
            outcome.cancel()
            raise
        finally:
            saved.cancel()
        if follow_up:
            outcome.cancel()
        else:
            self._report_unread(admission, reference, outcome)
        return None, saved_version

    def _report_unread(
        self,
        admission: Admission,
        reference: str,
        outcome: asyncio.Future[Any] | None = None,
    ) -> None:
        """Sends the error, if the agent never gets the input."""
        if outcome is None:
            outcome = asyncio.ensure_future(_await_present(admission.outcome))

        async def report() -> None:
            await asyncio.wait({outcome})
            error = self._outcome_error(outcome, reference)
            if error is not None:
                await self._put_error(error)

        task = asyncio.create_task(report())
        self._reports.add(task)
        task.add_done_callback(self._reports.discard)
        task.add_done_callback(lambda _: outcome.cancel())

    # --- Errors -------------------------------------------------------------

    def _outcome_error(
        self, outcome: asyncio.Future[Any], reference: str
    ) -> StreamError | None:
        """The error a finished outcome reports, if any."""
        if outcome.cancelled():
            return None
        exception = outcome.exception()
        if exception is not None:
            return self._error_for(exception, reference)
        result: Outcome = outcome.result()
        if result.stream_error is None:
            return None
        error = StreamError()
        error.CopyFrom(result.stream_error)
        error.task_id = self._task_id
        error.reference_id = reference
        return error

    def _error_for(self, error: BaseException, reference: str) -> StreamError:
        if isinstance(error, A2AError):
            metadata: dict[str, Any] | None = None
            if error.data:
                metadata = dict(error.data)
            return self._error(
                _grpc_code(error), error.message, reference, metadata=metadata
            )
        logger.error('Live input failed', exc_info=error)
        return self._error('INTERNAL', 'Internal error', reference)

    def _error(
        self,
        code: str,
        message: str,
        reference: str = '',
        *,
        metadata: dict[str, Any] | None = None,
    ) -> StreamError:
        err = StreamError(
            task_id=self._task_id,
            code=code,
            message=message,
            reference_id=reference,
        )
        if metadata:
            meta = Struct()
            meta.update(metadata)
            err.metadata.CopyFrom(meta)
        return err


def _request_tenant(request: StreamRequest, payload_tenant: str) -> str | None:
    """The tenant a request names; None if it and its payload disagree."""
    if request.tenant and payload_tenant and request.tenant != payload_tenant:
        return None
    return request.tenant or payload_tenant


def _reference(params: SendMessageRequest) -> str:
    """The `StreamError.reference_id` for a request: its message, else its first artifact."""
    if params.HasField('message') or not params.artifact_updates:
        return params.message.message_id
    return params.artifact_updates[0].artifact.artifact_id


def _grpc_code(error: A2AError) -> str:
    """The gRPC code of an error, or of the closest error it subclasses."""
    for error_type in type(error).__mro__:
        mapping = A2A_ERROR_MAPPING.get(cast('type[A2AError]', error_type))
        if mapping is not None:
            return mapping.grpc_status
    return 'INTERNAL'


def _raise_a2a_error(outcome: asyncio.Future[Any]) -> None:
    """Raises the `A2AError` a finished outcome failed with, if any."""
    if outcome.cancelled():
        return
    exception = outcome.exception()
    if isinstance(exception, A2AError):
        raise exception


def _raise_decline(error: StreamError) -> NoReturn:
    """Raises the exception a follow-up call reports for a declined message."""
    if error.code == 'INVALID_ARGUMENT':
        raise InvalidParamsError(message=error.message)
    if error.code == 'ABORTED':
        data = (
            MessageToDict(error.metadata) if error.HasField('metadata') else {}
        )
        data.pop('reason', None)
        raise TaskGenerationMismatchError(
            message=error.message or None, data=data or None
        )
    if error.code in _UNSUPPORTED_CODES:
        raise UnsupportedOperationError(message=error.message)
    raise InternalError


async def _await_present(awaitable: Awaitable[Any] | None) -> Any:
    assert awaitable is not None  # noqa: S101
    return await awaitable


def _cancel(awaitable: Awaitable[Any] | None) -> None:
    if isinstance(awaitable, asyncio.Future):
        awaitable.cancel()
