"""Interactive LangGraph client calling the echo agent via `A2ARemoteAgentNode`."""

from __future__ import annotations

import asyncio
import uuid

from typing import TYPE_CHECKING, Any

import httpx

from langchain_core.messages import HumanMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph

from a2a_sdk_langchain import (
    A2AClientConfig,
    A2ARemoteAgentNode,
    RemoteAgentState,
)


if TYPE_CHECKING:
    from langchain_core.runnables import RunnableConfig
    from langgraph.graph.state import CompiledStateGraph


AGENT_NAME = 'echo'


def create_client_graph(
    card_url: str, http_client: httpx.AsyncClient
) -> CompiledStateGraph[Any, Any, Any, Any]:
    """Builds a LangGraph client graph with one `A2ARemoteAgentNode`."""
    node = A2ARemoteAgentNode(
        card_url,
        A2AClientConfig(httpx_client=http_client),
        name=AGENT_NAME,
    )
    return (
        StateGraph(RemoteAgentState)  # ty: ignore[invalid-argument-type]
        .add_node(AGENT_NAME, node)
        .add_edge(START, AGENT_NAME)
        .add_edge(AGENT_NAME, END)
        .compile(checkpointer=InMemorySaver())
    )


async def chat(url: str) -> None:
    """Runs an interactive chat loop against the remote echo agent."""
    config: RunnableConfig = {'configurable': {'thread_id': str(uuid.uuid4())}}
    print(f'Connected to {url}. Type /quit, /exit, or Ctrl-D to exit.')
    async with httpx.AsyncClient() as http_client:
        graph = create_client_graph(url, http_client)
        while True:
            try:
                text = await asyncio.to_thread(input, 'You: ')
            except (EOFError, KeyboardInterrupt):
                break
            if text.strip().lower() in ('/quit', '/exit'):
                break
            if not text.strip():
                continue
            result = await graph.ainvoke(
                {'messages': [HumanMessage(content=text)]}, config=config
            )
            error = result.get('a2a_error', {}).get(AGENT_NAME)
            if error:
                print(f'Error: {error}')
            else:
                print(f'Agent: {result["messages"][-1].text}')
