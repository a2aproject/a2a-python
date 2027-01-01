"""Shared header name constants for v0.3 extension compatibility.

The current spec uses ``A2A-Extensions``. v0.3 used the ``X-`` prefixed
``X-A2A-Extensions`` form. v0.3 compat servers and clients accept/emit both
names so they can interoperate with peers that only know the legacy one.
"""

from a2a.client.service_parameters import ServiceParameters
from a2a.extensions.common import HTTP_EXTENSION_HEADER


LEGACY_HTTP_EXTENSION_HEADER = f'X-{HTTP_EXTENSION_HEADER}'


def add_legacy_extension_header(parameters: ServiceParameters) -> None:
    """Mirrors the ``A2A-Extensions`` parameter under its legacy name in-place.

    Header name matching is case-insensitive. When any casing of
    ``A2A-Extensions`` is present and no casing of ``X-A2A-Extensions`` is
    already set, all case variants of ``A2A-Extensions`` are merged in order
    without duplicates and stored under ``X-A2A-Extensions``.

    Used by v0.3 compat client transports so that requests can be understood
    by older v0.3 servers that only recognize ``X-A2A-Extensions``.
    """
    legacy_lower = LEGACY_HTTP_EXTENSION_HEADER.lower()
    if any(key.lower() == legacy_lower for key in parameters):
        return

    spec_lower = HTTP_EXTENSION_HEADER.lower()
    spec_values = [
        value for key, value in parameters.items() if key.lower() == spec_lower
    ]
    if not spec_values:
        return

    merged = dict.fromkeys(
        stripped
        for value in spec_values
        for part in value.split(',')
        if (stripped := part.strip())
    )
    parameters[LEGACY_HTTP_EXTENSION_HEADER] = ','.join(merged)
