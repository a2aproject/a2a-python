"""Options shared by the outbound APIs."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from collections.abc import Callable

    import httpx

    from a2a.client import ClientCallInterceptor
    from a2a.types import AgentCard


DEFAULT_TIMEOUT = 600.0
"""Default per-request timeout in seconds."""


@dataclass
class A2AClientConfig:
    """How to reach a remote A2A agent."""

    httpx_client: httpx.AsyncClient | None = None
    """HTTP client for every request, e.g. with credentials in its headers.
    The caller owns it and closes it. Without one, a client is made per call."""

    timeout: float | None = DEFAULT_TIMEOUT
    """Seconds to wait for the remote agent to finish one request. On expiry
    the remote task is canceled and the call fails. Set to None to disable."""

    streaming: bool = True
    """Stream the remote task's progress and reply, if the agent supports it."""

    signature_verifier: Callable[[AgentCard], None] | None = None
    """Optional verifier passed to `A2ACardResolver.get_agent_card`."""

    interceptors: list[ClientCallInterceptor] | None = None
    """Optional `a2a-sdk` interceptors passed to `ClientFactory.create`."""
