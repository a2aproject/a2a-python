"""How a graph's or chain's answer reaches the A2A client.

| Answer                                   | A2A reply             |
|------------------------------------------|-----------------------|
| AI message with text                     | text part             |
| AI message with an image                 | file part             |
| string, `{"output": ...}`, `{"messages"}`| text part             |
| Pydantic model / dict / list             | data part             |
| prompt with no model / None / Documents  | FAILED, with a hint   |
"""

from __future__ import annotations

import base64

from typing import Any

import pytest

from google.protobuf import json_format
from langchain_core.documents import Document
from langchain_core.messages import AIMessage
from langchain_core.prompts import ChatPromptTemplate
from langchain_core.runnables import RunnableLambda
from pydantic import BaseModel

from a2a.types import Part, Task, TaskState
from a2a_sdk_langchain import RunnableNotSupportedError
from a2a_sdk_langchain.server.runnable import _reply
from tests.conftest import RESPONSE_ARTIFACT_NAME, reply_text, send, text


class Booking(BaseModel):
    """Structured output, e.g. from `with_structured_output(Booking)`."""

    city: str
    nights: int


def reply_parts(task: Task) -> list[Part]:
    return [
        part
        for artifact in task.artifacts
        if artifact.name == RESPONSE_ARTIFACT_NAME
        for part in artifact.parts
    ]


def data_of(part: Part) -> Any:
    return json_format.MessageToDict(part.data)


async def test_ai_message_text_becomes_a_text_part(make_client: Any) -> None:
    http = make_client(RunnableLambda(lambda _: AIMessage('Hello')))

    task, _ = await send(http, text('hi'))

    (part,) = reply_parts(task)
    assert part.text == 'Hello'


async def test_ai_message_image_becomes_a_file_part(make_client: Any) -> None:
    png = base64.b64encode(b'\x89PNG').decode()
    image = {'type': 'image', 'base64': png, 'mime_type': 'image/png'}
    http = make_client(RunnableLambda(lambda _: AIMessage(content=[image])))

    task, _ = await send(http, text('hi'))

    (part,) = reply_parts(task)
    assert part.raw == b'\x89PNG'
    assert part.media_type == 'image/png'


@pytest.mark.parametrize(
    ('output', 'expected'),
    [
        ('plain string', 'plain string'),
        ({'output': 'agent executor style'}, 'agent executor style'),
        ({'messages': [AIMessage('a messages dict')]}, 'a messages dict'),
    ],
)
async def test_common_output_types_become_text(
    make_client: Any, output: Any, expected: str
) -> None:
    http = make_client(RunnableLambda(lambda _: output))

    task, _ = await send(http, text('hi'))

    assert reply_text(task) == expected


@pytest.mark.parametrize(
    ('output', 'expected'),
    [
        (Booking(city='Lisbon', nights=3), {'city': 'Lisbon', 'nights': 3}),
        ({'city': 'Lisbon', 'nights': 3}, {'city': 'Lisbon', 'nights': 3}),
        (['Lisbon', 'Porto'], ['Lisbon', 'Porto']),
    ],
)
async def test_structured_output_becomes_a_data_part(
    make_client: Any, output: Any, expected: Any
) -> None:
    http = make_client(RunnableLambda(lambda _: output))

    task, _ = await send(http, text('hi'))

    (part,) = reply_parts(task)
    assert data_of(part) == expected


@pytest.mark.parametrize(
    ('output', 'described'),
    [
        (None, 'None'),
        (ChatPromptTemplate.from_template('hi').invoke({}), 'ChatPromptValue'),
        ([Document(page_content='doc')], 'a list of Documents'),
    ],
)
def test_non_answers_are_rejected_with_a_hint(
    output: Any, described: str
) -> None:
    with pytest.raises(RunnableNotSupportedError, match='not an answer') as e:
        _reply(output)

    assert described in str(e.value)


async def test_prompt_without_a_model_fails_the_task(make_client: Any) -> None:
    http = make_client(ChatPromptTemplate.from_template('Summarize: {text}'))

    task, _ = await send(http, text('hi'))

    assert task.status.state == TaskState.TASK_STATE_FAILED


def test_output_that_is_not_json_is_rejected_with_a_hint() -> None:
    with pytest.raises(RunnableNotSupportedError, match='JSON-compatible'):
        _reply(object())
