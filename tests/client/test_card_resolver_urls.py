"""Agent card discovery preserves URL components on real HTTP requests."""

import pytest

from a2a.client import A2ACardResolver
from a2a.utils._httpx_compat import httpx_lib


pytestmark = pytest.mark.httpx2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('base_url', 'card_path', 'relative_path', 'expected_url'),
    [
        (
            'https://agent.test/prefix?api_key=dummy',
            '/.well-known/agent-card.json',
            None,
            'https://agent.test/prefix/.well-known/agent-card.json?api_key=dummy',
        ),
        (
            'https://agent.test/prefix/?token=a%2Fb%3F%23&tag=one&tag=&blank=&plus=a+b',
            '/.well-known/agent-card.json',
            None,
            'https://agent.test/prefix/.well-known/agent-card.json?token=a%2Fb%3F%23&tag=one&tag=&blank=&plus=a+b',
        ),
        (
            'https://agent.test/prefix?token=dummy/',
            '/.well-known/agent-card.json',
            None,
            'https://agent.test/prefix/.well-known/agent-card.json?token=dummy/',
        ),
        (
            'https://agent.test/prefix/#section?text=note/',
            '/.well-known/agent-card.json',
            None,
            'https://agent.test/prefix/.well-known/agent-card.json#section?text=note/',
        ),
        (
            'https://agent.test?api_key=dummy#section',
            '/.well-known/agent-card.json',
            None,
            'https://agent.test/.well-known/agent-card.json?api_key=dummy#section',
        ),
        (
            'https://agent.test/prefix/?api_key=dummy#base',
            '/cards/public.json?view=summary',
            None,
            'https://agent.test/prefix/cards/public.json?api_key=dummy&view=summary#base',
        ),
        (
            'https://agent.test/prefix/?api_key=dummy#base',
            '/cards/public.json',
            '/cards/private.json?view=full#details',
            'https://agent.test/prefix/cards/private.json?api_key=dummy&view=full#details',
        ),
        (
            'https://agent.test/prefix/?api_key=dummy#base',
            '/.well-known/agent-card.json',
            '/',
            'https://agent.test/prefix?api_key=dummy#base',
        ),
        (
            'https://agent.test/prefix/?api_key=dummy',
            '/.well-known/agent-card.json',
            '',
            'https://agent.test/prefix/.well-known/agent-card.json?api_key=dummy',
        ),
        (
            'https://agent.test/café/%2F?token=dummy%2F/',
            '/.well-known/agent-card.json',
            None,
            'https://agent.test/caf%C3%A9/%2F/.well-known/agent-card.json?token=dummy%2F/',
        ),
        (
            'https://agent.test/prefix?api_key=dummy',
            '/.well-known/agent-card.json',
            '/cards/café%3F%23.json',
            'https://agent.test/prefix/cards/caf%C3%A9%3F%23.json?api_key=dummy',
        ),
        (
            'https://agent.test/prefix?api_key=dummy',
            '/.well-known/agent-card.json',
            '//other.test/card.json',
            'https://agent.test/prefix/other.test/card.json?api_key=dummy',
        ),
        (
            'https://agent.test/prefix/',
            '/.well-known/agent-card.json',
            '/cards/private.json?view=full#details',
            'https://agent.test/prefix/cards/private.json?view=full#details',
        ),
        (
            'https://agent.test/prefix/?api_key=dummy/',
            '',
            None,
            'https://agent.test/prefix?api_key=dummy/',
        ),
        (
            'https://agent.test/prefix?tag=base&blank=',
            '/.well-known/agent-card.json',
            '/card.json?tag=card&blank=#',
            'https://agent.test/prefix/card.json?tag=base&blank=&tag=card&blank=#',
        ),
        (
            'https://agent.test/prefix/',
            '/.well-known/agent-card.json',
            '?view=full',
            'https://agent.test/prefix/?view=full',
        ),
        (
            'https://agent.test/prefix/',
            '/.well-known/agent-card.json',
            '#details',
            'https://agent.test/prefix/#details',
        ),
    ],
)
async def test_discovery_request_preserves_url_components(
    base_url: str,
    card_path: str,
    relative_path: str | None,
    expected_url: str,
) -> None:
    requests: list[httpx_lib.Request] = []

    def serve_card(request: httpx_lib.Request) -> httpx_lib.Response:
        requests.append(request)
        return httpx_lib.Response(200, json={'name': 'URL test agent'})

    async with httpx_lib.AsyncClient(
        transport=httpx_lib.MockTransport(serve_card)
    ) as client:
        card = await A2ACardResolver(
            client, base_url, agent_card_path=card_path
        ).get_agent_card(relative_card_path=relative_path)

    assert card.name == 'URL test agent'
    assert len(requests) == 1
    assert str(requests[0].url) == expected_url


@pytest.mark.asyncio
@pytest.mark.parametrize('control', ['\t', '\r', '\n', '\x00'])
@pytest.mark.parametrize('in_base', [True, False])
async def test_discovery_does_not_sanitize_invalid_url_controls(
    control: str, in_base: bool
) -> None:
    requests: list[httpx_lib.Request] = []

    def serve_card(request: httpx_lib.Request) -> httpx_lib.Response:
        requests.append(request)
        return httpx_lib.Response(200, json={'name': 'URL test agent'})

    base_url = 'https://agent.test/prefix?token=dummy'
    relative_path = '/card.json'
    if in_base:
        base_url += control
    else:
        relative_path += control

    async with httpx_lib.AsyncClient(
        transport=httpx_lib.MockTransport(serve_card)
    ) as client:
        with pytest.raises(httpx_lib.InvalidURL):
            await A2ACardResolver(client, base_url).get_agent_card(
                relative_card_path=relative_path
            )

    assert not requests


@pytest.mark.asyncio
@pytest.mark.parametrize('source', ['client', 'request', 'both'])
async def test_discovery_preserves_base_query_with_params(source: str) -> None:
    received = []

    def respond(request: httpx_lib.Request) -> httpx_lib.Response:
        received.append(request)
        return httpx_lib.Response(
            200, json={'name': 'agent', 'url': 'https://agent.test'}
        )

    client_params = {'client': 'default'} if source != 'request' else None
    request_params = {'v': '2'} if source != 'client' else None
    async with httpx_lib.AsyncClient(
        transport=httpx_lib.MockTransport(respond), params=client_params
    ) as client:
        resolver = A2ACardResolver(
            client, 'https://agent.test?api_key=dummy&tag=one&tag=two&blank='
        )
        kwargs = (
            {'params': request_params} if request_params is not None else {}
        )
        await resolver.get_agent_card(http_kwargs=kwargs)
        assert kwargs == (
            {'params': request_params} if request_params is not None else {}
        )

    (request,) = received
    assert request.url.params['api_key'] == 'dummy'
    assert request.url.params.get_list('tag') == ['one', 'two']
    assert request.url.params['blank'] == ''
    if client_params:
        assert request.url.params['client'] == 'default'
    if request_params:
        assert request.url.params['v'] == '2'
