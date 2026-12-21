"""Unit and recovery tests for DefaultRequestHandlerV2 live message handling."""

import asyncio
import contextlib

from collections.abc import AsyncGenerator, Callable
from typing import Any

import pytest

from a2a.helpers.proto_helpers import new_task_from_user_message
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.cluster.work_queue import (
    Admission,
    InMemoryWorkQueue,
    TaskClaim,
    WorkItem,
)
from a2a.server.context import ServerCallContext
from a2a.server.events import EventQueue, TaskEvent
from a2a.server.request_handlers import DefaultRequestHandlerV2
from a2a.server.tasks import TaskUpdater
from a2a.server.tasks.inmemory_task_store import InMemoryTaskStore
from a2a.types import (
    AgentCapabilities,
    AgentCard,
    Artifact,
    GetTaskRequest,
    Message,
    Part,
    Role,
    SendMessageConfiguration,
    SendMessageRequest,
    StreamError,
    StreamRequest,
    Task,
    TaskArtifactUpdateEvent,
    TaskState,
    TaskStatusUpdateEvent,
)
from a2a.utils.errors import InternalError, UnsupportedOperationError
from tests.server._faulty_store import FaultInjectingVersionedStore


_CTX = ServerCallContext(protocol_version='1.1')


class _LiveAgent(AgentExecutor):
    def __init__(
        self,
        *,
        init_artifact: bool = False,
        turn_entered: asyncio.Event | None = None,
        hold_turn: asyncio.Event | None = None,
    ) -> None:
        self._init_artifact = init_artifact
        self._turn_entered = turn_entered
        self._hold_turn = hold_turn
        self.turns: list[tuple[str | None, list[str]]] = []
        self.contexts: list[tuple[str | None, list[str]]] = []

    @property
    def supports_live_input(self) -> bool:
        return True

    async def execute(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        if context.current_task is None:
            assert context.message is not None
            task = new_task_from_user_message(context.message)
            await event_queue.enqueue_event(task)
            updater = TaskUpdater(event_queue, task.id, task.context_id)
            if self._init_artifact:
                await updater.add_artifact(
                    [Part(text='init')], artifact_id='a1'
                )
            await updater.requires_input()
            return
        if self._turn_entered is not None:
            self._turn_entered.set()
        if self._hold_turn is not None:
            await self._hold_turn.wait()
        self.turns.append(
            (
                context.message.message_id if context.message else None,
                [u.artifact.artifact_id for u in context.artifact_updates],
            )
        )
        self.contexts.append(
            (
                context.context_id,
                [u.context_id for u in context.artifact_updates],
            )
        )
        updater = TaskUpdater(
            event_queue, str(context.task_id), context.context_id or ''
        )
        if context.message and context.get_user_input() == 'finish':
            await updater.complete()
        else:
            await updater.requires_input()

    async def cancel(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        del context, event_queue


def _user_msg(
    message_id: str,
    text: str,
    *,
    task_id: str = '',
    context_id: str = '',
) -> Message:
    return Message(
        message_id=message_id,
        role=Role.ROLE_USER,
        task_id=task_id,
        context_id=context_id,
        parts=[Part(text=text)],
    )


def _art_update(
    artifact_id: str,
    text: str,
    *,
    task_id: str = '',
    context_id: str = '',
    append: bool = False,
) -> TaskArtifactUpdateEvent:
    return TaskArtifactUpdateEvent(
        task_id=task_id,
        context_id=context_id,
        append=append,
        artifact=Artifact(artifact_id=artifact_id, parts=[Part(text=text)]),
    )


@contextlib.asynccontextmanager
async def _live_handler(
    agent: AgentExecutor,
    *,
    task_store: Any = None,
    work_queue: Any = None,
    user_artifacts: bool = True,
) -> AsyncGenerator[DefaultRequestHandlerV2, None]:
    handler = DefaultRequestHandlerV2(
        agent_executor=agent,
        task_store=task_store or InMemoryTaskStore(),
        work_queue=work_queue,
        agent_card=AgentCard(
            name='live-test',
            capabilities=AgentCapabilities(
                streaming=True, user_artifacts=user_artifacts
            ),
        ),
    )
    try:
        yield handler
    finally:
        await handler.aclose()


class _LiveStreamRunner:
    def __init__(
        self,
        handler: DefaultRequestHandlerV2,
        ctx: ServerCallContext,
        first: SendMessageRequest,
    ) -> None:
        self._handler = handler
        self._ctx = ctx
        self._requests: asyncio.Queue[StreamRequest | None] = asyncio.Queue()
        self._requests.put_nowait(StreamRequest(request=first))
        self._changed = asyncio.Event()
        self._runner: asyncio.Task[None] | None = None
        self.events: list[TaskEvent | StreamError] = []
        self.task_id = ''
        self.context_id = ''

    async def _feed(self) -> AsyncGenerator[StreamRequest, None]:
        while (item := await self._requests.get()) is not None:
            yield item

    async def _consume(self) -> None:
        async for ev in self._handler.on_send_live_message(
            self._feed(), self._ctx
        ):
            self.events.append(ev)
            if isinstance(ev, Task) and not self.task_id:
                self.task_id, self.context_id = ev.id, ev.context_id
            self._changed.set()

    async def __aenter__(self) -> '_LiveStreamRunner':
        self._runner = asyncio.create_task(self._consume())
        return self

    async def __aexit__(self, *_: object) -> None:
        self._requests.put_nowait(None)
        if self._runner is not None:
            self._runner.cancel()
            await asyncio.gather(self._runner, return_exceptions=True)

    def send(self, req: SendMessageRequest) -> None:
        self._requests.put_nowait(StreamRequest(request=req))

    async def wait_event(
        self,
        pred: Callable[[TaskEvent | StreamError], bool],
        *,
        since: int = 0,
    ) -> int:
        async def _scan() -> int:
            idx = since
            while True:
                while idx < len(self.events):
                    if pred(self.events[idx]):
                        return idx + 1
                    idx += 1
                self._changed.clear()
                if idx == len(self.events):
                    await self._changed.wait()

        return await asyncio.wait_for(_scan(), timeout=5)

    async def wait_artifact(self, artifact_id: str, *, since: int = 0) -> int:
        return await self.wait_event(
            lambda ev: (
                isinstance(ev, TaskArtifactUpdateEvent)
                and ev.artifact.artifact_id == artifact_id
            ),
            since=since,
        )

    async def wait_input_required(self, *, since: int = 0) -> int:
        return await self.wait_event(
            lambda ev: (
                isinstance(ev, TaskStatusUpdateEvent)
                and ev.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
            ),
            since=since,
        )

    async def finish(self) -> None:
        self._requests.put_nowait(None)
        assert self._runner is not None
        await asyncio.wait_for(self._runner, timeout=5)


@pytest.mark.timeout(10)
@pytest.mark.asyncio
async def test_live_handler_conflict_resumes_and_partial_stops_without_stream_error() -> (
    None
):
    """Live handler resumes mid-request conflicts and settles partial saves without StreamError."""
    store = FaultInjectingVersionedStore()
    agent = _LiveAgent(init_artifact=True)
    async with (
        _live_handler(agent, task_store=store) as handler,
        _LiveStreamRunner(
            handler, _CTX, SendMessageRequest(message=_user_msg('m1', 'start'))
        ) as live,
    ):
        pos = await live.wait_input_required()
        snap = await handler.on_get_task(GetTaskRequest(id=live.task_id), _CTX)

        # m2 succeeds (call 4), a1 append conflicts once (call 5 -> 6),
        # a2 conflicts once (call 7 -> 8).
        store.fail_on_calls = {5, 7}
        live.send(
            SendMessageRequest(
                message=_user_msg(
                    'm2',
                    'go',
                    task_id=live.task_id,
                    context_id=live.context_id,
                ),
                artifact_updates=[
                    _art_update(
                        'a1',
                        'chunk',
                        task_id=live.task_id,
                        context_id=live.context_id,
                        append=True,
                    ),
                    _art_update(
                        'a2',
                        'new',
                        task_id=live.task_id,
                        context_id=live.context_id,
                    ),
                ],
                configuration=SendMessageConfiguration(
                    if_generation_match=snap.generation
                ),
            )
        )
        pos = await live.wait_artifact('a2', since=pos)
        await live.wait_input_required(since=pos)

        def _open_req(msg_id: str, text: str, art_id: str) -> StreamRequest:
            return StreamRequest(
                request=SendMessageRequest(
                    message=_user_msg(
                        msg_id,
                        text,
                        task_id=live.task_id,
                        context_id=live.context_id,
                    ),
                    artifact_updates=[
                        _art_update(
                            art_id,
                            'lost',
                            task_id=live.task_id,
                            context_id=live.context_id,
                        )
                    ],
                )
            )

        # Partial save exhausting retries via on_open_live_stream settles cleanly.
        store.always_fail_artifacts = {'a3'}
        s1 = handler.on_open_live_stream(
            _open_req('m3', 'partial-exhaust', 'a3'), _CTX
        )
        async with contextlib.aclosing(s1):
            ack1 = await asyncio.wait_for(anext(s1), timeout=5)
        assert isinstance(ack1, Task)
        assert [m.message_id for m in ack1.history] == ['m1', 'm2', 'm3']
        assert [a.artifact_id for a in ack1.artifacts] == ['a1', 'a2']

        # Partial save reaching terminal state settles cleanly without StreamError.
        async def _cancel_in_store() -> None:
            stored = await store.get(live.task_id, _CTX)
            assert stored is not None
            canceled = Task()
            canceled.CopyFrom(stored.task)
            canceled.status.state = TaskState.TASK_STATE_CANCELED
            canceled.generation += 1
            await store.save(
                canceled,
                event=None,
                prev=stored.task,
                prev_version=stored.version,
                context=_CTX,
            )

        a4_call = store.calls + 2
        store.fail_on_calls = {a4_call}
        store.on_fail = {a4_call: _cancel_in_store}
        s2 = handler.on_open_live_stream(
            _open_req('m4', 'partial-terminal', 'a4'), _CTX
        )
        async with contextlib.aclosing(s2):
            events2 = [ev async for ev in s2]
        assert len(events2) == 1
        assert isinstance(events2[0], Task)
        ack2 = events2[0]
        assert ack2.status.state == TaskState.TASK_STATE_CANCELED
        assert [m.message_id for m in ack2.history] == ['m1', 'm2', 'm3', 'm4']
        assert [a.artifact_id for a in ack2.artifacts] == ['a1', 'a2']

        await live.finish()

        assert not any(isinstance(ev, StreamError) for ev in live.events)
        a1_events = [
            ev
            for ev in live.events
            if isinstance(ev, TaskArtifactUpdateEvent)
            and ev.artifact.artifact_id == 'a1'
        ]
        assert len(a1_events) == 2
        assert agent.turns == [('m2', ['a1', 'a2'])]


@pytest.mark.timeout(10)
@pytest.mark.asyncio
async def test_live_artifacts_only_omitting_context_id_infers_task_context_id() -> (
    None
):
    """Artifacts-only live requests omitting context_id infer task.context_id."""
    agent = _LiveAgent()
    async with _live_handler(agent) as handler:
        t1 = await handler.on_message_send(
            SendMessageRequest(message=_user_msg('m1', 'start')), _CTX
        )
        assert isinstance(t1, Task)

        async with _LiveStreamRunner(
            handler,
            _CTX,
            SendMessageRequest(
                artifact_updates=[
                    _art_update('open-art', 'o', task_id=t1.id, context_id='')
                ]
            ),
        ) as live:
            pos = await live.wait_input_required()
            live.send(
                SendMessageRequest(
                    artifact_updates=[
                        _art_update(
                            'later-art', 'l', task_id=t1.id, context_id=''
                        )
                    ]
                )
            )
            pos = await live.wait_artifact('later-art', since=pos)
            await live.wait_input_required(since=pos)
            live.send(
                SendMessageRequest(
                    message=_user_msg('m-fin', 'finish', task_id=t1.id)
                )
            )
            await live.finish()

        assert len(agent.contexts) >= 2
        for ctx_id, art_ctx_ids in agent.contexts[:2]:
            assert ctx_id == t1.context_id
            assert art_ctx_ids == [t1.context_id]
        status_events = [
            ev for ev in live.events if isinstance(ev, TaskStatusUpdateEvent)
        ]
        assert status_events
        assert all(ev.context_id == t1.context_id for ev in status_events)


@pytest.mark.timeout(10)
@pytest.mark.asyncio
@pytest.mark.parametrize('path', ['opening', 'later_request'])
async def test_live_rejects_artifact_updates_before_required_field_validation(
    path: str,
) -> None:
    """Capabilities.user_artifacts is checked before required fields on all live paths."""
    async with _live_handler(_LiveAgent(), user_artifacts=False) as handler:
        if path == 'opening':

            async def _opening_only() -> AsyncGenerator[StreamRequest, None]:
                yield StreamRequest(
                    request=SendMessageRequest(
                        message=Message(
                            role=Role.ROLE_USER, parts=[Part(text='hi')]
                        ),
                        artifact_updates=[
                            TaskArtifactUpdateEvent(
                                artifact=Artifact(artifact_id='a1')
                            )
                        ],
                    )
                )

            with pytest.raises(UnsupportedOperationError):
                async for _ in handler.on_send_live_message(
                    _opening_only(), _CTX
                ):
                    pass
            return

        async with _LiveStreamRunner(
            handler, _CTX, SendMessageRequest(message=_user_msg('m0', 'start'))
        ) as live:
            pos = await live.wait_input_required()
            live.send(
                SendMessageRequest(
                    artifact_updates=[
                        TaskArtifactUpdateEvent(
                            task_id=live.task_id,
                            artifact=Artifact(artifact_id='a1'),
                        )
                    ]
                )
            )
            await live.wait_event(
                lambda ev: isinstance(ev, StreamError), since=pos
            )
            errors = [ev for ev in live.events if isinstance(ev, StreamError)]
            assert len(errors) == 1
            assert errors[0].code == 'FAILED_PRECONDITION'

            live.send(
                SendMessageRequest(
                    message=_user_msg('m-fin', 'finish', task_id=live.task_id)
                )
            )
            await live.finish()


class _Claim(TaskClaim):
    def __init__(self) -> None:
        self._callbacks: list[Callable[[], None]] = []

    def hold(self, on_lost: Callable[[], None]) -> None:
        self._callbacks.append(on_lost)

    async def release(self, on_lost: Callable[[], None]) -> None:
        with contextlib.suppress(ValueError):
            self._callbacks.remove(on_lost)

    async def turn_started(self) -> None:
        pass

    async def turn_ended(self) -> None:
        pass

    def lose(self) -> None:
        for cb in list(self._callbacks):
            cb()


class _ClaimableWorkQueue(InMemoryWorkQueue):
    def __init__(self) -> None:
        super().__init__()
        self.claim = _Claim()

    async def submit(self, item: WorkItem) -> Admission:
        assert self._worker is not None
        async with self._task_locks.acquire(item.task_id):
            return await self._worker.handle(item, self.claim)


@pytest.mark.timeout(10)
@pytest.mark.asyncio
async def test_live_stream_raises_internal_error_when_claim_lost() -> None:
    """Losing the task claim mid-turn interrupts open live streams with InternalError."""
    turn_entered = asyncio.Event()
    hold_turn = asyncio.Event()
    wq = _ClaimableWorkQueue()
    agent = _LiveAgent(turn_entered=turn_entered, hold_turn=hold_turn)
    async with (
        _live_handler(agent, work_queue=wq) as handler,
        _LiveStreamRunner(
            handler, _CTX, SendMessageRequest(message=_user_msg('m0', 'start'))
        ) as live,
    ):
        await live.wait_input_required()
        live.send(
            SendMessageRequest(
                message=_user_msg('m1', 'work', task_id=live.task_id)
            )
        )
        await asyncio.wait_for(turn_entered.wait(), timeout=5)
        wq.claim.lose()
        with pytest.raises(InternalError):
            await live.finish()
