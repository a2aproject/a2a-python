"""`to_a2a`: serve a LangGraph graph or any LangChain Runnable over A2A."""

from __future__ import annotations

import json

from pathlib import Path
from typing import TYPE_CHECKING, Any

from google.protobuf.json_format import ParseError
from langgraph.pregel import Pregel
from starlette.applications import Starlette

from a2a.client.card_resolver import parse_agent_card
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import (
    create_agent_card_routes,
    create_jsonrpc_routes,
    create_rest_routes,
)
from a2a.server.tasks import InMemoryTaskStore, TaskStore
from a2a.types import AgentCapabilities, AgentCard, AgentInterface, AgentSkill
from a2a.utils.constants import PROTOCOL_VERSION_1_0, TransportProtocol
from a2a_sdk_langchain.server.executor import (
    A2AServerConfig,
    LangGraphAgentExecutor,
)
from a2a_sdk_langchain.server.runnable import as_graph, runnable_name


if TYPE_CHECKING:
    import os

    from langchain_core.runnables import Runnable
    from langgraph.checkpoint.base import BaseCheckpointSaver


JSONRPC_PATH = '/a2a/jsonrpc'
REST_PATH = '/a2a/rest'

_DEFAULT_GRAPH_NAME = 'LangGraph'
"""The name LangGraph gives a graph when none was set; not a real name."""


def to_a2a(  # noqa: PLR0913
    runnable: Runnable[Any, Any],
    *,
    url: str,
    name: str | None = None,
    description: str | None = None,
    agent_card: AgentCard | str | os.PathLike[str] | None = None,
    task_store: TaskStore | None = None,
    checkpointer: BaseCheckpointSaver | None = None,
    config: A2AServerConfig | None = None,
) -> Starlette:
    """Wraps a LangGraph graph or any LangChain Runnable in an A2A server.

    A compiled LangGraph graph must have a `messages` state key.
    Any other Runnable is wrapped in a one-node graph so the conversation is
    kept per contextId.

    Serves JSON-RPC at `{url}/a2a/jsonrpc`, HTTP+JSON at `{url}/a2a/rest` and
    the agent card at `{url}/.well-known/agent-card.json`. Run the returned
    app with any ASGI server, e.g. `uvicorn.run(app, port=8000)`.

    Args:
        runnable: A compiled graph or any other Runnable.
        url: The public base URL the agent is reached at.
        name: Agent name for the generated card. Required unless
            `agent_card` is given or the agent has its own name.
        description: What the agent does, populates the generated card. Required
            unless `agent_card` is given: callers' LLMs read it to decide
            when to call the agent.
        agent_card: A complete card to serve, or a path to a JSON card file
            (A2A v1.0 or v0.3 format).
        task_store: Where A2A tasks are stored; in-memory by default.
        checkpointer: Where LangGraph conversations are stored, used when the
            graph has no checkpointer of its own; in-memory by default, with
            a warning.
        config: Serving options, such as token streaming.

    Returns:
        A Starlette application.

    Raises:
        ValueError: The name or description is missing, `agent_card` is
            combined with them, or the card file isn't a valid agent card.
        OSError: The card file can't be read.
        RunnableNotSupportedError: The Runnable can't be served as is, e.g.
            a graph without a `messages` key.
    """
    resolved_card = _resolve_agent_card(
        runnable,
        url=url,
        name=name,
        description=description,
        agent_card=agent_card,
    )
    handler = DefaultRequestHandler(
        agent_executor=LangGraphAgentExecutor(
            as_graph(runnable, checkpointer), config
        ),
        task_store=task_store or InMemoryTaskStore(),
        agent_card=resolved_card,
    )
    return Starlette(
        routes=[
            *create_agent_card_routes(agent_card=resolved_card),
            *create_jsonrpc_routes(
                request_handler=handler, rpc_url=JSONRPC_PATH
            ),
            *create_rest_routes(request_handler=handler, path_prefix=REST_PATH),
        ]
    )


def load_agent_card(path: str | os.PathLike[str]) -> AgentCard:
    """Reads an agent card from a JSON file (A2A v1.0 or v0.3 format)."""
    data = json.loads(Path(path).read_text(encoding='utf-8'))
    try:
        return parse_agent_card(data)
    except ParseError as e:
        raise ValueError(f'{path} is not a valid agent card: {e}') from e


def build_agent_card(*, url: str, name: str, description: str) -> AgentCard:
    """The generated card: one generic skill, text in and out, version 1.0.0."""
    base = url.rstrip('/')
    return AgentCard(
        name=name,
        description=description,
        version='1.0.0',
        capabilities=AgentCapabilities(streaming=True),
        default_input_modes=['text/plain'],
        default_output_modes=['text/plain'],
        skills=[
            AgentSkill(
                id=_slug(name),
                name=name,
                description=description,
                tags=['langchain'],
            )
        ],
        supported_interfaces=[
            AgentInterface(
                protocol_binding=TransportProtocol.JSONRPC,
                protocol_version=PROTOCOL_VERSION_1_0,
                url=f'{base}{JSONRPC_PATH}',
            ),
            AgentInterface(
                protocol_binding=TransportProtocol.HTTP_JSON,
                protocol_version=PROTOCOL_VERSION_1_0,
                url=f'{base}{REST_PATH}',
            ),
        ],
    )


def _resolve_agent_card(
    runnable: Runnable[Any, Any],
    *,
    url: str,
    name: str | None,
    description: str | None,
    agent_card: AgentCard | str | os.PathLike[str] | None,
) -> AgentCard:
    if agent_card is not None:
        if name is not None or description is not None:
            raise ValueError(
                'Pass either agent_card or name/description, not both: '
                'agent_card is served as is.'
            )
        if isinstance(agent_card, AgentCard):
            return agent_card
        return load_agent_card(agent_card)
    name = name or _own_name(runnable)
    if not name:
        raise ValueError(
            'to_a2a needs a name for the agent, e.g. '
            "to_a2a(agent, url=..., name='trip_booker', description=...), "
            'or set one on the agent (create_agent(name=...), '
            'compile(name=...) or .with_config(run_name=...)). Or pass a '
            'complete agent_card.'
        )
    if not description:
        raise ValueError(
            'to_a2a needs a description of what the agent does, e.g. '
            "to_a2a(agent, url=..., description='Books trips'). "
            "Callers' LLMs read it to decide when to call the agent. "
            'Or pass a complete agent_card.'
        )
    return build_agent_card(url=url, name=name, description=description)


def _own_name(runnable: Runnable[Any, Any]) -> str | None:
    """The agent's own name; a class name or LangGraph's default isn't one."""
    if isinstance(runnable, Pregel):
        return runnable.name if runnable.name != _DEFAULT_GRAPH_NAME else None
    return runnable_name(runnable)


def _slug(text: str) -> str:
    return ''.join(c if c.isalnum() else '-' for c in text.lower()).strip('-')
