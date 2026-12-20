import asyncio
import contextlib
import contextvars
import inspect
import logging
import time
import uuid
import warnings

from collections.abc import AsyncGenerator, AsyncIterator, Callable
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from a2a.auth.user import UnauthenticatedUser, User
from a2a.helpers.proto_helpers import (
    new_task_from_user_message,
    new_text_message,
)
from a2a.server.agent_execution import (
    AgentExecutor,
    RequestContext,
    RequestContextBuilder,
    SimpleRequestContextBuilder,
)
from a2a.server.agent_execution.active_task import ActiveTask, EventConsumer
from a2a.server.agent_execution.active_task_registry import ActiveTaskRegistry
from a2a.server.cluster import (
    ConcurrentTaskModificationError,
    StoredTask,
    TaskEventStream,
    TaskVersion,
    VersionedTaskStore,
)
from a2a.server.cluster.event_stream import VersionedEvent
from a2a.server.cluster.work_queue import (
    LOCAL_CLAIM,
    Admission,
    Outcome,
    TaskWorker,
    WorkItem,
    WorkQueue,
)
from a2a.server.context import ServerCallContext
from a2a.server.events import Event, EventQueue, InMemoryQueueManager
from a2a.server.events.event_queue_v2 import EventQueueSource
from a2a.server.id_generator import IDGenerator, IDGeneratorContext
from a2a.server.request_handlers import DefaultRequestHandlerV2
from a2a.server.request_handlers.default_request_handler_v2 import (
    _turn_events,
)
from a2a.server.tasks import (
    InMemoryPushNotificationConfigStore,
    InMemoryTaskStore,
    PushNotificationConfigStore,
    PushNotificationSender,
    TaskStore,
    TaskUpdater,
)
from a2a.server.tasks.base_push_notification_sender import (
    BasePushNotificationSender,
)
from a2a.server.tasks.task_manager import TaskManager
from a2a.types import (
    ContentTypeNotSupportedError,
    ExtensionSupportRequiredError,
    InternalError,
    InvalidAgentResponseError,
    InvalidParamsError,
    PushNotificationNotSupportedError,
    TaskGenerationMismatchError,
    TaskNotCancelableError,
    TaskNotFoundError,
    UnavailableError,
    UnsupportedOperationError,
)
from a2a.types.a2a_pb2 import (
    AgentCapabilities,
    AgentCard,
    AgentExtension,
    AgentInterface,
    AgentSkill,
    Artifact,
    CancelTaskRequest,
    DeleteTaskPushNotificationConfigRequest,
    GetTaskPushNotificationConfigRequest,
    GetTaskRequest,
    ListTaskPushNotificationConfigsRequest,
    ListTasksRequest,
    ListTasksResponse,
    Message,
    Part,
    Role,
    SendMessageConfiguration,
    SendMessageRequest,
    SubscribeToTaskRequest,
    Task,
    TaskArtifactUpdateEvent,
    TaskMessageUpdateEvent,
    TaskPushNotificationConfig,
    TaskState,
    TaskStatus,
    TaskStatusUpdateEvent,
)
from a2a.utils._httpx_compat import httpx_lib
from a2a.utils.constants import TERMINAL_TASK_STATES


pytestmark = pytest.mark.httpx2


def create_default_agent_card():
    """Provides a standard AgentCard with streaming and push notifications enabled for tests."""
    return AgentCard(
        name='test_agent',
        version='1.0',
        capabilities=AgentCapabilities(streaming=True, push_notifications=True),
    )


class MockAgentExecutor(AgentExecutor):
    async def execute(self, context: RequestContext, event_queue: EventQueue):
        if context.message:
            await event_queue.enqueue_event(
                new_task_from_user_message(context.message)
            )

        task_updater = TaskUpdater(
            event_queue,
            str(context.task_id or ''),
            str(context.context_id or ''),
        )

        async for i in self._run():
            parts = [Part(text=f'Event {i}')]
            try:
                await task_updater.update_status(
                    TaskState.TASK_STATE_WORKING,
                    message=task_updater.new_agent_message(parts),
                )
            except RuntimeError:
                break

    async def _run(self):
        for i in range(1000000):
            yield i

    async def cancel(self, context: RequestContext, event_queue: EventQueue):
        pass


def create_sample_task(
    task_id='task1',
    status_state=TaskState.TASK_STATE_SUBMITTED,
    context_id='ctx1',
) -> Task:
    return Task(
        id=task_id, context_id=context_id, status=TaskStatus(state=status_state)
    )


def create_server_call_context() -> ServerCallContext:
    return ServerCallContext(user=UnauthenticatedUser())


class _StatusValidationRecoveryAgent(AgentExecutor):
    async def execute(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        assert context.message is not None
        await event_queue.enqueue_event(
            new_task_from_user_message(context.message)
        )
        updater = TaskUpdater(
            event_queue,
            str(context.task_id or ''),
            str(context.context_id or ''),
        )
        await updater.start_work()
        try:
            await updater.update_status(
                TaskState.TASK_STATE_COMPLETED,
                timestamp='not-a-timestamp',
            )
        except ValueError:
            await updater.failed()

    async def cancel(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        pass


@pytest.mark.asyncio
async def test_status_validation_failure_returns_failed_task() -> None:
    store = InMemoryTaskStore()
    handler = DefaultRequestHandlerV2(
        agent_executor=_StatusValidationRecoveryAgent(),
        task_store=store,
        agent_card=create_default_agent_card(),
    )
    context = create_server_call_context()
    try:
        result = await asyncio.wait_for(
            handler.on_message_send(
                SendMessageRequest(
                    message=Message(
                        role=Role.ROLE_USER,
                        message_id='validation-recovery',
                        parts=[Part(text='test status recovery')],
                    )
                ),
                context,
            ),
            timeout=5,
        )
        assert isinstance(result, Task)
        assert result.status.state == TaskState.TASK_STATE_FAILED
        stored = await store.get(result.id, context)
        assert stored is not None
        assert stored.status.state == TaskState.TASK_STATE_FAILED
    finally:
        await handler.aclose()


class _CompletingAgent(AgentExecutor):
    async def execute(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        assert context.message is not None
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

    async def cancel(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        pass


class _FailCompletedSaveTaskStore(InMemoryTaskStore):
    """Rejects the first COMPLETED write, as a lost database connection would."""

    def __init__(self) -> None:
        super().__init__()
        self.failed_save = False

    async def save(self, task: Task, context: ServerCallContext) -> None:
        if (
            task.status.state == TaskState.TASK_STATE_COMPLETED
            and not self.failed_save
        ):
            self.failed_save = True
            raise ConnectionError('database connection lost')
        await super().save(task, context)


@pytest.mark.asyncio
async def test_failed_terminal_save_records_failed_task() -> None:
    store = _FailCompletedSaveTaskStore()
    handler = DefaultRequestHandlerV2(
        agent_executor=_CompletingAgent(),
        task_store=store,
        agent_card=create_default_agent_card(),
    )
    context = create_server_call_context()
    try:
        with pytest.raises(ConnectionError, match='database connection lost'):
            await asyncio.wait_for(
                handler.on_message_send(
                    SendMessageRequest(
                        message=Message(
                            role=Role.ROLE_USER,
                            message_id='failed-terminal-save',
                            parts=[Part(text='test failed save')],
                        )
                    ),
                    context,
                ),
                timeout=5,
            )
        assert store.failed_save
        listed = await store.list(ListTasksRequest(), context)
        assert len(listed.tasks) == 1
        # The COMPLETED write never landed, so the task must not stay WORKING.
        assert listed.tasks[0].status.state == TaskState.TASK_STATE_FAILED
    finally:
        await handler.aclose()


def test_init_default_dependencies():
    """Test that default dependencies are created if not provided."""
    agent_executor = MockAgentExecutor()
    task_store = InMemoryTaskStore()
    handler = DefaultRequestHandlerV2(
        agent_executor=agent_executor,
        task_store=task_store,
        agent_card=create_default_agent_card(),
    )
    assert isinstance(handler._active_task_registry, ActiveTaskRegistry)
    assert isinstance(
        handler._request_context_builder, SimpleRequestContextBuilder
    )
    assert handler._push_config_store is None
    assert handler._push_sender is None
    assert (
        handler._request_context_builder._should_populate_referred_tasks
        is False
    )
    assert handler._request_context_builder._task_store is None


def test_init_warns_when_queue_manager_passed(caplog):
    """A caller-supplied queue_manager is not honored in v2, so passing one
    must emit a warning instead of being silently ignored (issue #1135).

    Both channels are checked: the DeprecationWarning points at the caller's
    construction site and is filterable in test suites, while the log line
    still reaches headless servers, where DeprecationWarning is hidden by
    Python's default filters outside __main__.
    """
    queue_manager = InMemoryQueueManager()
    with (
        caplog.at_level(logging.WARNING),
        pytest.warns(DeprecationWarning, match='queue_manager') as record,
    ):
        DefaultRequestHandlerV2(
            agent_executor=MockAgentExecutor(),
            task_store=InMemoryTaskStore(),
            agent_card=create_default_agent_card(),
            queue_manager=queue_manager,
        )
    # stacklevel=2 must attribute the warning to this file, not to the handler.
    assert record[0].filename == __file__
    assert any(
        'queue_manager' in rec.message and rec.levelno == logging.WARNING
        for rec in caplog.records
    )


def test_init_no_warning_without_queue_manager(caplog):
    """No warning is emitted when queue_manager is omitted."""
    with caplog.at_level(logging.WARNING), warnings.catch_warnings():
        warnings.simplefilter('error', DeprecationWarning)
        DefaultRequestHandlerV2(
            agent_executor=MockAgentExecutor(),
            task_store=InMemoryTaskStore(),
            agent_card=create_default_agent_card(),
        )
    assert not any(
        'queue_manager' in record.message for record in caplog.records
    )


@pytest.mark.asyncio
async def test_on_get_task_not_found():
    """Test on_get_task when task_store.get returns None."""
    mock_task_store = AsyncMock(spec=TaskStore)
    mock_task_store.get.return_value = None
    request_handler = DefaultRequestHandlerV2(
        agent_executor=MockAgentExecutor(),
        task_store=mock_task_store,
        agent_card=create_default_agent_card(),
    )
    params = GetTaskRequest(id='non_existent_task')
    context = create_server_call_context()
    with pytest.raises(TaskNotFoundError):
        await request_handler.on_get_task(params, context)
    mock_task_store.get.assert_awaited_once_with('non_existent_task', context)


@pytest.mark.asyncio
async def test_on_list_tasks_success():
    """Test on_list_tasks successfully returns a page of tasks ."""
    mock_task_store = AsyncMock(spec=TaskStore)
    task2 = create_sample_task(task_id='task2')
    task2.artifacts.extend(
        [
            Artifact(
                artifact_id='artifact1',
                parts=[Part(text='Hello world!')],
                name='conversion_result',
            )
        ]
    )
    mock_page = ListTasksResponse(
        tasks=[create_sample_task(task_id='task1'), task2],
        next_page_token='123',  # noqa: S106
    )
    mock_task_store.list.return_value = mock_page
    request_handler = DefaultRequestHandlerV2(
        agent_executor=AsyncMock(spec=AgentExecutor),
        task_store=mock_task_store,
        agent_card=create_default_agent_card(),
    )
    params = ListTasksRequest(include_artifacts=True, page_size=10)
    context = create_server_call_context()
    result = await request_handler.on_list_tasks(params, context)
    mock_task_store.list.assert_awaited_once_with(params, context)
    assert result.tasks == mock_page.tasks
    assert result.next_page_token == mock_page.next_page_token


@pytest.mark.asyncio
async def test_on_list_tasks_excludes_artifacts():
    """Test on_list_tasks excludes artifacts from returned tasks."""
    mock_task_store = AsyncMock(spec=TaskStore)
    task2 = create_sample_task(task_id='task2')
    task2.artifacts.extend(
        [
            Artifact(
                artifact_id='artifact1',
                parts=[Part(text='Hello world!')],
                name='conversion_result',
            )
        ]
    )
    mock_page = ListTasksResponse(
        tasks=[create_sample_task(task_id='task1'), task2],
        next_page_token='123',  # noqa: S106
    )
    mock_task_store.list.return_value = mock_page
    request_handler = DefaultRequestHandlerV2(
        agent_executor=AsyncMock(spec=AgentExecutor),
        task_store=mock_task_store,
        agent_card=create_default_agent_card(),
    )
    params = ListTasksRequest(include_artifacts=False, page_size=10)
    context = create_server_call_context()
    result = await request_handler.on_list_tasks(params, context)
    assert not result.tasks[1].artifacts


@pytest.mark.asyncio
async def test_on_list_tasks_applies_history_length():
    """Test on_list_tasks applies history length filter."""
    mock_task_store = AsyncMock(spec=TaskStore)
    history = [
        new_text_message('Hello 1!'),
        new_text_message('Hello 2!'),
    ]
    task2 = create_sample_task(task_id='task2')
    task2.history.extend(history)
    mock_page = ListTasksResponse(
        tasks=[create_sample_task(task_id='task1'), task2],
        next_page_token='123',  # noqa: S106
    )
    mock_task_store.list.return_value = mock_page
    request_handler = DefaultRequestHandlerV2(
        agent_executor=AsyncMock(spec=AgentExecutor),
        task_store=mock_task_store,
        agent_card=create_default_agent_card(),
    )
    params = ListTasksRequest(history_length=1, page_size=10)
    context = create_server_call_context()
    result = await request_handler.on_list_tasks(params, context)
    assert result.tasks[1].history == [history[1]]


@pytest.mark.asyncio
async def test_on_list_tasks_negative_history_length_error():
    """Test on_list_tasks raises error for negative history length."""
    mock_task_store = AsyncMock(spec=TaskStore)
    request_handler = DefaultRequestHandlerV2(
        agent_executor=AsyncMock(spec=AgentExecutor),
        task_store=mock_task_store,
        agent_card=create_default_agent_card(),
    )
    params = ListTasksRequest(history_length=-1, page_size=10)
    context = create_server_call_context()
    with pytest.raises(InvalidParamsError) as exc_info:
        await request_handler.on_list_tasks(params, context)
    assert 'history length must be non-negative' in exc_info.value.message


@pytest.mark.asyncio
async def test_on_cancel_task_task_not_found():
    """Test on_cancel_task when the task is not found."""
    mock_task_store = AsyncMock(spec=TaskStore)
    mock_task_store.get.return_value = None
    request_handler = DefaultRequestHandlerV2(
        agent_executor=MockAgentExecutor(),
        task_store=mock_task_store,
        agent_card=create_default_agent_card(),
    )
    params = CancelTaskRequest(id='task_not_found_for_cancel')
    context = create_server_call_context()
    with pytest.raises(TaskNotFoundError):
        await request_handler.on_cancel_task(params, context)
    mock_task_store.get.assert_awaited_once_with(
        'task_not_found_for_cancel', context
    )


class HelloAgentExecutor(AgentExecutor):
    async def execute(self, context: RequestContext, event_queue: EventQueue):
        task = context.current_task
        if not task:
            assert context.message is not None, (
                'A message is required to create a new task'
            )
            task = new_task_from_user_message(context.message)
            await event_queue.enqueue_event(task)
        updater = TaskUpdater(event_queue, task.id, task.context_id)
        try:
            parts = [Part(text='I am working')]
            await updater.update_status(
                TaskState.TASK_STATE_WORKING,
                message=updater.new_agent_message(parts),
            )
        except Exception as e:  # noqa: BLE001
            logging.warning('Error: %s', e)
            return
        await updater.add_artifact(
            [Part(text='Hello world!')], name='conversion_result'
        )
        await updater.complete()

    async def cancel(self, context: RequestContext, event_queue: EventQueue):
        pass


class EarlyFailingAgentExecutor(AgentExecutor):
    async def execute(self, context: RequestContext, event_queue: EventQueue):
        raise RuntimeError('early producer failure')

    async def cancel(self, context: RequestContext, event_queue: EventQueue):
        pass


class LateFailingTerminalAgentExecutor(AgentExecutor):
    def __init__(
        self, terminal_state: TaskState, terminal_state_persisted: asyncio.Event
    ) -> None:
        self.terminal_state = terminal_state
        self.terminal_state_persisted = terminal_state_persisted
        self.raised = asyncio.Event()

    async def execute(self, context: RequestContext, event_queue: EventQueue):
        assert context.message is not None
        task = new_task_from_user_message(context.message)
        await event_queue.enqueue_event(task)
        task_updater = TaskUpdater(event_queue, task.id, task.context_id)
        await task_updater.update_status(self.terminal_state)
        await self.terminal_state_persisted.wait()
        self.raised.set()
        raise RuntimeError('late producer failure')

    async def cancel(self, context: RequestContext, event_queue: EventQueue):
        pass


class FailsAfterTaskAgentExecutor(AgentExecutor):
    """Enqueues a Task with its own metadata, then raises when allowed to."""

    def __init__(self) -> None:
        self.may_raise = asyncio.Event()
        self.task_id: str | None = None

    async def execute(self, context: RequestContext, event_queue: EventQueue):
        assert context.message is not None
        task = new_task_from_user_message(context.message)
        task.metadata.update({'agent_key': 'kept'})
        self.task_id = task.id
        await event_queue.enqueue_event(task)
        # Bounded, so the test fails rather than hangs if the hook never fires.
        await asyncio.wait_for(self.may_raise.wait(), timeout=5)
        raise RuntimeError('model call failed')

    async def cancel(self, context: RequestContext, event_queue: EventQueue):
        pass


class WorksThenFailsAgentExecutor(AgentExecutor):
    """Reports WORKING with a status message, then raises."""

    def __init__(self) -> None:
        self.task_id: str | None = None
        self.raised_at: datetime | None = None

    async def execute(self, context: RequestContext, event_queue: EventQueue):
        assert context.message is not None
        task = new_task_from_user_message(context.message)
        self.task_id = task.id
        await event_queue.enqueue_event(task)
        task_updater = TaskUpdater(event_queue, task.id, task.context_id)
        await task_updater.update_status(
            TaskState.TASK_STATE_WORKING,
            message=task_updater.new_agent_message([Part(text='halfway')]),
        )
        # Fail only after the WORKING status, with its timestamp, is stored.
        await asyncio.sleep(0.05)
        self.raised_at = datetime.now(timezone.utc)
        raise RuntimeError('model call failed')

    async def cancel(self, context: RequestContext, event_queue: EventQueue):
        pass


class RepliesThenFailsAgentExecutor(AgentExecutor):
    """Answers a follow-up with a Message, then raises."""

    async def execute(self, context: RequestContext, event_queue: EventQueue):
        task_updater = TaskUpdater(
            event_queue, context.task_id, context.context_id
        )
        await event_queue.enqueue_event(
            task_updater.new_agent_message([Part(text='on it')])
        )
        raise RuntimeError('model call failed')

    async def cancel(self, context: RequestContext, event_queue: EventQueue):
        pass


class FailedStatusAgentExecutor(AgentExecutor):
    async def execute(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        assert context.message is not None
        task = new_task_from_user_message(context.message)
        await event_queue.enqueue_event(task)
        task_updater = TaskUpdater(event_queue, task.id, task.context_id)
        await task_updater.update_status(TaskState.TASK_STATE_FAILED)

    async def cancel(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        pass


class FailedStatusThenRaisesAgentExecutor(FailedStatusAgentExecutor):
    def __init__(self) -> None:
        self.exception = RuntimeError('late producer failure')

    async def execute(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        await super().execute(context, event_queue)
        raise self.exception


async def send_message_with_early_failure(
    request_handler: DefaultRequestHandlerV2,
    params: SendMessageRequest,
    context: ServerCallContext,
) -> Message | Task | None:
    try:
        return await request_handler.on_message_send(params, context)
    except RuntimeError as e:
        assert str(e) == 'early producer failure'
        return None


@pytest.mark.asyncio
async def test_on_get_task_limit_history():
    task_store = InMemoryTaskStore()
    push_store = InMemoryPushNotificationConfigStore()
    request_handler = DefaultRequestHandlerV2(
        agent_executor=HelloAgentExecutor(),
        task_store=task_store,
        push_config_store=push_store,
        agent_card=create_default_agent_card(),
    )
    params = SendMessageRequest(
        message=Message(
            role=Role.ROLE_USER, message_id='msg_push', parts=[Part(text='Hi')]
        ),
        configuration=SendMessageConfiguration(
            accepted_output_modes=['text/plain']
        ),
    )
    result = await request_handler.on_message_send(
        params, create_server_call_context()
    )
    assert result is not None
    assert isinstance(result, Task)
    get_task_result = await request_handler.on_get_task(
        GetTaskRequest(id=result.id, history_length=1),
        create_server_call_context(),
    )
    assert get_task_result is not None
    assert isinstance(get_task_result, Task)
    assert (
        get_task_result.history is not None
        and len(get_task_result.history) == 1
    )


async def wait_until(predicate, timeout: float = 0.2, interval: float = 0.0):
    """Await until predicate() is True or timeout elapses."""
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while True:
        if predicate():
            return
        if loop.time() >= end:
            raise AssertionError('condition not met within timeout')
        await asyncio.sleep(interval)


@pytest.mark.asyncio
async def test_set_task_push_notification_config_no_notifier():
    """Test on_create_task_push_notification_config when _push_config_store is None."""
    request_handler = DefaultRequestHandlerV2(
        agent_executor=MockAgentExecutor(),
        task_store=AsyncMock(spec=TaskStore),
        push_config_store=None,
        agent_card=create_default_agent_card(),
    )
    params = TaskPushNotificationConfig(
        task_id='task1', url='http://example.com'
    )
    with pytest.raises(PushNotificationNotSupportedError):
        await request_handler.on_create_task_push_notification_config(
            params, create_server_call_context()
        )


@pytest.mark.asyncio
async def test_set_task_push_notification_config_task_not_found():
    """Test on_create_task_push_notification_config when task is not found."""
    mock_task_store = AsyncMock(spec=TaskStore)
    mock_task_store.get.return_value = None
    mock_push_store = AsyncMock(spec=PushNotificationConfigStore)
    mock_push_sender = AsyncMock(spec=PushNotificationSender)
    request_handler = DefaultRequestHandlerV2(
        agent_executor=MockAgentExecutor(),
        task_store=mock_task_store,
        push_config_store=mock_push_store,
        push_sender=mock_push_sender,
        agent_card=create_default_agent_card(),
    )
    params = TaskPushNotificationConfig(
        task_id='non_existent_task', url='http://example.com'
    )
    context = create_server_call_context()
    with pytest.raises(TaskNotFoundError):
        await request_handler.on_create_task_push_notification_config(
            params, context
        )
    mock_task_store.get.assert_awaited_once_with('non_existent_task', context)
    mock_push_store.set_info.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('store_kind', ['inmemory', 'database'])
async def test_create_task_push_notification_config_returns_stored_id(
    store_kind,
):
    """Test on_create_task_push_notification_config returns the id that was stored."""
    if store_kind == 'database':
        pytest.importorskip('sqlalchemy')
        pytest.importorskip('aiosqlite')
        from a2a.server.tasks.database_push_notification_config_store import (
            DatabasePushNotificationConfigStore,
        )
        from sqlalchemy.ext.asyncio import create_async_engine

        engine = create_async_engine(
            'sqlite+aiosqlite:///file:pushidv2?mode=memory&cache=shared&uri=true'
        )
        push_config_store = DatabasePushNotificationConfigStore(engine=engine)
    else:
        push_config_store = InMemoryPushNotificationConfigStore()

    task = create_sample_task()
    task_store = InMemoryTaskStore()
    context = create_server_call_context()
    await task_store.save(task, context)

    request_handler = DefaultRequestHandlerV2(
        agent_executor=MockAgentExecutor(),
        task_store=task_store,
        push_config_store=push_config_store,
        agent_card=create_default_agent_card(),
    )
    params = TaskPushNotificationConfig(
        task_id=task.id, url='http://example.com'
    )

    response = await request_handler.on_create_task_push_notification_config(
        params, context
    )

    stored = await push_config_store.get_info(task.id, context)
    if store_kind == 'database':
        await engine.dispose()

    assert response.id == task.id
    assert list(stored) == [response]
    assert params.id == '', 'the request object must not be mutated'


@pytest.mark.asyncio
async def test_create_task_push_notification_config_normalizes_when_store_returns_none():
    """A custom store that still returns None from set_info keeps working."""
    push_config_store = AsyncMock(spec=PushNotificationConfigStore)
    push_config_store.set_info.return_value = None

    task = create_sample_task()
    task_store = InMemoryTaskStore()
    context = create_server_call_context()
    await task_store.save(task, context)

    request_handler = DefaultRequestHandlerV2(
        agent_executor=MockAgentExecutor(),
        task_store=task_store,
        push_config_store=push_config_store,
        agent_card=create_default_agent_card(),
    )
    params = TaskPushNotificationConfig(
        task_id=task.id, url='http://example.com'
    )

    response = await request_handler.on_create_task_push_notification_config(
        params, context
    )

    assert (response.task_id, response.id) == (task.id, task.id)
    assert response.protocol_version == '1.1'
    assert params.id == '', 'the request object must not be mutated'


@pytest.mark.asyncio
async def test_get_task_push_notification_config_no_store():
    """Test on_get_task_push_notification_config when _push_config_store is None."""
    request_handler = DefaultRequestHandlerV2(
        agent_executor=MockAgentExecutor(),
        task_store=AsyncMock(spec=TaskStore),
        push_config_store=None,
        agent_card=create_default_agent_card(),
    )
    params = GetTaskPushNotificationConfigRequest(
        task_id='task1', id='task_push_notification_config'
    )
    with pytest.raises(PushNotificationNotSupportedError):
        await request_handler.on_get_task_push_notification_config(
            params, create_server_call_context()
        )


@pytest.mark.asyncio
async def test_get_task_push_notification_config_task_not_found():
    """Test on_get_task_push_notification_config when task is not found."""
    mock_task_store = AsyncMock(spec=TaskStore)
    mock_task_store.get.return_value = None
    mock_push_store = AsyncMock(spec=PushNotificationConfigStore)
    request_handler = DefaultRequestHandlerV2(
        agent_executor=MockAgentExecutor(),
        task_store=mock_task_store,
        push_config_store=mock_push_store,
        agent_card=create_default_agent_card(),
    )
    params = GetTaskPushNotificationConfigRequest(
        task_id='non_existent_task', id='task_push_notification_config'
    )
    context = create_server_call_context()
    with pytest.raises(TaskNotFoundError):
        await request_handler.on_get_task_push_notification_config(
            params, context
        )
    mock_task_store.get.assert_awaited_once_with('non_existent_task', context)
    mock_push_store.get_info.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_task_push_notification_config_info_not_found():
    """Test on_get_task_push_notification_config when push_config_store.get_info returns None."""
    mock_task_store = AsyncMock(spec=TaskStore)
    sample_task = create_sample_task(task_id='non_existent_task')
    mock_task_store.get.return_value = sample_task
    mock_push_store = AsyncMock(spec=PushNotificationConfigStore)
    mock_push_store.get_info.return_value = None
    request_handler = DefaultRequestHandlerV2(
        agent_executor=MockAgentExecutor(),
        task_store=mock_task_store,
        push_config_store=mock_push_store,
        agent_card=create_default_agent_card(),
    )
    params = GetTaskPushNotificationConfigRequest(
        task_id='non_existent_task', id='task_push_notification_config'
    )
    context = create_server_call_context()
    with pytest.raises(TaskNotFoundError):
        await request_handler.on_get_task_push_notification_config(
            params, context
        )
    mock_task_store.get.assert_awaited_once_with('non_existent_task', context)
    mock_push_store.get_info.assert_awaited_once_with(
        'non_existent_task', context
    )


@pytest.mark.asyncio
async def test_get_task_push_notification_config_info_with_config():
    """Test on_get_task_push_notification_config with valid push config id"""
    mock_task_store = AsyncMock(spec=TaskStore)
    mock_task_store.get.return_value = Task(id='task_1', context_id='ctx_1')
    push_store = InMemoryPushNotificationConfigStore()
    request_handler = DefaultRequestHandlerV2(
        agent_executor=MockAgentExecutor(),
        task_store=mock_task_store,
        push_config_store=push_store,
        agent_card=create_default_agent_card(),
    )
    set_config_params = TaskPushNotificationConfig(
        task_id='task_1', id='config_id', url='http://example.com'
    )
    context = create_server_call_context()
    await request_handler.on_create_task_push_notification_config(
        set_config_params, context
    )
    params = GetTaskPushNotificationConfigRequest(
        task_id='task_1', id='config_id'
    )
    result: TaskPushNotificationConfig = (
        await request_handler.on_get_task_push_notification_config(
            params, context
        )
    )
    assert result is not None
    assert result.task_id == 'task_1'
    assert result.url == set_config_params.url
    assert result.id == 'config_id'


@pytest.mark.asyncio
async def test_get_task_push_notification_config_info_with_config_no_id():
    """Test on_get_task_push_notification_config with no push config id"""
    mock_task_store = AsyncMock(spec=TaskStore)
    mock_task_store.get.return_value = Task(id='task_1', context_id='ctx_1')
    push_store = InMemoryPushNotificationConfigStore()
    request_handler = DefaultRequestHandlerV2(
        agent_executor=MockAgentExecutor(),
        task_store=mock_task_store,
        push_config_store=push_store,
        agent_card=create_default_agent_card(),
    )
    set_config_params = TaskPushNotificationConfig(
        task_id='task_1', url='http://example.com'
    )
    await request_handler.on_create_task_push_notification_config(
        set_config_params, create_server_call_context()
    )
    params = GetTaskPushNotificationConfigRequest(task_id='task_1', id='task_1')
    result: TaskPushNotificationConfig = (
        await request_handler.on_get_task_push_notification_config(
            params, create_server_call_context()
        )
    )
    assert result is not None
    assert result.task_id == 'task_1'
    assert result.url == set_config_params.url
    assert result.id == 'task_1'


@pytest.mark.asyncio
async def test_on_subscribe_to_task_task_not_found():
    """Test on_subscribe_to_task when the task is not found."""
    mock_task_store = AsyncMock(spec=TaskStore)
    mock_task_store.get.return_value = None
    request_handler = DefaultRequestHandlerV2(
        agent_executor=MockAgentExecutor(),
        task_store=mock_task_store,
        agent_card=create_default_agent_card(),
    )
    params = SubscribeToTaskRequest(id='resub_task_not_found')
    context = create_server_call_context()
    with pytest.raises(TaskNotFoundError):
        async for _ in request_handler.on_subscribe_to_task(params, context):
            pass
    mock_task_store.get.assert_awaited_once_with(
        'resub_task_not_found', context
    )


@pytest.mark.asyncio
async def test_on_message_send_stream():
    request_handler = DefaultRequestHandlerV2(
        MockAgentExecutor(),
        InMemoryTaskStore(),
        create_default_agent_card(),
    )
    message_params = SendMessageRequest(
        message=Message(
            role=Role.ROLE_USER,
            message_id='msg-123',
            parts=[Part(text='How are you?')],
        )
    )

    async def consume_stream():
        events = []
        async for event in request_handler.on_message_send_stream(
            message_params, create_server_call_context()
        ):
            events.append(event)
            if len(events) >= 3:
                break
        return events

    start = time.perf_counter()
    events = await consume_stream()
    elapsed = time.perf_counter() - start
    assert len(events) == 3
    assert elapsed < 0.5
    task, event0, event1 = events
    assert isinstance(task, Task)
    assert task.history[0].parts[0].text == 'How are you?'

    assert isinstance(event0, TaskStatusUpdateEvent)
    assert event0.status.message.parts[0].text == 'Event 0'

    assert isinstance(event1, TaskStatusUpdateEvent)
    assert event1.status.message.parts[0].text == 'Event 1'


@pytest.mark.asyncio
async def test_list_task_push_notification_config_no_store():
    """Test on_list_task_push_notification_configs when _push_config_store is None."""
    request_handler = DefaultRequestHandlerV2(
        agent_executor=MockAgentExecutor(),
        task_store=AsyncMock(spec=TaskStore),
        push_config_store=None,
        agent_card=create_default_agent_card(),
    )
    params = ListTaskPushNotificationConfigsRequest(task_id='task1')
    with pytest.raises(PushNotificationNotSupportedError):
        await request_handler.on_list_task_push_notification_configs(
            params, create_server_call_context()
        )


@pytest.mark.asyncio
async def test_list_task_push_notification_config_task_not_found():
    """Test on_list_task_push_notification_configs when task is not found."""
    mock_task_store = AsyncMock(spec=TaskStore)
    mock_task_store.get.return_value = None
    mock_push_store = AsyncMock(spec=PushNotificationConfigStore)
    request_handler = DefaultRequestHandlerV2(
        agent_executor=MockAgentExecutor(),
        task_store=mock_task_store,
        push_config_store=mock_push_store,
        agent_card=create_default_agent_card(),
    )
    params = ListTaskPushNotificationConfigsRequest(task_id='non_existent_task')
    context = create_server_call_context()
    with pytest.raises(TaskNotFoundError):
        await request_handler.on_list_task_push_notification_configs(
            params, context
        )
    mock_task_store.get.assert_awaited_once_with('non_existent_task', context)
    mock_push_store.get_info.assert_not_awaited()


@pytest.mark.asyncio
async def test_list_no_task_push_notification_config_info():
    """Test on_get_task_push_notification_config when push_config_store.get_info returns []"""
    mock_task_store = AsyncMock(spec=TaskStore)
    sample_task = create_sample_task(task_id='non_existent_task')
    mock_task_store.get.return_value = sample_task
    push_store = InMemoryPushNotificationConfigStore()
    request_handler = DefaultRequestHandlerV2(
        agent_executor=MockAgentExecutor(),
        task_store=mock_task_store,
        push_config_store=push_store,
        agent_card=create_default_agent_card(),
    )
    params = ListTaskPushNotificationConfigsRequest(task_id='non_existent_task')
    result = await request_handler.on_list_task_push_notification_configs(
        params, create_server_call_context()
    )
    assert result.configs == []


@pytest.mark.asyncio
async def test_list_task_push_notification_config_info_with_config():
    """Test on_list_task_push_notification_configs with push config+id"""
    mock_task_store = AsyncMock(spec=TaskStore)
    sample_task = create_sample_task(task_id='non_existent_task')
    mock_task_store.get.return_value = sample_task
    push_config1 = TaskPushNotificationConfig(
        task_id='task_1',
        id='config_1',
        url='http://example.com',
        protocol_version='1.1',
    )
    push_config2 = TaskPushNotificationConfig(
        task_id='task_1',
        id='config_2',
        url='http://example.com',
        protocol_version='1.1',
    )
    push_store = InMemoryPushNotificationConfigStore()
    context = create_server_call_context()
    await push_store.set_info('task_1', push_config1, context)
    await push_store.set_info('task_1', push_config2, context)
    await push_store.set_info('task_2', push_config1, context)
    request_handler = DefaultRequestHandlerV2(
        agent_executor=MockAgentExecutor(),
        task_store=mock_task_store,
        push_config_store=push_store,
        agent_card=create_default_agent_card(),
    )
    params = ListTaskPushNotificationConfigsRequest(task_id='task_1')
    result = await request_handler.on_list_task_push_notification_configs(
        params, create_server_call_context()
    )
    assert len(result.configs) == 2
    assert result.configs[0].task_id == 'task_1'
    assert result.configs[0] == push_config1
    assert result.configs[1].task_id == 'task_1'
    assert result.configs[1] == push_config2


@pytest.mark.asyncio
async def test_list_task_push_notification_config_info_with_config_and_no_id():
    """Test on_list_task_push_notification_configs with no push config id"""
    mock_task_store = AsyncMock(spec=TaskStore)
    mock_task_store.get.return_value = Task(id='task_1', context_id='ctx_1')
    push_store = InMemoryPushNotificationConfigStore()
    request_handler = DefaultRequestHandlerV2(
        agent_executor=MockAgentExecutor(),
        task_store=mock_task_store,
        push_config_store=push_store,
        agent_card=create_default_agent_card(),
    )
    set_config_params1 = TaskPushNotificationConfig(
        task_id='task_1', url='http://example.com'
    )
    await request_handler.on_create_task_push_notification_config(
        set_config_params1, create_server_call_context()
    )
    set_config_params2 = TaskPushNotificationConfig(
        task_id='task_1', url='http://example.com'
    )
    await request_handler.on_create_task_push_notification_config(
        set_config_params2, create_server_call_context()
    )
    params = ListTaskPushNotificationConfigsRequest(task_id='task_1')
    result = await request_handler.on_list_task_push_notification_configs(
        params, create_server_call_context()
    )
    assert len(result.configs) == 1
    assert result.configs[0].task_id == 'task_1'
    assert result.configs[0].url == set_config_params2.url
    assert result.configs[0].id == 'task_1'


@pytest.mark.asyncio
async def test_delete_task_push_notification_config_no_store():
    """Test on_delete_task_push_notification_config when _push_config_store is None."""
    request_handler = DefaultRequestHandlerV2(
        agent_executor=MockAgentExecutor(),
        task_store=AsyncMock(spec=TaskStore),
        push_config_store=None,
        agent_card=create_default_agent_card(),
    )
    params = DeleteTaskPushNotificationConfigRequest(
        task_id='task1', id='config1'
    )
    with pytest.raises(PushNotificationNotSupportedError) as exc_info:
        await request_handler.on_delete_task_push_notification_config(
            params, create_server_call_context()
        )
    assert isinstance(exc_info.value, PushNotificationNotSupportedError)


@pytest.mark.asyncio
async def test_delete_task_push_notification_config_task_not_found():
    """Test on_delete_task_push_notification_config when task is not found."""
    mock_task_store = AsyncMock(spec=TaskStore)
    mock_task_store.get.return_value = None
    mock_push_store = AsyncMock(spec=PushNotificationConfigStore)
    request_handler = DefaultRequestHandlerV2(
        agent_executor=MockAgentExecutor(),
        task_store=mock_task_store,
        push_config_store=mock_push_store,
        agent_card=create_default_agent_card(),
    )
    params = DeleteTaskPushNotificationConfigRequest(
        task_id='non_existent_task', id='config1'
    )
    context = create_server_call_context()
    with pytest.raises(TaskNotFoundError):
        await request_handler.on_delete_task_push_notification_config(
            params, context
        )
    mock_task_store.get.assert_awaited_once_with('non_existent_task', context)
    mock_push_store.get_info.assert_not_awaited()


@pytest.mark.asyncio
async def test_delete_no_task_push_notification_config_info():
    """Test on_delete_task_push_notification_config without config info"""
    mock_task_store = AsyncMock(spec=TaskStore)
    sample_task = create_sample_task(task_id='task_1')
    mock_task_store.get.return_value = sample_task
    push_store = InMemoryPushNotificationConfigStore()
    await push_store.set_info(
        'task_2',
        TaskPushNotificationConfig(id='config_1', url='http://example.com'),
        create_server_call_context(),
    )
    request_handler = DefaultRequestHandlerV2(
        agent_executor=MockAgentExecutor(),
        task_store=mock_task_store,
        push_config_store=push_store,
        agent_card=create_default_agent_card(),
    )
    params = DeleteTaskPushNotificationConfigRequest(
        task_id='task1', id='config_non_existant'
    )
    result = await request_handler.on_delete_task_push_notification_config(
        params, create_server_call_context()
    )
    assert result is None
    params = DeleteTaskPushNotificationConfigRequest(
        task_id='task2', id='config_non_existant'
    )
    result = await request_handler.on_delete_task_push_notification_config(
        params, create_server_call_context()
    )
    assert result is None


@pytest.mark.asyncio
async def test_delete_task_push_notification_config_info_with_config():
    """Test on_list_task_push_notification_configs with push config+id"""
    mock_task_store = AsyncMock(spec=TaskStore)
    sample_task = create_sample_task(task_id='non_existent_task')
    mock_task_store.get.return_value = sample_task
    push_config1 = TaskPushNotificationConfig(
        task_id='task_1',
        id='config_1',
        url='http://example.com',
        protocol_version='1.1',
    )
    push_config2 = TaskPushNotificationConfig(
        task_id='task_1',
        id='config_2',
        url='http://example.com',
        protocol_version='1.1',
    )
    push_store = InMemoryPushNotificationConfigStore()
    context = create_server_call_context()
    await push_store.set_info('task_1', push_config1, context)
    await push_store.set_info('task_1', push_config2, context)
    await push_store.set_info('task_2', push_config1, context)
    request_handler = DefaultRequestHandlerV2(
        agent_executor=MockAgentExecutor(),
        task_store=mock_task_store,
        push_config_store=push_store,
        agent_card=create_default_agent_card(),
    )
    params = DeleteTaskPushNotificationConfigRequest(
        task_id='task_1', id='config_1'
    )
    result1 = await request_handler.on_delete_task_push_notification_config(
        params, create_server_call_context()
    )
    assert result1 is None
    result2 = await request_handler.on_list_task_push_notification_configs(
        ListTaskPushNotificationConfigsRequest(task_id='task_1'),
        create_server_call_context(),
    )
    assert len(result2.configs) == 1
    assert result2.configs[0].task_id == 'task_1'
    assert result2.configs[0] == push_config2


@pytest.mark.asyncio
async def test_delete_task_push_notification_config_info_with_config_and_no_id():
    """Test on_list_task_push_notification_configs with no push config id"""
    mock_task_store = AsyncMock(spec=TaskStore)
    sample_task = create_sample_task(task_id='non_existent_task')
    mock_task_store.get.return_value = sample_task
    push_config = TaskPushNotificationConfig(url='http://example.com')
    push_store = InMemoryPushNotificationConfigStore()
    context = create_server_call_context()
    await push_store.set_info('task_1', push_config, context)
    await push_store.set_info('task_1', push_config, context)
    request_handler = DefaultRequestHandlerV2(
        agent_executor=MockAgentExecutor(),
        task_store=mock_task_store,
        push_config_store=push_store,
        agent_card=create_default_agent_card(),
    )
    params = DeleteTaskPushNotificationConfigRequest(
        task_id='task_1', id='task_1'
    )
    result = await request_handler.on_delete_task_push_notification_config(
        params, create_server_call_context()
    )
    assert result is None
    result2 = await request_handler.on_list_task_push_notification_configs(
        ListTaskPushNotificationConfigsRequest(task_id='task_1'),
        create_server_call_context(),
    )
    assert len(result2.configs) == 0


def create_input_mode_handler(*, validate_input_modes: bool):
    """A handler whose card declares text/plain as its only input mode."""
    return DefaultRequestHandlerV2(
        # HelloAgentExecutor reaches a terminal state; MockAgentExecutor
        # streams forever, so a blocking send against it never returns.
        agent_executor=HelloAgentExecutor(),
        task_store=InMemoryTaskStore(),
        agent_card=AgentCard(
            name='test_agent',
            version='1.0',
            capabilities=AgentCapabilities(streaming=True),
            default_input_modes=['text/plain'],
        ),
        validate_input_modes=validate_input_modes,
    )


def create_undeclared_media_type_request():
    return SendMessageRequest(
        message=Message(
            role=Role.ROLE_USER,
            message_id='msg_bad_media_type',
            parts=[Part(text='hello', media_type='application/x-nope')],
        )
    )


@pytest.mark.asyncio
async def test_on_message_send_rejects_undeclared_media_type_when_enabled():
    handler = create_input_mode_handler(validate_input_modes=True)

    with pytest.raises(ContentTypeNotSupportedError):
        await handler.on_message_send(
            create_undeclared_media_type_request(),
            create_server_call_context(),
        )


@pytest.mark.asyncio
async def test_on_message_send_allows_undeclared_media_type_by_default():
    """The check is opt-in, so an unflagged handler keeps accepting the part."""
    handler = create_input_mode_handler(validate_input_modes=False)

    result = await handler.on_message_send(
        create_undeclared_media_type_request(), create_server_call_context()
    )

    assert result is not None


@pytest.mark.asyncio
async def test_on_message_send_stream_rejects_undeclared_media_type():
    """Streaming shares _setup_active_task, so it is gated by the same flag."""
    handler = create_input_mode_handler(validate_input_modes=True)

    with pytest.raises(ContentTypeNotSupportedError):
        async for _ in handler.on_message_send_stream(
            create_undeclared_media_type_request(),
            create_server_call_context(),
        ):
            pass


REQUIRED_EXTENSION = 'https://example.com/ext/required/v1'


def create_required_extension_handler(*, validate_required_extensions: bool):
    """A handler whose card marks one extension as required."""
    return DefaultRequestHandlerV2(
        agent_executor=HelloAgentExecutor(),
        task_store=InMemoryTaskStore(),
        agent_card=AgentCard(
            name='test_agent',
            version='1.0',
            capabilities=AgentCapabilities(
                streaming=True,
                extensions=[
                    AgentExtension(uri=REQUIRED_EXTENSION, required=True)
                ],
            ),
        ),
        validate_required_extensions=validate_required_extensions,
    )


def create_hello_request():
    return SendMessageRequest(
        message=Message(
            role=Role.ROLE_USER,
            message_id='msg_hello',
            parts=[Part(text='hello')],
        )
    )


@pytest.mark.asyncio
async def test_on_message_send_rejects_missing_required_extension():
    handler = create_required_extension_handler(
        validate_required_extensions=True
    )

    with pytest.raises(ExtensionSupportRequiredError):
        await handler.on_message_send(
            create_hello_request(), create_server_call_context()
        )


@pytest.mark.asyncio
async def test_on_message_send_accepts_requested_required_extension():
    handler = create_required_extension_handler(
        validate_required_extensions=True
    )
    context = ServerCallContext(
        user=UnauthenticatedUser(),
        requested_extensions={REQUIRED_EXTENSION},
    )

    result = await handler.on_message_send(create_hello_request(), context)

    assert result is not None


@pytest.mark.asyncio
async def test_on_message_send_skips_required_extensions_by_default():
    """The check is opt-in, so an unflagged handler keeps accepting it."""
    handler = create_required_extension_handler(
        validate_required_extensions=False
    )

    result = await handler.on_message_send(
        create_hello_request(), create_server_call_context()
    )

    assert result is not None


@pytest.mark.asyncio
async def test_on_message_send_stream_rejects_missing_required_extension():
    handler = create_required_extension_handler(
        validate_required_extensions=True
    )

    with pytest.raises(ExtensionSupportRequiredError):
        async for _ in handler.on_message_send_stream(
            create_hello_request(), create_server_call_context()
        ):
            pass


@pytest.mark.asyncio
@pytest.mark.parametrize('terminal_state', TERMINAL_TASK_STATES)
async def test_on_message_send_task_in_terminal_state(terminal_state):
    """Test on_message_send when task is already in a terminal state."""
    state_name = TaskState.Name(terminal_state)
    task_id = f'terminal_task_{state_name}'
    terminal_task = create_sample_task(
        task_id=task_id, status_state=terminal_state
    )
    mock_task_store = AsyncMock(spec=TaskStore)
    mock_task_store.get.return_value = terminal_task
    request_handler = DefaultRequestHandlerV2(
        agent_executor=MockAgentExecutor(),
        task_store=mock_task_store,
        agent_card=create_default_agent_card(),
    )
    params = SendMessageRequest(
        message=Message(
            role=Role.ROLE_USER,
            message_id='msg_terminal',
            parts=[Part(text='hello')],
            task_id=task_id,
        )
    )
    with (
        patch(
            'a2a.server.request_handlers.default_request_handler.TaskManager.get_task',
            return_value=terminal_task,
        ),
        pytest.raises(UnsupportedOperationError) as exc_info,
    ):
        await request_handler.on_message_send(
            params, create_server_call_context()
        )
    assert (
        f'Task {task_id} is in terminal state: {TaskState.Name(terminal_state)}'
        in exc_info.value.message
    )


@pytest.mark.asyncio
@pytest.mark.parametrize('terminal_state', TERMINAL_TASK_STATES)
async def test_on_message_send_stream_task_in_terminal_state(terminal_state):
    """Test on_message_send_stream when task is already in a terminal state."""
    state_name = TaskState.Name(terminal_state)
    task_id = f'terminal_stream_task_{state_name}'
    terminal_task = create_sample_task(
        task_id=task_id, status_state=terminal_state
    )
    mock_task_store = AsyncMock(spec=TaskStore)
    mock_task_store.get.return_value = terminal_task
    request_handler = DefaultRequestHandlerV2(
        agent_executor=MockAgentExecutor(),
        task_store=mock_task_store,
        agent_card=create_default_agent_card(),
    )
    params = SendMessageRequest(
        message=Message(
            role=Role.ROLE_USER,
            message_id='msg_terminal_stream',
            parts=[Part(text='hello')],
            task_id=task_id,
        )
    )
    with (
        patch(
            'a2a.server.request_handlers.default_request_handler.TaskManager.get_task',
            return_value=terminal_task,
        ),
        pytest.raises(UnsupportedOperationError) as exc_info,
    ):
        async for _ in request_handler.on_message_send_stream(
            params, create_server_call_context()
        ):
            pass
    assert (
        f'Task {task_id} is in terminal state: {TaskState.Name(terminal_state)}'
        in exc_info.value.message
    )


@pytest.mark.asyncio
async def test_on_message_send_rejects_context_id_not_matching_task():
    """A contextId disagreeing with the named task's is rejected.

    Asserted on the executor never running, not merely on the error type.
    TaskManager already rejects this mismatch once the agent emits an event
    (`Context in event doesn't match TaskManager`), so an assertion on
    InvalidParamsError alone passes with or without the handler's guard.
    What the guard changes is that the request is refused before any agent
    work starts.
    """
    task = create_sample_task(task_id='task-1', context_id='real-context')
    mock_task_store = AsyncMock(spec=TaskStore)
    mock_task_store.get.return_value = task
    executor = HelloAgentExecutor()
    executor.execute = AsyncMock(wraps=executor.execute)
    request_handler = DefaultRequestHandlerV2(
        agent_executor=executor,
        task_store=mock_task_store,
        agent_card=create_default_agent_card(),
    )
    params = SendMessageRequest(
        message=Message(
            role=Role.ROLE_USER,
            message_id='msg-mismatch',
            parts=[Part(text='hello')],
            task_id='task-1',
            context_id='wrong-context',
        )
    )

    with pytest.raises(InvalidParamsError) as exc_info:
        await request_handler.on_message_send(
            params, create_server_call_context()
        )

    assert (
        'Context wrong-context does not match context real-context'
        in exc_info.value.message
    )
    executor.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_on_message_send_accepts_context_id_matching_task():
    task = create_sample_task(task_id='task-1', context_id='real-context')
    mock_task_store = AsyncMock(spec=TaskStore)
    mock_task_store.get.return_value = task
    request_handler = DefaultRequestHandlerV2(
        agent_executor=HelloAgentExecutor(),
        task_store=mock_task_store,
        agent_card=create_default_agent_card(),
    )
    params = SendMessageRequest(
        message=Message(
            role=Role.ROLE_USER,
            message_id='msg-match',
            parts=[Part(text='hello')],
            task_id='task-1',
            context_id='real-context',
        )
    )

    assert (
        await request_handler.on_message_send(
            params, create_server_call_context()
        )
        is not None
    )


@pytest.mark.asyncio
async def test_on_message_send_accepts_context_id_without_task_id():
    """A contextId alone starts a new task in that context, so it is not checked."""
    request_handler = DefaultRequestHandlerV2(
        agent_executor=HelloAgentExecutor(),
        task_store=InMemoryTaskStore(),
        agent_card=create_default_agent_card(),
    )
    params = SendMessageRequest(
        message=Message(
            role=Role.ROLE_USER,
            message_id='msg-context-only',
            parts=[Part(text='hello')],
            context_id='client-chosen-context',
        )
    )

    assert (
        await request_handler.on_message_send(
            params, create_server_call_context()
        )
        is not None
    )


@pytest.mark.asyncio
@pytest.mark.parametrize('terminal_state', TERMINAL_TASK_STATES)
async def test_on_subscribe_to_task_in_terminal_state(terminal_state):
    """Subscribing to a terminal task is rejected with UnsupportedOperationError."""
    state_name = TaskState.Name(terminal_state)
    task_id = f'subscribe_terminal_task_{state_name}'
    terminal_task = create_sample_task(
        task_id=task_id, status_state=terminal_state
    )
    mock_task_store = AsyncMock(spec=TaskStore)
    mock_task_store.get.return_value = terminal_task
    request_handler = DefaultRequestHandlerV2(
        agent_executor=MockAgentExecutor(),
        task_store=mock_task_store,
        agent_card=create_default_agent_card(),
    )

    with pytest.raises(UnsupportedOperationError) as exc_info:
        async for _ in request_handler.on_subscribe_to_task(
            SubscribeToTaskRequest(id=task_id), create_server_call_context()
        ):
            pass

    assert (
        f'Task {task_id} is in terminal state: {TaskState.Name(terminal_state)}'
        in exc_info.value.message
    )


@pytest.mark.asyncio
async def test_on_message_send_task_id_provided_but_task_not_found():
    """Test on_message_send when task_id is provided but task doesn't exist."""
    pass


@pytest.mark.asyncio
async def test_on_message_send_stream_task_id_provided_but_task_not_found():
    """Test on_message_send_stream when task_id is provided but task doesn't exist."""
    pass


class HelloWorldAgentExecutor(AgentExecutor):
    """Test Agent Implementation."""

    async def execute(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        if context.message:
            await event_queue.enqueue_event(
                new_task_from_user_message(context.message)
            )
        updater = TaskUpdater(
            event_queue,
            task_id=context.task_id or str(uuid.uuid4()),
            context_id=context.context_id or str(uuid.uuid4()),
        )
        await updater.update_status(TaskState.TASK_STATE_WORKING)
        await updater.complete()

    async def cancel(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        raise NotImplementedError('cancel not supported')


@pytest.mark.asyncio
@pytest.mark.timeout(1)
async def test_on_message_send_error_does_not_hang():
    """Test that if the consumer raises an exception during blocking wait, the producer is cancelled and no deadlock occurs."""
    agent = HelloWorldAgentExecutor()
    task_store = AsyncMock(spec=TaskStore)
    task_store.get.return_value = None
    task_store.save.side_effect = RuntimeError('This is an Error!')

    request_handler = DefaultRequestHandlerV2(
        agent_executor=agent,
        task_store=task_store,
        agent_card=create_default_agent_card(),
    )

    params = SendMessageRequest(
        message=Message(
            role=Role.ROLE_USER,
            message_id='msg_error_blocking',
            parts=[Part(text='Test message')],
        )
    )
    with pytest.raises(RuntimeError, match='This is an Error!'):
        await request_handler.on_message_send(
            params, create_server_call_context()
        )


@pytest.mark.asyncio
async def test_on_get_task_negative_history_length_error():
    """Test on_get_task raises error for negative history length."""
    mock_task_store = AsyncMock(spec=TaskStore)
    request_handler = DefaultRequestHandlerV2(
        agent_executor=AsyncMock(spec=AgentExecutor),
        task_store=mock_task_store,
        agent_card=create_default_agent_card(),
    )
    params = GetTaskRequest(id='task1', history_length=-1)
    context = create_server_call_context()
    with pytest.raises(InvalidParamsError) as exc_info:
        await request_handler.on_get_task(params, context)
    assert 'history length must be non-negative' in exc_info.value.message


@pytest.mark.asyncio
async def test_on_list_tasks_page_size_too_small():
    """Test on_list_tasks raises error for page_size < 1."""
    mock_task_store = AsyncMock(spec=TaskStore)
    request_handler = DefaultRequestHandlerV2(
        agent_executor=AsyncMock(spec=AgentExecutor),
        task_store=mock_task_store,
        agent_card=create_default_agent_card(),
    )
    params = ListTasksRequest(page_size=0)
    context = create_server_call_context()
    with pytest.raises(InvalidParamsError) as exc_info:
        await request_handler.on_list_tasks(params, context)
    assert 'minimum page size is 1' in exc_info.value.message


@pytest.mark.asyncio
async def test_on_list_tasks_page_size_too_large():
    """Test on_list_tasks raises error for page_size > 100."""
    mock_task_store = AsyncMock(spec=TaskStore)
    request_handler = DefaultRequestHandlerV2(
        agent_executor=AsyncMock(spec=AgentExecutor),
        task_store=mock_task_store,
        agent_card=create_default_agent_card(),
    )
    params = ListTasksRequest(page_size=101)
    context = create_server_call_context()
    with pytest.raises(InvalidParamsError) as exc_info:
        await request_handler.on_list_tasks(params, context)
    assert 'maximum page size is 100' in exc_info.value.message


@pytest.mark.asyncio
async def test_on_message_send_negative_history_length_error():
    """Test on_message_send raises error for negative history length in configuration."""
    mock_task_store = AsyncMock(spec=TaskStore)
    mock_agent_executor = AsyncMock(spec=AgentExecutor)
    request_handler = DefaultRequestHandlerV2(
        agent_executor=mock_agent_executor,
        task_store=mock_task_store,
        agent_card=create_default_agent_card(),
    )
    message_config = SendMessageConfiguration(
        history_length=-1, accepted_output_modes=['text/plain']
    )
    params = SendMessageRequest(
        message=Message(
            role=Role.ROLE_USER, message_id='msg1', parts=[Part(text='hello')]
        ),
        configuration=message_config,
    )
    context = create_server_call_context()
    with pytest.raises(InvalidParamsError) as exc_info:
        await request_handler.on_message_send(params, context)
    assert 'history length must be non-negative' in exc_info.value.message


@pytest.mark.asyncio
async def test_on_message_send_limit_history():
    task_store = InMemoryTaskStore()
    push_store = InMemoryPushNotificationConfigStore()

    request_handler = DefaultRequestHandlerV2(
        agent_executor=HelloAgentExecutor(),
        task_store=task_store,
        push_config_store=push_store,
        agent_card=create_default_agent_card(),
    )
    params = SendMessageRequest(
        message=Message(
            role=Role.ROLE_USER,
            message_id='msg_push',
            parts=[Part(text='Hi')],
        ),
        configuration=SendMessageConfiguration(
            accepted_output_modes=['text/plain'],
            history_length=1,
        ),
    )

    context = create_server_call_context()
    result = await request_handler.on_message_send(params, context)

    # verify that history_length is honored
    assert result is not None
    assert isinstance(result, Task)
    assert result.history is not None and len(result.history) == 1
    assert result.status.state == TaskState.TASK_STATE_COMPLETED

    # verify that history is still persisted to the store
    task = await task_store.get(result.id, context)
    assert task is not None
    assert task.history is not None and len(task.history) > 1


@pytest.mark.asyncio
async def test_on_message_send_early_producer_exception_marks_task_failed_and_preserves_originating_message():
    task_store = InMemoryTaskStore()
    request_handler = DefaultRequestHandlerV2(
        agent_executor=HelloAgentExecutor(),
        task_store=task_store,
        agent_card=create_default_agent_card(),
    )
    params = SendMessageRequest(
        message=Message(
            role=Role.ROLE_USER,
            message_id='msg_early_failure_state',
            parts=[Part(text='Hi')],
        )
    )
    context = create_server_call_context()
    original_enqueue_event = EventQueueSource.enqueue_event

    async def fail_before_request_started(self, event):
        if type(event).__name__ == '_RequestStarted':
            raise RuntimeError('early producer failure')
        return await original_enqueue_event(self, event)

    with patch.object(
        EventQueueSource, 'enqueue_event', fail_before_request_started
    ):
        await send_message_with_early_failure(request_handler, params, context)

    stored_task = await task_store.get(params.message.task_id, context)
    assert stored_task is not None
    assert stored_task.status.state == TaskState.TASK_STATE_FAILED
    assert len(stored_task.history) == 1
    assert stored_task.history[0].message_id == 'msg_early_failure_state'
    assert stored_task.history[0].parts[0].text == 'Hi'


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'terminal_state',
    [
        TaskState.TASK_STATE_COMPLETED,
        TaskState.TASK_STATE_CANCELED,
    ],
)
async def test_on_message_send_late_producer_exception_preserves_persisted_terminal_state(
    terminal_state: TaskState,
):
    task_store = InMemoryTaskStore()
    terminal_state_persisted = asyncio.Event()
    agent_executor = LateFailingTerminalAgentExecutor(
        terminal_state, terminal_state_persisted
    )
    request_handler = DefaultRequestHandlerV2(
        agent_executor=agent_executor,
        task_store=task_store,
        agent_card=create_default_agent_card(),
    )
    params = SendMessageRequest(
        message=Message(
            role=Role.ROLE_USER,
            message_id='msg_late_failure_terminal_state',
            parts=[Part(text='Hi')],
        )
    )
    context = create_server_call_context()
    original_save_task = TaskManager._save_task

    async def save_task_and_signal_terminal_state(self, task):
        await original_save_task(self, task)
        if task.status.state == terminal_state:
            terminal_state_persisted.set()

    with patch.object(
        TaskManager, '_save_task', save_task_and_signal_terminal_state
    ):
        await request_handler.on_message_send(params, context)
        await agent_executor.raised.wait()
        await asyncio.sleep(0)

    stored_task = await task_store.get(params.message.task_id, context)
    assert stored_task is not None
    assert stored_task.status.state == terminal_state


@pytest.mark.asyncio
async def test_on_message_send_failure_right_after_task_is_recorded_on_that_task(
    tmp_path,
):
    """The failure lands on the agent's Task, even while that Task is saving.

    The executor raises while the store's save of its Task has looked the
    task up but not yet inserted it: the window a database round trip
    leaves open.
    """
    pytest.importorskip('sqlalchemy')
    pytest.importorskip('aiosqlite')
    from a2a.server.tasks.database_task_store import DatabaseTaskStore
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "tasks.db"}')
    task_store = DatabaseTaskStore(engine)
    agent_executor = FailsAfterTaskAgentExecutor()
    request_handler = DefaultRequestHandlerV2(
        agent_executor=agent_executor,
        task_store=task_store,
        agent_card=create_default_agent_card(),
    )
    params = SendMessageRequest(
        message=Message(
            role=Role.ROLE_USER,
            message_id='msg_failure_right_after_task',
            parts=[Part(text='Hi')],
        )
    )
    context = create_server_call_context()
    original_merge = AsyncSession.merge
    held = False

    async def hold_agent_task_insert(self, instance, **kwargs):
        nonlocal held
        merged = await original_merge(self, instance, **kwargs)
        if not held and 'agent_key' in (
            getattr(instance, 'task_metadata', None) or {}
        ):
            held = True
            agent_executor.may_raise.set()
            # The failure path runs before this insert is flushed.
            await asyncio.sleep(0.2)
        return merged

    try:
        with patch.object(AsyncSession, 'merge', hold_agent_task_insert):
            with pytest.raises(RuntimeError, match='model call failed'):
                await request_handler.on_message_send(params, context)
        assert agent_executor.task_id is not None
        stored_task = await task_store.get(agent_executor.task_id, context)
    finally:
        await engine.dispose()

    assert held
    assert stored_task is not None
    assert stored_task.status.state == TaskState.TASK_STATE_FAILED
    assert stored_task.metadata['agent_key'] == 'kept'


@pytest.mark.asyncio
async def test_on_message_send_failure_after_work_stamps_failure_time():
    """A task failing after it reported progress is stamped when it failed."""
    task_store = InMemoryTaskStore()
    agent_executor = WorksThenFailsAgentExecutor()
    request_handler = DefaultRequestHandlerV2(
        agent_executor=agent_executor,
        task_store=task_store,
        agent_card=create_default_agent_card(),
    )
    params = SendMessageRequest(
        message=Message(
            role=Role.ROLE_USER,
            message_id='msg_failure_after_work',
            parts=[Part(text='Hi')],
        )
    )
    context = create_server_call_context()

    with pytest.raises(RuntimeError, match='model call failed'):
        await request_handler.on_message_send(params, context)

    assert agent_executor.task_id is not None
    stored_task = await task_store.get(agent_executor.task_id, context)
    assert stored_task is not None
    assert stored_task.status.state == TaskState.TASK_STATE_FAILED
    assert agent_executor.raised_at is not None
    failed_at = stored_task.status.timestamp.ToDatetime(tzinfo=timezone.utc)
    assert failed_at >= agent_executor.raised_at


@pytest.mark.asyncio
async def test_on_message_send_failure_after_message_reply_marks_task_failed():
    """A follow-up answered with a Message still fails the task on a raise."""
    task_store = InMemoryTaskStore()
    context = create_server_call_context()
    task = Task(
        id='task_awaiting_input',
        context_id='ctx_awaiting_input',
        status=TaskStatus(state=TaskState.TASK_STATE_INPUT_REQUIRED),
    )
    await task_store.save(task, context)
    request_handler = DefaultRequestHandlerV2(
        agent_executor=RepliesThenFailsAgentExecutor(),
        task_store=task_store,
        agent_card=create_default_agent_card(),
    )
    params = SendMessageRequest(
        message=Message(
            role=Role.ROLE_USER,
            message_id='msg_follow_up',
            parts=[Part(text='large')],
            task_id=task.id,
            context_id=task.context_id,
        )
    )

    with pytest.raises(RuntimeError, match='model call failed'):
        await request_handler.on_message_send(params, context)

    stored_task = await task_store.get(task.id, context)
    assert stored_task is not None
    assert stored_task.status.state == TaskState.TASK_STATE_FAILED


@pytest.mark.asyncio
async def test_on_message_send_failed_task_does_not_hide_producer_exception() -> (
    None
):
    agent_executor = FailedStatusThenRaisesAgentExecutor()
    request_handler = DefaultRequestHandlerV2(
        agent_executor=agent_executor,
        task_store=InMemoryTaskStore(),
        agent_card=create_default_agent_card(),
    )
    params = SendMessageRequest(
        message=Message(
            role=Role.ROLE_USER,
            message_id='msg_failed_then_raised',
            parts=[Part(text='Hi')],
        )
    )

    with pytest.raises(RuntimeError, match='late producer failure') as exc_info:
        await request_handler.on_message_send(
            params, create_server_call_context()
        )
    assert exc_info.value is agent_executor.exception


@pytest.mark.asyncio
async def test_on_message_send_returns_agent_declared_failed_task() -> None:
    request_handler = DefaultRequestHandlerV2(
        agent_executor=FailedStatusAgentExecutor(),
        task_store=InMemoryTaskStore(),
        agent_card=create_default_agent_card(),
    )
    params = SendMessageRequest(
        message=Message(
            role=Role.ROLE_USER,
            message_id='msg_declared_failure',
            parts=[Part(text='Hi')],
        )
    )

    result = await request_handler.on_message_send(
        params, create_server_call_context()
    )

    assert isinstance(result, Task)
    assert result.status.state == TaskState.TASK_STATE_FAILED


@pytest.mark.asyncio
async def test_on_message_send_early_producer_exception_preserves_originating_message():
    task_store = InMemoryTaskStore()
    request_handler = DefaultRequestHandlerV2(
        agent_executor=EarlyFailingAgentExecutor(),
        task_store=task_store,
        agent_card=create_default_agent_card(),
    )
    params = SendMessageRequest(
        message=Message(
            role=Role.ROLE_USER,
            message_id='msg_early_failure_history',
            parts=[Part(text='Hi')],
        )
    )
    context = create_server_call_context()

    await send_message_with_early_failure(request_handler, params, context)

    stored_task = await task_store.get(params.message.task_id, context)
    assert stored_task is not None
    assert stored_task.history is not None
    assert len(stored_task.history) == 1
    assert stored_task.history[0].message_id == 'msg_early_failure_history'
    assert stored_task.history[0].parts[0].text == 'Hi'


@pytest.mark.asyncio
async def test_on_message_send_stream_task_id_mismatch():
    mock_task_store = AsyncMock(spec=TaskStore)
    mock_agent_executor = AsyncMock(spec=AgentExecutor)
    mock_request_context_builder = AsyncMock(spec=RequestContextBuilder)

    context_task_id = 'context_task_id_stream_1'
    result_task_id = 'DIFFERENT_task_id_stream_1'

    mock_request_context = MagicMock()
    mock_request_context.task_id = context_task_id
    mock_request_context_builder.build.return_value = mock_request_context

    request_handler = DefaultRequestHandlerV2(
        agent_executor=mock_agent_executor,
        task_store=mock_task_store,
        request_context_builder=mock_request_context_builder,
        agent_card=create_default_agent_card(),
    )
    params = SendMessageRequest(
        message=Message(
            role=Role.ROLE_USER,
            message_id='msg_id_mismatch_stream',
            parts=[Part(text='hello')],
        )
    )

    mismatched_task = create_sample_task(task_id=result_task_id)

    async def mock_subscribe():
        yield mismatched_task

    async def mock_attach(**kwargs):
        return mock_subscribe()

    mock_active_task = MagicMock()
    mock_active_task.attach.side_effect = mock_attach
    mock_active_task.start = AsyncMock()
    mock_active_task.enqueue_request = AsyncMock()
    mock_active_task.release_if_idle = AsyncMock()

    with (
        patch.object(
            request_handler._active_task_registry,
            'get_or_create',
            return_value=mock_active_task,
        ),
        patch(
            'a2a.server.request_handlers.default_request_handler.TaskManager.get_task',
            return_value=None,
        ),
    ):
        stream = request_handler.on_message_send_stream(
            params, context=MagicMock()
        )
        with pytest.raises(InternalError) as exc_info:
            async for _ in stream:
                pass
        assert 'Task ID mismatch' in exc_info.value.message


@pytest.mark.asyncio
async def test_on_message_send_non_blocking():
    task_store = InMemoryTaskStore()
    push_store = InMemoryPushNotificationConfigStore()

    request_handler = DefaultRequestHandlerV2(
        agent_executor=HelloAgentExecutor(),
        task_store=task_store,
        push_config_store=push_store,
        agent_card=create_default_agent_card(),
    )
    params = SendMessageRequest(
        message=Message(
            role=Role.ROLE_USER,
            message_id='msg_push_non_blocking',
            parts=[Part(text='Hi')],
        ),
        configuration=SendMessageConfiguration(
            return_immediately=True,
        ),
    )

    context = create_server_call_context()
    result = await request_handler.on_message_send(params, context)

    # non-blocking should return the task immediately
    assert result is not None
    assert isinstance(result, Task)
    assert result.status.state == TaskState.TASK_STATE_SUBMITTED


@pytest.mark.asyncio
async def test_on_message_send_with_push_notification():
    task_store = InMemoryTaskStore()
    push_store = AsyncMock(spec=PushNotificationConfigStore)

    request_handler = DefaultRequestHandlerV2(
        agent_executor=HelloAgentExecutor(),
        task_store=task_store,
        push_config_store=push_store,
        agent_card=create_default_agent_card(),
    )
    push_config = TaskPushNotificationConfig(url='http://example.com/webhook')
    params = SendMessageRequest(
        message=Message(
            role=Role.ROLE_USER,
            message_id='msg_push_1',
            parts=[Part(text='Hi')],
        ),
        configuration=SendMessageConfiguration(
            task_push_notification_config=push_config
        ),
    )

    context = create_server_call_context()
    result = await request_handler.on_message_send(params, context)

    assert result is not None
    assert isinstance(result, Task)
    push_store.set_info.assert_awaited_once_with(
        result.id, push_config, context
    )


@pytest.mark.asyncio
async def test_on_message_send_stores_inline_push_config_under_its_task():
    task_store = InMemoryTaskStore()
    push_store = InMemoryPushNotificationConfigStore()

    request_handler = DefaultRequestHandlerV2(
        agent_executor=HelloAgentExecutor(),
        task_store=task_store,
        push_config_store=push_store,
        agent_card=create_default_agent_card(),
    )
    # SendMessageConfiguration carries neither task_id nor id for the config.
    params = SendMessageRequest(
        message=Message(
            role=Role.ROLE_USER,
            message_id='msg_push_inline',
            parts=[Part(text='Hi')],
        ),
        configuration=SendMessageConfiguration(
            task_push_notification_config=TaskPushNotificationConfig(
                url='http://example.com/webhook'
            )
        ),
    )

    context = create_server_call_context()
    result = await request_handler.on_message_send(params, context)

    stored = await push_store.get_info(result.id, context)
    assert [(config.task_id, config.id) for config in stored] == [
        (result.id, result.id)
    ]


@pytest.mark.asyncio
async def test_on_message_send_with_empty_push_notification_config_does_not_call_set_info():
    task_store = InMemoryTaskStore()
    push_store = AsyncMock(spec=PushNotificationConfigStore)

    request_handler = DefaultRequestHandlerV2(
        agent_executor=HelloAgentExecutor(),
        task_store=task_store,
        push_config_store=push_store,
        agent_card=create_default_agent_card(),
    )
    # Use empty SendMessageConfiguration where task_push_notification_config is NOT set explicitly.
    # Proto3 makes accessing it return a truthy default instance.
    params = SendMessageRequest(
        message=Message(
            role=Role.ROLE_USER,
            message_id='msg_push_empty',
            parts=[Part(text='Hi')],
        ),
        configuration=SendMessageConfiguration(),
    )

    context = create_server_call_context()
    result = await request_handler.on_message_send(params, context)

    assert result is not None
    assert isinstance(result, Task)
    push_store.set_info.assert_not_called()


class MultipleMessagesAgentExecutor(AgentExecutor):
    """Misbehaving agent that yields more than one Message."""

    async def execute(self, context: RequestContext, event_queue: EventQueue):
        await event_queue.enqueue_event(
            new_text_message('first', role=Role.ROLE_AGENT)
        )
        await event_queue.enqueue_event(
            new_text_message('second', role=Role.ROLE_AGENT)
        )

    async def cancel(self, context: RequestContext, event_queue: EventQueue):
        pass


class MessageAfterTaskEventAgentExecutor(AgentExecutor):
    """Misbehaving agent that yields a task-mode event then a Message."""

    async def execute(self, context: RequestContext, event_queue: EventQueue):
        task = new_task_from_user_message(context.message)
        await event_queue.enqueue_event(task)
        updater = TaskUpdater(event_queue, task.id, task.context_id)
        await updater.update_status(TaskState.TASK_STATE_WORKING)
        await event_queue.enqueue_event(
            new_text_message('stray message', role=Role.ROLE_AGENT)
        )

    async def cancel(self, context: RequestContext, event_queue: EventQueue):
        pass


class TaskEventAfterMessageAgentExecutor(AgentExecutor):
    """Misbehaving agent that yields a Message and then a task-mode event."""

    async def execute(self, context: RequestContext, event_queue: EventQueue):
        await event_queue.enqueue_event(
            new_text_message('only message', role=Role.ROLE_AGENT)
        )
        await event_queue.enqueue_event(
            TaskStatusUpdateEvent(
                task_id=str(context.task_id or ''),
                context_id=str(context.context_id or ''),
                status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
            )
        )

    async def cancel(self, context: RequestContext, event_queue: EventQueue):
        pass


class EventAfterTerminalStateAgentExecutor(AgentExecutor):
    """Misbehaving agent that yields an event after reaching a terminal state."""

    async def execute(self, context: RequestContext, event_queue: EventQueue):
        task = new_task_from_user_message(context.message)
        await event_queue.enqueue_event(task)
        updater = TaskUpdater(event_queue, task.id, task.context_id)
        await updater.complete()
        await event_queue.enqueue_event(
            new_text_message('after terminal', role=Role.ROLE_AGENT)
        )

    async def cancel(self, context: RequestContext, event_queue: EventQueue):
        pass


@pytest.mark.asyncio
@pytest.mark.timeout(1)
async def test_on_message_send_stream_rejects_multiple_messages():
    """Stream surfaces InvalidAgentResponseError when the agent yields a
    second Message after the first one (see comment in on_message_send_stream)."""
    request_handler = DefaultRequestHandlerV2(
        agent_executor=MultipleMessagesAgentExecutor(),
        task_store=InMemoryTaskStore(),
        agent_card=create_default_agent_card(),
    )
    params = SendMessageRequest(
        message=Message(
            role=Role.ROLE_USER,
            message_id='msg_multi_stream',
            parts=[Part(text='Hi')],
        )
    )
    with pytest.raises(InvalidAgentResponseError, match='Multiple Message'):
        async for _ in request_handler.on_message_send_stream(
            params, create_server_call_context()
        ):
            pass


@pytest.mark.asyncio
@pytest.mark.timeout(1)
async def test_on_message_send_stream_rejects_message_after_task_event():
    """Stream surfaces InvalidAgentResponseError when the agent yields a
    Message after entering task mode (see comment in on_message_send_stream)."""
    request_handler = DefaultRequestHandlerV2(
        agent_executor=MessageAfterTaskEventAgentExecutor(),
        task_store=InMemoryTaskStore(),
        agent_card=create_default_agent_card(),
    )
    params = SendMessageRequest(
        message=Message(
            role=Role.ROLE_USER,
            message_id='msg_after_task_stream',
            parts=[Part(text='Hi')],
        )
    )
    with pytest.raises(
        InvalidAgentResponseError, match='Message object in task mode'
    ):
        async for _ in request_handler.on_message_send_stream(
            params, create_server_call_context()
        ):
            pass


@pytest.mark.asyncio
@pytest.mark.timeout(1)
async def test_on_message_send_stream_rejects_task_event_after_message():
    """Stream surfaces InvalidAgentResponseError when the agent yields a
    task-mode event after a Message (see comment in on_message_send_stream)."""
    request_handler = DefaultRequestHandlerV2(
        agent_executor=TaskEventAfterMessageAgentExecutor(),
        task_store=InMemoryTaskStore(),
        agent_card=create_default_agent_card(),
    )
    params = SendMessageRequest(
        message=Message(
            role=Role.ROLE_USER,
            message_id='msg_then_task_stream',
            parts=[Part(text='Hi')],
        )
    )
    with pytest.raises(InvalidAgentResponseError, match='in message mode'):
        async for _ in request_handler.on_message_send_stream(
            params, create_server_call_context()
        ):
            pass


@pytest.mark.asyncio
@pytest.mark.timeout(1)
async def test_on_message_send_stream_rejects_event_after_terminal_state():
    """Stream surfaces InvalidAgentResponseError when the agent yields an event
    after reaching a terminal state (see comment in on_message_send_stream)."""
    request_handler = DefaultRequestHandlerV2(
        agent_executor=EventAfterTerminalStateAgentExecutor(),
        task_store=InMemoryTaskStore(),
        agent_card=create_default_agent_card(),
    )
    params = SendMessageRequest(
        message=Message(
            role=Role.ROLE_USER,
            message_id='msg_after_terminal_stream',
            parts=[Part(text='Hi')],
        )
    )
    with pytest.raises(
        InvalidAgentResponseError, match='Message object in task mode'
    ):
        async for _ in request_handler.on_message_send_stream(
            params, create_server_call_context()
        ):
            pass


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


@pytest.mark.asyncio
async def test_on_list_task_push_notification_configs_is_owner_scoped():
    """v2 handler: Bob must not see Alice's configs via .../list."""
    mock_task_store = AsyncMock(spec=TaskStore)
    mock_task_store.get.return_value = Task(
        id='shared-task', context_id='ctx_1'
    )

    push_store = InMemoryPushNotificationConfigStore()
    alice_ctx = _ctx('alice')
    bob_ctx = _ctx('bob')

    alice_cfg = TaskPushNotificationConfig(
        task_id='shared-task',
        id='alice-cfg',
        url='http://alice.example.com/cb',
        token='alice-secret',
    )
    bob_cfg = TaskPushNotificationConfig(
        task_id='shared-task',
        id='bob-cfg',
        url='http://bob.example.com/cb',
        token='bob-secret',
    )
    await push_store.set_info('shared-task', alice_cfg, alice_ctx)
    await push_store.set_info('shared-task', bob_cfg, bob_ctx)

    request_handler = DefaultRequestHandlerV2(
        agent_executor=MockAgentExecutor(),
        task_store=mock_task_store,
        push_config_store=push_store,
        agent_card=create_default_agent_card(),
    )

    alice_listing = (
        await request_handler.on_list_task_push_notification_configs(
            ListTaskPushNotificationConfigsRequest(task_id='shared-task'),
            alice_ctx,
        )
    )
    assert {c.id for c in alice_listing.configs} == {'alice-cfg'}
    assert all(c.token != 'bob-secret' for c in alice_listing.configs)

    bob_listing = await request_handler.on_list_task_push_notification_configs(
        ListTaskPushNotificationConfigsRequest(task_id='shared-task'),
        bob_ctx,
    )
    assert {c.id for c in bob_listing.configs} == {'bob-cfg'}
    assert all(c.token != 'alice-secret' for c in bob_listing.configs)


@pytest.mark.asyncio
async def test_on_get_task_push_notification_config_is_owner_scoped():
    """v2 handler: Bob cannot fetch Alice's config by ID via .../get."""
    mock_task_store = AsyncMock(spec=TaskStore)
    mock_task_store.get.return_value = Task(
        id='shared-task', context_id='ctx_1'
    )

    push_store = InMemoryPushNotificationConfigStore()
    alice_ctx = _ctx('alice')
    await push_store.set_info(
        'shared-task',
        TaskPushNotificationConfig(
            task_id='shared-task',
            id='alice-cfg',
            url='http://alice.example.com/cb',
            token='alice-secret',
        ),
        alice_ctx,
    )

    request_handler = DefaultRequestHandlerV2(
        agent_executor=MockAgentExecutor(),
        task_store=mock_task_store,
        push_config_store=push_store,
        agent_card=create_default_agent_card(),
    )

    alice_view = await request_handler.on_get_task_push_notification_config(
        GetTaskPushNotificationConfigRequest(
            task_id='shared-task', id='alice-cfg'
        ),
        alice_ctx,
    )
    assert alice_view.id == 'alice-cfg'
    assert alice_view.token == 'alice-secret'

    with pytest.raises(TaskNotFoundError):
        await request_handler.on_get_task_push_notification_config(
            GetTaskPushNotificationConfigRequest(
                task_id='shared-task', id='alice-cfg'
            ),
            _ctx('bob'),
        )


@pytest.mark.timeout(5)
@pytest.mark.asyncio
async def test_aclose_drains_registry():
    """aclose() drains the active-task registry on shutdown."""
    handler = DefaultRequestHandlerV2(
        agent_executor=MockAgentExecutor(),
        task_store=InMemoryTaskStore(),
        agent_card=create_default_agent_card(),
    )
    await handler._active_task_registry.get_or_create(
        'task-1',
        call_context=ServerCallContext(user=UnauthenticatedUser()),
        create_task_if_missing=True,
    )

    await handler.aclose()

    assert await handler._active_task_registry.get('task-1') is None


@pytest.mark.timeout(5)
@pytest.mark.asyncio
async def test_aclose_is_idempotent_and_handles_empty():
    """aclose() is safe with no active tasks and when called twice."""
    handler = DefaultRequestHandlerV2(
        agent_executor=MockAgentExecutor(),
        task_store=InMemoryTaskStore(),
        agent_card=create_default_agent_card(),
    )

    await handler.aclose()
    await handler.aclose()


# --- Issue #1159: SubscribeToTask / CancelTask must be owner-scoped even when
# the task is LIVE in the ActiveTaskRegistry (the cached-active path that
# previously skipped the owner-aware TaskStore). ------------------------------


class _HangingAgent(AgentExecutor):
    """Stays in ``working`` so the task remains live in the registry.

    ``cancel`` writes a terminal CANCELED state, so a legitimate owner cancel
    resolves the same way regardless of the #1170 fix.
    """

    def __init__(self) -> None:
        self.working = asyncio.Event()
        self.release = asyncio.Event()
        self.cancel_called = asyncio.Event()
        self.cancel_metadata: dict[str, Any] | None = None

    async def execute(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        task = new_task_from_user_message(context.message)
        await event_queue.enqueue_event(task)
        updater = TaskUpdater(event_queue, task.id, task.context_id)
        await updater.update_status(TaskState.TASK_STATE_WORKING)
        self.working.set()
        await self.release.wait()

    async def cancel(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        self.cancel_metadata = context.metadata
        self.cancel_called.set()
        updater = TaskUpdater(event_queue, context.task_id, context.context_id)
        await updater.cancel()


class _ParkThenHangAgent(AgentExecutor):
    """Parks the task in the non-terminal ``input-required`` state and keeps
    the producer alive, so the ActiveTask stays in the registry. ``cancel`` is
    cleanup-only (writes no terminal state)."""

    def __init__(self) -> None:
        self.parked = asyncio.Event()
        self.release = asyncio.Event()

    async def execute(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        task = new_task_from_user_message(context.message)
        await event_queue.enqueue_event(task)
        updater = TaskUpdater(event_queue, task.id, task.context_id)
        await updater.update_status(TaskState.TASK_STATE_INPUT_REQUIRED)
        self.parked.set()
        await self.release.wait()

    async def cancel(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        pass


async def _start_live_task(handler, ctx, text):
    task = await handler.on_message_send(
        SendMessageRequest(
            message=Message(
                message_id=f'msg-{text}',
                role=Role.ROLE_USER,
                parts=[Part(text=text)],
            ),
            configuration=SendMessageConfiguration(return_immediately=True),
        ),
        ctx,
    )
    return task.id


@pytest.mark.timeout(10)
@pytest.mark.asyncio
async def test_on_cancel_task_is_owner_scoped_for_live_task():
    """Issue #1159: a non-owner must not cancel another user's LIVE task."""
    agent = _HangingAgent()
    handler = DefaultRequestHandlerV2(
        agent_executor=agent,
        task_store=InMemoryTaskStore(),
        agent_card=create_default_agent_card(),
    )
    alice = _ctx('alice')
    bob = _ctx('bob')

    task_id = await _start_live_task(handler, alice, 'work')
    await asyncio.wait_for(agent.working.wait(), timeout=5)
    # The task is live in the registry -> exercises the cached-active path.
    assert await handler._active_task_registry.get(task_id) is not None

    # Bob (non-owner) is rejected, masked as not-found, and never reaches the
    # executor's cancel().
    with pytest.raises(TaskNotFoundError):
        await handler.on_cancel_task(CancelTaskRequest(id=task_id), bob)
    assert not agent.cancel_called.is_set()

    # Alice (owner) can still cancel her own task.
    result = await handler.on_cancel_task(CancelTaskRequest(id=task_id), alice)
    assert result.status.state == TaskState.TASK_STATE_CANCELED
    assert agent.cancel_called.is_set()

    agent.release.set()
    await handler.aclose()


@pytest.mark.timeout(10)
@pytest.mark.asyncio
async def test_on_cancel_task_forwards_metadata_to_executor() -> None:
    """Issue #1415: CancelTaskRequest.metadata reaches AgentExecutor.cancel."""
    agent = _HangingAgent()
    handler = DefaultRequestHandlerV2(
        agent_executor=agent,
        task_store=InMemoryTaskStore(),
        agent_card=create_default_agent_card(),
    )
    alice = _ctx('alice')

    task_id = await _start_live_task(handler, alice, 'work')
    await asyncio.wait_for(agent.working.wait(), timeout=5)

    result = await handler.on_cancel_task(
        CancelTaskRequest(
            id=task_id,
            metadata={'reason': 'user_aborted', 'actor': 'alice'},
        ),
        alice,
    )
    assert result is not None
    assert result.status.state == TaskState.TASK_STATE_CANCELED
    assert agent.cancel_metadata == {
        'reason': 'user_aborted',
        'actor': 'alice',
    }

    agent.release.set()
    await handler.aclose()


@pytest.mark.timeout(10)
@pytest.mark.asyncio
async def test_on_subscribe_to_task_is_owner_scoped_for_live_task():
    """Issue #1159: a non-owner must not subscribe to another user's LIVE task."""
    agent = _HangingAgent()
    handler = DefaultRequestHandlerV2(
        agent_executor=agent,
        task_store=InMemoryTaskStore(),
        agent_card=create_default_agent_card(),
    )
    alice = _ctx('alice')
    bob = _ctx('bob')

    task_id = await _start_live_task(handler, alice, 'work')
    await asyncio.wait_for(agent.working.wait(), timeout=5)
    assert await handler._active_task_registry.get(task_id) is not None

    # Bob (non-owner) is rejected on the first iteration of the stream.
    with pytest.raises(TaskNotFoundError):
        async for _ in handler.on_subscribe_to_task(
            SubscribeToTaskRequest(id=task_id), bob
        ):
            break

    # Alice (owner) can subscribe and receives her own task.
    received = None
    async for event in handler.on_subscribe_to_task(
        SubscribeToTaskRequest(id=task_id), alice
    ):
        received = event
        break
    assert received is not None
    assert getattr(received, 'id', None) == task_id

    agent.release.set()
    await handler.aclose()


@pytest.mark.timeout(10)
@pytest.mark.asyncio
async def test_on_cancel_of_parked_task_is_owner_scoped():
    """Issue #1159 x #1170: a non-owner cancel of another user's PARKED
    (input-required) live task must be rejected and must NOT write a terminal
    CANCELED state. This is the exact cross-tenant regression the #1170 fix
    (cancel writes a terminal state) would otherwise expose on the un-guarded
    cached-active path."""
    agent = _ParkThenHangAgent()
    store = InMemoryTaskStore()
    handler = DefaultRequestHandlerV2(
        agent_executor=agent,
        task_store=store,
        agent_card=create_default_agent_card(),
    )
    alice = _ctx('alice')
    bob = _ctx('bob')

    task_id = await _start_live_task(handler, alice, 'park')
    await asyncio.wait_for(agent.parked.wait(), timeout=5)
    assert await handler._active_task_registry.get(task_id) is not None

    # update_status enqueues the input-required transition; wait until it is
    # persisted to the store before the cross-tenant cancel so the assertions
    # below do not race the event pipeline.
    alice_view = None
    for _ in range(500):
        alice_view = await store.get(task_id, alice)
        if (
            alice_view is not None
            and alice_view.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
        ):
            break
        await asyncio.sleep(0.01)
    assert alice_view is not None
    assert alice_view.status.state == TaskState.TASK_STATE_INPUT_REQUIRED

    # Bob (non-owner) is rejected...
    with pytest.raises(TaskNotFoundError):
        await handler.on_cancel_task(CancelTaskRequest(id=task_id), bob)

    # ...and Alice's task is untouched: still input-required, not CANCELED.
    alice_view = await store.get(task_id, alice)
    assert alice_view is not None
    assert alice_view.status.state == TaskState.TASK_STATE_INPUT_REQUIRED

    agent.release.set()
    await handler.aclose()


class _ReleaseThenCompleteAgent(_HangingAgent):
    """Like ``_HangingAgent``, but completes the task once released."""

    def __init__(self) -> None:
        super().__init__()
        self.task_id: str | None = None

    async def execute(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        self.task_id = context.task_id
        await super().execute(context, event_queue)
        updater = TaskUpdater(event_queue, context.task_id, context.context_id)
        await updater.complete()


async def _wait_for_task_state(handler, task_id, ctx, state) -> None:
    async def poll() -> None:
        while True:
            task = await handler.on_get_task(GetTaskRequest(id=task_id), ctx)
            if task.status.state == state:
                return
            await asyncio.sleep(0.01)

    await asyncio.wait_for(poll(), timeout=5)


async def _assert_task_survives(handler, agent, ctx) -> None:
    """The task keeps running after its caller goes away and still finishes."""
    assert agent.task_id is not None
    await asyncio.sleep(0.1)
    assert not agent.cancel_called.is_set()
    assert await handler._active_task_registry.get(agent.task_id) is not None

    agent.release.set()
    await _wait_for_task_state(
        handler, agent.task_id, ctx, TaskState.TASK_STATE_COMPLETED
    )


def _hanging_send_request(text: str) -> SendMessageRequest:
    return SendMessageRequest(
        message=Message(
            message_id=f'msg-{text}',
            role=Role.ROLE_USER,
            parts=[Part(text=text)],
        )
    )


@pytest.mark.timeout(10)
@pytest.mark.asyncio
async def test_on_message_send_wait_for_times_out_while_task_works():
    """A caller timeout on a blocking send raises instead of returning the
    unfinished task."""
    agent = _HangingAgent()
    handler = DefaultRequestHandlerV2(
        agent_executor=agent,
        task_store=InMemoryTaskStore(),
        agent_card=create_default_agent_card(),
    )

    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(
            handler.on_message_send(
                _hanging_send_request('timeout'), create_server_call_context()
            ),
            timeout=0.5,
        )

    agent.release.set()
    await handler.aclose()


@pytest.mark.timeout(10)
@pytest.mark.asyncio
async def test_on_message_send_propagates_caller_cancellation():
    """Cancelling the task that awaits a blocking send cancels it, and only
    it: the agent keeps running."""
    agent = _ReleaseThenCompleteAgent()
    handler = DefaultRequestHandlerV2(
        agent_executor=agent,
        task_store=InMemoryTaskStore(),
        agent_card=create_default_agent_card(),
    )
    ctx = create_server_call_context()

    send = asyncio.create_task(
        handler.on_message_send(_hanging_send_request('cancel'), ctx)
    )
    await asyncio.wait_for(agent.working.wait(), timeout=5)
    send.cancel()

    with pytest.raises(asyncio.CancelledError):
        await send
    assert send.cancelled()

    await _assert_task_survives(handler, agent, ctx)
    await handler.aclose()


@pytest.mark.timeout(10)
@pytest.mark.asyncio
async def test_on_message_send_stream_propagates_consumer_cancellation():
    """Cancelling a stream consumer cancels it instead of ending the stream
    as if the task had finished, and leaves the agent running."""
    agent = _ReleaseThenCompleteAgent()
    handler = DefaultRequestHandlerV2(
        agent_executor=agent,
        task_store=InMemoryTaskStore(),
        agent_card=create_default_agent_card(),
    )
    ctx = create_server_call_context()

    async def consume() -> None:
        async for _ in handler.on_message_send_stream(
            _hanging_send_request('stream'), ctx
        ):
            pass

    reader = asyncio.create_task(consume())
    await asyncio.wait_for(agent.working.wait(), timeout=5)
    reader.cancel()

    with pytest.raises(asyncio.CancelledError):
        await reader
    assert reader.cancelled()

    await _assert_task_survives(handler, agent, ctx)
    await handler.aclose()


@pytest.mark.timeout(10)
@pytest.mark.asyncio
async def test_on_subscribe_to_task_propagates_consumer_cancellation():
    """Cancelling one resubscriber cancels only that consumer. The task and
    the other subscriber keep going until the task completes."""
    agent = _ReleaseThenCompleteAgent()
    handler = DefaultRequestHandlerV2(
        agent_executor=agent,
        task_store=InMemoryTaskStore(),
        agent_card=create_default_agent_card(),
    )
    ctx = create_server_call_context()

    task_id = await _start_live_task(handler, ctx, 'resubscribe')
    await asyncio.wait_for(agent.working.wait(), timeout=5)

    def subscriber() -> tuple[asyncio.Task, list[Event], asyncio.Event]:
        events: list[Event] = []
        attached = asyncio.Event()

        async def consume() -> None:
            async for event in handler.on_subscribe_to_task(
                SubscribeToTaskRequest(id=task_id), ctx
            ):
                events.append(event)
                attached.set()

        return asyncio.create_task(consume()), events, attached

    cancelled, _, cancelled_attached = subscriber()
    other, other_events, other_attached = subscriber()
    await asyncio.wait_for(cancelled_attached.wait(), timeout=5)
    await asyncio.wait_for(other_attached.wait(), timeout=5)

    cancelled.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancelled
    assert cancelled.cancelled()
    assert not other.done()

    await _assert_task_survives(handler, agent, ctx)

    await asyncio.wait_for(other, timeout=5)
    last = other_events[-1]
    assert isinstance(last, TaskStatusUpdateEvent)
    assert last.status.state == TaskState.TASK_STATE_COMPLETED

    await handler.aclose()


class _AsksForInputAgent(AgentExecutor):
    """Always asks for more input; counts execute() and cancel() calls."""

    def __init__(self) -> None:
        self.execute_calls = 0
        self.cancel_calls = 0

    async def execute(self, context: RequestContext, event_queue: EventQueue):
        self.execute_calls += 1
        if context.current_task is None:
            await event_queue.enqueue_event(
                new_task_from_user_message(context.message)
            )
        updater = TaskUpdater(
            event_queue, context.task_id or '', context.context_id or ''
        )
        await updater.requires_input(
            message=updater.new_agent_message([Part(text='need input')])
        )

    async def cancel(self, context: RequestContext, event_queue: EventQueue):
        self.cancel_calls += 1


@pytest.mark.timeout(10)
@pytest.mark.asyncio
async def test_cancel_of_input_required_task_cannot_be_undone():
    """Cancelling a task that waits for input cancels the agent, drops the
    ActiveTask, and a follow-up message cannot revive the task."""
    agent = _AsksForInputAgent()
    handler = DefaultRequestHandlerV2(
        agent_executor=agent,
        task_store=InMemoryTaskStore(),
        agent_card=create_default_agent_card(),
    )
    ctx = _ctx('alice')
    task = await handler.on_message_send(
        SendMessageRequest(
            message=Message(
                role=Role.ROLE_USER, message_id='m1', parts=[Part(text='hi')]
            )
        ),
        ctx,
    )
    assert task.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
    # Wait until the turn has fully ended and the task is parked for input.
    active = await handler._active_task_registry.get(task.id)
    assert active is not None
    for _ in range(100):
        if not active._request_lock.locked():
            break
        await asyncio.sleep(0.01)
    assert not active._request_lock.locked()

    cancelled = await handler.on_cancel_task(CancelTaskRequest(id=task.id), ctx)
    assert cancelled.status.state == TaskState.TASK_STATE_CANCELED
    assert agent.cancel_calls == 1
    for _ in range(100):
        if await handler._active_task_registry.get(task.id) is None:
            break
        await asyncio.sleep(0.01)
    assert await handler._active_task_registry.get(task.id) is None

    follow_up = Message(
        role=Role.ROLE_USER,
        message_id='m2',
        parts=[Part(text='more')],
        task_id=task.id,
        context_id=task.context_id,
    )
    with pytest.raises(UnsupportedOperationError, match='terminal state'):
        await handler.on_message_send(
            SendMessageRequest(message=follow_up), ctx
        )

    stored = await handler.on_get_task(GetTaskRequest(id=task.id), ctx)
    assert stored.status.state == TaskState.TASK_STATE_CANCELED
    assert agent.execute_calls == 1
    await handler.aclose()


_REQUEST_TAG: contextvars.ContextVar[str] = contextvars.ContextVar(
    'request_tag', default='unset'
)


class _InputRequiredThenCompleteAgent(AgentExecutor):
    """Asks for input on the first message of a task and completes on the next."""

    def __init__(self) -> None:
        self.seen_tags: list[str] = []
        self.task: Task | None = None

    async def execute(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        self.seen_tags.append(_REQUEST_TAG.get())
        if context.current_task:
            updater = TaskUpdater(
                event_queue, context.task_id, context.context_id
            )
            await updater.complete()
            return
        self.task = new_task_from_user_message(context.message)
        await event_queue.enqueue_event(self.task)
        updater = TaskUpdater(event_queue, self.task.id, self.task.context_id)
        await updater.update_status(TaskState.TASK_STATE_INPUT_REQUIRED)

    async def cancel(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        pass


@pytest.mark.timeout(10)
@pytest.mark.asyncio
@pytest.mark.parametrize('streaming', [False, True])
async def test_follow_up_message_runs_in_sender_contextvars(streaming):
    """A follow-up message on a live task must see its own request's contextvars."""
    agent = _InputRequiredThenCompleteAgent()
    handler = DefaultRequestHandlerV2(
        agent_executor=agent,
        task_store=InMemoryTaskStore(),
        agent_card=create_default_agent_card(),
    )

    async def send(tag: str, message: Message) -> None:
        _REQUEST_TAG.set(tag)
        params = SendMessageRequest(message=message)
        if streaming:
            async for _ in handler.on_message_send_stream(
                params, create_server_call_context()
            ):
                pass
        else:
            await handler.on_message_send(params, create_server_call_context())

    await asyncio.create_task(
        send(
            'request-1',
            Message(
                message_id='msg-1',
                role=Role.ROLE_USER,
                parts=[Part(text='book a flight')],
            ),
        )
    )
    assert agent.task is not None
    await asyncio.create_task(
        send(
            'request-2',
            Message(
                message_id='msg-2',
                role=Role.ROLE_USER,
                parts=[Part(text='Friday')],
                task_id=agent.task.id,
                context_id=agent.task.context_id,
            ),
        )
    )

    assert agent.seen_tags == ['request-1', 'request-2']
    await handler.aclose()


class _ContextRecordingAgent(AgentExecutor):
    """Records the context id each execution is handed."""

    def __init__(self) -> None:
        self.seen_context_ids: list[str | None] = []

    async def execute(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        self.seen_context_ids.append(context.context_id)
        updater = TaskUpdater(event_queue, context.task_id, context.context_id)
        await updater.complete()

    async def cancel(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        pass


@pytest.mark.asyncio
@pytest.mark.parametrize('streaming', [False, True])
async def test_task_only_message_infers_context_id_from_task(streaming):
    """A2A 3.4.3: a message naming only a taskId inherits the task's context."""
    agent = _ContextRecordingAgent()
    task_store = InMemoryTaskStore()
    call_context = create_server_call_context()
    task = Task(
        id='task-awaiting-input',
        context_id='ctx-from-stored-task',
        status=TaskStatus(state=TaskState.TASK_STATE_INPUT_REQUIRED),
    )
    await task_store.save(task, call_context)
    handler = DefaultRequestHandlerV2(
        agent_executor=agent,
        task_store=task_store,
        agent_card=create_default_agent_card(),
    )
    params = SendMessageRequest(
        message=Message(
            message_id='msg-follow-up',
            role=Role.ROLE_USER,
            parts=[Part(text='aaa')],
            task_id=task.id,
        )
    )

    if streaming:
        events = [
            event
            async for event in handler.on_message_send_stream(
                params, call_context
            )
        ]
    else:
        events = [await handler.on_message_send(params, call_context)]

    assert agent.seen_context_ids == [task.context_id]
    assert events
    assert all(event.context_id == task.context_id for event in events)
    assert params.message.context_id == task.context_id
    stored = await task_store.get(task.id, call_context)
    assert stored is not None
    assert stored.context_id == task.context_id
    await handler.aclose()


def _complete_agent_card() -> AgentCard:
    """Returns an AgentCard with every field the A2A spec marks REQUIRED."""
    return AgentCard(
        name='complete_agent',
        description='An agent card with all required fields.',
        supported_interfaces=[
            AgentInterface(
                url='http://localhost:8000',
                protocol_binding='JSONRPC',
                protocol_version='1.0',
            )
        ],
        version='1.0',
        capabilities=AgentCapabilities(),
        default_input_modes=['text/plain'],
        default_output_modes=['text/plain'],
        skills=[
            AgentSkill(
                id='echo',
                name='Echo',
                description='Echoes the input.',
                tags=['test'],
            )
        ],
    )


def test_init_warns_about_incomplete_agent_cards(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Cards missing REQUIRED fields are accepted, but each one is logged."""
    with caplog.at_level(logging.WARNING, logger='a2a.utils.proto_utils'):
        DefaultRequestHandlerV2(
            agent_executor=MockAgentExecutor(),
            task_store=InMemoryTaskStore(),
            agent_card=create_default_agent_card(),
            extended_agent_card=AgentCard(),
        )
    messages = [record.getMessage() for record in caplog.records]
    assert len(messages) == 2
    assert messages[0].startswith(
        'agent_card passed to DefaultRequestHandlerV2:'
    )
    assert messages[1].startswith(
        'extended_agent_card passed to DefaultRequestHandlerV2:'
    )


def test_init_does_not_warn_for_complete_agent_cards(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING, logger='a2a.utils.proto_utils'):
        DefaultRequestHandlerV2(
            agent_executor=MockAgentExecutor(),
            task_store=InMemoryTaskStore(),
            agent_card=_complete_agent_card(),
            extended_agent_card=_complete_agent_card(),
        )
    assert caplog.records == []


class FlakyPushConfigStore(InMemoryPushNotificationConfigStore):
    """Config store whose dispatch read fails transiently (issue #1313)."""

    async def get_info_for_dispatch(
        self, task_id: str
    ) -> list[TaskPushNotificationConfig]:
        raise RuntimeError('transient DB error while reading push configs')


class RaisingPushSender(PushNotificationSender):
    """A custom (public-interface) sender that always fails (issue #1313)."""

    async def send_notification(self, task_id, event) -> None:
        raise RuntimeError('sender exploded')


@pytest.mark.asyncio
async def test_push_config_store_failure_does_not_fail_task():
    """A push-notification infrastructure failure must not rewrite a
    successfully completed task as FAILED, and message/send must still
    return the task result (#1313)."""
    task_store = InMemoryTaskStore()
    request_handler = DefaultRequestHandlerV2(
        agent_executor=HelloAgentExecutor(),
        task_store=task_store,
        push_config_store=FlakyPushConfigStore(),
        push_sender=BasePushNotificationSender(
            httpx_client=AsyncMock(spec=httpx_lib.AsyncClient),
            config_store=FlakyPushConfigStore(),
        ),
        agent_card=create_default_agent_card(),
    )
    params = SendMessageRequest(
        message=Message(
            role=Role.ROLE_USER,
            message_id='msg_push_store_fail',
            parts=[Part(text='Hi')],
        ),
        configuration=SendMessageConfiguration(
            accepted_output_modes=['text/plain']
        ),
    )

    result = await request_handler.on_message_send(
        params, create_server_call_context()
    )

    assert isinstance(result, Task)
    assert result.status.state == TaskState.TASK_STATE_COMPLETED
    get_task_result = await request_handler.on_get_task(
        GetTaskRequest(id=result.id), create_server_call_context()
    )
    assert get_task_result is not None
    assert isinstance(get_task_result, Task)
    assert get_task_result.status.state == TaskState.TASK_STATE_COMPLETED


@pytest.mark.asyncio
async def test_custom_push_sender_failure_does_not_fail_task():
    """A raising custom PushNotificationSender must not rewrite a
    completed task as FAILED — the consumer-level guard is
    defense-in-depth behind the BasePushNotificationSender boundary
    (#1313)."""
    task_store = InMemoryTaskStore()
    request_handler = DefaultRequestHandlerV2(
        agent_executor=HelloAgentExecutor(),
        task_store=task_store,
        push_sender=RaisingPushSender(),
        agent_card=create_default_agent_card(),
    )
    params = SendMessageRequest(
        message=Message(
            role=Role.ROLE_USER,
            message_id='msg_push_sender_fail',
            parts=[Part(text='Hi')],
        ),
        configuration=SendMessageConfiguration(
            accepted_output_modes=['text/plain']
        ),
    )

    result = await request_handler.on_message_send(
        params, create_server_call_context()
    )

    assert isinstance(result, Task)
    assert result.status.state == TaskState.TASK_STATE_COMPLETED
    get_task_result = await request_handler.on_get_task(
        GetTaskRequest(id=result.id), create_server_call_context()
    )
    assert get_task_result is not None
    assert isinstance(get_task_result, Task)
    assert get_task_result.status.state == TaskState.TASK_STATE_COMPLETED


class _MessageOnlyAgent(AgentExecutor):
    """Answers every request with a single direct Message (no task)."""

    async def execute(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        await event_queue.enqueue_event(new_text_message('hello'))

    async def cancel(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        pass


async def _wait_until_released(
    handler: DefaultRequestHandlerV2, baseline: set[asyncio.Task]
) -> set[asyncio.Task]:
    """Waits for the handler to drop its ActiveTasks; returns tasks still pending."""
    leftover: set[asyncio.Task] = set()
    for _ in range(100):
        leftover = asyncio.all_tasks() - baseline - {asyncio.current_task()}
        if not handler._active_task_registry._active_tasks and not leftover:
            break
        await asyncio.sleep(0.01)
    return leftover


@pytest.mark.asyncio
async def test_on_message_send_message_response_releases_active_task() -> None:
    """A direct Message ends the interaction, so its ActiveTask (producer,
    consumer, dispatchers) must not stay alive waiting for a follow-up."""
    handler = DefaultRequestHandlerV2(
        agent_executor=_MessageOnlyAgent(),
        task_store=InMemoryTaskStore(),
        agent_card=create_default_agent_card(),
    )
    baseline = asyncio.all_tasks()

    for i in range(3):
        result = await handler.on_message_send(
            SendMessageRequest(
                message=Message(
                    role=Role.ROLE_USER,
                    message_id=f'm{i}',
                    parts=[Part(text='hi')],
                )
            ),
            ServerCallContext(),
        )
        assert isinstance(result, Message)

    assert await _wait_until_released(handler, baseline) == set()
    assert handler._active_task_registry._active_tasks == {}


@pytest.mark.asyncio
async def test_on_message_send_stream_message_response_releases_active_task() -> (
    None
):
    """Same for a message-only stream: one Message, then nothing left running."""
    handler = DefaultRequestHandlerV2(
        agent_executor=_MessageOnlyAgent(),
        task_store=InMemoryTaskStore(),
        agent_card=create_default_agent_card(),
    )
    baseline = asyncio.all_tasks()

    events = [
        event
        async for event in handler.on_message_send_stream(
            SendMessageRequest(
                message=Message(
                    role=Role.ROLE_USER,
                    message_id='m1',
                    parts=[Part(text='hi')],
                )
            ),
            ServerCallContext(),
        )
    ]

    assert [type(event) for event in events] == [Message]
    assert await _wait_until_released(handler, baseline) == set()
    assert handler._active_task_registry._active_tasks == {}


class _InterruptingAgent(AgentExecutor):
    """Interrupts a new task with `state`; completes it on the follow-up."""

    def __init__(
        self,
        state: TaskState = TaskState.TASK_STATE_INPUT_REQUIRED,
        complete_on_follow_up: bool = True,
        linger: float = 0,
        release: asyncio.Event | None = None,
    ) -> None:
        self.state = state
        self.complete_on_follow_up = complete_on_follow_up
        self.linger = linger
        self.release = release

    async def execute(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        if context.current_task is None:
            task = new_task_from_user_message(context.message)
            await event_queue.enqueue_event(task)
            task_id, context_id = task.id, task.context_id
        else:
            task_id, context_id = context.task_id, context.context_id
        updater = TaskUpdater(event_queue, task_id, context_id)
        if context.current_task is not None and self.complete_on_follow_up:
            await updater.complete()
            return
        await updater.update_status(self.state)
        # Keeps the request running after the interruption was delivered.
        if self.release is not None:
            await self.release.wait()
        else:
            await asyncio.sleep(self.linger)

    async def cancel(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        pass


def _interrupting_handler(
    agent: AgentExecutor, interrupted_task_timeout: float | None = None
) -> DefaultRequestHandlerV2:
    return DefaultRequestHandlerV2(
        agent_executor=agent,
        task_store=InMemoryTaskStore(),
        agent_card=create_default_agent_card(),
        interrupted_task_timeout=interrupted_task_timeout,
    )


async def _send(
    handler: DefaultRequestHandlerV2, text: str, task: Task | None = None
) -> Task:
    message = Message(
        message_id=str(uuid.uuid4()),
        role=Role.ROLE_USER,
        parts=[Part(text=text)],
        task_id=task.id if task else '',
        context_id=task.context_id if task else '',
    )
    result = await handler.on_message_send(
        SendMessageRequest(message=message), create_server_call_context()
    )
    assert isinstance(result, Task)
    return result


async def _wait_for_stored_task(
    handler: DefaultRequestHandlerV2, timeout: float = 2.0
) -> str:
    """Waits until the handler runs a task that is saved; returns its id."""
    context = create_server_call_context()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for task_id in list(handler._active_task_registry._active_tasks):
            if await handler.task_store.get(task_id, context) is not None:
                return task_id
        await asyncio.sleep(0.01)
    raise AssertionError('No task was saved in time')


async def _wait_for_release(
    handler: DefaultRequestHandlerV2, task_id: str, timeout: float = 2.0
) -> bool:
    """Waits until the task's ActiveTask has left the registry."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if task_id not in handler._active_task_registry._active_tasks:
            return True
        await asyncio.sleep(0.01)
    return False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'state',
    [TaskState.TASK_STATE_INPUT_REQUIRED, TaskState.TASK_STATE_AUTH_REQUIRED],
)
async def test_interrupted_task_released_after_timeout(
    state: TaskState,
) -> None:
    """A parked task's runtime is released (even when deprecated timeout is passed),
    and the stored task is kept."""
    with pytest.warns(DeprecationWarning, match='interrupted_task_timeout'):
        handler = _interrupting_handler(_InterruptingAgent(state), 0.1)
    baseline = asyncio.all_tasks()

    task = await _send(handler, 'book a flight')

    assert task.status.state == state
    assert await _wait_for_release(handler, task.id)
    leftover: set[asyncio.Task] = set()
    for _ in range(100):
        leftover = asyncio.all_tasks() - baseline - {asyncio.current_task()}
        if not leftover:
            break
        await asyncio.sleep(0.01)
    assert leftover == set()
    stored = await handler.on_get_task(
        GetTaskRequest(id=task.id), create_server_call_context()
    )
    assert stored is not None
    assert stored.status.state == state
    await handler.aclose()


@pytest.mark.parametrize('timeout', [0, -1])
def test_interrupted_task_timeout_must_be_positive(timeout: float) -> None:
    """A timeout of 0 or less is rejected."""
    with pytest.raises(
        ValueError, match='interrupted_task_timeout must be greater than 0.'
    ):
        _interrupting_handler(_InterruptingAgent(), timeout)


def test_interrupted_task_timeout_deprecation_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Positive interrupted_task_timeout emits one DeprecationWarning and log;
    None emits no warning."""
    with warnings.catch_warnings():
        warnings.simplefilter('error', DeprecationWarning)
        _interrupting_handler(_InterruptingAgent(), None)

    caplog.clear()
    with (
        caplog.at_level(logging.WARNING),
        pytest.warns(
            DeprecationWarning, match=r'interrupted_task_timeout.*ignored'
        ) as caught,
    ):
        _interrupting_handler(_InterruptingAgent(), 5.0)
    assert sum(issubclass(w.category, DeprecationWarning) for w in caught) == 1
    assert 'interrupted_task_timeout' in caplog.text


@pytest.mark.asyncio
async def test_near_zero_timeout_releases_and_resumes() -> None:
    """A tiny deprecated timeout still releases and a follow-up resumes."""
    with pytest.warns(DeprecationWarning, match='interrupted_task_timeout'):
        handler = _interrupting_handler(_InterruptingAgent(), 1e-9)
    task = await _send(handler, 'book a flight')

    assert task.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
    assert await _wait_for_release(handler, task.id)
    result = await _send(handler, 'Friday', task)

    assert result.status.state == TaskState.TASK_STATE_COMPLETED
    await handler.aclose()


def test_constructor_accepts_all_arguments_positionally() -> None:
    """DefaultRequestHandlerV2.__init__ keeps its 1.x positional argument order
    with new parameters appended at the end."""
    params = list(
        inspect.signature(DefaultRequestHandlerV2.__init__).parameters.values()
    )
    param_names = [p.name for p in params[1:]]
    assert param_names == [
        'agent_executor',
        'task_store',
        'agent_card',
        'queue_manager',
        'push_config_store',
        'push_sender',
        'request_context_builder',
        'extended_agent_card',
        'extended_card_modifier',
        'push_url_validator',
        'validate_input_modes',
        'event_stream',
        'interrupted_task_timeout',
        'plugins',
        'validate_required_extensions',
        'long_poll_timeout',
        'work_queue',
        'allow_artifact_collaboration',
    ]
    assert 'live_input' not in param_names
    assert all(
        p.kind is inspect.Parameter.POSITIONAL_OR_KEYWORD for p in params[1:]
    )
    card = create_default_agent_card()
    handler = DefaultRequestHandlerV2(
        _InterruptingAgent(), InMemoryTaskStore(), card
    )
    assert handler.agent_card is card
    assert handler._active_task_registry._live_input is False


@pytest.mark.parametrize(
    ('executor', 'expected'),
    [
        (_InterruptingAgent(), False),
        (SimpleNamespace(supports_live_input=True), True),
        (SimpleNamespace(supports_live_input=1), False),
        (MagicMock(), False),
        (AsyncMock(), False),
        (SimpleNamespace(), False),
    ],
    ids=[
        'default',
        'true',
        'truthy-int',
        'magic-mock',
        'async-mock',
        'missing-attr',
    ],
)
def test_handler_enables_live_input_from_executor_property_only_for_true(
    executor: Any, expected: bool
) -> None:
    """DefaultRequestHandlerV2 enables live input only when supports_live_input is True."""
    assert _InterruptingAgent().supports_live_input is False
    handler = DefaultRequestHandlerV2(
        agent_executor=executor,
        task_store=InMemoryTaskStore(),
        agent_card=create_default_agent_card(),
    )
    assert handler._active_task_registry._live_input is expected


@pytest.mark.asyncio
async def test_follow_up_after_release_resumes_from_store() -> None:
    """A follow-up to a released task recreates its ActiveTask from the store."""
    handler = _interrupting_handler(_InterruptingAgent())
    task = await _send(handler, 'book a flight')
    assert await _wait_for_release(handler, task.id)

    result = await _send(handler, 'Friday', task)

    assert result.status.state == TaskState.TASK_STATE_COMPLETED
    assert [m.parts[0].text for m in result.history] == [
        'book a flight',
        'Friday',
    ]
    await handler.aclose()


@pytest.mark.asyncio
async def test_subscriber_keeps_interrupted_task_active() -> None:
    """A task is not released while a subscriber is attached."""
    handler = _interrupting_handler(_InterruptingAgent(linger=0.3))
    first = asyncio.create_task(_send(handler, 'book a flight'))
    # A task is registered before it is saved, and subscribing reads it.
    task_id = await _wait_for_stored_task(handler)

    subscription = handler.on_subscribe_to_task(
        SubscribeToTaskRequest(id=task_id), create_server_call_context()
    )
    await anext(subscription)
    task = await first
    assert not await _wait_for_release(handler, task.id, timeout=0.5)

    await subscription.aclose()
    assert await _wait_for_release(handler, task.id)
    await handler.aclose()


@pytest.mark.asyncio
async def test_running_request_keeps_interrupted_task_active() -> None:
    """A task is not released while its executor is still running."""
    release = asyncio.Event()
    handler = _interrupting_handler(_InterruptingAgent(release=release))
    try:
        task = await _send(handler, 'book a flight')

        assert not await _wait_for_release(handler, task.id, timeout=0.2)
        release.set()
        assert await _wait_for_release(handler, task.id)
    finally:
        release.set()
        await handler.aclose()


@pytest.mark.asyncio
async def test_follow_up_replaces_finished_registered_active_task() -> None:
    """A finished ActiveTask still in the registry must not reject a follow-up."""
    handler = _interrupting_handler(_InterruptingAgent(linger=0.3))
    task = await _send(handler, 'book a flight')
    active_task = handler._active_task_registry._active_tasks[task.id]
    # Finish it the way a release does, before its registry cleanup has run.
    active_task._is_finished.set()
    active_task._request_queue.shutdown(immediate=True)

    result = await _send(handler, 'Friday', task)

    assert result.status.state == TaskState.TASK_STATE_COMPLETED
    await handler.aclose()


@pytest.mark.asyncio
async def test_get_or_create_keeps_task_until_the_caller_subscribes() -> None:
    """Resolving a parked task for a request keeps it from being released."""
    release = asyncio.Event()
    handler = _interrupting_handler(_InterruptingAgent(release=release))
    try:
        task = await _send(handler, 'book a flight')
        registry = handler._active_task_registry
        existing = await registry.get(task.id)
        active_task = await registry.get_or_create(
            task.id, call_context=create_server_call_context(), in_use=True
        )
        assert active_task is existing

        release.set()
        assert not await _wait_for_release(handler, task.id, timeout=0.2)
        active_task.stop_using()
        await active_task.release_if_idle()
        assert await _wait_for_release(handler, task.id)
    finally:
        release.set()
        await handler.aclose()


@pytest.mark.asyncio
async def test_failed_cancel_releases_the_parked_task() -> None:
    """A cancel that fails leaves no runtime behind for the parked task."""
    handler = _interrupting_handler(_InterruptingAgent())
    task = await _send(handler, 'book a flight')
    assert await _wait_for_release(handler, task.id)

    with (
        patch.object(
            ActiveTask, 'cancel', AsyncMock(side_effect=RuntimeError('boom'))
        ),
        pytest.raises(RuntimeError, match='boom'),
    ):
        await handler.on_cancel_task(
            CancelTaskRequest(id=task.id), create_server_call_context()
        )

    assert await _wait_for_release(handler, task.id)
    await handler.aclose()


class _GatedAgent(AgentExecutor):
    """Asks for input, after `gate` opens, naming the message it answers."""

    def __init__(self) -> None:
        self.gate = asyncio.Event()
        self.gate.set()
        # Set when a turn waits for `gate`.
        self.waiting = asyncio.Event()

    async def execute(self, context: RequestContext, event_queue: EventQueue):
        if context.current_task is None:
            await event_queue.enqueue_event(
                new_task_from_user_message(context.message)
            )
        updater = TaskUpdater(
            event_queue, context.task_id or '', context.context_id or ''
        )
        await updater.start_work()
        self.waiting.set()
        await self.gate.wait()
        await updater.requires_input(
            message=updater.new_agent_message(
                [Part(text=f'reply:{context.message.message_id}')]
            )
        )

    async def cancel(self, context: RequestContext, event_queue: EventQueue):
        pass


@pytest.mark.asyncio
@pytest.mark.timeout(10)
async def test_queued_follow_up_returns_the_result_of_its_own_turn() -> None:
    """A follow-up waiting behind a running turn must not take that turn's
    result as its own."""
    agent = _GatedAgent()
    handler = _interrupting_handler(agent)
    ctx = create_server_call_context()
    task = await _send(handler, 'm1')
    agent.gate.clear()
    agent.waiting.clear()

    second = asyncio.create_task(
        handler.on_message_send(_follow_up(task, 'm2'), ctx)
    )
    await asyncio.wait_for(agent.waiting.wait(), timeout=5)
    third = asyncio.create_task(
        handler.on_message_send(_follow_up(task, 'm3'), ctx)
    )
    await _wait_for_queued_turns(handler, task.id, 2)
    agent.gate.set()
    r2, r3 = await asyncio.gather(second, third)

    assert isinstance(r2, Task)
    assert isinstance(r3, Task)
    assert r2.status.message.parts[0].text == 'reply:m2'
    assert r3.status.message.parts[0].text == 'reply:m3'
    await handler.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(10)
async def test_return_immediately_follow_up_behind_a_running_turn_returns_at_once() -> (
    None
):
    """A follow-up with returnImmediately queued behind a silent running turn
    returns the task as saved with its message; its turn runs afterwards."""
    agent = _GatedAgent()
    handler = _interrupting_handler(agent)
    ctx = create_server_call_context()
    first = await _send(handler, 'm1')
    agent.gate.clear()
    agent.waiting.clear()
    running = asyncio.create_task(_send(handler, 'm2', first))
    await asyncio.wait_for(agent.waiting.wait(), timeout=5)
    agent.waiting.clear()
    await _wait_for_task_state(
        handler, first.id, ctx, TaskState.TASK_STATE_WORKING
    )
    before = await handler.on_get_task(GetTaskRequest(id=first.id), ctx)
    request = _follow_up(first, 'm3')
    request.configuration.CopyFrom(
        SendMessageConfiguration(return_immediately=True, history_length=1)
    )

    result = await asyncio.wait_for(
        handler.on_message_send(request, ctx), timeout=1
    )

    assert not running.done()
    assert result.id == first.id
    assert result.status.state == TaskState.TASK_STATE_WORKING
    assert result.generation == before.generation + 1
    assert [message.message_id for message in result.history] == ['m3']
    agent.gate.set()
    await asyncio.wait_for(running, 5)
    await asyncio.wait_for(agent.waiting.wait(), timeout=5)
    for _ in range(500):
        stored = await handler.on_get_task(GetTaskRequest(id=first.id), ctx)
        if stored.status.message.parts[:1] and (
            stored.status.message.parts[0].text == 'reply:m3'
        ):
            break
        await asyncio.sleep(0.01)
    assert stored.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
    assert stored.status.message.parts[0].text == 'reply:m3'
    await handler.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(10)
async def test_return_immediately_follow_up_during_failure_shutdown_raises_unsupported() -> (
    None
):
    """A returnImmediately follow-up entering _attach after the producer shut
    down the request queue (before the consumer marks the task finished) gets
    UnsupportedOperationError, not raw QueueShutDown."""
    agent = _GatedAgent()
    handler = _interrupting_handler(agent)
    ctx = create_server_call_context()
    running: asyncio.Task[Task] | None = None
    try:
        first = await _send(handler, 'm1')
        agent.gate.clear()
        agent.waiting.clear()
        running = asyncio.create_task(_send(handler, 'm2', first))
        await asyncio.wait_for(agent.waiting.wait(), timeout=5)
        active = await handler._active_task_registry.get(first.id)
        assert active is not None
        active._request_queue.shutdown(immediate=True)
        assert not active.is_finished
        assert active.has_active_turn

        request = _follow_up(first, 'm3')
        request.configuration.CopyFrom(
            SendMessageConfiguration(return_immediately=True)
        )
        with pytest.raises(
            UnsupportedOperationError, match='already completed'
        ):
            await asyncio.wait_for(
                handler.on_message_send(request, ctx), timeout=5
            )
    finally:
        agent.gate.set()
        if running is not None:
            await asyncio.wait_for(running, timeout=5)
        await handler.aclose()


class _HeldThenCompletingAgent(AgentExecutor):
    """Its first turn works until `gate` opens, then completes the task.

    A later turn records its call and completes the task again.
    """

    def __init__(self) -> None:
        self.gate = asyncio.Event()
        self.working = asyncio.Event()
        self.calls: list[tuple[str, int | None]] = []

    async def execute(self, context: RequestContext, event_queue: EventQueue):
        task = context.current_task
        self.calls.append(
            (
                context.message.message_id,
                None if task is None else task.status.state,
            )
        )
        if task is None:
            task = new_task_from_user_message(context.message)
            await event_queue.enqueue_event(task)
            updater = TaskUpdater(event_queue, task.id, task.context_id)
            await updater.start_work()
            self.working.set()
            await self.gate.wait()
            await updater.complete()
            return
        await TaskUpdater(event_queue, task.id, task.context_id).complete()

    async def cancel(self, context: RequestContext, event_queue: EventQueue):
        pass


async def _start_completing_task(
    handler: DefaultRequestHandlerV2, agent: _HeldThenCompletingAgent
) -> Task:
    task = await handler.on_message_send(
        SendMessageRequest(
            message=Message(
                message_id='m1', role=Role.ROLE_USER, parts=[Part(text='go')]
            ),
            configuration=SendMessageConfiguration(return_immediately=True),
        ),
        create_server_call_context(),
    )
    await asyncio.wait_for(agent.working.wait(), timeout=5)
    return task


def _follow_up(task: Task, message_id: str) -> SendMessageRequest:
    return SendMessageRequest(
        message=Message(
            message_id=message_id,
            role=Role.ROLE_USER,
            parts=[Part(text='more')],
            task_id=task.id,
            context_id=task.context_id,
        )
    )


async def _wait_for_queued_turns(
    handler: DefaultRequestHandlerV2, task_id: str, count: int
) -> None:
    active_task = await handler._active_task_registry.get(task_id)
    assert active_task is not None
    for _ in range(500):
        if active_task._unfinished_turns >= count:
            return
        await asyncio.sleep(0.01)
    raise AssertionError('the follow-up was not queued')


@pytest.mark.asyncio
@pytest.mark.timeout(10)
async def test_send_queued_behind_a_turn_that_completes_the_task() -> None:
    """The queued turn never runs; its caller gets the completed task, and a
    subscriber ends cleanly at the completion."""
    agent = _HeldThenCompletingAgent()
    handler = _interrupting_handler(agent)
    task = await _start_completing_task(handler, agent)
    ctx = create_server_call_context()
    subscription = handler.on_subscribe_to_task(
        SubscribeToTaskRequest(id=task.id), ctx
    )
    assert isinstance(await anext(subscription), Task)

    async def rest() -> list:
        return [event async for event in subscription]

    subscribed = asyncio.create_task(rest())
    queued = asyncio.create_task(
        handler.on_message_send(_follow_up(task, 'm2'), ctx)
    )
    await _wait_for_queued_turns(handler, task.id, 2)
    agent.gate.set()

    result = await asyncio.wait_for(queued, 5)
    events = await asyncio.wait_for(subscribed, 5)

    assert result.status.state == TaskState.TASK_STATE_COMPLETED
    assert 'm2' in [message.message_id for message in result.history]
    assert agent.calls == [('m1', None)]
    assert events[-1].status.state == TaskState.TASK_STATE_COMPLETED
    await handler.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(10)
@pytest.mark.parametrize('protocol_version', [None, '1.1'])
async def test_stream_queued_behind_a_turn_that_completes_the_task(
    protocol_version: str | None,
) -> None:
    """A streaming caller whose turn never ran gets an error, not the
    other turn's events."""
    agent = _HeldThenCompletingAgent()
    handler = _interrupting_handler(agent)
    ctx = (
        ServerCallContext(protocol_version=protocol_version)
        if protocol_version is not None
        else create_server_call_context()
    )
    try:
        task = await _start_completing_task(handler, agent)

        async def stream() -> list:
            return [
                event
                async for event in handler.on_message_send_stream(
                    _follow_up(task, 'm2'), ctx
                )
            ]

        streamed = asyncio.create_task(stream())
        await _wait_for_queued_turns(handler, task.id, 2)
        agent.gate.set()

        with pytest.raises(
            UnsupportedOperationError,
            match='ended before this message was processed',
        ):
            await asyncio.wait_for(streamed, 5)
        assert agent.calls == [('m1', None)]
    finally:
        agent.gate.set()
        await handler.aclose()


class SilentExecutor(AgentExecutor):
    """Returns normally without producing any event (issue #1330)."""

    async def execute(self, context: RequestContext, event_queue: EventQueue):
        return None

    async def cancel(self, context: RequestContext, event_queue: EventQueue):
        pass


class _RecordingPushSender(PushNotificationSender):
    def __init__(self) -> None:
        self.sent: list[tuple[str, int]] = []

    async def send_notification(self, task_id, event) -> None:
        self.sent.append((task_id, event.status.state))


class _FailingAgent(AgentExecutor):
    """Raises before or after creating its task."""

    def __init__(self, create_task_first: bool) -> None:
        self.create_task_first = create_task_first

    async def execute(self, context: RequestContext, event_queue: EventQueue):
        if self.create_task_first:
            assert context.message is not None
            await event_queue.enqueue_event(
                new_task_from_user_message(context.message)
            )
            updater = TaskUpdater(
                event_queue, str(context.task_id), str(context.context_id)
            )
            await updater.start_work()
        raise RuntimeError('agent failed')

    async def cancel(self, context: RequestContext, event_queue: EventQueue):
        pass


@pytest.mark.asyncio
async def test_on_message_send_raises_when_agent_produces_no_events():
    """A silent executor must fail fast instead of hanging forever (#1330)."""
    request_handler = DefaultRequestHandlerV2(
        agent_executor=SilentExecutor(),
        task_store=InMemoryTaskStore(),
        agent_card=create_default_agent_card(),
    )
    params = SendMessageRequest(
        message=Message(
            role=Role.ROLE_USER,
            message_id='msg_silent',
            parts=[Part(text='Hi')],
        ),
        configuration=SendMessageConfiguration(
            accepted_output_modes=['text/plain']
        ),
    )

    with pytest.raises(InvalidAgentResponseError, match='no events'):
        await request_handler.on_message_send(
            params, create_server_call_context()
        )


@pytest.mark.asyncio
async def test_on_message_send_stream_raises_when_agent_produces_no_events():
    """A silent executor must not end the stream without any event."""
    request_handler = DefaultRequestHandlerV2(
        agent_executor=SilentExecutor(),
        task_store=InMemoryTaskStore(),
        agent_card=create_default_agent_card(),
    )
    params = SendMessageRequest(
        message=Message(
            role=Role.ROLE_USER,
            message_id='msg_silent_stream',
            parts=[Part(text='Hi')],
        ),
        configuration=SendMessageConfiguration(
            accepted_output_modes=['text/plain']
        ),
    )

    with pytest.raises(InvalidAgentResponseError, match='no events'):
        async for _ in request_handler.on_message_send_stream(
            params, create_server_call_context()
        ):
            pass


class _InputRequiredAgent(AgentExecutor):
    async def execute(self, context: RequestContext, event_queue: EventQueue):
        assert context.message is not None
        await event_queue.enqueue_event(
            new_task_from_user_message(context.message)
        )
        updater = TaskUpdater(
            event_queue, str(context.task_id), str(context.context_id)
        )
        await updater.requires_input()

    async def cancel(self, context: RequestContext, event_queue: EventQueue):
        pass


def _send_request(message_id: str) -> SendMessageRequest:
    return SendMessageRequest(
        message=Message(
            role=Role.ROLE_USER, message_id=message_id, parts=[Part(text='hi')]
        )
    )


@pytest.mark.asyncio
@pytest.mark.parametrize('create_task_first', [True, False])
async def test_executor_failure_sends_failed_push(create_task_first: bool):
    """The FAILED state written after an executor raises is pushed too."""
    push_sender = _RecordingPushSender()
    task_store = InMemoryTaskStore()
    handler = DefaultRequestHandlerV2(
        agent_executor=_FailingAgent(create_task_first),
        task_store=task_store,
        push_sender=push_sender,
        agent_card=create_default_agent_card(),
    )
    context = create_server_call_context()

    with pytest.raises(RuntimeError, match='agent failed'):
        await handler.on_message_send(_send_request('m1'), context)

    task_id, last_state = push_sender.sent[-1]
    assert last_state == TaskState.TASK_STATE_FAILED
    stored = await task_store.get(task_id, context)
    assert stored is not None
    assert stored.status.state == TaskState.TASK_STATE_FAILED
    await handler.aclose()


@pytest.mark.asyncio
async def test_cancel_of_waiting_task_sends_canceled_push() -> None:
    """Cancelling a task that waits for input closes it out as CANCELED
    without the agent writing anything; that write is pushed too."""
    push_sender = _RecordingPushSender()
    handler = DefaultRequestHandlerV2(
        agent_executor=_InterruptingAgent(),
        task_store=InMemoryTaskStore(),
        push_sender=push_sender,
        agent_card=create_default_agent_card(),
    )
    task = await _send(handler, 'hi')
    assert task.status.state == TaskState.TASK_STATE_INPUT_REQUIRED

    cancelled = await handler.on_cancel_task(
        CancelTaskRequest(id=task.id), create_server_call_context()
    )

    assert cancelled is not None
    assert cancelled.status.state == TaskState.TASK_STATE_CANCELED
    assert push_sender.sent[-1] == (task.id, TaskState.TASK_STATE_CANCELED)
    await handler.aclose()


@pytest.mark.asyncio
async def test_raising_push_sender_does_not_break_sdk_terminal_writes():
    task_store = InMemoryTaskStore()
    context = create_server_call_context()
    failing = DefaultRequestHandlerV2(
        agent_executor=_FailingAgent(create_task_first=True),
        task_store=task_store,
        push_sender=RaisingPushSender(),
        agent_card=create_default_agent_card(),
    )
    with pytest.raises(RuntimeError, match='agent failed'):
        await failing.on_message_send(_send_request('m1'), context)
    await failing.aclose()

    waiting = DefaultRequestHandlerV2(
        agent_executor=_InputRequiredAgent(),
        task_store=task_store,
        push_sender=RaisingPushSender(),
        agent_card=create_default_agent_card(),
    )
    task = await waiting.on_message_send(_send_request('m2'), context)
    cancelled = await waiting.on_cancel_task(
        CancelTaskRequest(id=task.id), context
    )
    assert cancelled.status.state == TaskState.TASK_STATE_CANCELED
    await waiting.aclose()


def _status_event(
    version: int,
    state: TaskState = TaskState.TASK_STATE_WORKING,
    text: str | None = None,
    *,
    task_id: str = 't1',
    context_id: str = '',
) -> VersionedEvent:
    status = (
        TaskStatus(state=state, message=new_text_message(text))
        if text is not None
        else TaskStatus(state=state)
    )
    return VersionedEvent(
        event=TaskStatusUpdateEvent(
            task_id=task_id, context_id=context_id, status=status
        ),
        version=TaskVersion(version),
    )


def _make_admission(
    start: TaskVersion | int | None = None,
    outcome_value: Outcome | None = None,
) -> Admission:
    loop = asyncio.get_running_loop()
    turn_start: asyncio.Future[TaskVersion] = loop.create_future()
    if start is not None:
        turn_start.set_result(
            start if isinstance(start, TaskVersion) else TaskVersion(start)
        )
    outcome: asyncio.Future[Outcome] = loop.create_future()
    if outcome_value is not None:
        outcome.set_result(outcome_value)
    return Admission(outcome=outcome, turn_start=turn_start)


@pytest.mark.asyncio
async def test_forwarded_turn_skips_earlier_events_read_after_its_start() -> (
    None
):
    """The log can deliver an earlier turn's event after the start is known."""

    async def log() -> AsyncGenerator[VersionedEvent, None]:
        yield _status_event(2, text='earlier turn')
        yield _status_event(3, text='this turn')

    admission = _make_admission(2, Outcome(end_version=TaskVersion(3)))
    events = [e async for e in _turn_events(log(), admission)]

    assert [
        e.status.message.parts[0].text
        for e in events
        if isinstance(e, TaskStatusUpdateEvent)
    ] == ['this turn']


@pytest.mark.asyncio
async def test_turn_events_yields_direct_message_after_turn_start() -> None:
    """Forwarded streaming direct Message reply yields the Message and returns."""
    started = asyncio.get_running_loop().create_future()
    started.set_result(TaskVersion.MISSING)
    outcome = asyncio.get_running_loop().create_future()
    reply = new_text_message('direct reply')
    outcome.set_result(Outcome(result=reply))

    async def empty_log():
        await asyncio.Event().wait()
        yield  # pragma: no cover

    admission = Admission(outcome=outcome, turn_start=started)
    events = [e async for e in _turn_events(empty_log(), admission)]
    assert events == [reply]


@pytest.mark.asyncio
async def test_turn_events_missing_end_version_returns_without_hang() -> None:
    """end_version == last == MISSING terminates instead of hanging."""
    started = asyncio.get_running_loop().create_future()
    started.set_result(TaskVersion.MISSING)
    outcome = asyncio.get_running_loop().create_future()
    outcome.set_result(
        Outcome(
            start_version=TaskVersion.MISSING,
            end_version=TaskVersion.MISSING,
        )
    )

    async def empty_log():
        await asyncio.Event().wait()
        yield  # pragma: no cover

    admission = Admission(outcome=outcome, turn_start=started)
    events = await asyncio.wait_for(
        _collect(_turn_events(empty_log(), admission)), timeout=2
    )
    assert events == []


@pytest.mark.asyncio
async def test_turn_events_stops_at_interrupted_state() -> None:
    """A forwarded plain stream stops at INPUT_REQUIRED instead of leaking turn 2."""

    async def log() -> AsyncGenerator[VersionedEvent, None]:
        yield _status_event(2, TaskState.TASK_STATE_WORKING)
        yield _status_event(3, TaskState.TASK_STATE_INPUT_REQUIRED)
        yield _status_event(4, TaskState.TASK_STATE_WORKING)

    events = [e async for e in _turn_events(log(), _make_admission(1))]
    assert [
        e.status.state for e in events if isinstance(e, TaskStatusUpdateEvent)
    ] == [
        TaskState.TASK_STATE_WORKING,
        TaskState.TASK_STATE_INPUT_REQUIRED,
    ]


async def _collect(gen):
    return [item async for item in gen]


@pytest.mark.asyncio
async def test_stream_closed_before_iteration_releases_pending_user() -> None:
    """Closing a local stream admission before its first `__anext__`
    detaches its subscription, releases the idle task, and allows follow-ups."""
    task_store = InMemoryTaskStore()
    handler = DefaultRequestHandlerV2(
        agent_executor=_InterruptingAgent(),
        task_store=task_store,
        agent_card=create_default_agent_card(),
    )
    context = ServerCallContext()
    try:
        task_id, prepared, wire_request, _ = await handler._validate_send(
            _send_request('m-early'), context
        )
        admission = await handler._submit_work(
            WorkItem(
                task_id=task_id,
                request=wire_request,
                call_context=context,
                streaming=True,
            ),
            prepared,
        )
        assert admission.events is not None
        await admission.events.aclose()

        assert await _wait_for_release(handler, task_id)
        stored = await task_store.get(task_id, context)
        assert stored is not None
        assert stored.status.state == TaskState.TASK_STATE_INPUT_REQUIRED

        follow_up = await _send(handler, 'next', stored)
        assert follow_up.status.state == TaskState.TASK_STATE_COMPLETED
        assert [m.parts[0].text for m in follow_up.history] == ['hi', 'next']
    finally:
        await handler.aclose()


@pytest.mark.timeout(5)
@pytest.mark.asyncio
async def test_cancel_with_paused_streaming_sender() -> None:
    """on_cancel_task completes even when the streaming sender stopped reading."""
    agent = _GatedAgent()
    agent.gate.clear()
    handler = _interrupting_handler(agent)
    context = ServerCallContext()
    try:
        stream = handler.on_message_send_stream(
            _send_request('m-slow-stream'), context
        )
        first = await asyncio.wait_for(anext(stream), timeout=2.0)
        assert isinstance(first, Task)
        await asyncio.wait_for(agent.waiting.wait(), timeout=2.0)

        cancelled = await asyncio.wait_for(
            handler.on_cancel_task(CancelTaskRequest(id=first.id), context),
            timeout=2.0,
        )
        assert cancelled is not None
        assert cancelled.status.state == TaskState.TASK_STATE_CANCELED

        remaining = [e async for e in stream]
        assert [
            e.status.state
            for e in remaining
            if isinstance(e, TaskStatusUpdateEvent)
        ] == [TaskState.TASK_STATE_WORKING, TaskState.TASK_STATE_CANCELED]
    finally:
        agent.gate.set()
        await handler.aclose()


class _SeqGen(IDGenerator):
    def __init__(self, prefix: str) -> None:
        self.prefix = prefix
        self.n = 0

    def generate(self, context: IDGeneratorContext) -> str:
        del context
        self.n += 1
        return f'{self.prefix}-{self.n}'


class _GetCountingStore(InMemoryTaskStore):
    """Counts `get()` calls per task id."""

    def __init__(self) -> None:
        super().__init__()
        self.get_calls: list[str] = []

    async def get(
        self, task_id: str, context: ServerCallContext | None = None
    ) -> Task | None:
        self.get_calls.append(task_id)
        return await super().get(task_id, context)


class _MemoryVersionedStore(VersionedTaskStore):
    def __init__(
        self,
        *,
        on_save: Callable[[Task], None] | None = None,
        on_update: Callable[[Task], None] | None = None,
    ) -> None:
        self._tasks: dict[str, tuple[Task, int]] = {}
        self.conflict_when: Callable[[Task], bool] | None = None
        self._on_save = on_save
        self._on_update = on_update

    async def save(
        self,
        task: Task,
        *,
        event: Any,
        prev: Task | None,
        prev_version: TaskVersion,
        context: ServerCallContext,
    ) -> TaskVersion:
        del event, prev, prev_version, context
        if self.conflict_when is not None and self.conflict_when(task):
            raise ConcurrentTaskModificationError(task.id)
        copy = Task()
        copy.CopyFrom(task)
        next_v = self._tasks.get(task.id, (None, 0))[1] + 1
        self._tasks[task.id] = (copy, next_v)
        if self._on_save is not None:
            self._on_save(copy)
        return TaskVersion(next_v)

    async def update(
        self,
        task_id: str,
        change: Callable[[Task], Any],
        *,
        context: ServerCallContext,
    ) -> StoredTask | None:
        del context
        entry = self._tasks.get(task_id)
        if entry is None:
            return None
        copy = Task()
        copy.CopyFrom(entry[0])
        if change(copy) is None:
            return StoredTask(copy, TaskVersion(entry[1]))
        next_v = entry[1] + 1
        self._tasks[task_id] = (copy, next_v)
        if self._on_update is not None:
            self._on_update(copy)
        return StoredTask(copy, TaskVersion(next_v))

    async def get(
        self, task_id: str, context: ServerCallContext
    ) -> StoredTask | None:
        del context
        entry = self._tasks.get(task_id)
        if entry is None:
            return None
        copy = Task()
        copy.CopyFrom(entry[0])
        return StoredTask(copy, TaskVersion(entry[1]))

    async def list(
        self, params: ListTasksRequest, context: ServerCallContext
    ) -> ListTasksResponse:
        del params, context
        return ListTasksResponse()

    async def delete(self, task_id: str, context: ServerCallContext) -> None:
        del context
        self._tasks.pop(task_id, None)


class _LogStream(TaskEventStream):
    def __init__(self) -> None:
        self._log: dict[str, list[VersionedEvent]] = {}
        self._notify: dict[str, asyncio.Condition] = {}

    def _cond(self, task_id: str) -> asyncio.Condition:
        return self._notify.setdefault(task_id, asyncio.Condition())

    async def publish(
        self,
        task_id: str,
        event: VersionedEvent,
        *,
        context: ServerCallContext | None = None,
    ) -> None:
        del context
        cond = self._cond(task_id)
        async with cond:
            self._log.setdefault(task_id, []).append(event)
            cond.notify_all()

    async def subscribe(
        self,
        task_id: str,
        *,
        after: TaskVersion,
        context: ServerCallContext | None = None,
    ) -> AsyncGenerator[VersionedEvent, None]:
        del context
        cond = self._cond(task_id)
        idx = 0
        while True:
            async with cond:
                while idx >= len(self._log.get(task_id, ())):
                    await cond.wait()
                batch = list(self._log[task_id][idx:])
                idx += len(batch)
            for versioned in batch:
                if versioned.version.is_after(after):
                    yield versioned

    async def destroy(self, task_id: str) -> None:
        self._log.pop(task_id, None)


class _TargetQueue(WorkQueue):
    def __init__(self) -> None:
        self.worker: TaskWorker | None = None

    def register(self, worker: TaskWorker) -> None:
        self.worker = worker

    async def submit(self, item: WorkItem) -> Admission:
        assert self.worker is not None
        return await self.worker.handle(item, LOCAL_CLAIM)


class _ForwardingQueue(WorkQueue):
    def __init__(self, target: _TargetQueue) -> None:
        self._target = target

    def register(self, worker: TaskWorker) -> None:
        del worker

    async def submit(self, item: WorkItem) -> Admission:
        assert isinstance(item.request, SendMessageRequest)
        copy = SendMessageRequest()
        copy.ParseFromString(item.request.SerializeToString())
        assert self._target.worker is not None
        return await self._target.worker.handle(
            WorkItem(
                task_id=item.task_id,
                request=copy,
                call_context=item.call_context,
                streaming=item.streaming,
                forwarded=True,
            ),
            LOCAL_CLAIM,
        )


class _RecordingCompleteAgent(AgentExecutor):
    def __init__(self) -> None:
        self.contexts: list[RequestContext] = []

    async def execute(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        self.contexts.append(context)
        assert context.message is not None
        task = new_task_from_user_message(context.message)
        await event_queue.enqueue_event(task)
        await TaskUpdater(event_queue, task.id, task.context_id).complete()

    async def cancel(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        pass


@pytest.mark.timeout(5)
@pytest.mark.asyncio
@pytest.mark.parametrize('streaming', [False, True])
async def test_new_task_calls_request_context_builder_once(
    streaming: bool,
) -> None:
    """New tasks build RequestContext once, preserving generated IDs and referred reads."""
    store = _GetCountingStore()
    await store.save(
        Task(
            id='ref-1',
            context_id='c-ref',
            status=TaskStatus(state=TaskState.TASK_STATE_COMPLETED),
        ),
        ServerCallContext(),
    )
    tgen, cgen = _SeqGen('task'), _SeqGen('ctx')
    agent = _RecordingCompleteAgent()
    builder = SimpleRequestContextBuilder(
        should_populate_referred_tasks=True,
        task_store=store,
        task_id_generator=tgen,
        context_id_generator=cgen,
    )
    handler = DefaultRequestHandlerV2(
        agent_executor=agent,
        task_store=store,
        agent_card=create_default_agent_card(),
        request_context_builder=builder,
    )
    try:
        params = SendMessageRequest(
            message=Message(
                message_id='m-once',
                role=Role.ROLE_USER,
                parts=[Part(text='hi')],
                reference_task_ids=['ref-1'],
            )
        )
        with patch.object(builder, 'build', wraps=builder.build) as spy_build:
            if streaming:
                events = await _collect(
                    handler.on_message_send_stream(params, ServerCallContext())
                )
                assert events
            else:
                result = await handler.on_message_send(
                    params, ServerCallContext()
                )
                assert isinstance(result, Task)
                assert (result.id, result.context_id) == ('task-1', 'ctx-1')

        spy_build.assert_awaited_once()
        assert spy_build.await_args is not None
        assert spy_build.await_args.kwargs['task_id'] is None
        assert spy_build.await_args.kwargs['context_id'] is None
        assert (tgen.n, cgen.n) == (1, 1)
        assert store.get_calls.count('ref-1') == 1
        assert len(agent.contexts) == 1
        ctx = agent.contexts[0]
        assert ctx.message is not None
        assert (ctx.task_id, ctx.context_id) == ('task-1', 'ctx-1')
        assert (ctx.message.task_id, ctx.message.context_id) == (
            'task-1',
            'ctx-1',
        )
        assert [t.id for t in ctx.related_tasks] == ['ref-1']
        assert (params.message.task_id, params.message.context_id) == (
            'task-1',
            'ctx-1',
        )
    finally:
        await handler.aclose()


@pytest.mark.timeout(5)
@pytest.mark.asyncio
@pytest.mark.parametrize('streaming', [False, True])
async def test_forwarded_new_task_preserves_generated_ids(
    streaming: bool,
) -> None:
    """When a new task is forwarded to another replica, the owner keeps both generated IDs."""
    shared_store = _MemoryVersionedStore()
    shared_stream = _LogStream()
    target_queue = _TargetQueue()
    front_queue = _ForwardingQueue(target_queue)
    agent = _RecordingCompleteAgent()
    tgen_owner, cgen_owner = _SeqGen('owner-task'), _SeqGen('owner-ctx')
    tgen_front, cgen_front = _SeqGen('front-task'), _SeqGen('front-ctx')

    owner = DefaultRequestHandlerV2(
        agent_executor=agent,
        task_store=shared_store,
        agent_card=create_default_agent_card(),
        request_context_builder=SimpleRequestContextBuilder(
            task_id_generator=tgen_owner, context_id_generator=cgen_owner
        ),
        event_stream=shared_stream,
        work_queue=target_queue,
    )
    front = DefaultRequestHandlerV2(
        agent_executor=agent,
        task_store=shared_store,
        agent_card=create_default_agent_card(),
        request_context_builder=SimpleRequestContextBuilder(
            task_id_generator=tgen_front, context_id_generator=cgen_front
        ),
        event_stream=shared_stream,
        work_queue=front_queue,
    )
    try:
        params = _send_request('m-fwd-new')
        if streaming:
            events = await _collect(
                front.on_message_send_stream(params, ServerCallContext())
            )
            assert events and isinstance(events[0], Task)
            task = events[0]
        else:
            result = await front.on_message_send(params, ServerCallContext())
            assert isinstance(result, Task)
            task = result

        assert (task.id, task.context_id) == ('front-task-1', 'front-ctx-1')
        assert (tgen_front.n, cgen_front.n, tgen_owner.n, cgen_owner.n) == (
            1,
            1,
            0,
            0,
        )
        assert [
            (
                c.task_id,
                c.context_id,
                c.message.task_id if c.message else '',
                c.message.context_id if c.message else '',
            )
            for c in agent.contexts
        ] == [('front-task-1', 'front-ctx-1', 'front-task-1', 'front-ctx-1')]
        assert (params.message.task_id, params.message.context_id) == (
            'front-task-1',
            'front-ctx-1',
        )
        assert front._prepared_contexts == {}
    finally:
        await front.aclose()
        await owner.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(5)
@pytest.mark.parametrize('mode', ['stream_updater', 'blocking_sdk'])
async def test_cancel_updater_under_contention_ends_canceled_and_notifies_stream(
    mode: str,
) -> None:
    """Cancellation under CAS contention falls back to store.update(), ends CANCELED,
    and notifies streaming and blocking callers."""
    update_done = asyncio.Event()
    working_saved = asyncio.Event()
    never = asyncio.Event()
    working_task_id: str | None = None

    def _on_save(task: Task) -> None:
        nonlocal working_task_id
        if task.status.state == TaskState.TASK_STATE_WORKING:
            working_task_id = task.id
            working_saved.set()

    class _WorkingAgent(AgentExecutor):
        async def execute(
            self, context: RequestContext, event_queue: EventQueue
        ) -> None:
            assert context.message is not None
            task = new_task_from_user_message(context.message)
            await event_queue.enqueue_event(task)
            await TaskUpdater(
                event_queue, task.id, task.context_id
            ).start_work()
            await never.wait()

        async def cancel(
            self, context: RequestContext, event_queue: EventQueue
        ) -> None:
            if mode == 'stream_updater':
                await TaskUpdater(
                    event_queue, context.task_id or '', context.context_id or ''
                ).cancel()
                # Keep cancel() in flight while the consumer handles the conflict.
                await asyncio.wait_for(update_done.wait(), timeout=2.0)

    store = _MemoryVersionedStore(
        on_save=_on_save, on_update=lambda _: update_done.set()
    )
    handler = DefaultRequestHandlerV2(
        agent_executor=_WorkingAgent(),
        task_store=store,
        agent_card=create_default_agent_card(),
    )
    stream_states: list[TaskState] = []
    bg_task: asyncio.Task[object] | None = None
    try:
        if mode == 'stream_updater':
            stream = handler.on_message_send_stream(
                _send_request('m-cancel-updater'), ServerCallContext()
            )
            first = await asyncio.wait_for(anext(stream), timeout=2.0)
            assert isinstance(first, Task)
            stream_states.append(first.status.state)

            async def _drain() -> None:
                async for ev in stream:
                    if isinstance(ev, Task | TaskStatusUpdateEvent):
                        stream_states.append(ev.status.state)

            bg_task = asyncio.create_task(_drain())
        else:
            bg_task = asyncio.create_task(
                handler.on_message_send(
                    _send_request('m-blocking-cancel'), ServerCallContext()
                )
            )

        await asyncio.wait_for(working_saved.wait(), timeout=2.0)
        assert working_task_id is not None
        store.conflict_when = (
            (lambda t: t.status.state == TaskState.TASK_STATE_CANCELED)
            if mode == 'stream_updater'
            else (lambda _: True)
        )

        result = await asyncio.wait_for(
            handler.on_cancel_task(
                CancelTaskRequest(id=working_task_id), ServerCallContext()
            ),
            timeout=2.0,
        )
        bg_result = await asyncio.wait_for(bg_task, timeout=2.0)

        assert result is not None
        assert result.status.state == TaskState.TASK_STATE_CANCELED
        stored = await store.get(working_task_id, ServerCallContext())
        assert stored is not None
        assert stored.task.status.state == TaskState.TASK_STATE_CANCELED
        if mode == 'stream_updater':
            assert stream_states == [
                TaskState.TASK_STATE_SUBMITTED,
                TaskState.TASK_STATE_WORKING,
                TaskState.TASK_STATE_CANCELED,
            ]
        else:
            assert isinstance(bg_result, Task)
            assert bg_result.status.state == TaskState.TASK_STATE_CANCELED
    finally:
        never.set()
        update_done.set()
        if bg_task is not None and not bg_task.done():
            bg_task.cancel()
            with contextlib.suppress(BaseException):
                await bg_task
        await handler.aclose()


class _NoopEventStream(TaskEventStream):
    async def publish(
        self,
        task_id: str,
        event: VersionedEvent,
        *,
        context: ServerCallContext | None = None,
    ) -> None:
        pass

    async def subscribe(
        self,
        task_id: str,
        *,
        after: TaskVersion,
        context: ServerCallContext | None = None,
    ) -> AsyncGenerator[VersionedEvent, None]:
        if False:
            yield VersionedEvent(event=Task(), version=after)

    async def destroy(self, task_id: str) -> None:
        pass


class _CancelRecordingAgent(_InterruptingAgent):
    def __init__(
        self,
        state: TaskState = TaskState.TASK_STATE_INPUT_REQUIRED,
        *,
        reject_cancel: bool = False,
        release: asyncio.Event | None = None,
    ) -> None:
        super().__init__(state=state, release=release)
        self.cancel_calls = 0
        self._reject_cancel = reject_cancel

    async def execute(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        if self.state == TaskState.TASK_STATE_AUTH_REQUIRED:
            assert context.message is not None
            task = new_task_from_user_message(context.message)
            await event_queue.enqueue_event(task)
            await TaskUpdater(
                event_queue, task.id, task.context_id
            ).requires_auth()
            return
        await super().execute(context, event_queue)

    async def cancel(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        self.cancel_calls += 1
        if self._reject_cancel:
            raise UnsupportedOperationError('cannot cancel')


@pytest.mark.asyncio
@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    'interrupted_state',
    [TaskState.TASK_STATE_INPUT_REQUIRED, TaskState.TASK_STATE_AUTH_REQUIRED],
)
@pytest.mark.parametrize('reject_cancel', [False, True])
async def test_cancel_parked_interrupted_task_with_event_stream_invokes_executor_cancel(
    interrupted_state: TaskState,
    reject_cancel: bool,
) -> None:
    """With the default queue and an event_stream, cancelling an idle task
    parked in an interrupted state still runs AgentExecutor.cancel() and
    honors UnsupportedOperationError refusals."""
    agent = _CancelRecordingAgent(
        state=interrupted_state, reject_cancel=reject_cancel
    )
    handler = DefaultRequestHandlerV2(
        agent_executor=agent,
        task_store=InMemoryTaskStore(),
        agent_card=create_default_agent_card(),
        event_stream=_NoopEventStream(),
    )
    try:
        res = await _send(handler, 'hi')
        assert res.status.state == interrupted_state
        assert await _wait_for_release(handler, res.id)

        if reject_cancel:
            with pytest.raises(TaskNotCancelableError):
                await handler.on_cancel_task(
                    CancelTaskRequest(id=res.id), create_server_call_context()
                )
        else:
            cancelled = await handler.on_cancel_task(
                CancelTaskRequest(id=res.id), create_server_call_context()
            )
            assert cancelled is not None
            assert cancelled.status.state == TaskState.TASK_STATE_CANCELED
        assert agent.cancel_calls == 1
    finally:
        await handler.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(10)
async def test_cancel_always_uses_submit_for_user_supplied_in_memory_work_queue() -> (
    None
):
    """A user-supplied InMemoryWorkQueue receives CancelTaskRequest through
    submit() rather than taking the direct store path."""
    from a2a.server.cluster import InMemoryWorkQueue

    store = InMemoryTaskStore()
    agent = _CancelRecordingAgent()
    wq = InMemoryWorkQueue()
    handler = DefaultRequestHandlerV2(
        agent_executor=agent,
        task_store=store,
        agent_card=create_default_agent_card(),
        event_stream=_NoopEventStream(),
        work_queue=wq,
    )
    try:
        working_task = Task(
            id='t-working-explicit-wq',
            context_id='ctx-explicit-wq',
            status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
        )
        await store.save(working_task, ServerCallContext())

        with patch.object(wq, 'submit', wraps=wq.submit) as spy_submit:
            cancelled = await handler.on_cancel_task(
                CancelTaskRequest(id=working_task.id), ServerCallContext()
            )

        assert cancelled is not None
        assert cancelled.status.state == TaskState.TASK_STATE_CANCELED
        spy_submit.assert_awaited_once()
        assert isinstance(
            spy_submit.call_args.args[0].request, CancelTaskRequest
        )
        assert agent.cancel_calls == 1
    finally:
        await handler.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(20)
async def test_remote_cancel_with_idle_local_subscriber_wins_against_busy_writer_and_notifies_stream(
    tmp_path: Path,
) -> None:
    """In two-replica default-queue mode, cancelling on a replica that still
    holds an idle ActiveTask for a passive subscriber while another replica
    actively runs the next turn must cancel remotely (not invoke cancel() on
    the idle replica), deliver CANCELED to the local subscriber, and end
    cleanly without hanging."""
    pytest.importorskip('sqlalchemy')
    pytest.importorskip('aiosqlite')

    from a2a.server.cluster import (
        DatabaseTaskEventStream,
        VersionedDatabaseTaskStore,
    )
    from a2a.server.models import Base
    from sqlalchemy import event as sa_event
    from sqlalchemy.ext.asyncio import create_async_engine

    db_path = tmp_path / 'remote_cancel_idle_sub.db'

    def _make_engine():
        eng = create_async_engine(f'sqlite+aiosqlite:///{db_path}')

        @sa_event.listens_for(eng.sync_engine, 'connect')
        def _pragmas(dbapi_conn, _rec) -> None:
            cur = dbapi_conn.cursor()
            cur.execute('PRAGMA journal_mode=WAL')
            cur.execute('PRAGMA busy_timeout=5000')
            cur.close()

        return eng

    eng_a, eng_b = _make_engine(), _make_engine()
    async with eng_a.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    t1_gate = asyncio.Event()
    b_started = asyncio.Event()
    b_stop = asyncio.Event()
    b_cancel_calls = 0

    class _BusyWriterB(AgentExecutor):
        async def execute(self, context: RequestContext, event_queue) -> None:
            assert context.current_task is not None
            updater = TaskUpdater(
                event_queue,
                context.current_task.id,
                context.current_task.context_id,
            )
            await updater.start_work()
            b_started.set()
            tick = 0
            while not b_stop.is_set():
                await updater.update_status(
                    TaskState.TASK_STATE_WORKING,
                    updater.new_agent_message([Part(text=f'tick-{tick}')]),
                )
                tick += 1
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(b_stop.wait(), timeout=0.005)
            await updater.complete()

        async def cancel(self, context: RequestContext, event_queue) -> None:
            nonlocal b_cancel_calls
            b_cancel_calls += 1

    def _make_handler(eng, agent: AgentExecutor):
        store = VersionedDatabaseTaskStore(engine=eng, create_table=False)
        stream = DatabaseTaskEventStream(
            engine=eng, create_table=False, poll_interval_s=0.02
        )
        handler = DefaultRequestHandlerV2(
            agent_executor=agent,
            task_store=store,
            agent_card=create_default_agent_card(),
            event_stream=stream,
        )
        return store, handler

    agent_a = _CancelRecordingAgent(release=t1_gate)
    store_a, handler_a = _make_handler(eng_a, agent_a)
    _, handler_b = _make_handler(eng_b, _BusyWriterB())

    ctx = ServerCallContext()
    sub_task: asyncio.Task[None] | None = None
    b_turn: asyncio.Task[Message | Task] | None = None
    try:
        s1 = handler_a.on_message_send_stream(
            SendMessageRequest(
                message=Message(
                    message_id='m-turn1',
                    role=Role.ROLE_USER,
                    parts=[Part(text='turn1')],
                )
            ),
            ctx,
        )
        first = await asyncio.wait_for(anext(s1), timeout=5.0)
        assert isinstance(first, Task)

        # Attach a passive subscriber on A before turn 1 releases.
        sub_a = handler_a.on_subscribe_to_task(
            SubscribeToTaskRequest(id=first.id), ctx
        )
        first_sub = await asyncio.wait_for(anext(sub_a), timeout=5.0)
        assert isinstance(first_sub, Task)
        sub_a_states: list[TaskState] = [first_sub.status.state]

        async def _drain_sub_a() -> None:
            async for ev in sub_a:
                if isinstance(ev, Task | TaskStatusUpdateEvent):
                    sub_a_states.append(ev.status.state)

        sub_task = asyncio.create_task(_drain_sub_a())

        # Finish turn 1 on A as INPUT_REQUIRED; ActiveTask remains held by sub_a.
        t1_gate.set()
        async for _ in s1:
            pass
        local_a = await handler_a._active_task_registry.get(first.id)
        assert local_a is not None
        await wait_until(
            lambda: not local_a.has_active_turn, timeout=2.0, interval=0.005
        )

        # Start turn 2 as a busy writer on B and wait until WORKING is persisted.
        b_turn = asyncio.create_task(
            handler_b.on_message_send(_follow_up(first, 'm-turn2'), ctx)
        )
        await asyncio.wait_for(b_started.wait(), timeout=5.0)

        async def _wait_working() -> None:
            while True:
                stored = await store_a.get(first.id, ctx)
                if (
                    stored is not None
                    and stored.task.status.state == TaskState.TASK_STATE_WORKING
                ):
                    return
                await asyncio.sleep(0.01)

        await asyncio.wait_for(_wait_working(), timeout=5.0)

        # Cancel on A must take _cancel_remote, beat BusyWriterB, and notify sub_a.
        cancel_res = await asyncio.wait_for(
            handler_a.on_cancel_task(CancelTaskRequest(id=first.id), ctx),
            timeout=5.0,
        )
        assert cancel_res is not None
        assert cancel_res.status.state == TaskState.TASK_STATE_CANCELED
        assert agent_a.cancel_calls == 0
        assert b_cancel_calls == 0

        await asyncio.wait_for(sub_task, timeout=5.0)
        assert TaskState.TASK_STATE_CANCELED in sub_a_states

        b_stop.set()
        b_res = await asyncio.wait_for(b_turn, timeout=5.0)
        assert isinstance(b_res, Task)
        assert b_res.status.state == TaskState.TASK_STATE_CANCELED
        assert await _wait_for_release(handler_a, first.id)
    finally:
        t1_gate.set()
        b_stop.set()
        for bg in (sub_task, b_turn):
            if bg is not None and not bg.done():
                bg.cancel()
                with contextlib.suppress(BaseException):
                    await bg
        await handler_a.aclose()
        await handler_b.aclose()
        await eng_a.dispose()
        await eng_b.dispose()


def _task_event(version: int, state: TaskState) -> VersionedEvent:
    return VersionedEvent(
        event=Task(id='t1', context_id='c1', status=TaskStatus(state=state)),
        version=TaskVersion(version),
    )


async def _buffered_log(
    events: list[VersionedEvent],
    buffered: asyncio.Event,
) -> AsyncGenerator[VersionedEvent, None]:
    for event in events:
        yield event
    buffered.set()
    await asyncio.Event().wait()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('events', 'outcome_value', 'expected_states'),
    [
        pytest.param(
            [_task_event(1, TaskState.TASK_STATE_FAILED)],
            None,
            [],
            id='failed-task-raises',
        ),
        pytest.param(
            [
                _task_event(1, TaskState.TASK_STATE_SUBMITTED),
                _status_event(2, TaskState.TASK_STATE_WORKING, context_id='c1'),
                _status_event(3, TaskState.TASK_STATE_FAILED, context_id='c1'),
            ],
            None,
            [TaskState.TASK_STATE_SUBMITTED, TaskState.TASK_STATE_WORKING],
            id='failed-status-raises',
        ),
        pytest.param(
            [
                _task_event(1, TaskState.TASK_STATE_SUBMITTED),
                _status_event(2, TaskState.TASK_STATE_FAILED, context_id='c1'),
            ],
            Outcome(
                start_version=TaskVersion.MISSING,
                end_version=TaskVersion(2),
            ),
            [TaskState.TASK_STATE_SUBMITTED, TaskState.TASK_STATE_FAILED],
            id='clean-failed-yields',
        ),
    ],
)
async def test_turn_events_raises_exception_when_failed_arrives_before_outcome(
    events: list[VersionedEvent],
    outcome_value: Outcome | None,
    expected_states: list[TaskState],
) -> None:
    """FAILED waits for outcome: raises agent exception or yields cleanly."""
    loop = asyncio.get_running_loop()
    turn_start: asyncio.Future[TaskVersion] = loop.create_future()
    outcome: asyncio.Future[Outcome] = loop.create_future()
    turn_start.set_result(TaskVersion.MISSING)
    failed_yielded = asyncio.Event()

    async def log() -> AsyncGenerator[VersionedEvent, None]:
        for i, event in enumerate(events):
            if i == len(events) - 1:
                loop.call_soon(failed_yielded.set)
            yield event
        await asyncio.Event().wait()

    async def finish_outcome() -> None:
        await failed_yielded.wait()
        await asyncio.sleep(0)
        if not outcome.done():
            if outcome_value is None:
                outcome.set_exception(RuntimeError('agent boom'))
            else:
                outcome.set_result(outcome_value)

    finish_task = asyncio.create_task(finish_outcome())
    admission = Admission(outcome=outcome, turn_start=turn_start)
    seen: list[TaskState] = []
    expectation = (
        pytest.raises(RuntimeError, match='agent boom')
        if outcome_value is None
        else contextlib.nullcontext()
    )
    try:
        with expectation:
            async for event in _turn_events(log(), admission):
                if isinstance(event, Task | TaskStatusUpdateEvent):
                    seen.append(event.status.state)
    finally:
        await finish_task

    assert seen == expected_states


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('events', 'end_version', 'context', 'expected'),
    [
        pytest.param(
            [
                _status_event(2, text='turn 1', context_id='c1'),
                VersionedEvent(
                    event=TaskMessageUpdateEvent(
                        task_id='t1',
                        context_id='c1',
                        message=new_text_message('follow-up'),
                    ),
                    version=TaskVersion(3),
                ),
                _status_event(4, text='turn 2 leaked', context_id='c1'),
            ],
            3,
            None,
            [(TaskStatusUpdateEvent, 'turn 1')],
            id='message-update-at-end',
        ),
        pytest.param(
            [
                _status_event(2, text='turn 1', context_id='c1'),
                VersionedEvent(
                    event=TaskMessageUpdateEvent(
                        task_id='t1',
                        context_id='c1',
                        message=new_text_message('follow-up'),
                    ),
                    version=TaskVersion(3),
                ),
                _status_event(4, text='turn 2', context_id='c1'),
                _status_event(
                    5, TaskState.TASK_STATE_COMPLETED, context_id='c1'
                ),
            ],
            3,
            ServerCallContext(protocol_version='1.1'),
            [
                (TaskStatusUpdateEvent, 'turn 1'),
                (TaskMessageUpdateEvent, 'follow-up'),
                (TaskStatusUpdateEvent, 'turn 2'),
                (TaskStatusUpdateEvent, TaskState.TASK_STATE_COMPLETED),
            ],
            id='1.1-message-update-at-end-continues-to-completed',
        ),
        pytest.param(
            [
                _status_event(2, text='turn 1', context_id='c1'),
                _status_event(4, text='turn 2 leaked', context_id='c1'),
            ],
            3,
            None,
            [(TaskStatusUpdateEvent, 'turn 1')],
            id='past-known-end-version',
        ),
        pytest.param(
            [_status_event(2, text='turn 2 leaked', context_id='c1')],
            1,
            None,
            [],
            id='zero-event-turn',
        ),
    ],
)
async def test_turn_events_stops_at_message_update_at_end_version(
    events: list[VersionedEvent],
    end_version: int,
    context: ServerCallContext | None,
    expected: list[tuple[type, object]],
) -> None:
    """Turn events stop at end_version unless 1.1 continues past it to terminal."""
    loop = asyncio.get_running_loop()
    turn_start: asyncio.Future[TaskVersion] = loop.create_future()
    outcome: asyncio.Future[Outcome] = loop.create_future()
    all_buffered = asyncio.Event()

    async def release_bounds() -> None:
        await all_buffered.wait()
        outcome.set_result(
            Outcome(
                start_version=TaskVersion(1),
                end_version=TaskVersion(end_version),
            )
        )
        turn_start.set_result(TaskVersion(1))

    release_task = asyncio.create_task(release_bounds())
    admission = Admission(outcome=outcome, turn_start=turn_start)
    try:
        received = await asyncio.wait_for(
            _collect(
                _turn_events(
                    _buffered_log(events, all_buffered),
                    admission,
                    context=context,
                )
            ),
            timeout=2.0,
        )
    finally:
        await release_task

    def _describe(event: object) -> tuple[type, object]:
        if isinstance(event, TaskMessageUpdateEvent):
            return (TaskMessageUpdateEvent, event.message.parts[0].text)
        if isinstance(event, TaskStatusUpdateEvent):
            if event.status.HasField('message'):
                return (
                    TaskStatusUpdateEvent,
                    event.status.message.parts[0].text,
                )
            return (TaskStatusUpdateEvent, event.status.state)
        return (type(event), None)

    assert [_describe(e) for e in received] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'outcome_value',
    [
        pytest.param(
            Outcome(start_version=TaskVersion(1), end_version=TaskVersion(2)),
            id='after-outcome',
        ),
        pytest.param(
            Outcome(start_version=TaskVersion(1), end_version=None),
            id='without-end-version',
        ),
        pytest.param(None, id='before-outcome'),
    ],
)
async def test_turn_events_early_stream_end_after_outcome_raises_internal_error(
    outcome_value: Outcome | None,
) -> None:
    """An early subscription end raises InternalError regardless of outcome state."""

    async def empty_log() -> AsyncGenerator[VersionedEvent, None]:
        if False:
            yield  # pragma: no cover

    admission = _make_admission(1, outcome_value)
    with pytest.raises(
        InternalError, match='The task event stream ended early'
    ):
        async for _ in _turn_events(empty_log(), admission):
            pass


class _RecordingInputAgent(AgentExecutor):
    """Records each message it runs and parks the task in INPUT_REQUIRED."""

    def __init__(self) -> None:
        self.executed: list[str] = []

    async def execute(self, context: RequestContext, event_queue: EventQueue):
        assert context.message is not None
        self.executed.append(context.message.parts[0].text)
        task = context.current_task
        if task is None:
            task = new_task_from_user_message(context.message)
            await event_queue.enqueue_event(task)
        updater = TaskUpdater(event_queue, task.id, task.context_id)
        await updater.start_work()
        await updater.requires_input()

    async def cancel(self, context: RequestContext, event_queue: EventQueue):
        pass


def _text_request(text: str, task: Task | None = None) -> SendMessageRequest:
    return SendMessageRequest(
        message=Message(
            role=Role.ROLE_USER,
            message_id=str(uuid.uuid4()),
            parts=[Part(text=text)],
            task_id=task.id if task else '',
            context_id=task.context_id if task else '',
        )
    )


@pytest.mark.asyncio
@pytest.mark.parametrize('first_streaming', [True, False])
async def test_work_queue_items_run_in_submit_order(
    first_streaming: bool,
) -> None:
    """A follow-up admitted later never runs before one admitted earlier."""
    agent = _RecordingInputAgent()
    handler = DefaultRequestHandlerV2(
        agent_executor=agent,
        task_store=InMemoryTaskStore(),
        agent_card=create_default_agent_card(),
    )
    context = create_server_call_context()
    try:
        task = await handler.on_message_send(_text_request('init'), context)
        assert isinstance(task, Task)
        first = await handler._work_queue.submit(
            WorkItem(
                task_id=task.id,
                request=_text_request('first', task),
                call_context=context,
                streaming=first_streaming,
            )
        )
        active_task = await handler._active_task_registry.get(task.id)
        assert active_task is not None
        assert active_task.has_active_turn
        second = await handler._work_queue.submit(
            WorkItem(
                task_id=task.id,
                request=_text_request('second', task),
                call_context=context,
            )
        )
        await second.outcome
        if first.events is not None:
            await _collect(first.events)
        else:
            await first.outcome
    finally:
        await handler.aclose()

    assert agent.executed == ['init', 'first', 'second']


@pytest.mark.asyncio
async def test_send_admitted_after_cancel_does_not_run() -> None:
    """A cancel admitted first wins over a follow-up admitted after it."""
    agent = _RecordingInputAgent()
    task_store = InMemoryTaskStore()
    handler = DefaultRequestHandlerV2(
        agent_executor=agent,
        task_store=task_store,
        agent_card=create_default_agent_card(),
    )
    context = create_server_call_context()
    try:
        task = await handler.on_message_send(_text_request('init'), context)
        assert isinstance(task, Task)
        cancel = await handler._work_queue.submit(
            WorkItem(
                task_id=task.id,
                request=CancelTaskRequest(id=task.id),
                call_context=context,
            )
        )
        try:
            send = await handler._work_queue.submit(
                WorkItem(
                    task_id=task.id,
                    request=_text_request('after cancel', task),
                    call_context=context,
                )
            )
            assert send.outcome is not None
            outcome = await send.outcome
        except UnsupportedOperationError:
            pass
        else:
            assert isinstance(outcome.result, Task)
            assert outcome.result.status.state == TaskState.TASK_STATE_CANCELED
        assert cancel.outcome is not None
        canceled = (await cancel.outcome).result
        stored = await task_store.get(task.id, context)
    finally:
        await handler.aclose()

    assert agent.executed == ['init']
    assert isinstance(canceled, Task)
    assert canceled.status.state == TaskState.TASK_STATE_CANCELED
    assert stored is not None
    assert stored.status.state == TaskState.TASK_STATE_CANCELED


@pytest.mark.asyncio
async def test_unsafe_push_url_on_missing_task_raises_task_not_found() -> None:
    """A missing task is reported before the push-URL policy is applied."""

    async def reject_all(url: str) -> bool:
        del url
        return False

    handler = DefaultRequestHandlerV2(
        agent_executor=_InterruptingAgent(),
        task_store=InMemoryTaskStore(),
        agent_card=create_default_agent_card(),
        push_config_store=InMemoryPushNotificationConfigStore(),
        push_url_validator=reject_all,
    )
    context = create_server_call_context()
    request = _text_request('hi')
    request.message.task_id = 'missing-task'
    request.configuration.task_push_notification_config.url = (
        'http://169.254.169.254/'
    )
    try:
        with pytest.raises(TaskNotFoundError):
            await handler.on_message_send(request, context)
        # The policy still applies to a new task.
        request.message.task_id = ''
        with pytest.raises(InvalidParamsError):
            await handler.on_message_send(request, context)
    finally:
        await handler.aclose()


@pytest.mark.asyncio
async def test_forwarded_events_clear_untracked_timeline_fields() -> None:
    """Events read from the log for a forwarded turn lose untracked fields."""

    class _PreTimelineStore(InMemoryTaskStore):
        @property
        def tracks_timeline(self) -> bool:
            return False

    async def _fake_events(*_: Any, **__: Any) -> AsyncGenerator[Any, None]:
        yield Task(
            id='fwd',
            generation=2,
            created_at={'seconds': 1_000},
            timeline=[{'generation': 1}],
            artifacts=[
                Artifact(
                    artifact_id='a',
                    start_generation=1,
                    end_generation=2,
                    role=Role.ROLE_AGENT,
                )
            ],
        )
        yield TaskArtifactUpdateEvent(
            task_id='fwd',
            generation=3,
            artifact=Artifact(
                artifact_id='a',
                start_generation=1,
                end_generation=3,
                updated_at={'seconds': 2_000},
                role=Role.ROLE_AGENT,
            ),
        )

    handler = DefaultRequestHandlerV2(
        agent_executor=MagicMock(),
        task_store=_PreTimelineStore(),
        agent_card=create_default_agent_card(),
        event_stream=_NoopEventStream(),
    )
    with patch(
        'a2a.server.request_handlers.default_request_handler_v2._turn_events',
        _fake_events,
    ):
        events = await _collect(
            handler._forwarded_events(
                'fwd', TaskVersion.MISSING, MagicMock(), ServerCallContext()
            )
        )
    await handler.aclose()

    assert events == [
        Task(id='fwd', generation=2, artifacts=[Artifact(artifact_id='a')]),
        TaskArtifactUpdateEvent(
            task_id='fwd', generation=3, artifact=Artifact(artifact_id='a')
        ),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('version', 'sees_update'), [('1.0', False), ('1.1', True)]
)
async def test_subscriber_gets_message_update_only_on_1_1(
    version: str, sees_update: bool
) -> None:
    """A follow-up message reaches a local subscriber only on A2A 1.1+."""
    release = asyncio.Event()
    handler = _interrupting_handler(_InterruptingAgent(release=release))
    try:
        task = await _send(handler, 'book a flight')
        subscription = handler.on_subscribe_to_task(
            SubscribeToTaskRequest(id=task.id),
            ServerCallContext(
                user=UnauthenticatedUser(), protocol_version=version
            ),
        )
        assert isinstance(await anext(subscription), Task)
        release.set()

        async def collect() -> list:
            events = []
            async for event in subscription:
                events.append(event)
                if (
                    isinstance(event, TaskStatusUpdateEvent)
                    and event.status.state == TaskState.TASK_STATE_COMPLETED
                ):
                    break
            return events

        collector = asyncio.create_task(collect())
        await _send(handler, 'Friday', task)
        events = await asyncio.wait_for(collector, timeout=5)
        await subscription.aclose()

        updates = [e for e in events if isinstance(e, TaskMessageUpdateEvent)]
        assert len(updates) == int(sees_update)
        if sees_update:
            assert updates[0].message.parts[0].text == 'Friday'
            assert updates[0].generation > task.generation
            assert updates[0].HasField('timestamp')
    finally:
        release.set()
        await handler.aclose()


class _HoldingTurnsAgent(AgentExecutor):
    """Asks for input on a new task; later turns wait for their release."""

    def __init__(self, *, complete_on: set[str] | None = None) -> None:
        self.started: dict[str, asyncio.Event] = {}
        self.release: dict[str, asyncio.Event] = {}
        self.executions: list[str] = []
        self._complete_on: set[str] = complete_on or set()

    def events_for(self, text: str) -> tuple[asyncio.Event, asyncio.Event]:
        return (
            self.started.setdefault(text, asyncio.Event()),
            self.release.setdefault(text, asyncio.Event()),
        )

    async def execute(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        text = context.get_user_input()
        self.executions.append(text)
        task = context.current_task
        if task is None:
            assert context.message is not None
            task = new_task_from_user_message(context.message)
            await event_queue.enqueue_event(task)
            await TaskUpdater(
                event_queue, task.id, task.context_id
            ).requires_input()
            return
        updater = TaskUpdater(event_queue, task.id, task.context_id)
        await updater.start_work()
        started, release = self.events_for(text)
        started.set()
        await release.wait()
        if text in self._complete_on:
            await updater.complete(message=new_text_message(f'done:{text}'))
        else:
            await updater.requires_input()

    async def cancel(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        pass


class _RebuildingContextBuilder(SimpleRequestContextBuilder):
    """Puts a new `ServerCallContext` into the `RequestContext`."""

    def __init__(
        self, rebuild: Callable[[ServerCallContext], ServerCallContext]
    ) -> None:
        super().__init__()
        self._rebuild = rebuild

    async def build(
        self,
        context: ServerCallContext,
        params: SendMessageRequest | None = None,
        task_id: str | None = None,
        context_id: str | None = None,
        task: Task | None = None,
    ) -> RequestContext:
        return await super().build(
            context=self._rebuild(context),
            params=params,
            task_id=task_id,
            context_id=context_id,
            task=task,
        )


def _four_fields(context: ServerCallContext) -> ServerCallContext:
    return ServerCallContext(
        user=context.user,
        state=context.state,
        tenant=context.tenant,
        requested_extensions=context.requested_extensions,
    )


def _from_model_dump(context: ServerCallContext) -> ServerCallContext:
    return ServerCallContext(**context.model_dump())


# A context built by hand keeps the default version: it was not declared.
_CONTEXTS = [
    pytest.param(ServerCallContext, False, id='undeclared'),
    pytest.param(
        lambda: ServerCallContext(protocol_version='1.0'), False, id='1.0'
    ),
    pytest.param(
        lambda: ServerCallContext(protocol_version='1.1'), True, id='1.1'
    ),
]


def _state_of(event: object) -> TaskState.ValueType | None:
    if isinstance(event, Task | TaskStatusUpdateEvent):
        return event.status.state
    return None


class _StreamReader:
    """Reads a stream in the background so a test can wait on its events."""

    def __init__(self, stream: AsyncIterator) -> None:
        self.events: list = []
        self._changed = asyncio.Event()
        self.task = asyncio.create_task(self._read(stream))

    async def _read(self, stream: AsyncIterator) -> None:
        try:
            async for event in stream:
                self.events.append(event)
                self._changed.set()
        finally:
            self._changed.set()

    async def until_state(self, state: TaskState.ValueType) -> None:
        seen = 0
        while True:
            if any(_state_of(e) == state for e in self.events[seen:]):
                return
            seen = len(self.events)
            if self.task.done():
                self.task.result()
                raise AssertionError(f'ended before {state}: {self.events}')
            self._changed.clear()
            await asyncio.wait_for(self._changed.wait(), timeout=5)

    async def until(self, check: Callable[[list], bool]) -> None:
        while not check(self.events):
            if self.task.done():
                self.task.result()
                raise AssertionError(f'ended before check: {self.events}')
            self._changed.clear()
            await asyncio.wait_for(self._changed.wait(), timeout=5)

    async def stays_open(self) -> bool:
        """Whether the stream yields nothing more for a short while."""
        count = len(self.events)
        await asyncio.wait({self.task}, timeout=0.2)
        return not self.task.done() and len(self.events) == count

    async def end(self) -> list:
        await asyncio.wait_for(self.task, timeout=5)
        return self.events

    async def close(self) -> None:
        self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)


async def _stream_followup_events(
    handler: DefaultRequestHandlerV2,
    agent: _HoldingTurnsAgent,
    context: ServerCallContext,
    *,
    method: str = 'stream',
) -> list[object]:
    """Runs turn 1 while queuing turn 2, returning events through turn 1's INPUT_REQUIRED."""
    task = await _send(handler, 'start')
    started, release = agent.events_for('first')
    stream = (
        handler.on_message_send_stream(_text_request('first', task), context)
        if method == 'stream'
        else handler.on_subscribe_to_task(
            SubscribeToTaskRequest(id=task.id), context
        )
    )
    reader = _StreamReader(stream)
    follow_up: asyncio.Task[Any] | None = None
    second: asyncio.Task[Any] | None = None
    try:
        if method == 'subscribe':
            await reader.until(lambda evs: len(evs) >= 1)
            follow_up = asyncio.create_task(_send(handler, 'first', task))
        await asyncio.wait_for(started.wait(), timeout=5)
        active = await handler._active_task_registry.get(task.id)
        assert active is not None
        second = asyncio.create_task(_send(handler, 'second', task))
        await wait_until(
            lambda: active._unfinished_turns >= 2, timeout=5, interval=0.01
        )
        release.set()
        await reader.until(
            lambda evs: any(
                isinstance(e, TaskStatusUpdateEvent)
                and e.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
                for e in evs
            )
        )
        end = next(
            i
            for i, e in enumerate(reader.events)
            if isinstance(e, TaskStatusUpdateEvent)
            and e.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
        )
        return reader.events[: end + 1]
    finally:
        release.set()
        await reader.close()
        await stream.aclose()
        if follow_up is not None:
            await asyncio.wait_for(follow_up, timeout=5)
        agent.events_for('second')[1].set()
        if second is not None:
            await asyncio.wait_for(second, timeout=5)


@pytest.mark.asyncio
@pytest.mark.timeout(10)
@pytest.mark.parametrize('method', ['stream', 'subscribe'])
@pytest.mark.parametrize(('make_context', 'sees_update'), _CONTEXTS)
async def test_streams_carry_message_updates_only_for_a_declared_1_1(
    method: str,
    make_context: Callable[[], ServerCallContext],
    sees_update: bool,
) -> None:
    """A message added during a turn reaches a plain stream only on 1.1."""
    agent = _HoldingTurnsAgent()
    handler = _interrupting_handler(agent)
    try:
        events = await _stream_followup_events(
            handler, agent, make_context(), method=method
        )
    finally:
        await handler.aclose()

    updates = [
        e.message.parts[0].text
        for e in events
        if isinstance(e, TaskMessageUpdateEvent)
    ]
    # A subscriber also sees the follow-up that started the turn it watches.
    expected = ['second'] if method == 'stream' else ['first', 'second']
    assert updates == (expected if sees_update else [])
    last_event = events[-1]
    assert isinstance(last_event, TaskStatusUpdateEvent)
    assert last_event.status.state == TaskState.TASK_STATE_INPUT_REQUIRED


class _OpenStreamAgent(AgentExecutor):
    """Acts on the message text: `input`, `auth` and `work` end the turn in
    that state, `finish` completes, `fail` raises, `reply` answers with a
    Message, `silent` enqueues nothing, `flood` writes `flood_count`
    artifacts, then completes."""

    def __init__(self) -> None:
        self.flood_count = 0

    async def execute(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        text = context.get_user_input()
        if text == 'silent':
            return
        if text == 'reply':
            await event_queue.enqueue_event(new_text_message('hello'))
            return
        task = context.current_task
        if task is None:
            assert context.message is not None
            task = new_task_from_user_message(context.message)
            await event_queue.enqueue_event(task)
        updater = TaskUpdater(event_queue, task.id, task.context_id)
        await updater.start_work()
        if text == 'fail':
            raise ValueError('turn failed')
        if text == 'flood':
            for i in range(self.flood_count):
                await updater.add_artifact(
                    [Part(text=f'chunk {i}')], artifact_id=f'a-{i}'
                )
        if text == 'auth':
            await updater.requires_auth()
        elif text in ('finish', 'flood'):
            await updater.complete()
        elif text != 'work':
            await updater.requires_input()

    async def cancel(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        pass


_NOT_V1_1 = [
    pytest.param(ServerCallContext, id='undeclared'),
    pytest.param(lambda: ServerCallContext(protocol_version='1.0'), id='1.0'),
]
_TURN_ENDS = [
    pytest.param('input', TaskState.TASK_STATE_INPUT_REQUIRED, id='input'),
    pytest.param('auth', TaskState.TASK_STATE_AUTH_REQUIRED, id='auth'),
    pytest.param('work', TaskState.TASK_STATE_WORKING, id='working'),
]


async def _eventually(check) -> None:  # noqa: ANN001
    """Waits, bounded, until `check()` is true."""
    for _ in range(500):
        if check():
            return
        await asyncio.sleep(0.01)
    raise AssertionError('condition not met in time')


async def _open_at(
    handler: DefaultRequestHandlerV2, text: str, state: TaskState.ValueType
) -> tuple[_StreamReader, ActiveTask]:
    """Opens a 1.1 stream whose first turn ends in `state`, once that turn
    has ended."""
    reader = _StreamReader(
        handler.on_message_send_stream(
            _text_request(text), ServerCallContext(protocol_version='1.1')
        )
    )
    await reader.until_state(state)
    active = await handler._active_task_registry.get(reader.events[0].id)
    assert active is not None
    await _eventually(lambda: not active.has_active_turn)
    return reader, active


@pytest.mark.asyncio
@pytest.mark.timeout(10)
@pytest.mark.parametrize(('text', 'state'), _TURN_ENDS)
async def test_1_1_stream_stays_open_until_the_task_ends(
    text: str, state: TaskState.ValueType
) -> None:
    """A 1.1 stream outlives a turn that ends in a non-terminal state and
    carries the next request's message update and turn to COMPLETED."""
    handler = _interrupting_handler(_OpenStreamAgent())
    try:
        reader, _ = await _open_at(handler, text, state)
        assert await reader.stays_open()
        first_turn = len(reader.events)
        answered = await handler.on_message_send(
            _text_request('finish', reader.events[0]), ServerCallContext()
        )
        assert isinstance(answered, Task)
        rest = (await reader.end())[first_turn:]
    finally:
        await handler.aclose()

    assert [type(e) for e in rest] == [
        TaskMessageUpdateEvent,
        TaskStatusUpdateEvent,
        TaskStatusUpdateEvent,
    ]
    assert rest[0].message.parts[0].text == 'finish'
    assert [_state_of(e) for e in rest[1:]] == [
        TaskState.TASK_STATE_WORKING,
        TaskState.TASK_STATE_COMPLETED,
    ]


@pytest.mark.asyncio
@pytest.mark.timeout(10)
@pytest.mark.parametrize('make_context', _NOT_V1_1)
@pytest.mark.parametrize(('text', 'state'), _TURN_ENDS)
async def test_stream_of_a_1_0_caller_ends_with_its_turn(
    make_context, text: str, state: TaskState.ValueType
) -> None:
    """A 1.0 or undeclared caller's stream ends where the turn ends."""
    handler = _interrupting_handler(_OpenStreamAgent())
    try:
        events = await asyncio.wait_for(
            _collect(
                handler.on_message_send_stream(
                    _text_request(text), make_context()
                )
            ),
            timeout=5,
        )
    finally:
        await handler.aclose()

    assert [_state_of(e) for e in events] == [
        TaskState.TASK_STATE_SUBMITTED,
        TaskState.TASK_STATE_WORKING,
        *([state] if state != TaskState.TASK_STATE_WORKING else []),
    ]


@pytest.mark.asyncio
@pytest.mark.timeout(10)
@pytest.mark.parametrize('protocol_version', ['1.0', '1.1'])
async def test_open_stream_silent_executor_still_fails(
    protocol_version: str,
) -> None:
    """A silent executor fails the stream and leaves nothing in the registry."""
    handler = _interrupting_handler(_OpenStreamAgent())
    try:
        with pytest.raises(InvalidAgentResponseError):
            await asyncio.wait_for(
                _collect(
                    handler.on_message_send_stream(
                        _text_request('silent'),
                        ServerCallContext(protocol_version=protocol_version),
                    )
                ),
                timeout=5,
            )
        registry = handler._active_task_registry
        await wait_until(
            lambda: not registry._active_tasks, timeout=5, interval=0.01
        )
    finally:
        await handler.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(10)
async def test_open_stream_direct_message_reply_ends_the_stream() -> None:
    """A 1.1 stream answered with a Message yields it and ends."""
    handler = _interrupting_handler(_OpenStreamAgent())
    try:
        events = await asyncio.wait_for(
            _collect(
                handler.on_message_send_stream(
                    _text_request('reply'),
                    ServerCallContext(protocol_version='1.1'),
                )
            ),
            timeout=5,
        )
    finally:
        await handler.aclose()

    assert len(events) == 1
    assert isinstance(events[0], Message)


@pytest.mark.asyncio
@pytest.mark.timeout(10)
async def test_open_stream_disconnect_releases_the_task() -> None:
    """Closing a 1.1 stream open at INPUT_REQUIRED releases the task."""
    handler = _interrupting_handler(_OpenStreamAgent())
    try:
        reader, active = await _open_at(
            handler, 'input', TaskState.TASK_STATE_INPUT_REQUIRED
        )
        assert await reader.stays_open()
        assert not active.is_finished
        await reader.close()
        await _eventually(lambda: active.is_finished)
        registry = handler._active_task_registry
        await _eventually(lambda: active.task_id not in registry._active_tasks)
    finally:
        await handler.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(10)
async def test_open_stream_gets_a_later_turn_failure_as_status() -> None:
    """A later turn's failure reaches the open stream as a FAILED status,
    not as that turn's exception, and ends it."""
    handler = _interrupting_handler(_OpenStreamAgent())
    try:
        reader, _ = await _open_at(
            handler, 'input', TaskState.TASK_STATE_INPUT_REQUIRED
        )
        first_turn = len(reader.events)
        with pytest.raises(ValueError, match='turn failed'):
            await handler.on_message_send(
                _text_request('fail', reader.events[0]), ServerCallContext()
            )
        rest = (await reader.end())[first_turn:]
    finally:
        await handler.aclose()

    assert [_state_of(e) for e in rest if _state_of(e) is not None] == [
        TaskState.TASK_STATE_WORKING,
        TaskState.TASK_STATE_FAILED,
    ]
    assert isinstance(rest[-1], TaskStatusUpdateEvent)


@pytest.mark.asyncio
@pytest.mark.timeout(10)
async def test_open_stream_claim_loss_is_an_error() -> None:
    """A 1.1 stream open at INPUT_REQUIRED fails when the claim is lost."""
    handler = _interrupting_handler(_OpenStreamAgent())
    try:
        reader, active = await _open_at(
            handler, 'input', TaskState.TASK_STATE_INPUT_REQUIRED
        )
        assert await reader.stays_open()
        active._on_claim_lost()
        with pytest.raises(InternalError, match='ownership was lost'):
            await reader.end()
    finally:
        await handler.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(20)
async def test_open_stream_slow_reader_is_evicted_without_blocking() -> None:
    """A 1.1 stream that stops reading cannot block the task: the agent and
    another subscriber go on, and the slow stream ends with an error."""
    agent = _OpenStreamAgent()
    agent.flood_count = 1100  # More than a subscriber queue holds.
    handler = _interrupting_handler(agent)
    try:
        slow = handler.on_message_send_stream(
            _text_request('input'), ServerCallContext(protocol_version='1.1')
        )
        events: list = []
        async for event in slow:
            events.append(event)
            if _state_of(event) == TaskState.TASK_STATE_INPUT_REQUIRED:
                break
        task = events[0]
        watcher = _StreamReader(
            handler.on_subscribe_to_task(
                SubscribeToTaskRequest(id=task.id),
                ServerCallContext(protocol_version='1.1'),
            )
        )
        await watcher.until_state(TaskState.TASK_STATE_INPUT_REQUIRED)
        # `slow` is not read while the next turn runs.
        done = await asyncio.wait_for(
            handler.on_message_send(
                _text_request('flood', task), ServerCallContext()
            ),
            timeout=15,
        )
        assert isinstance(done, Task)
        assert done.status.state == TaskState.TASK_STATE_COMPLETED
        watched = await watcher.end()
        with pytest.raises(InternalError, match='fell too far behind'):
            await asyncio.wait_for(_collect(slow), timeout=5)
    finally:
        await handler.aclose()

    assert _state_of(watched[-1]) == TaskState.TASK_STATE_COMPLETED


@pytest.mark.asyncio
@pytest.mark.timeout(10)
async def test_unary_send_of_a_1_1_caller_returns_at_input_required() -> None:
    """Unary SendMessage still returns at an interrupted state for 1.1."""
    handler = _interrupting_handler(_OpenStreamAgent())
    try:
        task = await asyncio.wait_for(
            handler.on_message_send(
                _text_request('input'),
                ServerCallContext(protocol_version='1.1'),
            ),
            timeout=5,
        )
    finally:
        await handler.aclose()

    assert isinstance(task, Task)
    assert task.status.state == TaskState.TASK_STATE_INPUT_REQUIRED


@pytest.mark.asyncio
@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    'second_turn_ends',
    [
        pytest.param(TaskState.TASK_STATE_INPUT_REQUIRED, id='input_required'),
        pytest.param(TaskState.TASK_STATE_COMPLETED, id='completed'),
    ],
)
async def test_open_1_1_stream_with_return_immediately_queued_behind_second_turn(
    second_turn_ends: TaskState.ValueType,
) -> None:
    """With a 1.1 stream open at INPUT_REQUIRED, a returnImmediately follow-up
    queued behind a held second turn returns at once; the open stream then
    carries the queued turn if turn 2 ends in INPUT_REQUIRED, or closes cleanly
    at COMPLETED without calling the agent again if turn 2 completes."""
    complete_on = {'third'}
    if second_turn_ends == TaskState.TASK_STATE_COMPLETED:
        complete_on.add('second')
    agent = _HoldingTurnsAgent(complete_on=complete_on)
    second_working, second_gate = agent.events_for('second')
    agent.events_for('third')[1].set()
    handler = _interrupting_handler(agent)
    ctx_1_1 = ServerCallContext(protocol_version='1.1')
    reader: _StreamReader | None = None
    try:
        reader, _ = await _open_at(
            handler, 'start', TaskState.TASK_STATE_INPUT_REQUIRED
        )
        assert await reader.stays_open()
        task = reader.events[0]
        first_turn = len(reader.events)

        second = asyncio.create_task(
            handler.on_message_send(_text_request('second', task), ctx_1_1)
        )
        await asyncio.wait_for(second_working.wait(), timeout=5)

        third_req = _text_request('third', task)
        third_req.configuration.CopyFrom(
            SendMessageConfiguration(return_immediately=True)
        )
        third = await asyncio.wait_for(
            handler.on_message_send(third_req, ctx_1_1), timeout=1
        )
        assert not second.done()
        assert isinstance(third, Task)
        assert third.history[-1].parts[0].text == 'third'

        second_gate.set()
        second_result = await asyncio.wait_for(second, timeout=5)
        assert isinstance(second_result, Task)
        assert second_result.status.state == second_turn_ends

        rest = (await reader.end())[first_turn:]
        assert any(
            isinstance(e, TaskMessageUpdateEvent)
            and e.message.parts[0].text == 'third'
            for e in rest
        )
        assert _state_of(rest[-1]) == TaskState.TASK_STATE_COMPLETED
        if second_turn_ends == TaskState.TASK_STATE_INPUT_REQUIRED:
            assert agent.executions == ['start', 'second', 'third']
            assert isinstance(rest[-1], TaskStatusUpdateEvent)
            assert rest[-1].status.message.parts[0].text == 'done:third'
        else:
            assert agent.executions == ['start', 'second']
        assert await _wait_for_release(handler, task.id)
    finally:
        second_gate.set()
        if reader is not None:
            await reader.close()
        await handler.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    ('rebuild', 'make_context', 'sees_update'),
    [
        pytest.param(
            _four_fields,
            lambda: ServerCallContext(protocol_version='1.1'),
            True,
            id='four_fields-1.1',
        ),
        pytest.param(
            _from_model_dump,
            ServerCallContext,
            False,
            id='model_dump-undeclared',
        ),
    ],
)
async def test_stream_message_updates_follow_the_caller_context_not_the_builder(
    rebuild: Callable[[ServerCallContext], ServerCallContext],
    make_context: Callable[[], ServerCallContext],
    sees_update: bool,
) -> None:
    """A custom request context builder does not change who gets message updates."""
    agent = _HoldingTurnsAgent()
    handler = DefaultRequestHandlerV2(
        agent_executor=agent,
        task_store=InMemoryTaskStore(),
        agent_card=create_default_agent_card(),
        request_context_builder=_RebuildingContextBuilder(rebuild),
    )
    try:
        events = await _stream_followup_events(handler, agent, make_context())
    finally:
        await handler.aclose()

    updates = [
        e.message.parts[0].text
        for e in events
        if isinstance(e, TaskMessageUpdateEvent)
    ]
    assert updates == (['second'] if sees_update else [])
    last_event = events[-1]
    assert isinstance(last_event, TaskStatusUpdateEvent)
    assert last_event.status.state == TaskState.TASK_STATE_INPUT_REQUIRED


def _user_artifacts_agent_card() -> AgentCard:
    card = create_default_agent_card()
    card.capabilities.user_artifacts = True
    return card


@pytest.mark.asyncio
@pytest.mark.parametrize('streaming', [False, True])
async def test_artifact_updates_followup_accepted_when_user_artifacts_enabled(
    streaming: bool,
) -> None:
    """A follow-up carrying artifact_updates reaches the agent when user_artifacts is enabled."""
    handler = DefaultRequestHandlerV2(
        agent_executor=_InterruptingAgent(),
        task_store=InMemoryTaskStore(),
        agent_card=_user_artifacts_agent_card(),
    )
    context = create_server_call_context()
    try:
        task = await _send(handler, 'start')
        request = _text_request('follow up', task)
        request.artifact_updates.append(
            TaskArtifactUpdateEvent(
                task_id=task.id,
                context_id=task.context_id,
                artifact=Artifact(
                    artifact_id='client-art', parts=[Part(text='draft')]
                ),
            )
        )
        if streaming:
            events = [
                event
                async for event in handler.on_message_send_stream(
                    request, context
                )
            ]
            assert any(
                isinstance(event, TaskStatusUpdateEvent)
                and event.task_id == task.id
                and event.status.state == TaskState.TASK_STATE_COMPLETED
                for event in events
            )
        else:
            result = await handler.on_message_send(request, context)
            assert isinstance(result, Task)
            assert result.id == task.id
            assert result.status.state == TaskState.TASK_STATE_COMPLETED
    finally:
        await handler.aclose()


@pytest.mark.asyncio
async def test_client_artifact_updates_on_existing_task() -> None:
    """Artifacts-only requests are validated, saved as ROLE_USER, then run a turn."""
    seen: list[tuple[bool, int]] = []

    class _Agent(_InterruptingAgent):
        async def execute(
            self, context: RequestContext, event_queue: EventQueue
        ) -> None:
            seen.append(
                (context.message is not None, len(context.artifact_updates))
            )
            if context.current_task is None:
                task = new_task_from_user_message(context.message)
                await event_queue.enqueue_event(task)
                await TaskUpdater(
                    event_queue, task.id, task.context_id
                ).add_artifact([Part(text='agent')], artifact_id='agent-a')
            await super().execute(context, event_queue)

    card = create_default_agent_card()
    card.capabilities.user_artifacts = True
    store = InMemoryTaskStore()
    push_sender = AsyncMock(spec=PushNotificationSender)
    handler = DefaultRequestHandlerV2(
        agent_executor=_Agent(complete_on_follow_up=False),
        task_store=store,
        agent_card=card,
        push_sender=push_sender,
    )
    task = await _send(handler, 'start')
    context = create_server_call_context()

    def update(artifact_id: str, *, append: bool = False, **ids: str):
        event = TaskArtifactUpdateEvent(
            task_id=ids.get('task_id', task.id),
            context_id=ids.get('context_id', task.context_id),
            artifact=Artifact(artifact_id=artifact_id, parts=[Part(text='x')]),
            append=append,
        )
        return SendMessageRequest(artifact_updates=[event])

    await handler.on_message_send(update('a1'), context)
    stored = await store.get(task.id, context)
    assert stored is not None
    assert [(a.artifact_id, a.role) for a in stored.artifacts] == [
        ('agent-a', Role.ROLE_AGENT),
        ('a1', Role.ROLE_USER),
    ]
    assert seen[-1] == (False, 1)
    # Collaboration is on by default: the client may update an agent
    # artifact, which keeps its role.
    await handler.on_message_send(update('agent-a'), context)
    stored = await store.get(task.id, context)
    assert stored is not None
    assert stored.artifacts[0].role == Role.ROLE_AGENT
    strict = DefaultRequestHandlerV2(
        agent_executor=_Agent(complete_on_follow_up=False),
        task_store=store,
        agent_card=card,
        allow_artifact_collaboration=False,
    )
    with pytest.raises(InvalidParamsError, match='collaboration is disabled'):
        await strict.on_message_send(update('agent-a'), context)
    await strict.aclose()
    assert any(
        isinstance(call.args[1], TaskArtifactUpdateEvent)
        for call in push_sender.send_notification.call_args_list
    )

    # A bad update rejects the whole request, so its message isn't saved.
    bad = update('nope', append=True)
    bad.message.CopyFrom(
        Message(
            message_id='m-bad',
            role=Role.ROLE_USER,
            parts=[Part(text='x')],
            task_id=task.id,
        )
    )
    with pytest.raises(InvalidParamsError, match='nonexistent artifact_id'):
        await handler.on_message_send(bad, context)
    stored = await store.get(task.id, context)
    assert stored is not None
    assert 'm-bad' not in [m.message_id for m in stored.history]
    mixed = update('a2')
    mixed.artifact_updates.extend(
        update('a2', context_id='other').artifact_updates
    )
    with pytest.raises(InvalidParamsError, match='must name context'):
        await handler.on_message_send(mixed, context)
    follow_up = update('a2', context_id='other')
    follow_up.message.CopyFrom(
        Message(
            message_id='m2',
            role=Role.ROLE_USER,
            parts=[Part(text='more')],
            task_id=task.id,
        )
    )
    with pytest.raises(InvalidParamsError, match='must name context'):
        await handler.on_message_send(follow_up, context)
    no_task = update('a3', task_id='')
    with pytest.raises(InvalidParamsError):
        await handler.on_message_send(no_task, context)
    # A missing context is inferred from the task.
    await handler.on_message_send(update('a3', context_id=''), context)

    card.capabilities.user_artifacts = False
    with pytest.raises(UnsupportedOperationError, match='client-written'):
        await handler.on_message_send(update('a4'), context)
    await handler.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize('streaming', [False, True])
@pytest.mark.parametrize('reply_with_task', [True, False])
async def test_client_artifact_updates_on_new_task(
    reply_with_task: bool,
    streaming: bool,
) -> None:
    """New-task artifacts are saved after the agent's Task, and dropped for a Message reply."""

    class _Agent(AgentExecutor):
        async def execute(
            self, context: RequestContext, event_queue: EventQueue
        ) -> None:
            assert context.message is not None
            if not reply_with_task:
                await event_queue.enqueue_event(
                    new_text_message('hi', role=Role.ROLE_AGENT)
                )
                return
            await event_queue.enqueue_event(
                new_task_from_user_message(context.message)
            )
            await TaskUpdater(
                event_queue, context.task_id, context.context_id
            ).complete()

        async def cancel(
            self, context: RequestContext, event_queue: EventQueue
        ) -> None:
            pass

    card = create_default_agent_card()
    card.capabilities.user_artifacts = True
    store = InMemoryTaskStore()
    handler = DefaultRequestHandlerV2(
        agent_executor=_Agent(), task_store=store, agent_card=card
    )
    context = create_server_call_context()
    request = SendMessageRequest(
        # The first Task returned must already carry the client artifacts.
        configuration=SendMessageConfiguration(return_immediately=True),
        message=Message(
            message_id='m1', role=Role.ROLE_USER, parts=[Part(text='go')]
        ),
        artifact_updates=[
            TaskArtifactUpdateEvent(
                artifact=Artifact(artifact_id='a1', parts=[Part(text='x')])
            )
        ],
    )

    # IDs the server would overwrite, and appends with nothing to append
    # to, are rejected with messages stating what is wrong.
    for field, value, expected_match in (
        (
            'task_id',
            'other',
            'must name the task of an existing task, '
            'or omit task and context for a new task',
        ),
        (
            'context_id',
            'other',
            'must name the task of an existing task, '
            'or omit task and context for a new task',
        ),
        ('append', True, "append=True for nonexistent artifact_id='a1'"),
    ):
        bad = SendMessageRequest()
        bad.CopyFrom(request)
        setattr(bad.artifact_updates[0], field, value)
        with pytest.raises(InvalidParamsError, match=expected_match):
            await handler.on_message_send(bad, context)
    # Appending to an artifact created earlier in the same request is fine.
    request.artifact_updates.add(
        artifact=Artifact(artifact_id='a1', parts=[Part(text='y')]),
        append=True,
    )

    if streaming:
        events = [
            event
            async for event in handler.on_message_send_stream(request, context)
        ]
        result = events[0]
    else:
        result = await handler.on_message_send(request, context)

    if not reply_with_task:
        assert isinstance(result, Message)
        listed = await store.list(ListTasksRequest(), context)
        assert not listed.tasks
        await handler.aclose()
        return
    assert isinstance(result, Task)
    assert [a.artifact_id for a in result.artifacts] == ['a1']
    assert await _wait_for_release(handler, result.id)
    stored = await store.get(result.id, context)
    assert stored is not None
    assert stored.status.state == TaskState.TASK_STATE_COMPLETED
    assert stored.timeline[0].generation == 1
    assert stored.timeline[0].HasField('message')
    [artifact] = stored.artifacts
    assert (artifact.artifact_id, artifact.role) == ('a1', Role.ROLE_USER)
    assert [p.text for p in artifact.parts] == ['x', 'y']
    assert artifact.start_generation == 2
    await handler.aclose()


@pytest.mark.asyncio
async def test_new_task_terminal_initial_task_keeps_client_artifacts_on_versioned_store(
    tmp_path,
) -> None:
    """A terminal initial Task is saved with its creating client artifacts in one write."""
    from a2a.server.cluster.database_task_store import (
        VersionedDatabaseTaskStore,
    )
    from sqlalchemy.ext.asyncio import create_async_engine

    class _ImmediateCompleteAgent(AgentExecutor):
        async def execute(
            self, context: RequestContext, event_queue: EventQueue
        ) -> None:
            assert context.message is not None
            task = new_task_from_user_message(context.message)
            task.status.state = TaskState.TASK_STATE_COMPLETED
            await event_queue.enqueue_event(task)

        async def cancel(
            self, context: RequestContext, event_queue: EventQueue
        ) -> None:
            pass

    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "t.db"}')
    store = VersionedDatabaseTaskStore(engine)
    handler = DefaultRequestHandlerV2(
        agent_executor=_ImmediateCompleteAgent(),
        task_store=store,
        agent_card=_user_artifacts_agent_card(),
    )
    context = create_server_call_context()
    try:
        request = SendMessageRequest(
            message=Message(
                message_id='m1', role=Role.ROLE_USER, parts=[Part(text='hi')]
            ),
            artifact_updates=[
                TaskArtifactUpdateEvent(
                    artifact=Artifact(
                        artifact_id='client-1', parts=[Part(text='payload')]
                    )
                )
            ],
        )
        result = await handler.on_message_send(request, context)
        assert isinstance(result, Task)
        assert result.status.state == TaskState.TASK_STATE_COMPLETED
        assert result.generation == 2
        assert [(a.artifact_id, a.role) for a in result.artifacts] == [
            ('client-1', Role.ROLE_USER)
        ]
        stored = await store.get(result.id, context)
        assert stored is not None
        assert stored.task.generation == 2
        assert [(a.artifact_id, a.role) for a in stored.task.artifacts] == [
            ('client-1', Role.ROLE_USER)
        ]
    finally:
        await handler.aclose()
        await engine.dispose()


@pytest.mark.asyncio
async def test_new_task_first_event_artifact_update_keeps_client_artifacts() -> (
    None
):
    """When the agent creates a task with TaskArtifactUpdateEvent, client updates precede it."""

    class _ArtifactFirstAgent(AgentExecutor):
        async def execute(
            self, context: RequestContext, event_queue: EventQueue
        ) -> None:
            updater = TaskUpdater(
                event_queue, str(context.task_id), str(context.context_id)
            )
            await updater.add_artifact(
                [Part(text='from-agent')], artifact_id='agent-1'
            )
            await updater.complete()

        async def cancel(
            self, context: RequestContext, event_queue: EventQueue
        ) -> None:
            pass

    store = InMemoryTaskStore()
    handler = DefaultRequestHandlerV2(
        agent_executor=_ArtifactFirstAgent(),
        task_store=store,
        agent_card=_user_artifacts_agent_card(),
    )
    context = create_server_call_context()
    try:
        request = SendMessageRequest(
            message=Message(
                message_id='m1', role=Role.ROLE_USER, parts=[Part(text='hi')]
            ),
            artifact_updates=[
                TaskArtifactUpdateEvent(
                    artifact=Artifact(
                        artifact_id='client-1', parts=[Part(text='from-client')]
                    )
                )
            ],
        )
        result = await handler.on_message_send(request, context)
        assert isinstance(result, Task)
        assert result.status.state == TaskState.TASK_STATE_COMPLETED
        stored = await store.get(result.id, context)
        assert stored is not None
        assert [a.artifact_id for a in stored.artifacts] == [
            'client-1',
            'agent-1',
        ]
        c1, a1 = stored.artifacts
        assert (c1.role, c1.start_generation, c1.end_generation) == (
            Role.ROLE_USER,
            2,
            2,
        )
        assert (a1.role, a1.start_generation, a1.end_generation) == (
            Role.ROLE_AGENT,
            3,
            3,
        )
        assert stored.generation == 4
    finally:
        await handler.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize('allow_collab', [True, False])
async def test_new_task_initial_task_colliding_artifact_id_through_handler(
    allow_collab: bool,
) -> None:
    """An initial Task colliding with a client artifact applies client first."""

    class _CollidingAgent(AgentExecutor):
        async def execute(
            self, context: RequestContext, event_queue: EventQueue
        ) -> None:
            assert context.message is not None
            task = new_task_from_user_message(context.message)
            task.artifacts.append(
                Artifact(artifact_id='shared', parts=[Part(text='agent')])
            )
            await event_queue.enqueue_event(task)
            await TaskUpdater(event_queue, task.id, task.context_id).complete()

        async def cancel(
            self, context: RequestContext, event_queue: EventQueue
        ) -> None:
            pass

    store = InMemoryTaskStore()
    handler = DefaultRequestHandlerV2(
        agent_executor=_CollidingAgent(),
        task_store=store,
        agent_card=_user_artifacts_agent_card(),
        allow_artifact_collaboration=allow_collab,
    )
    context = create_server_call_context()
    try:
        request = SendMessageRequest(
            message=Message(
                message_id='m1', role=Role.ROLE_USER, parts=[Part(text='hi')]
            ),
            artifact_updates=[
                TaskArtifactUpdateEvent(
                    artifact=Artifact(
                        artifact_id='shared', parts=[Part(text='client')]
                    )
                )
            ],
        )
        if not allow_collab:
            with pytest.raises(
                InvalidAgentResponseError, match='collaboration is disabled'
            ):
                await handler.on_message_send(request, context)
            listed = await store.list(ListTasksRequest(), context)
            assert not listed.tasks
            return

        result = await handler.on_message_send(request, context)
        assert isinstance(result, Task)
        [artifact] = result.artifacts
        assert artifact.role == Role.ROLE_USER
        assert [p.text for p in artifact.parts] == ['agent']
        assert (artifact.start_generation, artifact.end_generation) == (2, 2)
    finally:
        await handler.aclose()


class _ConflictInjectingVersionedStore:
    """Versioned store wrapper that fails chosen save() calls deterministically."""

    def __init__(self) -> None:
        from a2a.server.cluster import VersionedTaskStore

        class _Store(VersionedTaskStore):
            def __init__(self) -> None:
                self._inner = InMemoryTaskStore()
                self._versions: dict[str, int] = {}
                self.calls = 0
                self.fail_on_calls: set[int] = set()
                self.always_fail_artifacts: set[str] = set()
                self.on_fail: dict[int, Callable[[], object]] = {}

            async def save(
                self,
                task: Task,
                *,
                event,
                prev,
                prev_version: TaskVersion,
                context: ServerCallContext,
            ) -> TaskVersion:
                from a2a.server.cluster import ConcurrentTaskModificationError

                self.calls += 1
                idx = self.calls
                if idx in self.fail_on_calls or (
                    isinstance(event, TaskArtifactUpdateEvent)
                    and event.artifact.artifact_id in self.always_fail_artifacts
                ):
                    cb = self.on_fail.pop(idx, None)
                    if cb is not None:
                        result = cb()
                        if asyncio.iscoroutine(result):
                            await result
                    raise ConcurrentTaskModificationError(task.id)
                cur = self._versions.get(task.id, 0)
                if (
                    not prev_version.is_missing
                    and TaskVersion(cur) != prev_version
                ):
                    raise ConcurrentTaskModificationError(task.id)
                new_ver = cur + 1
                copy = Task()
                copy.CopyFrom(task)
                await self._inner.save(copy, context)
                self._versions[task.id] = new_ver
                return TaskVersion(new_ver)

            async def get(self, task_id: str, context: ServerCallContext):
                from a2a.server.cluster import StoredTask

                task = await self._inner.get(task_id, context)
                if task is None:
                    return None
                copy = Task()
                copy.CopyFrom(task)
                return StoredTask(
                    copy, TaskVersion(self._versions.get(task_id, 0))
                )

            async def list(self, params, context):
                return await self._inner.list(params, context)

            async def delete(
                self, task_id: str, context: ServerCallContext
            ) -> None:
                await self._inner.delete(task_id, context)
                self._versions.pop(task_id, None)

        self.store = _Store()


@pytest.mark.asyncio
@pytest.mark.parametrize('streaming', [False, True])
async def test_existing_task_artifact_conflict_resumes_without_replay(
    streaming: bool,
) -> None:
    """Conflicts on client artifact saves resume from the failed step without replaying earlier steps."""
    store = _ConflictInjectingVersionedStore().store
    turns: list[tuple[str | None, list[str]]] = []

    class _Agent(AgentExecutor):
        async def execute(
            self, context: RequestContext, event_queue: EventQueue
        ) -> None:
            if context.current_task is None:
                assert context.message is not None
                task = new_task_from_user_message(context.message)
                await event_queue.enqueue_event(task)
                updater = TaskUpdater(event_queue, task.id, task.context_id)
                await updater.add_artifact(
                    [Part(text='init')], artifact_id='a1'
                )
                await updater.requires_input()
                return
            turns.append(
                (
                    context.message.message_id if context.message else None,
                    [u.artifact.artifact_id for u in context.artifact_updates],
                )
            )
            await TaskUpdater(
                event_queue, str(context.task_id), str(context.context_id)
            ).complete()

        async def cancel(
            self, context: RequestContext, event_queue: EventQueue
        ) -> None:
            pass

    push_config_store = InMemoryPushNotificationConfigStore()
    set_info_calls = 0
    real_set_info = push_config_store.set_info

    async def _counting_set_info(*args, **kwargs):
        nonlocal set_info_calls
        set_info_calls += 1
        return await real_set_info(*args, **kwargs)

    push_config_store.set_info = _counting_set_info  # type: ignore[method-assign]
    card = _user_artifacts_agent_card()
    card.capabilities.push_notifications = True
    handler = DefaultRequestHandlerV2(
        agent_executor=_Agent(),
        task_store=store,
        agent_card=card,
        push_config_store=push_config_store,
    )
    context = ServerCallContext(protocol_version='1.1')
    try:
        t1 = await handler.on_message_send(
            SendMessageRequest(
                message=Message(
                    message_id='m1',
                    role=Role.ROLE_USER,
                    parts=[Part(text='start')],
                )
            ),
            context,
        )
        assert isinstance(t1, Task)
        # Calls so far: 1=Task, 2=a1(agent), 3=INPUT_REQUIRED (gen=3).
        assert store.calls == 3

        # Subscribe to verify each saved step is announced exactly once.
        sub_events: list[object] = []
        sub_ready = asyncio.Event()

        async def _sub() -> None:
            async for ev in handler.on_subscribe_to_task(
                SubscribeToTaskRequest(id=t1.id), context
            ):
                sub_events.append(ev)
                if len(sub_events) == 1:
                    sub_ready.set()

        sub_task = asyncio.create_task(_sub())
        await asyncio.wait_for(sub_ready.wait(), timeout=5)

        # Follow-up: m2 (call 4 succeeds), a1 append (call 5 conflicts once,
        # call 6 succeeds), a2 create (call 7 conflicts once, call 8 succeeds),
        # with ifGenerationMatch=3 checked only before the first write.
        store.fail_on_calls = {5, 7}
        req = SendMessageRequest(
            message=Message(
                message_id='m2',
                role=Role.ROLE_USER,
                task_id=t1.id,
                context_id=t1.context_id,
                parts=[Part(text='go')],
            ),
            artifact_updates=[
                TaskArtifactUpdateEvent(
                    task_id=t1.id,
                    context_id=t1.context_id,
                    append=True,
                    artifact=Artifact(
                        artifact_id='a1', parts=[Part(text='chunk')]
                    ),
                ),
                TaskArtifactUpdateEvent(
                    task_id=t1.id,
                    context_id=t1.context_id,
                    artifact=Artifact(
                        artifact_id='a2', parts=[Part(text='second')]
                    ),
                ),
            ],
            configuration=SendMessageConfiguration(
                if_generation_match=t1.generation,
                task_push_notification_config=TaskPushNotificationConfig(
                    url='https://example.com/hook'
                ),
            ),
        )
        if streaming:
            stream_events = [
                ev async for ev in handler.on_message_send_stream(req, context)
            ]
            assert any(
                isinstance(ev, TaskStatusUpdateEvent)
                and ev.status.state == TaskState.TASK_STATE_COMPLETED
                for ev in stream_events
            )
        else:
            res = await handler.on_message_send(req, context)
            assert isinstance(res, Task)
            assert res.status.state == TaskState.TASK_STATE_COMPLETED

        await asyncio.wait_for(sub_task, timeout=5)

        stored = await store.get(t1.id, context)
        assert stored is not None
        assert [m.message_id for m in stored.task.history] == ['m1', 'm2']
        by_id = {a.artifact_id: a for a in stored.task.artifacts}
        assert [p.text for p in by_id['a1'].parts] == ['init', 'chunk']
        assert [p.text for p in by_id['a2'].parts] == ['second']
        assert turns == [('m2', ['a1', 'a2'])]
        assert set_info_calls == 1
        deltas = sub_events[1:]
        assert [
            (type(e).__name__, e.generation)  # type: ignore[union-attr]
            for e in deltas
        ] == [
            ('TaskMessageUpdateEvent', 4),
            ('TaskArtifactUpdateEvent', 5),
            ('TaskArtifactUpdateEvent', 6),
            ('TaskStatusUpdateEvent', 7),
        ]
    finally:
        await handler.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize('streaming', [False, True])
async def test_existing_task_partial_save_when_task_becomes_terminal(
    streaming: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """If the task turns terminal after a part was saved, stop without error and log INFO."""
    store = _ConflictInjectingVersionedStore().store
    turns: list[str] = []

    class _Agent(_InterruptingAgent):
        async def execute(
            self, context: RequestContext, event_queue: EventQueue
        ) -> None:
            if context.current_task is not None:
                turns.append('followup')
            await super().execute(context, event_queue)

    push_config_store = InMemoryPushNotificationConfigStore()
    card = _user_artifacts_agent_card()
    card.capabilities.push_notifications = True
    handler = DefaultRequestHandlerV2(
        agent_executor=_Agent(),
        task_store=store,
        agent_card=card,
        push_config_store=push_config_store,
    )
    context = ServerCallContext(protocol_version='1.1')
    try:
        t1 = await handler.on_message_send(
            SendMessageRequest(
                message=Message(
                    message_id='m1',
                    role=Role.ROLE_USER,
                    parts=[Part(text='start')],
                )
            ),
            context,
        )
        assert isinstance(t1, Task)

        async def _cancel_in_store() -> None:
            stored = await store.get(t1.id, context)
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
                context=context,
            )

        # Next call (m2) succeeds, then u1 conflicts because another writer
        # transitioned the task to CANCELED.
        u1_call = store.calls + 2
        store.fail_on_calls = {u1_call}
        store.on_fail = {u1_call: _cancel_in_store}

        req = SendMessageRequest(
            message=Message(
                message_id='m2',
                role=Role.ROLE_USER,
                task_id=t1.id,
                context_id=t1.context_id,
                parts=[Part(text='late')],
            ),
            artifact_updates=[
                TaskArtifactUpdateEvent(
                    task_id=t1.id,
                    context_id=t1.context_id,
                    artifact=Artifact(
                        artifact_id='u1', parts=[Part(text='dropped')]
                    ),
                )
            ],
            configuration=SendMessageConfiguration(
                task_push_notification_config=TaskPushNotificationConfig(
                    url='https://example.com/hook'
                )
            ),
        )
        with caplog.at_level(
            logging.INFO, logger='a2a.server.agent_execution.active_task'
        ):
            if streaming:
                events = [
                    ev
                    async for ev in handler.on_message_send_stream(req, context)
                ]
                assert len(events) == 1
                result = events[0]
            else:
                result = await handler.on_message_send(req, context)

        assert isinstance(result, Task)
        assert result.status.state == TaskState.TASK_STATE_CANCELED
        assert [m.message_id for m in result.history] == ['m1', 'm2']
        assert list(result.artifacts) == []
        assert turns == []
        assert await push_config_store.get_info(t1.id, context) == []
        info_lines = [
            rec.getMessage()
            for rec in caplog.records
            if rec.levelno == logging.INFO and 'mid-request' in rec.getMessage()
        ]
        assert len(info_lines) == 1
        assert 'saved_artifacts=0/1' in info_lines[0]
        assert 'dropped_artifacts=1' in info_lines[0]
    finally:
        await handler.aclose()


@pytest.mark.asyncio
async def test_existing_task_partial_save_exhausted_conflicts_stops_and_warns(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Exhausting retries after a partial save stops without error and logs WARNING."""
    store = _ConflictInjectingVersionedStore().store
    turns: list[str] = []

    class _Agent(_InterruptingAgent):
        async def execute(
            self, context: RequestContext, event_queue: EventQueue
        ) -> None:
            if context.current_task is not None:
                turns.append('followup')
            await super().execute(context, event_queue)

    handler = DefaultRequestHandlerV2(
        agent_executor=_Agent(),
        task_store=store,
        agent_card=_user_artifacts_agent_card(),
    )
    context = ServerCallContext(protocol_version='1.1')
    try:
        t1 = await handler.on_message_send(
            SendMessageRequest(
                message=Message(
                    message_id='m1',
                    role=Role.ROLE_USER,
                    parts=[Part(text='start')],
                )
            ),
            context,
        )
        assert isinstance(t1, Task)

        # u1 succeeds, u2 always conflicts -> gives up after 3 attempts on u2.
        store.always_fail_artifacts = {'u2'}
        req = SendMessageRequest(
            artifact_updates=[
                TaskArtifactUpdateEvent(
                    task_id=t1.id,
                    context_id=t1.context_id,
                    artifact=Artifact(
                        artifact_id='u1', parts=[Part(text='kept')]
                    ),
                ),
                TaskArtifactUpdateEvent(
                    task_id=t1.id,
                    context_id=t1.context_id,
                    artifact=Artifact(
                        artifact_id='u2', parts=[Part(text='lost')]
                    ),
                ),
            ]
        )
        with caplog.at_level(
            logging.WARNING, logger='a2a.server.agent_execution.active_task'
        ):
            result = await handler.on_message_send(req, context)

        assert isinstance(result, Task)
        assert result.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
        assert [a.artifact_id for a in result.artifacts] == ['u1']
        assert turns == []
        warn_lines = [
            rec.getMessage()
            for rec in caplog.records
            if rec.levelno == logging.WARNING
            and 'mid-request' in rec.getMessage()
        ]
        assert len(warn_lines) == 1
        assert 'saved_artifacts=1/2' in warn_lines[0]
        assert 'dropped_artifacts=1' in warn_lines[0]
    finally:
        await handler.aclose()


@pytest.mark.asyncio
async def test_existing_task_artifacts_only_exhausted_conflicts_before_save_raises_internal_error() -> (
    None
):
    """Exhausting retries when nothing was saved raises InternalError and leaves task unchanged."""
    store = _ConflictInjectingVersionedStore().store
    handler = DefaultRequestHandlerV2(
        agent_executor=_InterruptingAgent(),
        task_store=store,
        agent_card=_user_artifacts_agent_card(),
    )
    context = ServerCallContext(protocol_version='1.1')
    try:
        t1 = await handler.on_message_send(
            SendMessageRequest(
                message=Message(
                    message_id='m1',
                    role=Role.ROLE_USER,
                    parts=[Part(text='start')],
                )
            ),
            context,
        )
        assert isinstance(t1, Task)

        store.always_fail_artifacts = {'u1'}
        req = SendMessageRequest(
            artifact_updates=[
                TaskArtifactUpdateEvent(
                    task_id=t1.id,
                    context_id=t1.context_id,
                    artifact=Artifact(
                        artifact_id='u1', parts=[Part(text='nope')]
                    ),
                )
            ]
        )
        with pytest.raises(InternalError):
            await handler.on_message_send(req, context)
        stored = await store.get(t1.id, context)
        assert stored is not None
        assert list(stored.task.artifacts) == []
        assert stored.task.generation == t1.generation
    finally:
        await handler.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize('reason', ['generation_mismatch', 'terminal'])
async def test_existing_task_first_write_conflict_rejects_without_mutation(
    reason: str,
) -> None:
    """A conflict before any step saves re-checks preconditions and rejects unchanged."""
    store = _ConflictInjectingVersionedStore().store
    handler = DefaultRequestHandlerV2(
        agent_executor=_InterruptingAgent(),
        task_store=store,
        agent_card=_user_artifacts_agent_card(),
    )
    context = ServerCallContext(protocol_version='1.1')
    try:
        t1 = await handler.on_message_send(
            SendMessageRequest(
                message=Message(
                    message_id='m1',
                    role=Role.ROLE_USER,
                    parts=[Part(text='start')],
                )
            ),
            context,
        )
        assert isinstance(t1, Task)

        async def _concurrent_write() -> None:
            stored = await store.get(t1.id, context)
            assert stored is not None
            updated = Task()
            updated.CopyFrom(stored.task)
            updated.generation += 1
            if reason == 'terminal':
                updated.status.state = TaskState.TASK_STATE_CANCELED
            await store.save(
                updated,
                event=None,
                prev=stored.task,
                prev_version=stored.version,
                context=context,
            )

        first_write_call = store.calls + 1
        store.fail_on_calls = {first_write_call}
        store.on_fail = {first_write_call: _concurrent_write}
        req = SendMessageRequest(
            message=Message(
                message_id='m2',
                role=Role.ROLE_USER,
                task_id=t1.id,
                context_id=t1.context_id,
                parts=[Part(text='go')],
            ),
            artifact_updates=[
                TaskArtifactUpdateEvent(
                    task_id=t1.id,
                    context_id=t1.context_id,
                    artifact=Artifact(
                        artifact_id='u1', parts=[Part(text='nope')]
                    ),
                )
            ],
            configuration=SendMessageConfiguration(
                if_generation_match=t1.generation
            ),
        )
        expected = (
            TaskGenerationMismatchError
            if reason == 'generation_mismatch'
            else UnsupportedOperationError
        )
        with pytest.raises(expected):
            await handler.on_message_send(req, context)
        stored = await store.get(t1.id, context)
        assert stored is not None
        assert [m.message_id for m in stored.task.history] == ['m1']
        assert list(stored.task.artifacts) == []
    finally:
        await handler.aclose()


@pytest.mark.asyncio
async def test_existing_task_forwarded_streaming_partial_save_returns_task() -> (
    None
):
    """A forwarded streaming follow-up that stops after a partial save returns the Task."""
    from a2a.server.cluster.event_stream import TaskEventStream
    from a2a.server.cluster.work_queue import TaskWorker, WorkQueue

    store = _ConflictInjectingVersionedStore().store
    turns: list[str] = []

    class _Agent(_InterruptingAgent):
        async def execute(
            self, context: RequestContext, event_queue: EventQueue
        ) -> None:
            if context.current_task is not None:
                turns.append('followup')
            await super().execute(context, event_queue)

    class _LogStream(TaskEventStream):
        def __init__(self) -> None:
            self._events: dict[str, list[VersionedEvent]] = {}
            self._conds: dict[str, asyncio.Condition] = {}

        def _cond(self, task_id: str) -> asyncio.Condition:
            return self._conds.setdefault(task_id, asyncio.Condition())

        async def publish(
            self,
            task_id: str,
            event: VersionedEvent,
            *,
            context: ServerCallContext | None = None,
        ) -> None:
            del context
            cond = self._cond(task_id)
            async with cond:
                self._events.setdefault(task_id, []).append(event)
                cond.notify_all()

        async def subscribe(
            self,
            task_id: str,
            *,
            after: TaskVersion,
            context: ServerCallContext | None = None,
        ):
            del context
            cond = self._cond(task_id)
            idx = 0
            while True:
                async with cond:
                    while idx >= len(self._events.get(task_id, ())):
                        await cond.wait()
                    batch = list(self._events[task_id][idx:])
                    idx += len(batch)
                for versioned in batch:
                    if versioned.version.is_after(after):
                        yield versioned

        async def destroy(self, task_id: str) -> None:
            self._events.pop(task_id, None)

    class _OwnerQueue(WorkQueue):
        def __init__(self) -> None:
            self.worker: TaskWorker | None = None

        def register(self, worker: TaskWorker) -> None:
            self.worker = worker

        async def submit(self, item: WorkItem) -> Admission:
            assert self.worker is not None
            return await self.worker.handle(item, LOCAL_CLAIM)

    class _ForwardingQueue(WorkQueue):
        def __init__(self, target: _OwnerQueue) -> None:
            self._target = target
            self._worker: TaskWorker | None = None

        def register(self, worker: TaskWorker) -> None:
            self._worker = worker

        async def submit(self, item: WorkItem) -> Admission:
            assert isinstance(item.request, SendMessageRequest)
            copy = SendMessageRequest()
            copy.ParseFromString(item.request.SerializeToString())
            forwarded = WorkItem(
                task_id=item.task_id,
                request=copy,
                call_context=item.call_context,
                streaming=item.streaming,
                forwarded=True,
            )
            assert self._target.worker is not None
            return await self._target.worker.handle(forwarded, LOCAL_CLAIM)

    event_stream = _LogStream()
    owner_queue = _OwnerQueue()
    forwarding_queue = _ForwardingQueue(owner_queue)
    push_store = InMemoryPushNotificationConfigStore()
    card = _user_artifacts_agent_card()
    card.capabilities.push_notifications = True
    owner = DefaultRequestHandlerV2(
        agent_executor=_Agent(),
        task_store=store,
        agent_card=card,
        event_stream=event_stream,
        work_queue=owner_queue,
        push_config_store=push_store,
    )
    receiver = DefaultRequestHandlerV2(
        agent_executor=_Agent(),
        task_store=store,
        agent_card=card,
        event_stream=event_stream,
        work_queue=forwarding_queue,
        push_config_store=push_store,
    )
    context = ServerCallContext(protocol_version='1.1')
    try:
        t1 = await owner.on_message_send(
            SendMessageRequest(
                message=Message(
                    message_id='m1',
                    role=Role.ROLE_USER,
                    parts=[Part(text='start')],
                )
            ),
            context,
        )
        assert isinstance(t1, Task)

        async def _cancel_in_store() -> None:
            stored = await store.get(t1.id, context)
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
                context=context,
            )

        u1_call = store.calls + 2
        store.fail_on_calls = {u1_call}
        store.on_fail = {u1_call: _cancel_in_store}

        req = SendMessageRequest(
            message=Message(
                message_id='m2',
                role=Role.ROLE_USER,
                task_id=t1.id,
                context_id=t1.context_id,
                parts=[Part(text='late')],
            ),
            artifact_updates=[
                TaskArtifactUpdateEvent(
                    task_id=t1.id,
                    context_id=t1.context_id,
                    artifact=Artifact(
                        artifact_id='u1', parts=[Part(text='dropped')]
                    ),
                )
            ],
            configuration=SendMessageConfiguration(
                task_push_notification_config=TaskPushNotificationConfig(
                    url='https://example.com/hook'
                )
            ),
        )
        events = [
            ev async for ev in receiver.on_message_send_stream(req, context)
        ]
        assert len(events) == 1
        assert isinstance(events[0], Task)
        assert events[0].status.state == TaskState.TASK_STATE_CANCELED
        assert [m.message_id for m in events[0].history] == ['m1', 'm2']
        assert list(events[0].artifacts) == []
        assert turns == []
        assert await push_store.get_info(t1.id, context) == []
    finally:
        await receiver.aclose()
        await owner.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['unary', 'streaming', 'forwarded'])
async def test_artifacts_only_followup_without_context_id_infers_context_id(
    mode: str,
) -> None:
    """An artifacts-only follow-up omitting context_id infers RequestContext.context_id."""
    from a2a.server.cluster.event_stream import TaskEventStream
    from a2a.server.cluster.work_queue import TaskWorker, WorkQueue

    seen_contexts: list[tuple[str | None, list[str]]] = []

    class _ContextCheckingAgent(AgentExecutor):
        async def execute(
            self, context: RequestContext, event_queue: EventQueue
        ) -> None:
            if context.current_task is None:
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
            await TaskUpdater(
                event_queue,
                str(context.task_id),
                context.context_id or '',
            ).complete()

        async def cancel(
            self, context: RequestContext, event_queue: EventQueue
        ) -> None:
            del context, event_queue

    store = InMemoryTaskStore()
    card = _user_artifacts_agent_card()
    context = ServerCallContext(protocol_version='1.1')

    if mode != 'forwarded':
        handler = DefaultRequestHandlerV2(
            agent_executor=_ContextCheckingAgent(),
            task_store=store,
            agent_card=card,
        )
        try:
            t1 = await handler.on_message_send(
                SendMessageRequest(
                    message=Message(
                        message_id='m1',
                        role=Role.ROLE_USER,
                        parts=[Part(text='start')],
                    )
                ),
                context,
            )
            assert isinstance(t1, Task)
            req = SendMessageRequest(
                artifact_updates=[
                    TaskArtifactUpdateEvent(
                        task_id=t1.id,
                        context_id='',
                        artifact=Artifact(
                            artifact_id='u1', parts=[Part(text='p1')]
                        ),
                    ),
                    TaskArtifactUpdateEvent(
                        task_id=t1.id,
                        context_id=t1.context_id,
                        artifact=Artifact(
                            artifact_id='u2', parts=[Part(text='p2')]
                        ),
                    ),
                ]
            )
            if mode == 'unary':
                res = await handler.on_message_send(req, context)
                assert isinstance(res, Task)
                assert res.context_id == t1.context_id
                assert res.status.state == TaskState.TASK_STATE_COMPLETED
            else:
                events = [
                    ev
                    async for ev in handler.on_message_send_stream(req, context)
                ]
                status_events = [
                    ev for ev in events if isinstance(ev, TaskStatusUpdateEvent)
                ]
                assert status_events
                assert all(
                    ev.context_id == t1.context_id for ev in status_events
                )
            assert seen_contexts == [
                (t1.context_id, [t1.context_id, t1.context_id])
            ]
        finally:
            await handler.aclose()
        return

    class _LogStream(TaskEventStream):
        def __init__(self) -> None:
            self._events: dict[str, list[VersionedEvent]] = {}
            self._conds: dict[str, asyncio.Condition] = {}

        def _cond(self, task_id: str) -> asyncio.Condition:
            return self._conds.setdefault(task_id, asyncio.Condition())

        async def publish(
            self,
            task_id: str,
            event: VersionedEvent,
            *,
            context: ServerCallContext | None = None,
        ) -> None:
            del context
            cond = self._cond(task_id)
            async with cond:
                self._events.setdefault(task_id, []).append(event)
                cond.notify_all()

        async def subscribe(
            self,
            task_id: str,
            *,
            after: TaskVersion,
            context: ServerCallContext | None = None,
        ):
            del context
            cond = self._cond(task_id)
            idx = 0
            while True:
                async with cond:
                    while idx >= len(self._events.get(task_id, ())):
                        await cond.wait()
                    batch = list(self._events[task_id][idx:])
                    idx += len(batch)
                for versioned in batch:
                    if versioned.version.is_after(after):
                        yield versioned

        async def destroy(self, task_id: str) -> None:
            self._events.pop(task_id, None)

    class _OwnerQueue(WorkQueue):
        def __init__(self) -> None:
            self.worker: TaskWorker | None = None

        def register(self, worker: TaskWorker) -> None:
            self.worker = worker

        async def submit(self, item: WorkItem) -> Admission:
            assert self.worker is not None
            return await self.worker.handle(item, LOCAL_CLAIM)

    class _ForwardingQueue(WorkQueue):
        def __init__(self, target: _OwnerQueue) -> None:
            self._target = target
            self._worker: TaskWorker | None = None

        def register(self, worker: TaskWorker) -> None:
            self.worker = worker

        async def submit(self, item: WorkItem) -> Admission:
            assert isinstance(item.request, SendMessageRequest)
            copy = SendMessageRequest()
            copy.ParseFromString(item.request.SerializeToString())
            forwarded = WorkItem(
                task_id=item.task_id,
                request=copy,
                call_context=item.call_context,
                streaming=item.streaming,
                forwarded=True,
            )
            assert self._target.worker is not None
            return await self._target.worker.handle(forwarded, LOCAL_CLAIM)

    event_stream = _LogStream()
    owner_queue = _OwnerQueue()
    forwarding_queue = _ForwardingQueue(owner_queue)
    owner = DefaultRequestHandlerV2(
        agent_executor=_ContextCheckingAgent(),
        task_store=store,
        agent_card=card,
        event_stream=event_stream,
        work_queue=owner_queue,
    )
    receiver = DefaultRequestHandlerV2(
        agent_executor=_ContextCheckingAgent(),
        task_store=store,
        agent_card=card,
        event_stream=event_stream,
        work_queue=forwarding_queue,
    )
    try:
        t1 = await owner.on_message_send(
            SendMessageRequest(
                message=Message(
                    message_id='m1',
                    role=Role.ROLE_USER,
                    parts=[Part(text='start')],
                )
            ),
            context,
        )
        assert isinstance(t1, Task)
        res = await receiver.on_message_send(
            SendMessageRequest(
                artifact_updates=[
                    TaskArtifactUpdateEvent(
                        task_id=t1.id,
                        context_id='',
                        artifact=Artifact(
                            artifact_id='u1', parts=[Part(text='p1')]
                        ),
                    )
                ]
            ),
            context,
        )
        assert isinstance(res, Task)
        assert res.status.state == TaskState.TASK_STATE_COMPLETED
        assert seen_contexts == [(t1.context_id, [t1.context_id])]
    finally:
        await receiver.aclose()
        await owner.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('case', 'expected_match'),
    [
        (
            'existing_task_wrong_task_id',
            'Artifact updates must name the task of an existing task, '
            'or omit task and context for a new task',
        ),
        (
            'existing_task_wrong_context_id',
            'Artifact updates must name context ',
        ),
        (
            'new_task_unexpected_task_id',
            'Artifact updates must name the task of an existing task, '
            'or omit task and context for a new task',
        ),
        (
            'new_task_unexpected_context_id',
            'Artifact updates must name the task of an existing task, '
            'or omit task and context for a new task',
        ),
        (
            'new_task_append_nonexistent',
            "append=True for nonexistent artifact_id='a1'",
        ),
    ],
)
async def test_client_artifact_update_validation_messages(
    case: str, expected_match: str
) -> None:
    """Validation errors distinguish ID mismatches from nonexistent new-task appends."""
    handler = DefaultRequestHandlerV2(
        agent_executor=_InterruptingAgent(),
        task_store=InMemoryTaskStore(),
        agent_card=_user_artifacts_agent_card(),
    )
    context = create_server_call_context()
    try:
        message = Message(
            message_id='m1', role=Role.ROLE_USER, parts=[Part(text='hi')]
        )
        update = TaskArtifactUpdateEvent(
            artifact=Artifact(artifact_id='a1', parts=[Part(text='draft')])
        )
        if case == 'existing_task_wrong_task_id':
            message.task_id = 'task-1'
            update.task_id = 'task-2'
        elif case == 'existing_task_wrong_context_id':
            task = await _send(handler, 'start')
            message.task_id = task.id
            message.context_id = task.context_id
            update.task_id = task.id
            update.context_id = 'other-ctx'
        elif case == 'new_task_unexpected_task_id':
            update.task_id = 'task-1'
        elif case == 'new_task_unexpected_context_id':
            message.context_id = 'ctx-1'
            update.context_id = 'ctx-2'
        elif case == 'new_task_append_nonexistent':
            update.append = True
        request = SendMessageRequest(
            message=message,
            artifact_updates=[update],
        )
        with pytest.raises(InvalidParamsError, match=expected_match):
            await handler.on_message_send(request, context)
    finally:
        await handler.aclose()


class _ScriptedLiveAgent(AgentExecutor):
    """Configurable live-input executor for joined-send tests."""

    def __init__(self, *, live: bool = True) -> None:
        self._live = live
        self.executions: list[str] = []
        self.inputs_read: list[str] = []
        self.input_artifacts: list[list[str]] = []
        self.turn_artifacts: list[tuple[list[str], list[str]]] = []
        self.turn_started = asyncio.Event()
        self.read_gate = asyncio.Event()
        self.finish_gate = asyncio.Event()
        self.pre_take_interrupted = asyncio.Event()
        self.post_take_interrupted = asyncio.Event()
        self.input_received = asyncio.Event()
        self.emit_pre_take_interrupt = False
        self.emit_post_take_interrupt = False
        self.emit_post_take_artifact = False
        self.read_count = 0
        self.read_until_text: str | None = None
        self.complete_on_turn: int | None = None
        self.fail_after_read = False
        self.leave_working_on_turn: int | None = None

    @property
    def supports_live_input(self) -> bool:
        return self._live

    async def execute(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        text = context.get_user_input()
        self.executions.append(text)
        turn = len(self.executions)
        task = context.current_task
        if task is None:
            assert context.message is not None
            task = new_task_from_user_message(context.message)
            await event_queue.enqueue_event(task)
        self.turn_artifacts.append(
            (
                [u.artifact.artifact_id for u in context.artifact_updates],
                [a.artifact_id for a in task.artifacts],
            )
        )
        updater = TaskUpdater(event_queue, task.id, task.context_id)
        await updater.start_work()
        self.turn_started.set()

        if turn == 1:
            if self.emit_pre_take_interrupt:
                await self.read_gate.wait()
                await updater.requires_input()
                self.pre_take_interrupted.set()
            if self.read_until_text is not None:
                await self.read_gate.wait()
                async for item in context.inputs:
                    got = item.message.parts[0].text if item.message else ''
                    self.inputs_read.append(got)
                    self.input_artifacts.append(
                        [u.artifact.artifact_id for u in item.artifact_updates]
                    )
                    self.input_received.set()
                    if got == self.read_until_text:
                        break
            elif self.read_count > 0:
                await self.read_gate.wait()
                async for item in context.inputs:
                    got = item.message.parts[0].text if item.message else ''
                    self.inputs_read.append(got)
                    self.input_artifacts.append(
                        [u.artifact.artifact_id for u in item.artifact_updates]
                    )
                    self.input_received.set()
                    if len(self.inputs_read) >= self.read_count:
                        break
                if self.fail_after_read:
                    raise RuntimeError('agent boom after taking input')
                if self.emit_post_take_interrupt:
                    await updater.start_work()
                    if self.emit_post_take_artifact:
                        await updater.add_artifact(
                            [Part(text='post')], artifact_id='post-art'
                        )
                    await updater.requires_input()
                    self.post_take_interrupted.set()
        await self.finish_gate.wait()

        if self.leave_working_on_turn == turn:
            return
        if self.complete_on_turn == turn:
            await updater.complete()
        else:
            await updater.requires_input()

    async def cancel(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        del context, event_queue


def _live_send_request(
    text: str,
    task: Task | None = None,
    *,
    return_immediately: bool = False,
    message_id: str | None = None,
    history_length: int | None = None,
    if_generation_match: int | None = None,
) -> SendMessageRequest:
    config = SendMessageConfiguration(return_immediately=return_immediately)
    if history_length is not None:
        config.history_length = history_length
    if if_generation_match is not None:
        config.if_generation_match = if_generation_match
    return SendMessageRequest(
        message=Message(
            role=Role.ROLE_USER,
            message_id=message_id or str(uuid.uuid4()),
            parts=[Part(text=text)],
            task_id=task.id if task else '',
            context_id=task.context_id if task else '',
        ),
        configuration=config,
    )


async def _start_running_turn(
    handler: DefaultRequestHandlerV2,
    agent: _ScriptedLiveAgent,
    context: ServerCallContext,
    initial_text: str = 'init',
) -> Task:
    first = await handler.on_message_send(
        _live_send_request(initial_text, return_immediately=True), context
    )
    assert isinstance(first, Task)
    await asyncio.wait_for(agent.turn_started.wait(), timeout=5)
    return first


@pytest.mark.asyncio
async def test_joined_send_return_immediately_delivers_to_running_turn() -> (
    None
):
    """Unary returnImmediately delivers to context.inputs of the running turn."""
    agent = _ScriptedLiveAgent(live=True)
    agent.read_count = 1
    agent.complete_on_turn = 1
    handler = DefaultRequestHandlerV2(
        agent_executor=agent,
        task_store=InMemoryTaskStore(),
        agent_card=create_default_agent_card(),
    )
    context = create_server_call_context()
    try:
        task = await _start_running_turn(handler, agent, context)

        # Answer arrives while turn 1 is still running (read_gate & finish_gate unset).
        joined = await asyncio.wait_for(
            handler.on_message_send(
                _live_send_request(
                    'live-msg',
                    task,
                    return_immediately=True,
                    history_length=2,
                ),
                context,
            ),
            timeout=5,
        )
        assert isinstance(joined, Task)
        assert [m.parts[0].text for m in joined.history] == [
            'init',
            'live-msg',
        ]
        assert not agent.finish_gate.is_set()

        agent.read_gate.set()
        await asyncio.wait_for(agent.input_received.wait(), timeout=5)
        agent.finish_gate.set()
        assert await _wait_for_release(handler, task.id)

        assert agent.executions == ['init']
        assert agent.inputs_read == ['live-msg']
    finally:
        agent.read_gate.set()
        agent.finish_gate.set()
        await handler.aclose()


@pytest.mark.asyncio
async def test_joined_send_blocking_waits_for_post_take_interrupted_or_terminal() -> (
    None
):
    """Blocking joined send answers on post-take INPUT_REQUIRED while the turn still runs, including on 1.1."""
    agent = _ScriptedLiveAgent(live=True)
    agent.emit_pre_take_interrupt = True
    agent.emit_post_take_interrupt = True
    agent.emit_post_take_artifact = True
    agent.read_count = 1
    store = InMemoryTaskStore()
    handler = DefaultRequestHandlerV2(
        agent_executor=agent,
        task_store=store,
        agent_card=create_default_agent_card(),
    )
    context = create_server_call_context()
    try:
        task = await _start_running_turn(handler, agent, context)
        blocking = asyncio.create_task(
            handler.on_message_send(
                _live_send_request('mid-turn', task, history_length=1),
                ServerCallContext(protocol_version='1.1'),
            )
        )
        with handler._change_notifier.watch(task.id) as changed:
            while True:
                changed.clear()
                stored = await store.get(task.id, context)
                if stored is not None and any(
                    m.parts[0].text == 'mid-turn' for m in stored.history
                ):
                    break
                await asyncio.wait_for(changed.wait(), timeout=5)

        agent.read_gate.set()
        result = await asyncio.wait_for(blocking, timeout=5)
        assert isinstance(result, Task)
        assert result.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
        assert [m.parts[0].text for m in result.history] == ['mid-turn']
        assert [a.artifact_id for a in result.artifacts] == ['post-art']
        assert not agent.finish_gate.is_set()
        assert agent.executions == ['init']
        assert agent.inputs_read == ['mid-turn']
    finally:
        agent.read_gate.set()
        agent.finish_gate.set()
        await handler.aclose()


@pytest.mark.asyncio
async def test_joined_send_blocking_returns_failed_task_when_turn_raises() -> (
    None
):
    """A turn failing after taking joined input surfaces as FAILED task, not an exception."""
    agent = _ScriptedLiveAgent(live=True)
    agent.read_count = 1
    agent.fail_after_read = True
    handler = DefaultRequestHandlerV2(
        agent_executor=agent,
        task_store=InMemoryTaskStore(),
        agent_card=create_default_agent_card(),
    )
    context = create_server_call_context()
    try:
        task = await _start_running_turn(handler, agent, context)
        agent.read_gate.set()
        result = await asyncio.wait_for(
            handler.on_message_send(_live_send_request('boom', task), context),
            timeout=5,
        )
        assert isinstance(result, Task)
        assert result.status.state == TaskState.TASK_STATE_FAILED
        assert agent.executions == ['init']
        assert agent.inputs_read == ['boom']
    finally:
        agent.read_gate.set()
        agent.finish_gate.set()
        await handler.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('version', 'is_1_1'),
    [
        pytest.param('1.0', False, id='1.0'),
        pytest.param('1.1', True, id='1.1'),
    ],
)
async def test_joined_send_streaming_framing_and_completion_rules(
    version: str, is_1_1: bool
) -> None:
    """Streaming joined send opens with shaped Task, filters message updates and stream end by caller version."""
    agent = _ScriptedLiveAgent(live=True)
    agent.emit_post_take_interrupt = True
    agent.read_count = 1
    agent.leave_working_on_turn = 1
    agent.complete_on_turn = 2
    handler = _interrupting_handler(agent)
    context = create_server_call_context()
    reader: _StreamReader | None = None
    try:
        task = await _start_running_turn(handler, agent, context)
        stream = handler.on_message_send_stream(
            _live_send_request('stream-in', task, history_length=1),
            ServerCallContext(protocol_version=version),
        )
        first = await asyncio.wait_for(anext(stream), timeout=5)
        assert isinstance(first, Task)
        assert [m.parts[0].text for m in first.history] == ['stream-in']

        # A concurrent second input emits TaskMessageUpdateEvent, which
        # reaches the joined stream only on declared A2A 1.1+, and is left
        # unread by turn 1 so it drives turn 2 to COMPLETED.
        second = await asyncio.wait_for(
            handler.on_message_send(
                _live_send_request('other-in', task, return_immediately=True),
                context,
            ),
            timeout=5,
        )
        assert isinstance(second, Task)

        reader = _StreamReader(stream)
        agent.read_gate.set()

        if is_1_1:
            await asyncio.wait_for(
                agent.post_take_interrupted.wait(), timeout=5
            )
            await reader.until_state(TaskState.TASK_STATE_INPUT_REQUIRED)
            assert await reader.stays_open()
            assert not agent.finish_gate.is_set()
            agent.finish_gate.set()

        rest = await reader.end()
        if not is_1_1:
            assert not agent.finish_gate.is_set()
        updates = [
            e.message.parts[0].text
            for e in rest
            if isinstance(e, TaskMessageUpdateEvent)
        ]
        states = [
            e.status.state for e in rest if isinstance(e, TaskStatusUpdateEvent)
        ]
        assert updates == (['other-in'] if is_1_1 else [])
        expected_states = [
            TaskState.TASK_STATE_WORKING,
            TaskState.TASK_STATE_INPUT_REQUIRED,
        ]
        if is_1_1:
            expected_states.extend(
                [TaskState.TASK_STATE_WORKING, TaskState.TASK_STATE_COMPLETED]
            )
        assert states == expected_states
        assert agent.executions == (
            ['init', 'other-in'] if is_1_1 else ['init']
        )
        assert agent.inputs_read == ['stream-in']
    finally:
        agent.read_gate.set()
        agent.finish_gate.set()
        if reader is not None:
            await reader.close()
        await handler.aclose()


@pytest.mark.asyncio
async def test_non_live_executor_queues_second_turn_guard() -> None:
    """Guard: without supports_live_input, sends during a running turn queue turn 2."""
    agent = _ScriptedLiveAgent(live=False)
    agent.complete_on_turn = 2
    handler = _interrupting_handler(agent)
    context = create_server_call_context()
    try:
        task = await _start_running_turn(handler, agent, context)
        call = asyncio.create_task(
            handler.on_message_send(_live_send_request('second', task), context)
        )
        await _wait_for_queued_turns(handler, task.id, 2)
        agent.finish_gate.set()
        ans = await asyncio.wait_for(call, timeout=5)
        assert isinstance(ans, Task)
        assert ans.status.state == TaskState.TASK_STATE_COMPLETED
        assert agent.executions == ['init', 'second']
        assert agent.inputs_read == []
    finally:
        agent.finish_gate.set()
        await handler.aclose()


@pytest.mark.asyncio
async def test_live_executor_no_running_turn_starts_new_turn_guard() -> None:
    """Guard: live executor with no running turn starts a new execute() on send."""
    agent = _ScriptedLiveAgent(live=True)
    agent.complete_on_turn = 2
    agent.finish_gate.set()
    handler = _interrupting_handler(agent)
    context = create_server_call_context()
    try:
        first = await handler.on_message_send(
            _live_send_request('turn-1'), context
        )
        assert isinstance(first, Task)
        assert first.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
        assert await _wait_for_release(handler, first.id)

        # returnImmediately with no running turn waits for turn 2's first event (WORKING).
        agent.finish_gate.clear()
        second = await asyncio.wait_for(
            handler.on_message_send(
                _live_send_request('turn-2', first, return_immediately=True),
                context,
            ),
            timeout=5,
        )
        assert isinstance(second, Task)
        assert second.status.state == TaskState.TASK_STATE_WORKING
        assert agent.executions == ['turn-1', 'turn-2']

        agent.finish_gate.set()
        assert await _wait_for_release(handler, first.id)
    finally:
        agent.finish_gate.set()
        await handler.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize('streaming', [False, True])
async def test_joined_send_declines_map_to_errors_without_saving(
    streaming: bool,
) -> None:
    """Declines map via error_for_stream_error; nothing is saved and the agent sees nothing."""
    agent = _ScriptedLiveAgent(live=True)
    store = InMemoryTaskStore()
    handler = DefaultRequestHandlerV2(
        agent_executor=agent,
        task_store=store,
        agent_card=create_default_agent_card(),
    )
    context = create_server_call_context()

    async def invoke(request: SendMessageRequest) -> None:
        async def _run() -> None:
            if streaming:
                stream = handler.on_message_send_stream(request, context)
                async with contextlib.aclosing(stream):
                    async for _ in stream:
                        pass
            else:
                await handler.on_message_send(request, context)

        await asyncio.wait_for(_run(), timeout=5)

    try:
        task = await _start_running_turn(handler, agent, context)
        stored = await store.get(task.id, context)
        assert stored is not None

        # 1. Stale if_generation_match -> TaskGenerationMismatchError with data.
        with pytest.raises(TaskGenerationMismatchError) as gen_exc:
            await invoke(
                _live_send_request(
                    'bad-gen',
                    task,
                    if_generation_match=stored.generation + 5,
                )
            )
        assert gen_exc.value.data == {
            'taskId': task.id,
            'expectedGeneration': str(stored.generation + 5),
            'currentGeneration': str(stored.generation),
        }

        # 2. Full inbox -> UnavailableError.
        with (
            patch(
                'a2a.server.agent_execution._live_inbox._MAX_UNREAD_INPUTS', 0
            ),
            pytest.raises(UnavailableError),
        ):
            await invoke(_live_send_request('overflow', task))

        agent.finish_gate.set()
        assert await _wait_for_release(handler, task.id)
        after = await store.get(task.id, context)
        assert after is not None
        assert [m.parts[0].text for m in after.history] == ['init']
        assert agent.executions == ['init']
    finally:
        agent.finish_gate.set()
        await handler.aclose()


@pytest.mark.asyncio
async def test_joined_send_terminal_race_in_consumer_raises_unsupported() -> (
    None
):
    """If the task becomes terminal after admission, joined send raises UnsupportedOperationError."""
    agent = _ScriptedLiveAgent(live=True)
    agent.complete_on_turn = 1
    store = InMemoryTaskStore()
    handler = DefaultRequestHandlerV2(
        agent_executor=agent,
        task_store=store,
        agent_card=create_default_agent_card(),
    )
    context = create_server_call_context()
    try:
        task = await _start_running_turn(handler, agent, context)
        active = await handler._active_task_registry.get(task.id)
        assert active is not None

        completed_enqueued = asyncio.Event()
        input_admitted = asyncio.Event()
        real_enqueue = active._event_queue_agent.enqueue_event
        real_admit = active.admit_input

        async def _spy_enqueue(event: Any) -> None:
            await real_enqueue(event)
            if (
                isinstance(event, TaskStatusUpdateEvent)
                and event.status.state == TaskState.TASK_STATE_COMPLETED
            ):
                completed_enqueued.set()

        async def _spy_admit(queued: Any) -> Any:
            result = await real_admit(queued)
            input_admitted.set()
            return result

        active._event_queue_agent.enqueue_event = _spy_enqueue  # type: ignore[method-assign]
        active.admit_input = _spy_admit  # type: ignore[method-assign]

        # Hold _write_lock while turn 1 enqueues COMPLETED, then admit the joined
        # send so _ClientMessage lands behind COMPLETED in _event_queue_agent.
        async with active._write_lock:
            agent.finish_gate.set()
            await asyncio.wait_for(completed_enqueued.wait(), timeout=5)
            call = asyncio.create_task(
                handler.on_message_send(
                    _live_send_request('raced', task), context
                )
            )
            await asyncio.wait_for(input_admitted.wait(), timeout=5)

        with pytest.raises(UnsupportedOperationError):
            await asyncio.wait_for(call, timeout=5)

        stored = await store.get(task.id, context)
        assert stored is not None
        assert [m.parts[0].text for m in stored.history] == ['init']
        assert agent.inputs_read == []
    finally:
        agent.finish_gate.set()
        await handler.aclose()


@pytest.mark.asyncio
async def test_joined_send_ordering_in_running_turn() -> None:
    """Two joined sends to a running turn arrive in submit order."""
    agent = _ScriptedLiveAgent(live=True)
    agent.read_count = 2
    agent.complete_on_turn = 1
    handler = DefaultRequestHandlerV2(
        agent_executor=agent,
        task_store=InMemoryTaskStore(),
        agent_card=create_default_agent_card(),
    )
    context = create_server_call_context()
    try:
        task = await _start_running_turn(handler, agent, context)
        r1 = await asyncio.wait_for(
            handler.on_message_send(
                _live_send_request('first', task, return_immediately=True),
                context,
            ),
            timeout=5,
        )
        r2 = await asyncio.wait_for(
            handler.on_message_send(
                _live_send_request('second', task, return_immediately=True),
                context,
            ),
            timeout=5,
        )
        assert isinstance(r1, Task)
        assert isinstance(r2, Task)
        agent.read_gate.set()
        agent.finish_gate.set()
        assert await _wait_for_release(handler, task.id)

        assert agent.executions == ['init']
        assert agent.inputs_read == ['first', 'second']
        assert [m.parts[0].text for m in r2.history] == [
            'init',
            'first',
            'second',
        ]
    finally:
        agent.read_gate.set()
        agent.finish_gate.set()
        await handler.aclose()


@pytest.mark.asyncio
async def test_joined_send_ordering_when_earlier_input_unsaved_at_turn_end() -> (
    None
):
    """An unsaved admitted input keeps delivers_input_live True so a later send cannot overtake it."""
    agent = _ScriptedLiveAgent(live=True)
    agent.complete_on_turn = 3
    handler = _interrupting_handler(agent)
    context = create_server_call_context()
    completed_enqueued = asyncio.Event()
    holding_interrupted = asyncio.Event()
    release_interrupted = asyncio.Event()
    holding_first = asyncio.Event()
    release_first = asyncio.Event()
    try:
        task = await _start_running_turn(handler, agent, context)
        active = await handler._active_task_registry.get(task.id)
        assert active is not None

        admitted = {'first': asyncio.Event(), 'second': asyncio.Event()}
        admitted_texts: list[str] = []
        real_enqueue = active._event_queue_agent.enqueue_event
        real_admit = active.admit_input
        real_process_event = EventConsumer._process_event

        async def _spy_enqueue(event: Any) -> None:
            await real_enqueue(event)
            if type(event).__name__ == '_RequestCompleted':
                completed_enqueued.set()

        async def _spy_process_event(
            consumer: EventConsumer, event: Any
        ) -> None:
            if consumer.active_task is active:
                if (
                    isinstance(event, TaskStatusUpdateEvent)
                    and event.status.state
                    == TaskState.TASK_STATE_INPUT_REQUIRED
                    and not holding_interrupted.is_set()
                ):
                    holding_interrupted.set()
                    await release_interrupted.wait()
                elif (
                    type(event).__name__ == '_ClientMessage'
                    and event.update.message.parts[0].text == 'first'
                ):
                    holding_first.set()
                    await release_first.wait()
            await real_process_event(consumer, event)

        async def _spy_admit(queued: Any) -> Any:
            res = await real_admit(queued)
            text = queued.input.message.parts[0].text
            admitted_texts.append(text)
            if text in admitted:
                admitted[text].set()
            return res

        with (
            patch.object(
                active._event_queue_agent, 'enqueue_event', _spy_enqueue
            ),
            patch.object(active, 'admit_input', _spy_admit),
            patch.object(EventConsumer, '_process_event', _spy_process_event),
        ):
            # Turn 1 emits INPUT_REQUIRED and queues _RequestCompleted; consumer pauses on INPUT_REQUIRED.
            agent.finish_gate.set()
            await asyncio.wait_for(
                asyncio.gather(
                    holding_interrupted.wait(), completed_enqueued.wait()
                ),
                timeout=5,
            )

            # Admit 'first' strictly after _RequestCompleted while turn 1 is still active.
            first_call = asyncio.create_task(
                handler.on_message_send(
                    _live_send_request('first', task, return_immediately=True),
                    context,
                )
            )
            await asyncio.wait_for(admitted['first'].wait(), timeout=5)

            # Let consumer finish INPUT_REQUIRED and _RequestCompleted, then pause before saving 'first'.
            release_interrupted.set()
            await asyncio.wait_for(holding_first.wait(), timeout=5)

            # Turn 1 has ended, yet 'first' is still unsaved.
            assert not active.has_active_turn
            assert active.delivers_input_live

            # 'second' must still take the live path so it cannot overtake 'first'.
            second_call = asyncio.create_task(
                handler.on_message_send(
                    _live_send_request('second', task), context
                )
            )
            await asyncio.wait_for(admitted['second'].wait(), timeout=5)
            release_first.set()

            r1, r2 = await asyncio.wait_for(
                asyncio.gather(first_call, second_call), timeout=5
            )
        assert isinstance(r1, Task)
        assert isinstance(r2, Task)
        assert admitted_texts == ['first', 'second']
        assert [m.parts[0].text for m in r2.history] == [
            'init',
            'first',
            'second',
        ]
        assert agent.executions == ['init', 'first', 'second']
    finally:
        agent.finish_gate.set()
        release_interrupted.set()
        release_first.set()
        await handler.aclose()


@pytest.mark.asyncio
async def test_joined_send_duplicate_message_id_is_idempotent() -> None:
    """Duplicate message_id returns the task, saves nothing, delivers nothing, and ends."""
    agent = _ScriptedLiveAgent(live=True)
    agent.read_until_text = 'stop'
    agent.complete_on_turn = 1
    store = InMemoryTaskStore()
    handler = DefaultRequestHandlerV2(
        agent_executor=agent,
        task_store=store,
        agent_card=create_default_agent_card(),
    )
    context = create_server_call_context()
    try:
        task = await _start_running_turn(handler, agent, context)
        existing_id = task.history[0].message_id

        # Unary returnImmediately and blocking (1.1) return immediately while turn 1 runs.
        for return_immediately, unary_ctx in (
            (True, context),
            (False, ServerCallContext(protocol_version='1.1')),
        ):
            dup = await asyncio.wait_for(
                handler.on_message_send(
                    _live_send_request(
                        'dup',
                        task,
                        return_immediately=return_immediately,
                        message_id=existing_id,
                    ),
                    unary_ctx,
                ),
                timeout=5,
            )
            assert isinstance(dup, Task)
            assert [m.message_id for m in dup.history] == [existing_id]

        # Streaming on 1.0 yields opening Task and ends immediately while turn 1 runs.
        stream = handler.on_message_send_stream(
            _live_send_request('dup-stream', task, message_id=existing_id),
            ServerCallContext(protocol_version='1.0'),
        )
        async with contextlib.aclosing(stream):
            stream_events = await asyncio.wait_for(_collect(stream), timeout=5)
        assert len(stream_events) == 1
        assert isinstance(stream_events[0], Task)
        assert [m.message_id for m in stream_events[0].history] == [existing_id]

        # Complete turn 1 and confirm the agent never saw any duplicate.
        agent.read_gate.set()
        agent.finish_gate.set()
        await handler.on_message_send(_live_send_request('stop', task), context)
        assert await _wait_for_release(handler, task.id)
        assert agent.inputs_read == ['stop']
        stored = await store.get(task.id, context)
        assert stored is not None
        assert [m.message_id for m in stored.history].count(existing_id) == 1
    finally:
        agent.read_gate.set()
        agent.finish_gate.set()
        await handler.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(10)
async def test_joined_send_message_updates_follow_caller_context_not_builder() -> (
    None
):
    """A custom request context builder does not change message updates on a joined stream."""
    agent = _ScriptedLiveAgent(live=True)
    agent.read_count = 1
    agent.complete_on_turn = 1
    handler = DefaultRequestHandlerV2(
        agent_executor=agent,
        task_store=InMemoryTaskStore(),
        agent_card=create_default_agent_card(),
        request_context_builder=_RebuildingContextBuilder(_four_fields),
    )
    context = create_server_call_context()
    try:
        task = await _start_running_turn(handler, agent, context)
        stream = handler.on_message_send_stream(
            _live_send_request('stream-in', task),
            ServerCallContext(protocol_version='1.1'),
        )
        async with contextlib.aclosing(stream):
            assert isinstance(
                await asyncio.wait_for(anext(stream), timeout=5), Task
            )
            second = await asyncio.wait_for(
                handler.on_message_send(
                    _live_send_request(
                        'other-in', task, return_immediately=True
                    ),
                    context,
                ),
                timeout=5,
            )
            assert isinstance(second, Task)
            agent.read_gate.set()
            agent.finish_gate.set()
            rest = [event async for event in stream]

        updates = [
            e.message.parts[0].text
            for e in rest
            if isinstance(e, TaskMessageUpdateEvent)
        ]
        assert updates == ['other-in']
    finally:
        agent.read_gate.set()
        agent.finish_gate.set()
        await handler.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    'with_message',
    [
        pytest.param(True, id='message_and_artifacts'),
        pytest.param(False, id='artifacts_only'),
    ],
)
@pytest.mark.parametrize('mode', ['return_immediately', 'blocking', 'stream'])
async def test_send_with_artifact_updates_joins_running_turn(
    with_message: bool, mode: str
) -> None:
    """Sends carrying `artifact_updates` (with or without a message) join a running live-input turn."""
    agent = _ScriptedLiveAgent(live=True)
    agent.read_until_text = 'stop'
    agent.complete_on_turn = 1
    store = InMemoryTaskStore()
    handler = DefaultRequestHandlerV2(
        agent_executor=agent,
        task_store=store,
        agent_card=_user_artifacts_agent_card(),
    )
    context = ServerCallContext(protocol_version='1.1')
    try:
        task = await _start_running_turn(handler, agent, context)
        agent.read_gate.set()
        agent.finish_gate.set()

        # Guard: a plain send without artifact_updates joins turn 1.
        plain = await asyncio.wait_for(
            handler.on_message_send(
                _live_send_request('plain', task, return_immediately=True),
                context,
            ),
            timeout=5,
        )
        assert isinstance(plain, Task)
        await asyncio.wait_for(agent.input_received.wait(), timeout=5)
        agent.input_received.clear()
        assert agent.executions == ['init']
        assert agent.inputs_read == ['plain']

        update = TaskArtifactUpdateEvent(
            task_id=task.id,
            context_id=task.context_id,
            artifact=Artifact(
                artifact_id='client-art', parts=[Part(text='draft')]
            ),
        )
        if with_message:
            req = _live_send_request(
                'with-art',
                task,
                return_immediately=(mode == 'return_immediately'),
            )
            req.artifact_updates.append(update)
        else:
            req = SendMessageRequest(
                artifact_updates=[update],
                configuration=SendMessageConfiguration(
                    return_immediately=(mode == 'return_immediately')
                ),
            )

        if mode == 'return_immediately':
            ans = await asyncio.wait_for(
                handler.on_message_send(req, context), timeout=5
            )
            assert isinstance(ans, Task)
            assert [a.artifact_id for a in ans.artifacts] == ['client-art']
            assert ans.artifacts[0].role == Role.ROLE_USER
            assert [p.text for p in ans.artifacts[0].parts] == ['draft']
            expected_history = (
                ['init', 'plain', 'with-art']
                if with_message
                else ['init', 'plain']
            )
            assert [m.parts[0].text for m in ans.history] == expected_history
            await asyncio.wait_for(agent.input_received.wait(), timeout=5)
            await asyncio.wait_for(
                handler.on_message_send(
                    _live_send_request('stop', task, return_immediately=True),
                    context,
                ),
                timeout=5,
            )
            assert await _wait_for_release(handler, task.id)
        else:
            if mode == 'blocking':
                call: asyncio.Task[Any] = asyncio.create_task(
                    handler.on_message_send(req, context)
                )
            else:
                stream = handler.on_message_send_stream(req, context)

                async def _drain_stream() -> list[Event]:
                    async with contextlib.aclosing(stream):
                        return [e async for e in stream]

                call = asyncio.create_task(_drain_stream())

            # Wait until turn 1 reads the joined artifact update on context.inputs.
            await asyncio.wait_for(agent.input_received.wait(), timeout=5)

            await asyncio.wait_for(
                handler.on_message_send(
                    _live_send_request('stop', task, return_immediately=True),
                    context,
                ),
                timeout=5,
            )
            result = await asyncio.wait_for(call, timeout=5)
            if mode == 'blocking':
                assert isinstance(result, Task)
                assert result.status.state == TaskState.TASK_STATE_COMPLETED
                assert [a.artifact_id for a in result.artifacts] == [
                    'client-art'
                ]
            else:
                assert isinstance(result[0], Task)
                assert [a.artifact_id for a in result[0].artifacts] == [
                    'client-art'
                ]
                assert not any(
                    isinstance(e, TaskArtifactUpdateEvent)
                    and e.artifact.artifact_id == 'client-art'
                    for e in result[1:]
                )
                assert isinstance(result[-1], TaskStatusUpdateEvent)
                assert result[-1].status.state == TaskState.TASK_STATE_COMPLETED

        final = await store.get(task.id, context)
        assert final is not None
        assert [a.artifact_id for a in final.artifacts] == ['client-art']
        assert final.artifacts[0].role == Role.ROLE_USER
        assert [p.text for p in final.artifacts[0].parts] == ['draft']

        # Joined turn 1 directly: no second turn started; turn 1 received the
        # updates on context.inputs and saved them once.
        assert agent.executions == ['init']
        assert agent.inputs_read == [
            'plain',
            'with-art' if with_message else '',
            'stop',
        ]
        assert agent.input_artifacts == [[], ['client-art'], []]
    finally:
        agent.read_gate.set()
        agent.finish_gate.set()
        await handler.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    ('version', 'is_1_1'),
    [
        pytest.param('1.0', False, id='1.0'),
        pytest.param(None, False, id='undeclared'),
        pytest.param('1.1', True, id='1.1'),
    ],
)
async def test_artifacts_only_joined_stream_framing_and_end_rules(
    version: str | None, is_1_1: bool
) -> None:
    """Artifacts-only joined stream uses _InputTaken, emits artifact updates to all versions, and follows version end/message-update rules."""
    agent = _ScriptedLiveAgent(live=True)
    agent.emit_pre_take_interrupt = True
    agent.emit_post_take_interrupt = True
    agent.read_count = 1
    agent.leave_working_on_turn = 1
    agent.complete_on_turn = 2
    handler = DefaultRequestHandlerV2(
        agent_executor=agent,
        task_store=InMemoryTaskStore(),
        agent_card=_user_artifacts_agent_card(),
    )
    context = ServerCallContext(protocol_version='1.1')
    caller_context = (
        ServerCallContext(protocol_version=version)
        if version is not None
        else ServerCallContext()
    )
    reader: _StreamReader | None = None
    try:
        task = await _start_running_turn(handler, agent, context)
        art_req = SendMessageRequest(
            artifact_updates=[
                TaskArtifactUpdateEvent(
                    task_id=task.id,
                    artifact=Artifact(
                        artifact_id='own-art', parts=[Part(text='mine')]
                    ),
                )
            ]
        )
        stream = handler.on_message_send_stream(art_req, caller_context)
        first = await asyncio.wait_for(anext(stream), timeout=5)
        assert isinstance(first, Task)
        assert [(a.artifact_id, a.role) for a in first.artifacts] == [
            ('own-art', Role.ROLE_USER)
        ]

        # Concurrent artifacts-only input (reaches BOTH 1.0 and 1.1) and
        # concurrent message input (reaches ONLY 1.1; drives turn 2).
        other_art = await asyncio.wait_for(
            handler.on_message_send(
                SendMessageRequest(
                    artifact_updates=[
                        TaskArtifactUpdateEvent(
                            task_id=task.id,
                            artifact=Artifact(
                                artifact_id='other-art',
                                parts=[Part(text='peer')],
                            ),
                        )
                    ],
                    configuration=SendMessageConfiguration(
                        return_immediately=True
                    ),
                ),
                context,
            ),
            timeout=5,
        )
        assert isinstance(other_art, Task)
        other_msg = await asyncio.wait_for(
            handler.on_message_send(
                _live_send_request('other-msg', task, return_immediately=True),
                context,
            ),
            timeout=5,
        )
        assert isinstance(other_msg, Task)

        reader = _StreamReader(stream)
        agent.read_gate.set()

        if not is_1_1:
            rest = await reader.end()
            assert [
                e.artifact.artifact_id
                for e in rest
                if isinstance(e, TaskArtifactUpdateEvent)
            ] == ['other-art']
            assert not any(isinstance(e, TaskMessageUpdateEvent) for e in rest)
            states = [
                e.status.state
                for e in rest
                if isinstance(e, TaskStatusUpdateEvent)
            ]
            assert states == [
                TaskState.TASK_STATE_INPUT_REQUIRED,
                TaskState.TASK_STATE_WORKING,
                TaskState.TASK_STATE_INPUT_REQUIRED,
            ]
            assert not agent.finish_gate.is_set()
        else:
            await asyncio.wait_for(
                agent.post_take_interrupted.wait(), timeout=5
            )
            await reader.until(
                lambda evs: (
                    sum(
                        isinstance(e, TaskStatusUpdateEvent)
                        and e.status.state
                        == TaskState.TASK_STATE_INPUT_REQUIRED
                        for e in evs
                    )
                    >= 2
                )
            )
            assert await reader.stays_open()
            agent.finish_gate.set()
            rest = await reader.end()
            assert [
                e.artifact.artifact_id
                for e in rest
                if isinstance(e, TaskArtifactUpdateEvent)
            ] == ['other-art']
            assert [
                e.message.parts[0].text
                for e in rest
                if isinstance(e, TaskMessageUpdateEvent)
            ] == ['other-msg']
            assert isinstance(rest[-1], TaskStatusUpdateEvent)
            assert rest[-1].status.state == TaskState.TASK_STATE_COMPLETED

        assert agent.inputs_read == ['']
        assert agent.input_artifacts == [['own-art']]
    finally:
        agent.read_gate.set()
        agent.finish_gate.set()
        if reader is not None:
            await reader.close()
        await handler.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    ('mode', 'version'),
    [
        pytest.param('return_immediately', '1.1', id='unary_immediate_1_1'),
        pytest.param('blocking', '1.1', id='unary_blocking_1_1'),
        pytest.param('stream', '1.0', id='stream_1_0'),
        pytest.param('stream', '1.1', id='stream_1_1'),
    ],
)
@pytest.mark.parametrize('cause', ['exhausted', 'terminal'])
async def test_joined_send_partial_save_matches_ordinary_path(
    mode: str, version: str, cause: str
) -> None:
    """Partial save of a joined input ends immediately for every mode and caller version, matching `_partial_save_admission`."""
    from tests.server._faulty_store import FaultInjectingVersionedStore

    agent = _ScriptedLiveAgent(live=True)
    agent.read_until_text = 'stop'
    agent.complete_on_turn = 1
    store = FaultInjectingVersionedStore()
    handler = DefaultRequestHandlerV2(
        agent_executor=agent,
        task_store=store,
        agent_card=_user_artifacts_agent_card(),
    )
    setup_ctx = ServerCallContext(protocol_version='1.1')
    caller_ctx = ServerCallContext(protocol_version=version)
    try:
        task = await _start_running_turn(handler, agent, setup_ctx)
        agent.read_gate.set()
        agent.finish_gate.set()

        if cause == 'exhausted':
            store.always_fail_artifacts = {'lost-art'}
        else:

            async def _cancel_in_store() -> None:
                stored = await store.get(task.id, setup_ctx)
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
                    context=setup_ctx,
                )

            art_call = store.calls + 2
            store.fail_on_calls = {art_call}
            store.on_fail = {art_call: _cancel_in_store}

        req = _live_send_request(
            'partial-msg',
            task,
            return_immediately=(mode == 'return_immediately'),
            history_length=1,
        )
        req.artifact_updates.append(
            TaskArtifactUpdateEvent(
                task_id=task.id,
                context_id=task.context_id,
                artifact=Artifact(
                    artifact_id='lost-art', parts=[Part(text='never')]
                ),
            )
        )

        if mode == 'stream':
            stream = handler.on_message_send_stream(req, caller_ctx)

            async def _collect_stream() -> list[Event]:
                async with contextlib.aclosing(stream):
                    return [e async for e in stream]

            events = await asyncio.wait_for(_collect_stream(), timeout=5)
            assert len(events) == 1
            assert isinstance(events[0], Task)
            ans = events[0]
        else:
            ans_raw = await asyncio.wait_for(
                handler.on_message_send(req, caller_ctx), timeout=5
            )
            assert isinstance(ans_raw, Task)
            ans = ans_raw

        # Message saved, lost-art absent, shaped by history_length, never delivered.
        assert [m.parts[0].text for m in ans.history] == ['partial-msg']
        assert ans.artifacts == []
        assert agent.inputs_read == []
        if cause == 'terminal':
            assert ans.status.state == TaskState.TASK_STATE_CANCELED
        else:
            assert ans.status.state == TaskState.TASK_STATE_WORKING
            # Turn 1 is still running and accepts a normal stop input.
            await asyncio.wait_for(
                handler.on_message_send(
                    _live_send_request('stop', task, return_immediately=True),
                    setup_ctx,
                ),
                timeout=5,
            )
            assert await _wait_for_release(handler, task.id)
            assert agent.inputs_read == ['stop']
    finally:
        agent.read_gate.set()
        agent.finish_gate.set()
        await handler.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(10)
async def test_joined_send_conflict_mid_save_resumes_without_duplicate() -> (
    None
):
    """A conflict mid-joined-input resumes cleanly, yielding one opening Task with complete artifacts and nothing saved twice."""
    from tests.server._faulty_store import FaultInjectingVersionedStore

    agent = _ScriptedLiveAgent(live=True)
    agent.read_until_text = 'stop'
    agent.complete_on_turn = 1
    store = FaultInjectingVersionedStore()
    handler = DefaultRequestHandlerV2(
        agent_executor=agent,
        task_store=store,
        agent_card=_user_artifacts_agent_card(),
    )
    ctx = ServerCallContext(protocol_version='1.1')
    try:
        task = await _start_running_turn(handler, agent, ctx)
        agent.read_gate.set()
        agent.finish_gate.set()

        # Seed a1 via an initial joined artifacts-only send so we can append to it.
        seed = await asyncio.wait_for(
            handler.on_message_send(
                SendMessageRequest(
                    artifact_updates=[
                        TaskArtifactUpdateEvent(
                            task_id=task.id,
                            artifact=Artifact(
                                artifact_id='a1', parts=[Part(text='base')]
                            ),
                        )
                    ],
                    configuration=SendMessageConfiguration(
                        return_immediately=True
                    ),
                ),
                ctx,
            ),
            timeout=5,
        )
        assert isinstance(seed, Task)
        await asyncio.wait_for(agent.input_received.wait(), timeout=5)
        agent.input_received.clear()

        # Next joined streaming send writes: msg (calls+1), a1 append (calls+2 -> conflict),
        # retry a1 append (calls+3), a2 (calls+4 -> conflict), retry a2 (calls+5).
        base_calls = store.calls
        store.fail_on_calls = {base_calls + 2, base_calls + 4}
        req = _live_send_request('resumed', task)
        req.configuration.if_generation_match = seed.generation
        req.artifact_updates.extend(
            [
                TaskArtifactUpdateEvent(
                    task_id=task.id,
                    context_id=task.context_id,
                    append=True,
                    artifact=Artifact(
                        artifact_id='a1', parts=[Part(text='chunk')]
                    ),
                ),
                TaskArtifactUpdateEvent(
                    task_id=task.id,
                    context_id=task.context_id,
                    artifact=Artifact(
                        artifact_id='a2', parts=[Part(text='new')]
                    ),
                ),
            ]
        )

        stream = handler.on_message_send_stream(req, ctx)
        async with contextlib.aclosing(stream):
            first = await asyncio.wait_for(anext(stream), timeout=5)
            assert isinstance(first, Task)
            assert [m.parts[0].text for m in first.history] == [
                'init',
                'resumed',
            ]
            by_id = {a.artifact_id: a for a in first.artifacts}
            assert list(by_id) == ['a1', 'a2']
            assert [p.text for p in by_id['a1'].parts] == ['base', 'chunk']
            assert [p.text for p in by_id['a2'].parts] == ['new']

            await asyncio.wait_for(agent.input_received.wait(), timeout=5)
            await asyncio.wait_for(
                handler.on_message_send(
                    _live_send_request('stop', task, return_immediately=True),
                    ctx,
                ),
                timeout=5,
            )
            rest = [e async for e in stream]

        # Opening Task was yielded once; own artifact updates were not re-emitted.
        assert not any(isinstance(e, Task) for e in rest)
        assert not any(isinstance(e, TaskArtifactUpdateEvent) for e in rest)
        assert isinstance(rest[-1], TaskStatusUpdateEvent)
        assert rest[-1].status.state == TaskState.TASK_STATE_COMPLETED
        assert agent.inputs_read == ['', 'resumed', 'stop']
        assert agent.input_artifacts == [['a1'], ['a1', 'a2'], []]
    finally:
        agent.read_gate.set()
        agent.finish_gate.set()
        await handler.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(10)
async def test_joined_send_with_artifact_updates_does_not_overtake_earlier_unsaved_input() -> (
    None
):
    """Without the artifact-updates guard, a send with artifact updates queues behind an earlier admitted-but-unsaved joined input."""
    agent = _ScriptedLiveAgent(live=True)
    agent.read_count = 0
    agent.complete_on_turn = 3
    handler = DefaultRequestHandlerV2(
        agent_executor=agent,
        task_store=InMemoryTaskStore(),
        agent_card=_user_artifacts_agent_card(),
    )
    context = ServerCallContext(protocol_version='1.1')
    holding_interrupted = asyncio.Event()
    release_interrupted = asyncio.Event()
    completed_enqueued = asyncio.Event()
    holding_first = asyncio.Event()
    release_first = asyncio.Event()
    first_admitted = asyncio.Event()
    second_admitted = asyncio.Event()
    admitted_texts: list[str] = []
    try:
        task = await _start_running_turn(handler, agent, context)
        active = await handler._active_task_registry.get(task.id)
        assert active is not None

        real_enqueue = active._event_queue_agent.enqueue_event
        real_admit = active.admit_input
        real_process_event = EventConsumer._process_event

        async def _spy_enqueue(event: Any) -> None:
            await real_enqueue(event)
            if type(event).__name__ == '_RequestCompleted':
                completed_enqueued.set()

        async def _spy_process_event(
            consumer: EventConsumer, event: Any
        ) -> None:
            if consumer.active_task is active:
                if (
                    isinstance(event, TaskStatusUpdateEvent)
                    and event.status.state
                    == TaskState.TASK_STATE_INPUT_REQUIRED
                    and not holding_interrupted.is_set()
                ):
                    holding_interrupted.set()
                    await release_interrupted.wait()
                elif (
                    type(event).__name__ == '_ClientMessage'
                    and event.update.HasField('message')
                    and event.update.message.parts[0].text == 'first'
                ):
                    holding_first.set()
                    await release_first.wait()
            await real_process_event(consumer, event)

        async def _spy_admit(queued: Any) -> Any:
            res = await real_admit(queued)
            text = (
                queued.input.message.parts[0].text
                if queued.input.message
                else ''
            )
            admitted_texts.append(text)
            if text == 'first':
                first_admitted.set()
            elif text == 'second-art':
                second_admitted.set()
            return res

        active._event_queue_agent.enqueue_event = _spy_enqueue  # type: ignore[method-assign]
        active.admit_input = _spy_admit  # type: ignore[method-assign]

        with patch.object(EventConsumer, '_process_event', _spy_process_event):
            agent.finish_gate.set()
            await asyncio.wait_for(holding_interrupted.wait(), timeout=5)
            await asyncio.wait_for(completed_enqueued.wait(), timeout=5)

            first_call = asyncio.create_task(
                handler.on_message_send(
                    _live_send_request('first', task, return_immediately=True),
                    context,
                )
            )
            await asyncio.wait_for(first_admitted.wait(), timeout=5)

            release_interrupted.set()
            await asyncio.wait_for(holding_first.wait(), timeout=5)

            assert not active.has_active_turn
            assert not active._write_lock.locked()
            assert active.delivers_input_live

            art_req = _live_send_request('second-art', task)
            art_req.artifact_updates.append(
                TaskArtifactUpdateEvent(
                    task_id=task.id,
                    context_id=task.context_id,
                    artifact=Artifact(
                        artifact_id='ordered-art', parts=[Part(text='after')]
                    ),
                )
            )
            second_call = asyncio.create_task(
                handler.on_message_send(art_req, context)
            )
            await asyncio.wait_for(second_admitted.wait(), timeout=5)
            release_first.set()

            r1 = await asyncio.wait_for(first_call, timeout=5)
            r2 = await asyncio.wait_for(second_call, timeout=5)

        assert isinstance(r1, Task)
        assert isinstance(r2, Task)
        assert admitted_texts == ['first', 'second-art']
        assert [m.parts[0].text for m in r1.history] == ['init', 'first']
        assert [m.parts[0].text for m in r2.history] == [
            'init',
            'first',
            'second-art',
        ]
        assert [a.artifact_id for a in r2.artifacts] == ['ordered-art']
        assert agent.executions == ['init', 'first', 'second-art']
    finally:
        agent.finish_gate.set()
        release_interrupted.set()
        release_first.set()
        await handler.aclose()
