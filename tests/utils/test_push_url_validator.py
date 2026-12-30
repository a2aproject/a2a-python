"""Tests for the validate_push_notification_url compatibility wrapper.

The wrapper delegates to PushNotificationUrlValidator and keeps the
historical boolean, fail-closed contract (issue #1023 refactor).
"""

import a2a.utils.push_url_validator as push_url_validator_module
import pytest

from a2a.utils.push_url_validator import validate_push_notification_url


PUBLIC_IP = '93.184.216.34'


def _pin_resolver(monkeypatch: pytest.MonkeyPatch, *ips: str) -> None:
    """Pin the module singleton's resolver to deterministic addresses."""

    async def resolve(host: str, port: int) -> list[tuple]:
        return [(2, 1, 6, '', (ip, port)) for ip in ips]

    monkeypatch.setattr(
        push_url_validator_module._validator._validator,
        '_resolver',
        resolve,
    )


@pytest.mark.asyncio
async def test_returns_true_for_public_http_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _pin_resolver(monkeypatch, PUBLIC_IP)
    assert await validate_push_notification_url('http://example.com/hook')


@pytest.mark.asyncio
async def test_returns_false_for_non_http_scheme(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _pin_resolver(monkeypatch, PUBLIC_IP)
    assert not await validate_push_notification_url('ftp://example.com/file')


@pytest.mark.asyncio
async def test_returns_false_when_resolution_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def resolve(host: str, port: int) -> list[tuple]:
        raise OSError('no DNS')

    monkeypatch.setattr(
        push_url_validator_module._validator._validator, '_resolver', resolve
    )
    assert not await validate_push_notification_url('http://example.com/hook')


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


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('ip', 'expected'),
    [('fec0::1', False), ('2606:4700:4700::1111', True)],
)
async def test_ipv6_address_screening(
    monkeypatch: pytest.MonkeyPatch, ip: str, expected: bool
) -> None:
    _pin_resolver(monkeypatch, ip)
    assert (
        await validate_push_notification_url('https://example.com/hook')
        is expected
    )
