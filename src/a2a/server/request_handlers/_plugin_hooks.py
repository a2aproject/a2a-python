"""Runs `ServerPlugin` hooks around `DefaultRequestHandlerV2` methods."""

from __future__ import annotations

import asyncio
import functools
import inspect

from contextlib import aclosing
from typing import TYPE_CHECKING, Any, Protocol, TypeVar, cast

from a2a.plugins._sentinels import STREAM_END, StreamEnd
from a2a.plugins.types import ServerRequest, ServerResponse


if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable

    from a2a.plugins.manager import PluginManager
    from a2a.server.context import ServerCallContext
    from a2a.types.a2a_pb2 import AgentCard


class _PluginHost(Protocol):
    """A request handler that exposes its plugin manager and agent card."""

    @property
    def plugins(self) -> PluginManager: ...

    @property
    def agent_card(self) -> AgentCard: ...


_F = TypeVar('_F', bound='Callable[..., Any]')


async def run_server_stream_hooks(
    host: _PluginHost,
    method: str,
    params: Any,
    context: ServerCallContext,
    stream_factory: Callable[[], AsyncGenerator[Any, None]],
) -> AsyncGenerator[Any, None]:
    """Runs server plugin hooks around an async-generator handler call."""
    plugins = host.plugins
    if not plugins.has_server_hooks:
        async with aclosing(stream_factory()) as events:
            async for event in events:
                yield event
        return

    request = ServerRequest(method, params, context, host.agent_card)
    await plugins.before_handler_run(request)
    error: BaseException | None = None
    try:
        async with aclosing(stream_factory()) as events:
            while True:
                event = await plugins.wrap_server_call(
                    request, lambda: anext(events, STREAM_END)
                )
                if isinstance(event, StreamEnd):
                    break
                await plugins.after_handler_run(
                    ServerResponse(
                        method,
                        event,
                        context,
                        is_stream_event=True,
                        is_final=False,
                    )
                )
                yield event
    except (Exception, asyncio.CancelledError) as e:
        error = e
        raise
    finally:
        # Also runs when the client disconnects (aclose()).
        await plugins.after_handler_run(
            ServerResponse(method, None, context, error=error)
        )


async def run_server_unary_hooks(
    host: _PluginHost,
    method: str,
    params: Any,
    context: ServerCallContext,
    call_factory: Callable[[], Awaitable[Any]],
) -> Any:
    """Runs server plugin hooks around a unary handler call."""
    plugins = host.plugins
    if not plugins.has_server_hooks:
        return await call_factory()

    request = ServerRequest(method, params, context, host.agent_card)
    await plugins.before_handler_run(request)
    try:
        result = await plugins.wrap_server_call(request, call_factory)
    except (Exception, asyncio.CancelledError) as e:
        # A cancelled call still gets its after call, as streams do.
        await plugins.after_handler_run(
            ServerResponse(method, None, context, error=e)
        )
        raise
    await plugins.after_handler_run(ServerResponse(method, result, context))
    return result


def server_plugin_hooks(method: str) -> Callable[[_F], _F]:
    """Runs `before_handler_run` / `after_handler_run` around a handler method.

    Apply as the outermost decorator, so that validation errors raised by
    inner decorators also reach `after_handler_run`. When the handler's manager
    has no server hooks the method runs unchanged.

    Args:
        method: The method name passed to the hooks, e.g. ``'get_task'``.
    """

    def decorator(func: _F) -> _F:
        if inspect.isasyncgenfunction(func):

            @functools.wraps(func)
            async def stream_wrapper(
                self: _PluginHost,
                params: Any,
                context: ServerCallContext,
                *args: Any,
                **kwargs: Any,
            ) -> AsyncGenerator[Any, None]:
                async with aclosing(
                    run_server_stream_hooks(
                        self,
                        method,
                        params,
                        context,
                        lambda: func(self, params, context, *args, **kwargs),
                    )
                ) as events:
                    async for event in events:
                        yield event

            return cast('_F', stream_wrapper)

        @functools.wraps(func)
        async def unary_wrapper(
            self: _PluginHost,
            params: Any,
            context: ServerCallContext,
            *args: Any,
            **kwargs: Any,
        ) -> Any:
            return await run_server_unary_hooks(
                self,
                method,
                params,
                context,
                lambda: func(self, params, context, *args, **kwargs),
            )

        return cast('_F', unary_wrapper)

    return decorator
