"""Decorator validating the A2A-Version header of a request."""

import functools
import inspect

from collections.abc import AsyncIterator, Callable
from typing import Any, TypeVar, cast

from a2a.server.context import ServerCallContext
from a2a.utils import constants
from a2a.utils.versions import resolve_requested_version


F = TypeVar('F', bound=Callable[..., Any])


def validate_version(expected_version: str) -> Callable[[F], F]:
    """Decorator that validates the A2A-Version header in the request context.

    The header name is defined by `constants.VERSION_HEADER` ('A2A-Version').
    If the header is missing or empty, it is interpreted as `constants.PROTOCOL_VERSION_0_3` ('0.3').

    The request is accepted when its major version= `expected_version` major
    and its minor version is not newer

     0.x versions must match exactly.

    Patch version is ignored. The accepted version is stored in
    `ServerCallContext.protocol_version`.

    This decorator supports both async methods and async generator methods. It
    expects a `ServerCallContext` to be present either in the arguments or
    keyword arguments of the decorated method.

    Args:
        expected_version: The A2A protocol version served by the method.

    Returns:
        The decorated function.

    Raises:
        VersionNotSupportedError: If the version in the request is not served.
    """

    def decorator(func: F) -> F:
        def _validate(args: tuple[Any, ...], kwargs: dict[str, Any]) -> None:
            context = kwargs.get('context')
            if context is None:
                for arg in args:
                    if isinstance(arg, ServerCallContext):
                        context = arg
                        break

            if context is None:
                # If no context is found, we can't validate the version.
                # In a real scenario, this shouldn't happen for properly routed requests.
                return

            headers = context.state.get('headers', {})
            # Header names are usually case-insensitive in most frameworks, but dict lookup is case-sensitive.
            # We check both standard and lowercase versions.
            requested_version = headers.get(
                constants.VERSION_HEADER
            ) or headers.get(constants.VERSION_HEADER.lower())
            context.protocol_version = resolve_requested_version(
                str(requested_version) if requested_version else None,
                expected_version,
            )

        if inspect.isasyncgenfunction(inspect.unwrap(func)):

            @functools.wraps(func)
            def async_gen_wrapper(
                *args: Any, **kwargs: Any
            ) -> AsyncIterator[Any]:
                _validate(args, kwargs)
                return func(*args, **kwargs)

            return cast('F', async_gen_wrapper)

        @functools.wraps(func)
        async def async_wrapper(*args: Any, **kwargs: Any) -> Any:
            _validate(args, kwargs)
            return await func(*args, **kwargs)

        return cast('F', async_wrapper)

    return decorator
