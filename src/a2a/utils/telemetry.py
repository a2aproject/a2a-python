"""OpenTelemetry Tracing Utilities for A2A Python SDK.

This module provides decorators to simplify the integration of OpenTelemetry
tracing into Python applications. It offers `trace_function` for instrumenting
individual functions (both synchronous and asynchronous) and `trace_class`
for instrumenting multiple methods within a class.

The tracer is initialized with the module name and version defined by
`INSTRUMENTING_MODULE_NAME` ('a2a-python-sdk') and
`INSTRUMENTING_MODULE_VERSION` ('1.0.0').

Features:
- Automatic span creation for decorated functions/methods.
- Support for both synchronous and asynchronous functions.
- Default span naming based on module and function/class/method name.
- Customizable span names, kinds, and static attributes.
- Dynamic attribute setting via an `attribute_extractor` callback.
- Automatic recording of exceptions and setting of span status.
- Selective method tracing in classes using include/exclude lists.

Configuration:
- Environment Variable Control: this legacy instrumentation is deprecated in
  favor of `a2a.plugins.otel.OpenTelemetryPlugin`. It is controlled by the
  `OTEL_INSTRUMENTATION_A2A_SDK_ENABLED` environment variable.

  - Default: `true` (tracing enabled when OpenTelemetry is installed), which
    emits a `DeprecationWarning`
  - To disable: Set `OTEL_INSTRUMENTATION_A2A_SDK_ENABLED=false`
  - Case insensitive: 'true', 'True', 'TRUE' all enable tracing
  - Any other value disables tracing and logs a debug message
  - Constructing `OpenTelemetryPlugin` turns it off for the process

Usage:
    For a single function:
    ```python
    from your_module import trace_function


    @trace_function
    def my_function():
        # ...
        pass


    @trace_function(span_name='custom.op', kind=SpanKind.CLIENT)
    async def my_async_function():
        # ...
        pass
    ```

    For a class:
    ```python
    from your_module import trace_class


    @trace_class(exclude_list=['internal_method'])
    class MyService:
        def public_api(self, user_id):
            # This method will be traced
            pass

        def internal_method(self):
            # This method will not be traced
            pass
    ```
"""

import asyncio
import functools
import inspect
import logging
import os
import warnings

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from typing_extensions import Self

from a2a.utils._async_queue_compat import QueueShutDown


if TYPE_CHECKING:
    from opentelemetry.trace import (
        SpanKind as SpanKindType,
    )
else:
    SpanKindType = object

logger = logging.getLogger(__name__)

try:
    from opentelemetry import trace
    from opentelemetry.trace import (
        SpanKind as _SpanKind,
    )
    from opentelemetry.trace import (
        StatusCode,
    )

    otel_installed = True

except ImportError:
    logger.debug(
        'OpenTelemetry not found. Tracing will be disabled. '
        'Install with: \'pip install "a2a-sdk[telemetry]"\''
    )
    otel_installed = False

ENABLED_ENV_VAR = 'OTEL_INSTRUMENTATION_A2A_SDK_ENABLED'
INSTRUMENTING_MODULE_NAME = 'a2a-python-sdk'
INSTRUMENTING_MODULE_VERSION = '1.0.0'

# Check if tracing is enabled via environment variable
env_value = os.getenv(ENABLED_ENV_VAR, 'true')
otel_enabled = env_value.lower() == 'true'

if otel_installed and otel_enabled:
    warnings.warn(
        'Legacy A2A tracing is deprecated and will be removed soon. Use '
        'a2a.plugins.otel.OpenTelemetryPlugin, or set '
        f'{ENABLED_ENV_VAR}=false.',
        DeprecationWarning,
        stacklevel=1,
    )

# Log when tracing is explicitly disabled via environment variable
if otel_installed and not otel_enabled:
    logger.debug(
        'A2A OTEL instrumentation disabled via environment variable '
        '%s=%r. Tracing will be disabled.',
        ENABLED_ENV_VAR,
        env_value,
    )

if not otel_installed or not otel_enabled:

    class _NoOp:
        """A no-op object that absorbs all tracing calls when OpenTelemetry is not installed."""

        def __call__(self, *args: Any, **kwargs: Any) -> Any:
            return self

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *args: object, **kwargs: Any) -> None:
            pass

        def __getattr__(self, name: str) -> Any:
            return self

    trace = _NoOp()  # type: ignore
    _SpanKind = _NoOp()  # type: ignore
    StatusCode = _NoOp()  # type: ignore

_ORIG_GET_TRACER = trace.get_tracer
_ORIG_GET_TRACER_PROVIDER = getattr(trace, 'get_tracer_provider', None)
_TRACER_CACHE: list[Any] = []

SpanKind = _SpanKind
__all__ = ['SpanKind']


def disable_tracing() -> None:
    """Turns legacy tracing off for the rest of the process."""
    global otel_enabled  # noqa: PLW0603
    otel_enabled = False


def _get_tracer() -> Any:
    """Returns the module tracer for the currently active TracerProvider.

    OpenTelemetry tracers are intended to be reused per active provider rather
    than resolved through ``trace.get_tracer`` on every call. Checking the
    active provider identity preserves runtime ``set_tracer_provider`` updates
    and test monkeypatches of ``opentelemetry.trace.get_tracer``.
    """
    if (
        trace.get_tracer is _ORIG_GET_TRACER
        and _ORIG_GET_TRACER_PROVIDER is not None
        and trace.get_tracer_provider is _ORIG_GET_TRACER_PROVIDER
    ):
        provider = _ORIG_GET_TRACER_PROVIDER()
        cache = _TRACER_CACHE
        if cache and cache[0] is provider:
            return cache[1]
        tracer = _ORIG_GET_TRACER(
            INSTRUMENTING_MODULE_NAME, INSTRUMENTING_MODULE_VERSION
        )
        _TRACER_CACHE[:] = (provider, tracer)
        return tracer
    return trace.get_tracer(
        INSTRUMENTING_MODULE_NAME, INSTRUMENTING_MODULE_VERSION
    )


_NON_ERROR_EXCEPTIONS: tuple[type[BaseException], ...] = (
    asyncio.CancelledError,
    QueueShutDown,
)


def _apply_static_attributes(
    span: Any, static_attrs: tuple[tuple[str, Any], ...] | None, recording: bool
) -> None:
    if static_attrs and recording:
        for k, v in static_attrs:
            span.set_attribute(k, v)


def _record_non_error(
    span: Any,
    exc: BaseException,
    actual_span_name: str,
    recording: bool,
) -> None:
    if logger.isEnabledFor(logging.DEBUG):
        logger.debug('%s in span %s', type(exc).__name__, actual_span_name)
    if recording:
        span.record_exception(exc)


def trace_function(  # noqa: PLR0915
    func: Callable | None = None,
    *,
    span_name: str | None = None,
    kind: SpanKindType = SpanKind.INTERNAL,
    attributes: dict[str, Any] | None = None,
    attribute_extractor: Callable | None = None,
) -> Callable:
    """A decorator to automatically trace a function call with OpenTelemetry.

    This decorator can be used to wrap both sync and async functions.
    When applied, it creates a new span for each call to the decorated function.
    The span will record the execution time, status (OK or ERROR), and any
    exceptions that occur.

    It can be used in two ways:

    1. As a direct decorator: `@trace_function`
    2. As a decorator factory to provide arguments: `@trace_function(span_name="custom.name")`

    Args:
        func (callable, optional): The function to be decorated. If None,
            the decorator returns a partial function, allowing it to be called
            with arguments. Defaults to None.
        span_name (str, optional): Custom name for the span. If None,
            it defaults to ``f'{func.__module__}.{func.__name__}'``.
            Defaults to None.
        kind (SpanKind, optional): The ``opentelemetry.trace.SpanKind`` for the
            created span. Defaults to ``SpanKind.INTERNAL``.
        attributes (dict, optional): A dictionary of static attributes to be
            set on the span. Keys are attribute names (str) and values are
            the corresponding attribute values. Defaults to None.
        attribute_extractor (callable, optional): A function that can be used
            to dynamically extract and set attributes on the span.
            It is called within a ``finally`` block, ensuring it runs even if
            the decorated function raises an exception.
            The function signature should be:
            ``attribute_extractor(span, args, kwargs, result, exception)``
            where:
                - ``span`` : the OpenTelemetry ``Span`` object.
                - ``args`` : a tuple of positional arguments passed
                - ``kwargs`` : a dictionary of keyword arguments passed
                - ``result`` : return value (None if an exception occurred)
                - ``exception`` : exception object if raised (None otherwise).
            Any exception raised by the ``attribute_extractor`` itself will be
            caught and logged. Defaults to None.

    Returns:
        callable: The wrapped function that includes tracing, or a partial
            decorator if ``func`` is None.
    """
    if func is None:
        return functools.partial(
            trace_function,
            span_name=span_name,
            kind=kind,
            attributes=attributes,
            attribute_extractor=attribute_extractor,
        )

    if not otel_installed:
        return func

    actual_span_name = span_name or f'{func.__module__}.{func.__name__}'  # ty:ignore[unresolved-attribute]
    is_async_func = inspect.iscoroutinefunction(func)
    static_attrs = tuple(attributes.items()) if attributes else None

    logger.debug(
        'Start tracing for %s, is_async_func %s',
        actual_span_name,
        is_async_func,
    )

    if is_async_func:

        @functools.wraps(func)
        async def async_wrapper(*args: Any, **kwargs: Any) -> Any:
            """Async Wrapper for the decorator."""
            if not otel_enabled:
                return await func(*args, **kwargs)
            if logger.isEnabledFor(logging.DEBUG):
                logger.debug('Start async tracer')
            tracer = _get_tracer()
            # The wrapper records exceptions and sets the span status itself, so
            # OTel must not do it again: it would mark non-error exceptions
            # (e.g. `QueueShutDown`) as ERROR and record every exception twice.
            with tracer.start_as_current_span(
                actual_span_name,
                kind=kind,
                record_exception=False,
                set_status_on_exception=False,
            ) as span:
                recording = span.is_recording()
                _apply_static_attributes(span, static_attrs, recording)

                result = None
                exception = None

                try:
                    result = await func(*args, **kwargs)
                    if recording:
                        span.set_status(StatusCode.OK)
                except _NON_ERROR_EXCEPTIONS as ge:
                    exception = None
                    _record_non_error(span, ge, actual_span_name, recording)
                    raise
                except Exception as e:
                    exception = e
                    if recording:
                        span.record_exception(e)
                        span.set_status(StatusCode.ERROR, description=str(e))
                    raise
                finally:
                    if attribute_extractor:
                        try:
                            attribute_extractor(
                                span, args, kwargs, result, exception
                            )
                        except Exception:
                            logger.exception(
                                'attribute_extractor error in span %s',
                                actual_span_name,
                            )
                return result

        return async_wrapper

    @functools.wraps(func)
    def sync_wrapper(*args: Any, **kwargs: Any) -> Any:
        """Sync Wrapper for the decorator."""
        if not otel_enabled:
            return func(*args, **kwargs)
        tracer = _get_tracer()
        # The wrapper records exceptions and sets the span status itself;
        # letting OTel do it too would record every exception twice.
        with tracer.start_as_current_span(
            actual_span_name,
            kind=kind,
            record_exception=False,
            set_status_on_exception=False,
        ) as span:
            recording = span.is_recording()
            _apply_static_attributes(span, static_attrs, recording)

            result = None
            exception = None

            try:
                result = func(*args, **kwargs)
                if recording:
                    span.set_status(StatusCode.OK)
            except Exception as e:
                exception = e
                if recording:
                    span.record_exception(e)
                    span.set_status(StatusCode.ERROR, description=str(e))
                raise
            finally:
                if attribute_extractor:
                    try:
                        attribute_extractor(
                            span, args, kwargs, result, exception
                        )
                    except Exception:
                        logger.exception(
                            'attribute_extractor error in span %s',
                            actual_span_name,
                        )
            return result

    return sync_wrapper


def trace_class(
    include_list: list[str] | None = None,
    exclude_list: list[str] | None = None,
    kind: SpanKindType = SpanKind.INTERNAL,
) -> Callable:
    """A class decorator to automatically trace specified methods of a class.

    This decorator iterates over the methods of a class and applies the
    `trace_function` decorator to them, based on the `include_list` and
    `exclude_list` criteria. Methods starting or ending with double underscores
    (dunder methods, e.g., `__init__`, `__call__`) are always excluded by default.

    Args:
        include_list (list[str], optional): A list of method names to
            explicitly include for tracing. If provided, only methods in this
            list (that are not dunder methods) will be traced.
            Defaults to None (trace all non-dunder methods).
        exclude_list (list[str], optional): A list of method names to exclude
            from tracing. This is only considered if `include_list` is not
            provided. Dunder methods are implicitly excluded.
            Defaults to an empty list.
        kind (SpanKind, optional): The `opentelemetry.trace.SpanKind` for the
            created spans on the methods. Defaults to `SpanKind.INTERNAL`.

    Returns:
        callable: A decorator function that, when applied to a class,
                  modifies the class to wrap its specified methods with tracing.

    Example:
        To trace all methods except 'internal_method':
        ```python
        @trace_class(exclude_list=['internal_method'])
        class MyService:
            def public_api(self):
                pass

            def internal_method(self):
                pass
        ```

        To trace only 'method_one' and 'method_two':
        ```python
        @trace_class(include_list=['method_one', 'method_two'])
        class AnotherService:
            def method_one(self):
                pass

            def method_two(self):
                pass

            def not_traced_method(self):
                pass
        ```
    """
    logger.debug('Trace all class %s, %s', include_list, exclude_list)
    exclude_list = exclude_list or []

    def decorator(cls: Any) -> Any:
        for name, method in inspect.getmembers(cls, inspect.isfunction):
            if name.startswith('__') and name.endswith('__'):
                continue
            if include_list and name not in include_list:
                continue
            if not include_list and name in exclude_list:
                continue

            span_name = f'{cls.__module__}.{cls.__name__}.{name}'
            setattr(
                cls,
                name,
                trace_function(method, span_name=span_name, kind=kind),
            )
        return cls

    return decorator
