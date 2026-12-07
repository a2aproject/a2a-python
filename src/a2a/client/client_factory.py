from __future__ import annotations

import logging

from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any, NamedTuple

import httpx2

from packaging.version import InvalidVersion

from a2a.client.base_client import BaseClient
from a2a.client.card_resolver import A2ACardResolver
from a2a.client.client import Client, ClientConfig
from a2a.client.transports.base import ClientTransport
from a2a.client.transports.jsonrpc import JsonRpcTransport
from a2a.client.transports.rest import RestTransport
from a2a.client.transports.tenant_decorator import TenantTransportDecorator
from a2a.compat.v0_3.versions import is_legacy_version
from a2a.plugins.manager import PluginManager  # noqa: TC001
from a2a.types.a2a_pb2 import (
    AgentCapabilities,
    AgentCard,
    AgentInterface,
)
from a2a.utils.constants import (
    A2A_AGENT_CARD_MEDIA_TYPE,
    PROTOCOL_VERSION_0_3,
    PROTOCOL_VERSION_CURRENT,
    TransportProtocol,
)
from a2a.utils.versions import major_minor


if TYPE_CHECKING:
    from a2a.utils._httpx_compat import AsyncClient


try:
    from a2a.client.transports.grpc import GrpcTransport
except ImportError:
    GrpcTransport = None  # type: ignore # pyright: ignore


try:
    from a2a.compat.v0_3.grpc_transport import CompatGrpcTransport
except ImportError:
    CompatGrpcTransport = None  # type: ignore # pyright: ignore

logger = logging.getLogger(__name__)

_AGENT_CARD_ACCEPT = f'{A2A_AGENT_CARD_MEDIA_TYPE}, application/json;q=0.9'


TransportProducer = Callable[
    [AgentCard, str, ClientConfig],
    ClientTransport,
]


class _Candidate(NamedTuple):
    """An interface the client can talk to."""

    interface: AgentInterface
    binding_rank: int
    minor: int
    request_version: str

    @staticmethod
    def prefer(current: _Candidate | None, candidate: _Candidate) -> _Candidate:
        """Keeps the earlier candidate unless the new one has a better binding."""
        if current is None or candidate.binding_rank < current.binding_rank:
            return candidate
        return current

    @staticmethod
    def prefer_newer(
        current: _Candidate | None, candidate: _Candidate
    ) -> _Candidate:
        """Keeps the higher minor, then the better binding."""
        if current is None or candidate.minor > current.minor:
            return candidate
        if candidate.minor == current.minor:
            return _Candidate.prefer(current, candidate)
        return current


class ClientFactory:
    """Factory for creating clients that communicate with A2A agents.

    The factory is configured with a `ClientConfig` and optionally custom
    transport producers registered via `register`. Example usage:

        factory = ClientFactory(config)
        # Optionally register custom transport implementations
        factory.register('my_custom_transport', custom_transport_producer)
        # Create a client from an AgentCard
        client = factory.create(card)
        # Or resolve an AgentCard from a URL and create a client
        client = await factory.create_from_url('https://example.com')

    The client can be used consistently regardless of the transport. This
    aligns the client configuration with the server's capabilities.

    Each created client gets its own `httpx2.AsyncClient` and closes it on
    `close()`, unless `ClientConfig.httpx_client` is set.
    """

    def __init__(
        self,
        config: ClientConfig | None = None,
    ):
        config = config or ClientConfig()

        self._config = config
        self._registry: dict[str, TransportProducer] = {}
        self._register_defaults(config.supported_protocol_bindings)

    def _resolve_http_client(self) -> tuple[AsyncClient, bool]:
        """Returns an HTTP client and whether it is shared across clients."""
        if self._config.httpx_client:
            return self._config.httpx_client, True
        return httpx2.AsyncClient(), False

    def _register_defaults(self, supported: list[str]) -> None:
        # Empty support list implies JSON-RPC only.

        if TransportProtocol.JSONRPC in supported or not supported:

            def jsonrpc_transport_producer(
                card: AgentCard,
                url: str,
                config: ClientConfig,
            ) -> ClientTransport:
                version = ClientFactory._negotiate_protocol_version(
                    card, TransportProtocol.JSONRPC, url
                )

                httpx_client, is_shared_httpx = self._resolve_http_client()

                if is_legacy_version(version):
                    from a2a.compat.v0_3.jsonrpc_transport import (  # noqa: PLC0415
                        CompatJsonRpcTransport,
                    )

                    return CompatJsonRpcTransport(
                        httpx_client,
                        card,
                        url,
                        is_shared_httpx=is_shared_httpx,
                    )

                return JsonRpcTransport(
                    httpx_client,
                    card,
                    url,
                    is_shared_httpx=is_shared_httpx,
                    protocol_version=version,
                )

            self.register(
                TransportProtocol.JSONRPC,
                jsonrpc_transport_producer,
            )
        if TransportProtocol.HTTP_JSON in supported:

            def rest_transport_producer(
                card: AgentCard,
                url: str,
                config: ClientConfig,
            ) -> ClientTransport:
                version = ClientFactory._negotiate_protocol_version(
                    card, TransportProtocol.HTTP_JSON, url
                )

                httpx_client, is_shared_httpx = self._resolve_http_client()

                if is_legacy_version(version):
                    from a2a.compat.v0_3.rest_transport import (  # noqa: PLC0415
                        CompatRestTransport,
                    )

                    return CompatRestTransport(
                        httpx_client,
                        card,
                        url,
                        is_shared_httpx=is_shared_httpx,
                    )

                return RestTransport(
                    httpx_client,
                    card,
                    url,
                    is_shared_httpx=is_shared_httpx,
                    protocol_version=version,
                )

            self.register(
                TransportProtocol.HTTP_JSON,
                rest_transport_producer,
            )
        if TransportProtocol.GRPC in supported:
            if GrpcTransport is None:
                raise ImportError(
                    'To use GrpcClient, its dependencies must be installed. '
                    'You can install them with \'pip install "a2a-sdk[grpc]"\''
                )

            _grpc_transport = GrpcTransport

            def grpc_transport_producer(
                card: AgentCard,
                url: str,
                config: ClientConfig,
            ) -> ClientTransport:
                version = ClientFactory._negotiate_protocol_version(
                    card, TransportProtocol.GRPC, url
                )

                if (
                    is_legacy_version(version)
                    and CompatGrpcTransport is not None
                ):
                    return CompatGrpcTransport.create(card, url, config)

                return _grpc_transport.create(
                    card, url, config, protocol_version=version
                )

            self.register(
                TransportProtocol.GRPC,
                grpc_transport_producer,
            )

    @staticmethod
    def _find_best_interface(
        interfaces: list[AgentInterface],
        protocol_bindings: Sequence[str],
        use_client_preference: bool = False,
        url: str | None = None,
    ) -> tuple[AgentInterface, str] | None:
        """Selects an interface and the protocol version to request from it.

        Algorithm:
        1. Filter to supported `protocol_bindings` (and matching `url`, if set).
           Skip invalid versions and unsupported `server.major` (e.g. 2.0).
        2. Track the best candidate in four fallback tiers (first non-empty wins):
           - `serves_client`: `server.major == client.major` and
             `server.minor >= client.minor` -> send client version.
           - `older_minor`: `server.major == client.major` and
             `server.minor < client.minor` -> send
             `{server.major}.{server.minor}` (highest `server.minor` wins).
           - `legacy`: 0.3 -> send `0.3` (compat transport).
           - `unversioned`: empty `protocol_version` -> send client version.
        3. Break ties by `protocol_bindings` order if `use_client_preference`,
           else card order.
        4. Return `(interface, request_version)`, or `None` if nothing matched.
        """
        client_major, client_minor = major_minor(PROTOCOL_VERSION_CURRENT)
        serves_client = None
        older_minor = None
        legacy = None
        unversioned = None

        for interface in interfaces:
            if interface.protocol_binding not in protocol_bindings or (
                url is not None and interface.url != url
            ):
                continue
            binding_rank = (
                protocol_bindings.index(interface.protocol_binding)
                if use_client_preference
                else 0
            )

            if not interface.protocol_version:
                unversioned = _Candidate.prefer(
                    unversioned,
                    _Candidate(
                        interface, binding_rank, 0, PROTOCOL_VERSION_CURRENT
                    ),
                )
                continue
            try:
                major, minor = major_minor(interface.protocol_version)
            except InvalidVersion:
                continue

            if major == client_major and minor >= client_minor:
                serves_client = _Candidate.prefer(
                    serves_client,
                    _Candidate(
                        interface, binding_rank, minor, PROTOCOL_VERSION_CURRENT
                    ),
                )
            elif major == client_major:
                older_minor = _Candidate.prefer_newer(
                    older_minor,
                    _Candidate(
                        interface, binding_rank, minor, f'{major}.{minor}'
                    ),
                )
            elif (major, minor) == major_minor(PROTOCOL_VERSION_0_3):
                legacy = _Candidate.prefer(
                    legacy,
                    _Candidate(
                        interface, binding_rank, minor, PROTOCOL_VERSION_0_3
                    ),
                )

        best = serves_client or older_minor or legacy or unversioned
        return (best.interface, best.request_version) if best else None

    @staticmethod
    def _negotiate_protocol_version(
        card: AgentCard, protocol_binding: str, url: str
    ) -> str:
        """Returns the protocol version `create()` chose for the interface at `url`.

        Re-runs `_find_best_interface` on the interfaces at that URL, so a
        producer gets the version without changing the `TransportProducer`
        signature.
        """
        selected = ClientFactory._find_best_interface(
            list(card.supported_interfaces), [protocol_binding], url=url
        )
        return selected[1] if selected else PROTOCOL_VERSION_CURRENT

    async def create_from_url(
        self,
        url: str,
        *,
        plugins: PluginManager | None = None,
        relative_card_path: str | None = None,
        resolver_http_kwargs: dict[str, Any] | None = None,
        signature_verifier: Callable[[AgentCard], None] | None = None,
    ) -> Client:
        """Create a `Client` by resolving an `AgentCard` from a URL.

        Resolves the agent card from the given URL, then creates a client
        via `create`. The card is fetched with `ClientConfig.httpx_client`
        when one is set, otherwise with a temporary client.

        If the agent card is already available, use `create` directly
        instead.

        Args:
          url: The base URL of the agent. The agent card will be fetched
            from `<url>/.well-known/agent-card.json` by default.
          plugins: Optional plugin manager whose client hooks run for every
            call. Defaults to the global manager (`a2a.plugins.get_global()`)
            at construction time. Passing a manager overrides the global
            manager (pass an empty `PluginManager()` to opt out); to layer on
            top of global plugins, pass
            ``a2a.plugins.sequential(a2a.plugins.get_global(), ...)``.
          relative_card_path: The relative path when resolving the agent
            card. See `A2ACardResolver.get_agent_card` for details.
          resolver_http_kwargs: Dictionary of arguments to provide to the
            httpx client when resolving the agent card.
          signature_verifier: A callable used to verify the agent card's
            signatures.

        Returns:
          A `Client` object.
        """
        httpx_client, is_shared_httpx = self._resolve_http_client()
        if not is_shared_httpx:
            httpx_client.headers['Accept'] = _AGENT_CARD_ACCEPT
        try:
            resolver = A2ACardResolver(httpx_client, url)
            card = await resolver.get_agent_card(
                relative_card_path=relative_card_path,
                http_kwargs=resolver_http_kwargs,
                signature_verifier=signature_verifier,
            )
        finally:
            if not is_shared_httpx:
                await httpx_client.aclose()
        return self.create(card, plugins=plugins)

    def register(self, label: str, generator: TransportProducer) -> None:
        """Register a new transport producer for a given transport label."""
        self._registry[label] = generator

    def create(
        self,
        card: AgentCard,
        *,
        plugins: PluginManager | None = None,
    ) -> Client:
        """Create a new `Client` for the provided `AgentCard`.

        Args:
          card: An `AgentCard` defining the characteristics of the agent.
          plugins: Optional plugin manager whose client hooks run for every
            call. Defaults to the global manager (`a2a.plugins.get_global()`)
            at construction time. Passing a manager overrides the global
            manager (pass an empty `PluginManager()` to opt out); to layer on
            top of global plugins, pass
            ``a2a.plugins.sequential(a2a.plugins.get_global(), ...)``.

        Returns:
          A `Client` object.

        Raises:
          If there is no valid matching of the client configuration with the
          server configuration, a `ValueError` is raised.
        """
        client_set = self._config.supported_protocol_bindings or [
            TransportProtocol.JSONRPC
        ]
        selected = ClientFactory._find_best_interface(
            list(card.supported_interfaces),
            client_set,
            use_client_preference=self._config.use_client_preference,
        )
        if not selected:
            raise ValueError('no compatible transports found.')
        selected_interface, protocol_version = selected
        transport_protocol = selected_interface.protocol_binding
        if transport_protocol not in self._registry:
            raise ValueError(f'no client available for {transport_protocol}')

        transport = self._registry[transport_protocol](
            card, selected_interface.url, self._config
        )

        if selected_interface.tenant:
            transport = TenantTransportDecorator(
                transport, selected_interface.tenant
            )

        return BaseClient(
            card,
            self._config,
            transport,
            interface=selected_interface,
            plugins=plugins,
            protocol_version=protocol_version,
        )


async def create_client(  # noqa: PLR0913
    agent: str | AgentCard,
    client_config: ClientConfig | None = None,
    *,
    plugins: PluginManager | None = None,
    relative_card_path: str | None = None,
    resolver_http_kwargs: dict[str, Any] | None = None,
    signature_verifier: Callable[[AgentCard], None] | None = None,
) -> Client:
    """Create a `Client` for an agent from a URL or `AgentCard`.

    Convenience function that constructs a `ClientFactory` internally.
    For reusing a factory across multiple agents or registering custom
    transports, use `ClientFactory` directly instead.

    Args:
      agent: The base URL of the agent, or an `AgentCard` to use
        directly.
      client_config: Optional `ClientConfig`. A default config is
        created if not provided.
      plugins: Optional plugin manager whose client hooks run for every
        call. Defaults to the global manager (`a2a.plugins.get_global()`).
        Passing a manager overrides the global manager; to layer on top
        of global plugins, pass
        ``a2a.plugins.sequential(a2a.plugins.get_global(), ...)``.
      relative_card_path: The relative path when resolving the agent
        card. Only used when `agent` is a URL.
      resolver_http_kwargs: Dictionary of arguments to provide to the
        httpx client when resolving the agent card.
      signature_verifier: A callable used to verify the agent card's
        signatures.

    Returns:
      A `Client` object.
    """
    factory = ClientFactory(client_config)
    if isinstance(agent, str):
        return await factory.create_from_url(
            agent,
            plugins=plugins,
            relative_card_path=relative_card_path,
            resolver_http_kwargs=resolver_http_kwargs,
            signature_verifier=signature_verifier,
        )
    return factory.create(agent, plugins=plugins)


def minimal_agent_card(
    url: str, transports: list[str] | None = None
) -> AgentCard:
    """Generates a minimal card to simplify bootstrapping client creation.

    This minimal card is not viable itself to interact with the remote agent.
    Instead this is a shorthand way to take a known url and transport option
    and interact with the get card endpoint of the agent server to get the
    correct agent card. This pattern is necessary for gRPC based card access
    as typically these servers won't expose a well known path card.
    """
    if transports is None:
        transports = []
    return AgentCard(
        supported_interfaces=[
            AgentInterface(protocol_binding=t, url=url) for t in transports
        ],
        capabilities=AgentCapabilities(extended_agent_card=True),
        default_input_modes=[],
        default_output_modes=[],
        description='',
        skills=[],
        version='',
        name='',
    )
