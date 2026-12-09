"""`to_a2a` with plain LangChain Runnables (LCEL chains, chat models, lambdas).

These go through the real a2a-sdk server and client like the graph tests.
"""

from __future__ import annotations

import logging
import warnings

from typing import Any

import pytest

from langchain_core.chat_history import InMemoryChatMessageHistory
from langchain_core.language_models.fake_chat_models import (
    GenericFakeChatModel,
)
from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    HumanMessage,
    ToolMessage,
)
from langchain_core.output_parsers import StrOutputParser
from langchain_core.prompts import ChatPromptTemplate, MessagesPlaceholder
from langchain_core.runnables import RunnableConfig, RunnableLambda
from langchain_core.runnables.history import RunnableWithMessageHistory
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from typing_extensions import TypedDict

from a2a.types import TaskState
from a2a_sdk_langchain import (
    A2AServerConfig,
    RunnableNotSupportedError,
    to_a2a,
)
from a2a_sdk_langchain.server.runnable import as_graph
from tests.conftest import (
    AGENT_URL,
    RESPONSE_ARTIFACT_NAME,
    build_booking_graph,
    build_echo_graph,
    reply_text,
    send,
    stream_artifact_updates,
    text,
)


def recall_chain() -> Any:
    """An LCEL chain whose reply lists every user message it was given.

    It proves the server passes the earlier turns back in, since the chain
    itself remembers nothing between calls.
    """

    def recall(messages: list[BaseMessage]) -> str:
        users = [m.text for m in messages if isinstance(m, HumanMessage)]
        return f'You said: {" | ".join(users)}'

    prompt = ChatPromptTemplate.from_messages(
        [('system', 'Be brief.'), MessagesPlaceholder('messages')]
    )
    return prompt | RunnableLambda(lambda p: recall(p.to_messages()))


async def test_lcel_chain_gets_conversation_memory(make_client: Any) -> None:
    http = make_client(recall_chain())

    first, _ = await send(http, text('Which city?'))
    second, _ = await send(http, text('Paris'), context_id=first.context_id)
    other, _ = await send(http, text('Rome'))

    assert first.status.state == TaskState.TASK_STATE_COMPLETED
    assert reply_text(first) == 'You said: Which city?'
    assert reply_text(second) == 'You said: Which city? | Paris'
    assert reply_text(other) == 'You said: Rome'


async def test_chain_that_takes_a_string(make_client: Any) -> None:
    summarize = RunnableLambda(lambda t: f'Summary: {t[:12]}...').with_types(
        input_type=str
    )
    http = make_client(summarize)

    task, _ = await send(http, text('A very long article about A2A.'))

    assert reply_text(task) == 'Summary: A very long ...'


async def test_prompt_with_one_variable(make_client: Any) -> None:
    chain = ChatPromptTemplate.from_template(
        'Summarize: {text}'
    ) | RunnableLambda(lambda p: f'Got: {p.to_string()}')
    http = make_client(chain)

    task, _ = await send(http, text('A2A article'))

    assert reply_text(task) == 'Got: Human: Summarize: A2A article'


def user_turns(prompt: Any) -> str:
    """The user messages a prompt received, joined with ' | '."""
    return ' | '.join(m.text for m in prompt.to_messages() if m.type == 'human')


async def test_history_placeholder_gets_the_conversation(
    make_client: Any,
) -> None:
    prompt = ChatPromptTemplate(
        [
            ('system', 'You are a travel assistant.'),
            MessagesPlaceholder('history'),
        ]
    )
    http = make_client(prompt | RunnableLambda(user_turns))

    first, _ = await send(http, text('I want to go to Paris.'))
    second, _ = await send(
        http, text("What's the weather there?"), context_id=first.context_id
    )

    assert second.status.state == TaskState.TASK_STATE_COMPLETED
    assert reply_text(second) == (
        "I want to go to Paris. | What's the weather there?"
    )


async def test_single_text_variable_sees_only_the_latest_message(
    make_client: Any,
) -> None:
    prompt = ChatPromptTemplate.from_template('{question}')
    http = make_client(prompt | RunnableLambda(user_turns))

    first, _ = await send(http, text('I want to go to Paris.'))
    second, _ = await send(
        http, text("What's the weather there?"), context_id=first.context_id
    )

    assert reply_text(second) == "What's the weather there?"


async def test_bare_lambda_gets_the_conversation(make_client: Any) -> None:
    http = make_client(RunnableLambda(lambda msgs: f'{len(msgs)} message(s)'))

    task, _ = await send(http, text('hi'))

    assert reply_text(task) == '1 message(s)'


def test_several_prompt_variables_fail_at_setup_with_a_hint() -> None:
    prompt = ChatPromptTemplate.from_template('{question} about {topic}')

    with pytest.raises(RunnableNotSupportedError, match='LangGraph graph') as e:
        to_a2a(prompt, url=AGENT_URL, name='t', description='d')

    assert "['question', 'topic']" in str(e.value)


async def test_chat_model_tokens_stream_from_a_chain(make_client: Any) -> None:
    chain = (
        ChatPromptTemplate.from_messages([MessagesPlaceholder('messages')])
        | GenericFakeChatModel(messages=iter([AIMessage('one two three')]))
        | StrOutputParser()
    )
    http = make_client(chain, A2AServerConfig(stream_tokens=True))

    updates = await stream_artifact_updates(http, text('hi'))

    assert len(updates) > 2
    assert updates[-1].last_chunk
    assert updates[0].artifact.name == RESPONSE_ARTIFACT_NAME


async def test_only_the_final_reply_is_stored() -> None:
    def agent_returning_full_history(prompt: Any) -> dict[str, Any]:
        """Like a legacy agent: the conversation plus its internal steps."""
        tool_call = {'name': 'lookup', 'args': {}, 'id': 'call-1'}
        return {
            'messages': [
                *prompt.to_messages(),
                AIMessage('', tool_calls=[tool_call]),
                ToolMessage('internal result', tool_call_id='call-1'),
                AIMessage('final answer'),
            ]
        }

    chain = ChatPromptTemplate.from_messages(
        [MessagesPlaceholder('messages')]
    ) | RunnableLambda(agent_returning_full_history)
    graph = as_graph(chain, InMemorySaver())
    thread = RunnableConfig(configurable={'thread_id': 't'})

    await graph.ainvoke({'messages': [HumanMessage('q1')]}, thread)
    out = await graph.ainvoke({'messages': [HumanMessage('q2')]}, thread)

    assert [(m.type, m.text) for m in out['messages']] == [
        ('human', 'q1'),
        ('ai', 'final answer'),
        ('human', 'q2'),
        ('ai', 'final answer'),
    ]


def test_graph_with_a_checkpointer_passes_through_unchanged() -> None:
    graph = build_booking_graph().copy(update={'checkpointer': InMemorySaver()})

    assert as_graph(graph) is graph


def test_checkpointer_argument_is_used_and_graph_left_unchanged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    graph = build_echo_graph()
    saver = InMemorySaver()

    with caplog.at_level(logging.WARNING):
        served = as_graph(graph, saver)

    assert served.checkpointer is saver
    assert graph.checkpointer is None
    assert 'no checkpointer' not in caplog.text


def test_missing_checkpointer_falls_back_with_a_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING):
        served = as_graph(build_echo_graph())

    assert isinstance(served.checkpointer, InMemorySaver)
    assert 'no checkpointer' in caplog.text


def test_graphs_own_checkpointer_wins() -> None:
    own = InMemorySaver()
    graph = build_echo_graph().copy(update={'checkpointer': own})

    assert as_graph(graph, InMemorySaver()).checkpointer is own


def test_graph_without_messages_key_is_rejected() -> None:
    class State(TypedDict):
        question: str
        answer: str

    graph = (
        StateGraph(State)  # ty: ignore[invalid-argument-type]
        .add_node('solve', lambda state: {'answer': state['question']})
        .add_edge(START, 'solve')
        .add_edge('solve', END)
        .compile(name='qa')
    )

    with pytest.raises(RunnableNotSupportedError, match='no `messages`'):
        to_a2a(graph, url=AGENT_URL, description='Answers questions')


def test_runnable_with_its_own_history_is_rejected() -> None:
    with warnings.catch_warnings():
        warnings.simplefilter('ignore', DeprecationWarning)
        wrapped = RunnableWithMessageHistory(
            RunnableLambda(lambda _: 'hi'),
            lambda _: InMemoryChatMessageHistory(),
            input_messages_key='messages',
        )

    with pytest.raises(RunnableNotSupportedError, match='own history'):
        to_a2a(wrapped, url=AGENT_URL, name='t', description='d')
