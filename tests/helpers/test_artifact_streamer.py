"""Tests for ArtifactStreamer."""

import pytest

from a2a.helpers import (
    ArtifactStreamer,
    get_artifact_text,
    new_data_part,
    new_text_part,
)
from a2a.server.tasks.task_manager import append_artifact_to_task
from a2a.types.a2a_pb2 import Task


def test_artifact_streamer_text_lifecycle() -> None:
    streamer = ArtifactStreamer(
        task_id='task-1',
        context_id='ctx-1',
        name='response',
        description='Streamed answer',
        media_type='text/plain',
    )

    assert streamer.artifact_id != ''
    assert streamer.task_id == 'task-1'
    assert streamer.context_id == 'ctx-1'
    assert streamer.name == 'response'
    assert streamer.is_finalized is False

    e1 = streamer.append('Hello, ')
    assert e1.task_id == 'task-1'
    assert e1.context_id == 'ctx-1'
    assert e1.artifact.artifact_id == streamer.artifact_id
    assert e1.artifact.name == 'response'
    assert e1.artifact.description == 'Streamed answer'
    assert e1.artifact.parts[0].text == 'Hello, '
    assert e1.artifact.parts[0].media_type == 'text/plain'
    assert e1.append is False
    assert e1.last_chunk is False
    assert streamer.is_finalized is False

    e2 = streamer.append('world')
    assert e2.artifact.artifact_id == streamer.artifact_id
    assert e2.artifact.parts[0].text == 'world'
    assert e2.append is True
    assert e2.last_chunk is False
    assert streamer.is_finalized is False

    e3 = streamer.append('!', last_chunk=True)
    assert e3.artifact.artifact_id == streamer.artifact_id
    assert e3.artifact.parts[0].text == '!'
    assert e3.append is True
    assert e3.last_chunk is True
    assert streamer.is_finalized is True


def test_artifact_streamer_single_chunk() -> None:
    streamer = ArtifactStreamer(
        task_id='task-1',
        context_id='ctx-1',
        name='summary',
        artifact_id='custom-art-id',
    )

    event = streamer.append('Complete response', last_chunk=True)
    assert event.artifact.artifact_id == 'custom-art-id'
    assert event.append is False
    assert event.last_chunk is True
    assert streamer.is_finalized is True


def test_artifact_streamer_merges_into_single_task_artifact() -> None:
    task = Task(id='task-1', context_id='ctx-1')
    streamer = ArtifactStreamer(
        task_id='task-1',
        context_id='ctx-1',
        name='response',
        metadata={'source': 'llm'},
        extensions=['https://example.com/ext/v1'],
    )

    chunks = [('Hello, ', False), ('A2A ', False), ('world!', True)]
    for text, is_last in chunks:
        event = streamer.append(text, last_chunk=is_last)
        append_artifact_to_task(task, event)

    assert len(task.artifacts) == 1
    artifact = task.artifacts[0]
    assert artifact.artifact_id == streamer.artifact_id
    assert artifact.name == 'response'
    assert get_artifact_text(artifact, delimiter='') == 'Hello, A2A world!'
    assert dict(artifact.metadata) == {'source': 'llm'}
    assert list(artifact.extensions) == ['https://example.com/ext/v1']


def test_artifact_streamer_append_parts_and_chunk_metadata() -> None:
    task = Task(id='task-2', context_id='ctx-2')
    streamer = ArtifactStreamer(
        task_id='task-2',
        context_id='ctx-2',
        name='mixed',
        metadata={'stage': 'init'},
    )

    e1 = streamer.append_parts([new_text_part('intro')])
    e2 = streamer.append_parts(
        [new_data_part({'count': 2})],
        last_chunk=True,
        metadata={'stage': 'done'},
    )
    append_artifact_to_task(task, e1)
    append_artifact_to_task(task, e2)

    assert len(task.artifacts) == 1
    assert len(task.artifacts[0].parts) == 2
    assert task.artifacts[0].parts[0].text == 'intro'
    assert task.artifacts[0].parts[1].HasField('data')
    assert dict(task.artifacts[0].metadata) == {'stage': 'done'}


def test_artifact_streamer_media_type_override() -> None:
    streamer = ArtifactStreamer(
        task_id='task-1',
        context_id='ctx-1',
        media_type='text/plain',
    )

    e1 = streamer.append('plain')
    e2 = streamer.append(
        '**bold**', media_type='text/markdown', last_chunk=True
    )

    assert e1.artifact.parts[0].media_type == 'text/plain'
    assert e2.artifact.parts[0].media_type == 'text/markdown'


def test_artifact_streamer_rejects_append_after_finalized() -> None:
    streamer = ArtifactStreamer(task_id='task-1', context_id='ctx-1')
    streamer.append('done', last_chunk=True)

    with pytest.raises(ValueError, match='finalized'):
        streamer.append('extra')

    with pytest.raises(ValueError, match='finalized'):
        streamer.append_parts([new_text_part('extra')])


def test_artifact_streamer_rejects_empty_parts() -> None:
    streamer = ArtifactStreamer(task_id='task-1', context_id='ctx-1')

    with pytest.raises(ValueError, match='at least one Part'):
        streamer.append_parts([])
