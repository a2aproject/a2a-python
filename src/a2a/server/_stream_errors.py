"""`StreamError.code` values, and the errors they stand for."""

from typing import Final

from google.protobuf.json_format import MessageToDict

from a2a.types.a2a_pb2 import StreamError
from a2a.utils.errors import (
    A2AError,
    InternalError,
    InvalidParamsError,
    TaskGenerationMismatchError,
    UnavailableError,
    UnsupportedOperationError,
)


class StreamErrorCode:
    """Canonical gRPC status code names carried in `StreamError.code`."""

    ABORTED: Final[str] = 'ABORTED'
    CANCELLED: Final[str] = 'CANCELLED'
    FAILED_PRECONDITION: Final[str] = 'FAILED_PRECONDITION'
    INTERNAL: Final[str] = 'INTERNAL'
    INVALID_ARGUMENT: Final[str] = 'INVALID_ARGUMENT'
    NOT_FOUND: Final[str] = 'NOT_FOUND'
    RESOURCE_EXHAUSTED: Final[str] = 'RESOURCE_EXHAUSTED'
    UNAVAILABLE: Final[str] = 'UNAVAILABLE'


# Codes of a decline the client may retry: the agent is not taking input for
# the task at that moment.
_RETRYABLE_CODES = frozenset(
    {StreamErrorCode.UNAVAILABLE, StreamErrorCode.RESOURCE_EXHAUSTED}
)


def error_for_stream_error(error: StreamError) -> A2AError:
    """The error a call without a live stream reports for declined input.

    A live stream reports a declined request as a `StreamError`. A call that
    answers with one result, or that has not opened its stream yet, fails
    with the matching `A2AError` instead.
    """
    if error.code == StreamErrorCode.INVALID_ARGUMENT:
        return InvalidParamsError(message=error.message)
    if error.code == StreamErrorCode.ABORTED:
        data = (
            MessageToDict(error.metadata) if error.HasField('metadata') else {}
        )
        # `reason` is in the metadata only for the `StreamError`; the
        # returned error names its own reason.
        data.pop('reason', None)
        return TaskGenerationMismatchError(
            message=error.message or None, data=data or None
        )
    if error.code == StreamErrorCode.FAILED_PRECONDITION:
        return UnsupportedOperationError(message=error.message)
    if error.code in _RETRYABLE_CODES:
        return UnavailableError(message=error.message)
    return InternalError()
