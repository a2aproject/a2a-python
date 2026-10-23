import asyncio
import contextlib

from collections.abc import AsyncGenerator

import pytest

from a2a.auth.user import User
from a2a.helpers.proto_helpers import new_task_from_user_message
from a2a.server.agent_execution.agent_executor import AgentExecutor
from a2a.server.cluster import TaskEventStream, VersionedEvent
from a2a.server.context import ServerCallContext
from a2a.server.request_handlers.default_request_handler import (
    DefaultRequestHandler,
)
from a2a.server.tasks import (
    InMemoryTaskStore,
    PushNotificationSender,
    TaskStore,
    TaskVersion,
)
from a2a.server.tasks.task_updater import TaskUpdater
from a2a.types.a2a_pb2 import (
    AgentCapabilities,
    AgentCard,
    AgentInterface,
    AgentSkill,
    Message,
    Part,
    Role,
    SendMessageRequest,
    TaskState,
)


# --- In-memory cluster doubles ----------------------------------------------


class NonFinalInMemoryTaskStore(InMemoryTaskStore):
    """Test double modeling a store that does not enforce terminal finality."""

    async def save(
        self,
        task,
        *,
        event=None,
        prev=None,
        prev_version,
        context,
    ):
        del event, prev
        owner = self.owner_resolver(context)
        from a2a.server.tasks.inmemory_task_store import (
            _Entry,
            _as_int,
            _copy_task,
        )
        from a2a.server.tasks.task_store import ConcurrentTaskModificationError

        task_copy = _copy_task(task)
        expected = 0 if prev_version.is_missing else _as_int(prev_version)
        with self.lock:
            owner_entries = self._entries.get(owner)
            existing = owner_entries.get(task.id) if owner_entries else None
            if prev_version.is_missing:
                if existing is not None:
                    raise ConcurrentTaskModificationError(task.id)
                new_version = 1
            else:
                if existing is None or existing.version != expected:
                    raise ConcurrentTaskModificationError(task.id)
                new_version = expected + 1
            self._entries.setdefault(owner, {})[task.id] = _Entry(
                task=task_copy, version=new_version
            )
            return TaskVersion(new_version)


class InMemoryTaskEventStream(TaskEventStream):
    """`TaskEventStream` that fans out to in-process subscribers.

    `publish` delivers to every current subscriber of the task; `subscribe`
    returns an async iterator backed by a per-subscriber queue and filters on
    the caller's `after` version.
    """

    def __init__(self) -> None:
        # {task_id: set of subscriber queues}
        self._subscribers: dict[str, set[asyncio.Queue[VersionedEvent]]] = {}
        self._lock = asyncio.Lock()

    async def publish(
        self,
        task_id: str,
        event: VersionedEvent,
        *,
        context: ServerCallContext,
    ) -> None:
        """Delivers `event` to all current subscribers of `task_id`."""
        del context
        async with self._lock:
            queues = list(self._subscribers.get(task_id, ()))
        for queue in queues:
            await queue.put(event)

    async def subscribe(  # type: ignore[override]
        self,
        task_id: str,
        *,
        after: TaskVersion,
        context: ServerCallContext,
    ) -> AsyncGenerator[VersionedEvent, None]:
        """Yields events for `task_id` published after this call, newer than `after`."""
        del context
        queue: asyncio.Queue[VersionedEvent] = asyncio.Queue()
        async with self._lock:
            self._subscribers.setdefault(task_id, set()).add(queue)
        try:
            while True:
                versioned = await queue.get()
                if versioned.version.is_after(after):
                    yield versioned
        finally:
            async with self._lock:
                subs = self._subscribers.get(task_id)
                if subs is not None:
                    subs.discard(queue)
                    if not subs:
                        del self._subscribers[task_id]

    async def destroy(
        self, task_id: str, *, context: ServerCallContext
    ) -> None:
        """Drops all subscribers for `task_id`."""
        del context
        async with self._lock:
            self._subscribers.pop(task_id, None)


# --- Identity / context helpers ---------------------------------------------


class SampleUser(User):
    """Minimal authenticated User for tests."""

    def __init__(self, user_name: str = 'test_user') -> None:
        self._user_name = user_name

    @property
    def is_authenticated(self) -> bool:
        return True

    @property
    def user_name(self) -> str:
        return self._user_name


def make_context(user: str = 'test_user') -> ServerCallContext:
    """Builds a ServerCallContext for the given user name."""
    return ServerCallContext(user=SampleUser(user))


def streaming_agent_card() -> AgentCard:
    """An AgentCard that advertises streaming support."""
    return AgentCard(
        name='Cluster Test Agent',
        description='Test agent for cluster mode.',
        version='1.0',
        supported_interfaces=[
            AgentInterface(
                url='http://localhost:8000',
                protocol_binding='JSONRPC',
                protocol_version='1.0',
            )
        ],
        capabilities=AgentCapabilities(streaming=True),
        default_input_modes=['text/plain'],
        default_output_modes=['text/plain'],
        skills=[
            AgentSkill(
                id='cluster',
                name='Cluster',
                description='Cluster skill.',
                tags=['cluster'],
            )
        ],
    )


def build_send_request(
    text: str,
    task_id: str = '',
    context_id: str = '',
    message_id: str = 'm',
) -> SendMessageRequest:
    """Builds a SendMessageRequest, optionally continuing an existing task."""
    msg = Message(
        role=Role.ROLE_USER,
        message_id=message_id,
        parts=[Part(text=text)],
    )
    if task_id:
        msg.task_id = task_id
    if context_id:
        msg.context_id = context_id
    return SendMessageRequest(message=msg)


async def drain(agen) -> None:  # noqa: ANN001
    """Consumes an async generator to completion, swallowing exceptions."""
    with contextlib.suppress(Exception):
        async for _ in agen:
            pass


async def wait_for_state(
    store: TaskStore,
    task_id: str,
    state: TaskState,
    context: ServerCallContext,
    *,
    tries: int = 100,
    delay: float = 0.02,
) -> None:
    """Polls the store until the task reaches `state` (for async persistence)."""
    for _ in range(tries):
        stored = await store.get(task_id, context)
        if stored is not None and stored.task.status.state == state:
            return
        await asyncio.sleep(delay)
    raise AssertionError(f'Task {task_id} did not reach {state} in time')


# --- Reusable agent executors -----------------------------------------------


class CompletingAgent(AgentExecutor):
    """Creates the task if needed, goes WORKING, then completes."""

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
        await updater.start_work()
        await updater.complete()

    async def cancel(self, context, event_queue) -> None:  # noqa: ANN001
        pass


class ControlledAgent(AgentExecutor):
    """Creates a task, goes WORKING, then completes only when released.

    `working` is set once execution reaches WORKING; the agent then waits on
    `release` before emitting an artifact and completing. Useful for observing a
    task mid-flight from another replica.
    """

    def __init__(self) -> None:
        self.working = asyncio.Event()
        self.release = asyncio.Event()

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
        await updater.start_work()
        self.working.set()
        await self.release.wait()
        await updater.add_artifact([Part(text='result')])
        await updater.complete()

    async def cancel(self, context, event_queue) -> None:  # noqa: ANN001
        pass


class LongRunningAgent(AgentExecutor):
    """Goes WORKING then loops, saving periodically until aborted.

    Periodic saves let a remote cancel be observed as a CAS conflict, which
    aborts the execution (`aborted` is set on CancelledError).
    """

    def __init__(self) -> None:
        self.working = asyncio.Event()
        self.aborted = asyncio.Event()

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
        await updater.start_work()
        self.working.set()
        try:
            for _ in range(200):
                await asyncio.sleep(0.05)
                await updater.update_status(
                    TaskState.TASK_STATE_WORKING,
                    message=updater.new_agent_message([Part(text='tick')]),
                )
        except asyncio.CancelledError:
            self.aborted.set()
            raise

    async def cancel(self, context, event_queue) -> None:  # noqa: ANN001
        pass


class InputRequiredThenCompleteAgent(AgentExecutor):
    """Asks for input on the first two turns, then completes.

    Derives the turn purely from durable task history, so it behaves correctly
    regardless of which replica runs each turn. A follow-up is saved before
    its turn runs, so the history already holds the current message.
    """

    async def execute(self, context, event_queue) -> None:  # noqa: ANN001
        task = context.current_task
        if task is None:
            await event_queue.enqueue_event(
                new_task_from_user_message(context.message)
            )
        updater = TaskUpdater(
            event_queue,
            str(context.task_id or ''),
            str(context.context_id or ''),
        )
        user_msgs = 0
        if task is not None:
            user_msgs = sum(1 for m in task.history if m.role == Role.ROLE_USER)

        if task is None or user_msgs <= 2:
            await updater.requires_input(
                message=updater.new_agent_message([Part(text='need input')])
            )
        else:
            await updater.complete()

    async def cancel(self, context, event_queue) -> None:  # noqa: ANN001
        pass


# --- Replica / infra factories ----------------------------------------------


def make_replica(
    store: TaskStore,
    stream: TaskEventStream,
    agent: AgentExecutor,
    push_sender: PushNotificationSender | None = None,
) -> DefaultRequestHandler:
    """Builds a handler ('replica') wired to a shared store and stream."""
    return DefaultRequestHandler(
        agent_executor=agent,
        task_store=store,
        agent_card=streaming_agent_card(),
        event_stream=stream,
        push_sender=push_sender,
    )


# --- Fixtures ----------------------------------------------------------------


@pytest.fixture
def shared_store() -> InMemoryTaskStore:
    """An in-memory task store shared across replicas in a test."""
    return InMemoryTaskStore()


@pytest.fixture
def shared_stream() -> InMemoryTaskEventStream:
    """An in-memory event stream shared across replicas in a test."""
    return InMemoryTaskEventStream()


@pytest.fixture
def context() -> ServerCallContext:
    """A default server call context for 'test_user'."""
    return make_context()
