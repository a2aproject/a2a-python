"""`to_a2a` with LangGraph graphs, through the real a2a-sdk client and server."""

from __future__ import annotations

import asyncio
import uuid

from datetime import date
from typing import Any

import pytest

from langchain_core.language_models.fake_chat_models import (
    GenericFakeChatModel,
)
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, MessagesState, StateGraph
from langgraph.types import interrupt

from a2a.client import ClientConfig, create_client
from a2a.helpers import get_artifact_text, get_message_text, new_data_part
from a2a.types import CancelTaskRequest, Task, TaskState
from a2a_sdk_langchain import A2AServerConfig
from a2a_sdk_langchain.server.executor import LangGraphAgentExecutor
from tests.conftest import (
    AGENT_URL,
    STREAMED_REPLY,
    WordByWordModel,
    build_booking_graph,
    build_echo_graph,
    build_failing_graph,
    build_model_graph,
    build_slow_graph,
    get_task,
    reply_text,
    send,
    stream_artifact_updates,
    text,
)


def build_two_question_graph() -> Any:
    """Asks two questions at once, from two nodes running in parallel."""

    def approve_payment(state: MessagesState) -> dict[str, Any]:
        answer = interrupt('Approve the $500 payment?')
        return {'messages': [AIMessage(f'payment={answer}')]}

    def delete_account(state: MessagesState) -> dict[str, Any]:
        answer = interrupt('Delete the old account?')
        return {'messages': [AIMessage(f'delete={answer}')]}

    def summary(state: MessagesState) -> dict[str, Any]:
        answers = sorted(m.text for m in state['messages'] if m.type == 'ai')
        return {'messages': [AIMessage(', '.join(answers))]}

    return (
        StateGraph(MessagesState)  # ty: ignore[invalid-argument-type]
        .add_node('pay', approve_payment)
        .add_node('delete', delete_account)
        .add_node('summary', summary)
        .add_edge(START, 'pay')
        .add_edge(START, 'delete')
        .add_edge(['pay', 'delete'], 'summary')
        .add_edge('summary', END)
        .compile(name='billing')
    )


def interrupt_ids(task: Task) -> dict[str, str]:
    """Maps each pending question to its interrupt id."""
    artifact = next(a for a in task.artifacts if a.name == 'Interrupt')
    ids = {}
    for part in artifact.parts:
        fields = part.data.struct_value.fields
        ids[fields['value'].string_value] = fields['id'].string_value
    return ids


class FailingSaver(InMemorySaver):
    """A checkpointer whose database can be made unreachable mid-test."""

    unreachable = False

    async def aget_tuple(self, config: Any) -> Any:
        if self.unreachable:
            raise ConnectionError(
                'could not connect to postgres://admin:hunter2@db.internal/agents'
            )
        return await super().aget_tuple(config)


@pytest.mark.parametrize('streaming', [True, False])
async def test_reply_and_progress(make_client: Any, streaming: bool) -> None:
    http = make_client(build_echo_graph())

    task, progress = await send(http, text('hi'), streaming=streaming)

    assert task.status.state == TaskState.TASK_STATE_COMPLETED
    assert reply_text(task) == 'echo: hi (turn 1)'
    if streaming:
        assert 'Thinking...' in progress


async def test_context_id_keeps_conversation_memory(make_client: Any) -> None:
    http = make_client(build_echo_graph())

    first, _ = await send(http, text('one'))
    second, _ = await send(http, text('two'), context_id=first.context_id)
    other, _ = await send(http, text('three'))

    assert reply_text(second) == 'echo: two (turn 2)'
    assert reply_text(other) == 'echo: three (turn 1)'


async def test_interrupt_round_trip_with_text_answer(make_client: Any) -> None:
    http = make_client(build_booking_graph())

    task, _ = await send(http, text('Paris'))
    assert task.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
    assert get_message_text(task.status.message) == 'Which dates?'
    interrupt_artifact = next(
        a for a in task.artifacts if a.name == 'Interrupt'
    )
    data = interrupt_artifact.parts[0].data.struct_value
    question = data.fields['value'].struct_value.fields['question']
    assert question.string_value == 'Which dates?'
    assert data.fields['id'].string_value

    resumed, _ = await send(
        http, text('Dec 3-7'), context_id=task.context_id, task_id=task.id
    )

    assert resumed.status.state == TaskState.TASK_STATE_COMPLETED
    assert reply_text(resumed) == 'Booked Paris for Dec 3-7'


async def test_interrupt_resume_with_data_part(make_client: Any) -> None:
    http = make_client(build_booking_graph())
    task, _ = await send(http, text('Rome'))

    resumed, _ = await send(
        http,
        [new_data_part({'resume': 'May 1-2'})],
        context_id=task.context_id,
        task_id=task.id,
    )

    assert reply_text(resumed) == 'Booked Rome for May 1-2'


async def test_two_pending_interrupts_resume_by_id(make_client: Any) -> None:
    # Two nodes run in parallel and each calls interrupt(); the answer maps
    # each interrupt id to its value, as with LangGraph Server.
    def ask_dates(state: MessagesState) -> dict[str, Any]:
        return {'messages': [AIMessage(f'dates={interrupt("Which dates?")}')]}

    def ask_seat(state: MessagesState) -> dict[str, Any]:
        return {'messages': [AIMessage(f'seat={interrupt("Which seat?")}')]}

    def summary(state: MessagesState) -> dict[str, Any]:
        answers = sorted(m.text for m in state['messages'] if m.type == 'ai')
        return {'messages': [AIMessage(', '.join(answers))]}

    graph = (
        StateGraph(MessagesState)  # ty: ignore[invalid-argument-type]
        .add_node('dates', ask_dates)
        .add_node('seat', ask_seat)
        .add_node('summary', summary)
        .add_edge(START, 'dates')
        .add_edge(START, 'seat')
        .add_edge(['dates', 'seat'], 'summary')
        .add_edge('summary', END)
        .compile(name='parallel')
    )
    http = make_client(graph)
    task, _ = await send(http, text('Book'))
    interrupt_artifact = next(
        a for a in task.artifacts if a.name == 'Interrupt'
    )
    ids = {}
    for part in interrupt_artifact.parts:
        fields = part.data.struct_value.fields
        ids[fields['value'].string_value] = fields['id'].string_value
    answer = {ids['Which dates?']: 'May 1-2', ids['Which seat?']: '12A'}

    resumed, _ = await send(
        http,
        [new_data_part({'resume': answer})],
        context_id=task.context_id,
        task_id=task.id,
    )

    assert resumed.status.state == TaskState.TASK_STATE_COMPLETED
    assert reply_text(resumed) == 'dates=May 1-2, seat=12A'


async def test_two_pending_interrupts_are_both_shown(make_client: Any) -> None:
    http = make_client(build_two_question_graph())

    task, _ = await send(http, text('Clean up my billing'))

    assert task.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
    status = get_message_text(task.status.message)
    assert 'Approve the $500 payment?' in status
    assert 'Delete the old account?' in status


async def test_plain_answer_to_two_pending_interrupts_is_refused(
    make_client: Any,
) -> None:
    http = make_client(build_two_question_graph())
    task, _ = await send(http, text('Clean up my billing'))

    resumed, _ = await send(
        http, text('yes'), context_id=task.context_id, task_id=task.id
    )

    assert resumed.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
    # The agent's message tells the user how to answer properly, by question id.
    # That text is only sent when an answer is refused.
    assert '<interrupt id>' in get_message_text(resumed.status.message)

    # The "yes" was not used for either question: answering both with "no"
    # now gives "no" for both.
    ids = interrupt_ids(task)
    answer = {
        ids['Approve the $500 payment?']: 'no',
        ids['Delete the old account?']: 'no',
    }
    final, _ = await send(
        http,
        [new_data_part({'resume': answer})],
        context_id=task.context_id,
        task_id=task.id,
    )
    assert reply_text(final) == 'delete=no, payment=no'


async def test_partial_answer_leaves_the_other_interrupt_pending(
    make_client: Any,
) -> None:
    # As in LangGraph, a map may answer only some questions; the rest are
    # answered in a later message.
    http = make_client(build_two_question_graph())
    task, _ = await send(http, text('Clean up my billing'))
    ids = interrupt_ids(task)

    partial, _ = await send(
        http,
        [new_data_part({'resume': {ids['Approve the $500 payment?']: 'yes'}})],
        context_id=task.context_id,
        task_id=task.id,
    )

    assert partial.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
    assert get_message_text(partial.status.message) == 'Delete the old account?'

    resumed, _ = await send(
        http,
        [new_data_part({'resume': {ids['Delete the old account?']: 'no'}})],
        context_id=task.context_id,
        task_id=task.id,
    )

    assert resumed.status.state == TaskState.TASK_STATE_COMPLETED
    assert reply_text(resumed) == 'delete=no, payment=yes'


async def test_answering_each_pending_interrupt_by_id_completes(
    make_client: Any,
) -> None:
    http = make_client(build_two_question_graph())
    task, _ = await send(http, text('Clean up my billing'))
    ids = interrupt_ids(task)
    answer = {
        ids['Approve the $500 payment?']: 'yes',
        ids['Delete the old account?']: 'no',
    }

    resumed, _ = await send(
        http,
        [new_data_part({'resume': answer})],
        context_id=task.context_id,
        task_id=task.id,
    )

    assert resumed.status.state == TaskState.TASK_STATE_COMPLETED
    assert reply_text(resumed) == 'delete=no, payment=yes'


async def test_waiting_task_without_answer_stays_input_required(
    make_client: Any,
) -> None:
    http = make_client(build_booking_graph())
    task, _ = await send(http, text('Oslo'))

    again, _ = await send(
        http,
        [new_data_part({'unrelated': True})],
        context_id=task.context_id,
        task_id=task.id,
    )

    assert again.status.state == TaskState.TASK_STATE_INPUT_REQUIRED


async def test_failure_hides_exception_details(make_client: Any) -> None:
    http = make_client(build_failing_graph())

    task, _ = await send(http, text('hi'))

    assert task.status.state == TaskState.TASK_STATE_FAILED
    message = get_message_text(task.status.message)
    assert 'error id' in message
    assert 'secret internal detail' not in message


async def test_concurrent_request_on_same_context_is_rejected(
    make_client: Any,
) -> None:
    http = make_client(build_slow_graph(1.0))
    context_id = str(uuid.uuid4())

    first = asyncio.create_task(send(http, text('a'), context_id=context_id))
    await asyncio.sleep(0.3)
    second, _ = await send(http, text('b'), context_id=context_id)
    first_task, _ = await first

    assert second.status.state == TaskState.TASK_STATE_REJECTED
    first_task = await get_task(http, first_task.id)
    assert first_task.status.state == TaskState.TASK_STATE_COMPLETED


async def test_cancel_stops_the_run(make_client: Any) -> None:
    http = make_client(build_slow_graph(5.0))
    client = await create_client(
        AGENT_URL, client_config=ClientConfig(httpx_client=http)
    )

    # Non-streaming: httpx's ASGITransport buffers a streamed response until
    # the run ends, so a streaming send would not return before completion.
    task, _ = await send(
        http, text('go'), streaming=False, return_immediately=True
    )
    assert task.status.state in (
        TaskState.TASK_STATE_SUBMITTED,
        TaskState.TASK_STATE_WORKING,
    )
    canceled = await client.cancel_task(CancelTaskRequest(id=task.id))

    assert canceled.status.state == TaskState.TASK_STATE_CANCELED


async def test_next_message_after_cancel_sees_finished_steps(
    make_client: Any,
) -> None:
    # The doc's caveat: in A2A a canceled task is final, but LangGraph keeps
    # the steps that finished before the cancel, so the next turn sees them.
    async def fast(state: MessagesState) -> dict[str, Any]:
        return {'messages': [AIMessage('step one done')]}

    async def slow(state: MessagesState) -> dict[str, Any]:
        await asyncio.sleep(5.0)
        return {'messages': [AIMessage('step two done')]}

    def recall(state: MessagesState) -> dict[str, Any]:
        seen = [m.text for m in state['messages'] if m.type == 'ai']
        return {'messages': [AIMessage(f'seen: {seen}')]}

    def route(state: MessagesState) -> str:
        return 'recall' if state['messages'][-1].text == 'again' else 'fast'

    graph = (
        StateGraph(MessagesState)  # ty: ignore[invalid-argument-type]
        .add_node('fast', fast)
        .add_node('slow', slow)
        .add_node('recall', recall)
        .add_conditional_edges(START, route, ['fast', 'recall'])
        .add_edge('fast', 'slow')
        .add_edge('slow', END)
        .add_edge('recall', END)
        .compile(name='two_steps')
    )
    http = make_client(graph)
    client = await create_client(
        AGENT_URL, client_config=ClientConfig(httpx_client=http)
    )
    task, _ = await send(
        http, text('go'), streaming=False, return_immediately=True
    )
    await asyncio.sleep(0.3)
    await client.cancel_task(CancelTaskRequest(id=task.id))

    after, _ = await send(http, text('again'), context_id=task.context_id)

    assert reply_text(after) == "seen: ['step one done']"


async def test_tokens_are_not_streamed_by_default(make_client: Any) -> None:
    http = make_client(build_model_graph(WordByWordModel()))

    updates = await stream_artifact_updates(http, text('hi'))

    assert len(updates) == 1
    assert updates[0].last_chunk
    assert get_artifact_text(updates[0].artifact) == ''.join(STREAMED_REPLY)


async def test_token_streaming_is_opt_in(make_client: Any) -> None:
    model = GenericFakeChatModel(messages=iter([AIMessage('one two three')]))
    http = make_client(
        build_model_graph(model), A2AServerConfig(stream_tokens=True)
    )

    updates = await stream_artifact_updates(http, text('hi'))

    assert len(updates) > 2
    assert updates[-1].last_chunk
    assert not updates[-1].append
    assert get_artifact_text(updates[-1].artifact) == 'one two three'
    assert len({u.artifact.artifact_id for u in updates}) == 1


async def test_token_nodes_limit_which_nodes_stream(make_client: Any) -> None:
    # 'route' stands for an internal LLM call the caller shouldn't see.
    http = make_client(
        build_model_graph(WordByWordModel(), nodes=('route', 'answer')),
        A2AServerConfig(stream_tokens=True, token_nodes=frozenset({'answer'})),
    )

    updates = await stream_artifact_updates(http, text('hi'))

    tokens = [
        get_artifact_text(u.artifact) for u in updates if not u.last_chunk
    ]
    assert tokens == STREAMED_REPLY


async def test_streams_tokens_from_models_that_stream_content_blocks(
    make_client: Any,
) -> None:
    # Some models (e.g. Anthropic) stream content as a list of blocks, not a
    # string; their tokens must stream too.
    http = make_client(
        build_model_graph(WordByWordModel(blocks=True)),
        A2AServerConfig(stream_tokens=True),
    )

    updates = await stream_artifact_updates(http, text('hi'))

    tokens = [
        get_artifact_text(u.artifact) for u in updates if not u.last_chunk
    ]
    assert tokens == STREAMED_REPLY
    assert len({u.artifact.artifact_id for u in updates}) == 1


async def test_turn_without_a_reply_does_not_resend_an_earlier_one(
    make_client: Any,
) -> None:
    def answer_first_turn_only(state: MessagesState) -> dict[str, Any]:
        if state['messages'][-1].text == 'one':
            return {'messages': [AIMessage('turn one answer')]}
        return {}

    graph = (
        StateGraph(MessagesState)  # ty: ignore[invalid-argument-type]
        .add_node('n', answer_first_turn_only)
        .add_edge(START, 'n')
        .add_edge('n', END)
        .compile(name='quiet')
    )
    http = make_client(graph)
    first, _ = await send(http, text('one'))

    second, _ = await send(http, text('two'), context_id=first.context_id)

    assert second.status.state == TaskState.TASK_STATE_COMPLETED
    assert reply_text(second) == ''


async def test_interrupt_value_is_sent_as_json(make_client: Any) -> None:
    def ask(state: MessagesState) -> dict[str, Any]:
        interrupt({'question': 'Which date?', 'default': date(2026, 12, 9)})
        return {}

    graph = (
        StateGraph(MessagesState)  # ty: ignore[invalid-argument-type]
        .add_node('ask', ask)
        .add_edge(START, 'ask')
        .add_edge('ask', END)
        .compile(name='ask_date')
    )
    http = make_client(graph)

    task, _ = await send(http, text('book'))

    assert task.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
    interrupt_artifact = next(
        a for a in task.artifacts if a.name == 'Interrupt'
    )
    value = interrupt_artifact.parts[0].data.struct_value.fields['value']
    assert value.struct_value.fields['default'].string_value == '2026-12-09'


async def test_interrupt_value_that_cannot_be_json_fails_the_task(
    make_client: Any,
) -> None:
    def ask(state: MessagesState) -> dict[str, Any]:
        interrupt({'question': 'Which?', 'default': object()})
        return {}

    graph = (
        StateGraph(MessagesState)  # ty: ignore[invalid-argument-type]
        .add_node('ask', ask)
        .add_edge(START, 'ask')
        .add_edge('ask', END)
        .compile(name='ask_object')
    )
    http = make_client(graph)

    task, _ = await send(http, text('go'))

    assert task.status.state == TaskState.TASK_STATE_FAILED
    assert 'error id' in get_message_text(task.status.message)


async def test_busy_thread_is_claimed_before_any_await(
    make_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Two new tasks in one conversation. A delay between the busy check and
    # the run makes them overlap, as they could under load; the second must
    # still be rejected.
    original = LangGraphAgentExecutor._build_input

    async def slow_build_input(self: Any, *args: Any) -> Any:
        await asyncio.sleep(0.2)
        return await original(self, *args)

    monkeypatch.setattr(
        LangGraphAgentExecutor, '_build_input', slow_build_input
    )
    http = make_client(build_echo_graph())
    context_id = str(uuid.uuid4())

    results = await asyncio.gather(
        send(http, text('a'), context_id=context_id),
        send(http, text('b'), context_id=context_id),
    )

    states = sorted(task.status.state for task, _ in results)
    assert states == [
        TaskState.TASK_STATE_COMPLETED,
        TaskState.TASK_STATE_REJECTED,
    ]


async def test_checkpointer_failure_on_resume_fails_the_task_safely(
    make_client: Any,
) -> None:
    # Resuming reads the saved conversation first. If that read fails, the
    # caller gets a FAILED task with an error id, not the raw error, which
    # can contain internal details such as a database password.
    saver = FailingSaver()
    http = make_client(build_booking_graph(), checkpointer=saver)
    task, _ = await send(http, text('Paris'))
    assert task.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
    saver.unreachable = True

    resumed, _ = await send(
        http, text('Dec 3-7'), context_id=task.context_id, task_id=task.id
    )

    assert resumed.status.state == TaskState.TASK_STATE_FAILED
    message = get_message_text(resumed.status.message)
    assert 'error id' in message
    assert 'hunter2' not in message


async def test_new_task_is_rejected_while_another_waits_for_an_answer(
    make_client: Any,
) -> None:
    # Task A waits for "Which dates?". A new task B in the same conversation
    # would otherwise append to the paused thread, and answering A would
    # finish it with B's message ("Booked Rome" instead of Paris).
    http = make_client(build_booking_graph())
    task_a, _ = await send(http, text('Paris'))
    assert task_a.status.state == TaskState.TASK_STATE_INPUT_REQUIRED

    task_b, _ = await send(http, text('Rome'), context_id=task_a.context_id)

    assert task_b.status.state == TaskState.TASK_STATE_REJECTED
    assert 'waiting for an answer' in get_message_text(task_b.status.message)
    resumed_a, _ = await send(
        http,
        text('Dec 3-7'),
        context_id=task_a.context_id,
        task_id=task_a.id,
    )
    assert reply_text(resumed_a) == 'Booked Paris for Dec 3-7'


async def test_canceling_a_waiting_task_lets_a_new_task_start(
    make_client: Any,
) -> None:
    http = make_client(build_booking_graph())
    client = await create_client(
        AGENT_URL, client_config=ClientConfig(httpx_client=http)
    )
    task_a, _ = await send(http, text('Paris'))
    canceled = await client.cancel_task(CancelTaskRequest(id=task_a.id))
    assert canceled.status.state == TaskState.TASK_STATE_CANCELED

    task_b, _ = await send(http, text('Rome'), context_id=task_a.context_id)

    assert task_b.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
    resumed_b, _ = await send(
        http,
        text('May 1-2'),
        context_id=task_b.context_id,
        task_id=task_b.id,
    )
    assert reply_text(resumed_b) == 'Booked Rome for May 1-2'
