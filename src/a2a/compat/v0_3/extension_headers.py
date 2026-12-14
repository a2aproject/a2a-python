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

    Used by v0.3 compat client transports so that requests can be understood
    by older v0.3 servers that only recognize ``X-A2A-Extensions``.
    """
    values = []
    for name, value in parameters.items():
        key = name.lower()
        if key == LEGACY_HTTP_EXTENSION_HEADER.lower():
            return
        if key == HTTP_EXTENSION_HEADER.lower():
            values.append(value)

    if values:
        parameters[LEGACY_HTTP_EXTENSION_HEADER] = ','.join(values)
