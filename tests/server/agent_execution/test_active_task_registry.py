import asyncio
import contextlib
import logging

from collections.abc import Callable
from unittest.mock import AsyncMock

import pytest

from a2a.auth.user import User
from a2a.server.agent_execution.active_task import ActiveTask
from a2a.server.agent_execution.active_task_registry import ActiveTaskRegistry
from a2a.server.agent_execution.agent_executor import AgentExecutor
from a2a.server.agent_execution.context import RequestContext
from a2a.server.cluster.work_queue import ClaimLostError, TaskClaim
from a2a.server.context import ServerCallContext
from a2a.server.events.event_queue_v2 import EventQueue
from a2a.server.tasks import InMemoryTaskStore
from a2a.server.tasks.task_manager import TaskManager
from a2a.types.a2a_pb2 import Task, TaskState, TaskStatus
from a2a.utils.errors import TaskNotFoundError


class _SlowExecutor(AgentExecutor):
    """An executor whose execute() blocks until cancelled."""

    async def execute(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        await asyncio.sleep(10)

    async def cancel(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        return None


def _make_registry() -> ActiveTaskRegistry:
    return ActiveTaskRegistry(
        agent_executor=_SlowExecutor(),
        task_store=InMemoryTaskStore(),
    )


@pytest.mark.timeout(5)
@pytest.mark.asyncio
async def test_aclose_reaps_active_tasks_and_empties_registry():
    """aclose() reaps background tasks and removes them."""
    registry = _make_registry()
    active = await registry.get_or_create(
        'task-1',
        call_context=ServerCallContext(),
        create_task_if_missing=True,
    )

    await registry.aclose()

    assert active._producer_task is not None
    assert active._producer_task.done()
    assert active._consumer_task is not None
    assert active._consumer_task.done()
    assert await registry.get('task-1') is None


@pytest.mark.timeout(5)
@pytest.mark.asyncio
async def test_aclose_is_idempotent():
    """Calling aclose() repeatedly is a safe no-op."""
    registry = _make_registry()
    await registry.get_or_create(
        'task-1',
        call_context=ServerCallContext(),
        create_task_if_missing=True,
    )

    await registry.aclose()
    await registry.aclose()


@pytest.mark.timeout(5)
@pytest.mark.asyncio
async def test_aclose_on_empty_registry():
    """aclose() with no active tasks returns immediately."""
    registry = _make_registry()
    await registry.aclose()


@pytest.mark.timeout(5)
@pytest.mark.asyncio
async def test_get_or_create_rejected_after_aclose():
    """A closed registry refuses to create new tasks (no orphan race)."""
    registry = _make_registry()
    await registry.aclose()

    with pytest.raises(RuntimeError):
        await registry.get_or_create(
            'task-1',
            call_context=ServerCallContext(),
            create_task_if_missing=True,
        )


@pytest.mark.timeout(5)
@pytest.mark.asyncio
async def test_aclose_logs_and_swallows_task_errors(caplog):
    """A failing ActiveTask.aclose is logged, not propagated."""
    registry = _make_registry()
    failing = AsyncMock()
    failing.aclose = AsyncMock(side_effect=ValueError('boom'))
    registry._active_tasks['bad'] = failing

    with caplog.at_level(logging.ERROR):
        await registry.aclose()

    assert 'Error draining active task' in caplog.text


class _NamedUser(User):
    """Minimal authenticated test user identified by ``user_name``."""

    def __init__(self, user_name: str) -> None:
        self._user_name = user_name

    @property
    def is_authenticated(self) -> bool:
        return True

    @property
    def user_name(self) -> str:
        return self._user_name


def _ctx(user_name: str) -> ServerCallContext:
    return ServerCallContext(user=_NamedUser(user_name))


@pytest.mark.timeout(5)
@pytest.mark.asyncio
async def test_get_or_create_cache_hit_is_owner_scoped():
    """Issue #1159: resolving a LIVE (cached) task by id is owner-scoped at the
    registry, so a non-owner cannot retrieve another user's active task on the
    cache-hit path. The guarantee lives at the registry, not at each call site.
    """
    store = InMemoryTaskStore()
    registry = ActiveTaskRegistry(
        agent_executor=_SlowExecutor(), task_store=store
    )
    alice = _ctx('alice')
    bob = _ctx('bob')

    # Alice owns the task in the store and it is live in the registry, so the
    # next lookups take the cache-hit early return rather than the miss path.
    await store.save(
        Task(
            id='task-1',
            status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
        ),
        alice,
    )
    active = await registry.get_or_create(
        'task-1', call_context=alice, create_task_if_missing=True
    )
    assert await registry.get('task-1') is not None

    # Bob (non-owner) is rejected on the cache-hit path, masked as not-found.
    with pytest.raises(TaskNotFoundError):
        await registry.get_or_create(
            'task-1', call_context=bob, create_task_if_missing=False
        )

    # Alice (owner) still resolves the same live task.
    again = await registry.get_or_create(
        'task-1', call_context=alice, create_task_if_missing=False
    )
    assert again is active

    await registry.aclose()


class _AlreadyLostClaim(TaskClaim):
    """A claim whose hold() fires on_lost synchronously because it is inactive."""

    def hold(self, on_lost: Callable[[], None]) -> None:
        on_lost()

    async def release(self, on_lost: Callable[[], None]) -> None:
        return None

    async def turn_started(self) -> None:
        raise ClaimLostError('lost')

    async def turn_ended(self) -> None:
        return None


@pytest.mark.timeout(5)
@pytest.mark.asyncio
async def test_get_or_create_already_lost_claim_raises_and_leaks_no_dispatchers() -> (
    None
):
    """An already-lost claim raises ClaimLostError without leaking dispatcher tasks."""
    registry = _make_registry()
    current = asyncio.current_task()
    baseline = asyncio.all_tasks()
    try:
        with pytest.raises(ClaimLostError):
            await registry.get_or_create(
                'task-lost',
                call_context=ServerCallContext(),
                create_task_if_missing=True,
                claim=_AlreadyLostClaim(),
            )
        assert await registry.get('task-lost') is None
        leaked = [
            task
            for task in (asyncio.all_tasks() - baseline - {current})
            if not task.done()
        ]
        assert leaked == []
    finally:
        await registry.aclose()


@pytest.mark.timeout(5)
@pytest.mark.asyncio
async def test_active_task_init_and_start_with_already_lost_claim_leaks_no_dispatchers() -> (
    None
):
    """Direct ActiveTask construction and start() with an already-lost claim clean up."""
    store = InMemoryTaskStore()
    tm = TaskManager(
        task_id='task-lost-direct',
        context_id='ctx-1',
        task_store=store,
        initial_message=None,
        context=ServerCallContext(),
    )
    current = asyncio.current_task()
    baseline = asyncio.all_tasks()
    active = ActiveTask(
        agent_executor=_SlowExecutor(),
        task_id='task-lost-direct',
        task_manager=tm,
        claim=_AlreadyLostClaim(),
    )
    assert active.is_finished
    with pytest.raises(ClaimLostError):
        await active.start(ServerCallContext(), create_task_if_missing=True)

    leaked = [
        task
        for task in (asyncio.all_tasks() - baseline - {current})
        if not task.done()
    ]
    assert leaked == []


class _TrackingClaim(TaskClaim):
    """Tracks hold and release calls for lifecycle assertions."""

    def __init__(self) -> None:
        self.held = 0
        self.released = 0
        self.released_event = asyncio.Event()

    def hold(self, on_lost: Callable[[], None]) -> None:
        del on_lost
        self.held += 1

    async def release(self, on_lost: Callable[[], None]) -> None:
        del on_lost
        self.released += 1
        self.released_event.set()

    async def turn_started(self) -> None:
        return None

    async def turn_ended(self) -> None:
        return None


class _GatedStore(InMemoryTaskStore):
    """Pauses the first `get()` call on an event for cancellation testing."""

    def __init__(self) -> None:
        super().__init__()
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self._paused = False

    async def get(
        self, task_id: str, context: ServerCallContext | None = None
    ) -> Task | None:
        if not self._paused:
            self._paused = True
            self.entered.set()
            await self.release.wait()
        return await super().get(task_id, context)


@pytest.mark.timeout(5)
@pytest.mark.asyncio
async def test_cancel_during_start_cleans_up_registry_claim_and_dispatchers() -> (
    None
):
    """Cancelling during ActiveTask.start() prunes the registry, releases the
    claim, and leaks no dispatcher tasks; a retry succeeds."""
    store = _GatedStore()
    tid = 'task-cancel-start-claim'
    await store.save(
        Task(
            id=tid,
            context_id='ctx-1',
            status=TaskStatus(state=TaskState.TASK_STATE_INPUT_REQUIRED),
        ),
        ServerCallContext(),
    )
    claim = _TrackingClaim()
    registry = ActiveTaskRegistry(
        agent_executor=_SlowExecutor(), task_store=store
    )
    current = asyncio.current_task()
    baseline = asyncio.all_tasks()
    try:
        first = asyncio.create_task(
            registry.get_or_create(
                tid, call_context=ServerCallContext(), claim=claim
            )
        )
        await asyncio.wait_for(store.entered.wait(), timeout=2.0)
        first.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await first

        assert await registry.get(tid) is None
        assert claim.held == 1
        assert claim.released == 1

        # Let any scheduled registry removal tasks finish before checking leaks.
        if registry._cleanup_tasks:
            await asyncio.wait_for(
                asyncio.gather(*list(registry._cleanup_tasks)), timeout=2.0
            )
        leaked = [
            task
            for task in (asyncio.all_tasks() - baseline - {current})
            if not task.done()
        ]
        assert leaked == []

        store.release.set()
        retry = await asyncio.wait_for(
            registry.get_or_create(
                tid,
                call_context=ServerCallContext(),
                claim=claim,
                in_use=True,
            ),
            timeout=2.0,
        )
        assert retry._producer_task is not None
        assert not retry.is_finished
        assert claim.held == 2
        retry.stop_using()
        await retry.release_if_idle()
        await asyncio.wait_for(claim.released_event.wait(), timeout=2.0)
    finally:
        store.release.set()
        await registry.aclose()


@pytest.mark.timeout(5)
@pytest.mark.asyncio
async def test_concurrent_get_or_create_retries_when_creator_cancelled_during_start() -> (
    None
):
    """A concurrent caller hitting an unstarted ActiveTask waits for startup
    and creates a fresh ActiveTask if the creator is cancelled."""
    store = _GatedStore()
    tid = 'task-concurrent-start'
    await store.save(
        Task(
            id=tid,
            context_id='ctx-1',
            status=TaskStatus(state=TaskState.TASK_STATE_INPUT_REQUIRED),
        ),
        ServerCallContext(),
    )
    claim = _TrackingClaim()
    registry = ActiveTaskRegistry(
        agent_executor=_SlowExecutor(), task_store=store
    )
    try:
        creator = asyncio.create_task(
            registry.get_or_create(
                tid, call_context=ServerCallContext(), claim=claim
            )
        )
        await asyncio.wait_for(store.entered.wait(), timeout=2.0)
        first_task = await registry.get(tid)
        assert first_task is not None

        waiter = asyncio.create_task(
            registry.get_or_create(
                tid,
                call_context=ServerCallContext(),
                claim=claim,
                in_use=True,
            )
        )
        for _ in range(100):
            if first_task._pending_users == 2:
                break
            await asyncio.sleep(0)
        assert first_task._pending_users == 2

        creator.cancel()
        with pytest.raises(asyncio.CancelledError):
            await creator

        store.release.set()
        second_task = await asyncio.wait_for(waiter, timeout=2.0)
        assert second_task is not first_task
        assert second_task._producer_task is not None
        assert not second_task.is_finished
        assert claim.held == 2
        assert claim.released == 1

        second_task.stop_using()
        await second_task.release_if_idle()
    finally:
        store.release.set()
        await registry.aclose()


class _CompletingExecutor(AgentExecutor):
    """Completes the task in one turn."""

    async def execute(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        await event_queue.enqueue_event(
            Task(
                id=context.task_id,
                context_id=context.context_id,
                status=TaskStatus(state=TaskState.TASK_STATE_COMPLETED),
            )
        )

    async def cancel(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        return None


@pytest.mark.timeout(5)
@pytest.mark.asyncio
async def test_get_or_create_without_in_use_cleans_up_finished_task() -> None:
    """A caller that does not opt in to in-use accounting needs no
    `stop_using()`: the task leaves the registry once it is finished and its
    last subscriber is gone, as before."""
    registry = ActiveTaskRegistry(
        agent_executor=_CompletingExecutor(), task_store=InMemoryTaskStore()
    )
    try:
        active = await registry.get_or_create(
            'task-1',
            call_context=ServerCallContext(),
            context_id='ctx-1',
            create_task_if_missing=True,
        )
        assert active._pending_users == 0
        request = RequestContext(
            call_context=ServerCallContext(),
            task_id='task-1',
            context_id='ctx-1',
        )
        async for _ in active.subscribe(request=request):
            pass

        for _ in range(200):
            if await registry.get('task-1') is None:
                break
            await asyncio.sleep(0.01)
        assert active.is_finished
        assert await registry.get('task-1') is None
    finally:
        await registry.aclose()


@pytest.mark.timeout(5)
@pytest.mark.asyncio
async def test_get_or_create_in_use_holds_task_until_stop_using() -> None:
    """With `in_use=True` the caller holds the task until `stop_using()`."""
    registry = _make_registry()
    try:
        active = await registry.get_or_create(
            'task-1',
            call_context=ServerCallContext(),
            create_task_if_missing=True,
            in_use=True,
        )
        assert active._pending_users == 1
        await active.release_if_idle()
        assert not active.is_finished
        active.stop_using()
        await active.release_if_idle()
        assert active.is_finished
    finally:
        await registry.aclose()
