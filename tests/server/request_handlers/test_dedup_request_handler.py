"""Tests for `DedupRequestHandler`."""

import asyncio

from types import SimpleNamespace

import pytest

from a2a.auth.user import User
from a2a.helpers.proto_helpers import new_task_from_user_message
from a2a.plugins import ServerPlugin, sequential
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.context import ServerCallContext
from a2a.server.events import EventQueue
from a2a.server.request_handlers import (
    DedupRequestHandler,
    DefaultRequestHandlerV2,
)
from a2a.server.tasks import InMemoryTaskStore, TaskUpdater
from a2a.types import InvalidParamsError, TaskNotFoundError
from a2a.types.a2a_pb2 import (
    AgentCapabilities,
    AgentCard,
    Message,
    Part,
    Role,
    SendMessageConfiguration,
    SendMessageRequest,
    Task,
    TaskState,
)


class _User(User):
    def __init__(self, name: str) -> None:
        self._name = name

    @property
    def is_authenticated(self) -> bool:
        return True

    @property
    def user_name(self) -> str:
        return self._name


class _CountingAgent(AgentExecutor):
    """Counts executions; waits for ``gate`` after reporting WORKING."""

    def __init__(self, reply: str = 'task') -> None:
        self.reply = reply
        self.runs = 0
        self.working = asyncio.Event()
        self.gate = asyncio.Event()
        self.gate.set()

    async def execute(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        self.runs += 1
        if self.reply == 'message':
            await event_queue.enqueue_event(
                Message(
                    message_id=f'reply-{self.runs}',
                    role=Role.ROLE_AGENT,
                    parts=[Part(text='hi')],
                )
            )
            return
        if context.current_task is None:
            await event_queue.enqueue_event(
                new_task_from_user_message(context.message)
            )
        updater = TaskUpdater(event_queue, context.task_id, context.context_id)
        await updater.start_work()
        self.working.set()
        await self.gate.wait()
        if self.reply == 'error':
            raise RuntimeError('agent failed')
        if self.reply == 'input':
            await updater.requires_input()
        else:
            await updater.complete()

    async def cancel(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        raise NotImplementedError


def _handler(agent: AgentExecutor, **kwargs) -> DedupRequestHandler:
    return DedupRequestHandler(
        agent_executor=agent,
        task_store=InMemoryTaskStore(),
        agent_card=_card(),
        **kwargs,
    )


def _card() -> AgentCard:
    return AgentCard(
        name='a',
        description='d',
        version='1',
        capabilities=AgentCapabilities(streaming=True),
    )


def _request(
    text: str = 'pay', *, immediately: bool = False, **fields
) -> SendMessageRequest:
    return SendMessageRequest(
        message=Message(
            message_id='m1',
            role=Role.ROLE_USER,
            parts=[Part(text=text)],
            **fields,
        ),
        configuration=SendMessageConfiguration(return_immediately=immediately),
    )


def _context(user: str = 'alice', tenant: str = '') -> ServerCallContext:
    return ServerCallContext(user=_User(user), tenant=tenant)


@pytest.mark.asyncio
async def test_default_handler_runs_every_message():
    agent = _CountingAgent()
    handler = DefaultRequestHandlerV2(agent, InMemoryTaskStore(), _card())
    first = await handler.on_message_send(_request(), _context())
    second = await handler.on_message_send(_request(), _context())
    assert agent.runs == 2
    assert first.id != second.id


@pytest.mark.asyncio
async def test_repeat_returns_the_original_task():
    agent = _CountingAgent()
    handler = _handler(agent)
    first = await handler.on_message_send(_request(), _context())
    retry = _request(metadata={'trace': 'new'})
    second = await handler.on_message_send(retry, _context())
    assert agent.runs == 1
    assert second == first
    assert second.status.state == TaskState.TASK_STATE_COMPLETED


@pytest.mark.asyncio
async def test_repeat_returns_the_original_message():
    agent = _CountingAgent('message')
    handler = _handler(agent)
    first = await handler.on_message_send(_request(), _context())
    second = await handler.on_message_send(_request(), _context())
    assert agent.runs == 1
    assert isinstance(second, Message)
    assert second == first


@pytest.mark.asyncio
async def test_repeat_after_the_first_caller_disconnects():
    agent = _CountingAgent()
    agent.gate.clear()
    handler = _handler(agent)
    first = asyncio.create_task(handler.on_message_send(_request(), _context()))
    await asyncio.wait_for(agent.working.wait(), 5)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first

    second = asyncio.create_task(
        handler.on_message_send(_request(), _context())
    )
    immediate = await handler.on_message_send(
        _request(immediately=True), _context()
    )
    assert immediate.status.state != TaskState.TASK_STATE_COMPLETED
    agent.gate.set()
    result = await asyncio.wait_for(second, 5)
    assert agent.runs == 1
    assert result.id == immediate.id
    assert result.status.state == TaskState.TASK_STATE_COMPLETED
    await asyncio.wait_for(handler.aclose(), 5)


@pytest.mark.asyncio
async def test_blocking_repeat_of_an_immediate_send_waits():
    agent = _CountingAgent()
    agent.gate.clear()
    handler = _handler(agent)
    first = await handler.on_message_send(
        _request(immediately=True), _context()
    )
    second = asyncio.create_task(
        handler.on_message_send(_request(), _context())
    )
    await asyncio.wait_for(agent.working.wait(), 5)
    await asyncio.sleep(0.01)
    assert not second.done()
    agent.gate.set()
    result = await asyncio.wait_for(second, 5)
    assert agent.runs == 1
    assert result.id == first.id
    assert result.status.state == TaskState.TASK_STATE_COMPLETED


@pytest.mark.asyncio
async def test_repeated_follow_up_runs_once():
    agent = _CountingAgent('input')
    handler = _handler(agent)
    opened = _request()
    opened.message.message_id = 'm0'
    task = await handler.on_message_send(opened, _context())
    for _ in range(2):
        result = await handler.on_message_send(
            _request(task_id=task.id), _context()
        )
        assert isinstance(result, Task)
        assert result.id == task.id
    assert agent.runs == 2


@pytest.mark.asyncio
async def test_message_id_reused_for_other_content_is_rejected():
    agent = _CountingAgent()
    handler = _handler(agent)
    await handler.on_message_send(_request('pay 1'), _context())
    with pytest.raises(InvalidParamsError, match='already used'):
        await handler.on_message_send(_request('pay 2'), _context())
    assert agent.runs == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'other', [_context('bob'), _context('alice', tenant='t2')]
)
async def test_other_callers_and_tenants_do_not_share_message_ids(other):
    agent = _CountingAgent()
    handler = _handler(agent)
    first = await handler.on_message_send(_request(), _context())
    second = await handler.on_message_send(_request(), other)
    assert agent.runs == 2
    assert first.id != second.id


@pytest.mark.asyncio
async def test_send_rejected_before_the_agent_can_be_retried():
    agent = _CountingAgent()
    handler = _handler(agent)
    request = _request(task_id='missing')
    for _ in range(2):
        with pytest.raises(TaskNotFoundError):
            await handler.on_message_send(request, _context())
    assert agent.runs == 0
    assert not handler._records


@pytest.mark.asyncio
async def test_repeat_of_a_failed_run_does_not_run_again():
    agent = _CountingAgent('error')
    handler = _handler(agent)
    for _ in range(2):
        with pytest.raises(RuntimeError, match='agent failed'):
            await handler.on_message_send(_request(), _context())
    assert agent.runs == 1


@pytest.mark.asyncio
async def test_message_runs_again_after_the_window(monkeypatch):
    now = 1000.0
    monkeypatch.setattr(
        'a2a.server.request_handlers.dedup_request_handler.time',
        SimpleNamespace(monotonic=lambda: now),
    )
    agent = _CountingAgent()
    handler = _handler(agent, dedup_window=60)
    await handler.on_message_send(_request(), _context())
    now += 59
    await handler.on_message_send(_request(), _context())
    assert agent.runs == 1
    now += 2
    await handler.on_message_send(_request(), _context())
    assert agent.runs == 2
    assert len(handler._records) == 1


@pytest.mark.asyncio
async def test_plugins_see_each_send_once():
    calls = []

    class _Recorder(ServerPlugin):
        name = 'recorder'

        async def before_handler_run(self, request):
            calls.append(request.method)

    handler = _handler(_CountingAgent(), plugins=sequential(_Recorder()))
    await handler.on_message_send(_request(), _context())
    await handler.on_message_send(_request(), _context())
    assert calls == ['send_message', 'send_message']


def test_window_must_be_positive():
    with pytest.raises(ValueError, match='dedup_window'):
        DedupRequestHandler(None, None, None, dedup_window=0)
