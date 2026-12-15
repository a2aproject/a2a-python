import asyncio
import contextlib
import contextvars
import logging
import time
import uuid
import warnings

from collections.abc import AsyncIterator
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from a2a.auth.user import UnauthenticatedUser, User
from a2a.helpers.proto_helpers import (
    new_task_from_user_message,
    new_text_message,
)
from a2a.server._feature_rules import MESSAGE_UPDATE, server_feature_guard
from a2a.server.agent_execution import (
    AgentExecutor,
    RequestContext,
    RequestContextBuilder,
    SimpleRequestContextBuilder,
)
from a2a.server.agent_execution.active_task import ActiveTask
from a2a.server.agent_execution.active_task_registry import ActiveTaskRegistry
from a2a.server.cluster import TaskVersion
from a2a.server.cluster.event_stream import VersionedEvent
from a2a.server.cluster.work_queue import Admission, Outcome, WorkItem
from a2a.server.context import ServerCallContext
from a2a.server.events import Event, EventQueue, InMemoryQueueManager
from a2a.server.events.event_queue_v2 import EventQueueSource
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
    TaskNotCancelableError,
    TaskNotFoundError,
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
    ) -> None:
        self.state = state
        self.complete_on_follow_up = complete_on_follow_up
        self.linger = linger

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


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'state',
    [TaskState.TASK_STATE_INPUT_REQUIRED, TaskState.TASK_STATE_AUTH_REQUIRED],
)
async def test_interrupted_task_is_released_when_idle(
    state: TaskState,
) -> None:
    """A parked task's runtime is released immediately once idle, with no warning."""
    handler = _interrupting_handler(_InterruptingAgent(state))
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
    import warnings

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter('always')
        _interrupting_handler(_InterruptingAgent(), None)
    assert not [
        w
        for w in caught
        if issubclass(w.category, DeprecationWarning)
        and 'interrupted_task_timeout' in str(w.message)
    ]

    caplog.clear()
    with (
        caplog.at_level(logging.WARNING),
        warnings.catch_warnings(record=True) as caught,
    ):
        warnings.simplefilter('always')
        _interrupting_handler(_InterruptingAgent(), 5.0)
    depr = [
        w
        for w in caught
        if issubclass(w.category, DeprecationWarning)
        and 'interrupted_task_timeout' in str(w.message)
    ]
    assert len(depr) == 1
    assert 'ignored' in str(depr[0].message)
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


@pytest.mark.asyncio
async def test_interrupted_task_released_immediately_and_follow_up_resumes_and_completes() -> (
    None
):
    """An interrupted task is released immediately without a timeout, and a
    follow-up resumes it from the store and completes."""
    handler = _interrupting_handler(_InterruptingAgent())
    task = await _send(handler, 'book a flight')
    assert task.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
    assert await _wait_for_release(handler, task.id)

    completed = await _send(handler, 'tomorrow', task)
    assert completed.status.state == TaskState.TASK_STATE_COMPLETED
    await handler.aclose()


def test_constructor_accepts_all_arguments_positionally() -> None:
    """DefaultRequestHandlerV2.__init__ keeps its 1.x positional argument order
    with work_queue appended at the end."""
    import warnings

    from a2a.plugins.manager import SequentialPluginManager
    from a2a.server.cluster import InMemoryWorkQueue, TaskEventStream

    agent_executor = _InterruptingAgent()
    task_store = InMemoryTaskStore()
    agent_card = create_default_agent_card()
    queue_manager = object()
    push_config_store = InMemoryPushNotificationConfigStore()
    push_sender = MagicMock(spec=PushNotificationSender)
    request_context_builder = SimpleRequestContextBuilder()
    extended_agent_card = create_default_agent_card()

    async def extended_card_modifier(
        card: AgentCard, context: ServerCallContext
    ) -> AgentCard:
        del context
        return card

    async def push_url_validator(url: str) -> bool:
        del url
        return True

    validate_input_modes = True
    event_stream = MagicMock(spec=TaskEventStream)
    interrupted_task_timeout = 12.5
    plugins = SequentialPluginManager()
    validate_required_extensions = True
    long_poll_timeout = 42.0
    work_queue = InMemoryWorkQueue()

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter('always')
        handler = DefaultRequestHandlerV2(
            agent_executor,
            task_store,
            agent_card,
            queue_manager,
            push_config_store,
            push_sender,
            request_context_builder,
            extended_agent_card,
            extended_card_modifier,
            push_url_validator,
            validate_input_modes,
            event_stream,
            interrupted_task_timeout,
            plugins,
            validate_required_extensions,
            long_poll_timeout,
            work_queue,
        )

    assert handler.agent_executor is agent_executor
    assert handler.task_store is task_store
    assert handler.agent_card is agent_card
    assert handler._push_config_store is push_config_store
    assert handler._push_sender is push_sender
    assert handler._request_context_builder is request_context_builder
    assert handler.extended_agent_card is extended_agent_card
    assert handler.extended_card_modifier is extended_card_modifier
    assert handler._push_url_validator is push_url_validator
    assert handler._validate_input_modes is True
    assert handler._event_stream is event_stream
    assert handler.plugins is plugins
    assert handler._validate_required_extensions is True
    assert handler._long_poll_timeout == 42.0
    assert handler._work_queue is work_queue
    assert handler._active_task_registry._live_input is False

    messages = [str(w.message) for w in caught]
    assert any('queue_manager' in m for m in messages)
    assert any('interrupted_task_timeout' in m for m in messages)


def test_agent_executor_supports_live_input_defaults_to_false() -> None:
    """AgentExecutor.supports_live_input is a non-abstract property returning False."""
    assert _InterruptingAgent().supports_live_input is False


def test_handler_enables_live_input_from_executor_property_only_for_true() -> (
    None
):
    """DefaultRequestHandlerV2 enables live input only when supports_live_input is True."""

    class _LiveExecutor(_InterruptingAgent):
        @property
        def supports_live_input(self) -> bool:
            return True

    class _TruthyNonBoolExecutor(_InterruptingAgent):
        @property
        def supports_live_input(self) -> bool:
            return 1  # type: ignore[return-value]

    card = create_default_agent_card()
    default_handler = DefaultRequestHandlerV2(
        agent_executor=_InterruptingAgent(),
        task_store=InMemoryTaskStore(),
        agent_card=card,
    )
    live_handler = DefaultRequestHandlerV2(
        agent_executor=_LiveExecutor(),
        task_store=InMemoryTaskStore(),
        agent_card=card,
    )
    truthy_handler = DefaultRequestHandlerV2(
        agent_executor=_TruthyNonBoolExecutor(),
        task_store=InMemoryTaskStore(),
        agent_card=card,
    )
    magic_mock_handler = DefaultRequestHandlerV2(
        agent_executor=MagicMock(),
        task_store=InMemoryTaskStore(),
        agent_card=card,
    )
    async_mock_handler = DefaultRequestHandlerV2(
        agent_executor=AsyncMock(),
        task_store=InMemoryTaskStore(),
        agent_card=card,
    )
    missing_attr_handler = DefaultRequestHandlerV2(
        agent_executor=object(),  # type: ignore[arg-type]
        task_store=InMemoryTaskStore(),
        agent_card=card,
    )

    assert default_handler._active_task_registry._live_input is False
    assert live_handler._active_task_registry._live_input is True
    assert truthy_handler._active_task_registry._live_input is False
    assert magic_mock_handler._active_task_registry._live_input is False
    assert async_mock_handler._active_task_registry._live_input is False
    assert missing_attr_handler._active_task_registry._live_input is False


def test_handler_rejects_live_input_keyword_argument() -> None:
    """DefaultRequestHandlerV2 no longer accepts a live_input keyword argument."""
    with pytest.raises(TypeError, match='live_input'):
        DefaultRequestHandlerV2(  # type: ignore[call-arg]
            agent_executor=_InterruptingAgent(),
            task_store=InMemoryTaskStore(),
            agent_card=create_default_agent_card(),
            live_input=True,
        )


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
@pytest.mark.parametrize(
    ('version', 'sees_update'), [('1.0', False), ('1.1', True)]
)
async def test_subscriber_gets_message_update_only_on_1_1(
    version: str, sees_update: bool
) -> None:
    """A follow-up message reaches a local subscriber only on A2A 1.1+."""
    handler = _interrupting_handler(_InterruptingAgent(linger=1.0))
    task = await _send(handler, 'book a flight')
    subscription = handler.on_subscribe_to_task(
        SubscribeToTaskRequest(id=task.id),
        ServerCallContext(user=UnauthenticatedUser(), protocol_version=version),
    )
    assert isinstance(await anext(subscription), Task)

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
    await asyncio.sleep(0.05)
    await _send(handler, 'Friday', task)
    events = await asyncio.wait_for(collector, timeout=5)
    await subscription.aclose()

    updates = [e for e in events if isinstance(e, TaskMessageUpdateEvent)]
    assert len(updates) == int(sees_update)
    if sees_update:
        assert updates[0].message.parts[0].text == 'Friday'
        assert updates[0].generation > task.generation
        assert updates[0].HasField('timestamp')
    await handler.aclose()


class _HoldingTurnsAgent(AgentExecutor):
    """Asks for input on a new task; later turns wait for their release."""

    def __init__(self) -> None:
        self.started: dict[str, asyncio.Event] = {}
        self.release: dict[str, asyncio.Event] = {}

    def events_for(self, text: str) -> tuple[asyncio.Event, asyncio.Event]:
        return (
            self.started.setdefault(text, asyncio.Event()),
            self.release.setdefault(text, asyncio.Event()),
        )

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
        updater = TaskUpdater(event_queue, task.id, task.context_id)
        await updater.start_work()
        started, release = self.events_for(context.get_user_input())
        started.set()
        await release.wait()
        await updater.requires_input()

    async def cancel(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        pass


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


def _receives_message_updates(context: ServerCallContext | None) -> bool:
    """Whether the server's guard for `context` passes a message update."""
    return server_feature_guard(context).allows(
        MESSAGE_UPDATE, TaskMessageUpdateEvent()
    )


@pytest.mark.parametrize(
    ('make_context', 'expected'),
    [
        *_CONTEXTS,
        pytest.param(lambda: None, False, id='none'),
        pytest.param(
            lambda: ServerCallContext(protocol_version='0.3'), False, id='0.3'
        ),
        pytest.param(
            lambda: ServerCallContext(protocol_version='1.2'), True, id='1.2'
        ),
    ],
)
def test_message_updates_need_a_declared_version(
    make_context, expected: bool
) -> None:
    """Only a context whose version was set to 1.1+ gets message updates."""
    assert _receives_message_updates(make_context()) is expected
    assigned = ServerCallContext()
    assigned.protocol_version = '1.1'
    assert _receives_message_updates(assigned)


@pytest.mark.asyncio
@pytest.mark.timeout(10)
@pytest.mark.parametrize('method', ['stream', 'subscribe'])
@pytest.mark.parametrize(('make_context', 'sees_update'), _CONTEXTS)
async def test_streams_carry_message_updates_only_for_a_declared_1_1(
    method: str, make_context, sees_update: bool
) -> None:
    """A message added during a turn reaches a plain stream only on 1.1."""
    agent = _HoldingTurnsAgent()
    handler = _interrupting_handler(agent)
    try:
        task = await handler.on_message_send(
            _text_request('start'), create_server_call_context()
        )
        assert isinstance(task, Task)
        context = make_context()
        started, release = agent.events_for('first')
        if method == 'stream':
            stream = handler.on_message_send_stream(
                _text_request('first', task), context
            )
        else:
            stream = handler.on_subscribe_to_task(
                SubscribeToTaskRequest(id=task.id), context
            )
        first = await anext(stream)
        events: list = [first]

        async def collect() -> None:
            async for event in stream:
                events.append(event)
                if (
                    isinstance(event, TaskStatusUpdateEvent)
                    and event.status.state
                    == TaskState.TASK_STATE_INPUT_REQUIRED
                ):
                    return

        collector = asyncio.create_task(collect())
        if method == 'subscribe':
            follow_up = asyncio.create_task(
                handler.on_message_send(
                    _text_request('first', task), create_server_call_context()
                )
            )
        await asyncio.wait_for(started.wait(), timeout=5)
        # Saved while the turn of 'first' runs: a message update.
        second = asyncio.create_task(
            handler.on_message_send(
                _text_request('second', task), create_server_call_context()
            )
        )
        while 'second' not in [
            m.parts[0].text
            for m in (await handler.task_store.get(task.id, context)).history
        ]:
            await asyncio.sleep(0.01)
        release.set()
        await asyncio.wait_for(collector, timeout=5)
        await stream.aclose()
        if method == 'subscribe':
            await asyncio.wait_for(follow_up, timeout=5)
        agent.events_for('second')[1].set()
        await asyncio.wait_for(second, timeout=5)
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
    assert events[-1].status.state == TaskState.TASK_STATE_INPUT_REQUIRED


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


_V1_1 = pytest.param(
    lambda: ServerCallContext(protocol_version='1.1'), id='1.1'
)
_NOT_V1_1 = [
    pytest.param(ServerCallContext, id='undeclared'),
    pytest.param(lambda: ServerCallContext(protocol_version='1.0'), id='1.0'),
]
_TURN_ENDS = [
    pytest.param('input', TaskState.TASK_STATE_INPUT_REQUIRED, id='input'),
    pytest.param('auth', TaskState.TASK_STATE_AUTH_REQUIRED, id='auth'),
    pytest.param('work', TaskState.TASK_STATE_WORKING, id='working'),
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
@pytest.mark.parametrize('make_context', [_V1_1, *_NOT_V1_1])
async def test_open_stream_silent_executor_still_fails(make_context) -> None:
    """A new task whose agent enqueues nothing ends the stream with an error,
    and nothing stays attached to the task."""
    handler = _interrupting_handler(_OpenStreamAgent())
    try:
        with pytest.raises(InvalidAgentResponseError):
            await asyncio.wait_for(
                _collect(
                    handler.on_message_send_stream(
                        _text_request('silent'), make_context()
                    )
                ),
                timeout=5,
            )
        registry = handler._active_task_registry
        await _eventually(lambda: not registry._active_tasks)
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
        await active._close_subscriber_queue()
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
    second_working = asyncio.Event()
    second_gate = asyncio.Event()
    executions: list[str] = []

    class _MultiTurnGatedAgent(AgentExecutor):
        async def execute(
            self, context: RequestContext, event_queue: EventQueue
        ) -> None:
            text = context.get_user_input()
            executions.append(text)
            task = context.current_task
            if task is None:
                task = new_task_from_user_message(context.message)
                await event_queue.enqueue_event(task)
                await TaskUpdater(
                    event_queue, task.id, task.context_id
                ).requires_input()
                return
            updater = TaskUpdater(event_queue, task.id, task.context_id)
            await updater.start_work()
            if text == 'second':
                second_working.set()
                await second_gate.wait()
                if second_turn_ends == TaskState.TASK_STATE_COMPLETED:
                    await updater.complete()
                else:
                    await updater.requires_input()
                return
            await updater.complete(message=new_text_message(f'done:{text}'))

        async def cancel(
            self, context: RequestContext, event_queue: EventQueue
        ) -> None:
            pass

    handler = _interrupting_handler(_MultiTurnGatedAgent())
    reader: _StreamReader | None = None
    try:
        reader, _ = await _open_at(
            handler, 'start', TaskState.TASK_STATE_INPUT_REQUIRED
        )
        assert await reader.stays_open()
        task = reader.events[0]
        first_turn = len(reader.events)

        second = asyncio.create_task(
            handler.on_message_send(
                _text_request('second', task),
                ServerCallContext(protocol_version='1.1'),
            )
        )
        await asyncio.wait_for(second_working.wait(), timeout=5)

        third_req = _text_request('third', task)
        third_req.configuration.CopyFrom(
            SendMessageConfiguration(return_immediately=True)
        )
        third = await asyncio.wait_for(
            handler.on_message_send(
                third_req, ServerCallContext(protocol_version='1.1')
            ),
            timeout=1,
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
            assert executions == ['start', 'second', 'third']
            assert isinstance(rest[-1], TaskStatusUpdateEvent)
            assert rest[-1].status.message.parts[0].text == 'done:third'
        else:
            assert executions == ['start', 'second']
        assert await _wait_for_release(handler, task.id)
    finally:
        second_gate.set()
        if reader is not None:
            await reader.close()
        await handler.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(10)
async def test_1_1_stream_queued_behind_a_turn_that_completes_the_task() -> (
    None
):
    """A 1.1 SendStreamingMessage queued behind a turn that completes the task
    gets the ended-before-processed error and never runs."""
    working = asyncio.Event()
    gate = asyncio.Event()
    executions: list[str] = []

    class _CompletingGateAgent(AgentExecutor):
        async def execute(
            self, context: RequestContext, event_queue: EventQueue
        ) -> None:
            executions.append(context.get_user_input())
            task = context.current_task
            if task is None:
                task = new_task_from_user_message(context.message)
                await event_queue.enqueue_event(task)
                updater = TaskUpdater(event_queue, task.id, task.context_id)
                await updater.start_work()
                working.set()
                await gate.wait()
                await updater.complete()
                return
            await TaskUpdater(event_queue, task.id, task.context_id).complete()

        async def cancel(
            self, context: RequestContext, event_queue: EventQueue
        ) -> None:
            pass

    handler = _interrupting_handler(_CompletingGateAgent())
    try:
        start_req = _text_request('first')
        start_req.configuration.CopyFrom(
            SendMessageConfiguration(return_immediately=True)
        )
        task = await handler.on_message_send(
            start_req, ServerCallContext(protocol_version='1.1')
        )
        assert isinstance(task, Task)
        await asyncio.wait_for(working.wait(), timeout=5)
        active = await handler._active_task_registry.get(task.id)
        assert active is not None

        async def _consume() -> list:
            return [
                event
                async for event in handler.on_message_send_stream(
                    _text_request('queued', task),
                    ServerCallContext(protocol_version='1.1'),
                )
            ]

        streamed = asyncio.create_task(_consume())
        await _eventually(lambda: active._unfinished_turns >= 2)
        gate.set()

        with pytest.raises(
            UnsupportedOperationError,
            match='ended before this message was processed',
        ):
            await asyncio.wait_for(streamed, timeout=5)
        assert executions == ['first']
    finally:
        gate.set()
        await handler.aclose()


class _RebuildingContextBuilder(SimpleRequestContextBuilder):
    """Puts a new `ServerCallContext` into the `RequestContext`."""

    def __init__(self, rebuild) -> None:  # noqa: ANN001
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


@pytest.mark.asyncio
@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    'rebuild',
    [
        pytest.param(_four_fields, id='four_fields'),
        pytest.param(_from_model_dump, id='model_dump'),
    ],
)
@pytest.mark.parametrize(('make_context', 'sees_update'), _CONTEXTS)
async def test_stream_message_updates_follow_the_caller_context_not_the_builder(
    rebuild, make_context, sees_update: bool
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
        task = await handler.on_message_send(
            _text_request('start'), create_server_call_context()
        )
        assert isinstance(task, Task)
        context = make_context()
        started, release = agent.events_for('first')
        stream = handler.on_message_send_stream(
            _text_request('first', task), context
        )
        events: list = [await anext(stream)]

        async def collect() -> None:
            async for event in stream:
                events.append(event)
                if (
                    isinstance(event, TaskStatusUpdateEvent)
                    and event.status.state
                    == TaskState.TASK_STATE_INPUT_REQUIRED
                ):
                    return

        collector = asyncio.create_task(collect())
        await asyncio.wait_for(started.wait(), timeout=5)
        second = asyncio.create_task(
            handler.on_message_send(
                _text_request('second', task), create_server_call_context()
            )
        )
        while 'second' not in [
            m.parts[0].text
            for m in (await handler.task_store.get(task.id, context)).history
        ]:
            await asyncio.sleep(0.01)
        release.set()
        await asyncio.wait_for(collector, timeout=5)
        await stream.aclose()
        agent.events_for('second')[1].set()
        await asyncio.wait_for(second, timeout=5)
    finally:
        await handler.aclose()

    updates = [
        e.message.parts[0].text
        for e in events
        if isinstance(e, TaskMessageUpdateEvent)
    ]
    assert updates == (['second'] if sees_update else [])
    assert events[-1].status.state == TaskState.TASK_STATE_INPUT_REQUIRED


@pytest.mark.asyncio
@pytest.mark.timeout(10)
@pytest.mark.parametrize(('make_context', 'sees_update'), _CONTEXTS)
async def test_send_message_result_does_not_depend_on_message_updates(
    make_context, sees_update: bool
) -> None:
    """A unary send returns the same task whether or not its subscription sees a message update."""
    agent = _HoldingTurnsAgent()
    handler = _interrupting_handler(agent)
    seen: list[type] = []
    original_attach = ActiveTask.attach

    async def recording_attach(self, **kwargs):  # noqa: ANN001, ANN003, ANN202
        events = await original_attach(self, **kwargs)

        async def recorded():  # noqa: ANN202
            async for event in events:
                seen.append(type(event))
                yield event

        return recorded()

    try:
        task = await handler.on_message_send(
            _text_request('start'), create_server_call_context()
        )
        assert isinstance(task, Task)
        started, release = agent.events_for('first')
        with patch.object(ActiveTask, 'attach', recording_attach):
            first = asyncio.create_task(
                handler.on_message_send(
                    _text_request('first', task), make_context()
                )
            )
            await asyncio.wait_for(started.wait(), timeout=5)
        second = asyncio.create_task(
            handler.on_message_send(
                _text_request('second', task), create_server_call_context()
            )
        )
        context = create_server_call_context()
        while 'second' not in [
            m.parts[0].text
            for m in (await handler.task_store.get(task.id, context)).history
        ]:
            await asyncio.sleep(0.01)
        release.set()
        result = await asyncio.wait_for(first, timeout=5)
        agent.events_for('second')[1].set()
        await asyncio.wait_for(second, timeout=5)
    finally:
        await handler.aclose()

    assert (TaskMessageUpdateEvent in seen) is sees_update
    assert isinstance(result, Task)
    assert result.id == task.id
    assert result.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
    assert [m.parts[0].text for m in result.history] == [
        'start',
        'first',
        'second',
    ]


@pytest.mark.asyncio
async def test_running_request_keeps_interrupted_task_active() -> None:
    """A task is not released while its executor is still running."""
    handler = _interrupting_handler(_InterruptingAgent(linger=0.4))
    task = await _send(handler, 'book a flight')

    assert not await _wait_for_release(handler, task.id, timeout=0.3)
    assert await _wait_for_release(handler, task.id)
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
    handler = _interrupting_handler(_InterruptingAgent(linger=0.2))
    task = await _send(handler, 'book a flight')
    registry = handler._active_task_registry

    active_task = await registry.get_or_create(
        task.id, call_context=create_server_call_context(), in_use=True
    )

    assert not await _wait_for_release(handler, task.id, timeout=0.5)
    active_task.stop_using()
    await active_task.release_if_idle()
    assert await _wait_for_release(handler, task.id)
    await handler.aclose()


@pytest.mark.asyncio
async def test_failed_cancel_releases_the_parked_task() -> None:
    """A cancel that fails leaves no runtime behind for the parked task."""
    handler = _interrupting_handler(_InterruptingAgent(linger=0.3))
    task = await _send(handler, 'book a flight')
    active_task = handler._active_task_registry._active_tasks[task.id]

    with (
        patch.object(
            active_task, 'cancel', AsyncMock(side_effect=RuntimeError('boom'))
        ),
        pytest.raises(RuntimeError),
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
    task = await _send(handler, 'm1')
    agent.gate.clear()
    agent.waiting.clear()

    second = asyncio.create_task(_send(handler, 'm2', task))
    await asyncio.wait_for(agent.waiting.wait(), timeout=5)
    active_task = await handler._active_task_registry.get(task.id)
    assert active_task is not None
    third = asyncio.create_task(_send(handler, 'm3', task))
    # Wait until the third turn is queued behind the running one.
    for _ in range(500):
        if active_task._unfinished_turns >= 2:
            break
        await asyncio.sleep(0.01)
    assert active_task._unfinished_turns >= 2
    agent.gate.set()
    r2, r3 = await asyncio.gather(second, third)

    assert r2.status.message.parts[0].text.startswith('reply:')
    assert r3.status.message.parts[0].text.startswith('reply:')
    assert r2.status.message.parts[0].text != r3.status.message.parts[0].text
    await handler.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(10)
@pytest.mark.parametrize('version', ['1.0', '1.1'])
async def test_return_immediately_follow_up_behind_a_running_turn_returns_at_once(
    version: str,
) -> None:
    """A follow-up with returnImmediately queued behind a silent running turn
    returns the task as saved with its message; its turn runs afterwards."""
    agent = _GatedAgent()
    handler = _interrupting_handler(agent)
    first = await _send(handler, 'm1')
    agent.gate.clear()
    agent.waiting.clear()
    running = asyncio.create_task(_send(handler, 'm2', first))
    await asyncio.wait_for(agent.waiting.wait(), timeout=5)
    agent.waiting.clear()
    await _wait_for_task_state(
        handler,
        first.id,
        create_server_call_context(),
        TaskState.TASK_STATE_WORKING,
    )
    before = await handler.on_get_task(
        GetTaskRequest(id=first.id), create_server_call_context()
    )
    request = _follow_up(first, 'm3')
    request.configuration.CopyFrom(
        SendMessageConfiguration(return_immediately=True, history_length=1)
    )

    result = await asyncio.wait_for(
        handler.on_message_send(
            request,
            ServerCallContext(
                user=UnauthenticatedUser(), protocol_version=version
            ),
        ),
        timeout=1,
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
        stored = await handler.on_get_task(
            GetTaskRequest(id=first.id), create_server_call_context()
        )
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
    saving_failed = asyncio.Event()
    allow_save = asyncio.Event()

    class _SlowFailStore(InMemoryTaskStore):
        async def save(self, task: Task, context: ServerCallContext) -> None:
            if task.status.state == TaskState.TASK_STATE_FAILED:
                saving_failed.set()
                await allow_save.wait()
            await super().save(task, context)

    working = asyncio.Event()
    fail_now = asyncio.Event()

    class _GatedFailingAgent(AgentExecutor):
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
            await TaskUpdater(
                event_queue, task.id, task.context_id
            ).start_work()
            working.set()
            await fail_now.wait()
            raise RuntimeError('boom')

        async def cancel(
            self, context: RequestContext, event_queue: EventQueue
        ) -> None:
            pass

    handler = DefaultRequestHandlerV2(
        agent_executor=_GatedFailingAgent(),
        task_store=_SlowFailStore(),
        agent_card=create_default_agent_card(),
    )
    try:
        first = await _send(handler, 'm1')
        failing = asyncio.create_task(_send(handler, 'm2', first))
        await asyncio.wait_for(working.wait(), timeout=5)
        active = await handler._active_task_registry.get(first.id)
        assert active is not None

        ready_to_attach = asyncio.Event()
        enter_attach = asyncio.Event()
        real_attach = active.attach

        async def _gated_attach(*args, **kwargs):  # noqa: ANN002, ANN003
            ready_to_attach.set()
            await enter_attach.wait()
            return await real_attach(*args, **kwargs)

        active.attach = _gated_attach  # type: ignore[method-assign]
        request = _follow_up(first, 'm3')
        request.configuration.CopyFrom(
            SendMessageConfiguration(return_immediately=True)
        )
        follow_up = asyncio.create_task(
            handler.on_message_send(request, create_server_call_context())
        )
        await asyncio.wait_for(ready_to_attach.wait(), timeout=5)

        queue_shut_down = asyncio.Event()
        real_close_producer_queues = active._close_producer_queues

        async def _notify_shutdown() -> None:
            # Set before awaiting: _close_producer_queues shuts down
            # _request_queue synchronously before its first await (closing
            # _event_queue_agent), so by the time waiters wake up the request
            # queue is already shut down.
            queue_shut_down.set()
            await real_close_producer_queues()

        active._close_producer_queues = _notify_shutdown  # type: ignore[method-assign]

        # Let Turn 2 fail so the producer shuts down _request_queue while the
        # consumer is still paused saving FAILED (before _is_finished is set).
        fail_now.set()
        await asyncio.wait_for(saving_failed.wait(), timeout=5)
        await asyncio.wait_for(queue_shut_down.wait(), timeout=5)
        assert not active.is_finished
        assert active.has_active_turn

        enter_attach.set()
        with pytest.raises(
            UnsupportedOperationError, match='already completed'
        ):
            await asyncio.wait_for(follow_up, timeout=5)

        allow_save.set()
        with pytest.raises(RuntimeError, match='boom'):
            await asyncio.wait_for(failing, timeout=5)
    finally:
        fail_now.set()
        enter_attach.set()
        allow_save.set()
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
async def test_stream_queued_behind_a_turn_that_completes_the_task() -> None:
    """A streaming caller whose turn never ran gets an error, not the
    other turn's events."""
    agent = _HeldThenCompletingAgent()
    handler = _interrupting_handler(agent)
    task = await _start_completing_task(handler, agent)

    async def stream() -> list:
        return [
            event
            async for event in handler.on_message_send_stream(
                _follow_up(task, 'm2'), create_server_call_context()
            )
        ]

    streamed = asyncio.create_task(stream())
    await _wait_for_queued_turns(handler, task.id, 2)
    agent.gate.set()

    with pytest.raises(UnsupportedOperationError, match='ended before'):
        await asyncio.wait_for(streamed, 5)
    assert agent.calls == [('m1', None)]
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
async def test_cancel_of_waiting_task_sends_canceled_push():
    """Cancelling a task that waits for input closes it out as CANCELED
    without the agent writing anything; that write is pushed too."""
    push_sender = _RecordingPushSender()
    handler = DefaultRequestHandlerV2(
        agent_executor=_InputRequiredAgent(),
        task_store=InMemoryTaskStore(),
        push_sender=push_sender,
        agent_card=create_default_agent_card(),
    )
    context = create_server_call_context()
    task = await handler.on_message_send(_send_request('m1'), context)
    assert task.status.state == TaskState.TASK_STATE_INPUT_REQUIRED

    cancelled = await handler.on_cancel_task(
        CancelTaskRequest(id=task.id), context
    )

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


@pytest.mark.asyncio
async def test_forwarded_turn_skips_earlier_events_read_after_its_start() -> (
    None
):
    """The log can deliver an earlier turn's event after the start is known."""

    def status(text: str, version: int) -> VersionedEvent:
        return VersionedEvent(
            event=TaskStatusUpdateEvent(
                task_id='t1',
                status=TaskStatus(
                    state=TaskState.TASK_STATE_WORKING,
                    message=new_text_message(text),
                ),
            ),
            version=TaskVersion(version),
        )

    started = asyncio.get_running_loop().create_future()
    started.set_result(TaskVersion(2))
    released = asyncio.Event()

    async def log():
        await released.wait()
        yield status('earlier turn', 2)
        yield status('this turn', 3)

    outcome = asyncio.get_running_loop().create_future()
    outcome.set_result(Outcome(end_version=TaskVersion(3)))
    admission = Admission(outcome=outcome, turn_start=started)
    events = _turn_events(
        log(), admission, context=create_server_call_context()
    )
    released.set()

    texts = [e.status.message.parts[0].text async for e in events]

    assert texts == ['this turn']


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
    events = [
        e
        async for e in _turn_events(
            empty_log(), admission, context=create_server_call_context()
        )
    ]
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
        _collect(
            _turn_events(
                empty_log(), admission, context=create_server_call_context()
            )
        ),
        timeout=2,
    )
    assert events == []


@pytest.mark.asyncio
async def test_turn_events_stops_at_interrupted_state() -> None:
    """A forwarded plain stream stops at INPUT_REQUIRED instead of leaking turn 2."""
    started = asyncio.get_running_loop().create_future()
    started.set_result(TaskVersion(1))
    outcome = asyncio.get_running_loop().create_future()

    async def log():
        yield VersionedEvent(
            event=TaskStatusUpdateEvent(
                task_id='t1',
                status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
            ),
            version=TaskVersion(2),
        )
        yield VersionedEvent(
            event=TaskStatusUpdateEvent(
                task_id='t1',
                status=TaskStatus(state=TaskState.TASK_STATE_INPUT_REQUIRED),
            ),
            version=TaskVersion(3),
        )
        yield VersionedEvent(
            event=TaskStatusUpdateEvent(
                task_id='t1',
                status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
            ),
            version=TaskVersion(4),
        )

    admission = Admission(outcome=outcome, turn_start=started)
    events = [
        e
        async for e in _turn_events(
            log(), admission, context=create_server_call_context()
        )
    ]
    assert [e.status.state for e in events] == [
        TaskState.TASK_STATE_WORKING,
        TaskState.TASK_STATE_INPUT_REQUIRED,
    ]


async def _collect(gen):
    return [item async for item in gen]


@pytest.mark.asyncio
async def test_stream_closed_before_iteration_releases_pending_user() -> None:
    """Closing a local stream admission before its first `__anext__`
    detaches its subscription and holds nothing, so the task is released."""
    task_store = InMemoryTaskStore()

    class InputAgent(AgentExecutor):
        async def execute(self, context, event_queue):
            await event_queue.enqueue_event(
                new_task_from_user_message(context.message)
            )
            updater = TaskUpdater(
                event_queue, str(context.task_id), str(context.context_id)
            )
            await updater.requires_input()

        async def cancel(self, context, event_queue):
            pass

    handler = DefaultRequestHandlerV2(
        agent_executor=InputAgent(),
        task_store=task_store,
        agent_card=create_default_agent_card(),
    )
    context = ServerCallContext()
    try:
        params = SendMessageRequest(
            message=Message(
                role=Role.ROLE_USER,
                message_id='m-early',
                parts=[Part(text='hi')],
            )
        )
        task_id, prepared, wire_request, _ = await handler._validate_send(
            params, context
        )
        assert prepared is not None
        handler._prepared_contexts[id(wire_request)] = prepared
        admission = await handler._work_queue.submit(
            WorkItem(
                task_id=task_id,
                request=wire_request,
                call_context=context,
                streaming=True,
            )
        )
        handler._prepared_contexts.pop(id(wire_request), None)
        assert admission.events is not None
        active = await handler._active_task_registry.get(task_id)
        assert active is not None
        # The request's hold was handed to the attached subscription, which
        # now holds the task next to the consumer.
        assert active._pending_users == 0
        assert active._reference_count == 2

        await admission.events.aclose()

        assert active._pending_users == 0
        assert active._reference_count <= 1
        # Nothing holds the parked task once its turn is over.
        assert await _wait_for_release(handler, task_id)
        stored = await task_store.get(task_id, context)
        assert stored is not None
        assert stored.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
    finally:
        await handler.aclose()


@pytest.mark.timeout(5)
@pytest.mark.asyncio
async def test_cancel_with_paused_streaming_sender() -> None:
    """on_cancel_task completes even when the streaming sender stopped reading."""
    working_saved = asyncio.Event()
    never = asyncio.Event()

    class _NotifyingStore(InMemoryTaskStore):
        async def save(self, task: Task, context: ServerCallContext) -> None:
            await super().save(task, context)
            if task.status.state == TaskState.TASK_STATE_WORKING:
                working_saved.set()

    class _WorkingAgent(AgentExecutor):
        async def execute(self, context, event_queue):
            task = new_task_from_user_message(context.message)
            await event_queue.enqueue_event(task)
            updater = TaskUpdater(event_queue, task.id, task.context_id)
            await updater.start_work()
            await never.wait()

        async def cancel(self, context, event_queue):
            return

    handler = DefaultRequestHandlerV2(
        agent_executor=_WorkingAgent(),
        task_store=_NotifyingStore(),
        agent_card=create_default_agent_card(),
    )
    try:
        stream = handler.on_message_send_stream(
            SendMessageRequest(
                message=Message(
                    message_id='m-slow-stream',
                    role=Role.ROLE_USER,
                    parts=[Part(text='go')],
                )
            ),
            ServerCallContext(),
        )
        first = await asyncio.wait_for(anext(stream), timeout=2.0)
        assert isinstance(first, Task)
        await asyncio.wait_for(working_saved.wait(), timeout=2.0)
        active = await handler._active_task_registry.get(first.id)
        assert active is not None
        while not any(
            sink.queue.qsize() > 0
            for sink in active._event_queue_subscribers._sinks
        ):
            await asyncio.sleep(0)

        cancelled = await asyncio.wait_for(
            handler.on_cancel_task(
                CancelTaskRequest(id=first.id), ServerCallContext()
            ),
            timeout=2.0,
        )
        assert cancelled.status.state == TaskState.TASK_STATE_CANCELED

        remaining = [e async for e in stream]
        assert [
            e.status.state
            for e in remaining
            if isinstance(e, TaskStatusUpdateEvent)
        ] == [TaskState.TASK_STATE_WORKING, TaskState.TASK_STATE_CANCELED]
    finally:
        never.set()
        await handler.aclose()


@pytest.mark.timeout(5)
@pytest.mark.asyncio
async def test_cancel_with_paused_passive_subscriber() -> None:
    """on_cancel_task completes when a passive subscriber has unconsumed events."""
    working_saved = asyncio.Event()
    second_update_ready = asyncio.Event()
    second_update_saved = asyncio.Event()
    never = asyncio.Event()
    task_id_holder: list[str] = []

    class _NotifyingStore(InMemoryTaskStore):
        async def save(self, task: Task, context: ServerCallContext) -> None:
            await super().save(task, context)
            if task.status.state == TaskState.TASK_STATE_WORKING:
                if not working_saved.is_set():
                    working_saved.set()
                else:
                    second_update_saved.set()

    class _WorkingAgent(AgentExecutor):
        async def execute(self, context, event_queue):
            task = new_task_from_user_message(context.message)
            task_id_holder.append(task.id)
            await event_queue.enqueue_event(task)
            updater = TaskUpdater(event_queue, task.id, task.context_id)
            await updater.start_work()
            await second_update_ready.wait()
            await updater.start_work()
            await never.wait()

        async def cancel(self, context, event_queue):
            return

    handler = DefaultRequestHandlerV2(
        agent_executor=_WorkingAgent(),
        task_store=_NotifyingStore(),
        agent_card=create_default_agent_card(),
    )
    send_task: asyncio.Task[object] | None = None
    sub = None
    try:
        send_task = asyncio.create_task(
            handler.on_message_send(
                SendMessageRequest(
                    message=Message(
                        message_id='m-passive-sub',
                        role=Role.ROLE_USER,
                        parts=[Part(text='go')],
                    )
                ),
                ServerCallContext(),
            )
        )
        await asyncio.wait_for(working_saved.wait(), timeout=2.0)
        task_id = task_id_holder[0]
        sub = handler.on_subscribe_to_task(
            SubscribeToTaskRequest(id=task_id), ServerCallContext()
        )
        initial = await asyncio.wait_for(anext(sub), timeout=2.0)
        assert isinstance(initial, Task)
        # Emit another event while the passive subscriber is paused so its sink
        # holds an unconsumed event.
        second_update_ready.set()
        await asyncio.wait_for(second_update_saved.wait(), timeout=2.0)
        active = await handler._active_task_registry.get(task_id)
        assert active is not None
        while not any(
            sink.queue.qsize() > 0
            for sink in active._event_queue_subscribers._sinks
        ):
            await asyncio.sleep(0)

        cancelled = await asyncio.wait_for(
            handler.on_cancel_task(
                CancelTaskRequest(id=task_id), ServerCallContext()
            ),
            timeout=2.0,
        )
        assert cancelled.status.state == TaskState.TASK_STATE_CANCELED

        remaining = [e async for e in sub]
        assert [
            e.status.state
            for e in remaining
            if isinstance(e, TaskStatusUpdateEvent)
        ] == [TaskState.TASK_STATE_WORKING, TaskState.TASK_STATE_CANCELED]
    finally:
        never.set()
        second_update_ready.set()
        if sub is not None:
            await sub.aclose()
        if send_task is not None:
            send_task.cancel()
            try:
                await send_task
            except BaseException:
                pass
        await handler.aclose()


@pytest.mark.timeout(5)
@pytest.mark.asyncio
@pytest.mark.parametrize('streaming', [False, True])
async def test_new_task_calls_request_context_builder_once(
    streaming: bool,
) -> None:
    """New tasks build RequestContext once, preserving generated IDs and referred reads."""
    from a2a.server.id_generator import IDGenerator, IDGeneratorContext

    class _SeqGen(IDGenerator):
        def __init__(self, prefix: str) -> None:
            self.prefix = prefix
            self.n = 0

        def generate(self, context: IDGeneratorContext) -> str:
            self.n += 1
            return f'{self.prefix}-{self.n}'

    class _CountingStore(InMemoryTaskStore):
        def __init__(self) -> None:
            super().__init__()
            self.get_calls: list[str] = []

        async def get(
            self, task_id: str, context: ServerCallContext | None = None
        ) -> Task | None:
            self.get_calls.append(task_id)
            return await super().get(task_id, context)

    builder_log: list[dict[str, object]] = []
    built_contexts: list[RequestContext] = []

    class _RecordingBuilder(SimpleRequestContextBuilder):
        async def build(
            self,
            context: ServerCallContext,
            params: SendMessageRequest | None = None,
            task_id: str | None = None,
            context_id: str | None = None,
            task: Task | None = None,
        ) -> RequestContext:
            builder_log.append(
                {
                    'task_id_is_none': task_id is None,
                    'context_id_is_none': context_id is None,
                    'msg_task_id_empty': (
                        not params.message.task_id if params else None
                    ),
                }
            )
            ctx = await super().build(
                context=context,
                params=params,
                task_id=task_id,
                context_id=context_id,
                task=task,
            )
            built_contexts.append(ctx)
            return ctx

    seen_contexts: list[RequestContext] = []

    class _InspectAgent(AgentExecutor):
        async def execute(self, context: RequestContext, event_queue) -> None:
            seen_contexts.append(context)
            task = new_task_from_user_message(context.message)
            await event_queue.enqueue_event(task)
            await TaskUpdater(event_queue, task.id, task.context_id).complete()

        async def cancel(self, context, event_queue) -> None:
            pass

    store = _CountingStore()
    await store.save(
        Task(
            id='ref-1',
            context_id='c-ref',
            status=TaskStatus(state=TaskState.TASK_STATE_COMPLETED),
        ),
        ServerCallContext(),
    )
    tgen = _SeqGen('task')
    cgen = _SeqGen('ctx')
    handler = DefaultRequestHandlerV2(
        agent_executor=_InspectAgent(),
        task_store=store,
        agent_card=create_default_agent_card(),
        request_context_builder=_RecordingBuilder(
            should_populate_referred_tasks=True,
            task_store=store,
            task_id_generator=tgen,
            context_id_generator=cgen,
        ),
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
        if streaming:
            events = [
                e
                async for e in handler.on_message_send_stream(
                    params, ServerCallContext()
                )
            ]
            assert events
        else:
            result = await handler.on_message_send(params, ServerCallContext())
            assert isinstance(result, Task)
            assert result.id == 'task-1'
            assert result.context_id == 'ctx-1'

        assert builder_log == [
            {
                'task_id_is_none': True,
                'context_id_is_none': True,
                'msg_task_id_empty': True,
            }
        ]
        assert tgen.n == 1
        assert cgen.n == 1
        assert store.get_calls.count('ref-1') == 1
        assert len(seen_contexts) == 1
        assert seen_contexts[0] is built_contexts[0]
        assert seen_contexts[0].task_id == 'task-1'
        assert seen_contexts[0].context_id == 'ctx-1'
        assert seen_contexts[0].message is not None
        assert seen_contexts[0].message.task_id == 'task-1'
        assert seen_contexts[0].message.context_id == 'ctx-1'
        assert [t.id for t in seen_contexts[0].related_tasks] == ['ref-1']
        assert params.message.task_id == 'task-1'
        assert params.message.context_id == 'ctx-1'
        assert handler._prepared_contexts == {}
    finally:
        await handler.aclose()


@pytest.mark.timeout(5)
@pytest.mark.asyncio
@pytest.mark.parametrize('streaming', [False, True])
async def test_forwarded_new_task_preserves_generated_ids(
    streaming: bool,
) -> None:
    """When a new task is forwarded to another replica, the owner keeps both generated IDs."""
    from a2a.server.cluster import (
        StoredTask,
        TaskEventStream,
        VersionedTaskStore,
    )
    from a2a.server.cluster.work_queue import (
        LOCAL_CLAIM,
        TaskWorker,
        WorkItem,
        WorkQueue,
    )
    from a2a.server.id_generator import IDGenerator, IDGeneratorContext

    class _SeqGen(IDGenerator):
        def __init__(self, prefix: str) -> None:
            self.prefix = prefix
            self.n = 0

        def generate(self, context: IDGeneratorContext) -> str:
            self.n += 1
            return f'{self.prefix}-{self.n}'

    class _VersionedMemoryStore(VersionedTaskStore):
        def __init__(self) -> None:
            self._tasks: dict[str, tuple[Task, int]] = {}

        async def save(
            self,
            task: Task,
            *,
            event,
            prev,
            prev_version: TaskVersion,
            context: ServerCallContext,
        ) -> TaskVersion:
            del event, prev, prev_version, context
            copy = Task()
            copy.CopyFrom(task)
            next_v = self._tasks.get(task.id, (None, 0))[1] + 1
            self._tasks[task.id] = (copy, next_v)
            return TaskVersion(next_v)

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

        async def list(self, params, context):
            del params, context
            return ListTasksResponse()

        async def delete(self, task_id: str, context: ServerCallContext):
            del context
            self._tasks.pop(task_id, None)

    class _ReplayingEventStream(TaskEventStream):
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
        ):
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

    class _ForwardingQueue(WorkQueue):
        def __init__(self, target_queue: '_TargetQueue') -> None:
            self._target = target_queue
            self._worker: TaskWorker | None = None

        def register(self, worker: TaskWorker) -> None:
            self._worker = worker

        async def submit(self, item: WorkItem) -> Admission:
            assert isinstance(item.request, SendMessageRequest)
            raw = item.request.SerializeToString()
            copy = SendMessageRequest()
            copy.ParseFromString(raw)
            forwarded_item = WorkItem(
                task_id=item.task_id,
                request=copy,
                call_context=item.call_context,
                streaming=item.streaming,
                forwarded=True,
            )
            assert self._target.worker is not None
            return await self._target.worker.handle(forwarded_item, LOCAL_CLAIM)

    class _TargetQueue(WorkQueue):
        def __init__(self) -> None:
            self.worker: TaskWorker | None = None

        def register(self, worker: TaskWorker) -> None:
            self.worker = worker

        async def submit(self, item: WorkItem) -> Admission:
            assert self.worker is not None
            return await self.worker.handle(item, LOCAL_CLAIM)

    seen_on_owner: list[tuple[str | None, str | None, str, str]] = []

    class _OwnerAgent(AgentExecutor):
        async def execute(self, context: RequestContext, event_queue) -> None:
            assert context.message is not None
            seen_on_owner.append(
                (
                    context.task_id,
                    context.context_id,
                    context.message.task_id,
                    context.message.context_id,
                )
            )
            task = new_task_from_user_message(context.message)
            await event_queue.enqueue_event(task)
            await TaskUpdater(event_queue, task.id, task.context_id).complete()

        async def cancel(self, context, event_queue) -> None:
            pass

    shared_store = _VersionedMemoryStore()
    shared_stream = _ReplayingEventStream()
    target_queue = _TargetQueue()
    front_queue = _ForwardingQueue(target_queue)

    tgen_owner = _SeqGen('owner-task')
    cgen_owner = _SeqGen('owner-ctx')
    tgen_front = _SeqGen('front-task')
    cgen_front = _SeqGen('front-ctx')

    owner = DefaultRequestHandlerV2(
        agent_executor=_OwnerAgent(),
        task_store=shared_store,
        agent_card=create_default_agent_card(),
        request_context_builder=SimpleRequestContextBuilder(
            task_id_generator=tgen_owner,
            context_id_generator=cgen_owner,
        ),
        event_stream=shared_stream,
        work_queue=target_queue,
    )
    front = DefaultRequestHandlerV2(
        agent_executor=_OwnerAgent(),
        task_store=shared_store,
        agent_card=create_default_agent_card(),
        request_context_builder=SimpleRequestContextBuilder(
            task_id_generator=tgen_front,
            context_id_generator=cgen_front,
        ),
        event_stream=shared_stream,
        work_queue=front_queue,
    )
    try:
        params = SendMessageRequest(
            message=Message(
                message_id='m-fwd-new',
                role=Role.ROLE_USER,
                parts=[Part(text='hello')],
            )
        )
        if streaming:
            events = [
                e
                async for e in front.on_message_send_stream(
                    params, ServerCallContext()
                )
            ]
            assert events
            assert isinstance(events[0], Task)
            assert events[0].id == 'front-task-1'
            assert events[0].context_id == 'front-ctx-1'
        else:
            result = await front.on_message_send(params, ServerCallContext())
            assert isinstance(result, Task)
            assert result.id == 'front-task-1'
            assert result.context_id == 'front-ctx-1'

        assert tgen_front.n == 1
        assert cgen_front.n == 1
        assert tgen_owner.n == 0
        assert cgen_owner.n == 0
        assert seen_on_owner == [
            ('front-task-1', 'front-ctx-1', 'front-task-1', 'front-ctx-1')
        ]
        assert params.message.task_id == 'front-task-1'
        assert params.message.context_id == 'front-ctx-1'
        assert front._prepared_contexts == {}
    finally:
        await front.aclose()
        await owner.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(5)
async def test_cancel_updater_under_contention_ends_canceled_and_notifies_stream() -> (
    None
):
    """An executor calling TaskUpdater.cancel() inside cancel() while save()
    conflicts must end CANCELED (not FAILED) and deliver CANCELED to local
    streaming callers."""
    from a2a.server.cluster import (
        ConcurrentTaskModificationError,
        StoredTask,
        TaskVersion,
        VersionedTaskStore,
    )

    update_done = asyncio.Event()
    working_saved = asyncio.Event()
    never = asyncio.Event()

    class _CancelConflictStore(VersionedTaskStore):
        def __init__(self) -> None:
            self._task: Task | None = None
            self._version = 0
            self.conflict_only_canceled = False

        async def save(
            self,
            task: Task,
            *,
            event,
            prev,
            prev_version: TaskVersion,
            context: ServerCallContext,
        ) -> TaskVersion:
            if (
                self.conflict_only_canceled
                and task.status.state == TaskState.TASK_STATE_CANCELED
            ):
                raise ConcurrentTaskModificationError(task.id)
            copy = Task()
            copy.CopyFrom(task)
            self._task = copy
            self._version += 1
            if copy.status.state == TaskState.TASK_STATE_WORKING:
                working_saved.set()
            return TaskVersion(self._version)

        async def update(
            self, task_id: str, change, *, context: ServerCallContext
        ) -> StoredTask | None:
            if self._task is None:
                return None
            copy = Task()
            copy.CopyFrom(self._task)
            ev = change(copy)
            if ev is None:
                return StoredTask(copy, TaskVersion(self._version))
            self._task = copy
            self._version += 1
            update_done.set()
            return StoredTask(copy, TaskVersion(self._version))

        async def get(
            self, task_id: str, context: ServerCallContext
        ) -> StoredTask | None:
            if self._task is None or self._task.id != task_id:
                return None
            copy = Task()
            copy.CopyFrom(self._task)
            return StoredTask(copy, TaskVersion(self._version))

        async def list(self, params, context):
            return ListTasksResponse()

        async def delete(self, task_id: str, context: ServerCallContext):
            pass

    class _UpdaterCancelAgent(AgentExecutor):
        async def execute(self, context: RequestContext, event_queue) -> None:
            assert context.message is not None
            task = new_task_from_user_message(context.message)
            await event_queue.enqueue_event(task)
            updater = TaskUpdater(event_queue, task.id, task.context_id)
            await updater.start_work()
            await never.wait()

        async def cancel(self, context: RequestContext, event_queue) -> None:
            updater = TaskUpdater(
                event_queue, context.task_id or '', context.context_id or ''
            )
            await updater.cancel()
            # Keep cancel() in flight while the consumer handles the conflict.
            await asyncio.wait_for(update_done.wait(), timeout=2.0)

    store = _CancelConflictStore()
    handler = DefaultRequestHandlerV2(
        agent_executor=_UpdaterCancelAgent(),
        task_store=store,
        agent_card=create_default_agent_card(),
    )
    stream_states: list[TaskState] = []
    drainer: asyncio.Task[None] | None = None
    try:
        stream = handler.on_message_send_stream(
            SendMessageRequest(
                message=Message(
                    message_id='m-cancel-updater',
                    role=Role.ROLE_USER,
                    parts=[Part(text='go')],
                )
            ),
            ServerCallContext(),
        )
        first = await asyncio.wait_for(anext(stream), timeout=2.0)
        assert isinstance(first, Task)
        stream_states.append(first.status.state)

        async def _drain() -> None:
            async for ev in stream:
                if isinstance(ev, Task | TaskStatusUpdateEvent):
                    stream_states.append(ev.status.state)

        drainer = asyncio.create_task(_drain())
        await asyncio.wait_for(working_saved.wait(), timeout=2.0)

        store.conflict_only_canceled = True
        result = await asyncio.wait_for(
            handler.on_cancel_task(
                CancelTaskRequest(id=first.id), ServerCallContext()
            ),
            timeout=2.0,
        )
        await asyncio.wait_for(drainer, timeout=2.0)

        assert result is not None
        assert result.status.state == TaskState.TASK_STATE_CANCELED
        stored = await store.get(first.id, ServerCallContext())
        assert stored is not None
        assert stored.task.status.state == TaskState.TASK_STATE_CANCELED
        assert stream_states == [
            TaskState.TASK_STATE_SUBMITTED,
            TaskState.TASK_STATE_WORKING,
            TaskState.TASK_STATE_CANCELED,
        ]
    finally:
        never.set()
        update_done.set()
        if drainer is not None and not drainer.done():
            drainer.cancel()
            with contextlib.suppress(BaseException):
                await drainer
        await handler.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(5)
async def test_blocking_send_observes_canceled_when_cas_conflicts() -> None:
    """A blocking on_message_send must return CANCELED (not InternalError)
    when cancellation falls back to store.update() under CAS contention."""
    from a2a.server.cluster import (
        ConcurrentTaskModificationError,
        StoredTask,
        TaskVersion,
        VersionedTaskStore,
    )

    working_saved = asyncio.Event()
    never = asyncio.Event()

    class _ConflictSaveStore(VersionedTaskStore):
        def __init__(self) -> None:
            self._task: Task | None = None
            self._version = 0
            self.conflict = False

        async def save(
            self,
            task: Task,
            *,
            event,
            prev,
            prev_version: TaskVersion,
            context: ServerCallContext,
        ) -> TaskVersion:
            if self.conflict:
                raise ConcurrentTaskModificationError(task.id)
            copy = Task()
            copy.CopyFrom(task)
            self._task = copy
            self._version += 1
            if copy.status.state == TaskState.TASK_STATE_WORKING:
                working_saved.set()
            return TaskVersion(self._version)

        async def update(
            self, task_id: str, change, *, context: ServerCallContext
        ) -> StoredTask | None:
            if self._task is None:
                return None
            copy = Task()
            copy.CopyFrom(self._task)
            ev = change(copy)
            if ev is None:
                return StoredTask(copy, TaskVersion(self._version))
            self._task = copy
            self._version += 1
            return StoredTask(copy, TaskVersion(self._version))

        async def get(
            self, task_id: str, context: ServerCallContext
        ) -> StoredTask | None:
            if self._task is None or self._task.id != task_id:
                return None
            copy = Task()
            copy.CopyFrom(self._task)
            return StoredTask(copy, TaskVersion(self._version))

        async def list(self, params, context):
            return ListTasksResponse()

        async def delete(self, task_id: str, context: ServerCallContext):
            pass

    class _BlockingAgent(AgentExecutor):
        async def execute(self, context: RequestContext, event_queue) -> None:
            assert context.message is not None
            task = new_task_from_user_message(context.message)
            await event_queue.enqueue_event(task)
            updater = TaskUpdater(event_queue, task.id, task.context_id)
            await updater.start_work()
            await never.wait()

        async def cancel(self, context: RequestContext, event_queue) -> None:
            pass

    store = _ConflictSaveStore()
    handler = DefaultRequestHandlerV2(
        agent_executor=_BlockingAgent(),
        task_store=store,
        agent_card=create_default_agent_card(),
    )
    send_task: asyncio.Task[Message | Task] | None = None
    try:
        send_task = asyncio.create_task(
            handler.on_message_send(
                SendMessageRequest(
                    message=Message(
                        message_id='m-blocking-cancel',
                        role=Role.ROLE_USER,
                        parts=[Part(text='go')],
                    )
                ),
                ServerCallContext(),
            )
        )
        await asyncio.wait_for(working_saved.wait(), timeout=2.0)
        assert store._task is not None
        task_id = store._task.id

        store.conflict = True
        cancel_res = await asyncio.wait_for(
            handler.on_cancel_task(
                CancelTaskRequest(id=task_id), ServerCallContext()
            ),
            timeout=2.0,
        )
        send_res = await asyncio.wait_for(send_task, timeout=2.0)

        assert cancel_res is not None
        assert cancel_res.status.state == TaskState.TASK_STATE_CANCELED
        assert isinstance(send_res, Task)
        assert send_res.status.state == TaskState.TASK_STATE_CANCELED
    finally:
        never.set()
        if send_task is not None and not send_task.done():
            send_task.cancel()
            with contextlib.suppress(BaseException):
                await send_task
        await handler.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    'interrupted_state',
    [TaskState.TASK_STATE_INPUT_REQUIRED, TaskState.TASK_STATE_AUTH_REQUIRED],
)
async def test_cancel_parked_interrupted_task_with_event_stream_invokes_executor_cancel(
    interrupted_state: TaskState,
) -> None:
    """With the default queue and an event_stream, cancelling an idle task
    parked in an interrupted state still runs AgentExecutor.cancel() and
    honors UnsupportedOperationError refusals."""
    from a2a.server.cluster import TaskEventStream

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
        ):
            if False:
                yield VersionedEvent(event=Task(), version=after)

        async def destroy(self, task_id: str) -> None:
            pass

    class _ParkedAgent(AgentExecutor):
        def __init__(self, *, reject_cancel: bool = False) -> None:
            self.cancel_calls = 0
            self._reject_cancel = reject_cancel

        async def execute(self, context: RequestContext, event_queue) -> None:
            assert context.message is not None
            task = new_task_from_user_message(context.message)
            await event_queue.enqueue_event(task)
            updater = TaskUpdater(event_queue, task.id, task.context_id)
            if interrupted_state == TaskState.TASK_STATE_INPUT_REQUIRED:
                await updater.requires_input()
            else:
                await updater.requires_auth()

        async def cancel(self, context: RequestContext, event_queue) -> None:
            self.cancel_calls += 1
            if self._reject_cancel:
                raise UnsupportedOperationError('cannot cancel')

    store = InMemoryTaskStore()
    stream = _NoopEventStream()

    agent = _ParkedAgent()
    handler = DefaultRequestHandlerV2(
        agent_executor=agent,
        task_store=store,
        agent_card=create_default_agent_card(),
        event_stream=stream,
    )
    try:
        res = await handler.on_message_send(
            SendMessageRequest(
                message=Message(
                    message_id='m-parked',
                    role=Role.ROLE_USER,
                    parts=[Part(text='hi')],
                )
            ),
            ServerCallContext(),
        )
        assert isinstance(res, Task)
        assert res.status.state == interrupted_state
        assert await _wait_for_release(handler, res.id)

        cancelled = await handler.on_cancel_task(
            CancelTaskRequest(id=res.id), ServerCallContext()
        )
        assert cancelled is not None
        assert cancelled.status.state == TaskState.TASK_STATE_CANCELED
        assert agent.cancel_calls == 1
    finally:
        await handler.aclose()

    rejecting_agent = _ParkedAgent(reject_cancel=True)
    rejecting_handler = DefaultRequestHandlerV2(
        agent_executor=rejecting_agent,
        task_store=store,
        agent_card=create_default_agent_card(),
        event_stream=stream,
    )
    try:
        res2 = await rejecting_handler.on_message_send(
            SendMessageRequest(
                message=Message(
                    message_id='m-parked-reject',
                    role=Role.ROLE_USER,
                    parts=[Part(text='hi')],
                )
            ),
            ServerCallContext(),
        )
        assert isinstance(res2, Task)
        assert await _wait_for_release(rejecting_handler, res2.id)

        with pytest.raises(TaskNotCancelableError):
            await rejecting_handler.on_cancel_task(
                CancelTaskRequest(id=res2.id), ServerCallContext()
            )
        assert rejecting_agent.cancel_calls == 1
    finally:
        await rejecting_handler.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(10)
@pytest.mark.parametrize('queue_kind', ['instance', 'subclass'])
async def test_cancel_always_uses_submit_for_user_supplied_in_memory_work_queue(
    queue_kind: str,
) -> None:
    """Any user-passed WorkQueue — including an InMemoryWorkQueue instance or
    subclass — must receive CancelTaskRequest through submit() rather than
    taking the direct store path."""
    from a2a.server.cluster import InMemoryWorkQueue, TaskEventStream
    from a2a.server.cluster.work_queue import WorkItem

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
        ):
            if False:
                yield VersionedEvent(event=Task(), version=after)

        async def destroy(self, task_id: str) -> None:
            pass

    class _SubclassQueue(InMemoryWorkQueue):
        def __init__(self) -> None:
            super().__init__()
            self.submitted: list[str] = []

        async def submit(self, item: WorkItem) -> Admission:
            self.submitted.append(type(item.request).__name__)
            return await super().submit(item)

    class _RecordingAgent(AgentExecutor):
        def __init__(self) -> None:
            self.cancel_calls = 0

        async def execute(self, context: RequestContext, event_queue) -> None:
            assert context.message is not None
            task = new_task_from_user_message(context.message)
            await event_queue.enqueue_event(task)
            await TaskUpdater(
                event_queue, task.id, task.context_id
            ).requires_input()

        async def cancel(self, context: RequestContext, event_queue) -> None:
            self.cancel_calls += 1

    store = InMemoryTaskStore()
    stream = _NoopEventStream()
    agent = _RecordingAgent()

    submitted: list[str] = []
    if queue_kind == 'subclass':
        wq: InMemoryWorkQueue = _SubclassQueue()
        submitted = wq.submitted
    else:
        wq = InMemoryWorkQueue()
        orig_submit = wq.submit

        async def _wrapped_submit(item: WorkItem) -> Admission:
            submitted.append(type(item.request).__name__)
            return await orig_submit(item)

        wq.submit = _wrapped_submit  # type: ignore[method-assign]

    handler = DefaultRequestHandlerV2(
        agent_executor=agent,
        task_store=store,
        agent_card=create_default_agent_card(),
        event_stream=stream,
        work_queue=wq,
    )
    try:
        # Parked INPUT_REQUIRED task: must route through submit().
        res = await handler.on_message_send(
            SendMessageRequest(
                message=Message(
                    message_id='m-wq-user',
                    role=Role.ROLE_USER,
                    parts=[Part(text='hi')],
                )
            ),
            ServerCallContext(),
        )
        assert isinstance(res, Task)
        assert await _wait_for_release(handler, res.id)

        c1 = await handler.on_cancel_task(
            CancelTaskRequest(id=res.id), ServerCallContext()
        )
        assert c1 is not None
        assert c1.status.state == TaskState.TASK_STATE_CANCELED

        # Non-interrupted WORKING task with no local ActiveTask: still goes
        # through submit() because work_queue was explicitly supplied.
        working_task = Task(
            id='t-working-explicit-wq',
            context_id='ctx-explicit-wq',
            status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
        )
        await store.save(working_task, ServerCallContext())

        c2 = await handler.on_cancel_task(
            CancelTaskRequest(id=working_task.id), ServerCallContext()
        )
        assert c2 is not None
        assert c2.status.state == TaskState.TASK_STATE_CANCELED

        assert submitted == [
            'SendMessageRequest',
            'CancelTaskRequest',
            'CancelTaskRequest',
        ]
        assert agent.cancel_calls == 2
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

    eng_a = _make_engine()
    eng_b = _make_engine()
    async with eng_a.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    t1_working = asyncio.Event()
    t1_gate = asyncio.Event()
    b_started = asyncio.Event()
    b_stop = asyncio.Event()
    a_cancel_calls = 0
    b_cancel_calls = 0

    class _AgentA(AgentExecutor):
        async def execute(self, context: RequestContext, event_queue) -> None:
            assert context.message is not None
            task = new_task_from_user_message(context.message)
            await event_queue.enqueue_event(task)
            updater = TaskUpdater(event_queue, task.id, task.context_id)
            await updater.start_work()
            t1_working.set()
            await t1_gate.wait()
            await updater.requires_input()

        async def cancel(self, context: RequestContext, event_queue) -> None:
            nonlocal a_cancel_calls
            a_cancel_calls += 1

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
            for i in range(200):
                if b_stop.is_set():
                    break
                await updater.update_status(
                    TaskState.TASK_STATE_WORKING,
                    updater.new_agent_message([Part(text=f'tick-{i}')]),
                )
                await asyncio.sleep(0.005)
            await updater.complete()

        async def cancel(self, context: RequestContext, event_queue) -> None:
            nonlocal b_cancel_calls
            b_cancel_calls += 1

    store_a = VersionedDatabaseTaskStore(engine=eng_a, create_table=False)
    stream_a = DatabaseTaskEventStream(
        engine=eng_a, create_table=False, poll_interval_s=0.02
    )
    handler_a = DefaultRequestHandlerV2(
        agent_executor=_AgentA(),
        task_store=store_a,
        agent_card=create_default_agent_card(),
        event_stream=stream_a,
    )
    store_b = VersionedDatabaseTaskStore(engine=eng_b, create_table=False)
    stream_b = DatabaseTaskEventStream(
        engine=eng_b, create_table=False, poll_interval_s=0.02
    )
    handler_b = DefaultRequestHandlerV2(
        agent_executor=_BusyWriterB(),
        task_store=store_b,
        agent_card=create_default_agent_card(),
        event_stream=stream_b,
    )

    sub_task: asyncio.Task[None] | None = None
    b_turn: asyncio.Task[Message | Task] | None = None
    paused_sub = None
    try:
        s1 = handler_a.on_message_send_stream(
            SendMessageRequest(
                message=Message(
                    message_id='m-turn1',
                    role=Role.ROLE_USER,
                    parts=[Part(text='turn1')],
                )
            ),
            ServerCallContext(),
        )
        first = await asyncio.wait_for(anext(s1), timeout=5.0)
        assert isinstance(first, Task)
        await asyncio.wait_for(t1_working.wait(), timeout=5.0)

        # Attach both an active reader and a paused passive subscriber on A.
        sub_a = handler_a.on_subscribe_to_task(
            SubscribeToTaskRequest(id=first.id), ServerCallContext()
        )
        first_sub = await asyncio.wait_for(anext(sub_a), timeout=5.0)
        assert isinstance(first_sub, Task)
        sub_a_states: list[TaskState] = [first_sub.status.state]

        paused_sub = handler_a.on_subscribe_to_task(
            SubscribeToTaskRequest(id=first.id), ServerCallContext()
        )
        first_paused = await asyncio.wait_for(anext(paused_sub), timeout=5.0)
        assert isinstance(first_paused, Task)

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
        for _ in range(200):
            if not local_a.has_active_turn:
                break
            await asyncio.sleep(0.005)
        assert not local_a.has_active_turn

        # Start turn 2 as a busy writer on B and wait until WORKING is persisted.
        b_turn = asyncio.create_task(
            handler_b.on_message_send(
                SendMessageRequest(
                    message=Message(
                        message_id='m-turn2',
                        task_id=first.id,
                        context_id=first.context_id,
                        role=Role.ROLE_USER,
                        parts=[Part(text='turn2')],
                    )
                ),
                ServerCallContext(),
            )
        )
        await asyncio.wait_for(b_started.wait(), timeout=5.0)
        for _ in range(200):
            stored = await store_a.get(first.id, ServerCallContext())
            if (
                stored is not None
                and stored.task.status.state == TaskState.TASK_STATE_WORKING
            ):
                break
            await asyncio.sleep(0.01)
        stored = await store_a.get(first.id, ServerCallContext())
        assert stored is not None
        assert stored.task.status.state == TaskState.TASK_STATE_WORKING

        # Cancel arrives on A (idle ActiveTask with local subscribers, including
        # a paused one): must take _cancel_remote, not call AgentA.cancel(),
        # beat BusyWriterB, and end local streams with CANCELED without hanging.
        cancel_res = await asyncio.wait_for(
            handler_a.on_cancel_task(
                CancelTaskRequest(id=first.id), ServerCallContext()
            ),
            timeout=5.0,
        )
        assert cancel_res is not None
        assert cancel_res.status.state == TaskState.TASK_STATE_CANCELED
        assert a_cancel_calls == 0
        assert b_cancel_calls == 0

        await asyncio.wait_for(sub_task, timeout=5.0)
        assert TaskState.TASK_STATE_CANCELED in sub_a_states

        paused_remaining = [
            ev.status.state
            async for ev in paused_sub
            if isinstance(ev, Task | TaskStatusUpdateEvent)
        ]
        assert TaskState.TASK_STATE_CANCELED in paused_remaining

        b_stop.set()
        b_res = await asyncio.wait_for(b_turn, timeout=5.0)
        assert isinstance(b_res, Task)
        assert b_res.status.state == TaskState.TASK_STATE_CANCELED
        assert await _wait_for_release(handler_a, first.id)
    finally:
        t1_gate.set()
        b_stop.set()
        if paused_sub is not None:
            await paused_sub.aclose()
        if sub_task is not None and not sub_task.done():
            sub_task.cancel()
            with contextlib.suppress(BaseException):
                await sub_task
        if b_turn is not None and not b_turn.done():
            b_turn.cancel()
            with contextlib.suppress(BaseException):
                await b_turn
        await handler_a.aclose()
        await handler_b.aclose()
        await eng_a.dispose()
        await eng_b.dispose()


@pytest.mark.timeout(5)
@pytest.mark.asyncio
async def test_cancel_during_active_task_start_allows_followup_send() -> None:
    """Cancelling a caller while ActiveTask.start() reads the store must not
    leave an unstarted task in the registry or wedge subsequent requests."""

    class _SlowGetStore(InMemoryTaskStore):
        def __init__(self) -> None:
            super().__init__()
            self.pause_get_count = 0
            self.get_calls = 0
            self.entered = asyncio.Event()
            self.release = asyncio.Event()

        async def get(
            self, task_id: str, context: ServerCallContext | None = None
        ) -> Task | None:
            self.get_calls += 1
            if self.get_calls == self.pause_get_count:
                self.entered.set()
                await self.release.wait()
            return await super().get(task_id, context)

    class _CompletingAgent(AgentExecutor):
        async def execute(self, context, event_queue) -> None:
            task = context.current_task
            if task is None:
                task = new_task_from_user_message(context.message)
                await event_queue.enqueue_event(task)
            await TaskUpdater(event_queue, task.id, task.context_id).complete()

        async def cancel(self, context, event_queue) -> None:
            return

    store = _SlowGetStore()
    tid = 'task-cancel-start'
    await store.save(
        Task(
            id=tid,
            context_id='ctx-1',
            status=TaskStatus(state=TaskState.TASK_STATE_INPUT_REQUIRED),
        ),
        ServerCallContext(),
    )
    handler = DefaultRequestHandlerV2(
        agent_executor=_CompletingAgent(),
        task_store=store,
        agent_card=create_default_agent_card(),
    )
    # Call 1 is in _validate_send; call 2 is in ActiveTask.start().
    store.pause_get_count = 2
    try:
        req1 = SendMessageRequest(
            message=Message(
                message_id='m-start-1',
                role=Role.ROLE_USER,
                task_id=tid,
                context_id='ctx-1',
                parts=[Part(text='hi')],
            )
        )
        t1 = asyncio.create_task(
            handler.on_message_send(req1, ServerCallContext())
        )
        await asyncio.wait_for(store.entered.wait(), timeout=2.0)
        t1.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await t1
        store.release.set()

        assert await handler._active_task_registry.get(tid) is None

        req2 = SendMessageRequest(
            message=Message(
                message_id='m-start-2',
                role=Role.ROLE_USER,
                task_id=tid,
                context_id='ctx-1',
                parts=[Part(text='retry')],
            )
        )
        res2 = await asyncio.wait_for(
            handler.on_message_send(req2, ServerCallContext()),
            timeout=2.0,
        )
        assert isinstance(res2, Task)
        assert res2.status.state == TaskState.TASK_STATE_COMPLETED

        with pytest.raises(TaskNotCancelableError):
            await asyncio.wait_for(
                handler.on_cancel_task(
                    CancelTaskRequest(id=tid), ServerCallContext()
                ),
                timeout=2.0,
            )
    finally:
        store.release.set()
        await handler.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize('failed_is_task', [False, True])
async def test_turn_events_raises_exception_when_failed_arrives_before_outcome(
    failed_is_task: bool,
) -> None:
    """Agent exception reaches forwarded stream even if FAILED arrives first."""
    loop = asyncio.get_running_loop()
    turn_start: asyncio.Future[TaskVersion] = loop.create_future()
    outcome: asyncio.Future[Outcome] = loop.create_future()
    turn_start.set_result(TaskVersion.MISSING)
    failed_yielded = asyncio.Event()

    async def log() -> AsyncIterator[VersionedEvent]:
        if failed_is_task:
            loop.call_soon(failed_yielded.set)
            yield VersionedEvent(
                event=Task(
                    id='t1',
                    context_id='c1',
                    status=TaskStatus(state=TaskState.TASK_STATE_FAILED),
                ),
                version=TaskVersion(1),
            )
        else:
            yield VersionedEvent(
                event=Task(
                    id='t1',
                    context_id='c1',
                    status=TaskStatus(state=TaskState.TASK_STATE_SUBMITTED),
                ),
                version=TaskVersion(1),
            )
            yield VersionedEvent(
                event=TaskStatusUpdateEvent(
                    task_id='t1',
                    context_id='c1',
                    status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
                ),
                version=TaskVersion(2),
            )
            loop.call_soon(failed_yielded.set)
            yield VersionedEvent(
                event=TaskStatusUpdateEvent(
                    task_id='t1',
                    context_id='c1',
                    status=TaskStatus(state=TaskState.TASK_STATE_FAILED),
                ),
                version=TaskVersion(3),
            )
        await asyncio.Event().wait()

    async def fail_outcome() -> None:
        await failed_yielded.wait()
        await asyncio.sleep(0)
        if not outcome.done():
            outcome.set_exception(RuntimeError('agent boom'))

    fail_task = asyncio.create_task(fail_outcome())
    admission = Admission(outcome=outcome, turn_start=turn_start)
    seen: list[TaskState] = []
    try:
        with pytest.raises(RuntimeError, match='agent boom'):
            async for event in _turn_events(
                log(),  # type: ignore[arg-type]
                admission,
                context=ServerCallContext(),
            ):
                if isinstance(event, Task | TaskStatusUpdateEvent):
                    seen.append(event.status.state)
    finally:
        await fail_task

    if failed_is_task:
        assert seen == []
    else:
        assert seen == [
            TaskState.TASK_STATE_SUBMITTED,
            TaskState.TASK_STATE_WORKING,
        ]


@pytest.mark.asyncio
async def test_turn_events_yields_clean_failed_when_outcome_succeeds() -> None:
    """Explicit FAILED status yields cleanly once outcome succeeds."""
    loop = asyncio.get_running_loop()
    turn_start: asyncio.Future[TaskVersion] = loop.create_future()
    outcome: asyncio.Future[Outcome] = loop.create_future()
    turn_start.set_result(TaskVersion.MISSING)
    failed_yielded = asyncio.Event()

    async def log() -> AsyncIterator[VersionedEvent]:
        yield VersionedEvent(
            event=Task(
                id='t1',
                context_id='c1',
                status=TaskStatus(state=TaskState.TASK_STATE_SUBMITTED),
            ),
            version=TaskVersion(1),
        )
        loop.call_soon(failed_yielded.set)
        yield VersionedEvent(
            event=TaskStatusUpdateEvent(
                task_id='t1',
                context_id='c1',
                status=TaskStatus(state=TaskState.TASK_STATE_FAILED),
            ),
            version=TaskVersion(2),
        )
        await asyncio.Event().wait()

    async def resolve_outcome() -> None:
        await failed_yielded.wait()
        await asyncio.sleep(0)
        if not outcome.done():
            outcome.set_result(
                Outcome(
                    start_version=TaskVersion.MISSING,
                    end_version=TaskVersion(2),
                )
            )

    resolve_task = asyncio.create_task(resolve_outcome())
    admission = Admission(outcome=outcome, turn_start=turn_start)
    try:
        events = [
            e
            async for e in _turn_events(
                log(),  # type: ignore[arg-type]
                admission,
                context=ServerCallContext(),
            )
        ]
    finally:
        await resolve_task

    assert [
        e.status.state
        for e in events
        if isinstance(e, Task | TaskStatusUpdateEvent)
    ] == [
        TaskState.TASK_STATE_SUBMITTED,
        TaskState.TASK_STATE_FAILED,
    ]


@pytest.mark.asyncio
async def test_turn_events_stops_at_message_update_at_end_version() -> None:
    """A TaskMessageUpdateEvent at end_version ends the turn without leaking later events."""
    loop = asyncio.get_running_loop()
    turn_start: asyncio.Future[TaskVersion] = loop.create_future()
    outcome: asyncio.Future[Outcome] = loop.create_future()

    # Hold Turn 1's events AND Turn 2's event before turn_start resolves so all
    # three sit in _LogReader._held together when outcome is already known.
    all_buffered = asyncio.Event()

    async def log() -> AsyncIterator[VersionedEvent]:
        yield VersionedEvent(
            event=TaskStatusUpdateEvent(
                task_id='t1',
                context_id='c1',
                status=TaskStatus(
                    state=TaskState.TASK_STATE_WORKING,
                    message=new_text_message('turn 1'),
                ),
            ),
            version=TaskVersion(2),
        )
        yield VersionedEvent(
            event=TaskMessageUpdateEvent(
                task_id='t1',
                context_id='c1',
                message=new_text_message('follow-up'),
            ),
            version=TaskVersion(3),
        )
        yield VersionedEvent(
            event=TaskStatusUpdateEvent(
                task_id='t1',
                context_id='c1',
                status=TaskStatus(
                    state=TaskState.TASK_STATE_WORKING,
                    message=new_text_message('turn 2 leaked'),
                ),
            ),
            version=TaskVersion(4),
        )
        all_buffered.set()
        await asyncio.Event().wait()

    async def release_bounds() -> None:
        await all_buffered.wait()
        outcome.set_result(
            Outcome(start_version=TaskVersion(1), end_version=TaskVersion(3))
        )
        turn_start.set_result(TaskVersion(1))

    release_task = asyncio.create_task(release_bounds())
    admission = Admission(outcome=outcome, turn_start=turn_start)
    try:
        events = await asyncio.wait_for(
            _collect(
                _turn_events(
                    log(),  # type: ignore[arg-type]
                    admission,
                    context=ServerCallContext(),
                )
            ),
            timeout=2.0,
        )
    finally:
        await release_task

    texts = [
        e.status.message.parts[0].text
        for e in events
        if isinstance(e, TaskStatusUpdateEvent) and e.status.HasField('message')
    ]
    assert texts == ['turn 1']


@pytest.mark.asyncio
async def test_turn_events_yields_message_update_at_end_version_for_1_1() -> (
    None
):
    """For a 1.1 context, a TaskMessageUpdateEvent at end_version is yielded,
    and the stream reads on past the turn's end until a terminal state."""
    loop = asyncio.get_running_loop()
    turn_start: asyncio.Future[TaskVersion] = loop.create_future()
    outcome: asyncio.Future[Outcome] = loop.create_future()
    all_buffered = asyncio.Event()

    async def log() -> AsyncIterator[VersionedEvent]:
        yield VersionedEvent(
            event=TaskStatusUpdateEvent(
                task_id='t1',
                context_id='c1',
                status=TaskStatus(
                    state=TaskState.TASK_STATE_WORKING,
                    message=new_text_message('turn 1'),
                ),
            ),
            version=TaskVersion(2),
        )
        yield VersionedEvent(
            event=TaskMessageUpdateEvent(
                task_id='t1',
                context_id='c1',
                message=new_text_message('follow-up'),
            ),
            version=TaskVersion(3),
        )
        yield VersionedEvent(
            event=TaskStatusUpdateEvent(
                task_id='t1',
                context_id='c1',
                status=TaskStatus(
                    state=TaskState.TASK_STATE_WORKING,
                    message=new_text_message('turn 2'),
                ),
            ),
            version=TaskVersion(4),
        )
        yield VersionedEvent(
            event=TaskStatusUpdateEvent(
                task_id='t1',
                context_id='c1',
                status=TaskStatus(state=TaskState.TASK_STATE_COMPLETED),
            ),
            version=TaskVersion(5),
        )
        all_buffered.set()
        await asyncio.Event().wait()

    async def release_bounds() -> None:
        await all_buffered.wait()
        outcome.set_result(
            Outcome(start_version=TaskVersion(1), end_version=TaskVersion(3))
        )
        turn_start.set_result(TaskVersion(1))

    release_task = asyncio.create_task(release_bounds())
    admission = Admission(outcome=outcome, turn_start=turn_start)
    try:
        events = await asyncio.wait_for(
            _collect(
                _turn_events(
                    log(),  # type: ignore[arg-type]
                    admission,
                    context=ServerCallContext(protocol_version='1.1'),
                )
            ),
            timeout=2.0,
        )
    finally:
        await release_task

    assert [type(e) for e in events] == [
        TaskStatusUpdateEvent,
        TaskMessageUpdateEvent,
        TaskStatusUpdateEvent,
        TaskStatusUpdateEvent,
    ]
    assert events[0].status.message.parts[0].text == 'turn 1'
    assert events[1].message.parts[0].text == 'follow-up'
    assert events[2].status.message.parts[0].text == 'turn 2'
    assert events[3].status.state == TaskState.TASK_STATE_COMPLETED


@pytest.mark.asyncio
async def test_turn_events_does_not_yield_events_past_known_end_version() -> (
    None
):
    """Events past a known end_version are not yielded, including zero-event turns."""
    loop = asyncio.get_running_loop()

    # Case 1: outcome resolves with end_version=2 while v3 is next in the log.
    turn_start1: asyncio.Future[TaskVersion] = loop.create_future()
    outcome1: asyncio.Future[Outcome] = loop.create_future()
    buffered1 = asyncio.Event()

    async def log1() -> AsyncIterator[VersionedEvent]:
        yield VersionedEvent(
            event=TaskStatusUpdateEvent(
                task_id='t1',
                context_id='c1',
                status=TaskStatus(
                    state=TaskState.TASK_STATE_WORKING,
                    message=new_text_message('turn 1'),
                ),
            ),
            version=TaskVersion(2),
        )
        yield VersionedEvent(
            event=TaskStatusUpdateEvent(
                task_id='t1',
                context_id='c1',
                status=TaskStatus(
                    state=TaskState.TASK_STATE_WORKING,
                    message=new_text_message('turn 2 leaked'),
                ),
            ),
            version=TaskVersion(4),
        )
        buffered1.set()
        await asyncio.Event().wait()

    async def release1() -> None:
        await buffered1.wait()
        # end_version=3 (e.g., an unpublished or skipped version), v4 is past it.
        outcome1.set_result(
            Outcome(start_version=TaskVersion(1), end_version=TaskVersion(3))
        )
        turn_start1.set_result(TaskVersion(1))

    t1 = asyncio.create_task(release1())
    try:
        events1 = await asyncio.wait_for(
            _collect(
                _turn_events(
                    log1(),  # type: ignore[arg-type]
                    Admission(outcome=outcome1, turn_start=turn_start1),
                    context=ServerCallContext(),
                )
            ),
            timeout=2.0,
        )
    finally:
        await t1

    texts1 = [
        e.status.message.parts[0].text
        for e in events1
        if isinstance(e, TaskStatusUpdateEvent) and e.status.HasField('message')
    ]
    assert texts1 == ['turn 1']

    # Case 2: zero-event turn (end_version == start) with a later turn buffered.
    turn_start2: asyncio.Future[TaskVersion] = loop.create_future()
    outcome2: asyncio.Future[Outcome] = loop.create_future()
    buffered2 = asyncio.Event()

    async def log2() -> AsyncIterator[VersionedEvent]:
        yield VersionedEvent(
            event=TaskStatusUpdateEvent(
                task_id='t1',
                context_id='c1',
                status=TaskStatus(
                    state=TaskState.TASK_STATE_WORKING,
                    message=new_text_message('turn 2 leaked'),
                ),
            ),
            version=TaskVersion(2),
        )
        buffered2.set()
        await asyncio.Event().wait()

    async def release2() -> None:
        await buffered2.wait()
        outcome2.set_result(
            Outcome(start_version=TaskVersion(1), end_version=TaskVersion(1))
        )
        turn_start2.set_result(TaskVersion(1))

    t2 = asyncio.create_task(release2())
    try:
        events2 = await asyncio.wait_for(
            _collect(
                _turn_events(
                    log2(),  # type: ignore[arg-type]
                    Admission(outcome=outcome2, turn_start=turn_start2),
                    context=ServerCallContext(),
                )
            ),
            timeout=2.0,
        )
    finally:
        await t2

    assert events2 == []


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
        # The cancel already waits on the task when its admission returns:
        # one pending user for the admission's hold, one for the cancel.
        active_task = await handler._active_task_registry.get(task.id)
        assert active_task is not None
        assert active_task._pending_users == 2
        with contextlib.suppress(Exception):
            send = await handler._work_queue.submit(
                WorkItem(
                    task_id=task.id,
                    request=_text_request('after cancel', task),
                    call_context=context,
                )
            )
            await send.outcome
        canceled = (await cancel.outcome).result
        stored = await task_store.get(task.id, context)
    finally:
        await handler.aclose()

    assert agent.executed == ['init']
    assert canceled.status.state == TaskState.TASK_STATE_CANCELED
    assert stored is not None
    assert stored.status.state == TaskState.TASK_STATE_CANCELED


@pytest.mark.asyncio
async def test_unary_send_is_queued_when_submit_returns() -> None:
    """The work queue gets the admission only once the turn is queued."""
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
        admission = await handler._work_queue.submit(
            WorkItem(
                task_id=task.id,
                request=_text_request('next', task),
                call_context=context,
            )
        )
        active_task = await handler._active_task_registry.get(task.id)
        assert active_task is not None
        assert active_task.has_active_turn
        await admission.outcome
    finally:
        await handler.aclose()


@pytest.mark.asyncio
async def test_unread_stream_admission_detaches_when_closed() -> None:
    """Closing a local stream admission that was never read detaches it."""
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
        admission = await handler._work_queue.submit(
            WorkItem(
                task_id=task.id,
                request=_text_request('unread', task),
                call_context=context,
                streaming=True,
            )
        )
        active_task = await handler._active_task_registry.get(task.id)
        assert active_task is not None
        attached = active_task._reference_count
        assert admission.events is not None
        await admission.events.aclose()
        assert active_task._reference_count == attached - 1
        # The queued turn still runs, and the task takes later messages.
        result = await handler.on_message_send(
            _text_request('next', task), context
        )
    finally:
        await handler.aclose()

    assert isinstance(result, Task)
    assert agent.executed == ['init', 'unread', 'next']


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


@pytest.mark.asyncio
async def test_streaming_send_reads_the_task_as_often_as_unary_send() -> None:
    """A streaming send adds no store read of its own, for a new task and
    for a follow-up."""

    async def run(streaming: bool) -> tuple[int, int]:
        store = _GetCountingStore()
        handler = DefaultRequestHandlerV2(
            agent_executor=_InterruptingAgent(complete_on_follow_up=True),
            task_store=store,
            agent_card=create_default_agent_card(),
        )
        context = create_server_call_context()

        async def send(request: SendMessageRequest) -> Task:
            if not streaming:
                result = await handler.on_message_send(request, context)
                assert isinstance(result, Task)
                return result
            events = [
                event
                async for event in handler.on_message_send_stream(
                    request, context
                )
            ]
            task_id = request.message.task_id
            if not task_id:
                assert isinstance(events[0], Task)
                task_id = events[0].id
            stored = await InMemoryTaskStore.get(store, task_id, context)
            assert stored is not None
            return stored

        try:
            task = await send(_text_request('book a flight'))
            new_task_reads = store.get_calls.count(task.id)
            assert await _wait_for_release(handler, task.id)
            store.get_calls.clear()
            await send(_text_request('Friday', task))
            follow_up_reads = store.get_calls.count(task.id)
        finally:
            await handler.aclose()
        return new_task_reads, follow_up_reads

    assert await run(streaming=True) == await run(streaming=False)


@pytest.mark.asyncio
@pytest.mark.parametrize('streaming', [False, True])
async def test_unsafe_push_url_on_missing_task_raises_task_not_found(
    streaming: bool,
) -> None:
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
    request = _text_request('hi')
    request.message.task_id = 'missing-task'
    request.configuration.task_push_notification_config.url = (
        'http://169.254.169.254/'
    )
    try:
        with pytest.raises(TaskNotFoundError):
            if streaming:
                async for _ in handler.on_message_send_stream(
                    request, create_server_call_context()
                ):
                    pass
            else:
                await handler.on_message_send(
                    request, create_server_call_context()
                )
        # The policy still applies to a new task.
        request.message.task_id = ''
        with pytest.raises(InvalidParamsError):
            await handler.on_message_send(request, create_server_call_context())
    finally:
        await handler.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize('live', [False, True])
async def test_forwarded_events_clear_untracked_timeline_fields(
    live: bool,
) -> None:
    """Events read from the log for a forwarded turn lose untracked fields."""
    from a2a.server.cluster import TaskEventStream
    from a2a.types.a2a_pb2 import TaskArtifactUpdateEvent

    class _PreTimelineStore(InMemoryTaskStore):
        @property
        def tracks_timeline(self) -> bool:
            return False

    logged_task = Task(
        id='fwd',
        context_id='ctx',
        status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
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
    logged_artifact = TaskArtifactUpdateEvent(
        task_id='fwd',
        context_id='ctx',
        generation=3,
        artifact=Artifact(
            artifact_id='a',
            start_generation=1,
            end_generation=3,
            updated_at={'seconds': 2_000},
            role=Role.ROLE_AGENT,
        ),
    )

    async def _fake_turn_events(
        subscription, admission, *, live=False, context=None
    ):  # noqa: ANN001, ARG001
        yield logged_task
        yield logged_artifact

    stream = MagicMock(spec=TaskEventStream)
    stream.subscribe = MagicMock(return_value=MagicMock())
    handler = DefaultRequestHandlerV2(
        agent_executor=MagicMock(),
        task_store=_PreTimelineStore(),
        agent_card=create_default_agent_card(),
        event_stream=stream,
    )
    params = SendMessageRequest(message=Message(message_id='m', task_id='fwd'))
    with patch(
        'a2a.server.request_handlers.default_request_handler_v2._turn_events',
        _fake_turn_events,
    ):
        if live:
            events = [
                e
                async for e in handler.forwarded_live_new_task_events(
                    'fwd', MagicMock(), params, ServerCallContext()
                )
            ]
        else:
            events = [
                e
                async for e in handler._forwarded_events(  # noqa: SLF001
                    'fwd',
                    TaskVersion.MISSING,
                    MagicMock(),
                    params,
                    ServerCallContext(),
                )
            ]
    await handler.aclose()

    task, artifact_event = events
    assert task.generation == 2
    assert not task.timeline
    assert not task.HasField('created_at')
    assert task.artifacts[0].start_generation == 0
    assert task.artifacts[0].role == Role.ROLE_UNSPECIFIED
    assert artifact_event.generation == 3
    assert artifact_event.artifact.end_generation == 0
    assert not artifact_event.artifact.HasField('updated_at')
    assert artifact_event.artifact.role == Role.ROLE_UNSPECIFIED
