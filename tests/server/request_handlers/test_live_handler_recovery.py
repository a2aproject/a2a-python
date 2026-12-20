"""Unit and recovery tests for DefaultRequestHandlerV2 live message handling."""

import asyncio
import contextlib
import contextvars

from collections.abc import AsyncGenerator, Callable
from typing import Any

import pytest

from a2a.helpers.proto_helpers import new_task_from_user_message
from a2a.server.agent_execution import AgentExecutor, RequestContext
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
from a2a.utils.errors import UnsupportedOperationError
from tests.server._faulty_store import FaultInjectingVersionedStore


@pytest.mark.timeout(10)
@pytest.mark.asyncio
async def test_live_handler_conflict_resumes_and_partial_stops_without_stream_error() -> (
    None
):
    """Live handler resumes mid-request conflicts and settles partial saves without StreamError."""

    class _RecordingLiveAgent(AgentExecutor):
        @property
        def supports_live_input(self) -> bool:
            return True

        def __init__(self) -> None:
            self.turns: list[tuple[str | None, list[str]]] = []

        async def execute(
            self, context: RequestContext, event_queue: EventQueue
        ) -> None:
            task = context.current_task
            if task is None:
                assert context.message is not None
                task = new_task_from_user_message(context.message)
                await event_queue.enqueue_event(task)
                updater = TaskUpdater(event_queue, task.id, task.context_id)
                await updater.add_artifact(
                    [Part(text='init')], artifact_id='a1'
                )
                await updater.requires_input()
                return
            self.turns.append(
                (
                    context.message.message_id if context.message else None,
                    [u.artifact.artifact_id for u in context.artifact_updates],
                )
            )
            updater = TaskUpdater(
                event_queue, str(context.task_id), str(context.context_id)
            )
            if context.message and context.get_user_input() == 'finish':
                await updater.complete()
            else:
                await updater.requires_input()

        async def cancel(
            self, context: RequestContext, event_queue: EventQueue
        ) -> None:
            del context, event_queue

    store = FaultInjectingVersionedStore()
    agent = _RecordingLiveAgent()
    handler = DefaultRequestHandlerV2(
        agent_executor=agent,
        task_store=store,
        agent_card=AgentCard(
            name='live-conflict-probe',
            capabilities=AgentCapabilities(streaming=True, user_artifacts=True),
        ),
    )
    ctx = ServerCallContext(protocol_version='1.1')
    requests: asyncio.Queue[StreamRequest | None] = asyncio.Queue()
    events: list[TaskEvent | StreamError] = []
    ready = asyncio.Event()
    saw_a2 = asyncio.Event()
    task_id = ''
    context_id = ''

    async def _feed() -> AsyncGenerator[StreamRequest, None]:
        while (item := await requests.get()) is not None:
            yield item

    requests.put_nowait(
        StreamRequest(
            request=SendMessageRequest(
                message=Message(
                    message_id='m1',
                    role=Role.ROLE_USER,
                    parts=[Part(text='start')],
                )
            )
        )
    )

    async def _consume() -> None:
        nonlocal task_id, context_id
        async for ev in handler.on_send_live_message(_feed(), ctx):
            events.append(ev)
            if isinstance(ev, Task) and not task_id:
                task_id, context_id = ev.id, ev.context_id
            if (
                isinstance(ev, TaskStatusUpdateEvent)
                and ev.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
            ):
                ready.set()
            if (
                isinstance(ev, TaskArtifactUpdateEvent)
                and ev.artifact.artifact_id == 'a2'
            ):
                saw_a2.set()

    runner = asyncio.create_task(_consume())
    try:
        await asyncio.wait_for(ready.wait(), timeout=5)
        snap = await handler.on_get_task(GetTaskRequest(id=task_id), ctx)

        # m2 succeeds (call 4), a1 append conflicts once (call 5 -> 6),
        # a2 conflicts once (call 7 -> 8).
        store.fail_on_calls = {5, 7}
        requests.put_nowait(
            StreamRequest(
                request=SendMessageRequest(
                    message=Message(
                        message_id='m2',
                        role=Role.ROLE_USER,
                        task_id=task_id,
                        context_id=context_id,
                        parts=[Part(text='go')],
                    ),
                    artifact_updates=[
                        TaskArtifactUpdateEvent(
                            task_id=task_id,
                            context_id=context_id,
                            append=True,
                            artifact=Artifact(
                                artifact_id='a1', parts=[Part(text='chunk')]
                            ),
                        ),
                        TaskArtifactUpdateEvent(
                            task_id=task_id,
                            context_id=context_id,
                            artifact=Artifact(
                                artifact_id='a2', parts=[Part(text='new')]
                            ),
                        ),
                    ],
                    configuration=SendMessageConfiguration(
                        if_generation_match=snap.generation
                    ),
                )
            )
        )
        await asyncio.wait_for(saw_a2.wait(), timeout=5)
        ready.clear()
        await asyncio.wait_for(ready.wait(), timeout=5)

        # Partial save exhausting retries via on_open_live_stream settles cleanly.
        store.always_fail_artifacts = {'a3'}
        s1 = handler.on_open_live_stream(
            StreamRequest(
                request=SendMessageRequest(
                    message=Message(
                        message_id='m3',
                        role=Role.ROLE_USER,
                        task_id=task_id,
                        context_id=context_id,
                        parts=[Part(text='partial-exhaust')],
                    ),
                    artifact_updates=[
                        TaskArtifactUpdateEvent(
                            task_id=task_id,
                            context_id=context_id,
                            artifact=Artifact(
                                artifact_id='a3', parts=[Part(text='lost')]
                            ),
                        )
                    ],
                )
            ),
            ctx,
        )
        async with contextlib.aclosing(s1):
            ack1 = await asyncio.wait_for(anext(s1), timeout=5)
        assert isinstance(ack1, Task)
        assert [m.message_id for m in ack1.history] == ['m1', 'm2', 'm3']
        assert [a.artifact_id for a in ack1.artifacts] == ['a1', 'a2']

        # Partial save reaching terminal state settles cleanly without StreamError.
        async def _cancel_in_store() -> None:
            stored = await store.get(task_id, ctx)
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
                context=ctx,
            )

        a4_call = store.calls + 2
        store.fail_on_calls = {a4_call}
        store.on_fail = {a4_call: _cancel_in_store}
        s2 = handler.on_open_live_stream(
            StreamRequest(
                request=SendMessageRequest(
                    message=Message(
                        message_id='m4',
                        role=Role.ROLE_USER,
                        task_id=task_id,
                        context_id=context_id,
                        parts=[Part(text='partial-terminal')],
                    ),
                    artifact_updates=[
                        TaskArtifactUpdateEvent(
                            task_id=task_id,
                            context_id=context_id,
                            artifact=Artifact(
                                artifact_id='a4', parts=[Part(text='lost')]
                            ),
                        )
                    ],
                )
            ),
            ctx,
        )
        async with contextlib.aclosing(s2):
            events2 = [ev async for ev in s2]
        assert len(events2) == 1
        assert isinstance(events2[0], Task)
        ack2 = events2[0]
        assert ack2.status.state == TaskState.TASK_STATE_CANCELED
        assert [m.message_id for m in ack2.history] == ['m1', 'm2', 'm3', 'm4']
        assert [a.artifact_id for a in ack2.artifacts] == ['a1', 'a2']

        requests.put_nowait(None)
        await asyncio.wait_for(runner, timeout=5)

        assert not any(isinstance(ev, StreamError) for ev in events)
        a1_events = [
            ev
            for ev in events
            if isinstance(ev, TaskArtifactUpdateEvent)
            and ev.artifact.artifact_id == 'a1'
        ]
        assert len(a1_events) == 2  # initial agent add + single client append
        assert agent.turns == [('m2', ['a1', 'a2'])]
    finally:
        requests.put_nowait(None)
        runner.cancel()
        await asyncio.gather(runner, return_exceptions=True)
        await handler.aclose()


@pytest.mark.timeout(10)
@pytest.mark.asyncio
async def test_live_artifacts_only_omitting_context_id_infers_task_context_id() -> (
    None
):
    """Artifacts-only live requests omitting context_id infer task.context_id."""
    seen_contexts: list[tuple[str | None, list[str]]] = []

    class _ContextAgent(AgentExecutor):
        @property
        def supports_live_input(self) -> bool:
            return True

        async def execute(
            self, context: RequestContext, event_queue: EventQueue
        ) -> None:
            task = context.current_task
            if task is None:
                assert context.message is not None
                task = new_task_from_user_message(context.message)
                await event_queue.enqueue_event(task)
                await TaskUpdater(
                    event_queue, task.id, task.context_id
                ).requires_input()
                return
            seen_contexts.append(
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

    handler = DefaultRequestHandlerV2(
        agent_executor=_ContextAgent(),
        task_store=InMemoryTaskStore(),
        agent_card=AgentCard(
            name='live-context-id',
            capabilities=AgentCapabilities(streaming=True, user_artifacts=True),
        ),
    )
    ctx = ServerCallContext(protocol_version='1.1')
    try:
        t1 = await handler.on_message_send(
            SendMessageRequest(
                message=Message(
                    message_id='m1',
                    role=Role.ROLE_USER,
                    parts=[Part(text='start')],
                )
            ),
            ctx,
        )
        assert isinstance(t1, Task)

        # 1. HTTP live opening omitting context_id
        http_stream = handler.on_open_live_stream(
            StreamRequest(
                request=SendMessageRequest(
                    artifact_updates=[
                        TaskArtifactUpdateEvent(
                            task_id=t1.id,
                            context_id='',
                            artifact=Artifact(
                                artifact_id='http-art', parts=[Part(text='h')]
                            ),
                        )
                    ]
                )
            ),
            ctx,
        )
        async with contextlib.aclosing(http_stream):
            ack = await asyncio.wait_for(anext(http_stream), timeout=5)
            assert isinstance(ack, Task)
            assert ack.context_id == t1.context_id
            async for ev in http_stream:
                if (
                    isinstance(ev, TaskStatusUpdateEvent)
                    and ev.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
                ):
                    break

        # 2. Live opening with artifacts-only request omitting context_id,
        # followed by a later stream request omitting context_id.
        requests: asyncio.Queue[StreamRequest | None] = asyncio.Queue()
        events: list[TaskEvent | StreamError] = []
        ready = asyncio.Event()
        saw_later_art = asyncio.Event()

        async def _feed() -> AsyncGenerator[StreamRequest, None]:
            while (item := await requests.get()) is not None:
                yield item

        requests.put_nowait(
            StreamRequest(
                request=SendMessageRequest(
                    artifact_updates=[
                        TaskArtifactUpdateEvent(
                            task_id=t1.id,
                            context_id='',
                            artifact=Artifact(
                                artifact_id='open-art', parts=[Part(text='o')]
                            ),
                        )
                    ]
                )
            )
        )

        async def _consume() -> None:
            async for ev in handler.on_send_live_message(_feed(), ctx):
                events.append(ev)
                if (
                    isinstance(ev, TaskStatusUpdateEvent)
                    and ev.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
                ):
                    ready.set()
                if (
                    isinstance(ev, TaskArtifactUpdateEvent)
                    and ev.artifact.artifact_id == 'later-art'
                ):
                    saw_later_art.set()

        runner = asyncio.create_task(_consume())
        try:
            await asyncio.wait_for(ready.wait(), timeout=5)
            ready.clear()
            requests.put_nowait(
                StreamRequest(
                    request=SendMessageRequest(
                        artifact_updates=[
                            TaskArtifactUpdateEvent(
                                task_id=t1.id,
                                context_id='',
                                artifact=Artifact(
                                    artifact_id='later-art',
                                    parts=[Part(text='l')],
                                ),
                            )
                        ]
                    )
                )
            )
            await asyncio.wait_for(saw_later_art.wait(), timeout=5)
            await asyncio.wait_for(ready.wait(), timeout=5)
            requests.put_nowait(
                StreamRequest(
                    request=SendMessageRequest(
                        message=Message(
                            message_id='m-fin',
                            role=Role.ROLE_USER,
                            task_id=t1.id,
                            parts=[Part(text='finish')],
                        )
                    )
                )
            )
            requests.put_nowait(None)
            await asyncio.wait_for(runner, timeout=5)
        finally:
            requests.put_nowait(None)
            runner.cancel()
            await asyncio.gather(runner, return_exceptions=True)

        # Wait for the HTTP input turn as well (all 3 artifacts-only turns ran).
        assert len(seen_contexts) >= 3
        for ctx_id, art_ctx_ids in seen_contexts[:3]:
            assert ctx_id == t1.context_id
            assert art_ctx_ids == [t1.context_id]
        status_events = [
            ev for ev in events if isinstance(ev, TaskStatusUpdateEvent)
        ]
        assert status_events
        assert all(ev.context_id == t1.context_id for ev in status_events)
    finally:
        await handler.aclose()


@pytest.mark.timeout(10)
@pytest.mark.asyncio
@pytest.mark.parametrize('path', ['opening', 'http_opening', 'later_request'])
async def test_live_rejects_artifact_updates_before_required_field_validation(
    path: str,
) -> None:
    """Capabilities.user_artifacts is checked before required fields on all live paths."""

    class _WaitingAgent(AgentExecutor):
        @property
        def supports_live_input(self) -> bool:
            return True

        async def execute(
            self, context: RequestContext, event_queue: EventQueue
        ) -> None:
            task = context.current_task
            if task is None:
                assert context.message is not None
                task = new_task_from_user_message(context.message)
                await event_queue.enqueue_event(task)
            updater = TaskUpdater(
                event_queue, str(context.task_id), str(context.context_id)
            )
            if context.message and context.get_user_input() == 'finish':
                await updater.complete()
            else:
                await updater.requires_input()

        async def cancel(
            self, context: RequestContext, event_queue: EventQueue
        ) -> None:
            del context, event_queue

    handler = DefaultRequestHandlerV2(
        agent_executor=_WaitingAgent(),
        task_store=InMemoryTaskStore(),
        agent_card=AgentCard(
            name='no-user-artifacts',
            capabilities=AgentCapabilities(
                streaming=True, user_artifacts=False
            ),
        ),
    )
    ctx = ServerCallContext(protocol_version='1.1')
    incomplete_art = TaskArtifactUpdateEvent(
        artifact=Artifact(artifact_id='a1')  # required `parts` omitted
    )
    try:
        if path == 'opening':

            async def _opening_only() -> AsyncGenerator[StreamRequest, None]:
                yield StreamRequest(
                    request=SendMessageRequest(
                        message=Message(
                            role=Role.ROLE_USER,
                            parts=[Part(text='hi')],
                        ),
                        artifact_updates=[incomplete_art],
                    )
                )

            with pytest.raises(UnsupportedOperationError):
                async for _ in handler.on_send_live_message(
                    _opening_only(), ctx
                ):
                    pass
            return

        # Open a valid task to test later stream requests & HTTP input call.
        requests: asyncio.Queue[StreamRequest | None] = asyncio.Queue()
        ready = asyncio.Event()
        saw_err = asyncio.Event()
        errors: list[StreamError] = []
        task_id = ''

        async def _feed() -> AsyncGenerator[StreamRequest, None]:
            while (item := await requests.get()) is not None:
                yield item

        requests.put_nowait(
            StreamRequest(
                request=SendMessageRequest(
                    message=Message(
                        message_id='m0',
                        role=Role.ROLE_USER,
                        parts=[Part(text='start')],
                    )
                )
            )
        )

        async def _consume() -> None:
            nonlocal task_id
            async for ev in handler.on_send_live_message(_feed(), ctx):
                if isinstance(ev, Task) and not task_id:
                    task_id = ev.id
                if (
                    isinstance(ev, TaskStatusUpdateEvent)
                    and ev.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
                ):
                    ready.set()
                if isinstance(ev, StreamError):
                    errors.append(ev)
                    saw_err.set()

        runner = asyncio.create_task(_consume())
        try:
            await asyncio.wait_for(ready.wait(), timeout=5)
            bad_later = TaskArtifactUpdateEvent(
                task_id=task_id, artifact=Artifact(artifact_id='a1')
            )
            if path == 'http_opening':
                with pytest.raises(UnsupportedOperationError):
                    async for _ in handler.on_open_live_stream(
                        StreamRequest(
                            request=SendMessageRequest(
                                artifact_updates=[bad_later]
                            )
                        ),
                        ctx,
                    ):
                        pass
            else:
                requests.put_nowait(
                    StreamRequest(
                        request=SendMessageRequest(artifact_updates=[bad_later])
                    )
                )
                await asyncio.wait_for(saw_err.wait(), timeout=5)
                assert len(errors) == 1
                assert errors[0].code == 'FAILED_PRECONDITION'

            requests.put_nowait(
                StreamRequest(
                    request=SendMessageRequest(
                        message=Message(
                            message_id='m-fin',
                            role=Role.ROLE_USER,
                            task_id=task_id,
                            parts=[Part(text='finish')],
                        )
                    )
                )
            )
            requests.put_nowait(None)
            await asyncio.wait_for(runner, timeout=5)
        finally:
            requests.put_nowait(None)
            runner.cancel()
            await asyncio.gather(runner, return_exceptions=True)
    finally:
        await handler.aclose()


@pytest.mark.timeout(15)
@pytest.mark.asyncio
@pytest.mark.parametrize('gate_point', ['before_set_turn', 'mid_sql_write'])
async def test_live_input_aclose_during_database_claim_turn_started_clears_turn_running(
    tmp_path: Any,
    gate_point: str,
) -> None:
    """Cancelling consumer during `DatabaseClaim.turn_started()` must leave `turn_running` False in memory and DB."""
    from a2a.server.cluster.database_event_stream import (
        DatabaseTaskEventStream,
    )
    from a2a.server.cluster.database_work_queue import DatabaseWorkQueue
    from a2a.server.models import Base, TaskClaimModel
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import create_async_engine

    class _SimpleLiveAgent(AgentExecutor):
        @property
        def supports_live_input(self) -> bool:
            return True

        async def execute(
            self, context: RequestContext, event_queue: EventQueue
        ) -> None:
            task = context.current_task
            if task is None:
                assert context.message is not None
                task = new_task_from_user_message(context.message)
                await event_queue.enqueue_event(task)
            updater = TaskUpdater(event_queue, task.id, task.context_id)
            await updater.requires_input()

        async def cancel(
            self, context: RequestContext, event_queue: EventQueue
        ) -> None:
            del context, event_queue

    db_url = f'sqlite+aiosqlite:///{tmp_path / "wq.db"}'
    engine = create_async_engine(db_url)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    store = InMemoryTaskStore()
    stream = DatabaseTaskEventStream(engine, create_table=False)
    wq = DatabaseWorkQueue(
        engine, replica_name='replica-1', create_table=False, poll_interval=0.02
    )
    card = AgentCard(
        name='live-turn-claim',
        capabilities=AgentCapabilities(streaming=True, user_artifacts=True),
    )
    handler = DefaultRequestHandlerV2(
        agent_executor=_SimpleLiveAgent(),
        task_store=store,
        agent_card=card,
        event_stream=stream,
        work_queue=wq,
    )
    await wq.start()
    ctx = ServerCallContext(protocol_version='1.1')

    q: asyncio.Queue[StreamRequest | None] = asyncio.Queue()
    ready = asyncio.Event()
    task_id = ''
    q.put_nowait(
        StreamRequest(
            request=SendMessageRequest(
                message=Message(
                    role=Role.ROLE_USER,
                    message_id='m0',
                    parts=[Part(text='start')],
                )
            )
        )
    )

    async def _gen() -> AsyncGenerator[StreamRequest, None]:
        while (item := await q.get()) is not None:
            yield item

    async def _consume() -> None:
        nonlocal task_id
        async for ev in handler.on_send_live_message(_gen(), ctx):
            if isinstance(ev, Task) and not task_id:
                task_id = ev.id
            if (
                isinstance(ev, TaskStatusUpdateEvent)
                and ev.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
            ):
                ready.set()

    turn1_ended = asyncio.Event()
    gate_entered = asyncio.Event()
    gate_release = asyncio.Event()
    orig_set_turn = wq._claim_mgr._set_turn  # noqa: SLF001
    orig_retry = wq._retry  # noqa: SLF001
    gate_next_start = False
    gate_this_retry: contextvars.ContextVar[bool] = contextvars.ContextVar(
        'gate_this_retry', default=False
    )

    async def _wrapped_set_turn(c: Any) -> None:
        nonlocal gate_next_start
        running = c.turn_wanted
        token: contextvars.Token[bool] | None = None
        if running and gate_next_start:
            gate_next_start = False
            if gate_point == 'before_set_turn':
                gate_entered.set()
                await gate_release.wait()
            else:
                token = gate_this_retry.set(True)
        elif (
            not running
            and gate_point == 'mid_sql_write'
            and gate_entered.is_set()
        ):
            # Let the in-flight start write finish while the clearing call
            # queues behind it on `turn_lock`.
            gate_release.set()
        try:
            await orig_set_turn(c)
        finally:
            if token is not None:
                gate_this_retry.reset(token)
        if not running:
            turn1_ended.set()

    async def _wrapped_retry(operation: Callable[[], Any]) -> Any:
        if gate_this_retry.get():
            gate_this_retry.set(False)
            gate_entered.set()
            await gate_release.wait()
        return await orig_retry(operation)

    wq._claim_mgr._set_turn = _wrapped_set_turn  # type: ignore[method-assign]  # noqa: SLF001
    wq._retry = _wrapped_retry  # type: ignore[method-assign]  # noqa: SLF001

    stream_task = asyncio.create_task(_consume())
    try:
        await asyncio.wait_for(ready.wait(), timeout=5)
        await asyncio.wait_for(turn1_ended.wait(), timeout=5)
        claim = wq._claims[task_id]  # noqa: SLF001
        assert claim.turn_running is False
        gate_next_start = True

        async def _open_first() -> None:
            stream = handler.on_open_live_stream(
                StreamRequest(
                    request=SendMessageRequest(
                        message=Message(
                            role=Role.ROLE_USER,
                            message_id='m1',
                            task_id=task_id,
                            parts=[Part(text='next')],
                        )
                    )
                ),
                ctx,
            )
            async with contextlib.aclosing(stream):
                await anext(stream)

        input_task = asyncio.create_task(_open_first())
        await asyncio.wait_for(gate_entered.wait(), timeout=5)

        active = await handler._active_task_registry.get(task_id)  # noqa: SLF001
        assert active is not None
        orig_release_claim = active._release_claim  # noqa: SLF001

        async def _release_after_db_commit() -> None:
            gate_release.set()
            if wq._running:  # noqa: SLF001
                await asyncio.gather(
                    *list(wq._running),  # noqa: SLF001
                    return_exceptions=True,
                )
            await orig_release_claim()

        active._release_claim = _release_after_db_commit  # type: ignore[method-assign]  # noqa: SLF001
        await asyncio.wait_for(active.aclose(), timeout=5)
        await asyncio.gather(input_task, return_exceptions=True)

        if wq._running:  # noqa: SLF001
            await asyncio.wait_for(
                asyncio.gather(*list(wq._running), return_exceptions=True),  # noqa: SLF001
                timeout=5,
            )

        stored = await handler.on_get_task(GetTaskRequest(id=task_id), ctx)
        assert [m.message_id for m in stored.history] == ['m0']

        async with wq._session() as session:  # noqa: SLF001
            row = (
                await session.execute(
                    select(TaskClaimModel.turn_running).where(
                        TaskClaimModel.task_id == task_id
                    )
                )
            ).one_or_none()

        assert claim.turn_running is False
        assert row is None or row.turn_running is False
    finally:
        gate_release.set()
        q.put_nowait(None)
        stream_task.cancel()
        await asyncio.gather(stream_task, return_exceptions=True)
        await handler.aclose()
        await wq.aclose()
        await engine.dispose()
