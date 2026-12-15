"""Task generation through DefaultRequestHandlerV2: A2A 1.1 section 3.2.7."""

import asyncio

import pytest

from a2a.helpers.proto_helpers import new_task_from_user_message
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.context import ServerCallContext
from a2a.server.events import EventQueue
from a2a.server.request_handlers import DefaultRequestHandlerV2
from a2a.server.tasks import (
    InMemoryPushNotificationConfigStore,
    InMemoryTaskStore,
    PushNotificationEvent,
    PushNotificationSender,
    TaskUpdater,
)
from a2a.types.a2a_pb2 import (
    AgentCapabilities,
    AgentCard,
    CancelTaskRequest,
    GetTaskRequest,
    ListTasksRequest,
    Message,
    Part,
    Role,
    SendMessageConfiguration,
    SendMessageRequest,
    SubscribeToTaskRequest,
    Task,
    TaskArtifactUpdateEvent,
    TaskPushNotificationConfig,
    TaskState,
    TaskStatus,
    TaskStatusUpdateEvent,
)
from a2a.utils.errors import (
    InvalidParamsError,
    TaskGenerationMismatchError,
    UnsupportedOperationError,
)


class _TurnAgent(AgentExecutor):
    """Turn 1 asks for input; later turns emit an artifact and complete.

    `gate` holds a turn after it reaches WORKING until the test releases it.
    """

    def __init__(self) -> None:
        self.gate: asyncio.Event | None = None
        self.working = asyncio.Event()
        self.seen_history: list[list[str]] = []

    async def execute(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        task = context.current_task
        if task is None:
            task = new_task_from_user_message(context.message)
            await event_queue.enqueue_event(task)
            updater = TaskUpdater(event_queue, task.id, task.context_id)
            await updater.requires_input()
            return
        self.seen_history.append([m.message_id for m in task.history])
        updater = TaskUpdater(event_queue, task.id, task.context_id)
        await updater.start_work()
        self.working.set()
        if self.gate is not None:
            await self.gate.wait()
        await updater.add_artifact([Part(text='result')])
        await updater.complete()

    async def cancel(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        pass


def _handler(agent: AgentExecutor, **kwargs) -> DefaultRequestHandlerV2:
    return DefaultRequestHandlerV2(
        agent_executor=agent,
        task_store=InMemoryTaskStore(),
        agent_card=AgentCard(capabilities=AgentCapabilities(streaming=True)),
        **kwargs,
    )


def _message(message_id: str, task: Task | None = None) -> Message:
    message = Message(
        message_id=message_id, role=Role.ROLE_USER, parts=[Part(text='hi')]
    )
    if task is not None:
        message.task_id = task.id
        message.context_id = task.context_id
    return message


async def _start_task(handler: DefaultRequestHandlerV2) -> Task:
    task = await handler.on_message_send(
        SendMessageRequest(message=_message('m-1')), ServerCallContext()
    )
    assert isinstance(task, Task)
    assert task.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
    return task


def _generations(events: list) -> list[int]:
    return [
        e.generation
        for e in events
        if isinstance(e, Task | TaskStatusUpdateEvent | TaskArtifactUpdateEvent)
    ]


@pytest.mark.asyncio
@pytest.mark.timeout(10)
async def test_streamed_events_carry_consecutive_generations() -> None:
    handler = _handler(_TurnAgent())
    try:
        first = [
            e
            async for e in handler.on_message_send_stream(
                SendMessageRequest(message=_message('m-1')),
                ServerCallContext(),
            )
        ]
        assert _generations(first) == [1, 2]

        second = [
            e
            async for e in handler.on_message_send_stream(
                SendMessageRequest(message=_message('m-2', first[0])),
                ServerCallContext(),
            )
        ]
        # Generation 3 is the client message; the agent's events follow.
        assert _generations(second) == [4, 5, 6]

        task = await handler.on_get_task(
            GetTaskRequest(id=first[0].id), ServerCallContext()
        )
        assert task.generation == 6
    finally:
        await handler.aclose()


class _ArtifactAgent(AgentExecutor):
    """Creates the task with an artifact, adds one, appends to it, completes."""

    async def execute(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        task = new_task_from_user_message(context.message)
        task.artifacts.add(artifact_id='a-0', parts=[Part(text='0')])
        await event_queue.enqueue_event(task)
        updater = TaskUpdater(event_queue, task.id, task.context_id)
        await updater.add_artifact([Part(text='x')], artifact_id='a-1')
        await updater.add_artifact(
            [Part(text='y')], artifact_id='a-1', append=True
        )
        await updater.complete()

    async def cancel(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        pass


@pytest.mark.asyncio
@pytest.mark.timeout(10)
async def test_agent_artifacts_carry_agent_role() -> None:
    handler = _handler(_ArtifactAgent())
    try:
        events = [
            e
            async for e in handler.on_message_send_stream(
                SendMessageRequest(message=_message('m-1')),
                ServerCallContext(),
            )
        ]
        updates = [e for e in events if isinstance(e, TaskArtifactUpdateEvent)]
        assert len(updates) == 2
        assert all(u.artifact.role == Role.ROLE_AGENT for u in updates)
        assert isinstance(events[0], Task)
        assert events[0].artifacts[0].role == Role.ROLE_AGENT

        sent = await handler.on_message_send(
            SendMessageRequest(message=_message('m-2')), ServerCallContext()
        )
        assert isinstance(sent, Task)
        task = await handler.on_get_task(
            GetTaskRequest(id=events[0].id), ServerCallContext()
        )
        listed = await handler.on_list_tasks(
            ListTasksRequest(include_artifacts=True), ServerCallContext()
        )
        assert len(listed.tasks) == 2
        for returned in (sent, task, *listed.tasks):
            assert [a.artifact_id for a in returned.artifacts] == ['a-0', 'a-1']
            assert all(a.role == Role.ROLE_AGENT for a in returned.artifacts)
    finally:
        await handler.aclose()


class _EarlyStatusTimeAgent(AgentExecutor):
    """Reports WORKING with its own status time, earlier than the task's."""

    async def execute(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        task = new_task_from_user_message(context.message)
        await event_queue.enqueue_event(task)
        updater = TaskUpdater(event_queue, task.id, task.context_id)
        await updater.update_status(
            TaskState.TASK_STATE_WORKING, timestamp='2001-01-01T00:00:00Z'
        )
        await updater.update_status(
            TaskState.TASK_STATE_COMPLETED, timestamp='2001-01-01T00:00:01Z'
        )

    async def cancel(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        pass


@pytest.mark.asyncio
@pytest.mark.timeout(10)
async def test_status_timestamp_equals_event_timestamp() -> None:
    handler = _handler(_EarlyStatusTimeAgent())
    try:
        events = [
            e
            async for e in handler.on_message_send_stream(
                SendMessageRequest(message=_message('m-1')),
                ServerCallContext(),
            )
        ]
        updates = [e for e in events if isinstance(e, TaskStatusUpdateEvent)]
        assert len(updates) == 2
        for update in updates:
            assert update.status.timestamp.seconds > 978307201
            assert update.status.timestamp == update.timestamp

        task = await handler.on_get_task(
            GetTaskRequest(id=events[0].id), ServerCallContext()
        )
        entries = {e.generation: e for e in task.timeline}
        for update in updates:
            entry = entries[update.generation]
            assert entry.timestamp == update.timestamp
            assert entry.status.timestamp == update.timestamp
        assert task.status.timestamp == updates[-1].timestamp
    finally:
        await handler.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(10)
async def test_follow_up_is_saved_before_its_turn_runs() -> None:
    agent = _TurnAgent()
    handler = _handler(agent)
    try:
        task = await _start_task(handler)
        await handler.on_message_send(
            SendMessageRequest(message=_message('m-2', task)),
            ServerCallContext(),
        )
        assert agent.seen_history == [['m-1', 'm-2']]
    finally:
        await handler.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(10)
async def test_if_generation_match_accepts_current_generation() -> None:
    handler = _handler(_TurnAgent())
    try:
        task = await _start_task(handler)
        result = await handler.on_message_send(
            SendMessageRequest(
                message=_message('m-2', task),
                configuration=SendMessageConfiguration(
                    if_generation_match=task.generation
                ),
            ),
            ServerCallContext(),
        )
        assert result.status.state == TaskState.TASK_STATE_COMPLETED
    finally:
        await handler.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(10)
async def test_if_generation_match_rejects_stale_generation() -> None:
    handler = _handler(_TurnAgent())
    try:
        task = await _start_task(handler)
        with pytest.raises(TaskGenerationMismatchError) as exc_info:
            await handler.on_message_send(
                SendMessageRequest(
                    message=_message('m-2', task),
                    configuration=SendMessageConfiguration(
                        if_generation_match=task.generation - 1
                    ),
                ),
                ServerCallContext(),
            )
        assert exc_info.value.data == {
            'taskId': task.id,
            'expectedGeneration': str(task.generation - 1),
            'currentGeneration': str(task.generation),
        }

        stored = await handler.on_get_task(
            GetTaskRequest(id=task.id), ServerCallContext()
        )
        assert stored.generation == task.generation
        assert [m.message_id for m in stored.history] == ['m-1']
    finally:
        await handler.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(10)
async def test_if_generation_match_is_ignored_for_a_new_task() -> None:
    handler = _handler(_TurnAgent())
    try:
        result = await handler.on_message_send(
            SendMessageRequest(
                message=_message('m-1'),
                configuration=SendMessageConfiguration(if_generation_match=42),
            ),
            ServerCallContext(),
        )
        assert result.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
    finally:
        await handler.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(10)
async def test_concurrent_conditional_sends_admit_exactly_one() -> None:
    agent = _TurnAgent()
    agent.gate = asyncio.Event()
    handler = _handler(agent)
    try:
        task = await _start_task(handler)

        async def send(message_id: str) -> object:
            try:
                return await handler.on_message_send(
                    SendMessageRequest(
                        message=_message(message_id, task),
                        configuration=SendMessageConfiguration(
                            if_generation_match=task.generation
                        ),
                    ),
                    ServerCallContext(),
                )
            except TaskGenerationMismatchError as e:
                return e

        sends = [asyncio.create_task(send(f'm-{i}')) for i in (2, 3)]
        await agent.working.wait()
        agent.gate.set()
        results = await asyncio.gather(*sends)

        mismatches = [
            r for r in results if isinstance(r, TaskGenerationMismatchError)
        ]
        assert len(mismatches) == 1
        stored = await handler.on_get_task(
            GetTaskRequest(id=task.id), ServerCallContext()
        )
        assert sum(m.role == Role.ROLE_USER for m in stored.history) == 2
    finally:
        await handler.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(10)
async def test_follow_up_to_terminal_task_saves_nothing() -> None:
    handler = _handler(_TurnAgent())
    try:
        task = await _start_task(handler)
        done = await handler.on_message_send(
            SendMessageRequest(message=_message('m-2', task)),
            ServerCallContext(),
        )
        assert done.status.state == TaskState.TASK_STATE_COMPLETED
        with pytest.raises(UnsupportedOperationError, match='terminal'):
            await handler.on_message_send(
                SendMessageRequest(message=_message('m-3', task)),
                ServerCallContext(),
            )
        stored = await handler.on_get_task(
            GetTaskRequest(id=task.id), ServerCallContext()
        )
        assert stored.generation == done.generation
    finally:
        await handler.aclose()


class _ConfigCheckingPushSender(PushNotificationSender):
    """Records the push config URLs present when each event is pushed."""

    def __init__(self, push_store: InMemoryPushNotificationConfigStore) -> None:
        self._push_store = push_store
        self.pushed_urls: list[list[str]] = []

    async def send_notification(
        self, task_id: str, event: PushNotificationEvent
    ) -> None:
        del event
        configs = await self._push_store.get_info_for_dispatch(task_id)
        self.pushed_urls.append([c.url for c in configs])


@pytest.mark.asyncio
@pytest.mark.timeout(10)
@pytest.mark.parametrize('streaming', [False, True])
@pytest.mark.parametrize('use_db', [False, True])
async def test_conditional_send_push_config_saved_only_when_accepted(
    tmp_path, streaming: bool, use_db: bool
) -> None:
    """Stale ifGenerationMatch saves no push config; accepted sends save it before the turn."""
    engine = None
    if use_db:
        pytest.importorskip(
            'sqlalchemy', reason='Database tests require SQLAlchemy'
        )
        from a2a.server.tasks import DatabaseTaskStore
        from sqlalchemy.ext.asyncio import create_async_engine

        engine = create_async_engine(
            f'sqlite+aiosqlite:///{tmp_path / "conditional_push.db"}'
        )
        task_store = DatabaseTaskStore(engine=engine, create_table=True)
    else:
        task_store = InMemoryTaskStore()

    push_store = InMemoryPushNotificationConfigStore()
    push_sender = _ConfigCheckingPushSender(push_store)
    handler = DefaultRequestHandlerV2(
        agent_executor=_TurnAgent(),
        task_store=task_store,
        agent_card=AgentCard(
            capabilities=AgentCapabilities(
                streaming=True, push_notifications=True
            )
        ),
        push_config_store=push_store,
        push_sender=push_sender,
    )
    ctx = ServerCallContext()
    try:
        task = await _start_task(handler)
        stale_req = SendMessageRequest(
            message=_message('m-stale', task),
            configuration=SendMessageConfiguration(
                if_generation_match=task.generation - 1,
                task_push_notification_config=TaskPushNotificationConfig(
                    id='cfg-stale', url='https://example.com/stale-hook'
                ),
            ),
        )
        with pytest.raises(TaskGenerationMismatchError):
            if streaming:
                async for _ in handler.on_message_send_stream(stale_req, ctx):
                    pass
            else:
                await handler.on_message_send(stale_req, ctx)
        assert await push_store.get_info(task.id, ctx) == []

        push_sender.pushed_urls.clear()
        ok_req = SendMessageRequest(
            message=_message('m-ok', task),
            configuration=SendMessageConfiguration(
                if_generation_match=task.generation,
                task_push_notification_config=TaskPushNotificationConfig(
                    id='cfg-ok', url='https://example.com/ok-hook'
                ),
            ),
        )
        if streaming:
            events = [
                ev async for ev in handler.on_message_send_stream(ok_req, ctx)
            ]
            assert events
        else:
            done = await handler.on_message_send(ok_req, ctx)
            assert isinstance(done, Task)
            assert done.status.state == TaskState.TASK_STATE_COMPLETED

        saved_configs = await push_store.get_info(task.id, ctx)
        assert [c.url for c in saved_configs] == ['https://example.com/ok-hook']
        assert push_sender.pushed_urls
        assert all(
            urls == ['https://example.com/ok-hook']
            for urls in push_sender.pushed_urls
        )
    finally:
        await handler.aclose()
        if engine is not None:
            await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.timeout(10)
@pytest.mark.parametrize('streaming', [False, True])
async def test_follow_up_to_terminal_task_does_not_save_push_config(
    streaming: bool,
) -> None:
    """A follow-up to a terminal task with a push config leaves the store empty."""
    push_store = InMemoryPushNotificationConfigStore()
    handler = DefaultRequestHandlerV2(
        agent_executor=_TurnAgent(),
        task_store=InMemoryTaskStore(),
        agent_card=AgentCard(
            capabilities=AgentCapabilities(
                streaming=True, push_notifications=True
            )
        ),
        push_config_store=push_store,
    )
    ctx = ServerCallContext()
    try:
        task = await _start_task(handler)
        done = await handler.on_message_send(
            SendMessageRequest(message=_message('m-2', task)), ctx
        )
        assert isinstance(done, Task)
        assert done.status.state == TaskState.TASK_STATE_COMPLETED

        req = SendMessageRequest(
            message=_message('m-3', task),
            configuration=SendMessageConfiguration(
                task_push_notification_config=TaskPushNotificationConfig(
                    id='cfg-term', url='https://example.com/terminal-hook'
                )
            ),
        )
        with pytest.raises(UnsupportedOperationError, match='terminal'):
            if streaming:
                async for _ in handler.on_message_send_stream(req, ctx):
                    pass
            else:
                await handler.on_message_send(req, ctx)
        assert await push_store.get_info(task.id, ctx) == []
    finally:
        await handler.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(10)
async def test_unsafe_push_url_rejects_follow_up_before_saving_message() -> (
    None
):
    """Push URL validation still runs before append_client_message mutates the task."""
    push_store = InMemoryPushNotificationConfigStore()

    async def _reject_all(url: str) -> bool:
        del url
        return False

    handler = DefaultRequestHandlerV2(
        agent_executor=_TurnAgent(),
        task_store=InMemoryTaskStore(),
        agent_card=AgentCard(
            capabilities=AgentCapabilities(
                streaming=True, push_notifications=True
            )
        ),
        push_config_store=push_store,
        push_url_validator=_reject_all,
    )
    ctx = ServerCallContext()
    try:
        task = await _start_task(handler)
        with pytest.raises(InvalidParamsError):
            await handler.on_message_send(
                SendMessageRequest(
                    message=_message('m-unsafe', task),
                    configuration=SendMessageConfiguration(
                        if_generation_match=task.generation,
                        task_push_notification_config=TaskPushNotificationConfig(
                            id='cfg-bad', url='http://169.254.169.254/'
                        ),
                    ),
                ),
                ctx,
            )
        stored = await handler.on_get_task(GetTaskRequest(id=task.id), ctx)
        assert stored is not None
        assert stored.generation == task.generation
        assert [m.message_id for m in stored.history] == ['m-1']
        assert await push_store.get_info(task.id, ctx) == []
    finally:
        await handler.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(10)
@pytest.mark.parametrize('streaming', [False, True])
async def test_push_config_failure_on_follow_up_keeps_message_without_starting_turn(
    streaming: bool,
) -> None:
    """If saving push config raises on a follow-up, the message stays saved and no turn starts."""

    class _FailingPushConfigStore(InMemoryPushNotificationConfigStore):
        async def set_info(
            self,
            task_id: str,
            notification_config: TaskPushNotificationConfig,
            context: ServerCallContext,
        ) -> TaskPushNotificationConfig:
            del task_id, notification_config, context
            raise RuntimeError('push store unavailable')

    agent = _TurnAgent()
    handler = DefaultRequestHandlerV2(
        agent_executor=agent,
        task_store=InMemoryTaskStore(),
        agent_card=AgentCard(
            capabilities=AgentCapabilities(
                streaming=True, push_notifications=True
            )
        ),
        push_config_store=_FailingPushConfigStore(),
    )
    ctx = ServerCallContext()
    try:
        task = await _start_task(handler)
        req = SendMessageRequest(
            message=_message('m-follow', task),
            configuration=SendMessageConfiguration(
                if_generation_match=task.generation,
                task_push_notification_config=TaskPushNotificationConfig(
                    id='cfg-fail', url='https://example.com/hook'
                ),
            ),
        )
        with pytest.raises(RuntimeError, match='push store unavailable'):
            if streaming:
                async for _ in handler.on_message_send_stream(req, ctx):
                    pass
            else:
                await handler.on_message_send(req, ctx)

        stored = await handler.on_get_task(GetTaskRequest(id=task.id), ctx)
        assert stored is not None
        assert [m.message_id for m in stored.history] == ['m-1', 'm-follow']
        assert stored.generation == task.generation + 1
        assert agent.seen_history == []
        assert stored.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
    finally:
        await handler.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(10)
async def test_long_poll_returns_immediately_when_task_is_ahead() -> None:
    handler = _handler(_TurnAgent(), long_poll_timeout=5)
    try:
        task = await _start_task(handler)
        result = await asyncio.wait_for(
            handler.on_get_task(
                GetTaskRequest(
                    id=task.id, current_generation=task.generation - 1
                ),
                ServerCallContext(),
            ),
            timeout=1,
        )
        assert result.generation == task.generation
    finally:
        await handler.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(10)
async def test_long_poll_waits_for_the_next_change() -> None:
    agent = _TurnAgent()
    agent.gate = asyncio.Event()
    handler = _handler(agent, long_poll_timeout=5)
    try:
        task = await _start_task(handler)
        poll = asyncio.create_task(
            handler.on_get_task(
                GetTaskRequest(id=task.id, current_generation=task.generation),
                ServerCallContext(),
            )
        )
        deadline = asyncio.get_running_loop().time() + 5
        while task.id not in handler._change_notifier._waiters:  # noqa: SLF001
            assert asyncio.get_running_loop().time() < deadline
            await asyncio.sleep(0.01)
        assert not poll.done()

        send = asyncio.create_task(
            handler.on_message_send(
                SendMessageRequest(message=_message('m-2', task)),
                ServerCallContext(),
            )
        )
        result = await asyncio.wait_for(poll, timeout=2)
        assert result.generation == task.generation + 1

        agent.gate.set()
        await send
    finally:
        await handler.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(10)
async def test_long_poll_returns_current_state_on_timeout() -> None:
    handler = _handler(_TurnAgent(), long_poll_timeout=0.1)
    try:
        task = await _start_task(handler)
        result = await handler.on_get_task(
            GetTaskRequest(id=task.id, current_generation=task.generation),
            ServerCallContext(),
        )
        assert result.generation == task.generation
    finally:
        await handler.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(10)
async def test_long_poll_does_not_hold_terminal_tasks() -> None:
    handler = _handler(_TurnAgent(), long_poll_timeout=5)
    try:
        task = await _start_task(handler)
        done = await handler.on_message_send(
            SendMessageRequest(message=_message('m-2', task)),
            ServerCallContext(),
        )
        result = await asyncio.wait_for(
            handler.on_get_task(
                GetTaskRequest(
                    id=task.id, current_generation=done.generation + 10
                ),
                ServerCallContext(),
            ),
            timeout=1,
        )
        assert result.status.state == TaskState.TASK_STATE_COMPLETED
    finally:
        await handler.aclose()


def test_long_poll_timeout_must_be_positive() -> None:
    with pytest.raises(ValueError, match='long_poll_timeout'):
        _handler(_TurnAgent(), long_poll_timeout=0)


@pytest.mark.asyncio
@pytest.mark.timeout(10)
async def test_resume_without_event_log_opens_with_snapshot() -> None:
    handler = _handler(_TurnAgent())
    try:
        task = await _start_task(handler)
        events = handler.on_subscribe_to_task(
            SubscribeToTaskRequest(id=task.id, last_seen_generation=1),
            ServerCallContext(),
        )
        first = await asyncio.wait_for(anext(events), timeout=1)
        await events.aclose()
        assert isinstance(first, Task)
        assert first.generation == task.generation
    finally:
        await handler.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(10)
@pytest.mark.parametrize('last_seen_generation', [None, 1])
async def test_tail_events_ends_on_zero_generation_interrupted_status(
    last_seen_generation: int | None,
) -> None:
    """An interrupted status with generation 0 ends remote and resumed streams cleanly."""
    from collections.abc import AsyncGenerator

    from a2a.server.cluster.event_stream import TaskEventStream, VersionedEvent
    from a2a.server.cluster.version import TaskVersion

    class _ZeroGenInterruptedStream(TaskEventStream):
        @property
        def tracks_generations(self) -> bool:
            return last_seen_generation is not None

        async def publish(
            self,
            task_id: str,
            event: VersionedEvent,
            context: ServerCallContext | None = None,
        ) -> None:
            del task_id, event, context

        async def subscribe(  # type: ignore[override]
            self,
            task_id: str,
            *,
            after: TaskVersion,
            context: ServerCallContext | None = None,
        ) -> AsyncGenerator[VersionedEvent, None]:
            del after, context
            yield VersionedEvent(
                TaskStatusUpdateEvent(
                    task_id=task_id,
                    context_id='ctx-1',
                    status=TaskStatus(
                        state=TaskState.TASK_STATE_INPUT_REQUIRED
                    ),
                    generation=0,
                ),
                TaskVersion(3),
            )
            await asyncio.Event().wait()

        async def subscribe_after_generation(  # type: ignore[override]
            self,
            task_id: str,
            *,
            after_generation: int,
            context: ServerCallContext | None = None,
        ) -> AsyncGenerator[VersionedEvent, None]:
            del after_generation, context
            yield VersionedEvent(
                TaskStatusUpdateEvent(
                    task_id=task_id,
                    context_id='ctx-1',
                    status=TaskStatus(
                        state=TaskState.TASK_STATE_INPUT_REQUIRED
                    ),
                    generation=0,
                ),
                TaskVersion(3),
            )
            await asyncio.Event().wait()

        async def destroy(
            self, task_id: str, context: ServerCallContext | None = None
        ) -> None:
            del task_id, context

    store = InMemoryTaskStore()
    ctx = ServerCallContext()
    await store.save(
        Task(
            id='t-zero-int',
            context_id='ctx-1',
            status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
            generation=2,
        ),
        ctx,
    )
    handler = DefaultRequestHandlerV2(
        agent_executor=_TurnAgent(),
        task_store=store,
        agent_card=AgentCard(capabilities=AgentCapabilities(streaming=True)),
        event_stream=_ZeroGenInterruptedStream(),
    )
    try:
        req = (
            SubscribeToTaskRequest(
                id='t-zero-int', last_seen_generation=last_seen_generation
            )
            if last_seen_generation is not None
            else SubscribeToTaskRequest(id='t-zero-int')
        )

        async def _collect() -> list:
            return [ev async for ev in handler.on_subscribe_to_task(req, ctx)]

        received = await asyncio.wait_for(_collect(), timeout=2.0)
        if last_seen_generation is None:
            assert len(received) == 2
            assert isinstance(received[0], Task)
            assert isinstance(received[1], TaskStatusUpdateEvent)
            assert (
                received[1].status.state == TaskState.TASK_STATE_INPUT_REQUIRED
            )
        else:
            assert len(received) == 1
            assert isinstance(received[0], TaskStatusUpdateEvent)
            assert (
                received[0].status.state == TaskState.TASK_STATE_INPUT_REQUIRED
            )
    finally:
        await handler.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(10)
async def test_remote_subscribe_ends_on_any_interrupted_status() -> None:
    """A snapshot-based remote subscription ends on interrupted status regardless of generation."""
    from collections.abc import AsyncGenerator

    from a2a.server.cluster.event_stream import TaskEventStream, VersionedEvent
    from a2a.server.cluster.version import TaskVersion

    class _LowerGenInterruptedStream(TaskEventStream):
        async def publish(
            self,
            task_id: str,
            event: VersionedEvent,
            context: ServerCallContext | None = None,
        ) -> None:
            del task_id, event, context

        async def subscribe(  # type: ignore[override]
            self,
            task_id: str,
            *,
            after: TaskVersion,
            context: ServerCallContext | None = None,
        ) -> AsyncGenerator[VersionedEvent, None]:
            del after, context
            yield VersionedEvent(
                TaskStatusUpdateEvent(
                    task_id=task_id,
                    context_id='ctx-1',
                    status=TaskStatus(state=TaskState.TASK_STATE_AUTH_REQUIRED),
                    generation=1,
                ),
                TaskVersion(3),
            )
            await asyncio.Event().wait()

        async def destroy(
            self, task_id: str, context: ServerCallContext | None = None
        ) -> None:
            del task_id, context

    store = InMemoryTaskStore()
    ctx = ServerCallContext()
    await store.save(
        Task(
            id='t-low-int',
            context_id='ctx-1',
            status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
            generation=4,
        ),
        ctx,
    )
    handler = DefaultRequestHandlerV2(
        agent_executor=_TurnAgent(),
        task_store=store,
        agent_card=AgentCard(capabilities=AgentCapabilities(streaming=True)),
        event_stream=_LowerGenInterruptedStream(),
    )
    try:

        async def _collect() -> list:
            return [
                ev
                async for ev in handler.on_subscribe_to_task(
                    SubscribeToTaskRequest(id='t-low-int'), ctx
                )
            ]

        received = await asyncio.wait_for(_collect(), timeout=2.0)
        assert len(received) == 2
        assert isinstance(received[0], Task)
        assert isinstance(received[1], TaskStatusUpdateEvent)
        assert received[1].status.state == TaskState.TASK_STATE_AUTH_REQUIRED
    finally:
        await handler.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(10)
async def test_cancel_of_waiting_task_is_one_event() -> None:
    handler = _handler(_TurnAgent())
    try:
        task = await _start_task(handler)
        cancelled = await handler.on_cancel_task(
            CancelTaskRequest(id=task.id), ServerCallContext()
        )
        assert cancelled.status.state == TaskState.TASK_STATE_CANCELED
        assert cancelled.generation == task.generation + 1
        assert cancelled.status.HasField('timestamp')
    finally:
        await handler.aclose()


class _GatedPushSender(PushNotificationSender):
    """Holds the consumer between saving an event and delivering it."""

    def __init__(self) -> None:
        self.gate = asyncio.Event()
        self.gate.set()
        self.entered = asyncio.Event()

    async def send_notification(
        self, task_id: str, event: PushNotificationEvent
    ) -> None:
        self.entered.set()
        await self.gate.wait()


@pytest.mark.asyncio
@pytest.mark.timeout(10)
async def test_subscribe_never_repeats_the_snapshot_generation() -> None:
    sender = _GatedPushSender()
    agent = _TurnAgent()
    agent.gate = asyncio.Event()
    handler = _handler(agent, push_sender=sender)
    try:
        task = await _start_task(handler)
        sender.gate.clear()
        sender.entered.clear()

        async def follow_up() -> list:
            return [
                e
                async for e in handler.on_message_send_stream(
                    SendMessageRequest(message=_message('m-2', task)),
                    ServerCallContext(),
                )
            ]

        turn = asyncio.create_task(follow_up())
        # WORKING is saved, and the snapshot will include it, but it has not
        # been delivered yet.
        await asyncio.wait_for(sender.entered.wait(), timeout=5)
        events = handler.on_subscribe_to_task(
            SubscribeToTaskRequest(id=task.id), ServerCallContext()
        )
        snapshot = await anext(events)
        sender.gate.set()
        agent.gate.set()
        rest = [e async for e in events]
        await turn

        assert isinstance(snapshot, Task)
        assert snapshot.status.state == TaskState.TASK_STATE_WORKING
        assert _generations(rest) == [
            snapshot.generation + 1,
            snapshot.generation + 2,
        ]
    finally:
        await handler.aclose()


class _FailingAgent(AgentExecutor):
    async def execute(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        raise RuntimeError('boom')

    async def cancel(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        pass


@pytest.mark.asyncio
@pytest.mark.timeout(10)
async def test_task_created_by_failure_starts_at_generation_one() -> None:
    handler = _handler(_FailingAgent())
    params = SendMessageRequest(message=_message('m-1'))
    try:
        with pytest.raises(RuntimeError):
            await handler.on_message_send(params, ServerCallContext())
        # The handler assigns the new task's id onto the request message.
        stored = await handler.on_get_task(
            GetTaskRequest(id=params.message.task_id), ServerCallContext()
        )
        assert stored.status.state == TaskState.TASK_STATE_FAILED
        assert stored.generation == 1
    finally:
        await handler.aclose()


class _GrpcContext:
    def __init__(self, remaining: float | None) -> None:
        self._remaining = remaining

    def time_remaining(self) -> float | None:
        return self._remaining


@pytest.mark.parametrize(
    ('remaining', 'expected'),
    [(None, 30.0), (100.0, 30.0), (10.0, 9.5), (0.2, 0.0)],
)
def test_long_poll_hold_ends_before_grpc_deadline(
    remaining: float | None, expected: float
) -> None:
    handler = _handler(_TurnAgent(), long_poll_timeout=30)
    context = ServerCallContext(state={'grpc_context': _GrpcContext(remaining)})
    assert handler._hold_timeout(context) == expected


class _FailsOnSecondTurnAgent(AgentExecutor):
    """Turn 1 asks for input; turn 2 goes WORKING, waits, then raises."""

    def __init__(self) -> None:
        self.working = asyncio.Event()
        self.release = asyncio.Event()

    async def execute(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        task = context.current_task
        if task is None:
            task = new_task_from_user_message(context.message)
            await event_queue.enqueue_event(task)
            await TaskUpdater(
                event_queue, task.id, task.context_id
            ).requires_input()
            return
        await TaskUpdater(event_queue, task.id, task.context_id).start_work()
        self.working.set()
        await self.release.wait()
        raise RuntimeError('boom')

    async def cancel(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        pass


class _PausingFailedSaveStore(InMemoryTaskStore):
    """Holds the first FAILED write until the test releases it."""

    def __init__(self) -> None:
        super().__init__()
        self.failed_save_started = asyncio.Event()
        self.resume = asyncio.Event()

    async def save(self, task: Task, context=None) -> None:
        if (
            task.status.state == TaskState.TASK_STATE_FAILED
            and not self.failed_save_started.is_set()
        ):
            self.failed_save_started.set()
            await self.resume.wait()
        await super().save(task, context)


@pytest.mark.asyncio
@pytest.mark.timeout(10)
async def test_follow_up_waits_for_the_failure_write() -> None:
    """A follow-up arriving while a failed turn is being recorded waits for
    it, then sees the task terminal; it never shares the FAILED generation."""
    agent = _FailsOnSecondTurnAgent()
    store = _PausingFailedSaveStore()
    handler = DefaultRequestHandlerV2(
        agent_executor=agent,
        task_store=store,
        agent_card=AgentCard(capabilities=AgentCapabilities(streaming=True)),
    )
    try:
        task = await _start_task(handler)
        failing = asyncio.create_task(
            handler.on_message_send(
                SendMessageRequest(message=_message('m-2', task)),
                ServerCallContext(),
            )
        )
        await agent.working.wait()
        agent.release.set()
        await store.failed_save_started.wait()

        follow_up = asyncio.create_task(
            handler.on_message_send(
                SendMessageRequest(message=_message('m-3', task)),
                ServerCallContext(),
            )
        )
        await asyncio.sleep(0.1)
        assert not follow_up.done()
        store.resume.set()

        with pytest.raises(RuntimeError):
            await failing
        with pytest.raises(UnsupportedOperationError, match='terminal'):
            await follow_up
        stored = await handler.on_get_task(
            GetTaskRequest(id=task.id), ServerCallContext()
        )
        assert stored.status.state == TaskState.TASK_STATE_FAILED
        assert 'm-3' not in [m.message_id for m in stored.history]
    finally:
        await handler.aclose()
