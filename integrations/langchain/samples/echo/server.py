"""Echo A2A server wrapped in `to_a2a`."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from better_profanity import profanity
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, MessagesState, StateGraph

from a2a_sdk_langchain import to_a2a


if TYPE_CHECKING:
    from starlette.applications import Starlette


POLITE_REPLY = (
    "Don't try to make me say bad words, please... I'm a polite agent! :) <3"
)


def _reply(state: MessagesState) -> dict[str, list[AIMessage]]:
    last = state['messages'][-1].text
    if profanity.contains_profanity(last):
        return {'messages': [AIMessage(content=POLITE_REPLY)]}
    turns = sum(1 for msg in state['messages'] if msg.type == 'human')
    return {'messages': [AIMessage(content=f'echo: {last} (turn {turns})')]}


def create_app(base_url: str) -> Starlette:
    """Builds the A2A server app wrapping the echo graph."""
    graph = (
        StateGraph(MessagesState)  # ty: ignore[invalid-argument-type]
        .add_node('reply', _reply)
        .add_edge(START, 'reply')
        .add_edge('reply', END)
        .compile(checkpointer=InMemorySaver())
    )
    return to_a2a(
        graph,
        url=base_url,
        name='echo',
        description='Echoes messages with a turn count.',
    )


def build_server(host: str, port: int, *, log_level: str = 'info') -> Any:
    """Creates a uvicorn server for the echo app."""
    # Imported lazily so `chat` and tests run without uvicorn installed.
    import uvicorn  # noqa: PLC0415

    base_url = f'http://{host}:{port}'
    return uvicorn.Server(
        uvicorn.Config(
            create_app(base_url), host=host, port=port, log_level=log_level
        )
    )


async def serve(host: str, port: int) -> None:
    """Runs the echo A2A server."""
    await build_server(host, port).serve()
