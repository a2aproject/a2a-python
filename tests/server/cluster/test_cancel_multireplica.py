import asyncio
import contextlib

import pytest

from a2a.server.tasks.push_notification_sender import PushNotificationSender
from a2a.types.a2a_pb2 import (
    CancelTaskRequest,
    Task,
    TaskState,
    TaskStatus,
    TaskStatusUpdateEvent,
)
from a2a.utils.errors import (
    TaskNotCancelableError,
    TaskNotFoundError,
    UnsupportedOperationError,
)

from .conftest import (
    CompletingAgent,
    ControlledAgent,
    InputRequiredThenCompleteAgent,
    LongRunningAgent,
    ReplicaBuilder,
    VersionedInMemoryTaskStore,
    build_send_request,
    drain,
    make_context,
    wait_for_state,
)


@pytest.mark.asyncio
@pytest.mark.timeout(15)
async def test_cancel_on_non_owning_replica_stops_remote_agent(
    shared_store, shared_stream, context, replica_builder: ReplicaBuilder
) -> None:
    agent = LongRunningAgent()
    replica_a = await replica_builder(shared_store, shared_stream, agent)
    replica_b = await replica_builder(shared_store, shared_stream, agent)
    try:
        a_task = asyncio.create_task(
            drain(
                replica_a.on_message_send_stream(
                    build_send_request('go', message_id='m1'), context
                )
            )
        )
        await asyncio.wait_for(agent.working.wait(), timeout=5)

        task_id = next(
            iter(replica_a._active_task_registry._active_tasks)  # noqa: SLF001
        )
        await wait_for_state(
            shared_store, task_id, TaskState.TASK_STATE_WORKING, context
        )

        # Cancel from B (not running the agent).
        result = await replica_b.on_cancel_task(
            CancelTaskRequest(id=task_id), context
        )
        assert result.status.state == TaskState.TASK_STATE_CANCELED

        # A's agent observes the cancel (via CAS or forwarded cancel) and aborts.
        await asyncio.wait_for(agent.aborted.wait(), timeout=8)
        await asyncio.wait_for(a_task, timeout=8)

        final = await shared_store.get(task_id, context)
        assert final is not None
        assert final.task.status.state == TaskState.TASK_STATE_CANCELED
    finally:
        await replica_a.aclose()
        await replica_b.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(10)
async def test_second_cancel_is_not_cancelable(
    shared_store, shared_stream, context, replica_builder: ReplicaBuilder
) -> None:
    agent = LongRunningAgent()
    handler = await replica_builder(shared_store, shared_stream, agent)
    other = await replica_builder(shared_store, shared_stream, agent)
    try:
        a_task = asyncio.create_task(
            drain(
                handler.on_message_send_stream(
                    build_send_request('go', message_id='m1'), context
                )
            )
        )
        await asyncio.wait_for(agent.working.wait(), timeout=5)
        task_id = next(
            iter(handler._active_task_registry._active_tasks)  # noqa: SLF001
        )
        await wait_for_state(
            shared_store, task_id, TaskState.TASK_STATE_WORKING, context
        )

        r1 = await other.on_cancel_task(CancelTaskRequest(id=task_id), context)
        assert r1.status.state == TaskState.TASK_STATE_CANCELED
        # A cancelled task is terminal, so a second cancel is rejected.
        with pytest.raises(TaskNotCancelableError):
            await other.on_cancel_task(CancelTaskRequest(id=task_id), context)
        stored = await shared_store.get(task_id, context)
        assert stored is not None
        assert stored.task.status.state == TaskState.TASK_STATE_CANCELED
        with contextlib.suppress(Exception):
            await asyncio.wait_for(a_task, timeout=8)
    finally:
        await handler.aclose()
        await other.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(10)
async def test_cancel_completed_task_raises_not_cancelable(
    shared_store, shared_stream, context, replica_builder: ReplicaBuilder
) -> None:
    handler = await replica_builder(
        shared_store, shared_stream, CompletingAgent()
    )
    try:
        result = await handler.on_message_send(
            build_send_request('go', message_id='m1'), context
        )
        assert result.status.state == TaskState.TASK_STATE_COMPLETED
        with pytest.raises(TaskNotCancelableError):
            await handler.on_cancel_task(
                CancelTaskRequest(id=result.id), context
            )
    finally:
        await handler.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(10)
async def test_cancel_absent_task_raises_not_found(
    shared_store, shared_stream, context, replica_builder: ReplicaBuilder
) -> None:
    handler = await replica_builder(
        shared_store, shared_stream, CompletingAgent()
    )
    try:
        with pytest.raises(TaskNotFoundError):
            await handler.on_cancel_task(CancelTaskRequest(id='nope'), context)
    finally:
        await handler.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(10)
async def test_cancel_non_owner_rejected(
    shared_store, shared_stream, replica_builder: ReplicaBuilder
) -> None:
    handler = await replica_builder(
        shared_store, shared_stream, CompletingAgent()
    )
    try:
        result = await handler.on_message_send(
            build_send_request('go', message_id='m1'), make_context('alice')
        )
        with pytest.raises(TaskNotFoundError):
            await handler.on_cancel_task(
                CancelTaskRequest(id=result.id), make_context('bob')
            )
    finally:
        await handler.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(10)
async def test_follow_up_after_remote_cancel_of_waiting_task_is_rejected(
    shared_store, shared_stream, context, replica_builder: ReplicaBuilder
) -> None:
    """A task waits for input on A and is cancelled from B. A follow-up routed
    to A is rejected rather than reviving the task, and A keeps no active
    task for it."""
    agent = InputRequiredThenCompleteAgent()
    replica_a = await replica_builder(shared_store, shared_stream, agent)
    replica_b = await replica_builder(shared_store, shared_stream, agent)
    try:
        r1 = await replica_a.on_message_send(
            build_send_request('q1', message_id='m1'), context
        )
        assert r1.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
        registry_a = replica_a._active_task_registry  # noqa: SLF001
        # A releases the idle task, so B cancels a parked task.
        for _ in range(100):
            if await registry_a.get(r1.id) is None:
                break
            await asyncio.sleep(0.01)
        assert await registry_a.get(r1.id) is None

        cancelled = await replica_b.on_cancel_task(
            CancelTaskRequest(id=r1.id), context
        )
        assert cancelled.status.state == TaskState.TASK_STATE_CANCELED

        with pytest.raises(UnsupportedOperationError, match='terminal state'):
            await replica_a.on_message_send(
                build_send_request(
                    'a',
                    task_id=r1.id,
                    context_id=r1.context_id,
                    message_id='m2',
                ),
                context,
            )

        final = await shared_store.get(r1.id, context)
        assert final is not None
        assert final.task.status.state == TaskState.TASK_STATE_CANCELED
        for _ in range(100):
            if await registry_a.get(r1.id) is None:
                break
            await asyncio.sleep(0.01)
        assert await registry_a.get(r1.id) is None
    finally:
        await replica_a.aclose()
        await replica_b.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(10)
async def test_remote_cancel_of_parked_input_required_task(
    shared_store, shared_stream, context, replica_builder: ReplicaBuilder
) -> None:
    """Cancelling an idle INPUT_REQUIRED task via the non-running replica
    transitions it to CANCELED in both work-queue configurations."""
    agent = InputRequiredThenCompleteAgent()
    replica_a = await replica_builder(shared_store, shared_stream, agent)
    replica_b = await replica_builder(shared_store, shared_stream, agent)
    try:
        r1 = await replica_a.on_message_send(
            build_send_request('q1', message_id='m1'), context
        )
        assert r1.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
        # Wait until A releases its idle ActiveTask before B cancels it.
        for _ in range(100):
            if await replica_a._active_task_registry.get(r1.id) is None:  # noqa: SLF001
                break
            await asyncio.sleep(0.01)
        assert await replica_a._active_task_registry.get(r1.id) is None  # noqa: SLF001

        cancelled = await replica_b.on_cancel_task(
            CancelTaskRequest(id=r1.id), context
        )
        assert cancelled.status.state == TaskState.TASK_STATE_CANCELED
        final = await shared_store.get(r1.id, context)
        assert final is not None
        assert final.task.status.state == TaskState.TASK_STATE_CANCELED
    finally:
        await replica_a.aclose()
        await replica_b.aclose()


async def _fail_directly(store, task_id: str, context) -> None:  # noqa: ANN001
    """Writes FAILED the way a writer outside the running replica would."""
    stored = await store.get(task_id, context)
    failed = Task()
    failed.CopyFrom(stored.task)
    failed.status.CopyFrom(TaskStatus(state=TaskState.TASK_STATE_FAILED))
    await store.save(
        failed,
        event=TaskStatusUpdateEvent(
            task_id=task_id, context_id=failed.context_id, status=failed.status
        ),
        prev=stored.task,
        prev_version=stored.version,
        context=context,
    )


@pytest.mark.asyncio
@pytest.mark.timeout(15)
@pytest.mark.parametrize('writer', ['remote_cancel', 'direct_failed'])
@pytest.mark.parametrize(
    'store_enforces_terminal_state',
    [True, False],
    ids=['store_guard', 'consumer_fence_only'],
)
async def test_terminal_state_survives_events_queued_by_stale_executor(
    shared_stream,
    context,
    replica_builder: ReplicaBuilder,
    writer: str,
    store_enforces_terminal_state: bool,
) -> None:
    """Another writer finishes the task while A's agent is paused. When the
    agent resumes it emits an artifact and COMPLETED back to back: the first
    save conflicts, and the queued COMPLETED must not overwrite the result,
    even with a store that does not itself refuse writes on a terminal task."""
    if replica_builder.use_work_queue and writer == 'remote_cancel':
        # Only meaningful without a shared WorkQueue: with DatabaseWorkQueue,
        # remote_cancel forwards to owner A and cancels its producer directly
        # instead of writing out-of-band to race a stale executor. The
        # direct_failed parametrization covers the out-of-band race in both.
        pytest.skip(
            'remote_cancel forwards to owner under DatabaseWorkQueue; '
            'direct_failed covers the out-of-band race'
        )
    shared_store = VersionedInMemoryTaskStore(
        enforce_terminal_state=store_enforces_terminal_state
    )
    agent = ControlledAgent()
    replica_a = await replica_builder(shared_store, shared_stream, agent)
    replica_b = await replica_builder(shared_store, shared_stream, agent)
    events: list = []

    async def collect() -> None:
        async for event in replica_a.on_message_send_stream(
            build_send_request('go', message_id='m1'), context
        ):
            events.append(event)

    try:
        a_task = asyncio.create_task(collect())
        await asyncio.wait_for(agent.working.wait(), timeout=5)
        task_id = next(
            iter(replica_a._active_task_registry._active_tasks)  # noqa: SLF001
        )
        await wait_for_state(
            shared_store, task_id, TaskState.TASK_STATE_WORKING, context
        )

        if writer == 'remote_cancel':
            await replica_b.on_cancel_task(
                CancelTaskRequest(id=task_id), context
            )
            expected = TaskState.TASK_STATE_CANCELED
        else:
            await _fail_directly(shared_store, task_id, context)
            expected = TaskState.TASK_STATE_FAILED

        agent.release.set()
        await asyncio.wait_for(a_task, timeout=8)

        final = await shared_store.get(task_id, context)
        assert final is not None
        assert final.task.status.state == expected
        assert isinstance(events[-1], Task)
        assert events[-1].status.state == expected
        assert not any(
            getattr(e, 'status', None) is not None
            and e.status.state == TaskState.TASK_STATE_COMPLETED
            for e in events
        )
    finally:
        await replica_a.aclose()
        await replica_b.aclose()


class _RecordingPushSender(PushNotificationSender):
    def __init__(self) -> None:
        self.sent: list[tuple[str, int]] = []

    async def send_notification(self, task_id, event) -> None:  # noqa: ANN001
        self.sent.append((task_id, event.status.state))


@pytest.mark.asyncio
@pytest.mark.timeout(15)
async def test_remote_cancel_sends_canceled_push(
    shared_store, shared_stream, context, replica_builder: ReplicaBuilder
) -> None:
    """Cancelling from another replica sends a CANCELED push notification.

    Without a shared WorkQueue, B writes CANCELED directly and pushes it;
    with DatabaseWorkQueue, B forwards the cancel to owner A, which writes
    and pushes CANCELED.
    """
    agent = LongRunningAgent()
    push_sender = _RecordingPushSender()
    replica_a = await replica_builder(
        shared_store,
        shared_stream,
        agent,
        push_sender=push_sender if replica_builder.use_work_queue else None,
    )
    replica_b = await replica_builder(
        shared_store, shared_stream, agent, push_sender=push_sender
    )
    try:
        a_task = asyncio.create_task(
            drain(
                replica_a.on_message_send_stream(
                    build_send_request('go', message_id='m1'), context
                )
            )
        )
        await asyncio.wait_for(agent.working.wait(), timeout=5)
        task_id = next(
            iter(replica_a._active_task_registry._active_tasks)  # noqa: SLF001
        )
        await wait_for_state(
            shared_store, task_id, TaskState.TASK_STATE_WORKING, context
        )

        await replica_b.on_cancel_task(CancelTaskRequest(id=task_id), context)

        canceled = [
            entry
            for entry in push_sender.sent
            if entry[1] == TaskState.TASK_STATE_CANCELED
        ]
        assert canceled == [(task_id, TaskState.TASK_STATE_CANCELED)]
        await asyncio.wait_for(a_task, timeout=8)
    finally:
        await replica_a.aclose()
        await replica_b.aclose()
