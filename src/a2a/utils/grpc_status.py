import logging
import string

from typing import Any, NamedTuple
from urllib.parse import quote


try:
    import grpc  # type: ignore[reportMissingModuleSource]
except ImportError:
    grpc = None  # type: ignore

from google.rpc import status_pb2  # type: ignore[reportMissingModuleSource]


logger = logging.getLogger(__name__)

GRPC_STATUS_DETAILS_BIN_KEY = 'grpc-status-details-bin'

# A client drops the whole error, its code included, if the trailers exceed its
# limit: 8 KiB by default in grpc-java and, as a soft limit, in gRPC C-core.
# 1 KiB is left for the other trailers.
MAX_TRAILERS_SIZE = 7 * 1024

_NOT_PERCENT_ENCODED = string.punctuation.replace('%', ' ')


class GrpcStatus(NamedTuple):
    """Represents the gRPC status code, details, and trailing metadata."""

    code: Any
    details: str
    trailing_metadata: tuple


def _message_size(message: str) -> int:
    """Size of a status message in the trailers, where it is percent-encoded."""
    return len(quote(message, safe=_NOT_PERCENT_ENCODED))


def truncate_message(message: str, max_size: int = MAX_TRAILERS_SIZE) -> str:
    """Shortens a status message that takes more than max_size bytes."""
    kept = message[:max_size]
    while (size := _message_size(kept)) > max_size:
        kept = kept[: len(kept) * max_size // size]
    return message if kept == message else f'{kept}...'


def status_to_grpc(status: status_pb2.Status) -> GrpcStatus:
    """Converts a google.rpc.status.Status message into its gRPC components.

    An error that does not fit into the trailers gets a shorter message. If that
    is not enough, only its first detail is kept.
    """
    if grpc is None:
        raise ImportError(
            'gRPC is not installed. Install with: pip install a2a-sdk[grpc]'
        )
    for x in grpc.StatusCode:
        if x.value[0] == status.code:
            grpc_code = x
            break
    else:
        raise ValueError(f'Invalid status code {status.code}')

    # The message is sent twice: as text and, in base64, inside the details.
    message = truncate_message(status.message, MAX_TRAILERS_SIZE * 3 // 7)
    sent = status_pb2.Status(
        code=status.code, message=message, details=status.details
    )
    if _message_size(message) + sent.ByteSize() * 4 // 3 > MAX_TRAILERS_SIZE:
        del sent.details[1:]

    metadata = ((GRPC_STATUS_DETAILS_BIN_KEY, sent.SerializeToString()),)

    return GrpcStatus(grpc_code, message, metadata)


def status_from_call(call: Any) -> status_pb2.Status | None:
    """Extracts a google.rpc.status.Status message from a grpc.Call instance."""
    if grpc is None:
        raise ImportError(
            'gRPC is not installed. Install with: pip install a2a-sdk[grpc]'
        )
    if not hasattr(call, 'trailing_metadata'):
        return None
    trailing_metadata = call.trailing_metadata()
    if not trailing_metadata:
        return None
    for k, v in trailing_metadata:
        if k == GRPC_STATUS_DETAILS_BIN_KEY:
            status = status_pb2.Status()
            status.ParseFromString(v)

            if call.code().value[0] != status.code:
                raise ValueError(
                    f'Mismatched status code: proto={status.code}, call={call.code()}'
                )
            if call.details() != status.message:
                raise ValueError(
                    f'Mismatched status message: proto={status.message!r}, call={call.details()!r}'
                )
            return status
    return None
