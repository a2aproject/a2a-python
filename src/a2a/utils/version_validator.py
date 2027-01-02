"""General utility functions for the A2A Python SDK."""

import functools
import inspect
import logging
import re

from collections.abc import AsyncIterator, Callable
from typing import Any, NoReturn, TypeVar, cast

from packaging.version import InvalidVersion, Version

from a2a.server.context import ServerCallContext
from a2a.utils import constants
from a2a.utils.errors import VersionNotSupportedError


F = TypeVar('F', bound=Callable[..., Any])


logger = logging.getLogger(__name__)

# Matches plain ASCII major.minor[.patch] strings whose major component can be
# compared directly without invoking packaging.version.Version's PEP 440 regex.
_SIMPLE_VERSION_RE = re.compile(r'[0-9]+\.[0-9]+(?:\.[0-9]+)?')
_MAX_FAST_MAJOR_DIGITS = 100


def _find_context_in_args(
    args: tuple[Any, ...], context_cls: type[ServerCallContext]
) -> ServerCallContext | None:
    """Scans positional arguments when the trailing argument is not a context."""
    for arg in args:
        if isinstance(arg, context_cls):
            return arg
    return None


def _is_compatible_pep440(actual: str, expected_major: int) -> bool:
    """Falls back to PEP 440 Version parsing for non-simple version strings."""
    try:
        return Version(actual).major == expected_major
    except (InvalidVersion, ValueError):
        return False


def _is_compatible_version(
    actual: str,
    expected_major: int | None,
) -> bool:
    """Checks whether `actual` is a valid PEP 440 version with `expected_major`."""
    if expected_major is None:
        return False
    if _SIMPLE_VERSION_RE.fullmatch(actual) is not None:
        dot = actual.find('.')
        if dot <= _MAX_FAST_MAJOR_DIGITS:
            return int(actual[:dot]) == expected_major
    return _is_compatible_pep440(actual, expected_major)


def _raise_version_mismatch(
    actual_version: str, expected_version: str
) -> NoReturn:
    """Logs a version mismatch warning and raises VersionNotSupportedError."""
    logger.warning(
        "Version mismatch: actual='%s', expected='%s'",
        actual_version,
        expected_version,
    )
    raise VersionNotSupportedError(
        message=f"A2A version '{actual_version}' is not supported by this handler. "
        f"Expected version '{expected_version}'."
    )


def _wrap_async_gen(  # noqa: PLR0913
    func: Callable[..., AsyncIterator[Any]],
    expected_version: str,
    expected_major: int | None,
    version_header: str,
    version_header_lower: str,
    default_version: str,
) -> Callable[..., AsyncIterator[Any]]:
    """Builds the synchronous wrapper for async generator handlers."""
    context_cls = ServerCallContext

    @functools.wraps(func)
    def async_gen_wrapper(*args: Any, **kwargs: Any) -> AsyncIterator[Any]:
        context = kwargs.get('context') if kwargs else None
        if context is None and args:
            context = (
                args[-1]
                if isinstance(args[-1], context_cls)
                else _find_context_in_args(args, context_cls)
            )
        if context is None:
            return func(*args, **kwargs)

        headers = context.state.get('headers')
        if headers:
            raw_version = headers.get(version_header)
            if not raw_version:
                raw_version = headers.get(version_header_lower)
            actual_version = (
                default_version
                if not raw_version
                else (
                    raw_version
                    if type(raw_version) is str
                    else str(raw_version)
                )
            )
        else:
            actual_version = default_version

        if actual_version != expected_version and not _is_compatible_version(
            actual_version, expected_major
        ):
            _raise_version_mismatch(actual_version, expected_version)
        return func(*args, **kwargs)

    return async_gen_wrapper


def validate_version(expected_version: str) -> Callable[[F], F]:
    """Decorator that validates the A2A-Version header in the request context.

    The header name is defined by `constants.VERSION_HEADER` ('A2A-Version').
    If the header is missing or empty, it is interpreted as `constants.PROTOCOL_VERSION_0_3` ('0.3').
    If the version in the header does not match the `expected_version` (major and minor parts),
    a `VersionNotSupportedError` is raised. Patch version is ignored.

    This decorator supports both async methods and async generator methods. It
    expects a `ServerCallContext` to be present either in the arguments or
    keyword arguments of the decorated method.

    Args:
        expected_version: The A2A protocol version string expected by the method.

    Returns:
        The decorated function.

    Raises:
        VersionNotSupportedError: If the version in the request does not match `expected_version`.
    """
    try:
        expected_major: int | None = Version(expected_version).major
    except InvalidVersion:
        # If the expected version is not a valid semver, we can't do major/minor comparison.
        # This shouldn't happen with our constants.
        expected_major = None

    version_header = constants.VERSION_HEADER
    version_header_lower = version_header.lower()
    default_version = constants.PROTOCOL_VERSION_0_3
    context_cls = ServerCallContext

    def decorator(func: F) -> F:
        if inspect.isasyncgenfunction(inspect.unwrap(func)):
            return cast(
                'F',
                _wrap_async_gen(
                    func,
                    expected_version,
                    expected_major,
                    version_header,
                    version_header_lower,
                    default_version,
                ),
            )

        @functools.wraps(func)
        async def async_wrapper(*args: Any, **kwargs: Any) -> Any:
            context = kwargs.get('context') if kwargs else None
            if context is None and args:
                context = (
                    args[-1]
                    if isinstance(args[-1], context_cls)
                    else _find_context_in_args(args, context_cls)
                )
            if context is not None:
                headers = context.state.get('headers')
                if headers:
                    raw_version = headers.get(version_header)
                    if not raw_version:
                        raw_version = headers.get(version_header_lower)
                    if not raw_version:
                        actual_version = default_version
                    elif type(raw_version) is str:
                        actual_version = raw_version
                    else:
                        actual_version = str(raw_version)
                else:
                    actual_version = default_version

                if (
                    actual_version != expected_version
                    and not _is_compatible_version(
                        actual_version, expected_major
                    )
                ):
                    _raise_version_mismatch(actual_version, expected_version)
            return await func(*args, **kwargs)

        return cast('F', async_wrapper)

    return decorator
