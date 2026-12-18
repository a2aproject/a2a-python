"""Named constants for `StreamError.code` values."""

from typing import Final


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
