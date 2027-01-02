import asyncio

import pytest

from a2a.helpers.proto_helpers import new_task_from_user_message
from a2a.server.agent_execution.agent_executor import AgentExecutor
from a2a.server.tasks.task_updater import TaskUpdater
from a2a.types.a2a_pb2 import (
    Part,
    SubscribeToTaskRequest,
    TaskArtifactUpdateEvent,
    TaskState,
)
from a2a.utils.errors import TaskNotFoundError, UnsupportedOperationError

from .conftest import (
    ControlledAgent,
    build_send_request,
    make_context,
    make_replica,
    wait_for_state,
)


@pytest.mark.asyncio
@pytest.mark.timeout(15)
async def test_resubscribe_on_non_owning_replica_streams_events(
    shared_store, shared_stream, context
) -> None:
    """Replica A runs the agent; a resubscribe on replica B streams its events.

    Pre-fix, B would build a local ActiveTask, emit the snapshot, then hang.
    """
    agent = ControlledAgent()
    replica_a = make_replica(shared_store, shared_stream, agent)
    replica_b = make_replica(shared_store, shared_stream, agent)
    try:
        a_events: list = []

        async def run_a() -> None:
            async for ev in replica_a.on_message_send_stream(
                build_send_request('go', message_id='m1'), context
            ):
                a_events.append(ev)

        a_task = asyncio.create_task(run_a())
        await asyncio.wait_for(agent.working.wait(), timeout=5)

        task_id = next(
            iter(replica_a._active_task_registry._active_tasks)  # noqa: SLF001
        )
        await wait_for_state(
            shared_store, task_id, TaskState.TASK_STATE_WORKING, context
        )

        # Resubscribe on B (not running the agent). Collect until COMPLETED.
        b_states: list = []

        async def run_b() -> None:
            async for ev in replica_b.on_subscribe_to_task(
                SubscribeToTaskRequest(id=task_id), context
            ):
                if getattr(ev, 'status', None):
                    b_states.append(ev.status.state)
                    if ev.status.state == TaskState.TASK_STATE_COMPLETED:
                        return

        b_task = asyncio.create_task(run_b())
        await asyncio.sleep(0.1)  # let B read snapshot + start tailing

        # Release the agent on A -> it completes; B must observe via the stream.
        agent.release.set()

        await asyncio.wait_for(b_task, timeout=8)
        await asyncio.wait_for(a_task, timeout=8)

        assert b_states[0] == TaskState.TASK_STATE_WORKING
        assert b_states[-1] == TaskState.TASK_STATE_COMPLETED
    finally:
        await replica_a.aclose()
        await replica_b.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(10)
async def test_resubscribe_to_terminal_task_rejected(
    shared_store, shared_stream, context
) -> None:
    """A resubscribe to an already-finished task is rejected (no hang)."""
    agent = ControlledAgent()
    agent.release.set()  # completes immediately
    handler = make_replica(shared_store, shared_stream, agent)
    other = make_replica(shared_store, shared_stream, agent)
    try:
        result = await handler.on_message_send(
            build_send_request('go', message_id='m1'), context
        )
        assert result.status.state == TaskState.TASK_STATE_COMPLETED
        task_id = result.id

        # Terminal task: the non-owning replica rejects rather than hanging.
        with pytest.raises(UnsupportedOperationError, match='terminal state'):
            async for _ in other.on_subscribe_to_task(
                SubscribeToTaskRequest(id=task_id), context
            ):
                pass
    finally:
        await handler.aclose()
        await other.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(10)
async def test_resubscribe_absent_task_raises_not_found(
    shared_store, shared_stream, context
) -> None:
    handler = make_replica(shared_store, shared_stream, ControlledAgent())
    try:
        with pytest.raises(TaskNotFoundError):
            async for _ in handler.on_subscribe_to_task(
                SubscribeToTaskRequest(id='nope'), context
            ):
                pass
    finally:
        await handler.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(10)
async def test_resubscribe_non_owner_rejected(
    shared_store, shared_stream
) -> None:
    """Issue #1159: a non-owner cannot resubscribe to another user's task."""
    agent = ControlledAgent()
    agent.release.set()
    handler = make_replica(shared_store, shared_stream, agent)
    try:
        result = await handler.on_message_send(
            build_send_request('go', message_id='m1'), make_context('alice')
        )
        with pytest.raises(TaskNotFoundError):
            async for _ in handler.on_subscribe_to_task(
                SubscribeToTaskRequest(id=result.id), make_context('bob')
            ):
                pass
    finally:
        await handler.aclose()


class TwoTurnControlledAgent(AgentExecutor):
    """Pauses on turn 1 with INPUT_REQUIRED; completes turn 2 on release."""

    def __init__(self) -> None:
        self.turn2_working = asyncio.Event()
        self.turn2_release = asyncio.Event()

    async def execute(self, context, event_queue) -> None:  # noqa: ANN001
        if context.current_task is None:
            await event_queue.enqueue_event(
                new_task_from_user_message(context.message)
            )
            updater = TaskUpdater(
                event_queue,
                str(context.task_id or ''),
                str(context.context_id or ''),
            )
            await updater.requires_input(
                message=updater.new_agent_message([Part(text='need input')])
            )
            return

        updater = TaskUpdater(
            event_queue,
            str(context.task_id or ''),
            str(context.context_id or ''),
        )
        await updater.start_work()
        self.turn2_working.set()
        await self.turn2_release.wait()
        await updater.add_artifact([Part(text='result')])
        await updater.complete()

    async def cancel(self, context, event_queue) -> None:  # noqa: ANN001
        pass


@pytest.mark.asyncio
@pytest.mark.timeout(15)
async def test_resubscribe_on_idle_replica_streams_turn_from_other_replica(
    shared_store, shared_stream, context
) -> None:
    """An idle replica holding a paused task falls back to the shared stream."""
    agent = TwoTurnControlledAgent()
    replica_a = make_replica(shared_store, shared_stream, agent)
    replica_b = make_replica(shared_store, shared_stream, agent)
    try:
        # Turn 1 pauses on replica A, leaving an idle ActiveTask in its registry.
        turn1 = await replica_a.on_message_send(
            build_send_request('start', message_id='m1'), context
        )
        assert turn1.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
        task_id = turn1.id

        # Turn 2 runs on replica B.
        turn2_task = asyncio.create_task(
            replica_b.on_message_send(
                build_send_request(
                    'answer',
                    task_id=task_id,
                    context_id=turn1.context_id,
                    message_id='m2',
                ),
                context,
            )
        )
        await asyncio.wait_for(agent.turn2_working.wait(), timeout=5)
        await wait_for_state(
            shared_store, task_id, TaskState.TASK_STATE_WORKING, context
        )

        # Resubscribing on A must stream B's turn, not A's stale snapshot.
        states: list[TaskState] = []
        saw_artifact = False

        async def run_sub() -> None:
            nonlocal saw_artifact
            async for ev in replica_a.on_subscribe_to_task(
                SubscribeToTaskRequest(id=task_id), context
            ):
                if isinstance(ev, TaskArtifactUpdateEvent):
                    saw_artifact = True
                elif getattr(ev, 'status', None):
                    states.append(ev.status.state)
                    if ev.status.state == TaskState.TASK_STATE_COMPLETED:
                        return

        sub_task = asyncio.create_task(run_sub())
        await asyncio.sleep(0.1)

        agent.turn2_release.set()

        await asyncio.wait_for(sub_task, timeout=8)
        await asyncio.wait_for(turn2_task, timeout=8)

        assert states[0] == TaskState.TASK_STATE_WORKING
        assert states[-1] == TaskState.TASK_STATE_COMPLETED
        assert TaskState.TASK_STATE_INPUT_REQUIRED not in states
        assert saw_artifact
    finally:
        await replica_a.aclose()
        await replica_b.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(15)
async def test_resubscribe_on_executing_replica_uses_local_fast_path(
    shared_store, shared_stream, context
) -> None:
    """Resubscribing on the replica executing the task taps it locally."""
    agent = ControlledAgent()
    replica_a = make_replica(shared_store, shared_stream, agent)
    remote_subscribe_calls = 0
    original_subscribe = shared_stream.subscribe

    async def spy_subscribe(task_id, *, after):  # noqa: ANN001
        nonlocal remote_subscribe_calls
        remote_subscribe_calls += 1
        async for item in original_subscribe(task_id, after=after):
            yield item

    shared_stream.subscribe = spy_subscribe
    try:

        async def run_a() -> None:
            async for _ in replica_a.on_message_send_stream(
                build_send_request('go', message_id='m1'), context
            ):
                pass

        a_task = asyncio.create_task(run_a())
        await asyncio.wait_for(agent.working.wait(), timeout=5)

        task_id = next(
            iter(replica_a._active_task_registry._active_tasks)  # noqa: SLF001
        )
        await wait_for_state(
            shared_store, task_id, TaskState.TASK_STATE_WORKING, context
        )

        states: list[TaskState] = []

        async def run_sub() -> None:
            async for ev in replica_a.on_subscribe_to_task(
                SubscribeToTaskRequest(id=task_id), context
            ):
                if getattr(ev, 'status', None):
                    states.append(ev.status.state)
                    if ev.status.state == TaskState.TASK_STATE_COMPLETED:
                        return

        sub_task = asyncio.create_task(run_sub())
        await asyncio.sleep(0.1)

        agent.release.set()

        await asyncio.wait_for(sub_task, timeout=8)
        await asyncio.wait_for(a_task, timeout=8)

        assert states[0] == TaskState.TASK_STATE_WORKING
        assert states[-1] == TaskState.TASK_STATE_COMPLETED
        assert remote_subscribe_calls == 0
    finally:
        await replica_a.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(15)
async def test_resubscribe_on_replica_with_finished_local_task_uses_shared_stream(
    shared_store, shared_stream, context
) -> None:
    """A finished entry awaiting registry removal falls back to shared stream."""
    agent = TwoTurnControlledAgent()
    replica_a = make_replica(shared_store, shared_stream, agent)
    replica_b = make_replica(shared_store, shared_stream, agent)
    try:
        turn1 = await replica_a.on_message_send(
            build_send_request('start', message_id='m1'), context
        )
        task_id = turn1.id
        local = await replica_a._active_task_registry.get(task_id)  # noqa: SLF001
        assert local is not None
        # Simulate the window after _is_finished is set but before _remove_task runs.
        local._is_finished.set()  # noqa: SLF001

        turn2_task = asyncio.create_task(
            replica_b.on_message_send(
                build_send_request(
                    'answer',
                    task_id=task_id,
                    context_id=turn1.context_id,
                    message_id='m2',
                ),
                context,
            )
        )
        await asyncio.wait_for(agent.turn2_working.wait(), timeout=5)
        await wait_for_state(
            shared_store, task_id, TaskState.TASK_STATE_WORKING, context
        )

        states: list[TaskState] = []

        async def run_sub() -> None:
            async for ev in replica_a.on_subscribe_to_task(
                SubscribeToTaskRequest(id=task_id), context
            ):
                if getattr(ev, 'status', None):
                    states.append(ev.status.state)
                    if ev.status.state == TaskState.TASK_STATE_COMPLETED:
                        return

        sub_task = asyncio.create_task(run_sub())
        await asyncio.sleep(0.1)

        agent.turn2_release.set()

        await asyncio.wait_for(sub_task, timeout=8)
        await asyncio.wait_for(turn2_task, timeout=8)

        assert states[0] == TaskState.TASK_STATE_WORKING
        assert states[-1] == TaskState.TASK_STATE_COMPLETED
    finally:
        await replica_a.aclose()
        await replica_b.aclose()
