"""Stateless task timeline and generation helpers."""

from __future__ import annotations

from typing import TYPE_CHECKING

from google.protobuf.timestamp_pb2 import Timestamp

from a2a.types.a2a_pb2 import (
    Artifact,
    Message,
    Task,
    TaskArtifactUpdateEvent,
    TaskStatus,
    TimelineEntry,
)


if TYPE_CHECKING:
    from collections.abc import Sequence

    from a2a.server.cluster.task_store import VersionedTaskStore
    from a2a.server.events.event_queue import TaskEvent
    from a2a.server.tasks.task_store import TaskStore


_TASK_TIMELINE_FIELDS = frozenset(('timeline', 'created_at', 'updated_at'))
_ARTIFACT_TIMELINE_FIELDS = frozenset(
    ('start_generation', 'end_generation', 'updated_at', 'role')
)


def next_generation(task: Task) -> int:
    """Returns the `generation` the next save gives `task`."""
    return task.generation + 1


def mutation_time(
    prev: Task | None, proposed: Timestamp | None = None
) -> Timestamp:
    """Returns the time to record for a write that follows `prev`."""
    ts = Timestamp()
    if proposed is not None and proposed.ByteSize():
        ts.CopyFrom(proposed)
    else:
        ts.GetCurrentTime()
    if prev is not None and prev.HasField('updated_at'):
        last = prev.updated_at
        if (ts.seconds, ts.nanos) < (last.seconds, last.nanos):
            ts.CopyFrom(last)
    return ts


def timeline_entry(
    generation: int,
    timestamp: Timestamp,
    *,
    message: Message | None = None,
    status: TaskStatus | None = None,
) -> TimelineEntry:
    """Builds a timeline entry for a client `message` or an agent `status`."""
    entry = TimelineEntry(
        generation=generation,
        message=message,
        status=status,
        timestamp=timestamp,
    )
    if status is not None:
        entry.status.timestamp.CopyFrom(timestamp)
    return entry


def clear_untracked(
    item: Task | TaskEvent | Artifact,
    *,
    tracks_generations: bool,
    tracks_timeline: bool,
) -> None:
    """Clears from a task, event or artifact what the store does not track.

    Without generation tracking, `generation` is 0. Without timeline tracking,
    a task has no `timeline`, `created_at` or `updated_at`, and artifacts have
    no generation bounds, no `updated_at` and no `role`. Event timestamps are
    kept.
    """
    if isinstance(item, Message):
        return
    if not tracks_generations and not isinstance(item, Artifact):
        item.generation = 0
    if tracks_generations and tracks_timeline:
        return
    if isinstance(item, Task):
        for field in _TASK_TIMELINE_FIELDS:
            item.ClearField(field)
        artifacts: Sequence[Artifact] = item.artifacts
    elif isinstance(item, TaskArtifactUpdateEvent):
        artifacts = (item.artifact,)
    elif isinstance(item, Artifact):
        artifacts = (item,)
    else:
        return
    for artifact in artifacts:
        for field in _ARTIFACT_TIMELINE_FIELDS:
            artifact.ClearField(field)


def _has_untracked(
    item: Task | TaskEvent,
    *,
    tracks_generations: bool,
    tracks_timeline: bool,
) -> bool:
    """Whether `clear_untracked` would change `item`."""
    if isinstance(item, Message):
        return False
    if not tracks_generations and item.generation:
        return True
    if tracks_generations and tracks_timeline:
        return False
    if isinstance(item, Task):
        if any(f.name in _TASK_TIMELINE_FIELDS for f, _ in item.ListFields()):
            return True
        artifacts: Sequence[Artifact] = item.artifacts
    elif isinstance(item, TaskArtifactUpdateEvent):
        artifacts = (item.artifact,)
    else:
        return False
    return any(
        f.name in _ARTIFACT_TIMELINE_FIELDS
        for a in artifacts
        for f, _ in a.ListFields()
    )


def cleaned_for(
    item: TaskEvent, store: TaskStore | VersionedTaskStore
) -> TaskEvent:
    """Returns `item` without what `store` does not track.

    `item` itself is returned when there is nothing to clear; otherwise a
    cleaned copy, so an event that other subscribers may hold is never
    changed.
    """
    flags = {
        'tracks_generations': store.tracks_generations,
        'tracks_timeline': store.tracks_timeline,
    }
    if not _has_untracked(item, **flags):
        return item
    copy = type(item)()
    copy.CopyFrom(item)
    clear_untracked(copy, **flags)
    return copy


def record_status_change(
    task: Task,
    status: TaskStatus,
    *,
    tracks_generations: bool,
    tracks_timeline: bool,
) -> tuple[int, Timestamp]:
    """Applies a server-written `status` to `task` outside `TaskManager`.

    Used by the writes that go through `VersionedTaskStore.update` (cancel,
    failure recovery). Sets `status.timestamp` to the write time, sets the
    task's status and its next `generation` (0 when untracked), and, when
    the store tracks timelines, sets `updated_at` and appends the timeline
    entry. Returns the generation and the write time, which the caller puts
    on the status event.
    """
    ts = mutation_time(task)
    status.timestamp.CopyFrom(ts)
    task.status.CopyFrom(status)
    if tracks_generations:
        task.generation = next_generation(task)
    else:
        task.generation = 0
    if tracks_generations and tracks_timeline:
        task.updated_at.CopyFrom(ts)
        task.timeline.append(timeline_entry(task.generation, ts, status=status))
    return task.generation, ts
