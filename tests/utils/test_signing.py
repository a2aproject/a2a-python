import hashlib
import hmac
import json
import logging

from typing import Any

import pytest

from a2a.server.request_handlers.response_helpers import agent_card_to_dict
from a2a.types.a2a_pb2 import (
    APIKeySecurityScheme,
    AgentCapabilities,
    AgentCard,
    AgentCardSignature,
    AgentExtension,
    AgentInterface,
    AgentProvider,
    AgentSkill,
    AuthorizationCodeOAuthFlow,
    HTTPAuthSecurityScheme,
    MutualTlsSecurityScheme,
    OAuth2SecurityScheme,
    OAuthFlows,
    SecurityRequirement,
    SecurityScheme,
    StringList,
)
from a2a.utils import signing
from a2a.utils._jcs import MAX_DEPTH, CanonicalizationError
from a2a.utils.proto_utils import _field_is_required, message_to_canonical_dict
from cryptography.hazmat.primitives.asymmetric import ec
from google.protobuf import struct_pb2, timestamp_pb2
from google.protobuf.descriptor import FieldDescriptor
from google.protobuf.json_format import ParseDict
from jwt.utils import base64url_encode


def create_key_provider(verification_key: Any):
    """Creates a key provider function for testing."""

    def key_provider(kid: str | None, jku: str | None):
        return verification_key

    return key_provider


@pytest.fixture
def sample_agent_card() -> AgentCard:
    return AgentCard(
        name='Test Agent',
        description='A test agent',
        supported_interfaces=[
            AgentInterface(
                url='http://localhost',
                protocol_binding='HTTP+JSON',
            )
        ],
        version='1.0.0',
        capabilities=AgentCapabilities(
            streaming=None,
            push_notifications=True,
        ),
        default_input_modes=['text/plain'],
        default_output_modes=['text/plain'],
        documentation_url=None,
        icon_url='',
        skills=[
            AgentSkill(
                id='skill1',
                name='Test Skill',
                description='A test skill',
                tags=['test'],
            )
        ],
    )


def test_signer_and_verifier_symmetric(sample_agent_card: AgentCard):
    """Test the agent card signing and verification process with symmetric key encryption."""
    key = 'key12345'
    wrong_key = 'wrongkey'

    agent_card_signer = signing.create_agent_card_signer(
        signing_key=key,
        protected_header={
            'alg': 'HS384',
            'kid': 'key1',
            'jku': None,
            'typ': 'JOSE',
        },
    )
    signed_card = agent_card_signer(sample_agent_card)

    assert signed_card.signatures is not None
    assert len(signed_card.signatures) == 1
    signature = signed_card.signatures[0]
    assert signature.protected is not None
    assert signature.signature is not None

    verifier = signing.create_signature_verifier(
        create_key_provider(key), ['HS256', 'HS384', 'ES256', 'RS256']
    )
    try:
        verifier(signed_card)
    except signing.InvalidSignaturesError:
        pytest.fail('Signature verification failed with correct key')

    verifier_wrong_key = signing.create_signature_verifier(
        create_key_provider(wrong_key), ['HS256', 'HS384', 'ES256', 'RS256']
    )
    with pytest.raises(signing.InvalidSignaturesError):
        verifier_wrong_key(signed_card)


def test_signer_and_verifier_symmetric_multiple_signatures(
    sample_agent_card: AgentCard,
):
    """Test the agent card signing and verification process with symmetric key encryption.
    This test adds a signature to the AgentCard before signing."""
    encoded_header = base64url_encode(
        b'{"alg": "HS256", "kid": "old_key"}'
    ).decode('utf-8')
    sample_agent_card.signatures.extend(
        [
            AgentCardSignature(
                protected=encoded_header, signature='old_signature'
            )
        ]
    )
    key = 'key12345'
    wrong_key = 'wrongkey'

    agent_card_signer = signing.create_agent_card_signer(
        signing_key=key,
        protected_header={
            'alg': 'HS384',
            'kid': 'key1',
            'jku': None,
            'typ': 'JOSE',
        },
    )
    signed_card = agent_card_signer(sample_agent_card)

    assert signed_card.signatures is not None
    assert len(signed_card.signatures) == 2
    signature = signed_card.signatures[1]
    assert signature.protected is not None
    assert signature.signature is not None

    verifier = signing.create_signature_verifier(
        create_key_provider(key), ['HS256', 'HS384', 'ES256', 'RS256']
    )
    try:
        verifier(signed_card)
    except signing.InvalidSignaturesError:
        pytest.fail('Signature verification failed with correct key')

    verifier_wrong_key = signing.create_signature_verifier(
        create_key_provider(wrong_key), ['HS256', 'HS384', 'ES256', 'RS256']
    )
    with pytest.raises(signing.InvalidSignaturesError):
        verifier_wrong_key(signed_card)


@pytest.mark.parametrize(
    'protected',
    [
        pytest.param('!!!not-base64url!!!', id='invalid-base64url'),
        pytest.param(
            base64url_encode(b'\xff').decode('utf-8'), id='invalid-utf8'
        ),
        pytest.param(base64url_encode(b'{').decode('utf-8'), id='invalid-json'),
        pytest.param(base64url_encode(b'[]').decode('utf-8'), id='non-object'),
    ],
)
def test_verifier_skips_malformed_protected_header(
    sample_agent_card: AgentCard,
    protected: str,
):
    key = 'key12345'
    signer = signing.create_agent_card_signer(
        signing_key=key,
        protected_header={'alg': 'HS384', 'kid': 'key1', 'jku': None},
    )
    verifier = signing.create_signature_verifier(
        create_key_provider(key), ['HS256', 'HS384', 'ES256', 'RS256']
    )
    malformed = AgentCardSignature(protected=protected, signature='invalid')

    invalid_card = AgentCard()
    invalid_card.CopyFrom(sample_agent_card)
    invalid_card.signatures.append(malformed)
    with pytest.raises(signing.InvalidSignaturesError):
        verifier(invalid_card)

    valid_card = signer(sample_agent_card)
    valid_card.signatures.insert(0, malformed)
    verifier(valid_card)


def test_signer_and_verifier_asymmetric(sample_agent_card: AgentCard):
    """Test the agent card signing and verification process with an asymmetric key encryption."""
    private_key = ec.generate_private_key(ec.SECP256R1())
    public_key = private_key.public_key()
    private_key_error = ec.generate_private_key(ec.SECP256R1())
    public_key_error = private_key_error.public_key()

    agent_card_signer = signing.create_agent_card_signer(
        signing_key=private_key,
        protected_header={
            'alg': 'ES256',
            'kid': 'key2',
            'jku': None,
            'typ': 'JOSE',
        },
    )
    signed_card = agent_card_signer(sample_agent_card)

    assert signed_card.signatures is not None
    assert len(signed_card.signatures) == 1
    signature = signed_card.signatures[0]
    assert signature.protected is not None
    assert signature.signature is not None

    verifier = signing.create_signature_verifier(
        create_key_provider(public_key), ['HS256', 'HS384', 'ES256', 'RS256']
    )
    try:
        verifier(signed_card)
    except signing.InvalidSignaturesError:
        pytest.fail('Signature verification failed with correct key')

    verifier_wrong_key = signing.create_signature_verifier(
        create_key_provider(public_key_error),
        ['HS256', 'HS384', 'ES256', 'RS256'],
    )
    with pytest.raises(signing.InvalidSignaturesError):
        verifier_wrong_key(signed_card)


def test_canonicalize_agent_card(sample_agent_card: AgentCard):
    """Test canonicalize_agent_card preserves REQUIRED defaults & explicit optionals.

    - extensions is omitted as it is not set and not REQUIRED.
    - iconUrl="" is preserved because icon_url is an explicitly set proto3 optional field.
    - documentationUrl is omitted because it is unset.
    - protocolVersion="" is preserved because it is REQUIRED on AgentInterface.
    - signatures is excluded.
    """
    expected_jcs = (
        '{"capabilities":{"pushNotifications":true},'
        '"defaultInputModes":["text/plain"],"defaultOutputModes":["text/plain"],'
        '"description":"A test agent","iconUrl":"","name":"Test Agent",'
        '"skills":[{"description":"A test skill","id":"skill1","name":"Test Skill","tags":["test"]}],'
        '"supportedInterfaces":[{"protocolBinding":"HTTP+JSON","protocolVersion":"","url":"http://localhost"}],'
        '"version":"1.0.0"}'
    )
    result = signing._canonicalize_agent_card(sample_agent_card)
    assert result == expected_jcs


def test_canonicalize_agent_card_preserves_false_capability(
    sample_agent_card: AgentCard,
):
    """Regression #692: streaming=False must not be stripped from canonical JSON."""
    sample_agent_card.capabilities.streaming = False
    result = signing._canonicalize_agent_card(sample_agent_card)
    assert '"streaming":false' in result


def _sign_and_build_verifier(card: AgentCard):
    private_key = ec.generate_private_key(ec.SECP256R1())
    signer = signing.create_agent_card_signer(
        private_key,
        {'alg': 'ES256', 'kid': 'k1', 'jku': None, 'typ': 'JOSE'},
    )
    signed = signer(card)
    verifier = signing.create_signature_verifier(
        create_key_provider(private_key.public_key()), ['ES256']
    )
    return signed, verifier


def _valid_card(**overrides: Any) -> AgentCard:
    kwargs: dict[str, Any] = {
        'name': 'Demo Agent',
        'description': 'Demo description',
        'version': '1.0.0',
        'supported_interfaces': [
            AgentInterface(
                url='https://example.test/a2a',
                protocol_binding='JSONRPC',
                protocol_version='1.0',
            )
        ],
        'capabilities': AgentCapabilities(streaming=True),
        'default_input_modes': ['text/plain'],
        'default_output_modes': ['text/plain'],
        'skills': [
            AgentSkill(
                id='s1',
                name='Skill 1',
                description='Skill desc',
                tags=['demo'],
            )
        ],
    }
    kwargs.update(overrides)
    return AgentCard(**kwargs)


def test_ghsa_7cfq_and_8gpm_scopeless_security_requirement_is_signed():
    """GHSA-7cfq-2xqj-c8vf & GHSA-8gpm-38cf-m9qh: scope-less security requirements are covered."""
    card = _valid_card(
        security_schemes={
            'bearer': SecurityScheme(
                http_auth_security_scheme=HTTPAuthSecurityScheme(
                    scheme='bearer'
                )
            ),
            'apiKey': SecurityScheme(
                api_key_security_scheme=APIKeySecurityScheme(
                    location='header', name='X-API-Key'
                )
            ),
        },
        security_requirements=[
            SecurityRequirement(schemes={'bearer': StringList()}),
            SecurityRequirement(schemes={'apiKey': StringList()}),
        ],
    )
    signed, verify = _sign_and_build_verifier(card)
    verify(signed)

    canonical = signing._canonicalize_agent_card(signed)
    assert (
        '"securityRequirements":[{"schemes":{"bearer":{}}},{"schemes":{"apiKey":{}}}]'
        in canonical
    )

    # Removing global security_requirements MUST break verification.
    tampered = AgentCard()
    tampered.CopyFrom(signed)
    tampered.ClearField('security_requirements')
    with pytest.raises(signing.InvalidSignaturesError):
        verify(tampered)


def test_skill_level_scopeless_security_requirement_is_signed():
    """GHSA-7cfq-2xqj-c8vf: AgentSkill.security_requirements is also covered."""
    card = _valid_card(
        skills=[
            AgentSkill(
                id='s1',
                name='Skill 1',
                description='desc',
                tags=['t'],
                security_requirements=[
                    SecurityRequirement(schemes={'bearer': StringList()})
                ],
            )
        ]
    )
    signed, verify = _sign_and_build_verifier(card)
    verify(signed)

    tampered = AgentCard()
    tampered.CopyFrom(signed)
    tampered.skills[0].ClearField('security_requirements')
    with pytest.raises(signing.InvalidSignaturesError):
        verify(tampered)


def test_mixed_and_security_requirement_keeps_scopeless_entry():
    """AND-combined security requirement preserves scope-less scheme alongside scoped scheme."""
    card = _valid_card(
        security_requirements=[
            SecurityRequirement(
                schemes={
                    'bearer': StringList(),
                    'oauth2': StringList(list=['read']),
                }
            )
        ]
    )
    signed, verify = _sign_and_build_verifier(card)
    verify(signed)

    tampered = AgentCard()
    tampered.CopyFrom(signed)
    del tampered.security_requirements[0].schemes['bearer']
    with pytest.raises(signing.InvalidSignaturesError):
        verify(tampered)


def test_oauth_scopes_empty_string_description_is_signed():
    """Map<string, string> entries with empty value (OAuth scopes) are preserved."""
    card = _valid_card(
        security_schemes={
            'oauth': SecurityScheme(
                oauth2_security_scheme=OAuth2SecurityScheme(
                    flows=OAuthFlows(
                        authorization_code=AuthorizationCodeOAuthFlow(
                            authorization_url='https://auth.example/authorize',
                            token_url='https://auth.example/token',
                            scopes={'read:tasks': '', 'write:tasks': 'Write'},
                        )
                    )
                )
            )
        }
    )
    signed, verify = _sign_and_build_verifier(card)
    verify(signed)
    assert (
        '"scopes":{"read:tasks":"","write:tasks":"Write"}'
        in signing._canonicalize_agent_card(signed)
    )

    tampered = AgentCard()
    tampered.CopyFrom(signed)
    del tampered.security_schemes[
        'oauth'
    ].oauth2_security_scheme.flows.authorization_code.scopes['read:tasks']
    with pytest.raises(signing.InvalidSignaturesError):
        verify(tampered)


def test_selected_empty_oneof_arm_mtls_is_signed():
    """#1278: Selected oneof arm with empty message (mtlsSecurityScheme: {}) is covered."""
    card = _valid_card(
        security_schemes={
            'mtls': SecurityScheme(
                mtls_security_scheme=MutualTlsSecurityScheme()
            )
        }
    )
    signed, verify = _sign_and_build_verifier(card)
    verify(signed)
    assert (
        '"securitySchemes":{"mtls":{"mtlsSecurityScheme":{}}}'
        in signing._canonicalize_agent_card(signed)
    )

    tampered = AgentCard()
    tampered.CopyFrom(signed)
    tampered.ClearField('security_schemes')
    with pytest.raises(signing.InvalidSignaturesError):
        verify(tampered)


def test_anonymous_security_requirement_empty_element_is_signed():
    """securityRequirements: [{}] (anonymous OR-alternative) cannot be injected or removed."""
    card = _valid_card(
        security_requirements=[
            SecurityRequirement(schemes={'bearer': StringList()})
        ]
    )
    signed, verify = _sign_and_build_verifier(card)
    verify(signed)

    # Injecting an empty SecurityRequirement {} must break verification.
    tampered = AgentCard()
    tampered.CopyFrom(signed)
    tampered.security_requirements.append(SecurityRequirement())
    with pytest.raises(signing.InvalidSignaturesError):
        verify(tampered)


def test_present_empty_singular_messages_are_signed():
    """Present empty singular messages (capabilities={}, provider={}, params={}) are preserved."""
    card = _valid_card(
        capabilities=AgentCapabilities(
            extensions=[
                AgentExtension(
                    uri='https://example.test/ext', params=struct_pb2.Struct()
                )
            ]
        ),
        provider=AgentProvider(),
    )
    canonical = signing._canonicalize_agent_card(card)
    parsed = json.loads(canonical)
    assert parsed['capabilities']['extensions'] == [
        {'params': {}, 'uri': 'https://example.test/ext'}
    ]
    assert parsed['provider'] == {'organization': '', 'url': ''}

    # Capabilities explicitly empty (no streaming/push/extensions) is still present as {}.
    empty_caps_card = _valid_card(capabilities=AgentCapabilities())
    assert '"capabilities":{}' in signing._canonicalize_agent_card(
        empty_caps_card
    )

    # Absent singular message (provider unset) is NOT fabricated.
    assert '"provider"' not in signing._canonicalize_agent_card(empty_caps_card)


def test_extension_params_preserves_null_empty_containers_strings_and_large_floats():
    """AgentExtension.params (google.protobuf.Struct) preserves all JSON values verbatim."""
    params = ParseDict(
        {
            'empty_str': '',
            'empty_list': [],
            'empty_obj': {},
            'null_val': None,
            'arr': ['a', '', None, {}, [], 0, False],
            'huge_float': 1e300,
            '': 'empty-key',
        },
        struct_pb2.Struct(),
    )
    card = _valid_card(
        capabilities=AgentCapabilities(
            extensions=[
                AgentExtension(uri='https://example.test/ext', params=params)
            ]
        )
    )
    signed, verify = _sign_and_build_verifier(card)
    verify(signed)

    canonical_parsed = json.loads(signing._canonicalize_agent_card(signed))
    ext_params = canonical_parsed['capabilities']['extensions'][0]['params']
    assert ext_params == {
        '': 'empty-key',
        'arr': ['a', '', None, {}, [], 0, False],
        'empty_list': [],
        'empty_obj': {},
        'empty_str': '',
        'huge_float': 1e300,
        'null_val': None,
    }

    # Injecting an empty value inside params must break verification.
    tampered = AgentCard()
    tampered.CopyFrom(signed)
    tampered.capabilities.extensions[0].params.fields[
        'injected'
    ].string_value = ''
    with pytest.raises(signing.InvalidSignaturesError):
        verify(tampered)


def test_required_fields_preserved_and_non_required_defaults_omitted():
    """#1278: REQUIRED fields at defaults stay; non-REQUIRED implicit defaults stay omitted."""
    card = _valid_card(
        description='',
        skills=[],
        capabilities=AgentCapabilities(
            streaming=False,
            push_notifications=False,
            extensions=[
                AgentExtension(uri='https://example.test/ext', required=False)
            ],
        ),
    )
    canonical = signing._canonicalize_agent_card(card)
    parsed = json.loads(canonical)
    assert parsed['description'] == ''
    assert parsed['skills'] == []
    # Non-REQUIRED defaults MUST remain omitted (preserves frozen JS/S0 interop).
    assert 'tenant' not in parsed['supportedInterfaces'][0]
    assert 'required' not in parsed['capabilities']['extensions'][0]
    assert 'documentationUrl' not in parsed
    assert 'iconUrl' not in parsed


def test_deeply_nested_extension_params_fails_closed_as_invalid_signature():
    """Deep Struct nesting in AgentExtension.params fails cleanly without RecursionError."""
    card = _valid_card(
        capabilities=AgentCapabilities(
            extensions=[AgentExtension(uri='https://example.test/ext')]
        ),
        signatures=[AgentCardSignature(protected='e30', signature='abc')],
    )
    # Build nested Struct in place on the card (avoids upb Serialize/CopyFrom
    # hitting its own wire-depth cap before our canonicalizer runs).
    cur = card.capabilities.extensions[0].params
    for _ in range(MAX_DEPTH + 10):
        cur = cur.fields['a'].struct_value
    verifier = signing.create_signature_verifier(
        create_key_provider('k' * 32), ['HS256']
    )
    with pytest.raises(signing.InvalidSignaturesError):
        verifier(card)


def test_signer_requires_explicit_alg():
    """create_agent_card_signer rejects missing, 'none', unsupported alg, and crit/b64."""
    for bad_alg in (None, '', 'none', 'NONE', ' ', 'UNKNOWN_ALG'):
        with pytest.raises(ValueError, match='alg|Unsupported'):
            signing.create_agent_card_signer(
                'k' * 32,
                {'kid': 'k1', 'alg': bad_alg, 'jku': None, 'typ': 'JOSE'},  # type: ignore[typeddict-item]
            )
    with pytest.raises(ValueError, match='crit'):
        signing.create_agent_card_signer(
            'k' * 32,
            {'kid': 'k1', 'alg': 'HS256', 'crit': ['x']},  # type: ignore[typeddict-item]
        )
    with pytest.raises(ValueError, match='b64'):
        signing.create_agent_card_signer(
            'k' * 32,
            {'kid': 'k1', 'alg': 'HS256', 'b64': False},  # type: ignore[typeddict-item]
        )


@pytest.mark.parametrize(
    'extra_header',
    [
        pytest.param({'crit': ['exp']}, id='crit'),
        pytest.param({'b64': False}, id='b64-false'),
        pytest.param({'b64': True}, id='b64-true'),
    ],
)
def test_verifier_rejects_crit_and_b64_headers(extra_header: dict[str, Any]):
    """Unsupported JWS critical extensions (`crit`, `b64`) are rejected."""
    key = b'k' * 32
    card = _valid_card()
    canonical = signing._canonicalize_agent_card(card)
    header = {'alg': 'HS256', 'kid': 'k1', **extra_header}
    protected = base64url_encode(
        json.dumps(header, separators=(',', ':')).encode('utf-8')
    ).decode('utf-8')
    encoded_payload = base64url_encode(canonical.encode('utf-8')).decode(
        'utf-8'
    )
    signing_input = f'{protected}.{encoded_payload}'.encode('ascii')
    sig = base64url_encode(
        hmac.new(key, signing_input, hashlib.sha256).digest()
    ).decode('utf-8')
    card.signatures.append(
        AgentCardSignature(protected=protected, signature=sig)
    )
    verifier = signing.create_signature_verifier(
        create_key_provider(key), ['HS256']
    )
    with pytest.raises(signing.InvalidSignaturesError):
        verifier(card)


def test_verifier_skips_hostile_signatures_and_only_raises_signature_error():
    """Hostile/junk signatures never leak non-SignatureVerificationError or block later valid ones."""
    private_key = ec.generate_private_key(ec.SECP256R1())
    card = _valid_card()
    signer = signing.create_agent_card_signer(
        private_key, {'alg': 'ES256', 'kid': 'good', 'jku': None, 'typ': 'JOSE'}
    )
    signer(card)
    valid_sig = card.signatures[0]

    def _encode_hdr(raw: bytes) -> str:
        return base64url_encode(raw).decode('ascii')

    hostile_sigs = [
        # Huge integer (>4300 digits triggers ValueError in json.loads)
        AgentCardSignature(
            protected=_encode_hdr(b'{"n":' + b'9' * 5000 + b'}'),
            signature='abc',
        ),
        # Deeply nested JSON (triggers RecursionError in json.loads)
        AgentCardSignature(
            protected=_encode_hdr(b'[' * 2000 + b']' * 2000),
            signature='abc',
        ),
        # Non-string kid/jku
        AgentCardSignature(
            protected=_encode_hdr(b'{"alg":"ES256","kid":["bad"],"jku":123}'),
            signature='abc',
        ),
        # Dot injection inside base64url protected/signature
        AgentCardSignature(
            protected=f'{valid_sig.protected}.extra',
            signature=valid_sig.signature,
        ),
        # Algorithm mismatch against EC key (HS256 + EC key -> TypeError inside PyJWT prepare_key)
        AgentCardSignature(
            protected=_encode_hdr(b'{"alg":"HS256","kid":"good"}'),
            signature='abc',
        ),
        # Unknown kid where key_provider raises KeyError
        AgentCardSignature(
            protected=_encode_hdr(b'{"alg":"ES256","kid":"missing"}'),
            signature='abc',
        ),
    ]

    def strict_key_provider(kid: str | None, jku: str | None):
        assert kid is None or isinstance(kid, str)
        assert jku is None or isinstance(jku, str)
        if kid != 'good':
            raise KeyError(kid)
        return private_key.public_key()

    verifier = signing.create_signature_verifier(
        strict_key_provider, ['HS256', 'ES256']
    )

    # All hostile signatures alone raise InvalidSignaturesError (never ValueError/TypeError/KeyError/RecursionError).
    bad_card = _valid_card()
    bad_card.signatures.extend(hostile_sigs)
    with pytest.raises(signing.InvalidSignaturesError):
        verifier(bad_card)

    # Hostile signatures prepended before a valid signature must NOT prevent verification.
    mixed_card = _valid_card()
    mixed_card.signatures.extend([*hostile_sigs, valid_sig])
    verifier(mixed_card)


def test_agent_card_to_dict_sign_serve_parse_verify_roundtrip():
    """Sign -> agent_card_to_dict -> JSON -> ParseDict -> verify succeeds (including empty REQUIRED & v0.3)."""
    card = _valid_card(
        description='',
        skills=[],
        capabilities=AgentCapabilities(push_notifications=True),
        security_schemes={
            'mtls': SecurityScheme(
                mtls_security_scheme=MutualTlsSecurityScheme()
            )
        },
        security_requirements=[
            SecurityRequirement(schemes={'mtls': StringList()})
        ],
    )
    signed, verify = _sign_and_build_verifier(card)
    served_json = json.dumps(agent_card_to_dict(signed))
    reparsed = ParseDict(
        json.loads(served_json), AgentCard(), ignore_unknown_fields=True
    )
    verify(reparsed)


def test_canonical_depth_exact_boundary_on_agent_card():
    """Exact MAX_DEPTH passes on an AgentCard's extension params; MAX_DEPTH + 1 fails."""
    # Root AgentCard (1) -> capabilities (2) -> extensions list (3) -> AgentExtension (4) -> params Struct (5)
    card_ok = _valid_card(
        capabilities=AgentCapabilities(
            extensions=[AgentExtension(uri='https://example.test/ext')]
        )
    )
    cur = card_ok.capabilities.extensions[0].params
    for _ in range(MAX_DEPTH - 5):
        cur = cur.fields['a'].struct_value
    assert signing._canonicalize_agent_card(card_ok)

    # One container deeper (depth = MAX_DEPTH + 1) must fail.
    cur.fields['a'].struct_value.CopyFrom(struct_pb2.Struct())
    with pytest.raises(CanonicalizationError):
        signing._canonicalize_agent_card(card_ok)


def test_unsupported_well_known_proto_type_rejected():
    """Well-known google.protobuf types outside Struct/Value/ListValue fail closed."""
    ts = timestamp_pb2.Timestamp(seconds=1700000000)
    with pytest.raises(
        CanonicalizationError, match='google.protobuf.Timestamp'
    ):
        message_to_canonical_dict(ts)


def test_agent_card_reachable_well_known_types_invariant():
    """Only Struct, Value, and ListValue well-known types are reachable from AgentCard."""
    visited: set[str] = set()
    wkt_seen: set[str] = set()

    def _walk(desc):
        if desc.full_name in visited:
            return
        visited.add(desc.full_name)
        if desc.full_name.startswith('google.protobuf.'):
            wkt_seen.add(desc.full_name)
        for field in desc.fields:
            if field.type == FieldDescriptor.TYPE_MESSAGE:
                if field.message_type.GetOptions().map_entry:
                    vf = field.message_type.fields_by_name['value']
                    if vf.type == FieldDescriptor.TYPE_MESSAGE:
                        _walk(vf.message_type)
                else:
                    _walk(field.message_type)

    _walk(AgentCard.DESCRIPTOR)
    assert wkt_seen == {
        'google.protobuf.Struct',
        'google.protobuf.Value',
        'google.protobuf.ListValue',
    }


def test_agent_card_descriptor_has_no_optional_required_contradiction():
    """Invariant: no reachable AgentCard field is both proto3 optional and REQUIRED."""
    visited: set[str] = set()

    def _walk(desc):
        if desc.full_name in visited or desc.full_name.startswith(
            'google.protobuf.'
        ):
            return
        visited.add(desc.full_name)
        for field in desc.fields:
            if field.containing_oneof is not None:
                oneof = field.containing_oneof
                is_proto3_opt = (
                    len(oneof.fields) == 1 and oneof.name == f'_{field.name}'
                )
                assert not (is_proto3_opt and _field_is_required(field)), (
                    f'{field.full_name} is both proto3 optional and REQUIRED'
                )
            if field.type == FieldDescriptor.TYPE_MESSAGE:
                if field.message_type.GetOptions().map_entry:
                    vf = field.message_type.fields_by_name['value']
                    if vf.type == FieldDescriptor.TYPE_MESSAGE:
                        _walk(vf.message_type)
                else:
                    _walk(field.message_type)

    _walk(AgentCard.DESCRIPTOR)


def test_canonicalize_agent_card_warns_about_missing_required_fields(
    caplog: pytest.LogCaptureFixture,
):
    with caplog.at_level(logging.WARNING, logger='a2a.utils.proto_utils'):
        signing._canonicalize_agent_card(AgentCard(name='partial'))
    [record] = caplog.records
    assert record.getMessage().startswith(
        'agent_card passed to _canonicalize_agent_card: AgentCard is not '
        'spec-compliant'
    )
