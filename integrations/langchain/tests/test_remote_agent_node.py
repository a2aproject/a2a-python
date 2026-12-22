"""`A2ARemoteAgentNode` against a real a2a-sdk server."""

from __future__ import annotations

import asyncio
import json
import logging

from datetime import date
from typing import TYPE_CHECKING, Any, cast

import httpx
import pytest

from langchain_core.callbacks import AsyncCallbackHandler
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, MessagesState, StateGraph
from langgraph.types import Command, interrupt

from a2a.client import ClientCallInterceptor
from a2a_sdk_langchain import (
    A2AClientConfig,
    A2ARemoteAgentNode,
    RemoteAgentState,
    to_a2a,
)
from a2a_sdk_langchain.client import node as node_module
from tests.remote_agent import (
    AGENT_URL,
    RemoteAgent,
    StreamingASGITransport,
    agent_card,
    thread,
)


if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterator

    from a2a.client.interceptors import AfterArgs, BeforeArgs
    from a2a.types import AgentCard


@pytest.fixture
async def remote() -> AsyncIterator[RemoteAgent]:
    agent = RemoteAgent(agent_card())
    yield agent
    await agent.http.aclose()


def user(text: str) -> dict[str, Any]:
    return {'messages': [HumanMessage(text)]}


def compile_node(node: A2ARemoteAgentNode) -> Any:
    return (
        StateGraph(RemoteAgentState)  # ty: ignore[invalid-argument-type]
        .add_node('travel', node)
        .add_edge(START, 'travel')
        .add_edge('travel', END)
        .compile(checkpointer=InMemorySaver())
    )


@pytest.mark.parametrize('streaming', [True, False])
async def test_reply_is_appended(remote: RemoteAgent, streaming: bool) -> None:
    graph = remote.graph(streaming=streaming)

    result = await graph.ainvoke(user('hi'), thread())

    reply = result['messages'][-1]
    assert isinstance(reply, AIMessage)
    assert reply.text == 'echo: hi (turn 1)'
    assert reply.name == 'travel'
    assert result['a2a_context_ids']['travel']
    assert 'travel' not in result.get('a2a_error', {})


async def test_remote_context_is_reused_next_turn(remote: RemoteAgent) -> None:
    graph = remote.graph()

    await graph.ainvoke(user('one'), thread('a'))
    second = await graph.ainvoke(user('two'), thread('a'))
    other = await graph.ainvoke(user('three'), thread('b'))

    assert second['messages'][-1].text == 'echo: two (turn 2)'
    assert other['messages'][-1].text == 'echo: three (turn 1)'


async def test_question_becomes_interrupt(remote: RemoteAgent) -> None:
    graph = remote.graph()

    await graph.ainvoke(user('ask'), thread())
    state = await graph.aget_state(thread())
    [pending] = state.interrupts
    result = await graph.ainvoke(Command(resume='May 3'), thread())

    assert pending.value == {
        'agent': 'travel',
        'question': 'Which dates?',
        'interrupts': [{'id': 'i1', 'value': 'Which dates?'}],
    }
    # The answer went to the same remote task, and resuming didn't send the
    # first message again.
    assert result['messages'][-1].text == 'Booked for May 3'
    assert remote.executor.received == ['ask', 'May 3']


@pytest.mark.parametrize(
    ('answer', 'expected'),
    [
        ({'dates': 'May 3'}, {'dates': 'May 3'}),
        (date(2026, 12, 22), '2026-12-22'),
    ],
)
async def test_non_text_answer_is_sent_as_resume_data(
    remote: RemoteAgent, answer: Any, expected: Any
) -> None:
    graph = remote.graph()

    await graph.ainvoke(user('ask'), thread())
    await graph.ainvoke(Command(resume=answer), thread())

    assert remote.executor.received[-1] == {'resume': expected}


@pytest.mark.parametrize('streaming', [True, False])
async def test_repeated_interrupts_drop_earlier_pauses(
    streaming: bool,
) -> None:
    def ask_twice(state: MessagesState) -> dict[str, Any]:
        first = interrupt('First question?')
        second = interrupt('Second question?')
        return {'messages': [AIMessage(f'{first}+{second}')]}

    server_graph = (
        StateGraph(MessagesState)  # ty: ignore[invalid-argument-type]
        .add_node('ask', ask_twice)
        .add_edge(START, 'ask')
        .add_edge('ask', END)
        .compile(checkpointer=InMemorySaver())
    )
    app = to_a2a(server_graph, url=AGENT_URL, name='two', description='Asks')

    async with httpx.AsyncClient(
        transport=StreamingASGITransport(app), base_url=AGENT_URL
    ) as http:
        node = A2ARemoteAgentNode(
            AGENT_URL,
            A2AClientConfig(httpx_client=http, streaming=streaming),
            name='two',
        )
        graph = compile_node(node)
        cfg = thread()

        await graph.ainvoke(user('go'), cfg)
        await graph.ainvoke(Command(resume='one'), cfg)
        [pending] = (await graph.aget_state(cfg)).interrupts
        result = await graph.ainvoke(Command(resume='two'), cfg)

    assert [item['value'] for item in pending.value['interrupts']] == [
        'Second question?'
    ]
    assert result['messages'][-1].text == 'one+two'


@pytest.mark.parametrize(
    ('text', 'reason'),
    [
        ('fail', 'The remote agent failed: Out of seats'),
        ('reject', 'The remote agent rejected the task: Busy'),
    ],
)
async def test_failure_is_written_to_state(
    remote: RemoteAgent,
    caplog: pytest.LogCaptureFixture,
    text: str,
    reason: str,
) -> None:
    graph = remote.graph()

    with caplog.at_level(logging.WARNING):
        result = await graph.ainvoke(user(text), thread())

    assert result['a2a_error'] == {'travel': reason}
    assert [m.type for m in result['messages']] == ['human']
    assert reason in caplog.text


async def test_success_clears_previous_error(remote: RemoteAgent) -> None:
    graph = remote.graph()

    await graph.ainvoke(user('fail'), thread())
    result = await graph.ainvoke(user('hi'), thread())

    assert result['a2a_error'] == {}
    assert result['messages'][-1].text == 'echo: hi (turn 1)'


async def test_timeout_cancels_remote_task(remote: RemoteAgent) -> None:
    graph = remote.graph(timeout=0.5)

    result = await graph.ainvoke(user('slow'), thread())

    assert 'No answer within 0.5 seconds' in result['a2a_error']['travel']
    assert len(remote.executor.canceled) == 1


def test_default_timeout_is_600() -> None:
    assert A2AClientConfig().timeout == 600.0


async def test_timeout_is_forwarded_to_httpx(remote: RemoteAgent) -> None:
    seen: list[tuple[str, dict[str, float | None]]] = []

    async def record(request: httpx.Request) -> None:
        seen.append((request.url.path, request.extensions['timeout']))

    remote.http.event_hooks['request'].append(record)
    await remote.graph(timeout=60.0).ainvoke(user('hi'), thread())

    assert [path for path, _ in seen] == [
        '/.well-known/agent-card.json',
        '/a2a/jsonrpc',
    ]
    assert all(all(v == 60.0 for v in ext.values()) for _, ext in seen)


@pytest.mark.parametrize('timeout', [None, 60.0])
async def test_owned_http_client_uses_configured_timeout(
    remote: RemoteAgent,
    monkeypatch: pytest.MonkeyPatch,
    timeout: float | None,
) -> None:
    created: list[httpx.Timeout] = []
    real_client = httpx.AsyncClient

    def make_client(**kwargs: Any) -> httpx.AsyncClient:
        client = real_client(
            transport=remote.transport, base_url=AGENT_URL, **kwargs
        )
        created.append(client.timeout)
        return client

    monkeypatch.setattr(httpx, 'AsyncClient', make_client)
    node = A2ARemoteAgentNode(
        AGENT_URL, A2AClientConfig(timeout=timeout), name='travel'
    )

    result = await compile_node(node).ainvoke(user('hi'), thread())

    assert result['messages'][-1].text == 'echo: hi (turn 1)'
    assert created == [httpx.Timeout(timeout)]


async def test_slow_card_fetch_times_out(remote: RemoteAgent) -> None:
    async def stall(request: httpx.Request) -> None:
        if request.url.path == '/.well-known/agent-card.json':
            await asyncio.sleep(5)

    remote.http.event_hooks['request'].append(stall)
    result = await remote.graph(timeout=0.1).ainvoke(user('hi'), thread())

    assert 'No answer within 0.1 seconds' in result['a2a_error']['travel']


async def test_httpx_timeout_cancels_remote_task(remote: RemoteAgent) -> None:
    class TimeoutAfterFirstEvent(httpx.AsyncBaseTransport):
        def __init__(self, inner: httpx.AsyncBaseTransport) -> None:
            self._inner = inner
            self._timed_out = False

        async def handle_async_request(
            self, request: httpx.Request
        ) -> httpx.Response:
            response = await self._inner.handle_async_request(request)
            if request.method != 'POST' or self._timed_out:
                return response
            self._timed_out = True

            class Body(httpx.AsyncByteStream):
                async def __aiter__(self) -> AsyncIterator[bytes]:
                    stream = cast('httpx.AsyncByteStream', response.stream)
                    buf = b''
                    async for chunk in stream:
                        buf += chunk
                        yield chunk
                        if b'\n\n' in buf or b'\r\n\r\n' in buf:
                            raise httpx.ReadTimeout('read timed out')

                async def aclose(self) -> None:
                    await response.aclose()

            return httpx.Response(
                response.status_code, headers=response.headers, stream=Body()
            )

    async with httpx.AsyncClient(
        transport=TimeoutAfterFirstEvent(remote.transport),
        base_url=AGENT_URL,
    ) as http:
        node = A2ARemoteAgentNode(
            AGENT_URL,
            A2AClientConfig(httpx_client=http, timeout=None),
            name='travel',
        )
        result = await compile_node(node).ainvoke(user('slow'), thread())

    assert 'A2AClientTimeoutError' in result['a2a_error']['travel']
    assert len(remote.executor.canceled) == 1


async def test_aborted_run_cancels_remote_task(remote: RemoteAgent) -> None:
    graph = remote.graph()

    stream = cast(
        'AsyncGenerator[Any, None]',
        graph.astream(
            user('slow'), thread(), stream_mode='custom', version='v2'
        ),
    )
    # Abort once the remote task is running, as a client disconnect would.
    first = await asyncio.wait_for(anext(stream), 5)
    await stream.aclose()

    assert first['data'] == {'agent': 'travel', 'progress': 'Working...'}

    assert len(remote.executor.canceled) == 1


async def test_hung_cancel_times_out(
    remote: RemoteAgent,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(node_module, 'CANCEL_TIMEOUT', 0.1)
    cancel_timeouts: list[dict[str, float | None]] = []

    async def stall_cancel(request: httpx.Request) -> None:
        if request.method == 'POST' and b'CancelTask' in await request.aread():
            cancel_timeouts.append(request.extensions['timeout'])
            await asyncio.sleep(5)

    remote.http.event_hooks['request'].append(stall_cancel)
    with caplog.at_level(logging.WARNING):
        result = await asyncio.wait_for(
            remote.graph(timeout=0.1).ainvoke(user('slow'), thread()),
            timeout=2.0,
        )

    assert 'No answer within 0.1 seconds' in result['a2a_error']['travel']
    assert cancel_timeouts == [
        {'connect': 0.1, 'read': 0.1, 'write': 0.1, 'pool': 0.1}
    ]
    assert 'Could not cancel task' in caplog.text


async def test_cancel_is_skipped_for_terminal_task(
    remote: RemoteAgent, caplog: pytest.LogCaptureFixture
) -> None:
    at_stream_end = asyncio.Event()

    class PauseAtStreamEnd(httpx.AsyncBaseTransport):
        def __init__(self, inner: httpx.AsyncBaseTransport) -> None:
            self._inner = inner

        async def handle_async_request(
            self, request: httpx.Request
        ) -> httpx.Response:
            response = await self._inner.handle_async_request(request)
            if request.method != 'POST':
                return response

            class Body(httpx.AsyncByteStream):
                async def __aiter__(self) -> AsyncIterator[bytes]:
                    stream = cast('httpx.AsyncByteStream', response.stream)
                    async for chunk in stream:
                        yield chunk
                    at_stream_end.set()
                    await asyncio.Event().wait()

                async def aclose(self) -> None:
                    await response.aclose()

            return httpx.Response(
                response.status_code, headers=response.headers, stream=Body()
            )

    async with httpx.AsyncClient(
        transport=PauseAtStreamEnd(remote.transport), base_url=AGENT_URL
    ) as http:
        node = A2ARemoteAgentNode(
            AGENT_URL, A2AClientConfig(httpx_client=http), name='travel'
        )
        run = asyncio.create_task(
            compile_node(node).ainvoke(user('hi'), thread())
        )
        await asyncio.wait_for(at_stream_end.wait(), timeout=5)
        with (
            caplog.at_level(logging.WARNING),
            pytest.raises(asyncio.CancelledError),
        ):
            run.cancel()
            await run

    assert remote.executor.canceled == []
    assert 'Could not cancel task' not in caplog.text


async def test_unreachable_agent_is_an_error() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError('connection refused', request=request)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(refuse), base_url=AGENT_URL
    ) as http:
        node = A2ARemoteAgentNode(
            AGENT_URL, A2AClientConfig(httpx_client=http), name='travel'
        )
        result = await compile_node(node).ainvoke(user('hi'), thread())

    assert 'connection refused' in result['a2a_error']['travel']
    assert [m.type for m in result['messages']] == ['human']


async def test_malformed_response_is_an_error(remote: RemoteAgent) -> None:
    async def handle(request: httpx.Request) -> httpx.Response:
        if request.method == 'POST':
            return httpx.Response(
                200, json={'jsonrpc': '2.0', 'id': '1', 'result': {'task': 123}}
            )
        return await remote.transport.handle_async_request(request)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), base_url=AGENT_URL
    ) as http:
        node = A2ARemoteAgentNode(
            AGENT_URL,
            A2AClientConfig(httpx_client=http, streaming=False),
            name='travel',
        )
        result = await compile_node(node).ainvoke(user('hi'), thread())

    assert 'ParseError' in result['a2a_error']['travel']


async def test_no_user_message_is_an_error(remote: RemoteAgent) -> None:
    graph = remote.graph()

    result = await graph.ainvoke({'messages': [AIMessage('hello')]}, thread())

    assert result['a2a_error'] == {
        'travel': 'There is no user message to send.'
    }
    assert remote.executor.received == []


async def test_progress_and_tokens_are_streamed(remote: RemoteAgent) -> None:
    graph = remote.graph()

    progress: list[Any] = []
    tokens: list[str] = []
    ids: set[str | None] = set()
    nodes: set[str | None] = set()
    async for part in graph.astream(
        user('stream'),
        thread(),
        stream_mode=['custom', 'messages'],
        version='v2',
    ):
        if part['type'] == 'custom':
            progress.append(part['data'])
        elif part['type'] == 'messages':
            message, meta = part['data']
            if isinstance(message, AIMessageChunk):
                tokens.append(message.text)
            ids.add(message.id)
            nodes.add(meta.get('langgraph_node'))
    state = await graph.aget_state(thread())

    assert progress == [{'agent': 'travel', 'progress': 'Searching...'}]
    assert tokens == ['Booked', ' your', ' flight']
    assert nodes == {'travel'}
    reply = state.values['messages'][-1]
    assert reply.text == 'Booked your flight'
    # The chunks and the saved reply are one message to a UI.
    assert ids == {reply.id}


async def test_streamed_tokens_keep_graph_node_name_when_unnamed(
    remote: RemoteAgent,
) -> None:
    node = A2ARemoteAgentNode(
        AGENT_URL, A2AClientConfig(httpx_client=remote.http)
    )
    graph = compile_node(node)

    nodes = {
        part['data'][1].get('langgraph_node')
        async for part in graph.astream(
            user('stream'), thread(), stream_mode='messages', version='v2'
        )
    }

    assert node.name == 'remote.test'
    assert nodes == {'travel'}


async def test_append_only_stream_merges_text_chunks(
    remote: RemoteAgent,
) -> None:
    graph = remote.graph()

    tokens = [
        part['data'][0].text
        async for part in graph.astream(
            user('stream_append'),
            thread(),
            stream_mode='messages',
            version='v2',
        )
        if part['type'] == 'messages'
        and isinstance(part['data'][0], AIMessageChunk)
    ]
    reply = (await graph.aget_state(thread())).values['messages'][-1]

    assert tokens == ['Booked', ' your', ' flight']
    assert reply.content == 'Booked your flight'


async def test_adjacent_data_parts_stay_separate(remote: RemoteAgent) -> None:
    result = await remote.graph().ainvoke(user('two_data'), thread())
    content = result['messages'][-1].content

    assert isinstance(content, list)
    assert [json.loads(b['text']) for b in content] == [{'a': 1}, {'b': 2}]


async def test_signature_verifier_rejection_is_an_error(
    remote: RemoteAgent,
) -> None:
    def reject(card: AgentCard) -> None:
        raise ValueError(f'untrusted card: {card.name}')

    result = await remote.graph(signature_verifier=reject).ainvoke(
        user('hi'), thread()
    )

    assert 'untrusted card: travel' in result['a2a_error']['travel']
    assert remote.executor.received == []


async def test_signature_verifier_custom_exception_is_an_error(
    remote: RemoteAgent,
) -> None:
    class BadSignatureError(Exception):
        pass

    def reject(card: AgentCard) -> None:
        raise BadSignatureError(f'bad signature: {card.name}')

    result = await remote.graph(signature_verifier=reject).ainvoke(
        user('hi'), thread()
    )

    assert 'bad signature: travel' in result['a2a_error']['travel']
    assert remote.executor.received == []


async def test_unexpected_callback_error_is_not_swallowed(
    remote: RemoteAgent,
) -> None:
    class Boom(AsyncCallbackHandler):
        raise_error = True

        async def on_llm_new_token(
            self, token: str | list[str | dict[str, Any]], **kwargs: Any
        ) -> None:
            raise KeyError('boom')

    config: Any = {'configurable': {'thread_id': '1'}, 'callbacks': [Boom()]}
    with pytest.raises(KeyError, match='boom'):
        await remote.graph().ainvoke(user('stream'), config)


async def test_failed_stream_calls_on_llm_error(remote: RemoteAgent) -> None:
    events: list[str] = []

    class Recorder(AsyncCallbackHandler):
        async def on_llm_end(self, response: Any, **kwargs: Any) -> None:
            events.append('end')

        async def on_llm_error(
            self, error: BaseException, **kwargs: Any
        ) -> None:
            events.append(type(error).__name__)

    config: Any = {
        'configurable': {'thread_id': '1'},
        'callbacks': [Recorder()],
    }
    result = await remote.graph().ainvoke(user('stream_fail'), config)

    assert 'Out of seats' in result['a2a_error']['travel']
    assert events == ['RuntimeError']


async def test_callback_error_calls_on_llm_error_without_masking(
    remote: RemoteAgent,
) -> None:
    events: list[str] = []

    class Boom(AsyncCallbackHandler):
        raise_error = True

        async def on_llm_new_token(
            self, token: str | list[str | dict[str, Any]], **kwargs: Any
        ) -> None:
            raise KeyError('boom')

        async def on_llm_end(self, response: Any, **kwargs: Any) -> None:
            events.append('end')
            raise RuntimeError('masked1')

        async def on_llm_error(
            self, error: BaseException, **kwargs: Any
        ) -> None:
            events.append(type(error).__name__)
            raise RuntimeError('masked2')

    config: Any = {'configurable': {'thread_id': '1'}, 'callbacks': [Boom()]}
    with pytest.raises(KeyError, match='boom'):
        await remote.graph().ainvoke(user('stream'), config)

    assert events == ['KeyError']


async def test_interceptors_are_forwarded(remote: RemoteAgent) -> None:
    events: list[tuple[str, str]] = []

    class RecordingInterceptor(ClientCallInterceptor):
        async def before(self, args: BeforeArgs) -> None:
            events.append(('before', args.method))

        async def after(self, args: AfterArgs) -> None:
            events.append(('after', args.method))

    result = await remote.graph(interceptors=[RecordingInterceptor()]).ainvoke(
        user('hi'), thread()
    )

    assert result['messages'][-1].text == 'echo: hi (turn 1)'
    assert events[0] == ('before', 'send_message_streaming')
    assert len(events) > 1
    assert all(e == ('after', 'send_message_streaming') for e in events[1:])


@pytest.mark.parametrize(
    ('url', 'expected'),
    [
        (AGENT_URL, 'remote.test'),
        ('http://localhost:8001', 'localhost:8001'),
        ('https://agents.example.com/travel/', 'agents.example.com/travel'),
        (
            'https://user:secret@agents.example.com:8443/hotel',
            'agents.example.com:8443/hotel',
        ),
        ('http://[::1]:8001/a', '[::1]:8001/a'),
    ],
)
def test_default_name_includes_host_port_and_path(
    url: str, expected: str
) -> None:
    assert A2ARemoteAgentNode(url).name == expected
