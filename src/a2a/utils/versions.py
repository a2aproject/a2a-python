"""Helpers for comparing A2A protocol versions."""

from packaging.version import InvalidVersion, Version

from a2a.utils.constants import PROTOCOL_VERSION_0_3
from a2a.utils.errors import VersionNotSupportedError


def major_minor(version: str) -> tuple[int, int]:
    """Returns the `Major.Minor` release of a protocol version.

    Raises:
        packaging.version.InvalidVersion: If `version` is not a valid version.
    """
    parsed = Version(version)
    return (parsed.major, parsed.minor)


def version_supports_message_updates(version: str) -> bool:
    """Returns whether a client on `version` is sent `TaskMessageUpdateEvent`.

    The event exists since 1.1; older clients don't know the payload kind.
    """
    return major_minor(version) >= (1, 1)


def resolve_requested_version(requested: str | None, served: str) -> str:
    """Validates `requested` against `served` and returns it as `Major.Minor`.

    A missing, empty, or whitespace-only `requested` version defaults to
    `'1.0'` on 1.x interfaces and `'0.3'` on 0.x compat interfaces. An
    interface serving `served` accepts the same major with a minor that is not
    newer; 0.x versions must match exactly.

    Raises:
        VersionNotSupportedError: If the interface can't serve `requested`.
    """
    served_major, served_minor = major_minor(served)
    stripped = requested.strip() if requested is not None else ''
    if not stripped:
        requested = PROTOCOL_VERSION_0_3 if served_major == 0 else '1.0'
    else:
        requested = stripped
    try:
        major, minor = major_minor(requested)
    except InvalidVersion:
        accepted = False
    else:
        if served_major == 0:
            accepted = (major, minor) == (0, served_minor)
        else:
            accepted = major == served_major and minor <= served_minor
    if accepted:
        return f'{major}.{minor}'

    raise VersionNotSupportedError(
        message=f"A2A version '{requested}' is not supported. "
        f"Supported up to '{served}'."
    )
