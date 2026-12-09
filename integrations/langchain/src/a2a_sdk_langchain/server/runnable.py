"""Serve any LangChain Runnable.

`as_graph` wraps a plain Runnable (e.g. `prompt | model | parser`) in a
one-node graph whose checkpointer keeps the conversation per contextId.

- It can't pause, so it never reports INPUT_REQUIRED.
- It sees earlier turns only if it takes a list of messages (`messages` or a
  `MessagesPlaceholder`); a single text variable gets only the latest message.
- Only the user's messages and final replies are stored, not tool calls.
"""

from __future__ import annotations

import logging

from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any

from langchain_core.documents import Document
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.prompt_values import PromptValue
from langchain_core.runnables import RunnableLambda
from langchain_core.runnables.history import RunnableWithMessageHistory
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, MessagesState, StateGraph
from langgraph.pregel import Pregel

from a2a_sdk_langchain._converters import last_ai_message, structured_reply


if TYPE_CHECKING:
    from langchain_core.runnables import Runnable
    from langgraph.checkpoint.base import BaseCheckpointSaver


logger = logging.getLogger(__name__)


InputBuilder = Callable[[Sequence[BaseMessage]], Any]
"""Builds the Runnable's input from the conversation so far."""


class RunnableNotSupportedError(TypeError):
    """The Runnable cannot be served as is; the message says what to change."""


def as_graph(
    agent: Runnable[Any, Any],
    checkpointer: BaseCheckpointSaver | None = None,
) -> Pregel:
    """Returns a graph ready to serve.

    A graph must have a `messages` state key, which is where the A2A message
    goes; any other Runnable is wrapped in a one-node graph. A graph without
    a checkpointer gets `checkpointer`, or an in-memory one with a warning.
    The caller's graph object is left unchanged.
    """
    if isinstance(agent, Pregel):
        _require_messages_key(agent)
        graph = agent
    else:
        graph = _runnable_as_graph(agent)
    if graph.checkpointer is None:
        if checkpointer is None:
            logger.warning(
                'Graph %r has no checkpointer; using an in-memory one. '
                'Conversations are lost on restart.',
                graph.name,
            )
            checkpointer = InMemorySaver()
        graph = graph.copy(update={'checkpointer': checkpointer})
    return graph


def _require_messages_key(graph: Pregel) -> None:
    properties = graph.get_input_jsonschema().get('properties') or {}
    if 'messages' not in properties:
        raise RunnableNotSupportedError(
            f'Graph {graph.name!r} has no `messages` state key, so it cannot '
            'take A2A text and file parts. Add `messages` to its state, e.g. '
            'by building it on MessagesState.'
        )


def _runnable_as_graph(runnable: Runnable[Any, Any]) -> Pregel:
    """Wraps a Runnable in a one-node graph over the conversation messages.

    The node is a LangChain pipe: build the input from the conversation, run
    the Runnable, wrap its output as a state update. Its LLM tokens stream
    like any graph node's, and it is not compiled with a checkpointer: the
    executor attaches one.
    """
    if isinstance(runnable, RunnableWithMessageHistory):
        raise RunnableNotSupportedError(
            'This Runnable keeps its own history (RunnableWithMessageHistory), '
            'but to_a2a already keeps the conversation per contextId. Pass '
            'the chain you wrapped in RunnableWithMessageHistory instead.'
        )
    to_input = _infer_input(runnable)

    def from_state(state: MessagesState) -> Any:
        return to_input(state['messages'])

    def to_state_update(output: Any) -> dict[str, list[BaseMessage]]:
        return {'messages': [_reply(output)]}

    node = (
        RunnableLambda(from_state) | runnable | RunnableLambda(to_state_update)
    )
    return (
        StateGraph(MessagesState)  # ty: ignore[invalid-argument-type]
        .add_node('runnable', node)
        .add_edge(START, 'runnable')
        .add_edge('runnable', END)
        .compile(name=runnable_name(runnable))
    )


def runnable_name(runnable: Runnable[Any, Any]) -> str | None:
    """`run_name` from `with_config(...)`, if set."""
    config = getattr(runnable, 'config', None) or {}
    return config.get('run_name')


def _infer_input(runnable: Runnable[Any, Any]) -> InputBuilder:
    """Picks how to feed the conversation to a Runnable from its input schema.

    Called when to_a2a is set up, so a Runnable whose input can't be built
    fails then, with a message saying what to do, not on the first request.
    """
    schema = runnable.get_input_jsonschema()
    properties = schema.get('properties') or {}
    required = schema.get('required') or list(properties)
    if 'messages' in properties:
        return lambda messages: {'messages': list(messages)}
    if schema.get('type') == 'string':
        return _last_text
    if schema.get('type') == 'object' and len(required) == 1:
        name = required[0]
        if properties.get(name, {}).get('type') == 'array':
            # e.g. MessagesPlaceholder('history'): the whole conversation.
            return lambda messages: {name: list(messages)}
        return lambda messages: {name: _last_text(messages)}
    if schema.get('type') == 'object' and required:
        raise RunnableNotSupportedError(
            f'The Runnable takes the variables {sorted(required)}, and to_a2a '
            'cannot tell which one holds the user message. Wrap it in a '
            'LangGraph graph that builds its input from `messages`.'
        )
    # No usable schema (a lambda, or a chat model accepting several input
    # types): the conversation as a list of messages fits most of these.
    return list


def _last_text(messages: Sequence[BaseMessage]) -> str:
    return messages[-1].text if messages else ''


def _reply(output: Any) -> BaseMessage:
    """Turns a Runnable's output into the reply message.

    - A message or string is the reply as is (text, images, files).
    - `{"messages": [...]}` (an agent's output) gives its last AI message
      with content, so the agent's tool calls aren't stored.
    - `{"output": ...}` (legacy agent executors) gives that value as text.
    - Other structured output (a dict, a Pydantic model, a list, a number),
      e.g. from `JsonOutputParser` or `with_structured_output`, is sent as an
      A2A data part.
    - Output that is not an answer (no output, a prompt with no model after
      it, retrieved documents) is an error, since it means the chain is
      incomplete.
    """
    if isinstance(output, BaseMessage):
        return output
    if isinstance(output, str):
        return AIMessage(content=output)
    if isinstance(output, dict) and 'messages' in output:
        return last_ai_message(output['messages']) or output['messages'][-1]
    if isinstance(output, dict) and 'output' in output:
        return AIMessage(content=str(output['output']))
    if (
        output is None
        or isinstance(output, PromptValue)
        or _is_documents(output)
    ):
        raise RunnableNotSupportedError(
            f'The Runnable returned {_describe(output)}, which is not an '
            'answer. Add the missing step, e.g. a chat model after a prompt.'
        )
    try:
        return structured_reply(output)
    except TypeError as e:
        raise RunnableNotSupportedError(
            f'The Runnable returned {type(output).__name__}, which to_a2a '
            'cannot send as text or JSON. End the chain with a step that '
            'returns a string, a message or JSON-compatible data.'
        ) from e


def _is_documents(output: Any) -> bool:
    return (
        isinstance(output, list)
        and bool(output)
        and all(isinstance(item, Document) for item in output)
    )


def _describe(output: Any) -> str:
    if output is None:
        return 'None'
    if _is_documents(output):
        return 'a list of Documents'
    return type(output).__name__
