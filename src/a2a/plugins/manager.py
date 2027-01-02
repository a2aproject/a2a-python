"""Plugin managers and the global registry."""

from __future__ import annotations

import asyncio
import functools
import logging

from typing import TYPE_CHECKING, Any, TypeVar

from a2a.plugins.base import (
    ClientPlugin,
    ExecutionPlugin,
    Plugin,
    PushPlugin,
    ServerPlugin,
    TaskObserverPlugin,
)
from a2a.plugins.types import ClientResponse, ServerResponse


if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from a2a.plugins.types import (
        ClientRequest,
        PushRequest,
        PushResult,
        ServerRequest,
        TaskEventInfo,
    )
    from a2a.server.agent_execution.context import RequestContext
    from a2a.server.events.event_queue import Event


logger = logging.getLogger(__name__)

_partial = functools.partial


async def _run_safely(plugin: Plugin, hook: str, call: Awaitable[None]) -> None:
    """Awaits a hook call, logging and swallowing any exception."""
    try:
        await call
    except Exception:
        logger.exception('A2A plugin %r failed in %s', plugin.name, hook)


class PluginManager(
    ServerPlugin, ClientPlugin, ExecutionPlugin, TaskObserverPlugin, PushPlugin
):
    """Runs registered plugins. SDK call sites depend on this type.

    Since a manager implements every plugin interface, managers can be nested.
    The ``has_*`` properties let call sites skip all plugin work when no
    plugin implements the hooks they would call.
    """

    name = 'plugin-manager'

    @property
    def has_server_hooks(self) -> bool:
        """Whether any plugin implements `ServerPlugin`."""
        return False

    @property
    def has_client_hooks(self) -> bool:
        """Whether any plugin implements `ClientPlugin`."""
        return False

    @property
    def has_execution_hooks(self) -> bool:
        """Whether any plugin implements `ExecutionPlugin`."""
        return False

    @property
    def has_task_hooks(self) -> bool:
        """Whether any plugin implements `TaskObserverPlugin`."""
        return False

    @property
    def has_push_hooks(self) -> bool:
        """Whether any plugin implements `PushPlugin`."""
        return False


_P = TypeVar('_P', bound=Plugin)


def _select(
    plugins: tuple[Plugin, ...], kind: type[_P], has_hooks: str
) -> tuple[_P, ...]:
    """Returns plugins implementing ``kind``; nested managers only if non-empty."""
    return tuple(
        p
        for p in plugins
        if isinstance(p, kind)
        and (not isinstance(p, PluginManager) or getattr(p, has_hooks))
    )


def _hook_plugins(
    plugins: tuple[_P, ...], base: type[_P], hook: str, manager_attr: str
) -> tuple[_P, ...]:
    """Returns plugins that override ``base.hook`` or patch it on the instance."""
    default = getattr(base, hook)
    result: list[_P] = []
    for plugin in plugins:
        if getattr(type(plugin), hook) is default and hook not in getattr(
            plugin, '__dict__', ()
        ):
            continue
        if isinstance(plugin, SequentialPluginManager) and not getattr(
            plugin, manager_attr
        ):
            continue
        result.append(plugin)
    return tuple(result)


def _reverse_prefixes(plugins: tuple[_P, ...]) -> tuple[tuple[_P, ...], ...]:
    """Returns precomputed reverse rollback slices for each plugin index."""
    return tuple(tuple(reversed(plugins[:i])) for i in range(len(plugins)))


class SequentialPluginManager(PluginManager):
    """Runs plugins one after another in registration order.

    - ``before_*`` hooks run in registration order. If one raises, plugins
      that already ran get their ``after_*`` hook with the error, and the
      exception propagates.
    - ``after_*`` hooks run in reverse order. Their exceptions are logged and
      swallowed.
    - Observer hooks (``on_*``) run in registration order. Their exceptions
      are logged and swallowed.
    - ``wrap_*_call`` hooks nest: the first registered plugin is the
      outermost. Their exceptions propagate.
    """

    name = 'sequential'

    __slots__ = (
        '_client',
        '_client_after_rev',
        '_client_before_0',
        '_client_before_rev',
        '_client_wrap_0',
        '_client_wraps_rev',
        '_execution',
        '_execution_after_rev',
        '_execution_before_0',
        '_execution_before_rev',
        '_execution_events',
        '_plugins',
        '_push',
        '_push_before',
        '_push_sent',
        '_server',
        '_server_after_rev',
        '_server_before_0',
        '_server_before_rev',
        '_server_wrap_0',
        '_server_wraps_rev',
        '_task',
        '_task_events',
    )

    def __init__(self, *plugins: Plugin):
        unknown = [p for p in plugins if not isinstance(p, Plugin)]
        if unknown:
            raise TypeError(f'Not A2A plugins: {unknown!r}')
        self._plugins = plugins
        self._server: tuple[ServerPlugin, ...] = _select(
            plugins, ServerPlugin, 'has_server_hooks'
        )
        self._client: tuple[ClientPlugin, ...] = _select(
            plugins, ClientPlugin, 'has_client_hooks'
        )
        self._execution: tuple[ExecutionPlugin, ...] = _select(
            plugins, ExecutionPlugin, 'has_execution_hooks'
        )
        self._task: tuple[TaskObserverPlugin, ...] = _select(
            plugins, TaskObserverPlugin, 'has_task_hooks'
        )
        self._push: tuple[PushPlugin, ...] = _select(
            plugins, PushPlugin, 'has_push_hooks'
        )

        # Pre-bind per-hook tuples, single-plugin fast slots, and rollback slices.
        self._server_before_0: ServerPlugin | None = (
            self._server[0] if len(self._server) == 1 else None
        )
        self._server_before_rev: tuple[tuple[ServerPlugin, ...], ...] = (
            _reverse_prefixes(self._server)
        )
        self._server_after_rev: tuple[ServerPlugin, ...] = tuple(
            reversed(
                _hook_plugins(
                    self._server,
                    ServerPlugin,
                    'after_handler_run',
                    '_server_after_rev',
                )
            )
        )
        server_wraps = _hook_plugins(
            self._server, ServerPlugin, 'wrap_server_call', '_server_wraps_rev'
        )
        self._server_wrap_0: (
            Callable[
                [ServerRequest, Callable[[], Awaitable[Any]]], Awaitable[Any]
            ]
            | None
        ) = server_wraps[0].wrap_server_call if len(server_wraps) == 1 else None
        self._server_wraps_rev: tuple[
            Callable[
                [ServerRequest, Callable[[], Awaitable[Any]]], Awaitable[Any]
            ],
            ...,
        ] = tuple(p.wrap_server_call for p in reversed(server_wraps))

        self._client_before_0: ClientPlugin | None = (
            self._client[0] if len(self._client) == 1 else None
        )
        self._client_before_rev: tuple[tuple[ClientPlugin, ...], ...] = (
            _reverse_prefixes(self._client)
        )
        self._client_after_rev: tuple[ClientPlugin, ...] = tuple(
            reversed(
                _hook_plugins(
                    self._client,
                    ClientPlugin,
                    'after_client_request',
                    '_client_after_rev',
                )
            )
        )
        client_wraps = _hook_plugins(
            self._client, ClientPlugin, 'wrap_client_call', '_client_wraps_rev'
        )
        self._client_wrap_0: (
            Callable[
                [ClientRequest, Callable[[], Awaitable[Any]]], Awaitable[Any]
            ]
            | None
        ) = client_wraps[0].wrap_client_call if len(client_wraps) == 1 else None
        self._client_wraps_rev: tuple[
            Callable[
                [ClientRequest, Callable[[], Awaitable[Any]]], Awaitable[Any]
            ],
            ...,
        ] = tuple(p.wrap_client_call for p in reversed(client_wraps))

        self._execution_before_0: ExecutionPlugin | None = (
            self._execution[0] if len(self._execution) == 1 else None
        )
        self._execution_before_rev: tuple[tuple[ExecutionPlugin, ...], ...] = (
            _reverse_prefixes(self._execution)
        )
        self._execution_events: tuple[ExecutionPlugin, ...] = _hook_plugins(
            self._execution,
            ExecutionPlugin,
            'on_execution_event',
            '_execution_events',
        )
        self._execution_after_rev: tuple[ExecutionPlugin, ...] = tuple(
            reversed(
                _hook_plugins(
                    self._execution,
                    ExecutionPlugin,
                    'after_execution',
                    '_execution_after_rev',
                )
            )
        )

        self._task_events: tuple[TaskObserverPlugin, ...] = _hook_plugins(
            self._task, TaskObserverPlugin, 'on_task_event', '_task_events'
        )

        self._push_before: tuple[PushPlugin, ...] = _hook_plugins(
            self._push, PushPlugin, 'before_push_send', '_push_before'
        )
        self._push_sent: tuple[PushPlugin, ...] = _hook_plugins(
            self._push, PushPlugin, 'on_push_sent', '_push_sent'
        )

    @property
    def plugins(self) -> tuple[Plugin, ...]:
        """The registered plugins, in registration order."""
        return self._plugins

    @property
    def has_server_hooks(self) -> bool:  # noqa: D102
        return bool(self._server)

    @property
    def has_client_hooks(self) -> bool:  # noqa: D102
        return bool(self._client)

    @property
    def has_execution_hooks(self) -> bool:  # noqa: D102
        return bool(self._execution)

    @property
    def has_task_hooks(self) -> bool:  # noqa: D102
        return bool(self._task)

    @property
    def has_push_hooks(self) -> bool:  # noqa: D102
        return bool(self._push)

    # --- server ---

    async def before_handler_run(self, request: ServerRequest) -> None:  # noqa: D102
        plugins = self._server
        if not plugins:
            return
        if (single := self._server_before_0) is not None:
            await single.before_handler_run(request)
            return
        index = 0
        for plugin in plugins:
            try:
                await plugin.before_handler_run(request)
            except (Exception, asyncio.CancelledError) as e:
                if self._server_after_rev and (
                    done_plugins := self._server_before_rev[index]
                ):
                    response = ServerResponse(
                        request.method, None, request.context, error=e
                    )
                    for done in done_plugins:
                        await _run_safely(
                            done,
                            'after_handler_run',
                            done.after_handler_run(response),
                        )
                raise
            index += 1  # noqa: SIM113

    async def after_handler_run(self, response: ServerResponse) -> None:  # noqa: D102
        plugins = self._server_after_rev
        if not plugins:
            return
        for plugin in plugins:
            try:
                await plugin.after_handler_run(response)
            except Exception:  # noqa: PERF203
                logger.exception(
                    'A2A plugin %r failed in %s',
                    plugin.name,
                    'after_handler_run',
                )

    async def wrap_server_call(  # noqa: D102
        self,
        request: ServerRequest,
        call: Callable[[], Awaitable[Any]],
    ) -> Any:
        wraps = self._server_wraps_rev
        if not wraps:
            return await call()
        if (wrap := self._server_wrap_0) is not None:
            return await wrap(request, call)
        for wrap in wraps:
            call = _partial(wrap, request, call)
        return await call()

    # --- client ---

    async def before_client_request(self, request: ClientRequest) -> None:  # noqa: D102
        plugins = self._client
        if not plugins:
            return
        if (single := self._client_before_0) is not None:
            await single.before_client_request(request)
            return
        index = 0
        for plugin in plugins:
            try:
                await plugin.before_client_request(request)
            except (Exception, asyncio.CancelledError) as e:
                if self._client_after_rev and (
                    done_plugins := self._client_before_rev[index]
                ):
                    response = ClientResponse(
                        request.method, None, request.context, error=e
                    )
                    for done in done_plugins:
                        await _run_safely(
                            done,
                            'after_client_request',
                            done.after_client_request(response),
                        )
                raise
            index += 1  # noqa: SIM113

    async def after_client_request(self, response: ClientResponse) -> None:  # noqa: D102
        plugins = self._client_after_rev
        if not plugins:
            return
        for plugin in plugins:
            try:
                await plugin.after_client_request(response)
            except Exception:  # noqa: PERF203
                logger.exception(
                    'A2A plugin %r failed in %s',
                    plugin.name,
                    'after_client_request',
                )

    async def wrap_client_call(  # noqa: D102
        self,
        request: ClientRequest,
        call: Callable[[], Awaitable[Any]],
    ) -> Any:
        wraps = self._client_wraps_rev
        if not wraps:
            return await call()
        if (wrap := self._client_wrap_0) is not None:
            return await wrap(request, call)
        for wrap in wraps:
            call = _partial(wrap, request, call)
        return await call()

    # --- execution ---

    async def before_execution(self, request_context: RequestContext) -> None:  # noqa: D102
        plugins = self._execution
        if not plugins:
            return
        if (single := self._execution_before_0) is not None:
            await single.before_execution(request_context)
            return
        index = 0
        for plugin in plugins:
            try:
                await plugin.before_execution(request_context)
            except (Exception, asyncio.CancelledError) as e:
                if self._execution_after_rev and (
                    done_plugins := self._execution_before_rev[index]
                ):
                    for done in done_plugins:
                        await _run_safely(
                            done,
                            'after_execution',
                            done.after_execution(request_context, e),
                        )
                raise
            index += 1  # noqa: SIM113

    async def on_execution_event(  # noqa: D102
        self, request_context: RequestContext, event: Event
    ) -> None:
        plugins = self._execution_events
        if not plugins:
            return
        for plugin in plugins:
            try:
                await plugin.on_execution_event(request_context, event)
            except Exception:  # noqa: PERF203
                logger.exception(
                    'A2A plugin %r failed in %s',
                    plugin.name,
                    'on_execution_event',
                )

    async def after_execution(  # noqa: D102
        self, request_context: RequestContext, error: BaseException | None
    ) -> None:
        plugins = self._execution_after_rev
        if not plugins:
            return
        for plugin in plugins:
            try:
                await plugin.after_execution(request_context, error)
            except Exception:  # noqa: PERF203
                logger.exception(
                    'A2A plugin %r failed in %s',
                    plugin.name,
                    'after_execution',
                )

    # --- task ---

    async def on_task_event(self, info: TaskEventInfo) -> None:  # noqa: D102
        plugins = self._task_events
        if not plugins:
            return
        for plugin in plugins:
            try:
                await plugin.on_task_event(info)
            except Exception:  # noqa: PERF203
                logger.exception(
                    'A2A plugin %r failed in %s', plugin.name, 'on_task_event'
                )

    # --- push ---

    async def before_push_send(self, request: PushRequest) -> None:  # noqa: D102
        for plugin in self._push_before:
            await plugin.before_push_send(request)

    async def on_push_sent(self, result: PushResult) -> None:  # noqa: D102
        plugins = self._push_sent
        if not plugins:
            return
        for plugin in plugins:
            try:
                await plugin.on_push_sent(result)
            except Exception:  # noqa: PERF203
                logger.exception(
                    'A2A plugin %r failed in %s', plugin.name, 'on_push_sent'
                )


def sequential(*plugins: Plugin) -> SequentialPluginManager:
    """Returns a manager that runs ``plugins`` in the given order."""
    return SequentialPluginManager(*plugins)


_global_manager: PluginManager = SequentialPluginManager()


def set_global(manager: PluginManager) -> None:
    """Sets the manager used by handlers, clients and push senders created afterwards.

    `DefaultRequestHandlerV2`, clients and `BasePushNotificationSender`
    capture the manager when they are constructed, so call this once at
    startup, before creating them.
    """
    global _global_manager  # noqa: PLW0603
    if not isinstance(manager, PluginManager):
        raise TypeError(
            f'Expected a PluginManager, got {type(manager).__name__}; '
            'wrap plugins with a2a.plugins.sequential(...)'
        )
    _global_manager = manager


def get_global() -> PluginManager:
    """Returns the global manager. Empty unless `set_global` was called."""
    return _global_manager
