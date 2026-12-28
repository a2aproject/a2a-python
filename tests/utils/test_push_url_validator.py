import asyncio

import pytest

from a2a.utils.push_url_validator import (
    _ip_is_blocked,
    validate_push_notification_url,
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'url',
    [
        'http://a..b/hook',
        'http://.example.com/hook',
        f'http://{"a" * 64}.example.com/hook',
    ],
)
async def test_malformed_hostname_is_rejected_not_raised(url: str) -> None:
    assert await validate_push_notification_url(url) is False


def test_ipv6_site_local_address_is_blocked() -> None:
    assert _ip_is_blocked('fec0::1')
    assert not _ip_is_blocked('2606:4700:4700::1111')


@pytest.mark.asyncio
async def test_empty_dns_result_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _empty_getaddrinfo(
        *_args: object, **_kwargs: object
    ) -> list[object]:
        return []

    monkeypatch.setattr(
        asyncio.get_running_loop(), 'getaddrinfo', _empty_getaddrinfo
    )
    assert (
        await validate_push_notification_url('https://example.com/hook')
        is False
    )


@pytest.mark.asyncio
async def test_explicit_port_zero_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    called = False

    async def _should_not_resolve(
        *_args: object, **_kwargs: object
    ) -> list[object]:
        nonlocal called
        called = True
        return []

    monkeypatch.setattr(
        asyncio.get_running_loop(), 'getaddrinfo', _should_not_resolve
    )
    assert (
        await validate_push_notification_url('https://example.com:0/hook')
        is False
    )
    assert called is False
