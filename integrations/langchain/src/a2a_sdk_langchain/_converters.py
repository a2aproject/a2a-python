"""Conversions between A2A protocol objects and LangChain messages."""

from __future__ import annotations

import base64

from typing import TYPE_CHECKING, Any, cast

from google.protobuf import json_format
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage
from pydantic_core import PydanticSerializationError, to_jsonable_python

from a2a.helpers import get_data_parts, get_text_parts, new_data_part
from a2a.types import Artifact, Message, Part


if TYPE_CHECKING:
    from collections.abc import Sequence

    from langgraph.types import Interrupt


INTERRUPT_ARTIFACT_NAME = 'Interrupt'
"""Artifact name LangGraph Server uses for pending interrupts. Kept identical
so a client written against LangGraph Server works unchanged."""

RESUME_KEY = 'resume'
"""Data part key carrying a resume value, as in LangGraph Server."""

DATA_BLOCK_KEY = 'a2a_data'
"""Key of the value in a `non_standard` content block that becomes an A2A data
part. LangChain's standard blocks have no JSON-data type, so structured
output travels in the reply message as `{"type": "non_standard",
"value": {"a2a_data": ...}}`."""

ContentBlock = dict[str, Any]
ContentBlocks = list[str | dict[str, Any]]

_MEDIA_BLOCK_TYPES = frozenset({'image', 'audio', 'video'})


def structured_reply(value: Any) -> AIMessage:
    """An AI message carrying structured output as an A2A data part.

    Pydantic models, dataclasses and similar are turned into plain JSON first.
    Raises `TypeError` if the value cannot be represented as JSON.
    """
    try:
        data = to_jsonable_python(value)
    except PydanticSerializationError as e:
        raise TypeError(
            f'{type(value).__name__} cannot be sent as JSON: {e}'
        ) from e
    return AIMessage(
        content=[{'type': 'non_standard', 'value': {DATA_BLOCK_KEY: data}}]
    )


def part_to_content_block(part: Part) -> ContentBlock | None:
    """Converts one A2A part to a LangChain standard content block.

    Data parts arrive as JSON text. Returns None for parts with no content,
    which callers skip.
    """
    if part.HasField('text'):
        return {'type': 'text', 'text': part.text}
    if part.HasField('data'):
        return {
            'type': 'text',
            'text': json_format.MessageToJson(part.data, indent=None),
        }
    mime_type = part.media_type or 'application/octet-stream'
    kind = _block_type_for_mime(mime_type)
    block: ContentBlock
    if part.HasField('url'):
        block = {'type': kind, 'url': part.url}
    elif part.HasField('raw'):
        block = {
            'type': kind,
            'base64': base64.b64encode(part.raw).decode('ascii'),
        }
    else:
        return None
    block['mime_type'] = mime_type
    if part.filename:
        block['extras'] = {'filename': part.filename}
    return block


def content_block_to_part(block: ContentBlock | str) -> Part | None:
    """Converts one LangChain content block (or plain string) to an A2A part.

    Reasoning and tool-call blocks are internal to the agent and are dropped.
    """
    if isinstance(block, str):
        return Part(text=block) if block else None
    block_type = block.get('type')
    if block_type == 'text':
        text = block.get('text', '')
        return Part(text=text) if text else None
    if block_type == 'non_standard':
        return _data_part(block.get('value'))
    if block_type in _MEDIA_BLOCK_TYPES or block_type == 'file':
        mime_type = block.get('mime_type', '')
        filename = (block.get('extras') or {}).get('filename', '')
        if url := block.get('url'):
            return Part(url=url, media_type=mime_type, filename=filename)
        if data := block.get('base64'):
            return Part(
                raw=base64.b64decode(data),
                media_type=mime_type,
                filename=filename,
            )
    return None


def blocks_to_content(
    blocks: Sequence[str | ContentBlock],
) -> str | ContentBlocks:
    """Collapses a single text block to `str`, otherwise returns a list."""
    if (
        len(blocks) == 1
        and isinstance(first := blocks[0], dict)
        and first.get('type') == 'text'
    ):
        return cast('str', first['text'])
    return list(blocks)


def to_human_message(message: Message) -> HumanMessage:
    """Converts an incoming A2A user message to a LangChain `HumanMessage`."""
    blocks = [
        b for p in message.parts if (b := part_to_content_block(p)) is not None
    ]
    return HumanMessage(
        content=blocks_to_content(blocks), id=message.message_id or None
    )


def to_parts(message: BaseMessage) -> list[Part]:
    """Converts a LangChain message's content to A2A parts."""
    content = message.content
    blocks: Sequence[Any] = [content] if isinstance(content, str) else content
    return [p for b in blocks if (p := content_block_to_part(b)) is not None]


def interrupts_to_artifact(interrupts: Sequence[Interrupt]) -> Artifact:
    """Builds the `Interrupt` artifact, one data part per pending interrupt.

    The shape matches LangGraph Server: `{id, value}`. Values such as dates
    or Pydantic models are turned into plain JSON first.
    """
    parts = [
        new_data_part({'id': item.id, 'value': to_jsonable_python(item.value)})
        for item in interrupts
    ]
    return Artifact(
        artifact_id=f'interrupt-{interrupts[0].id}',
        name=INTERRUPT_ARTIFACT_NAME,
        description='Agent requires input to continue',
        parts=parts,
    )


def resume_value(message: Message) -> Any:
    """Extracts the value to resume an interrupted graph with.

    A data part `{"resume": value}` wins; otherwise all text parts are joined
    and used as the value. Returns None when the message carries neither.
    """
    for data in get_data_parts(message.parts):
        if isinstance(data, dict) and RESUME_KEY in data:
            return data[RESUME_KEY]
    texts = get_text_parts(message.parts)
    return '\n'.join(texts) if texts else None


def last_ai_message(messages: Sequence[BaseMessage]) -> AIMessage | None:
    """Returns the last `AIMessage` with user-visible content, if any."""
    for message in reversed(messages):
        if isinstance(message, AIMessage) and message.content:
            return message
    return None


def _data_part(value: Any) -> Part | None:
    """The A2A data part for a block made by `structured_reply`."""
    if not isinstance(value, dict) or DATA_BLOCK_KEY not in value:
        return None
    return new_data_part(value[DATA_BLOCK_KEY])


def _block_type_for_mime(mime_type: str) -> str:
    major = mime_type.split('/', 1)[0]
    return major if major in _MEDIA_BLOCK_TYPES else 'file'
