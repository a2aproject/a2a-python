"""Shared policy for screening client-supplied push-notification URLs."""

import asyncio
import ipaddress
import logging
import socket

from typing import Any

import httpx2


logger = logging.getLogger(__name__)

_DEFAULT_DNS_TIMEOUT_S = 5.0
_MAX_PORT = 65535
_NAT64_WELL_KNOWN_PREFIX = ipaddress.IPv6Network('64:ff9b::/96')


def _ip_is_blocked(ip_str: str) -> bool:
    """Whether an address is not a public unicast destination.

    RFC 6598 shared address space (100.64.0.0/10) is not public.
    ``ipaddress`` leaves ``is_private`` false for it and ``is_global``
    false as well, so ``not is_global`` still rejects it. IPv4-embedded
    IPv6 addresses (IPv4-mapped ``::ffff:0:0/96``, NAT64 ``64:ff9b::/96``,
    6to4 ``2002::/16``, and Teredo ``2001::/32``) are checked against the
    embedded IPv4 address as well.
    """
    try:
        addr = ipaddress.ip_address(ip_str.split('%', maxsplit=1)[0])
    except ValueError:
        return True

    candidates: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None:
            candidates.append(addr.ipv4_mapped)
        elif addr in _NAT64_WELL_KNOWN_PREFIX:
            candidates.append(ipaddress.IPv4Address(int(addr) & 0xFFFFFFFF))
        else:
            candidates.append(addr)
            if addr.sixtofour is not None:
                candidates.append(addr.sixtofour)
            if addr.teredo is not None:
                candidates.extend(addr.teredo)
    else:
        candidates.append(addr)

    return any(
        not candidate.is_global
        or candidate.is_loopback
        or candidate.is_link_local
        or candidate.is_multicast
        or candidate.is_reserved
        or candidate.is_unspecified
        for candidate in candidates
    )


async def _resolve_host(
    host: str, port: int, dns_timeout: float
) -> list[Any] | None:
    """Resolves `host:port` off the event loop within `dns_timeout` seconds."""
    try:
        loop = asyncio.get_running_loop()
        async with asyncio.timeout(dns_timeout):
            return await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, TimeoutError, ValueError, RuntimeError):
        return None


def _extract_host_port(url: str) -> tuple[str, int] | None:
    """Parses `url` with `httpx2.URL` (IDNA 2008) and returns `(ascii_host, port)`."""
    try:
        parsed = httpx2.URL(url)
    except (httpx2.InvalidURL, ValueError):
        logger.warning('Push-notification URL is unparseable: %s', url)
        return None
    if parsed.scheme not in ('http', 'https'):
        logger.warning(
            'Push-notification URL scheme %r is not http/https: %s',
            parsed.scheme,
            url,
        )
        return None
    raw_host = parsed.raw_host
    if not raw_host:
        logger.warning('Push-notification URL has no hostname: %s', url)
        return None
    try:
        host = raw_host.decode('ascii')
    except UnicodeDecodeError:
        logger.warning('Push-notification host is not valid ASCII: %s', url)
        return None
    port = (
        parsed.port
        if parsed.port is not None
        else (443 if parsed.scheme == 'https' else 80)
    )
    if not (1 <= port <= _MAX_PORT):
        logger.warning(
            'Push-notification URL port %d is out of range: %s', port, url
        )
        return None
    return host, port


async def validate_push_notification_url(
    url: str, *, dns_timeout: float = _DEFAULT_DNS_TIMEOUT_S
) -> bool:
    """Return True if a push-notification URL is safe to fetch.

    Blocks non-HTTP(S) schemes and hosts that resolve to loopback,
    link-local, private, shared (100.64.0.0/10), reserved, multicast,
    or unspecified addresses (e.g. 169.254.169.254 cloud metadata,
    internal services). Parses URLs with ``httpx2.URL`` so IDNA 2008
    host normalization matches the HTTP client that performs the POST.
    A host that cannot be resolved within ``dns_timeout`` seconds is
    rejected fail-closed.

    IPv4-embedded IPv6 forms (IPv4-mapped, NAT64 ``64:ff9b::/96``, 6to4,
    and Teredo) are judged against the embedded IPv4 address as well.

    Enabled by default as ``push_url_validator`` on both
    ``DefaultRequestHandler`` and ``BasePushNotificationSender`` (pass
    ``push_url_validator=None`` to both constructors to opt out for
    localhost/private-network deployments).

    Note:
        DNS validation is subject to DNS-rebinding TOCTOU between resolution
        and connection establishment. High-security deployments should combine
        this check with egress network policies or a custom transport that
        pins resolved IPs.
    """
    host_port = _extract_host_port(url)
    if host_port is None:
        return False
    host, port = host_port
    infos = await _resolve_host(host, port, dns_timeout)
    if not infos:
        logger.warning(
            'Push-notification host %r could not be resolved: %s', host, url
        )
        return False
    for info in infos:
        if _ip_is_blocked(str(info[4][0])):
            logger.warning(
                'Push-notification host %r resolves to a non-public address: %s',
                host,
                url,
            )
            return False
    return True
