"""Regression tests for sample client and executor resource lifetimes."""

from __future__ import annotations

import asyncio
import importlib.util
import sys

from pathlib import Path
from types import ModuleType
from unittest.mock import AsyncMock, MagicMock

import pytest

from a2a.client.errors import A2AClientError
from a2a.server.agent_execution import RequestContext
from a2a.server.context import ServerCallContext
from a2a.server.events.event_queue import Event, EventQueue
from a2a.types import (
    AgentCard,
    Message,
    Part,
    Role,
    SendMessageRequest,
    TaskState,
    TaskStatusUpdateEvent,
)


def _load_sample(name: str) -> ModuleType:
    path = Path(__file__).resolve().parents[2] / 'samples' / f'{name}.py'
    spec = importlib.util.spec_from_file_location(f'lifecycle_{name}', path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f'Cannot load sample: {path}')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def cli(monkeypatch: pytest.MonkeyPatch) -> tuple[ModuleType, MagicMock]:
    """Load the real CLI with isolated discovery and client dependencies."""
    module = _load_sample('cli')
    client = MagicMock()
    client.close = AsyncMock()
    resolver = MagicMock()
    resolver.get_agent_card = AsyncMock(return_value=AgentCard())
    monkeypatch.setattr(
        module, 'A2ACardResolver', MagicMock(return_value=resolver)
    )
    monkeypatch.setattr(module, 'display_agent_card', MagicMock())
    monkeypatch.setattr(module, 'create_client', AsyncMock(return_value=client))
    monkeypatch.setattr(sys, 'argv', ['cli.py'])
    return module, client


@pytest.mark.asyncio
async def test_cli_recovers_from_sdk_network_error(
    cli: tuple[ModuleType, MagicMock],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An SDK error is printed and a subsequent message can still be sent."""
    module, client = cli
    inputs = iter(['hello', 'retry', '/quit'])
    monkeypatch.setattr('builtins.input', lambda _: next(inputs))
    handler = AsyncMock(
        side_effect=[A2AClientError('network unavailable'), None]
    )
    monkeypatch.setattr(module, '_handle_stream', handler)

    await module.main()

    assert (
        'Error communicating with agent: network unavailable'
        in capsys.readouterr().out
    )
    assert client.send_message.call_count == 2
    client.close.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'error', [ValueError('unexpected'), asyncio.CancelledError()]
)
async def test_cli_closes_client_on_exception(
    cli: tuple[ModuleType, MagicMock],
    monkeypatch: pytest.MonkeyPatch,
    error: BaseException,
) -> None:
    """Unexpected failures and cancellation both run client cleanup."""
    module, client = cli
    monkeypatch.setattr('builtins.input', lambda _: 'hello')
    monkeypatch.setattr(module, '_handle_stream', AsyncMock(side_effect=error))

    with pytest.raises(type(error)):
        await module.main()

    client.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_cli_reports_discovery_network_error(
    cli: tuple[ModuleType, MagicMock], capsys: pytest.CaptureFixture[str]
) -> None:
    """Discovery failures are reported before an SDK client is created."""
    module, _ = cli
    module.A2ACardResolver.return_value.get_agent_card.side_effect = (
        A2AClientError('discovery unavailable')
    )

    await module.main()

    assert (
        'Error connecting to agent: discovery unavailable'
        in capsys.readouterr().out
    )
    module.create_client.assert_not_awaited()


@pytest.fixture
def execution() -> tuple[ModuleType, RequestContext, MagicMock]:
    """Build a sample execution with its public event-queue interface mocked."""
    module = _load_sample('hello_world_agent')
    context = RequestContext(
        call_context=ServerCallContext(),
        request=SendMessageRequest(
            message=Message(
                message_id='message',
                role=Role.ROLE_USER,
                parts=[Part(text='hello')],
            )
        ),
    )
    queue = MagicMock(spec=EventQueue)
    queue.enqueue_event = AsyncMock()
    return module, context, queue


@pytest.mark.asyncio
async def test_executor_removes_completed_task(
    execution: tuple[ModuleType, RequestContext, MagicMock],
) -> None:
    """A completed task is no longer registered as running."""
    module, context, queue = execution
    executor = module.SampleAgentExecutor()

    await executor.execute(context, queue)

    terminal = queue.enqueue_event.call_args.args[0]
    assert terminal.status.state == TaskState.TASK_STATE_COMPLETED
    assert not executor.running_tasks


@pytest.mark.asyncio
async def test_executor_removes_task_after_queue_failure(
    execution: tuple[ModuleType, RequestContext, MagicMock],
) -> None:
    """A failure before normal completion also releases the running ID."""
    module, context, queue = execution
    executor = module.SampleAgentExecutor()
    queue.enqueue_event.side_effect = RuntimeError('queue unavailable')

    with pytest.raises(RuntimeError, match='queue unavailable'):
        await executor.execute(context, queue)

    assert not executor.running_tasks


@pytest.mark.asyncio
@pytest.mark.parametrize('cancel_execution', [False, True])
async def test_executor_removes_canceled_task(
    execution: tuple[ModuleType, RequestContext, MagicMock],
    cancel_execution: bool,
) -> None:
    """Both the agent cancel hook and coroutine cancellation release the ID."""
    module, context, queue = execution
    executor = module.SampleAgentExecutor()
    working = asyncio.Event()

    async def record(event: Event) -> None:
        if (
            isinstance(event, TaskStatusUpdateEvent)
            and event.status.state == TaskState.TASK_STATE_WORKING
        ):
            working.set()

    queue.enqueue_event.side_effect = record
    task = asyncio.create_task(executor.execute(context, queue))
    try:
        await asyncio.wait_for(working.wait(), timeout=5)
        assert context.task_id in executor.running_tasks
        if cancel_execution:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            await executor.cancel(context, queue)
            await asyncio.wait_for(task, timeout=5)
            assert (
                queue.enqueue_event.call_args.args[0].status.state
                == TaskState.TASK_STATE_CANCELED
            )
        assert not executor.running_tasks
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
