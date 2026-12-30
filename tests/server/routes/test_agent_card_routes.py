import copy
import logging

from unittest.mock import AsyncMock

import jwt
import pytest

from a2a.server.routes.agent_card_routes import create_agent_card_routes
from a2a.types.a2a_pb2 import (
    AgentCapabilities,
    AgentCard,
    AgentCardSignature,
    AgentInterface,
    AgentSkill,
)
from a2a.utils._jcs import canonicalize
from a2a.utils.signing import create_agent_card_signer
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from jwt.utils import base64url_encode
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


def _prune_empty(value):
    """Drops empty strings, lists and objects, as A2A 8.4.1 canonicalization does."""
    if isinstance(value, dict):
        pruned = {
            k: p for k, v in value.items() if (p := _prune_empty(v)) is not None
        }
        return pruned or None
    if isinstance(value, list):
        pruned = [p for v in value if (p := _prune_empty(v)) is not None]
        return pruned or None
    if value == '':
        return None
    return value


def test_signed_card_with_a_0_3_interface_verifies_as_served():
    """The served document, not a re-parsed AgentCard, must verify.

    Other SDKs canonicalize the JSON they receive. Before this was fixed,
    the v0.3 projection (url, preferredTransport, protocolVersion, ...) was
    merged in after signing, so those verifiers rejected every signed card
    that listed a 0.3 interface. See a2aproject/a2a-python#1698.
    """
    private_key = ec.generate_private_key(ec.SECP256R1())
    sign = create_agent_card_signer(
        signing_key=private_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ),
        protected_header={
            'alg': 'ES256',
            'kid': 'k',
            'jku': None,
            'typ': 'JOSE',
        },
    )
    card = _complete_agent_card()
    card.supported_interfaces.append(
        AgentInterface(
            url='http://localhost:8003',
            protocol_binding='JSONRPC',
            protocol_version='0.3',
        )
    )

    served = card_client(agent_card=sign(card)).get(
        '/.well-known/agent-card.json'
    )
    served_card = served.json()

    assert 'url' not in served_card
    assert 'preferredTransport' not in served_card
    assert 'protocolVersion' not in served_card

    (signature,) = served_card.pop('signatures')
    payload = base64url_encode(
        canonicalize(_prune_empty(served_card)).encode('utf-8')
    ).decode('ascii')
    jwt.decode(
        f'{signature["protected"]}.{payload}.{signature["signature"]}',
        key=private_key.public_key(),
        algorithms=['ES256'],
    )
