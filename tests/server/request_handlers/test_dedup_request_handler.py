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
from a2a.types import (
    InvalidAgentResponseError,
    InvalidParamsError,
    TaskNotFoundError,
)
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
from a2a.utils.errors import A2AError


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
        if self.reply == 'silent':
            return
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
        self.updater = updater
        await updater.start_work()
        self.working.set()
        await self.gate.wait()
        if self.reply == 'unsettled':
            return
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
    immediate = await asyncio.wait_for(
        handler.on_message_send(_request(immediately=True), _context()), 5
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


class _QuotaError(A2AError):
    def __init__(self, used: int, limit: int) -> None:
        super().__init__(f'{used}/{limit}', data={'limit': limit})


@pytest.mark.asyncio
async def test_error_with_other_arguments_is_kept():
    gate = asyncio.Event()

    class _Quota(ServerPlugin):
        name = 'quota'
        exceeded = True

        async def before_handler_run(self, request):
            await gate.wait()
            if self.exceeded:
                raise _QuotaError(5, 5)

    quota = _Quota()
    agent = _CountingAgent()
    handler = _handler(agent, plugins=sequential(quota))
    first = asyncio.create_task(handler.on_message_send(_request(), _context()))
    await asyncio.sleep(0)
    record = next(iter(handler._records.values()))
    gate.set()
    with pytest.raises(_QuotaError, match='5/5'):
        await first
    with pytest.raises(_QuotaError, match='5/5') as repeated:
        await handler._first_result(_context(), record)
    assert repeated.value.data == {'limit': 5}

    quota.exceeded = False
    await handler.on_message_send(_request(), _context())
    assert agent.runs == 1


@pytest.mark.asyncio
async def test_repeat_of_a_failed_run_returns_the_failed_task():
    agent = _CountingAgent('error')
    handler = _handler(agent)
    with pytest.raises(RuntimeError, match='agent failed'):
        await handler.on_message_send(_request(), _context())
    result = await handler.on_message_send(_request(), _context())
    assert agent.runs == 1
    assert result.status.state == TaskState.TASK_STATE_FAILED


@pytest.mark.asyncio
async def test_repeat_of_a_silent_run_gets_the_same_error():
    agent = _CountingAgent('silent')
    handler = _handler(agent)
    for _ in range(2):
        with pytest.raises(InvalidAgentResponseError, match='no events'):
            await handler.on_message_send(_request(), _context())
    assert agent.runs == 1


@pytest.mark.asyncio
async def test_repeat_while_the_first_send_fails_gets_the_failed_task():
    agent = _CountingAgent('error')
    agent.gate.clear()
    handler = _handler(agent)
    first = asyncio.create_task(handler.on_message_send(_request(), _context()))
    await asyncio.wait_for(agent.working.wait(), 5)
    second = asyncio.create_task(
        handler.on_message_send(_request(), _context())
    )
    await asyncio.sleep(0.01)
    agent.gate.set()
    with pytest.raises(RuntimeError, match='agent failed'):
        await asyncio.wait_for(first, 5)
    result = await asyncio.wait_for(second, 5)
    assert result.status.state == TaskState.TASK_STATE_FAILED


@pytest.mark.asyncio
async def test_agent_that_ends_without_settling_does_not_block_repeats():
    agent = _CountingAgent('unsettled')
    handler = _handler(agent)
    await handler.on_message_send(_request(immediately=True), _context())
    result = await asyncio.wait_for(
        handler.on_message_send(_request(), _context()), 5
    )
    events = await asyncio.wait_for(_stream(handler, _request()), 5)
    assert agent.runs == 1
    assert result.status.state == TaskState.TASK_STATE_WORKING
    assert [event.status.state for event in events] == [
        TaskState.TASK_STATE_WORKING
    ]


async def _stream(handler, request, context=None) -> list:
    return [
        event
        async for event in handler.on_message_send_stream(
            request, context or _context()
        )
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize('first_streams', [True, False])
@pytest.mark.parametrize('repeat_streams', [True, False])
async def test_repeat_may_use_the_other_send_operation(
    first_streams, repeat_streams
):
    agent = _CountingAgent()
    handler = _handler(agent)
    results = []
    for streams in (first_streams, repeat_streams):
        if streams:
            results.append((await _stream(handler, _request()))[0])
        else:
            results.append(
                await handler.on_message_send(_request(), _context())
            )
    assert agent.runs == 1
    assert results[0].id == results[1].id
    assert results[1].status.state == TaskState.TASK_STATE_COMPLETED


@pytest.mark.asyncio
async def test_first_stream_is_unchanged():
    default = DefaultRequestHandlerV2(
        _CountingAgent(), InMemoryTaskStore(), _card()
    )
    dedup = _handler(_CountingAgent())
    expected = await _stream(default, _request())
    actual = await _stream(dedup, _request())
    assert [type(event) for event in actual] == [
        type(event) for event in expected
    ]


@pytest.mark.asyncio
async def test_stream_repeat_of_a_direct_message():
    agent = _CountingAgent('message')
    handler = _handler(agent)
    first = await _stream(handler, _request())
    assert await _stream(handler, _request()) == first
    assert agent.runs == 1


@pytest.mark.asyncio
async def test_stream_repeat_follows_a_send_whose_client_left():
    agent = _CountingAgent()
    agent.gate.clear()
    handler = _handler(agent)
    first = handler.on_message_send_stream(_request(), _context())
    task = await asyncio.wait_for(anext(first), 5)
    await first.aclose()

    repeat = asyncio.create_task(_stream(handler, _request()))
    await asyncio.sleep(0.01)
    agent.gate.set()
    events = await asyncio.wait_for(repeat, 5)
    assert agent.runs == 1
    assert isinstance(events[0], Task)
    assert events[0].id == task.id
    assert events[-1].status.state == TaskState.TASK_STATE_COMPLETED
    await asyncio.wait_for(handler.aclose(), 5)


@pytest.mark.asyncio
async def test_stream_errors_reach_the_first_caller_only():
    agent = _CountingAgent('error')
    handler = _handler(agent)
    with pytest.raises(RuntimeError, match='agent failed'):
        await _stream(handler, _request())
    events = await _stream(handler, _request())
    assert agent.runs == 1
    assert [event.status.state for event in events] == [
        TaskState.TASK_STATE_FAILED
    ]


@pytest.mark.asyncio
async def test_aclose_does_not_wait_for_a_client_that_stopped_reading(
    monkeypatch,
):
    monkeypatch.setattr(
        'a2a.server.request_handlers.dedup_request_handler._CLOSE_TIMEOUT',
        0.01,
    )
    handler = _handler(_CountingAgent())
    stream = handler.on_message_send_stream(_request(), _context())
    await anext(stream)
    await asyncio.sleep(0.01)
    await asyncio.wait_for(handler.aclose(), 5)
    assert not handler._sends


@pytest.mark.asyncio
@pytest.mark.parametrize('repeat_streams', [True, False])
async def test_repeat_does_not_wait_for_a_client_that_stopped_reading(
    repeat_streams,
):
    agent = _CountingAgent()
    handler = _handler(agent)
    stalled = handler.on_message_send_stream(_request(), _context())
    await anext(stalled)
    if repeat_streams:
        events = await asyncio.wait_for(_stream(handler, _request()), 5)
        result = events[-1]
    else:
        result = await asyncio.wait_for(
            handler.on_message_send(_request(), _context()), 5
        )
    assert agent.runs == 1
    assert result.status.state == TaskState.TASK_STATE_COMPLETED
    # The first client still gets the rest once it reads on.
    rest = [event async for event in stalled]
    assert rest[-1].status.state == TaskState.TASK_STATE_COMPLETED


@pytest.mark.asyncio
async def test_stream_of_a_client_that_is_too_slow_ends_early(monkeypatch):
    monkeypatch.setattr(
        'a2a.server.request_handlers.dedup_request_handler'
        '.DEFAULT_MAX_QUEUE_SIZE',
        1,
    )
    agent = _CountingAgent()
    handler = _handler(agent)
    agent.gate.clear()
    slow = handler.on_message_send_stream(_request(), _context())
    await anext(slow)
    await asyncio.wait_for(agent.working.wait(), 5)
    await asyncio.sleep(0.01)
    await agent.updater.add_artifact([Part(text='missed')])
    await asyncio.sleep(0.01)

    async def read_on() -> list:
        return [event async for event in slow]

    # The agent is still working.
    rest = await asyncio.wait_for(read_on(), 5)
    assert [event.status.state for event in rest] == [
        TaskState.TASK_STATE_WORKING
    ]
    agent.gate.set()
    repeat = await asyncio.wait_for(
        handler.on_message_send(_request(), _context()), 5
    )
    assert agent.runs == 1
    assert repeat.status.state == TaskState.TASK_STATE_COMPLETED


@pytest.mark.asyncio
@pytest.mark.parametrize('immediately', [False, True])
async def test_repeat_of_a_follow_up_does_not_get_the_status_before_it(
    immediately,
):
    class _PausingStore(InMemoryTaskStore):
        """Pauses after it saved the follow-up, before the new status."""

        def __init__(self) -> None:
            super().__init__()
            self.saved_follow_up = asyncio.Event()
            self.resume = asyncio.Event()

        async def save(self, task, context) -> None:
            await super().save(task, context)
            if any(message.message_id == 'm1' for message in task.history):
                self.saved_follow_up.set()
                await self.resume.wait()

    store = _PausingStore()
    agent = _CountingAgent('input')
    handler = DedupRequestHandler(agent, store, _card())
    opened = _request()
    opened.message.message_id = 'm0'
    task = await handler.on_message_send(opened, _context())
    agent.reply = 'task'
    first = asyncio.create_task(
        handler.on_message_send(_request(task_id=task.id), _context())
    )
    await asyncio.wait_for(store.saved_follow_up.wait(), 5)
    repeat = asyncio.create_task(
        handler.on_message_send(
            _request(task_id=task.id, immediately=immediately), _context()
        )
    )
    await asyncio.sleep(0.01)
    assert not repeat.done()
    store.resume.set()
    assert (await asyncio.wait_for(first, 5)).status.state == (
        TaskState.TASK_STATE_COMPLETED
    )
    assert (await asyncio.wait_for(repeat, 5)).status.state == (
        TaskState.TASK_STATE_WORKING
        if immediately
        else TaskState.TASK_STATE_COMPLETED
    )
    assert agent.runs == 2


@pytest.mark.asyncio
async def test_repeat_gets_an_interrupted_task_while_the_agent_still_runs():
    class _AuthAgent(_CountingAgent):
        async def execute(self, context, event_queue) -> None:
            if context.current_task is None:
                await super().execute(context, event_queue)
                return
            self.runs += 1
            updater = TaskUpdater(
                event_queue, context.task_id, context.context_id
            )
            await updater.requires_auth()
            await self.gate.wait()
            await updater.complete()

    agent = _AuthAgent('input')
    handler = _handler(agent)
    opened = _request()
    opened.message.message_id = 'm0'
    task = await handler.on_message_send(opened, _context())
    agent.gate.clear()
    for _ in range(2):
        result = await asyncio.wait_for(
            handler.on_message_send(_request(task_id=task.id), _context()), 5
        )
        assert result.status.state == TaskState.TASK_STATE_AUTH_REQUIRED
    assert agent.runs == 2
    agent.gate.set()
    await asyncio.wait_for(handler.aclose(), 5)


@pytest.mark.asyncio
async def test_immediate_repeat_of_a_follow_up_waits_for_its_turn():
    agent = _CountingAgent('input')
    handler = _handler(agent)
    opened = _request()
    opened.message.message_id = 'm0'
    task = await handler.on_message_send(opened, _context())
    agent.gate.clear()
    agent.working.clear()
    follow_up = _request(task_id=task.id, immediately=True)
    first, repeat = await asyncio.wait_for(
        asyncio.gather(
            handler.on_message_send(follow_up, _context()),
            handler.on_message_send(follow_up, _context()),
        ),
        5,
    )
    agent.gate.set()
    assert agent.runs == 2
    assert first.status.state == TaskState.TASK_STATE_WORKING
    assert repeat.status.state == TaskState.TASK_STATE_WORKING


@pytest.mark.asyncio
async def test_unauthenticated_callers_are_not_deduplicated():
    agent = _CountingAgent()
    handler = _handler(agent)
    await handler.on_message_send(_request('a'), ServerCallContext())
    await handler.on_message_send(_request('b'), ServerCallContext())
    await _stream(handler, _request('c'), ServerCallContext())
    assert agent.runs == 3
    assert not handler._records


@pytest.mark.asyncio
async def test_owner_resolver_tells_callers_apart():
    def resolve(context: ServerCallContext) -> str:
        return context.state['org']

    agent = _CountingAgent()
    handler = DedupRequestHandler(
        agent,
        InMemoryTaskStore(owner_resolver=resolve),
        _card(),
        owner_resolver=resolve,
    )
    ids = [
        (
            await handler.on_message_send(
                _request(),
                ServerCallContext(user=_User('alice'), state={'org': org}),
            )
        ).id
        for org in ('org1', 'org2', 'org1')
    ]
    assert agent.runs == 2
    assert ids[0] == ids[2] != ids[1]


@pytest.mark.asyncio
async def test_running_message_is_remembered_past_the_window():
    agent = _CountingAgent()
    agent.gate.clear()
    handler = _handler(agent, dedup_window=0.01)
    first = await handler.on_message_send(
        _request(immediately=True), _context()
    )
    await asyncio.sleep(0.02)
    repeat = await handler.on_message_send(
        _request(immediately=True), _context()
    )
    agent.gate.set()
    assert agent.runs == 1
    assert repeat.id == first.id


@pytest.mark.asyncio
@pytest.mark.parametrize('immediately', [True, False])
async def test_window_starts_when_the_run_ends(monkeypatch, immediately):
    now = 1000.0
    monkeypatch.setattr(
        'a2a.server.request_handlers.dedup_request_handler.time',
        SimpleNamespace(monotonic=lambda: now),
    )
    agent = _CountingAgent()
    agent.gate.clear()
    handler = _handler(agent, dedup_window=60)
    first = asyncio.create_task(
        handler.on_message_send(_request(immediately=immediately), _context())
    )
    await asyncio.wait_for(agent.working.wait(), 5)
    now += 61  # The run takes longer than the window.
    agent.gate.set()
    await asyncio.wait_for(first, 5)
    await asyncio.wait_for(asyncio.gather(*handler._sends), 5)

    now += 59
    await handler.on_message_send(_request(), _context())
    assert agent.runs == 1
    now += 2
    await handler.on_message_send(_request(), _context())
    assert agent.runs == 2


@pytest.mark.asyncio
async def test_records_expire_in_the_order_in_which_they_finished(monkeypatch):
    now = 1000.0
    monkeypatch.setattr(
        'a2a.server.request_handlers.dedup_request_handler.time',
        SimpleNamespace(monotonic=lambda: now),
    )
    slow = _CountingAgent()
    slow.gate.clear()
    handler = _handler(slow, dedup_window=60)
    await handler.on_message_send(_request(immediately=True), _context())
    slow.reply = 'message'
    other = _request()
    other.message.message_id = 'm2'
    await handler.on_message_send(other, _context())
    await asyncio.sleep(0.01)
    now += 50
    slow.reply = 'task'
    slow.gate.set()
    await asyncio.wait_for(asyncio.gather(*handler._sends), 5)
    now += 20  # Past the window of the second message only.
    handler._drop_expired()
    assert list(handler._records) == [('alice', '', 'm1')]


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
