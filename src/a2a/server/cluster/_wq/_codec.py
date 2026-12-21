"""Outcome and error serialization for `DatabaseWorkQueue` work items."""

from __future__ import annotations

import logging

from typing import TYPE_CHECKING, Any

from google.protobuf.json_format import MessageToDict, ParseDict
from sqlalchemy import and_, update

from a2a.server.cluster._wq._common import WorkItemKind, WorkItemState
from a2a.server.cluster.version import TaskVersion
from a2a.server.cluster.work_queue import Outcome
from a2a.types.a2a_pb2 import Message, StreamError, Task
from a2a.utils.errors import (
    A2A_ERROR_REASONS,
    A2A_REASON_TO_ERROR,
    A2AError,
    InternalError,
)


if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


logger = logging.getLogger(__name__)


def _version(value: int | str | None) -> TaskVersion | None:
    return None if value is None else TaskVersion(value)


def _error_reason(error: A2AError) -> str:
    for cls in type(error).__mro__:
        if issubclass(cls, A2AError):
            reason = A2A_ERROR_REASONS.get(cls)
            if reason is not None:
                return reason
    return 'INTERNAL_ERROR'


def encode_error(error: Exception) -> dict[str, Any]:
    """Serializes an exception for storage in `WorkItemModel.result`."""
    if isinstance(error, A2AError):
        return {
            'error': {
                'reason': _error_reason(error),
                'message': error.message,
                'data': error.data,
            }
        }
    logger.error('Forwarded work item failed', exc_info=error)
    return {'error': {'reason': 'INTERNAL_ERROR', 'message': 'Internal error'}}


def encode_outcome(outcome: Outcome) -> dict[str, Any]:
    """Serializes an `Outcome` for storage in `WorkItemModel.result`."""
    data: dict[str, Any] = {}
    if isinstance(outcome.result, Task):
        data['task'] = MessageToDict(outcome.result)
    elif isinstance(outcome.result, Message):
        data['message'] = MessageToDict(outcome.result)
    if outcome.start_version is not None:
        data['start_version'] = outcome.start_version.to_json()
    if outcome.end_version is not None:
        data['end_version'] = outcome.end_version.to_json()
    if outcome.stream_error is not None:
        data['stream_error'] = MessageToDict(outcome.stream_error)
    if outcome.opening is not None:
        data['opening'] = MessageToDict(outcome.opening)
    return data


def decode_outcome(data: dict[str, Any]) -> Outcome:
    """Deserializes an `Outcome` or re-raises the encoded error."""
    if 'error' in data:
        error = data['error']
        error_type = A2A_REASON_TO_ERROR.get(error['reason'])
        if error_type is None:
            raise InternalError(message=error['message'])
        raise error_type(message=error['message'], data=error.get('data'))
    result: Task | Message | None = None
    if 'task' in data:
        result = ParseDict(data['task'], Task(), ignore_unknown_fields=True)
    elif 'message' in data:
        result = ParseDict(
            data['message'], Message(), ignore_unknown_fields=True
        )
    stream_error = None
    if 'stream_error' in data:
        stream_error = ParseDict(
            data['stream_error'], StreamError(), ignore_unknown_fields=True
        )
    opening = None
    if 'opening' in data:
        opening = ParseDict(data['opening'], Task(), ignore_unknown_fields=True)
    return Outcome(
        result=result,
        start_version=_version(data.get('start_version')),
        end_version=_version(data.get('end_version')),
        stream_error=stream_error,
        opening=opening,
    )


async def abandon_accepted_items(
    session: AsyncSession,
    item_model: Any,
    task_filter: Any,
    reason: str,
) -> None:
    """Settles saved live items, then fails remaining accepted items.

    Per A2A 1.1 §3.1.12, a `StreamError` must not follow a live message that
    already mutated task history (`turn_start IS NOT NULL`).
    """
    await session.execute(
        update(item_model)
        .where(
            and_(
                item_model.state == WorkItemState.ACCEPTED.value,
                task_filter,
                item_model.kind == WorkItemKind.LIVE.value,
                item_model.turn_start.is_not(None),
            )
        )
        .values(state=WorkItemState.DONE.value, result={})
    )
    await session.execute(
        update(item_model)
        .where(
            and_(
                item_model.state == WorkItemState.ACCEPTED.value,
                task_filter,
            )
        )
        .values(
            state=WorkItemState.DONE.value,
            result=encode_error(InternalError(message=reason)),
        )
    )
