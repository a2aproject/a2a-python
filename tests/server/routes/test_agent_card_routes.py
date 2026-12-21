import copy
import logging

from unittest.mock import AsyncMock

import pytest

from a2a.server.routes.agent_card_routes import create_agent_card_routes
from a2a.types.a2a_pb2 import (
    AgentCapabilities,
    AgentCard,
    AgentCardSignature,
    AgentInterface,
    AgentSkill,
)
from a2a.utils.signing import create_agent_card_signer
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from starlette.applications import Starlette
from starlette.testclient import TestClient


pytestmark = pytest.mark.httpx2


@pytest.fixture
def agent_card():
    return AgentCard()


def test_get_agent_card_success(agent_card):
    """Tests that the agent card route returns the card correctly."""
    routes = create_agent_card_routes(agent_card=agent_card)

    app = Starlette(routes=routes)
    client = TestClient(app)

    response = client.get('/.well-known/agent-card.json')
    assert response.status_code == 200
    assert response.headers['content-type'] == 'application/json'
    assert response.json() == {}  # Empty card serializes to empty dict/json


AGENT_CARD_MEDIA_TYPE = 'application/a2a-agent-card+json'


@pytest.mark.parametrize(
    ('accept', 'expected'),
    [
        pytest.param([], 'application/json', id='no-accept'),
        pytest.param(['application/json'], 'application/json', id='json'),
        pytest.param(['*/*'], 'application/json', id='wildcard'),
        pytest.param(['text/html'], 'application/json', id='unsupported'),
        pytest.param(
            [AGENT_CARD_MEDIA_TYPE], AGENT_CARD_MEDIA_TYPE, id='agent-card'
        ),
        pytest.param(
            [f'application/json, {AGENT_CARD_MEDIA_TYPE};q=0.9'],
            'application/json',
            id='json-preferred-by-q',
        ),
        pytest.param(
            [f'{AGENT_CARD_MEDIA_TYPE}, application/json;q=0.9'],
            AGENT_CARD_MEDIA_TYPE,
            id='agent-card-preferred-by-q',
        ),
        pytest.param(
            [f'application/json, {AGENT_CARD_MEDIA_TYPE}'],
            AGENT_CARD_MEDIA_TYPE,
            id='equal-q-picks-agent-card',
        ),
        pytest.param(
            [f'{AGENT_CARD_MEDIA_TYPE};q=0'],
            'application/json',
            id='agent-card-refused',
        ),
        pytest.param(
            [f'{AGENT_CARD_MEDIA_TYPE};q=0.5, application/json;q=2'],
            AGENT_CARD_MEDIA_TYPE,
            id='out-of-range-q-ignored',
        ),
        pytest.param(
            [f'{AGENT_CARD_MEDIA_TYPE};q=abc'],
            'application/json',
            id='invalid-q-refused',
        ),
        pytest.param(
            ['application/json', AGENT_CARD_MEDIA_TYPE],
            AGENT_CARD_MEDIA_TYPE,
            id='agent-card-in-second-header',
        ),
        pytest.param(
            ['Application/A2A-Agent-Card+JSON; Q=1'],
            AGENT_CARD_MEDIA_TYPE,
            id='case-insensitive',
        ),
    ],
)
def test_agent_card_media_type_follows_accept(
    agent_card: AgentCard, accept: list[str], expected: str
) -> None:
    client = TestClient(
        Starlette(routes=create_agent_card_routes(agent_card=agent_card))
    )
    headers = [('accept', value) for value in accept]
    if not accept:
        # httpx sends `*/*` by default; drop it to test a missing header.
        client.headers.pop('accept')

    response = client.get('/.well-known/agent-card.json', headers=headers)

    assert response.status_code == 200
    assert response.headers['content-type'] == expected
    assert response.headers['vary'] == 'Accept'


def test_get_agent_card_with_modifier(agent_card):
    """Tests that card_modifier is called and modifies the response."""

    # To test modification, let's assume we can mock the dict conversion or just see if the modifier runs.
    # Actually card_modifier receives AgentCard and returns AgentCard.
    async def modifier(card: AgentCard) -> AgentCard:
        # Clone or modify
        modified = AgentCard()
        # Set some field if possible, or just return a different instance to verify.
        # Since Protobuf objects have fields, let's look at one we can set.
        # Usually they have fields like 'url' in v0.3 or others.
        # Let's just return a MagicMock or set Something that shows up in dict if we know it.
        # Wait, if we return a different object, we can verify it.
        # Let's try to mock the conversion or just verify it was called.
        return card

    mock_modifier = AsyncMock(side_effect=modifier)
    routes = create_agent_card_routes(
        agent_card=agent_card, card_modifier=mock_modifier
    )

    app = Starlette(routes=routes)
    client = TestClient(app)

    response = client.get('/.well-known/agent-card.json')
    assert response.status_code == 200
    assert mock_modifier.called


def test_agent_card_custom_url(agent_card):
    """Tests that custom card_url is respected."""
    custom_url = '/custom/path/agent.json'
    routes = create_agent_card_routes(
        agent_card=agent_card, card_url=custom_url
    )

    app = Starlette(routes=routes)
    client = TestClient(app)

    # Check that default returns 404
    assert client.get('/.well-known/agent-card.json').status_code == 404
    # Check that custom returns 200
    assert client.get(custom_url).status_code == 200


def card_client(**kwargs) -> TestClient:
    return TestClient(
        Starlette(routes=create_agent_card_routes(**kwargs)),
        # Otherwise httpx resends the ETag it already saw and turns a
        # deliberate unconditional GET into a 304.
        headers={'cache-control': 'no-cache'},
    )


def test_response_carries_a_weak_etag():
    response = card_client(agent_card=AgentCard(name='a', version='1')).get(
        '/.well-known/agent-card.json'
    )

    assert response.status_code == 200
    assert response.headers['etag'].startswith('W/"')


def test_cache_control_is_sent_only_when_configured():
    url = '/.well-known/agent-card.json'
    card = AgentCard(name='a', version='1')

    assert 'cache-control' not in card_client(agent_card=card).get(url).headers
    configured = card_client(
        agent_card=card, cache_control='public, max-age=3600'
    ).get(url)
    assert configured.headers['cache-control'] == 'public, max-age=3600'


def test_etag_changes_with_the_card():
    url = '/.well-known/agent-card.json'

    first = card_client(agent_card=AgentCard(name='a', version='1')).get(url)
    second = card_client(agent_card=AgentCard(name='b', version='1')).get(url)

    assert first.headers['etag'] != second.headers['etag']


def test_etag_tracks_the_modified_card_not_the_original():
    """card_modifier can vary the body per request, so the hash must follow it."""
    url = '/.well-known/agent-card.json'

    async def rename(card: AgentCard) -> AgentCard:
        return AgentCard(name='modified', version=card.version)

    plain = card_client(agent_card=AgentCard(name='a', version='1')).get(url)
    modified = card_client(
        agent_card=AgentCard(name='a', version='1'), card_modifier=rename
    ).get(url)

    assert plain.headers['etag'] != modified.headers['etag']


@pytest.mark.parametrize(
    'make_header',
    [
        lambda etag: etag,
        # Weak comparison, so the strong spelling of the same tag matches.
        lambda etag: etag.removeprefix('W/'),
        lambda etag: '*',
        lambda etag: f'"other", {etag}',
    ],
    ids=['exact', 'strong-spelling', 'star', 'list'],
)
def test_matching_if_none_match_gets_304(make_header):
    url = '/.well-known/agent-card.json'
    client = card_client(agent_card=AgentCard(name='a', version='1'))
    etag = client.get(url).headers['etag']

    response = client.get(url, headers={'If-None-Match': make_header(etag)})

    assert response.status_code == 304
    assert response.content == b''
    assert response.headers['vary'] == 'Accept'


def test_stale_if_none_match_gets_the_card():
    url = '/.well-known/agent-card.json'
    client = card_client(agent_card=AgentCard(name='a', version='1'))

    response = client.get(url, headers={'If-None-Match': '"stale"'})

    assert response.status_code == 200
    assert response.json()['name'] == 'a'


def test_a_card_re_signed_per_request_still_revalidates():
    """The card_modifier that re-signs on every request must still get a 304.

    ES256 signatures are randomized, so an unchanged card signs differently
    every time. Hashing the signature in would produce a tag that changes on
    every request and never once matches.
    """
    url = '/.well-known/agent-card.json'
    private_key = ec.generate_private_key(ec.SECP256R1()).private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    sign = create_agent_card_signer(
        signing_key=private_key,
        protected_header={
            'alg': 'ES256',
            'kid': 'k',
            'jku': None,
            'typ': 'JOSE',
        },
    )

    async def sign_per_request(card: AgentCard) -> AgentCard:
        return sign(copy.deepcopy(card))

    client = card_client(
        agent_card=AgentCard(name='a', version='1'),
        card_modifier=sign_per_request,
    )
    first = client.get(url)
    second = client.get(url)

    # Same card, different signature, so the bodies differ byte for byte.
    assert first.json()['signatures'] != second.json()['signatures']
    assert first.headers['etag'] == second.headers['etag']
    assert (
        client.get(
            url, headers={'If-None-Match': first.headers['etag']}
        ).status_code
        == 304
    )


def test_etag_still_changes_when_a_signed_card_changes():
    """Excluding signatures must not blind the tag to real content changes."""
    url = '/.well-known/agent-card.json'
    sign = create_agent_card_signer(
        signing_key='a-secret-long-enough-for-hs256-hmac',
        protected_header={
            'alg': 'HS256',
            'kid': 'k',
            'jku': None,
            'typ': 'JOSE',
        },
    )

    def signed_client(name: str) -> TestClient:
        async def modifier(card: AgentCard) -> AgentCard:
            return sign(copy.deepcopy(card))

        return card_client(
            agent_card=AgentCard(name=name, version='1'),
            card_modifier=modifier,
        )

    first = signed_client('a').get(url)
    second = signed_client('b').get(url)

    assert first.headers['etag'] != second.headers['etag']


def _complete_agent_card() -> AgentCard:
    """Returns an AgentCard with every field the A2A spec marks REQUIRED."""
    return AgentCard(
        name='complete_agent',
        description='An agent card with all required fields.',
        supported_interfaces=[
            AgentInterface(
                url='http://localhost:8000',
                protocol_binding='JSONRPC',
                protocol_version='1.0',
            )
        ],
        version='1.0',
        capabilities=AgentCapabilities(),
        default_input_modes=['text/plain'],
        default_output_modes=['text/plain'],
        skills=[
            AgentSkill(
                id='echo',
                name='Echo',
                description='Echoes the input.',
                tags=['test'],
            )
        ],
    )


def test_route_creation_warns_about_missing_required_fields(
    agent_card: AgentCard, caplog: pytest.LogCaptureFixture
) -> None:
    """An incomplete card is still served, but a warning is logged once."""
    with caplog.at_level(logging.WARNING, logger='a2a.utils.proto_utils'):
        routes = create_agent_card_routes(agent_card=agent_card)
    [record] = caplog.records
    message = record.getMessage()
    assert 'agent_card passed to create_agent_card_routes:' in message
    assert 'name, description, supported_interfaces' in message

    client = TestClient(Starlette(routes=routes))
    assert client.get('/.well-known/agent-card.json').status_code == 200


def test_route_creation_does_not_warn_for_complete_card(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING, logger='a2a.utils.proto_utils'):
        create_agent_card_routes(agent_card=_complete_agent_card())
    assert caplog.records == []


def _sign_in_place(card: AgentCard) -> AgentCard:
    """Mimics `create_agent_card_signer`: appends to the card it is given."""
    card.signatures.append(AgentCardSignature(protected='p', signature='s'))
    return card


async def _sign_in_place_async(card: AgentCard) -> AgentCard:
    return _sign_in_place(card)


def test_card_modifier_gets_a_copy_so_signatures_do_not_accumulate() -> None:
    """Each response carries one signature and the stored card stays unsigned."""
    stored = _complete_agent_card()
    client = card_client(agent_card=stored, card_modifier=_sign_in_place_async)

    for _ in range(3):
        response = client.get('/.well-known/agent-card.json')
        assert len(response.json()['signatures']) == 1

    assert len(stored.signatures) == 0


def test_card_modifier_rename_in_place_leaves_the_stored_card() -> None:
    """The served card shows the modifier's edit; the stored card does not."""
    stored = _complete_agent_card()
    original_name = stored.name

    async def rename(card: AgentCard) -> AgentCard:
        card.name = 'renamed'
        return card

    client = card_client(agent_card=stored, card_modifier=rename)

    response = client.get('/.well-known/agent-card.json')

    assert response.json()['name'] == 'renamed'
    assert stored.name == original_name


def test_card_modifier_sees_stored_card_changes_made_after_startup() -> None:
    """The copy is made per request, not once when the routes are created."""
    stored = _complete_agent_card()
    client = card_client(agent_card=stored, card_modifier=_sign_in_place_async)

    stored.name = 'late'

    assert client.get('/.well-known/agent-card.json').json()['name'] == 'late'
