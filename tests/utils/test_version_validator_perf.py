"""Differential and regression tests for @validate_version optimization."""

import functools
import logging

from typing import Any

import pytest

from a2a.server.context import ServerCallContext
from a2a.utils import constants
from a2a.utils.errors import VersionNotSupportedError
from a2a.utils.version_validator import validate_version
from packaging.version import InvalidVersion, Version


def _reference_is_compatible(actual: str, expected_version: str) -> bool:
    """Original reference semantics using packaging.version.Version directly."""
    if actual == expected_version:
        return True
    try:
        expected_v = Version(expected_version)
    except InvalidVersion:
        return False
    try:
        actual_v = Version(actual)
    except InvalidVersion:
        return False
    return actual_v.major == expected_v.major


class _StrSubclass(str):
    pass


@pytest.mark.parametrize(
    'actual',
    [
        '0.0',
        '0.3',
        '0.3.0',
        '0.3.1',
        '1.0',
        '1.0.0',
        '1.0.1',
        '1.2',
        '1.2.3',
        '2.0',
        '10.20.30',
        '01.0',
        '00.3',
        '01.02.03',
        '1.0.0.0',
        '1.0.0.1',
        '1.0a1',
        '1.0rc1',
        '1.0.dev0',
        '1.0+local',
        '1.0.post1',
        '1!1.0',
        '0!1.0',
        'v1.0',
        'V1.0',
        ' 1.0',
        '1.0 ',
        '1.0\n',
        '\t1.0',
        '1',
        '1.',
        '.1',
        '1..0',
        '1.0.',
        '+1.0',
        '-1.0',
        '1.-2',
        '1.+2',
        '1.0_1',
        '1_0',
        '١.٠',
        '1.٠',
        'invalid',
        '',
        ' ',
        '1.' + '0' * 120 + '.1',
    ],
)
@pytest.mark.asyncio
async def test_pep440_differential_against_reference(actual: str):
    """Fast path and PEP 440 fallback match Version-only reference across inputs."""
    effective_actual = actual or constants.PROTOCOL_VERSION_0_3
    for expected in ('1.0', '0.3', 'invalid-expected'):
        expected_ok = _reference_is_compatible(effective_actual, expected)

        @validate_version(expected)
        async def async_fn(context: ServerCallContext) -> str:
            return 'ok'

        @validate_version(expected)
        async def async_gen_fn(
            context: ServerCallContext,
        ) -> Any:
            yield 'ok'

        ctx = ServerCallContext(
            state={'headers': {constants.VERSION_HEADER: actual}}
        )
        if expected_ok:
            assert await async_fn(ctx) == 'ok'
            assert [item async for item in async_gen_fn(ctx)] == ['ok']
        else:
            with pytest.raises(VersionNotSupportedError) as exc_async:
                await async_fn(ctx)
            assert (
                str(exc_async.value)
                == f"A2A version '{effective_actual}' is not supported by this handler. "
                f"Expected version '{expected}'."
            )
            with pytest.raises(VersionNotSupportedError) as exc_gen:
                async_gen_fn(ctx)
            assert str(exc_gen.value) == str(exc_async.value)


@pytest.mark.asyncio
async def test_oversized_version_digits_rejected_safely():
    """Oversized integer strings exceeding int digit limits fail cleanly with VersionNotSupportedError."""
    huge = '9' * 5000 + '.0'

    @validate_version('1.0')
    async def async_fn(context: ServerCallContext) -> str:
        return 'ok'

    @validate_version('1.0')
    async def async_gen_fn(context: ServerCallContext) -> Any:
        yield 'ok'

    ctx = ServerCallContext(state={'headers': {constants.VERSION_HEADER: huge}})
    with pytest.raises(VersionNotSupportedError):
        await async_fn(ctx)
    with pytest.raises(VersionNotSupportedError):
        async_gen_fn(ctx)


@pytest.mark.asyncio
async def test_header_priority_and_extraction_edge_cases():
    """Header priority, falsy fallback, non-string values, and context positions match spec."""

    @validate_version('1.0')
    async def handler(
        first: Any = None, second: Any = None, context: Any = None
    ) -> str:
        return 'ok'

    # Standard A2A-Version takes priority over lowercase a2a-version.
    ctx_both = ServerCallContext(
        state={'headers': {'A2A-Version': '1.0', 'a2a-version': '0.3'}}
    )
    assert await handler(None, ctx_both) == 'ok'
    assert await handler(context=ctx_both) == 'ok'

    ctx_both_mismatch = ServerCallContext(
        state={'headers': {'A2A-Version': '0.3', 'a2a-version': '1.0'}}
    )
    with pytest.raises(VersionNotSupportedError):
        await handler(None, ctx_both_mismatch)

    # Empty A2A-Version falls through to lowercase a2a-version.
    ctx_empty_primary = ServerCallContext(
        state={'headers': {'A2A-Version': '', 'a2a-version': '1.0'}}
    )
    assert await handler(None, ctx_empty_primary) == 'ok'

    # Falsy integer 0 falls back to default '0.3' (mismatch against '1.0').
    ctx_zero = ServerCallContext(state={'headers': {'A2A-Version': 0}})
    with pytest.raises(VersionNotSupportedError) as exc_zero:
        await handler(None, ctx_zero)
    assert "A2A version '0.3'" in str(exc_zero.value)

    # Non-string float 1.0 is converted via str() to '1.0' and accepted.
    ctx_float = ServerCallContext(state={'headers': {'A2A-Version': 1.0}})
    assert await handler(None, ctx_float) == 'ok'

    # Non-string int 2 ('2', major=2) and bool True ('True', invalid PEP 440) are rejected.
    ctx_int = ServerCallContext(state={'headers': {'A2A-Version': 2}})
    with pytest.raises(VersionNotSupportedError) as exc_int:
        await handler(None, ctx_int)
    assert "A2A version '2'" in str(exc_int.value)

    ctx_bool = ServerCallContext(state={'headers': {'A2A-Version': True}})
    with pytest.raises(VersionNotSupportedError) as exc_bool:
        await handler(None, ctx_bool)
    assert "A2A version 'True'" in str(exc_bool.value)

    # str subclass is supported.
    ctx_sub = ServerCallContext(
        state={'headers': {'A2A-Version': _StrSubclass('1.0.1')}}
    )
    assert await handler(None, ctx_sub) == 'ok'

    # Missing headers key, None headers, and empty headers all default to '0.3'.
    for state in ({}, {'headers': None}, {'headers': {}}):
        with pytest.raises(VersionNotSupportedError):
            await handler(None, ServerCallContext(state=state))

    # Context passed as first positional arg, or positionally when kwargs has context=None.
    ctx_ok = ServerCallContext(state={'headers': {'A2A-Version': '1.0'}})
    assert await handler(ctx_ok, None) == 'ok'
    assert await handler(None, ctx_ok, context=None) == 'ok'

    # No context at all proceeds without error.
    assert await handler(None, None) == 'ok'
    assert await handler() == 'ok'


@pytest.mark.asyncio
async def test_async_gen_wrapper_paths_and_warning(
    caplog: pytest.LogCaptureFixture,
):
    """Async generator wrapper preserves unwrap, sync rejection, and warning log."""

    async def inner_gen(context: ServerCallContext = None, extra: Any = None):
        yield 'v03'

    def passthrough_decorator(fn: Any) -> Any:
        @functools.wraps(fn)
        def outer(*args: Any, **kwargs: Any) -> Any:
            return fn(*args, **kwargs)

        return outer

    wrapped_gen = validate_version('0.3')(passthrough_decorator(inner_gen))

    ctx_ok = ServerCallContext(state={'headers': {}})
    assert [item async for item in wrapped_gen(context=ctx_ok)] == ['v03']
    assert [item async for item in wrapped_gen(ctx_ok, None)] == ['v03']

    ctx_no_headers = ServerCallContext(state={})
    assert [item async for item in wrapped_gen(ctx_no_headers)] == ['v03']

    ctx_non_str = ServerCallContext(state={'headers': {'a2a-version': 0.3}})
    assert [item async for item in wrapped_gen(None, ctx_non_str)] == ['v03']

    assert [item async for item in wrapped_gen()] == ['v03']

    ctx_bad = ServerCallContext(state={'headers': {'A2A-Version': '1.0'}})
    with caplog.at_level(logging.WARNING, logger='a2a.utils.version_validator'):
        with pytest.raises(VersionNotSupportedError) as excinfo:
            wrapped_gen(ctx_bad)
    assert "A2A version '1.0' is not supported" in str(excinfo.value)
    assert any(
        "Version mismatch: actual='1.0', expected='0.3'" in rec.getMessage()
        for rec in caplog.records
    )


def test_invalid_expected_version_only_allows_exact_match():
    """Invalid expected_version rejects everything except exact equality."""
    assert validate_version('not-a-version') is not None

    @validate_version('not-a-version')
    async def fn(context: ServerCallContext) -> str:
        return 'ok'

    import asyncio

    ctx_exact = ServerCallContext(
        state={'headers': {'A2A-Version': 'not-a-version'}}
    )
    ctx_other = ServerCallContext(state={'headers': {'A2A-Version': '1.0'}})
    assert asyncio.run(fn(ctx_exact)) == 'ok'
    with pytest.raises(VersionNotSupportedError):
        asyncio.run(fn(ctx_other))
