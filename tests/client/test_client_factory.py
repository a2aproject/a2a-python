"""Tests for the ClientFactory."""

import typing

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from a2a import plugins
from a2a.client import ClientConfig, ClientFactory, create_client
from a2a.client.client_factory import TransportProducer
from a2a.client.errors import A2AClientError
from a2a.client.transports import (
    JsonRpcTransport,
    RestTransport,
)
from a2a.client.transports.base import ClientTransport
from a2a.client.transports.tenant_decorator import TenantTransportDecorator
from a2a.types.a2a_pb2 import (
    AgentCapabilities,
    AgentCard,
    AgentInterface,
    GetTaskRequest,
    Task,
)
from a2a.utils._httpx_compat import httpx_lib
from a2a.utils.constants import (
    TransportProtocol,
)


pytestmark = pytest.mark.httpx2


@pytest.fixture
def base_agent_card() -> AgentCard:
    """Provides a base AgentCard for tests."""
    return AgentCard(
        name='Test Agent',
        description='An agent for testing.',
        supported_interfaces=[
            AgentInterface(
                protocol_binding=TransportProtocol.JSONRPC,
                url='http://primary-url.com',
            )
        ],
        version='1.0.0',
        capabilities=AgentCapabilities(),
        skills=[],
        default_input_modes=[],
        default_output_modes=[],
    )


def test_client_factory_selects_preferred_transport(base_agent_card: AgentCard):
    """Verify that the factory selects the preferred transport by default."""
    config = ClientConfig(
        httpx_client=httpx_lib.AsyncClient(),
        supported_protocol_bindings=[
            TransportProtocol.JSONRPC,
            TransportProtocol.HTTP_JSON,
        ],
    )
    factory = ClientFactory(config)
    client = factory.create(base_agent_card)

    assert isinstance(client._transport, JsonRpcTransport)  # type: ignore[attr-defined]
    assert client._transport.url == 'http://primary-url.com'  # type: ignore[attr-defined]


def test_client_factory_selects_secondary_transport_url(
    base_agent_card: AgentCard,
):
    """Verify that the factory selects the correct URL for a secondary transport."""
    base_agent_card.supported_interfaces.append(
        AgentInterface(
            protocol_binding=TransportProtocol.HTTP_JSON,
            url='http://secondary-url.com',
        )
    )
    # Client prefers REST, which is available as a secondary transport
    config = ClientConfig(
        httpx_client=httpx_lib.AsyncClient(),
        supported_protocol_bindings=[
            TransportProtocol.HTTP_JSON,
            TransportProtocol.JSONRPC,
        ],
        use_client_preference=True,
    )
    factory = ClientFactory(config)
    client = factory.create(base_agent_card)

    assert isinstance(client._transport, RestTransport)  # type: ignore[attr-defined]
    assert client._transport.url == 'http://secondary-url.com'  # type: ignore[attr-defined]
    assert client._interface.url == 'http://secondary-url.com'  # type: ignore[attr-defined]


def test_client_factory_server_preference(base_agent_card: AgentCard):
    """Verify that the factory respects server transport preference."""
    # Server lists REST first, which implies preference
    base_agent_card.supported_interfaces.insert(
        0,
        AgentInterface(
            protocol_binding=TransportProtocol.HTTP_JSON,
            url='http://primary-url.com',
        ),
    )
    base_agent_card.supported_interfaces.append(
        AgentInterface(
            protocol_binding=TransportProtocol.JSONRPC,
            url='http://secondary-url.com',
        )
    )
    # Client supports both, but server prefers REST
    config = ClientConfig(
        httpx_client=httpx_lib.AsyncClient(),
        supported_protocol_bindings=[
            TransportProtocol.JSONRPC,
            TransportProtocol.HTTP_JSON,
        ],
    )
    factory = ClientFactory(config)
    client = factory.create(base_agent_card)

    assert isinstance(client._transport, RestTransport)  # type: ignore[attr-defined]
    assert client._transport.url == 'http://primary-url.com'  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_client_factory_skips_incompatible_server_preference(
    base_agent_card: AgentCard,
) -> None:
    base_agent_card.supported_interfaces[
        0
    ].protocol_binding = TransportProtocol.HTTP_JSON
    base_agent_card.supported_interfaces[0].protocol_version = '1.0'
    base_agent_card.supported_interfaces.insert(
        0,
        AgentInterface(
            protocol_binding=TransportProtocol.JSONRPC,
            protocol_version='0.2',
            url='http://legacy-url.com',
        ),
    )

    async with httpx_lib.AsyncClient() as httpx_client:
        config = ClientConfig(
            httpx_client=httpx_client,
            supported_protocol_bindings=[
                TransportProtocol.HTTP_JSON,
                TransportProtocol.JSONRPC,
            ],
        )
        client = ClientFactory(config).create(base_agent_card)

        assert isinstance(client._transport, RestTransport)  # type: ignore[attr-defined]
        assert client._transport.url == 'http://primary-url.com'  # type: ignore[attr-defined]


def _iface(
    binding: str = TransportProtocol.JSONRPC,
    version: str = '',
    url: str = 'http://a.com',
) -> AgentInterface:
    return AgentInterface(
        protocol_binding=binding, protocol_version=version, url=url
    )


@pytest.mark.parametrize(
    ('versions', 'expected_index', 'expected_version'),
    [
        (['1.0'], 0, '1.0'),
        (['1.0', '1.1'], 1, '1.1'),
        (['1.1', '1.0'], 0, '1.1'),
        (['1.2'], 0, '1.1'),
        (['1.0.0'], 0, '1.0'),
        (['0.3', '1.0'], 1, '1.0'),
        (['0.3'], 0, '0.3'),
        (['2.0'], None, None),
        (['2.0', '1.0'], 1, '1.0'),
        (['garbage', '1.0'], 1, '1.0'),
        ([''], 0, '1.1'),
        (['', '0.3'], 1, '0.3'),
        (['1.0', '1.0'], 0, '1.0'),
        ([], None, None),
        (['0.4'], None, None),
        (['1.2', '1.1'], 0, '1.1'),
    ],
    ids=[
        'only_1_0',
        '1_0_then_1_1',
        '1_1_then_1_0',
        'newer_minor_than_client',
        'patch_ignored',
        'legacy_loses_to_1_0',
        'legacy_only',
        'other_major_only',
        'other_major_skipped',
        'invalid_skipped',
        'unversioned',
        'legacy_beats_unversioned',
        'tie_first_wins',
        'no_interfaces',
        'other_0_x_minor_skipped',
        'serves_client_tie_first_wins',
    ],
)
def test_find_best_interface_version_tiers(
    versions: list[str],
    expected_index: int | None,
    expected_version: str | None,
) -> None:
    """Verify interface selection and the version sent for each version mix."""
    interfaces = [
        _iface(version=v, url=f'http://url-{i}.com')
        for i, v in enumerate(versions)
    ]

    selected = ClientFactory._find_best_interface(
        interfaces, [TransportProtocol.JSONRPC]
    )

    if expected_index is None:
        assert selected is None
    else:
        assert selected is not None
        assert selected[0].url == f'http://url-{expected_index}.com'
        assert selected[1] == expected_version


@pytest.mark.parametrize(
    ('interfaces', 'bindings', 'use_client_preference', 'expected'),
    [
        (
            [
                _iface(TransportProtocol.JSONRPC, '1.1', 'http://j.com'),
                _iface(TransportProtocol.GRPC, '1.1', 'http://g.com'),
            ],
            [TransportProtocol.GRPC, TransportProtocol.JSONRPC],
            False,
            ('http://j.com', '1.1'),
        ),
        (
            [
                _iface(TransportProtocol.JSONRPC, '1.1', 'http://j.com'),
                _iface(TransportProtocol.GRPC, '1.1', 'http://g.com'),
            ],
            [TransportProtocol.GRPC, TransportProtocol.JSONRPC],
            True,
            ('http://g.com', '1.1'),
        ),
        (
            [
                _iface(TransportProtocol.JSONRPC, '0.3', 'http://j.com'),
                _iface(TransportProtocol.GRPC, '1.0', 'http://g.com'),
            ],
            [TransportProtocol.JSONRPC, TransportProtocol.GRPC],
            True,
            ('http://g.com', '1.0'),
        ),
        (
            [
                _iface(TransportProtocol.JSONRPC, '1.0', 'http://j.com'),
                _iface(TransportProtocol.GRPC, '1.0', 'http://g.com'),
            ],
            [TransportProtocol.GRPC, TransportProtocol.JSONRPC],
            True,
            ('http://g.com', '1.0'),
        ),
        (
            [_iface(TransportProtocol.HTTP_JSON, '1.1', 'http://r.com')],
            [TransportProtocol.JSONRPC],
            False,
            None,
        ),
    ],
    ids=[
        'server_order_without_preference',
        'client_order_with_preference',
        'version_tier_beats_client_preference',
        'client_order_breaks_same_tier_tie',
        'unsupported_binding',
    ],
)
def test_find_best_interface_binding_preference(
    interfaces: list[AgentInterface],
    bindings: list[str],
    use_client_preference: bool,
    expected: tuple[str, str] | None,
) -> None:
    """Verify bindings only break ties within the same version tier."""
    selected = ClientFactory._find_best_interface(
        interfaces, bindings, use_client_preference=use_client_preference
    )

    if expected is None:
        assert selected is None
    else:
        assert selected is not None
        assert (selected[0].url, selected[1]) == expected


def test_find_best_interface_url_filter() -> None:
    """Verify the url argument restricts candidates to that url."""
    interfaces = [
        _iface(version='1.1', url='http://new.com'),
        _iface(version='1.0', url='http://old.com'),
    ]

    selected = ClientFactory._find_best_interface(
        interfaces, [TransportProtocol.JSONRPC], url='http://old.com'
    )
    missing = ClientFactory._find_best_interface(
        interfaces, [TransportProtocol.JSONRPC], url='http://other.com'
    )

    assert selected is not None
    assert (selected[0].url, selected[1]) == ('http://old.com', '1.0')
    assert missing is None


@pytest.mark.parametrize(
    ('interfaces', 'transport_type', 'expected_version'),
    [
        ([_iface(version='1.0')], JsonRpcTransport, '1.0'),
        (
            [_iface(version='0.3'), _iface(version='1.0')],
            JsonRpcTransport,
            '1.0',
        ),
        (
            [_iface(TransportProtocol.HTTP_JSON, '1.1')],
            RestTransport,
            '1.1',
        ),
    ],
    ids=['1_0', 'legacy_and_1_0_same_url', 'rest_1_1'],
)
def test_client_factory_create_passes_negotiated_version(
    base_agent_card: AgentCard,
    interfaces: list[AgentInterface],
    transport_type: type,
    expected_version: str,
) -> None:
    """Verify create() builds the transport with the negotiated version."""
    del base_agent_card.supported_interfaces[:]
    base_agent_card.supported_interfaces.extend(interfaces)
    config = ClientConfig(
        httpx_client=httpx_lib.AsyncClient(),
        supported_protocol_bindings=[
            TransportProtocol.JSONRPC,
            TransportProtocol.HTTP_JSON,
        ],
    )

    client = ClientFactory(config).create(base_agent_card)

    assert type(client._transport) is transport_type  # type: ignore[attr-defined]
    assert client._transport.protocol_version == expected_version  # type: ignore[attr-defined]
    assert client._feature_guard._protocol_version == expected_version  # type: ignore[attr-defined]


def test_client_factory_create_legacy_card_uses_compat_transport(
    base_agent_card: AgentCard,
) -> None:
    """Verify a 0.3-only card yields the compat JSON-RPC transport."""
    from a2a.compat.v0_3.jsonrpc_transport import CompatJsonRpcTransport

    base_agent_card.supported_interfaces[0].protocol_version = '0.3'
    config = ClientConfig(httpx_client=httpx_lib.AsyncClient())

    client = ClientFactory(config).create(base_agent_card)

    assert isinstance(client._transport, CompatJsonRpcTransport)  # type: ignore[attr-defined]
    assert client._feature_guard._protocol_version == '0.3'  # type: ignore[attr-defined]


def test_client_factory_legacy_rest_card_uses_compat_transport() -> None:
    """Verify a 0.3-only REST card yields the compat REST transport."""
    from a2a.compat.v0_3.rest_transport import CompatRestTransport

    card = AgentCard(
        supported_interfaces=[
            _iface(TransportProtocol.HTTP_JSON, '0.3', 'http://rest.com')
        ]
    )
    config = ClientConfig(
        httpx_client=httpx_lib.AsyncClient(),
        supported_protocol_bindings=[TransportProtocol.HTTP_JSON],
    )

    client = ClientFactory(config).create(card)

    assert isinstance(client._transport, CompatRestTransport)  # type: ignore[attr-defined]


def test_client_factory_reused_across_cards_keeps_versions_apart() -> None:
    """Verify one factory gives each card its own negotiated version."""
    factory = ClientFactory(ClientConfig(httpx_client=httpx_lib.AsyncClient()))
    card_1_0 = AgentCard(supported_interfaces=[_iface(version='1.0')])
    card_1_1 = AgentCard(supported_interfaces=[_iface(version='1.1')])

    client_1_0 = factory.create(card_1_0)
    client_1_1 = factory.create(card_1_1)

    assert client_1_0._transport.protocol_version == '1.0'  # type: ignore[attr-defined]
    assert client_1_1._transport.protocol_version == '1.1'  # type: ignore[attr-defined]


def test_find_best_interface_older_minor_prefers_highest() -> None:
    """Verify the closest older minor wins when the client is ahead."""
    interfaces = [
        _iface(version='1.0', url='u0'),
        _iface(version='1.1', url='u1'),
    ]

    with patch('a2a.client.client_factory.PROTOCOL_VERSION_CURRENT', '1.2'):
        selected = ClientFactory._find_best_interface(
            interfaces, [TransportProtocol.JSONRPC]
        )

    assert selected is not None
    assert (selected[0].url, selected[1]) == ('u1', '1.1')


@pytest.mark.asyncio
async def test_client_factory_does_not_edit_shared_httpx_client_headers(
    base_agent_card: AgentCard,
) -> None:
    """Verify the factory never writes A2A-Version on a shared httpx client."""
    base_agent_card.supported_interfaces[0].protocol_version = '1.0'
    async with httpx_lib.AsyncClient() as shared:
        ClientFactory(ClientConfig(httpx_client=shared)).create(base_agent_card)

        assert 'a2a-version' not in shared.headers


def test_client_factory_custom_producer_called_with_three_args(
    base_agent_card: AgentCard,
) -> None:
    """Verify registered producers keep the (card, url, config) signature."""
    producer = MagicMock(return_value=MagicMock(spec=ClientTransport))
    base_agent_card.supported_interfaces.insert(
        0,
        AgentInterface(
            protocol_binding='custom',
            protocol_version='1.0',
            url='custom://foo',
        ),
    )
    config = ClientConfig(supported_protocol_bindings=['custom'])
    factory = ClientFactory(config)
    factory.register('custom', producer)

    factory.create(base_agent_card)

    producer.assert_called_once_with(base_agent_card, 'custom://foo', config)


def test_client_factory_no_compatible_transport(base_agent_card: AgentCard):
    """Verify that the factory raises an error if no compatible transport is found."""
    config = ClientConfig(
        httpx_client=httpx_lib.AsyncClient(),
        supported_protocol_bindings=['UNKNOWN_PROTOCOL'],
    )
    factory = ClientFactory(config)
    with pytest.raises(ValueError, match='no compatible transports found'):
        factory.create(base_agent_card)


def test_client_factory_create_with_default_config(
    base_agent_card: AgentCard,
):
    """Verify that create works correctly with a default ClientConfig."""
    factory = ClientFactory()
    client = factory.create(base_agent_card)
    assert isinstance(client._transport, JsonRpcTransport)  # type: ignore[attr-defined]
    assert client._transport.url == 'http://primary-url.com'  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_client_factory_create_from_url(base_agent_card: AgentCard):
    """Verify that create_from_url resolves the card and creates a client."""
    with patch('a2a.client.client_factory.A2ACardResolver') as mock_resolver:
        mock_resolver.return_value.get_agent_card = AsyncMock(
            return_value=base_agent_card
        )

        agent_url = 'http://example.com'
        factory = ClientFactory()
        client = await factory.create_from_url(agent_url)

        mock_resolver.assert_called_once()
        assert mock_resolver.call_args[0][1] == agent_url
        assert mock_resolver.call_args[0][0].headers['accept'] == (
            'application/a2a-agent-card+json, application/json;q=0.9'
        )
        mock_resolver.return_value.get_agent_card.assert_awaited_once()

        assert isinstance(client._transport, JsonRpcTransport)  # type: ignore[attr-defined]
        assert client._transport.url == 'http://primary-url.com'  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_client_factory_create_from_url_uses_factory_httpx_client(
    base_agent_card: AgentCard,
):
    """Verify create_from_url uses the factory's configured httpx client."""
    with patch('a2a.client.client_factory.A2ACardResolver') as mock_resolver:
        mock_resolver.return_value.get_agent_card = AsyncMock(
            return_value=base_agent_card
        )

        agent_url = 'http://example.com'
        mock_httpx_client = httpx_lib.AsyncClient()
        config = ClientConfig(httpx_client=mock_httpx_client)

        factory = ClientFactory(config)
        client = await factory.create_from_url(agent_url)

        mock_resolver.assert_called_once_with(mock_httpx_client, agent_url)
        assert mock_httpx_client.headers['accept'] == '*/*'
        mock_resolver.return_value.get_agent_card.assert_awaited_once()

        assert isinstance(client._transport, JsonRpcTransport)  # type: ignore[attr-defined]
        assert client._transport.url == 'http://primary-url.com'  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_client_factory_create_from_url_passes_resolver_args(
    base_agent_card: AgentCard,
):
    """Verify create_from_url passes resolver arguments correctly."""
    with patch('a2a.client.client_factory.A2ACardResolver') as mock_resolver:
        mock_resolver.return_value.get_agent_card = AsyncMock(
            return_value=base_agent_card
        )

        agent_url = 'http://example.com'
        relative_path = '/extendedAgentCard'
        http_kwargs = {'headers': {'X-Test': 'true'}}

        config = ClientConfig(httpx_client=httpx_lib.AsyncClient())
        factory = ClientFactory(config)

        await factory.create_from_url(
            agent_url,
            relative_card_path=relative_path,
            resolver_http_kwargs=http_kwargs,
        )

        mock_resolver.return_value.get_agent_card.assert_awaited_once_with(
            relative_card_path=relative_path,
            http_kwargs=http_kwargs,
            signature_verifier=None,
        )


@pytest.mark.asyncio
async def test_client_factory_create_from_url_with_default_config(
    base_agent_card: AgentCard,
):
    """Verify create_from_url works with a default ClientConfig."""
    with patch('a2a.client.client_factory.A2ACardResolver') as mock_resolver:
        mock_resolver.return_value.get_agent_card = AsyncMock(
            return_value=base_agent_card
        )

        agent_url = 'http://example.com'
        relative_path = '/extendedAgentCard'
        http_kwargs = {'headers': {'X-Test': 'true'}}

        factory = ClientFactory()

        await factory.create_from_url(
            agent_url,
            relative_card_path=relative_path,
            resolver_http_kwargs=http_kwargs,
        )

        # Factory always creates an httpx client, so resolver gets it
        mock_resolver.assert_called_once()
        mock_resolver.return_value.get_agent_card.assert_awaited_once_with(
            relative_card_path=relative_path,
            http_kwargs=http_kwargs,
            signature_verifier=None,
        )


def test_client_factory_register_and_create_custom_transport(
    base_agent_card: AgentCard,
):
    """Verify that register() + create() uses custom transports."""

    class CustomTransport:
        pass

    def custom_transport_producer(
        *args: typing.Any, **kwargs: typing.Any
    ) -> CustomTransport:
        return CustomTransport()

    base_agent_card.supported_interfaces.insert(
        0,
        AgentInterface(protocol_binding='custom', url='custom://foo'),
    )

    config = ClientConfig(supported_protocol_bindings=['custom'])
    factory = ClientFactory(config)
    factory.register(
        'custom',
        typing.cast(TransportProducer, custom_transport_producer),
    )

    client = factory.create(base_agent_card)
    assert isinstance(client._transport, CustomTransport)  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_client_factory_create_from_url_uses_registered_transports(
    base_agent_card: AgentCard,
):
    """Verify that create_from_url() respects custom transports from register()."""

    class CustomTransport:
        pass

    def custom_transport_producer(
        *args: typing.Any, **kwargs: typing.Any
    ) -> CustomTransport:
        return CustomTransport()

    base_agent_card.supported_interfaces.insert(
        0,
        AgentInterface(protocol_binding='custom', url='custom://foo'),
    )

    with patch('a2a.client.client_factory.A2ACardResolver') as mock_resolver:
        mock_resolver.return_value.get_agent_card = AsyncMock(
            return_value=base_agent_card
        )

        config = ClientConfig(supported_protocol_bindings=['custom'])
        factory = ClientFactory(config)
        factory.register(
            'custom',
            typing.cast(TransportProducer, custom_transport_producer),
        )

        client = await factory.create_from_url('http://example.com')
        assert isinstance(client._transport, CustomTransport)  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_client_factory_create_with_plugins(
    base_agent_card: AgentCard,
):
    """Verify plugins= is passed through on create, create_from_url, and create_client."""
    manager = plugins.sequential(plugins.ClientPlugin())

    with patch('a2a.client.client_factory.BaseClient') as mock_base_client:
        factory = ClientFactory()
        factory.create(base_agent_card, plugins=manager)
        mock_base_client.assert_called_once()
        assert mock_base_client.call_args.kwargs['plugins'] is manager

    with (
        patch('a2a.client.client_factory.A2ACardResolver') as mock_resolver,
        patch('a2a.client.client_factory.BaseClient') as mock_base_client,
    ):
        mock_resolver.return_value.get_agent_card = AsyncMock(
            return_value=base_agent_card
        )
        factory = ClientFactory()
        await factory.create_from_url('http://example.com', plugins=manager)
        mock_base_client.assert_called_once()
        assert mock_base_client.call_args.kwargs['plugins'] is manager

    with (
        patch('a2a.client.client_factory.A2ACardResolver') as mock_resolver,
        patch('a2a.client.client_factory.BaseClient') as mock_base_client,
    ):
        mock_resolver.return_value.get_agent_card = AsyncMock(
            return_value=base_agent_card
        )
        await create_client(base_agent_card, plugins=manager)
        assert mock_base_client.call_args.kwargs['plugins'] is manager

        mock_base_client.reset_mock()
        await create_client('http://example.com', plugins=manager)
        assert mock_base_client.call_args.kwargs['plugins'] is manager


@pytest.mark.asyncio
async def test_client_factory_plugins_are_keyword_only(
    base_agent_card: AgentCard,
):
    """Verify positional arguments after card/url/client_config raise TypeError."""
    manager = plugins.sequential(plugins.ClientPlugin())
    factory = ClientFactory()

    with pytest.raises(TypeError):
        factory.create(base_agent_card, manager)  # type: ignore[misc]

    with pytest.raises(TypeError):
        await factory.create_from_url('http://example.com', manager)  # type: ignore[misc]

    with pytest.raises(TypeError):
        await create_client(base_agent_card, None, manager)  # type: ignore[misc]


@pytest.mark.asyncio
async def test_client_factory_layers_global_and_local_plugins(
    base_agent_card: AgentCard,
):
    """Verify layering global and local plugins runs both in registration order."""
    calls: list[str] = []

    class TagPlugin(plugins.ClientPlugin):
        def __init__(self, label: str) -> None:
            self._label = label

        async def before_client_request(self, request):
            calls.append(self._label)

    previous = plugins.get_global()
    plugins.set_global(plugins.sequential(TagPlugin('global')))
    try:
        async with httpx_lib.AsyncClient() as httpx_client:
            factory = ClientFactory(ClientConfig(httpx_client=httpx_client))
            client = factory.create(
                base_agent_card,
                plugins=plugins.sequential(
                    plugins.get_global(), TagPlugin('local')
                ),
            )
            mock_transport = MagicMock()
            mock_transport.get_task = AsyncMock(return_value=Task(id='t-1'))
            client._transport = mock_transport  # type: ignore[attr-defined]

            await client.get_task(GetTaskRequest(id='t-1'))
    finally:
        plugins.set_global(previous)

    assert calls == ['global', 'local']


def test_client_factory_applies_tenant_decorator(base_agent_card: AgentCard):
    """Verify that the factory applies TenantTransportDecorator when tenant is present."""
    base_agent_card.supported_interfaces[0].tenant = 'my-tenant'
    config = ClientConfig(
        httpx_client=httpx_lib.AsyncClient(),
        supported_protocol_bindings=[TransportProtocol.JSONRPC],
    )
    factory = ClientFactory(config)
    client = factory.create(base_agent_card)

    assert isinstance(client._transport, TenantTransportDecorator)  # type: ignore[attr-defined]
    assert client._transport._tenant == 'my-tenant'  # type: ignore[attr-defined]
    assert isinstance(client._transport._base, JsonRpcTransport)  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_create_client_with_agent_card(base_agent_card: AgentCard):
    """Verify create_client works when given an AgentCard directly."""
    client = await create_client(base_agent_card)
    assert isinstance(client._transport, JsonRpcTransport)  # type: ignore[attr-defined]
    assert client._transport.url == 'http://primary-url.com'  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_create_client_with_url(base_agent_card: AgentCard):
    """Verify create_client resolves a URL and creates a client."""
    with patch('a2a.client.client_factory.A2ACardResolver') as mock_resolver:
        mock_resolver.return_value.get_agent_card = AsyncMock(
            return_value=base_agent_card
        )

        client = await create_client('http://example.com')

        mock_resolver.assert_called_once()
        assert mock_resolver.call_args[0][1] == 'http://example.com'
        assert isinstance(client._transport, JsonRpcTransport)  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_create_client_with_url_and_config(base_agent_card: AgentCard):
    """Verify create_client passes client_config to the factory."""
    with patch('a2a.client.client_factory.A2ACardResolver') as mock_resolver:
        mock_resolver.return_value.get_agent_card = AsyncMock(
            return_value=base_agent_card
        )

        mock_httpx_client = httpx_lib.AsyncClient()
        config = ClientConfig(httpx_client=mock_httpx_client)

        await create_client('http://example.com', client_config=config)

        mock_resolver.assert_called_once_with(
            mock_httpx_client, 'http://example.com'
        )


@pytest.mark.asyncio
async def test_client_factory_creates_a_client_per_created_client(
    base_agent_card: AgentCard,
):
    """Verify each created client gets its own httpx client by default."""
    factory = ClientFactory()

    client_a = factory.create(base_agent_card)
    client_b = factory.create(base_agent_card)

    assert (
        client_a._transport.httpx_client  # type: ignore[attr-defined]
        is not client_b._transport.httpx_client  # type: ignore[attr-defined]
    )


@pytest.mark.asyncio
async def test_client_close_does_not_close_shared_httpx_client(
    base_agent_card: AgentCard,
):
    """Verify closing a client does not close a shared httpx_client from config."""
    shared_httpx_client = httpx_lib.AsyncClient()
    try:
        factory = ClientFactory(ClientConfig(httpx_client=shared_httpx_client))
        client = factory.create(base_agent_card)

        await client.close()

        assert not shared_httpx_client.is_closed
    finally:
        await shared_httpx_client.aclose()


@pytest.mark.asyncio
async def test_client_second_close_raises_a2a_client_error(
    base_agent_card: AgentCard,
):
    """Verify closing an already closed client raises A2AClientError."""
    factory = ClientFactory()
    client = factory.create(base_agent_card)

    await client.close()
    assert client._transport.httpx_client.is_closed  # type: ignore[attr-defined]

    with pytest.raises(A2AClientError, match='HTTP client is already closed'):
        await client.close()


@pytest.mark.asyncio
async def test_client_factory_defaults_to_httpx2_async_client(
    base_agent_card: AgentCard,
):
    """When no httpx_client is supplied, ClientFactory creates an httpx2.AsyncClient."""
    import httpx2

    factory = ClientFactory()
    client = factory.create(base_agent_card)
    try:
        assert isinstance(
            client._transport.httpx_client,  # type: ignore[attr-defined]
            httpx2.AsyncClient,
        )
    finally:
        await client.close()


def test_httpx_compat_works_without_httpx_installed(monkeypatch):
    """_httpx_compat falls back cleanly to httpx2-only types when httpx is absent."""
    import importlib
    import sys

    import a2a.utils._httpx_compat as compat
    import httpx2

    monkeypatch.setitem(sys.modules, 'httpx', None)
    try:
        importlib.reload(compat)
        assert compat.httpx_lib is httpx2
        assert compat.HTTP_STATUS_ERROR == (httpx2.HTTPStatusError,)
        assert compat.REQUEST_ERROR == (httpx2.RequestError,)
        assert compat.TIMEOUT_EXCEPTION == (httpx2.TimeoutException,)
        assert compat.STREAM_CLOSED == (httpx2.StreamClosed,)
        assert compat.RESPONSE_NOT_READ == (httpx2.ResponseNotRead,)
    finally:
        monkeypatch.undo()
        importlib.reload(compat)
