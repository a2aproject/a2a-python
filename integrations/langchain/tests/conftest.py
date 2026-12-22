"""Shared helpers: real graphs served in-process with `to_a2a`.

No mocks: requests go through the real a2a-sdk server and client over an
`httpx.ASGITransport`, so these tests exercise the full wire path.
"""

from __future__ import annotations

import asyncio
import uuid

from typing import TYPE_CHECKING, Any

import httpx
import pytest

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk
from langchain_core.outputs import (
    ChatGeneration,
    ChatGenerationChunk,
    ChatResult,
)
from langgraph.config import get_stream_writer
from langgraph.graph import END, START, MessagesState, StateGraph
from langgraph.types import interrupt

from a2a.client import ClientConfig, create_client
from a2a.helpers import get_artifact_text, get_data_parts, get_message_text
from a2a.types import (
    CancelTaskRequest,
    GetTaskRequest,
    Message,
    Part,
    Role,
    SendMessageConfiguration,
    SendMessageRequest,
    Task,
    TaskArtifactUpdateEvent,
    TaskState,
)
from a2a_sdk_langchain import A2AServerConfig, to_a2a


if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from langchain_core.runnables import Runnable
    from langgraph.graph.state import CompiledStateGraph


AGENT_URL = 'http://agent.test'
RESPONSE_ARTIFACT_NAME = 'Assistant Response'


def single_node_graph(
    node_name: str,
    action: Any,
    *,
    state_schema: Any = MessagesState,
    name: str | None = None,
    checkpointer: Any = None,
) -> CompiledStateGraph[Any, Any, Any, Any]:
    """Compiles a one-node `StateGraph` (`START -> node_name -> END`)."""
    return (
        StateGraph(state_schema)
        .add_node(node_name, action)
        .add_edge(START, node_name)
        .add_edge(node_name, END)
        .compile(checkpointer=checkpointer, name=name)
    )


def build_echo_graph() -> CompiledStateGraph[Any, Any, Any, Any]:
    """Replies `echo: <text>`; counts the user turns it has seen."""

    def reply(state: MessagesState) -> dict[str, Any]:
        get_stream_writer()({'progress': 'Thinking...'})
        turns = sum(1 for m in state['messages'] if m.type == 'human')
        last = state['messages'][-1].text
        return {
            'messages': [
                {'role': 'assistant', 'content': f'echo: {last} (turn {turns})'}
            ]
        }

    return single_node_graph('reply', reply, name='echo')


def build_booking_graph() -> CompiledStateGraph[Any, Any, Any, Any]:
    """Asks for dates with `interrupt()` before booking."""

    def book(state: MessagesState) -> dict[str, Any]:
        dates = interrupt({'question': 'Which dates?'})
        city = state['messages'][-1].text
        return {
            'messages': [
                {'role': 'assistant', 'content': f'Booked {city} for {dates}'}
            ]
        }

    return single_node_graph('book', book, name='booking')


def build_slow_graph(seconds: float) -> CompiledStateGraph[Any, Any, Any, Any]:
    """Sleeps before replying, to exercise cancel and concurrency."""

    async def slow(state: MessagesState) -> dict[str, Any]:
        await asyncio.sleep(seconds)
        return {'messages': [{'role': 'assistant', 'content': 'done'}]}

    return single_node_graph('slow', slow, name='slow')


def build_failing_graph() -> CompiledStateGraph[Any, Any, Any, Any]:
    """Raises inside a node."""

    def boom(state: MessagesState) -> dict[str, Any]:
        raise RuntimeError('secret internal detail')

    return single_node_graph('boom', boom, name='failing')


STREAMED_REPLY = ['Booked', ' your', ' flight']


class WordByWordModel(BaseChatModel):
    """A fake LLM that streams `STREAMED_REPLY` one word at a time.

    With `blocks`, each chunk's content is a list of text blocks, as some
    models (e.g. Anthropic) stream it, instead of a string.
    """

    blocks: bool = False

    @property
    def _llm_type(self) -> str:
        return 'word-by-word'

    def _generate(self, *args: Any, **kwargs: Any) -> ChatResult:
        message = AIMessage(content=''.join(STREAMED_REPLY))
        return ChatResult(generations=[ChatGeneration(message=message)])

    async def _astream(
        self, *args: Any, **kwargs: Any
    ) -> AsyncIterator[ChatGenerationChunk]:
        for word in STREAMED_REPLY:
            content: Any = (
                [{'type': 'text', 'text': word, 'index': 0}]
                if self.blocks
                else word
            )
            yield ChatGenerationChunk(message=AIMessageChunk(content=content))


def build_model_graph(
    model: BaseChatModel, nodes: tuple[str, ...] = ('answer',)
) -> CompiledStateGraph[Any, Any, Any, Any]:
    """Calls `model` in each node in turn; the last node's reply is kept."""

    async def call_model(state: MessagesState) -> dict[str, Any]:
        return {'messages': [await model.ainvoke(state['messages'])]}

    builder = StateGraph(MessagesState)  # ty: ignore[invalid-argument-type]
    previous = START
    for node in nodes:
        builder.add_node(node, call_model)
        builder.add_edge(previous, node)
        previous = node
    builder.add_edge(previous, END)
    return builder.compile(name='model')


@pytest.fixture
async def make_client() -> AsyncIterator[Any]:
    """Returns a factory for httpx clients bound to in-process agents."""
    clients: list[httpx.AsyncClient] = []

    def factory(
        agent: Runnable[Any, Any],
        config: A2AServerConfig | None = None,
        **to_a2a_kwargs: Any,
    ) -> httpx.AsyncClient:
        to_a2a_kwargs.setdefault('description', 'A test agent')
        to_a2a_kwargs.setdefault('name', 'test_agent')
        app = to_a2a(agent, url=AGENT_URL, config=config, **to_a2a_kwargs)
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=AGENT_URL
        )
        clients.append(client)
        return client

    yield factory
    for client in clients:
        await client.aclose()


def text(value: str) -> list[Part]:
    """A message body with one text part."""
    return [Part(text=value)]


def user_message(
    parts: list[Part], *, context_id: str = '', task_id: str = ''
) -> Message:
    """A user message with a fresh message id."""
    return Message(
        role=Role.ROLE_USER,
        message_id=str(uuid.uuid4()),
        parts=parts,
        context_id=context_id,
        task_id=task_id,
    )


async def send(  # noqa: PLR0913
    http: httpx.AsyncClient,
    parts: list[Part],
    *,
    context_id: str = '',
    task_id: str = '',
    streaming: bool = True,
    return_immediately: bool = False,
) -> tuple[Task, list[str]]:
    """Sends one message; returns the final task and WORKING status texts."""
    client = await create_client(
        AGENT_URL,
        client_config=ClientConfig(httpx_client=http, streaming=streaming),
    )
    request = SendMessageRequest(
        message=user_message(parts, context_id=context_id, task_id=task_id),
        configuration=SendMessageConfiguration(
            return_immediately=return_immediately
        ),
    )
    task_ref: str | None = None
    progress: list[str] = []
    async for event in client.send_message(request):
        if event.HasField('task'):
            task_ref = event.task.id
        if event.HasField('status_update'):
            task_ref = task_ref or event.status_update.task_id
            status = event.status_update.status
            if status.state == TaskState.TASK_STATE_WORKING and status.HasField(
                'message'
            ):
                progress.append(get_message_text(status.message))
    if task_ref is None:
        raise AssertionError('The server sent no task')
    return await get_task(http, task_ref), progress


async def stream_artifact_updates(
    http: httpx.AsyncClient, parts: list[Part]
) -> list[TaskArtifactUpdateEvent]:
    """Sends one streaming message; returns the artifact updates in order."""
    client = await create_client(
        AGENT_URL, client_config=ClientConfig(httpx_client=http)
    )
    request = SendMessageRequest(message=user_message(parts))
    return [
        event.artifact_update
        async for event in client.send_message(request)
        if event.HasField('artifact_update')
    ]


async def resume(
    http: httpx.AsyncClient, task: Task, parts: list[Part]
) -> tuple[Task, list[str]]:
    """Sends a reply to an existing waiting task."""
    return await send(http, parts, context_id=task.context_id, task_id=task.id)


async def cancel_task(http: httpx.AsyncClient, task_id: str) -> Task:
    """Cancels a task on the server."""
    client = await create_client(
        AGENT_URL, client_config=ClientConfig(httpx_client=http)
    )
    return await client.cancel_task(CancelTaskRequest(id=task_id))


async def get_task(http: httpx.AsyncClient, task_id: str) -> Task:
    """Fetches the task as the server stores it."""
    client = await create_client(
        AGENT_URL, client_config=ClientConfig(httpx_client=http)
    )
    return await client.get_task(GetTaskRequest(id=task_id))


def interrupt_data(task: Task) -> list[Any]:
    """Deserialized data parts from the task's latest `Interrupt` artifact."""
    artifact = next(
        a for a in reversed(task.artifacts) if a.name == 'Interrupt'
    )
    return get_data_parts(artifact.parts)


def reply_text(task: Task) -> str:
    """The text of the task's reply artifact."""
    return '\n'.join(
        get_artifact_text(a)
        for a in task.artifacts
        if a.name == RESPONSE_ARTIFACT_NAME
    )
