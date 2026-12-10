import asyncio
import contextvars
import logging
import time
import uuid

from datetime import datetime, timezone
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
from a2a.server.agent_execution.active_task_registry import ActiveTaskRegistry
from a2a.server.cluster.event_stream import VersionedEvent
from a2a.server.cluster.work_queue import Admission, Outcome
from a2a.server.context import ServerCallContext
from a2a.server.events import Event, EventQueue
from a2a.server.events.event_queue import EventQueueSource
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.request_handlers.default_request_handler import _turn_events
from a2a.server.tasks import (
    ConcurrentTaskModificationError,
    InMemoryPushNotificationConfigStore,
    InMemoryTaskStore,
    PushNotificationConfigStore,
    PushNotificationSender,
    StoredTask,
    TaskStore,
    TaskUpdater,
    TaskVersion,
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
    GetExtendedAgentCardRequest,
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
from a2a.utils.errors import A2AError
from a2a.utils.push_url_validator import (
    validate_push_notification_url,
)


pytestmark = pytest.mark.httpx2


def create_default_agent_card():
    """Provides a spec-compliant AgentCard with streaming and push notifications enabled."""
    return AgentCard(
        name='test_agent',
        description='Default test agent.',
        version='1.0',
        supported_interfaces=[
            AgentInterface(
                url='http://localhost:8000',
                protocol_binding='JSONRPC',
                protocol_version='1.0',
            )
        ],
        capabilities=AgentCapabilities(streaming=True, push_notifications=True),
        default_input_modes=['text/plain'],
        default_output_modes=['text/plain'],
        skills=[
            AgentSkill(
                id='test_skill',
                name='Test Skill',
                description='Default test skill.',
                tags=['test'],
            )
        ],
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
    handler = DefaultRequestHandler(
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
        assert stored.task.status.state == TaskState.TASK_STATE_FAILED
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

    async def save(
        self,
        task: Task,
        *,
        event: Event | None = None,
        prev: Task | None = None,
        prev_version: TaskVersion,
        context: ServerCallContext,
    ) -> TaskVersion:
        if (
            task.status.state == TaskState.TASK_STATE_COMPLETED
            and not self.failed_save
        ):
            self.failed_save = True
            raise ConnectionError('database connection lost')
        return await super().save(
            task,
            event=event,
            prev=prev,
            prev_version=prev_version,
            context=context,
        )


@pytest.mark.asyncio
async def test_failed_terminal_save_records_failed_task() -> None:
    store = _FailCompletedSaveTaskStore()
    handler = DefaultRequestHandler(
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
    handler = DefaultRequestHandler(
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


def test_init_rejects_fourth_positional_argument():
    """Passing a 4th positional argument raises TypeError."""
    with pytest.raises(TypeError):
        DefaultRequestHandler(
            MockAgentExecutor(),
            InMemoryTaskStore(),
            create_default_agent_card(),
            object(),  # type: ignore[misc]
        )


@pytest.mark.asyncio
async def test_on_get_task_not_found():
    """Test on_get_task when task_store.get returns None."""
    mock_task_store = AsyncMock(spec=TaskStore)
    mock_task_store.get.return_value = None
    request_handler = DefaultRequestHandler(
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
    request_handler = DefaultRequestHandler(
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
    request_handler = DefaultRequestHandler(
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
    request_handler = DefaultRequestHandler(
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
    request_handler = DefaultRequestHandler(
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
    request_handler = DefaultRequestHandler(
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
    request_handler: DefaultRequestHandler,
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
    request_handler = DefaultRequestHandler(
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
    request_handler = DefaultRequestHandler(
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
    request_handler = DefaultRequestHandler(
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
    await task_store.save(
        task, prev_version=TaskVersion.MISSING, context=context
    )

    request_handler = DefaultRequestHandler(
        agent_executor=MockAgentExecutor(),
        task_store=task_store,
        push_config_store=push_config_store,
        push_url_validator=None,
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
    await task_store.save(
        task, prev_version=TaskVersion.MISSING, context=context
    )

    request_handler = DefaultRequestHandler(
        agent_executor=MockAgentExecutor(),
        task_store=task_store,
        push_config_store=push_config_store,
        push_url_validator=None,
        agent_card=create_default_agent_card(),
    )
    params = TaskPushNotificationConfig(
        task_id=task.id, url='http://example.com'
    )

    response = await request_handler.on_create_task_push_notification_config(
        params, context
    )

    assert (response.task_id, response.id) == (task.id, task.id)
    assert params.id == '', 'the request object must not be mutated'


@pytest.mark.asyncio
async def test_get_task_push_notification_config_no_store():
    """Test on_get_task_push_notification_config when _push_config_store is None."""
    request_handler = DefaultRequestHandler(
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
    request_handler = DefaultRequestHandler(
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
    mock_task_store.get.return_value = StoredTask(sample_task, TaskVersion(1))
    mock_push_store = AsyncMock(spec=PushNotificationConfigStore)
    mock_push_store.get_info.return_value = None
    request_handler = DefaultRequestHandler(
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
    mock_task_store.get.return_value = StoredTask(
        Task(id='task_1', context_id='ctx_1'), TaskVersion(1)
    )
    push_store = InMemoryPushNotificationConfigStore()
    request_handler = DefaultRequestHandler(
        agent_executor=MockAgentExecutor(),
        task_store=mock_task_store,
        push_config_store=push_store,
        push_url_validator=None,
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
    mock_task_store.get.return_value = StoredTask(
        Task(id='task_1', context_id='ctx_1'), TaskVersion(1)
    )
    push_store = InMemoryPushNotificationConfigStore()
    request_handler = DefaultRequestHandler(
        agent_executor=MockAgentExecutor(),
        task_store=mock_task_store,
        push_config_store=push_store,
        push_url_validator=None,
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
    request_handler = DefaultRequestHandler(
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
    request_handler = DefaultRequestHandler(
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
    request_handler = DefaultRequestHandler(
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
    request_handler = DefaultRequestHandler(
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
    mock_task_store.get.return_value = StoredTask(sample_task, TaskVersion(1))
    push_store = InMemoryPushNotificationConfigStore()
    request_handler = DefaultRequestHandler(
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
    mock_task_store.get.return_value = StoredTask(sample_task, TaskVersion(1))
    push_config1 = TaskPushNotificationConfig(
        task_id='task_1', id='config_1', url='http://example.com'
    )
    push_config2 = TaskPushNotificationConfig(
        task_id='task_1', id='config_2', url='http://example.com'
    )
    push_store = InMemoryPushNotificationConfigStore()
    context = create_server_call_context()
    await push_store.set_info('task_1', push_config1, context)
    await push_store.set_info('task_1', push_config2, context)
    await push_store.set_info('task_2', push_config1, context)
    request_handler = DefaultRequestHandler(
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
    mock_task_store.get.return_value = StoredTask(
        Task(id='task_1', context_id='ctx_1'), TaskVersion(1)
    )
    push_store = InMemoryPushNotificationConfigStore()
    request_handler = DefaultRequestHandler(
        agent_executor=MockAgentExecutor(),
        task_store=mock_task_store,
        push_config_store=push_store,
        push_url_validator=None,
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
    request_handler = DefaultRequestHandler(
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
    request_handler = DefaultRequestHandler(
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
    mock_task_store.get.return_value = StoredTask(sample_task, TaskVersion(1))
    push_store = InMemoryPushNotificationConfigStore()
    await push_store.set_info(
        'task_2',
        TaskPushNotificationConfig(id='config_1', url='http://example.com'),
        create_server_call_context(),
    )
    request_handler = DefaultRequestHandler(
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
    mock_task_store.get.return_value = StoredTask(sample_task, TaskVersion(1))
    push_config1 = TaskPushNotificationConfig(
        task_id='task_1', id='config_1', url='http://example.com'
    )
    push_config2 = TaskPushNotificationConfig(
        task_id='task_1', id='config_2', url='http://example.com'
    )
    push_store = InMemoryPushNotificationConfigStore()
    context = create_server_call_context()
    await push_store.set_info('task_1', push_config1, context)
    await push_store.set_info('task_1', push_config2, context)
    await push_store.set_info('task_2', push_config1, context)
    request_handler = DefaultRequestHandler(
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
    mock_task_store.get.return_value = StoredTask(sample_task, TaskVersion(1))
    push_config = TaskPushNotificationConfig(url='http://example.com')
    push_store = InMemoryPushNotificationConfigStore()
    context = create_server_call_context()
    await push_store.set_info('task_1', push_config, context)
    await push_store.set_info('task_1', push_config, context)
    request_handler = DefaultRequestHandler(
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
    card = create_default_agent_card()
    card.capabilities.push_notifications = False
    return DefaultRequestHandler(
        # HelloAgentExecutor reaches a terminal state; MockAgentExecutor
        # streams forever, so a blocking send against it never returns.
        agent_executor=HelloAgentExecutor(),
        task_store=InMemoryTaskStore(),
        agent_card=card,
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


def create_required_extension_handler(
    *, validate_required_extensions: bool | None = None
):
    """A handler whose card marks one extension as required."""
    kwargs: dict[str, Any] = {}
    if validate_required_extensions is not None:
        kwargs['validate_required_extensions'] = validate_required_extensions
    card = create_default_agent_card()
    card.capabilities.extended_agent_card = True
    card.capabilities.extensions.append(
        AgentExtension(uri=REQUIRED_EXTENSION, required=True)
    )
    return DefaultRequestHandler(
        agent_executor=HelloAgentExecutor(),
        task_store=InMemoryTaskStore(),
        agent_card=card,
        **kwargs,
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
async def test_on_message_send_rejects_missing_required_extension_by_default():
    """Required extension verification is enabled by default in 2.0."""
    handler = create_required_extension_handler()

    with pytest.raises(ExtensionSupportRequiredError):
        await handler.on_message_send(
            create_hello_request(), create_server_call_context()
        )


@pytest.mark.asyncio
async def test_on_message_send_accepts_requested_required_extension():
    handler = create_required_extension_handler()
    context = ServerCallContext(
        user=UnauthenticatedUser(),
        requested_extensions={REQUIRED_EXTENSION},
    )

    result = await handler.on_message_send(create_hello_request(), context)

    assert result is not None


@pytest.mark.asyncio
async def test_on_message_send_skips_required_extensions_when_opted_out():
    """Callers can explicitly opt out with validate_required_extensions=False."""
    handler = create_required_extension_handler(
        validate_required_extensions=False
    )

    result = await handler.on_message_send(
        create_hello_request(), create_server_call_context()
    )

    assert result is not None


@pytest.mark.asyncio
async def test_on_message_send_stream_rejects_missing_required_extension():
    handler = create_required_extension_handler()

    with pytest.raises(ExtensionSupportRequiredError):
        async for _ in handler.on_message_send_stream(
            create_hello_request(), create_server_call_context()
        ):
            pass


# Every other method, so a required extension guards the whole agent and not
# only new messages (spec section 3.3.4).
OTHER_METHOD_CALLS = [
    ('on_get_task', GetTaskRequest(id='missing')),
    ('on_list_tasks', ListTasksRequest()),
    ('on_cancel_task', CancelTaskRequest(id='missing')),
    (
        'on_create_task_push_notification_config',
        TaskPushNotificationConfig(task_id='missing', url='https://e.com/h'),
    ),
    (
        'on_get_task_push_notification_config',
        GetTaskPushNotificationConfigRequest(task_id='missing', id='c'),
    ),
    ('on_subscribe_to_task', SubscribeToTaskRequest(id='missing')),
    (
        'on_list_task_push_notification_configs',
        ListTaskPushNotificationConfigsRequest(task_id='missing'),
    ),
    (
        'on_delete_task_push_notification_config',
        DeleteTaskPushNotificationConfigRequest(task_id='missing', id='c'),
    ),
    ('on_get_extended_agent_card', GetExtendedAgentCardRequest()),
]


async def is_rejected_for_extensions(handler, method, params, context):
    """Calls one handler method and reports whether the extension check fired.

    Any other A2A error (TaskNotFoundError, an unsupported push store) is the
    method's own outcome; anything else fails the test.
    """
    try:
        result = getattr(handler, method)(params, context)
        if hasattr(result, '__aiter__'):
            async for _ in result:
                pass
        else:
            await result
    except ExtensionSupportRequiredError:
        return True
    except A2AError:
        return False
    return False


@pytest.mark.asyncio
@pytest.mark.parametrize(('method', 'params'), OTHER_METHOD_CALLS)
async def test_other_methods_reject_missing_required_extension_by_default(
    method, params
):
    handler = create_required_extension_handler()

    assert await is_rejected_for_extensions(
        handler, method, params, create_server_call_context()
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(('method', 'params'), OTHER_METHOD_CALLS)
async def test_other_methods_pass_requested_required_extension(method, params):
    handler = create_required_extension_handler()
    context = ServerCallContext(
        user=UnauthenticatedUser(),
        requested_extensions={REQUIRED_EXTENSION},
    )

    assert not await is_rejected_for_extensions(
        handler, method, params, context
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(('method', 'params'), OTHER_METHOD_CALLS)
async def test_other_methods_skip_required_extensions_when_opted_out(
    method, params
):
    handler = create_required_extension_handler(
        validate_required_extensions=False
    )

    assert not await is_rejected_for_extensions(
        handler, method, params, create_server_call_context()
    )


@pytest.mark.asyncio
async def test_on_message_send_stream_accepts_requested_and_opted_out_extension():
    """Streaming send succeeds when required extension is supplied or opted out."""
    handler = create_required_extension_handler()
    context = ServerCallContext(
        user=UnauthenticatedUser(),
        requested_extensions={REQUIRED_EXTENSION},
    )
    events = [
        ev
        async for ev in handler.on_message_send_stream(
            create_hello_request(), context
        )
    ]
    assert events

    opted_out = create_required_extension_handler(
        validate_required_extensions=False
    )
    events_opted_out = [
        ev
        async for ev in opted_out.on_message_send_stream(
            create_hello_request(), create_server_call_context()
        )
    ]
    assert events_opted_out


@pytest.mark.asyncio
async def test_optional_extension_allowed_by_default():
    """Extensions with required=False are not enforced under default validation."""
    card = create_default_agent_card()
    card.capabilities.extensions.append(
        AgentExtension(uri=REQUIRED_EXTENSION, required=False)
    )
    handler = DefaultRequestHandler(
        agent_executor=HelloAgentExecutor(),
        task_store=InMemoryTaskStore(),
        agent_card=card,
    )

    result = await handler.on_message_send(
        create_hello_request(), create_server_call_context()
    )
    assert result is not None


@pytest.mark.asyncio
async def test_capability_checks_precede_required_extension_check():
    """Unsupported capability errors take precedence over ExtensionSupportRequiredError."""
    card = create_default_agent_card()
    card.capabilities.streaming = False
    card.capabilities.push_notifications = False
    card.capabilities.extensions.append(
        AgentExtension(uri=REQUIRED_EXTENSION, required=True)
    )
    handler = DefaultRequestHandler(
        agent_executor=HelloAgentExecutor(),
        task_store=InMemoryTaskStore(),
        agent_card=card,
    )

    with pytest.raises(UnsupportedOperationError):
        async for _ in handler.on_message_send_stream(
            create_hello_request(), create_server_call_context()
        ):
            pass

    with pytest.raises(PushNotificationNotSupportedError):
        await handler.on_create_task_push_notification_config(
            TaskPushNotificationConfig(task_id='t1', url='https://e.com/h'),
            create_server_call_context(),
        )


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
    mock_task_store.get.return_value = StoredTask(terminal_task, TaskVersion(1))
    request_handler = DefaultRequestHandler(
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
        patch.object(
            TaskManager,
            'get_task',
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
    mock_task_store.get.return_value = StoredTask(terminal_task, TaskVersion(1))
    request_handler = DefaultRequestHandler(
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
        patch.object(
            TaskManager,
            'get_task',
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
    mock_task_store.get.return_value = StoredTask(task, TaskVersion(1))
    executor = HelloAgentExecutor()
    executor.execute = AsyncMock(wraps=executor.execute)
    request_handler = DefaultRequestHandler(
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
    mock_task_store.get.return_value = StoredTask(task, TaskVersion(1))
    mock_task_store.save.return_value = TaskVersion(1)
    request_handler = DefaultRequestHandler(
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
    request_handler = DefaultRequestHandler(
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
    mock_task_store.get.return_value = StoredTask(terminal_task, TaskVersion(1))
    request_handler = DefaultRequestHandler(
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

    request_handler = DefaultRequestHandler(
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
    request_handler = DefaultRequestHandler(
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
    request_handler = DefaultRequestHandler(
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
    request_handler = DefaultRequestHandler(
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
    request_handler = DefaultRequestHandler(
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

    request_handler = DefaultRequestHandler(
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
    stored = await task_store.get(result.id, context)
    assert stored is not None
    assert stored.task.history is not None and len(stored.task.history) > 1


@pytest.mark.asyncio
async def test_on_message_send_early_producer_exception_marks_task_failed_and_preserves_originating_message():
    task_store = InMemoryTaskStore()
    request_handler = DefaultRequestHandler(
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

    stored = await task_store.get(params.message.task_id, context)
    assert stored is not None
    stored_task = stored.task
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
    request_handler = DefaultRequestHandler(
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

    stored = await task_store.get(params.message.task_id, context)
    assert stored is not None
    assert stored.task.status.state == terminal_state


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
    request_handler = DefaultRequestHandler(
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
        stored = await task_store.get(agent_executor.task_id, context)
    finally:
        await engine.dispose()

    assert held
    assert stored is not None
    assert stored.task.status.state == TaskState.TASK_STATE_FAILED
    assert stored.task.metadata['agent_key'] == 'kept'


@pytest.mark.asyncio
async def test_on_message_send_failure_after_work_stamps_failure_time():
    """A task failing after it reported progress is stamped when it failed."""
    task_store = InMemoryTaskStore()
    agent_executor = WorksThenFailsAgentExecutor()
    request_handler = DefaultRequestHandler(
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
    stored = await task_store.get(agent_executor.task_id, context)
    assert stored is not None
    stored_task = stored.task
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
    await task_store.save(
        task, prev_version=TaskVersion.MISSING, context=context
    )
    request_handler = DefaultRequestHandler(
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

    stored = await task_store.get(task.id, context)
    assert stored is not None
    assert stored.task.status.state == TaskState.TASK_STATE_FAILED


@pytest.mark.asyncio
async def test_on_message_send_failed_task_does_not_hide_producer_exception() -> (
    None
):
    agent_executor = FailedStatusThenRaisesAgentExecutor()
    request_handler = DefaultRequestHandler(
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
    request_handler = DefaultRequestHandler(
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
    request_handler = DefaultRequestHandler(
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

    stored = await task_store.get(params.message.task_id, context)
    assert stored is not None
    stored_task = stored.task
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

    request_handler = DefaultRequestHandler(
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

    async def mock_subscribe(**kwargs):
        yield mismatched_task

    mock_active_task = MagicMock()
    mock_active_task.subscribe.side_effect = mock_subscribe
    mock_active_task.start = AsyncMock()
    mock_active_task.enqueue_request = AsyncMock()
    mock_active_task.release_if_idle = AsyncMock()

    with (
        patch.object(
            request_handler._active_task_registry,
            'get_or_create',
            return_value=mock_active_task,
        ),
        patch.object(
            TaskManager,
            'get_task',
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

    request_handler = DefaultRequestHandler(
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

    request_handler = DefaultRequestHandler(
        agent_executor=HelloAgentExecutor(),
        task_store=task_store,
        push_config_store=push_store,
        push_url_validator=None,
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

    request_handler = DefaultRequestHandler(
        agent_executor=HelloAgentExecutor(),
        task_store=task_store,
        push_config_store=push_store,
        push_url_validator=None,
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

    request_handler = DefaultRequestHandler(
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
    request_handler = DefaultRequestHandler(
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
    request_handler = DefaultRequestHandler(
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
    request_handler = DefaultRequestHandler(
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
    request_handler = DefaultRequestHandler(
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
    mock_task_store.get.return_value = StoredTask(
        Task(id='shared-task', context_id='ctx_1'), TaskVersion(1)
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

    request_handler = DefaultRequestHandler(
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
    mock_task_store.get.return_value = StoredTask(
        Task(id='shared-task', context_id='ctx_1'), TaskVersion(1)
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

    request_handler = DefaultRequestHandler(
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
    handler = DefaultRequestHandler(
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
    handler = DefaultRequestHandler(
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
    handler = DefaultRequestHandler(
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
    handler = DefaultRequestHandler(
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
    handler = DefaultRequestHandler(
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
    handler = DefaultRequestHandler(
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
            and alice_view.task.status.state
            == TaskState.TASK_STATE_INPUT_REQUIRED
        ):
            break
        await asyncio.sleep(0.01)
    assert alice_view is not None
    assert alice_view.task.status.state == TaskState.TASK_STATE_INPUT_REQUIRED

    # Bob (non-owner) is rejected...
    with pytest.raises(TaskNotFoundError):
        await handler.on_cancel_task(CancelTaskRequest(id=task_id), bob)

    # ...and Alice's task is untouched: still input-required, not CANCELED.
    alice_view = await store.get(task_id, alice)
    assert alice_view is not None
    assert alice_view.task.status.state == TaskState.TASK_STATE_INPUT_REQUIRED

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
    handler = DefaultRequestHandler(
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
    handler = DefaultRequestHandler(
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
    handler = DefaultRequestHandler(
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
    handler = DefaultRequestHandler(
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
    handler = DefaultRequestHandler(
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
    handler = DefaultRequestHandler(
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
    await task_store.save(
        task, prev_version=TaskVersion.MISSING, context=call_context
    )
    handler = DefaultRequestHandler(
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
    assert stored.task.context_id == task.context_id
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


def test_init_rejects_incomplete_agent_cards() -> None:
    """Cards missing REQUIRED fields raise AgentCardValidationError at init."""
    from a2a.utils.proto_utils import AgentCardValidationError

    with pytest.raises(
        AgentCardValidationError,
        match='agent_card passed to DefaultRequestHandler:',
    ):
        DefaultRequestHandler(
            agent_executor=MockAgentExecutor(),
            task_store=InMemoryTaskStore(),
            agent_card=AgentCard(name='incomplete'),
        )

    with pytest.raises(
        AgentCardValidationError,
        match='extended_agent_card passed to DefaultRequestHandler:',
    ):
        DefaultRequestHandler(
            agent_executor=MockAgentExecutor(),
            task_store=InMemoryTaskStore(),
            agent_card=_complete_agent_card(),
            extended_agent_card=AgentCard(),
        )


def test_init_accepts_complete_agent_cards() -> None:
    DefaultRequestHandler(
        agent_executor=MockAgentExecutor(),
        task_store=InMemoryTaskStore(),
        agent_card=_complete_agent_card(),
        extended_agent_card=_complete_agent_card(),
    )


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
    request_handler = DefaultRequestHandler(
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
    request_handler = DefaultRequestHandler(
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
    handler: DefaultRequestHandler, baseline: set[asyncio.Task]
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
    handler = DefaultRequestHandler(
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
    handler = DefaultRequestHandler(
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


def _interrupting_handler(agent: AgentExecutor) -> DefaultRequestHandler:
    return DefaultRequestHandler(
        agent_executor=agent,
        task_store=InMemoryTaskStore(),
        agent_card=create_default_agent_card(),
    )


async def _send(
    handler: DefaultRequestHandler, text: str, task: Task | None = None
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


async def _wait_for_release(
    handler: DefaultRequestHandler, task_id: str, timeout: float = 2.0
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
async def test_interrupted_task_is_released_when_idle(
    state: TaskState,
) -> None:
    """A parked task's runtime is released, but the stored task is kept."""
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
    for _ in range(100):
        if handler._active_task_registry._active_tasks:
            break
        await asyncio.sleep(0.01)
    task_id = next(iter(handler._active_task_registry._active_tasks))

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
        task.id, call_context=create_server_call_context()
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

    async def execute(self, context: RequestContext, event_queue: EventQueue):
        if context.current_task is None:
            await event_queue.enqueue_event(
                new_task_from_user_message(context.message)
            )
        updater = TaskUpdater(
            event_queue, context.task_id or '', context.context_id or ''
        )
        await updater.start_work()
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

    second = asyncio.create_task(_send(handler, 'm2', task))
    await asyncio.sleep(0.1)
    third = asyncio.create_task(_send(handler, 'm3', task))
    await asyncio.sleep(0.1)
    agent.gate.set()
    r2, r3 = await asyncio.gather(second, third)

    assert r2.status.message.parts[0].text.startswith('reply:')
    assert r3.status.message.parts[0].text.startswith('reply:')
    assert r2.status.message.parts[0].text != r3.status.message.parts[0].text
    await handler.aclose()


class SilentExecutor(AgentExecutor):
    """Returns normally without producing any event (issue #1330)."""

    async def execute(self, context: RequestContext, event_queue: EventQueue):
        return None

    async def cancel(self, context: RequestContext, event_queue: EventQueue):
        pass


@pytest.mark.asyncio
async def test_on_message_send_raises_when_agent_produces_no_events():
    """A silent executor must fail fast instead of hanging forever (#1330)."""
    request_handler = DefaultRequestHandler(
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
    request_handler = DefaultRequestHandler(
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


@pytest.mark.asyncio
async def test_on_cancel_task_already_terminal():
    """Test on_cancel_task when the task is already in a terminal state."""
    mock_task_store = AsyncMock(spec=TaskStore)
    mock_task_store.get.return_value = StoredTask(
        create_sample_task(
            task_id='finished_task', status_state=TaskState.TASK_STATE_FAILED
        ),
        TaskVersion(1),
    )
    mock_agent_executor = AsyncMock(spec=AgentExecutor)
    request_handler = DefaultRequestHandler(
        agent_executor=mock_agent_executor,
        task_store=mock_task_store,
        agent_card=create_default_agent_card(),
    )

    with pytest.raises(TaskNotCancelableError):
        await request_handler.on_cancel_task(
            CancelTaskRequest(id='finished_task'), create_server_call_context()
        )

    mock_agent_executor.cancel.assert_not_awaited()


@pytest.mark.asyncio
async def test_on_message_send_stream_limit_history():
    task_store = InMemoryTaskStore()

    request_handler = DefaultRequestHandler(
        agent_executor=HelloAgentExecutor(),
        task_store=task_store,
        agent_card=create_default_agent_card(),
    )
    params = SendMessageRequest(
        message=Message(
            role=Role.ROLE_USER,
            message_id='msg_stream',
            parts=[Part(text='Hi')],
        ),
        configuration=SendMessageConfiguration(
            accepted_output_modes=['text/plain'],
            history_length=0,
        ),
    )

    context = create_server_call_context()
    tasks = [
        event
        async for event in request_handler.on_message_send_stream(
            params, context
        )
        if isinstance(event, Task)
    ]

    # verify that history_length is honored
    assert tasks
    assert all(len(task.history) == 0 for task in tasks)

    # verify that history is still persisted to the store
    stored = await task_store.get(tasks[0].id, context)
    assert stored is not None
    assert len(stored.task.history) > 0


@pytest.mark.asyncio
async def test_on_message_send_stream_negative_history_length_error():
    """Test on_message_send_stream raises error for negative history length in configuration."""
    mock_task_store = AsyncMock(spec=TaskStore)
    mock_agent_executor = AsyncMock(spec=AgentExecutor)
    request_handler = DefaultRequestHandler(
        agent_executor=mock_agent_executor,
        task_store=mock_task_store,
        agent_card=create_default_agent_card(),
    )

    message_config = SendMessageConfiguration(
        history_length=-1,
        accepted_output_modes=['text/plain'],
    )
    params = SendMessageRequest(
        message=Message(
            role=Role.ROLE_USER, message_id='msg1', parts=[Part(text='Test')]
        ),
        configuration=message_config,
    )
    context = create_server_call_context()

    with pytest.raises(InvalidParamsError) as exc_info:
        async for _ in request_handler.on_message_send_stream(params, context):
            pass

    assert 'history length must be non-negative' in exc_info.value.message


@pytest.mark.asyncio
async def test_on_get_extended_agent_card_success():
    """Test on_get_extended_agent_card when extended_agent_card is supported."""
    agent_card = create_default_agent_card()
    agent_card.capabilities.extended_agent_card = True

    extended_agent_card = create_default_agent_card()
    extended_agent_card.name = 'Extended Agent'
    extended_agent_card.description = 'An extended agent'
    extended_agent_card.version = '1.0.0'
    extended_agent_card.capabilities.extended_agent_card = True

    request_handler = DefaultRequestHandler(
        agent_executor=AsyncMock(spec=AgentExecutor),
        task_store=AsyncMock(spec=TaskStore),
        agent_card=agent_card,
        extended_agent_card=extended_agent_card,
    )

    params = GetExtendedAgentCardRequest()
    context = create_server_call_context()

    result = await request_handler.on_get_extended_agent_card(params, context)

    assert result == extended_agent_card


@pytest.mark.asyncio
async def test_on_get_extended_agent_card_rejects_incomplete_modified_card():
    """extended_card_modifier output is validated against REQUIRED fields."""
    from a2a.utils.proto_utils import AgentCardValidationError

    agent_card = create_default_agent_card()
    agent_card.capabilities.extended_agent_card = True
    extended_card = create_default_agent_card()

    async def break_card(
        _card: AgentCard, _context: ServerCallContext
    ) -> AgentCard:
        return AgentCard(name='')

    request_handler = DefaultRequestHandler(
        agent_executor=AsyncMock(spec=AgentExecutor),
        task_store=AsyncMock(spec=TaskStore),
        agent_card=agent_card,
        extended_agent_card=extended_card,
        extended_card_modifier=break_card,
    )

    with pytest.raises(
        AgentCardValidationError,
        match='extended_agent_card returned by extended_card_modifier:',
    ):
        await request_handler.on_get_extended_agent_card(
            GetExtendedAgentCardRequest(), create_server_call_context()
        )


@pytest.mark.asyncio
async def test_on_message_send_stream_unsupported():
    """Test on_message_send_stream when streaming is unsupported."""
    agent_card = create_default_agent_card()
    agent_card.capabilities.streaming = False

    request_handler = DefaultRequestHandler(
        agent_executor=AsyncMock(spec=AgentExecutor),
        task_store=AsyncMock(spec=TaskStore),
        agent_card=agent_card,
    )

    params = SendMessageRequest(
        message=Message(
            role=Role.ROLE_USER,
            message_id='msg-unsupported',
            parts=[Part(text='hi')],
        )
    )

    context = create_server_call_context()

    with pytest.raises(UnsupportedOperationError):
        async for _ in request_handler.on_message_send_stream(params, context):
            pass


@pytest.mark.asyncio
async def test_on_get_extended_agent_card_unsupported():
    """Test on_get_extended_agent_card when extended_agent_card is unsupported."""
    agent_card = create_default_agent_card()
    agent_card.capabilities.extended_agent_card = False

    request_handler = DefaultRequestHandler(
        agent_executor=AsyncMock(spec=AgentExecutor),
        task_store=AsyncMock(spec=TaskStore),
        agent_card=agent_card,
    )

    params = GetExtendedAgentCardRequest()
    context = create_server_call_context()

    with pytest.raises(UnsupportedOperationError):
        await request_handler.on_get_extended_agent_card(params, context)


@pytest.mark.asyncio
async def test_on_create_task_push_notification_config_unsupported():
    """Test on_create_task_push_notification_config when push_notifications is unsupported."""
    agent_card = create_default_agent_card()
    agent_card.capabilities.push_notifications = False

    request_handler = DefaultRequestHandler(
        agent_executor=AsyncMock(spec=AgentExecutor),
        task_store=AsyncMock(spec=TaskStore),
        agent_card=agent_card,
    )

    params = TaskPushNotificationConfig(url='http://example.com/push')

    context = create_server_call_context()

    with pytest.raises(PushNotificationNotSupportedError):
        await request_handler.on_create_task_push_notification_config(
            params, context
        )


@pytest.mark.asyncio
async def test_on_subscribe_to_task_unsupported():
    """Test on_subscribe_to_task when streaming is unsupported."""
    agent_card = create_default_agent_card()
    agent_card.capabilities.streaming = False

    request_handler = DefaultRequestHandler(
        agent_executor=AsyncMock(spec=AgentExecutor),
        task_store=AsyncMock(spec=TaskStore),
        agent_card=agent_card,
    )

    params = SubscribeToTaskRequest(id='some_task')
    context = create_server_call_context()

    with pytest.raises(UnsupportedOperationError):
        # We need to exhaust the generator to trigger the decorator evaluation
        async for _ in request_handler.on_subscribe_to_task(params, context):
            pass


@pytest.mark.asyncio
async def test_on_list_task_push_notification_configs_returns_empty_for_third_user():
    """A third user with task access but no registered configs sees an empty list."""
    mock_task_store = AsyncMock(spec=TaskStore)
    mock_task_store.get.return_value = StoredTask(
        create_sample_task(task_id='shared-task'), TaskVersion(1)
    )

    push_store = InMemoryPushNotificationConfigStore()
    await push_store.set_info(
        'shared-task',
        TaskPushNotificationConfig(
            task_id='shared-task',
            id='alice-cfg',
            url='http://alice.example.com/cb',
        ),
        _ctx('alice'),
    )

    request_handler = DefaultRequestHandler(
        agent_executor=MockAgentExecutor(),
        task_store=mock_task_store,
        push_config_store=push_store,
        agent_card=create_default_agent_card(),
    )

    carol_listing = (
        await request_handler.on_list_task_push_notification_configs(
            ListTaskPushNotificationConfigsRequest(task_id='shared-task'),
            _ctx('carol'),
        )
    )
    assert carol_listing.configs == []


@pytest.mark.asyncio
async def test_on_create_task_push_notification_config_rejects_invalid_url():
    """Test on_create_task_push_notification_config rejects non-public URLs."""
    mock_task_store = AsyncMock(spec=TaskStore)
    mock_task_store.get.return_value = StoredTask(
        Task(id='task_1', context_id='ctx_1'), TaskVersion(1)
    )
    push_store = InMemoryPushNotificationConfigStore()
    request_handler = DefaultRequestHandler(
        agent_executor=MockAgentExecutor(),
        task_store=mock_task_store,
        push_config_store=push_store,
        agent_card=create_default_agent_card(),
        push_url_validator=validate_push_notification_url,
    )
    context = create_server_call_context()

    set_config_params = TaskPushNotificationConfig(
        task_id='task_1', id='config_id', url='http://127.0.0.1/hook'
    )
    with pytest.raises(
        InvalidParamsError, match='Invalid push notification URL'
    ):
        await request_handler.on_create_task_push_notification_config(
            set_config_params, context
        )

    set_config_params = TaskPushNotificationConfig(
        task_id='task_1', id='config_id', url='file:///etc/passwd'
    )
    with pytest.raises(
        InvalidParamsError, match='Invalid push notification URL'
    ):
        await request_handler.on_create_task_push_notification_config(
            set_config_params, context
        )


@pytest.mark.asyncio
async def test_on_create_task_push_notification_config_rejects_loopback_by_default():
    """Default push_url_validator is validate_push_notification_url (SSRF screening ON)."""
    mock_task_store = AsyncMock(spec=TaskStore)
    mock_task_store.get.return_value = StoredTask(
        Task(id='task_1', context_id='ctx_1'), TaskVersion(1)
    )
    push_store = InMemoryPushNotificationConfigStore()
    request_handler = DefaultRequestHandler(
        agent_executor=MockAgentExecutor(),
        task_store=mock_task_store,
        push_config_store=push_store,
        agent_card=create_default_agent_card(),
    )
    context = create_server_call_context()

    set_config_params = TaskPushNotificationConfig(
        task_id='task_1', id='config_id', url='http://127.0.0.1/hook'
    )
    with pytest.raises(
        InvalidParamsError, match='Invalid push notification URL'
    ):
        await request_handler.on_create_task_push_notification_config(
            set_config_params, context
        )


@pytest.mark.asyncio
async def test_on_create_task_push_notification_config_skips_when_validator_none():
    """Passing push_url_validator=None opts out of library screening."""
    mock_task_store = AsyncMock(spec=TaskStore)
    mock_task_store.get.return_value = StoredTask(
        Task(id='task_1', context_id='ctx_1'), TaskVersion(1)
    )
    push_store = InMemoryPushNotificationConfigStore()
    request_handler = DefaultRequestHandler(
        agent_executor=MockAgentExecutor(),
        task_store=mock_task_store,
        push_config_store=push_store,
        agent_card=create_default_agent_card(),
        push_url_validator=None,
    )
    context = create_server_call_context()
    set_config_params = TaskPushNotificationConfig(
        task_id='task_1', id='config_id', url='http://127.0.0.1/hook'
    )
    result = await request_handler.on_create_task_push_notification_config(
        set_config_params, context
    )
    assert result.url == 'http://127.0.0.1/hook'


@pytest.mark.asyncio
async def test_on_message_send_rejects_invalid_push_url():
    """Inline push config on message send is screened before set_info."""
    mock_task_store = AsyncMock(spec=TaskStore)
    mock_task_store.get.return_value = None
    push_store = InMemoryPushNotificationConfigStore()
    request_handler = DefaultRequestHandler(
        agent_executor=MockAgentExecutor(),
        task_store=mock_task_store,
        push_config_store=push_store,
        agent_card=create_default_agent_card(),
        push_url_validator=validate_push_notification_url,
    )
    context = create_server_call_context()
    params = SendMessageRequest(
        message=Message(
            role=Role.ROLE_USER,
            message_id='msg_bad_push',
            parts=[Part(text='Test')],
        ),
        configuration=SendMessageConfiguration(
            task_push_notification_config=TaskPushNotificationConfig(
                url='http://127.0.0.1/hook'
            ),
            accepted_output_modes=['text/plain'],
        ),
    )
    with pytest.raises(
        InvalidParamsError, match='Invalid push notification URL'
    ):
        await request_handler.on_message_send(params, context)


class _StreamingCancellableAgent(AgentExecutor):
    """Emits SUBMITTED -> WORKING, signals readiness, and waits to complete."""

    def __init__(self) -> None:
        self.working = asyncio.Event()
        self.proceed = asyncio.Event()
        self.cancel_calls = 0

    async def execute(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        assert context.message is not None
        task = new_task_from_user_message(context.message)
        await event_queue.enqueue_event(task)
        updater = TaskUpdater(event_queue, task.id, task.context_id)
        await updater.start_work()
        self.working.set()
        await self.proceed.wait()
        await updater.complete()

    async def cancel(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        self.cancel_calls += 1


@pytest.mark.timeout(10)
@pytest.mark.asyncio
async def test_cancel_during_active_streaming_turn_cas() -> None:
    """Cancelling during an active streaming turn advances the task via CAS."""
    store = InMemoryTaskStore()
    agent = _StreamingCancellableAgent()
    handler = DefaultRequestHandler(
        agent_executor=agent,
        task_store=store,
        agent_card=create_default_agent_card(),
    )
    ctx = create_server_call_context()
    events: list[Event] = []
    first_working = asyncio.Event()

    async def consume() -> None:
        async for event in handler.on_message_send_stream(
            _hanging_send_request('stream-cancel-cas'), ctx
        ):
            events.append(event)
            if (
                isinstance(event, TaskStatusUpdateEvent)
                and event.status.state == TaskState.TASK_STATE_WORKING
            ):
                first_working.set()

    stream_task = asyncio.create_task(consume())
    try:
        await asyncio.wait_for(first_working.wait(), timeout=5)
        await asyncio.wait_for(agent.working.wait(), timeout=5)

        task_id = next(e.id for e in events if isinstance(e, Task))
        before = await store.get(task_id, ctx)
        assert before is not None
        assert before.task.status.state == TaskState.TASK_STATE_WORKING

        cancelled = await handler.on_cancel_task(
            CancelTaskRequest(id=task_id), ctx
        )
        assert cancelled.status.state == TaskState.TASK_STATE_CANCELED
        assert agent.cancel_calls == 1

        await asyncio.wait_for(stream_task, timeout=5)

        after = await store.get(task_id, ctx)
        assert after is not None
        assert after.task.status.state == TaskState.TASK_STATE_CANCELED
        assert after.version.is_after(before.version)

        with pytest.raises(TaskNotCancelableError):
            await handler.on_cancel_task(CancelTaskRequest(id=task_id), ctx)
    finally:
        agent.proceed.set()
        if not stream_task.done():
            stream_task.cancel()
            await asyncio.gather(stream_task, return_exceptions=True)
        await handler.aclose()


@pytest.mark.timeout(10)
@pytest.mark.asyncio
async def test_streaming_turn_observes_concurrent_cancel_via_cas() -> None:
    """A concurrent CANCELED write during a streaming turn triggers CAS reload."""
    store = InMemoryTaskStore()
    agent = _StreamingCancellableAgent()
    handler = DefaultRequestHandler(
        agent_executor=agent,
        task_store=store,
        agent_card=create_default_agent_card(),
    )
    ctx = create_server_call_context()
    events: list[Event] = []
    first_working = asyncio.Event()

    async def consume() -> None:
        async for event in handler.on_message_send_stream(
            _hanging_send_request('stream-concurrent-cas'), ctx
        ):
            events.append(event)
            if (
                isinstance(event, TaskStatusUpdateEvent)
                and event.status.state == TaskState.TASK_STATE_WORKING
            ):
                first_working.set()

    stream_task = asyncio.create_task(consume())
    try:
        await asyncio.wait_for(first_working.wait(), timeout=5)
        await asyncio.wait_for(agent.working.wait(), timeout=5)

        task_id = next(e.id for e in events if isinstance(e, Task))
        before = await store.get(task_id, ctx)
        assert before is not None
        assert before.task.status.state == TaskState.TASK_STATE_WORKING

        canceled_task = Task()
        canceled_task.CopyFrom(before.task)
        canceled_task.status.state = TaskState.TASK_STATE_CANCELED
        canceled_version = await store.save(
            canceled_task, prev_version=before.version, context=ctx
        )
        assert canceled_version.is_after(before.version)

        # Unblock the agent so its COMPLETED write hits CAS conflict in store.
        agent.proceed.set()
        await asyncio.wait_for(stream_task, timeout=5)

        last = events[-1]
        assert isinstance(last, Task)
        assert last.status.state == TaskState.TASK_STATE_CANCELED

        after = await store.get(task_id, ctx)
        assert after is not None
        assert after.task.status.state == TaskState.TASK_STATE_CANCELED
        assert after.version == canceled_version
    finally:
        agent.proceed.set()
        if not stream_task.done():
            stream_task.cancel()
            await asyncio.gather(stream_task, return_exceptions=True)
        await handler.aclose()


@pytest.mark.timeout(10)
@pytest.mark.asyncio
async def test_cancel_after_interrupted_task_timeout_idle_release_cas() -> None:
    """Cancelling after idle release takes the CAS store path on InMemoryTaskStore."""
    store = InMemoryTaskStore()
    handler = DefaultRequestHandler(
        agent_executor=_InterruptingAgent(),
        task_store=store,
        agent_card=create_default_agent_card(),
        interrupted_task_timeout=0.05,
    )
    ctx = create_server_call_context()
    try:
        task = await _send(handler, 'book a flight')
        assert task.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
        assert await _wait_for_release(handler, task.id)
        assert await handler._active_task_registry.get(task.id) is None

        before = await store.get(task.id, ctx)
        assert before is not None
        assert before.task.status.state == TaskState.TASK_STATE_INPUT_REQUIRED

        cancelled = await handler.on_cancel_task(
            CancelTaskRequest(id=task.id), ctx
        )
        assert cancelled.status.state == TaskState.TASK_STATE_CANCELED

        after = await store.get(task.id, ctx)
        assert after is not None
        assert after.task.status.state == TaskState.TASK_STATE_CANCELED
        assert after.version.is_after(before.version)

        with pytest.raises(ConcurrentTaskModificationError):
            await store.save(
                before.task, prev_version=before.version, context=ctx
            )

        with pytest.raises(TaskNotCancelableError):
            await handler.on_cancel_task(CancelTaskRequest(id=task.id), ctx)
        with pytest.raises(UnsupportedOperationError, match='terminal state'):
            await _send(handler, 'Friday', task)
    finally:
        await handler.aclose()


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
    handler = DefaultRequestHandler(
        agent_executor=_FailingAgent(create_task_first),
        task_store=task_store,
        agent_card=create_default_agent_card(),
        push_sender=push_sender,
    )
    context = create_server_call_context()

    with pytest.raises(RuntimeError, match='agent failed'):
        await handler.on_message_send(_send_request('m1'), context)

    task_id, last_state = push_sender.sent[-1]
    assert last_state == TaskState.TASK_STATE_FAILED
    stored = await task_store.get(task_id, context)
    assert stored is not None
    assert stored.task.status.state == TaskState.TASK_STATE_FAILED
    await handler.aclose()


@pytest.mark.asyncio
async def test_cancel_of_waiting_task_sends_canceled_push():
    """Cancelling a task that waits for input closes it out as CANCELED
    without the agent writing anything; that write is pushed too."""
    push_sender = _RecordingPushSender()
    handler = DefaultRequestHandler(
        agent_executor=_InputRequiredAgent(),
        task_store=InMemoryTaskStore(),
        agent_card=create_default_agent_card(),
        push_sender=push_sender,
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
    failing = DefaultRequestHandler(
        agent_executor=_FailingAgent(create_task_first=True),
        task_store=task_store,
        agent_card=create_default_agent_card(),
        push_sender=RaisingPushSender(),
    )
    with pytest.raises(RuntimeError, match='agent failed'):
        await failing.on_message_send(_send_request('m1'), context)
    await failing.aclose()

    waiting = DefaultRequestHandler(
        agent_executor=_InputRequiredAgent(),
        task_store=task_store,
        agent_card=create_default_agent_card(),
        push_sender=RaisingPushSender(),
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
    """Closing a local streaming Admission before __anext__ releases _pending_users."""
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

    handler = DefaultRequestHandler(
        agent_executor=InputAgent(),
        task_store=task_store,
        agent_card=create_default_agent_card(),
    )
    try:
        params = SendMessageRequest(
            message=Message(
                role=Role.ROLE_USER,
                message_id='m-early',
                parts=[Part(text='hi')],
            )
        )
        stream = handler.on_message_send_stream(params, ServerCallContext())
        await stream.aclose()
        # Registry must not hold an active task with leaked _pending_users.
        for active in handler._active_task_registry._active_tasks.values():  # noqa: SLF001
            assert active._pending_users == 0  # noqa: SLF001
    finally:
        await handler.aclose()
