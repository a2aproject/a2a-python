import asyncio

from collections.abc import AsyncIterator
from typing import cast
from unittest.mock import AsyncMock, MagicMock

import pytest

from a2a import plugins
from a2a.helpers.proto_helpers import new_task_from_user_message
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.agent_execution.plugin_agent_executor import (
    PluginAgentExecutor,
    PluginEventQueue,
)
from a2a.server.context import ServerCallContext
from a2a.server.events import EventQueue
from a2a.server.request_handlers import DefaultRequestHandlerV2
from a2a.server.tasks import InMemoryTaskStore, TaskUpdater
from a2a.types.a2a_pb2 import (
    AgentCapabilities,
    AgentCard,
    Message,
    Part,
    Role,
    SendMessageRequest,
    StreamError,
    StreamRequest,
)


class InnerQueue(EventQueue):
    def __init__(self) -> None:
        self.events: list = []
        self.extra = 'forwarded'

    async def enqueue_event(self, event) -> None:
        self.events.append(event)


class Collect(plugins.ExecutionPlugin):
    def __init__(self) -> None:
        self.log: list = []

    async def before_execution(self, request_context) -> None:
        self.log.append('before')

    async def on_execution_event(self, request_context, event) -> None:
        self.log.append(('event', event.message_id))

    async def after_execution(self, request_context, error) -> None:
        self.log.append(('after', error))


def message(message_id: str) -> Message:
    return Message(
        role=Role.ROLE_AGENT, message_id=message_id, parts=[Part(text='x')]
    )


@pytest.mark.asyncio
async def test_event_queue_reports_then_enqueues_and_forwards_attributes():
    collect = Collect()
    inner = InnerQueue()
    queue = PluginEventQueue(inner, plugins.sequential(collect), MagicMock())

    await queue.enqueue_event(message('m-1'))

    assert collect.log == [('event', 'm-1')]
    assert [e.message_id for e in inner.events] == ['m-1']
    assert queue.extra == 'forwarded'
    with pytest.raises(AttributeError):
        _ = queue.missing_attribute


@pytest.mark.asyncio
async def test_executor_wraps_execute_and_passes_errors():
    collect = Collect()

    class Agent(AgentExecutor):
        async def execute(self, context, event_queue):
            await event_queue.enqueue_event(message('m-1'))
            if context == 'fail':
                raise ValueError('boom')

        async def cancel(self, context, event_queue):
            pass

    agent = Agent()
    executor = PluginAgentExecutor(agent, plugins.sequential(collect))
    assert executor.inner is agent

    inner = InnerQueue()
    await executor.execute(MagicMock(), inner)
    assert collect.log == ['before', ('event', 'm-1'), ('after', None)]
    assert len(inner.events) == 1

    collect.log.clear()
    with pytest.raises(ValueError, match='boom'):
        await executor.execute('fail', InnerQueue())
    assert collect.log[-1][0] == 'after'
    assert isinstance(collect.log[-1][1], ValueError)


@pytest.mark.asyncio
async def test_cancel_delegates_without_hooks():
    collect = Collect()
    agent = MagicMock(spec=AgentExecutor)
    agent.cancel = AsyncMock()
    executor = PluginAgentExecutor(agent, plugins.sequential(collect))
    queue = InnerQueue()

    await executor.cancel('ctx', queue)

    agent.cancel.assert_awaited_once_with('ctx', queue)
    assert collect.log == []


class _LiveAgent(AgentExecutor):
    def __init__(self) -> None:
        self.working = asyncio.Event()
        self.release = asyncio.Event()
        self.live_received: list[str] = []

    @property
    def supports_live_input(self) -> bool:
        return True

    async def execute(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        assert context.message is not None
        updater = TaskUpdater(
            event_queue,
            cast('str', context.task_id),
            cast('str', context.context_id),
        )
        if context.current_task is None:
            await event_queue.enqueue_event(
                new_task_from_user_message(context.message)
            )
        await updater.start_work()
        self.working.set()
        async for item in context.inputs:
            if item.message is not None:
                self.live_received.append(item.message.message_id)
                break
        if not self.live_received:
            await self.release.wait()
        await updater.complete()

    async def cancel(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        pass


def test_supports_live_input_forwards_only_exact_true() -> None:
    class _DefaultAgent(AgentExecutor):
        async def execute(
            self, context: RequestContext, event_queue: EventQueue
        ) -> None:
            pass

        async def cancel(
            self, context: RequestContext, event_queue: EventQueue
        ) -> None:
            pass

    class _TruthyAgent(_DefaultAgent):
        @property
        def supports_live_input(self) -> bool:
            return cast('bool', 1)

    manager = plugins.PluginManager()
    assert (
        PluginAgentExecutor(_LiveAgent(), manager).supports_live_input is True
    )
    assert (
        PluginAgentExecutor(_DefaultAgent(), manager).supports_live_input
        is False
    )
    assert (
        PluginAgentExecutor(
            MagicMock(spec=AgentExecutor), manager
        ).supports_live_input
        is False
    )
    assert (
        PluginAgentExecutor(_TruthyAgent(), manager).supports_live_input
        is False
    )


@pytest.mark.asyncio
async def test_handler_with_prewrapped_plugin_executor_accepts_live_input() -> (
    None
):
    inner = _LiveAgent()
    wrapped = PluginAgentExecutor(inner, plugins.PluginManager())
    handler = DefaultRequestHandlerV2(
        agent_executor=wrapped,
        task_store=InMemoryTaskStore(),
        agent_card=AgentCard(
            name='plugin-live-agent',
            capabilities=AgentCapabilities(streaming=True),
        ),
    )
    context = ServerCallContext()
    uplink: asyncio.Queue[StreamRequest | None] = asyncio.Queue()
    uplink.put_nowait(
        StreamRequest(
            request=SendMessageRequest(
                message=Message(
                    role=Role.ROLE_USER,
                    message_id='m1',
                    parts=[Part(text='start')],
                )
            )
        )
    )

    async def requests() -> AsyncIterator[StreamRequest]:
        while (request := await uplink.get()) is not None:
            yield request

    async def send_followup() -> None:
        await inner.working.wait()
        uplink.put_nowait(
            StreamRequest(
                request=SendMessageRequest(
                    message=Message(
                        role=Role.ROLE_USER,
                        message_id='m2',
                        parts=[Part(text='live')],
                    )
                )
            )
        )
        uplink.put_nowait(None)

    sender = asyncio.create_task(send_followup())
    errors: list[StreamError] = []
    try:

        async def consume() -> None:
            async for event in handler.on_send_live_message(
                requests(), context
            ):
                if isinstance(event, StreamError):
                    errors.append(event)
                    inner.release.set()

        await asyncio.wait_for(consume(), timeout=10)
        await asyncio.wait_for(sender, timeout=10)
    finally:
        sender.cancel()
        inner.release.set()
        await handler.aclose()

    assert errors == []
    assert inner.live_received == ['m2']
