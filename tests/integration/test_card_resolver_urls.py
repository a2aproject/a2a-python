"""Resolve cards through an ASGI server that requires an exact query string."""

import pytest

from a2a.client import A2ACardResolver, Client, ClientConfig, ClientFactory
from a2a.server.routes import create_agent_card_routes
from a2a.types.a2a_pb2 import AgentCard, AgentInterface
from a2a.utils._httpx_compat import httpx_lib
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.types import Receive, Scope, Send


pytestmark = pytest.mark.httpx2


@pytest.mark.asyncio
@pytest.mark.parametrize('use_factory', [False, True])
@pytest.mark.parametrize('custom_path', [False, True])
async def test_card_discovery_with_query_authentication(
    use_factory: bool, custom_path: bool
) -> None:
    card = AgentCard(
        name='Query authenticated agent',
        description='A discovery URL integration test.',
        version='1.0.0',
        supported_interfaces=[
            AgentInterface(
                url='https://agent.test/rpc',
                protocol_binding='JSONRPC',
                protocol_version='1.0',
            )
        ],
    )
    card_path = (
        '/cards/private.json' if custom_path else '/.well-known/agent-card.json'
    )
    expected_path = f'/prefix{card_path}'
    expected_query = b'api_key=dummy%2F&tag=one&tag=&blank='
    relative_path = None
    if custom_path:
        relative_path = f'{card_path}?view=full#details'
        expected_query += b'&view=full'
    card_app = Starlette(
        routes=create_agent_card_routes(card, card_url=expected_path)
    )
    requests: list[tuple[str, bytes]] = []

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        requests.append((scope['path'], scope['query_string']))
        if scope['query_string'] != expected_query:
            await JSONResponse({'error': 'invalid query'}, status_code=401)(
                scope, receive, send
            )
            return
        await card_app(scope, receive, send)

    async with httpx_lib.AsyncClient(
        transport=httpx_lib.ASGITransport(app=app)
    ) as client:
        base_url = 'https://agent.test/prefix/?api_key=dummy%2F&tag=one&tag=&blank=#base'
        if use_factory:
            factory = ClientFactory(ClientConfig(httpx_client=client))
            result = await factory.create_from_url(
                base_url, relative_card_path=relative_path
            )
            assert isinstance(result, Client)
        else:
            resolved = await A2ACardResolver(client, base_url).get_agent_card(
                relative_card_path=relative_path
            )
            assert resolved.name == card.name

    assert requests == [(expected_path, expected_query)]
