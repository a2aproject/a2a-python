"""A scripted remote A2A agent served in-process, for the client tests.

No mocks: the node talks to a real a2a-sdk server over a
streaming ASGI transport, so these tests exercise the full wire path.
"""

from __future__ import annotations

import asyncio

from typing import TYPE_CHECKING, Any, cast

import httpx

from google.protobuf import json_format
from langgraph.checkpoint.memory import InMemorySaver
from starlette.applications import Starlette

from a2a.helpers import get_message_text, new_data_part
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import create_agent_card_routes, create_jsonrpc_routes
from a2a.server.tasks import InMemoryTaskStore, TaskUpdater
from a2a.types import (
    AgentCapabilities,
    AgentCard,
    AgentInterface,
    AgentSkill,
    Part,
    Task,
    TaskState,
    TaskStatus,
)
from a2a_sdk_langchain import (
    A2AClientConfig,
    A2ARemoteAgentNode,
    RemoteAgentState,
)
from tests.conftest import single_node_graph


if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

    from langgraph.graph.state import CompiledStateGraph

    from a2a.server.events import EventQueue


AGENT_URL = 'http://remote.test'


class ScriptedExecutor(AgentExecutor):
    """A remote agent whose behavior is picked by the message text.

    - `ask`: asks `Which dates?` with an `Interrupt` artifact; the answer
      completes the task with `Booked for <answer>`.
    - `stream`: streams `Booked your flight` in chunks with progress, then
      replaces it with a final `append=False` artifact.
    - `stream_append`: streams `Booked your flight` with `append=True` ending
      on `last_chunk=True` without a trailing replacement artifact.
    - `two_data`: replies with two adjacent data parts (`{'a': 1}`, `{'b': 2}`).
    - `stream_fail`: emits one `'Partial'` chunk, then fails the task.
    - `fail` / `reject`: fails or rejects the task.
    - `slow`: waits until canceled.
    - anything else: replies `echo: <text> (turn N)`, counting turns per
      contextId.
    """

    def __init__(self) -> None:
        self.received: list[Any] = []
        self.canceled: list[str] = []
        self.turns: dict[str, int] = {}

    async def execute(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        """Runs the scripted behavior for the message."""
        message = context.message
        task_id, context_id = context.task_id, context.context_id
        if message is None or not task_id or not context_id:
            raise ValueError('Request must have a message, task and context')
        text = get_message_text(message)
        data = [
            json_format.MessageToDict(p.data)
            for p in message.parts
            if p.HasField('data')
        ]
        self.received.append(text or data[0])
        updater = TaskUpdater(event_queue, task_id, context_id)
        if context.current_task is None:
            await event_queue.enqueue_event(
                Task(
                    id=task_id,
                    context_id=context_id,
                    status=TaskStatus(state=TaskState.TASK_STATE_SUBMITTED),
                    history=[message],
                )
            )
        waiting = (
            context.current_task is not None
            and context.current_task.status.state
            == TaskState.TASK_STATE_INPUT_REQUIRED
        )
        if waiting:
            await updater.add_artifact(
                [Part(text=f'Booked for {text or data[0]}')], name='Response'
            )
            await updater.complete()
        elif text == 'ask':
            await updater.add_artifact(
                [new_data_part({'id': 'i1', 'value': 'Which dates?'})],
                name='Interrupt',
                last_chunk=True,
            )
            await updater.requires_input(self._say(updater, 'Which dates?'))
        elif text in {'stream', 'stream_append'}:
            await self._stream_reply(updater, replace=text == 'stream')
        elif text == 'two_data':
            await updater.add_artifact(
                [new_data_part({'a': 1}), new_data_part({'b': 2})],
                name='Response',
                last_chunk=True,
            )
            await updater.complete()
        elif text == 'stream_fail':
            await updater.add_artifact(
                [Part(text='Partial')], artifact_id='reply', name='Response'
            )
            await updater.failed(self._say(updater, 'Out of seats'))
        elif text == 'fail':
            await updater.failed(self._say(updater, 'Out of seats'))
        elif text == 'reject':
            await updater.reject(self._say(updater, 'Busy'))
        elif text == 'slow':
            await updater.start_work(self._say(updater, 'Working...'))
            await asyncio.sleep(60)
        else:
            turn = self.turns.get(context_id, 0) + 1
            self.turns[context_id] = turn
            await updater.add_artifact(
                [Part(text=f'echo: {text} (turn {turn})')], name='Response'
            )
            await updater.complete()

    async def cancel(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        """Records the cancel and marks the task CANCELED."""
        if not context.task_id or not context.context_id:
            raise ValueError('Cancel request must have a task and context')
        self.canceled.append(context.task_id)
        await TaskUpdater(
            event_queue, context.task_id, context.context_id
        ).cancel()

    async def _stream_reply(
        self, updater: TaskUpdater, *, replace: bool
    ) -> None:
        if replace:
            await updater.start_work(self._say(updater, 'Searching...'))
        chunks = ['Booked', ' your', ' flight']
        for i, word in enumerate(chunks):
            await updater.add_artifact(
                [Part(text=word)],
                artifact_id='reply',
                name='Response',
                append=i > 0,
                last_chunk=not replace and i == len(chunks) - 1,
            )
        if replace:
            await updater.add_artifact(
                [Part(text='Booked your flight')],
                artifact_id='reply',
                name='Response',
                append=False,
                last_chunk=True,
            )
        await updater.complete()

    @staticmethod
    def _say(updater: TaskUpdater, text: str) -> Any:
        return updater.new_agent_message(parts=[Part(text=text)])


def agent_card(endpoint_url: str = AGENT_URL) -> AgentCard:
    """The agent's card, with its JSON-RPC endpoint at `endpoint_url`."""
    return AgentCard(
        name='travel',
        description='Books trips',
        version='1.0.0',
        capabilities=AgentCapabilities(streaming=True),
        default_input_modes=['text/plain'],
        default_output_modes=['text/plain'],
        skills=[
            AgentSkill(
                id='book', name='book', description='Books trips', tags=['t']
            )
        ],
        supported_interfaces=[
            AgentInterface(
                protocol_binding='JSONRPC',
                protocol_version='1.0',
                url=f'{endpoint_url}/a2a/jsonrpc',
            )
        ],
    )


class StreamingASGITransport(httpx.AsyncBaseTransport):
    """Like `httpx.ASGITransport`, but hands over the body as it is sent.

    `httpx.ASGITransport` waits for the whole response, so a client never
    sees a stream's first events before the server finishes.
    """

    def __init__(self, app: Starlette) -> None:
        self._app = app

    async def handle_async_request(
        self, request: httpx.Request
    ) -> httpx.Response:
        """Runs the app and returns once it starts the response."""
        body = await request.aread()
        started: asyncio.Future[tuple[int, list[Any]]] = (
            asyncio.get_running_loop().create_future()
        )
        chunks: asyncio.Queue[bytes | None] = asyncio.Queue()
        disconnected = asyncio.Event()
        request_sent = False

        async def receive() -> dict[str, Any]:
            nonlocal request_sent
            if not request_sent:
                request_sent = True
                return {'type': 'http.request', 'body': body}
            await disconnected.wait()
            return {'type': 'http.disconnect'}

        async def send(message: Any) -> None:
            if message['type'] == 'http.response.start':
                if not started.done():
                    started.set_result((message['status'], message['headers']))
            elif message['type'] == 'http.response.body':
                await chunks.put(message.get('body', b''))
                if not message.get('more_body', False):
                    await chunks.put(None)

        scope = {
            'type': 'http',
            'asgi': {'version': '3.0'},
            'http_version': '1.1',
            'method': request.method,
            'scheme': request.url.scheme,
            'path': request.url.path,
            'raw_path': request.url.raw_path.split(b'?')[0],
            'query_string': request.url.query,
            'headers': [(k.lower(), v) for k, v in request.headers.raw],
            'server': (request.url.host, request.url.port or 80),
            'client': ('127.0.0.1', 123),
            'root_path': '',
        }

        def on_app_done(task: asyncio.Task[None]) -> None:
            if not started.done():
                started.set_exception(
                    task.exception() or RuntimeError('no reply')
                )

        app = asyncio.create_task(self._app(scope, receive, send))
        app.add_done_callback(on_app_done)
        status, headers = await started

        class Body(httpx.AsyncByteStream):
            async def __aiter__(self) -> Any:
                while (chunk := await chunks.get()) is not None:
                    yield chunk

            async def aclose(self) -> None:
                disconnected.set()
                await asyncio.gather(app, return_exceptions=True)

        return httpx.Response(status, headers=headers, stream=Body())


class WrapPostStreamTransport(httpx.AsyncBaseTransport):
    """Wraps the response body of `POST` requests with a stream generator."""

    def __init__(
        self,
        inner: httpx.AsyncBaseTransport,
        wrap: Callable[[httpx.AsyncByteStream], AsyncIterator[bytes]],
        *,
        once: bool = False,
    ) -> None:
        self._inner = inner
        self._wrap = wrap
        self._once = once
        self._wrapped = False

    async def handle_async_request(
        self, request: httpx.Request
    ) -> httpx.Response:
        """Forwards the request, wrapping the `POST` stream when active."""
        response = await self._inner.handle_async_request(request)
        if request.method != 'POST' or (self._once and self._wrapped):
            return response
        self._wrapped = True
        wrap = self._wrap

        class Body(httpx.AsyncByteStream):
            async def __aiter__(self) -> AsyncIterator[bytes]:
                stream = cast('httpx.AsyncByteStream', response.stream)
                async for chunk in wrap(stream):
                    yield chunk

            async def aclose(self) -> None:
                await response.aclose()

        return httpx.Response(
            response.status_code, headers=response.headers, stream=Body()
        )


class RemoteAgent:
    """The scripted agent and an HTTP client bound to it."""

    def __init__(self, card: AgentCard) -> None:
        self.executor = ScriptedExecutor()
        handler = DefaultRequestHandler(
            agent_executor=self.executor,
            task_store=InMemoryTaskStore(),
            agent_card=card,
        )
        app = Starlette(
            routes=[
                *create_agent_card_routes(agent_card=card),
                *create_jsonrpc_routes(
                    request_handler=handler, rpc_url='/a2a/jsonrpc'
                ),
            ]
        )
        self.transport = StreamingASGITransport(app)
        self.http = httpx.AsyncClient(
            transport=self.transport, base_url=AGENT_URL
        )

    def graph(self, **config: Any) -> CompiledStateGraph[Any, Any, Any, Any]:
        """A graph with one remote node named `travel`."""
        node = A2ARemoteAgentNode(
            AGENT_URL,
            A2AClientConfig(httpx_client=self.http, **config),
            name='travel',
        )
        return single_node_graph(
            'travel',
            node,
            state_schema=RemoteAgentState,
            checkpointer=InMemorySaver(),
        )


def thread(name: str = '1') -> Any:
    """Run config for a LangGraph thread."""
    return {'configurable': {'thread_id': name}}
