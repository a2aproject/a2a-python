"""Boundary and semantics tests for SequentialPluginManager optimizations."""

import asyncio

from unittest.mock import AsyncMock

import pytest

from a2a import plugins
from a2a.client.client import ClientCallContext
from a2a.plugins import (
    ClientPlugin,
    ClientRequest,
    ClientResponse,
    CompletePlugin,
    ExecutionPlugin,
    PushPlugin,
    PushRequest,
    PushResult,
    SequentialPluginManager,
    ServerPlugin,
    ServerRequest,
    ServerResponse,
    TaskEventInfo,
    TaskObserverPlugin,
)
from a2a.server.context import ServerCallContext
from a2a.types.a2a_pb2 import AgentCard, Task, TaskState


def _server_request() -> ServerRequest:
    return ServerRequest('get_task', None, ServerCallContext())


def _client_request() -> ClientRequest:
    return ClientRequest('get_task', None, AgentCard(), ClientCallContext())


def _push_request() -> PushRequest:
    return PushRequest('t-1', 'http://hook', {}, Task(id='t-1'))


class _WrapPlugin(ServerPlugin, ClientPlugin):
    def __init__(self, name: str, log: list[str], retries: int = 0) -> None:
        self.name = name
        self._log = log
        self._retries = retries

    async def wrap_server_call(self, request, call):
        self._log.append(f'{self.name}:s-enter')
        try:
            attempts = self._retries + 1
            result = None
            for idx in range(attempts):
                self._log.append(f'{self.name}:s-attempt-{idx}')
                result = await call()
            return result
        finally:
            self._log.append(f'{self.name}:s-exit')

    async def wrap_client_call(self, request, call):
        self._log.append(f'{self.name}:c-enter')
        try:
            attempts = self._retries + 1
            result = None
            for idx in range(attempts):
                self._log.append(f'{self.name}:c-attempt-{idx}')
                result = await call()
            return result
        finally:
            self._log.append(f'{self.name}:c-exit')


@pytest.mark.parametrize('count', [0, 1, 2, 3, 4])
@pytest.mark.asyncio
async def test_wrap_server_and_client_nesting_order_all_counts(
    count: int,
) -> None:
    log: list[str] = []
    names = [f'p{i}' for i in range(count)]
    manager = plugins.sequential(*(_WrapPlugin(n, log) for n in names))

    async def server_call():
        log.append('server-core')
        return 's-ok'

    async def client_call():
        log.append('client-core')
        return 'c-ok'

    assert await manager.wrap_server_call(_server_request(), server_call) == (
        's-ok'
    )
    assert await manager.wrap_client_call(_client_request(), client_call) == (
        'c-ok'
    )

    expected_server: list[str] = []
    for n in names:
        expected_server.extend((f'{n}:s-enter', f'{n}:s-attempt-0'))
    expected_server.append('server-core')
    expected_server.extend(f'{n}:s-exit' for n in reversed(names))

    expected_client: list[str] = []
    for n in names:
        expected_client.extend((f'{n}:c-enter', f'{n}:c-attempt-0'))
    expected_client.append('client-core')
    expected_client.extend(f'{n}:c-exit' for n in reversed(names))

    assert log == expected_server + expected_client


@pytest.mark.parametrize('count', [1, 2, 3, 4])
@pytest.mark.asyncio
async def test_wrap_supports_retry_invoking_inner_call_multiple_times(
    count: int,
) -> None:
    log: list[str] = []
    names = [f'p{i}' for i in range(count)]
    wraps = [
        _WrapPlugin(n, log, retries=1 if i == 0 else 0)
        for i, n in enumerate(names)
    ]
    manager = plugins.sequential(*wraps)
    core_calls = 0

    async def core():
        nonlocal core_calls
        core_calls += 1
        log.append(f'core-{core_calls}')
        return core_calls

    result = await manager.wrap_server_call(_server_request(), core)
    assert result == 2
    assert core_calls == 2
    expected: list[str] = ['p0:s-enter', 'p0:s-attempt-0']
    for n in names[1:]:
        expected.extend((f'{n}:s-enter', f'{n}:s-attempt-0'))
    expected.append('core-1')
    expected.extend(f'{n}:s-exit' for n in reversed(names[1:]))
    expected.append('p0:s-attempt-1')
    for n in names[1:]:
        expected.extend((f'{n}:s-enter', f'{n}:s-attempt-0'))
    expected.append('core-2')
    expected.extend(f'{n}:s-exit' for n in reversed(names[1:]))
    expected.append('p0:s-exit')
    assert log == expected


def test_sequential_manager_defines_prebound_slots() -> None:
    slots = set(SequentialPluginManager.__slots__)
    assert '_server_before_rev' in slots
    assert '_server_after_rev' in slots
    assert '_server_wraps_rev' in slots
    assert '_client_wraps_rev' in slots
    manager = SequentialPluginManager()
    assert manager.__dict__ == {}


@pytest.mark.asyncio
async def test_single_plugin_rejection_and_cancellation_do_not_unwind_others() -> (
    None
):
    class FailingBefore(ServerPlugin):
        async def before_handler_run(self, request: ServerRequest) -> None:
            raise ValueError('single fail')

    manager = plugins.sequential(FailingBefore())
    with pytest.raises(ValueError, match='single fail'):
        await manager.before_handler_run(_server_request())

    entered = asyncio.Event()

    class BlockingClient(ClientPlugin):
        async def before_client_request(self, request: ClientRequest) -> None:
            entered.set()
            await asyncio.sleep(10)

    client_mgr = plugins.sequential(BlockingClient())
    task = asyncio.create_task(
        client_mgr.before_client_request(_client_request())
    )
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
async def test_multi_plugin_rollback_and_duplicate_instance_order() -> None:
    calls = 0
    log: list[str] = []

    class StatefulPlugin(ServerPlugin):
        name = 'dup'

        async def before_handler_run(self, request: ServerRequest) -> None:
            nonlocal calls
            calls += 1
            log.append(f'before-{calls}')
            if calls == 2:
                raise RuntimeError('second failed')

        async def after_handler_run(self, response: ServerResponse) -> None:
            log.append(f'after:{response.error!r}')

    plugin = StatefulPlugin()
    manager = plugins.sequential(plugin, plugin)
    with pytest.raises(RuntimeError, match='second failed'):
        await manager.before_handler_run(_server_request())

    assert log[:2] == ['before-1', 'before-2']
    assert len(log) == 3
    assert log[2].startswith("after:RuntimeError('second failed')")


@pytest.mark.asyncio
async def test_rollback_skips_after_response_when_no_after_hooks_exist() -> (
    None
):
    class PassServer(ServerPlugin):
        async def before_handler_run(self, request: ServerRequest) -> None:
            pass

    class RejectServer(ServerPlugin):
        async def before_handler_run(self, request: ServerRequest) -> None:
            raise PermissionError('nope')

    manager = plugins.sequential(PassServer(), RejectServer())
    with pytest.raises(PermissionError, match='nope'):
        await manager.before_handler_run(_server_request())


@pytest.mark.asyncio
async def test_instance_patched_hook_runs_and_partial_plugin_skips_noop() -> (
    None
):
    patched = TaskObserverPlugin()
    mock_hook = AsyncMock()
    patched.on_task_event = mock_hook  # type: ignore[method-assign]

    class OnlyBeforePush(PushPlugin):
        async def before_push_send(self, request: PushRequest) -> None:
            pass

    manager = plugins.sequential(patched, OnlyBeforePush())
    assert manager.has_task_hooks
    assert manager.has_push_hooks

    info = TaskEventInfo(
        't-1',
        None,
        TaskState.TASK_STATE_SUBMITTED,
        None,
        Task(id='t-1'),
        ServerCallContext(),
    )
    await manager.on_task_event(info)
    mock_hook.assert_awaited_once_with(info)
    await manager.before_push_send(_push_request())
    await manager.on_push_sent(PushResult(_push_request(), 0.0, 200, None))


@pytest.mark.asyncio
async def test_exception_swallowing_continues_all_plugins(caplog) -> None:
    log: list[str] = []

    class FailingAfter(
        CompletePlugin, ExecutionPlugin, TaskObserverPlugin, PushPlugin
    ):
        def __init__(self, name: str, fail_on: str = '') -> None:
            self.name = name
            self._fail_on = fail_on

        async def after_handler_run(self, response: ServerResponse) -> None:
            log.append(f'{self.name}.after_handler_run')
            if self._fail_on == 'after_handler_run':
                raise RuntimeError('boom')

        async def after_client_request(self, response: ClientResponse) -> None:
            log.append(f'{self.name}.after_client_request')
            if self._fail_on == 'after_client_request':
                raise RuntimeError('boom')

        async def on_execution_event(self, request_context, event) -> None:
            log.append(f'{self.name}.on_execution_event')
            if self._fail_on == 'on_execution_event':
                raise RuntimeError('boom')

        async def after_execution(self, request_context, error) -> None:
            log.append(f'{self.name}.after_execution')
            if self._fail_on == 'after_execution':
                raise RuntimeError('boom')

        async def on_task_event(self, info) -> None:
            log.append(f'{self.name}.on_task_event')
            if self._fail_on == 'on_task_event':
                raise RuntimeError('boom')

        async def on_push_sent(self, result) -> None:
            log.append(f'{self.name}.on_push_sent')
            if self._fail_on == 'on_push_sent':
                raise RuntimeError('boom')

    manager = plugins.sequential(
        FailingAfter('first'),
        FailingAfter('middle', fail_on='on_task_event'),
        FailingAfter('last'),
    )
    info = TaskEventInfo(
        't-1',
        None,
        TaskState.TASK_STATE_SUBMITTED,
        None,
        Task(id='t-1'),
        ServerCallContext(),
    )
    await manager.on_task_event(info)
    await manager.after_handler_run(
        ServerResponse('get_task', None, ServerCallContext())
    )
    await manager.after_client_request(
        ClientResponse('get_task', None, ClientCallContext())
    )
    await manager.on_execution_event(object(), Task(id='t-1'))
    await manager.after_execution(object(), None)
    await manager.on_push_sent(PushResult(_push_request(), 0.0, 200, None))

    assert "A2A plugin 'middle' failed in on_task_event" in caplog.text
    assert log[:3] == [
        'first.on_task_event',
        'middle.on_task_event',
        'last.on_task_event',
    ]
    assert log[3:6] == [
        'last.after_handler_run',
        'middle.after_handler_run',
        'first.after_handler_run',
    ]
