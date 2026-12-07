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
