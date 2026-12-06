"""Client-side authentication components for the A2A Python SDK."""

from a2a.client.auth.credentials import (
    CredentialService,
    InMemoryContextCredentialStore,
)
from a2a.client.auth.plugin import AuthPlugin


__all__ = [
    'AuthPlugin',
    'CredentialService',
    'InMemoryContextCredentialStore',
]
