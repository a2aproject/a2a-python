"""Stateful helper for streaming A2A artifact updates."""

import uuid

from typing import Any

from a2a.helpers.proto_helpers import new_text_part
from a2a.types.a2a_pb2 import Artifact, Part, TaskArtifactUpdateEvent


class ArtifactStreamer:
    """Builds `TaskArtifactUpdateEvent` chunks with a stable `artifact_id`.

    The A2A specification requires `append=False` on the initial chunk that
    creates an artifact and `append=True` on subsequent chunks that extend it,
    with every artifact containing at least one `Part`. `ArtifactStreamer`
    manages this lifecycle automatically:

    Example:
        ```python
        streamer = ArtifactStreamer(
            task_id=context.task_id,
            context_id=context.context_id,
            name='response',
        )
        await event_queue.enqueue_event(streamer.append('Hello, '))
        await event_queue.enqueue_event(
            streamer.append('world!', last_chunk=True)
        )
        ```
    """

    def __init__(  # noqa: PLR0913
        self,
        task_id: str,
        context_id: str,
        name: str = '',
        *,
        description: str | None = None,
        artifact_id: str | None = None,
        media_type: str | None = None,
        metadata: dict[str, Any] | None = None,
        extensions: list[str] | None = None,
    ) -> None:
        self._task_id = task_id
        self._context_id = context_id
        self._name = name
        self._description = description
        self._artifact_id = artifact_id or str(uuid.uuid4())
        self._media_type = media_type
        self._metadata = dict(metadata) if metadata is not None else None
        self._extensions = list(extensions) if extensions is not None else None
        self._started = False
        self._finalized = False

    @property
    def artifact_id(self) -> str:
        """Returns the stable artifact ID shared by all emitted chunks."""
        return self._artifact_id

    @property
    def task_id(self) -> str:
        """Returns the task ID associated with this stream."""
        return self._task_id

    @property
    def context_id(self) -> str:
        """Returns the context ID associated with this stream."""
        return self._context_id

    @property
    def name(self) -> str:
        """Returns the artifact name."""
        return self._name

    @property
    def is_finalized(self) -> bool:
        """Returns True once a chunk with `last_chunk=True` has been emitted."""
        return self._finalized

    def append(
        self,
        text: str,
        *,
        last_chunk: bool = False,
        media_type: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> TaskArtifactUpdateEvent:
        """Creates a `TaskArtifactUpdateEvent` containing a text chunk.

        The first call emits `append=False` to create the artifact; subsequent
        calls emit `append=True` with the same `artifact_id`.

        Args:
            text: Text content for this chunk.
            last_chunk: Whether this is the final chunk of the artifact.
            media_type: Optional MIME type override for this chunk's text part.
                Defaults to the `media_type` configured on the streamer.
            metadata: Optional metadata dictionary for this chunk's artifact.

        Returns:
            A `TaskArtifactUpdateEvent` ready to enqueue.

        Raises:
            ValueError: If called after a chunk with `last_chunk=True`.
        """
        part = new_text_part(
            text,
            media_type=media_type
            if media_type is not None
            else self._media_type,
        )
        return self.append_parts(
            [part],
            last_chunk=last_chunk,
            metadata=metadata,
        )

    def append_parts(
        self,
        parts: list[Part],
        *,
        last_chunk: bool = False,
        metadata: dict[str, Any] | None = None,
    ) -> TaskArtifactUpdateEvent:
        """Creates a `TaskArtifactUpdateEvent` containing one or more parts.

        The first call emits `append=False` to create the artifact; subsequent
        calls emit `append=True` with the same `artifact_id`.

        Args:
            parts: Non-empty list of `Part` objects for this chunk.
            last_chunk: Whether this is the final chunk of the artifact.
            metadata: Optional metadata dictionary for this chunk's artifact.

        Returns:
            A `TaskArtifactUpdateEvent` ready to enqueue.

        Raises:
            ValueError: If `parts` is empty or if called after a chunk with
                `last_chunk=True`.
        """
        if self._finalized:
            raise ValueError('Cannot append to a finalized ArtifactStreamer.')
        if not parts:
            raise ValueError('parts must contain at least one Part.')

        is_append = self._started
        chunk_metadata = (
            metadata
            if metadata is not None
            else (self._metadata if not is_append else None)
        )
        chunk_extensions = self._extensions if not is_append else None

        artifact = Artifact(
            artifact_id=self._artifact_id,
            name=self._name,
            description=self._description,
            parts=parts,
            metadata=chunk_metadata,
            extensions=chunk_extensions,
        )
        self._started = True
        if last_chunk:
            self._finalized = True

        return TaskArtifactUpdateEvent(
            task_id=self._task_id,
            context_id=self._context_id,
            artifact=artifact,
            append=is_append,
            last_chunk=last_chunk,
        )
