"""Differential and regression tests for AgentCard JCS canonicalization."""

import json
import logging

import pytest

from a2a.types import (
    AgentCapabilities,
    AgentCard,
    AgentCardSignature,
    AgentExtension,
    AgentInterface,
    AgentProvider,
    AgentSkill,
    SecurityRequirement,
    SecurityScheme,
    StringList,
)
from a2a.types.a2a_pb2 import (
    APIKeySecurityScheme,
    AuthorizationCodeOAuthFlow,
    ClientCredentialsOAuthFlow,
    DeviceCodeOAuthFlow,
    HTTPAuthSecurityScheme,
    ImplicitOAuthFlow,
    MutualTlsSecurityScheme,
    OAuth2SecurityScheme,
    OAuthFlows,
    OpenIdConnectSecurityScheme,
    PasswordOAuthFlow,
)
from a2a.utils import signing
from a2a.utils._jcs import MAX_DEPTH, CanonicalizationError, canonicalize
from cryptography.hazmat.primitives.asymmetric import ec
from google.protobuf import struct_pb2
from google.protobuf.json_format import MessageToDict, SerializeToJsonError
from jwt.utils import base64url_encode


def _reference_canonicalize(card: AgentCard) -> str:
    """Reference baseline using MessageToDict + _clean_empty + canonicalize."""
    card_dict = MessageToDict(card)
    card_dict.pop('signatures', None)
    cleaned = signing._clean_empty(card_dict)
    return canonicalize(cleaned)


def _build_nested_struct_card(levels: int, leaf: str = 'scalar') -> AgentCard:
    """Builds an AgentCard with `levels` nested Struct wrappers inside params."""
    root = struct_pb2.Struct()
    current = root
    for _ in range(levels):
        current = current.fields['a'].struct_value
    if leaf == 'scalar':
        current.fields['leaf'].string_value = 'ok'
    elif leaf == 'null':
        current.fields['leaf'].null_value = struct_pb2.NULL_VALUE
    elif leaf == 'empty_struct':
        current.fields['leaf'].struct_value.SetInParent()
    elif leaf == 'empty_list':
        current.fields['leaf'].list_value.SetInParent()

    card = AgentCard(
        name='Agent',
        capabilities=AgentCapabilities(
            extensions=[AgentExtension(uri='https://example.com/ext')]
        ),
    )
    card.capabilities.extensions[0].params.CopyFrom(root)
    return card


def _all_variants_card() -> AgentCard:
    """Builds an AgentCard exercising every message type, oneof, map, and list."""
    return AgentCard(
        name='Café Agent 🤖',
        description='Handles "quotes",\\slashes\nand\ttabs\x00\x1f',
        version='1.2.3',
        documentation_url='https://example.com/docs',
        icon_url='https://example.com/icon.png',
        supported_interfaces=[
            AgentInterface(),
            AgentInterface(
                url='https://example.com/a2a/v1',
                protocol_binding='HTTP+JSON',
                tenant='tenant-a',
                protocol_version='1.0',
            ),
            AgentInterface(url='', protocol_binding='', tenant=''),
            AgentInterface(
                url='https://example.com/rpc',
                protocol_binding='JSONRPC',
                protocol_version='1.0',
            ),
        ],
        provider=AgentProvider(
            url='https://example.com',
            organization='Example Org',
        ),
        capabilities=AgentCapabilities(
            streaming=False,
            push_notifications=True,
            extended_agent_card=False,
            extensions=[
                AgentExtension(),
                AgentExtension(
                    uri='https://example.com/ext/auth',
                    description='Auth code extension',
                    required=False,
                    params=struct_pb2.Struct(
                        fields={
                            '': struct_pb2.Value(string_value='empty-key'),
                            '!': struct_pb2.Value(number_value=2.0),
                            '\U0001f600': struct_pb2.Value(number_value=1.0),
                            'bool_false': struct_pb2.Value(bool_value=False),
                            'bool_true': struct_pb2.Value(bool_value=True),
                            'empty_list': struct_pb2.Value(
                                list_value=struct_pb2.ListValue()
                            ),
                            'empty_str': struct_pb2.Value(string_value=''),
                            'empty_struct': struct_pb2.Value(
                                struct_value=struct_pb2.Struct()
                            ),
                            'mixed_list': struct_pb2.Value(
                                list_value=struct_pb2.ListValue(
                                    values=[
                                        struct_pb2.Value(),
                                        struct_pb2.Value(
                                            null_value=struct_pb2.NULL_VALUE
                                        ),
                                        struct_pb2.Value(string_value=''),
                                        struct_pb2.Value(bool_value=False),
                                        struct_pb2.Value(number_value=-0.0),
                                        struct_pb2.Value(number_value=1e21),
                                        struct_pb2.Value(number_value=1e-7),
                                        struct_pb2.Value(number_value=0.1),
                                        struct_pb2.Value(string_value='ok'),
                                        struct_pb2.Value(
                                            struct_value=struct_pb2.Struct()
                                        ),
                                        struct_pb2.Value(
                                            list_value=struct_pb2.ListValue()
                                        ),
                                    ]
                                )
                            ),
                            'null_val': struct_pb2.Value(
                                null_value=struct_pb2.NULL_VALUE
                            ),
                            'unknown_null': struct_pb2.Value(null_value=999),  # type: ignore[arg-type]
                            'unset': struct_pb2.Value(),
                        }
                    ),
                ),
                AgentExtension(
                    uri='https://example.com/ext/req',
                    required=True,
                ),
            ],
        ),
        security_schemes={
            'apiKey': SecurityScheme(
                api_key_security_scheme=APIKeySecurityScheme(
                    description='API key auth',
                    location='header',
                    name='X-API-Key',
                )
            ),
            'http': SecurityScheme(
                http_auth_security_scheme=HTTPAuthSecurityScheme(
                    description='Bearer token',
                    scheme='bearer',
                    bearer_format='JWT',
                )
            ),
            'mtls': SecurityScheme(
                mtls_security_scheme=MutualTlsSecurityScheme(
                    description='Client cert',
                )
            ),
            'oidc': SecurityScheme(
                open_id_connect_security_scheme=OpenIdConnectSecurityScheme(
                    description='OIDC',
                    open_id_connect_url='https://example.com/.well-known/openid',
                )
            ),
            'oauth_auth': SecurityScheme(
                oauth2_security_scheme=OAuth2SecurityScheme(
                    description='OAuth2 auth code',
                    oauth2_metadata_url='https://example.com/.well-known/oauth',
                    flows=OAuthFlows(
                        authorization_code=AuthorizationCodeOAuthFlow(
                            authorization_url='https://example.com/auth',
                            token_url='https://example.com/token',
                            refresh_url='https://example.com/refresh',
                            scopes={
                                'read': 'Read',
                                'empty': '',
                                'write': 'Write',
                            },
                            pkce_required=True,
                        )
                    ),
                )
            ),
            'oauth_cc': SecurityScheme(
                oauth2_security_scheme=OAuth2SecurityScheme(
                    flows=OAuthFlows(
                        client_credentials=ClientCredentialsOAuthFlow(
                            token_url='https://example.com/token',
                            refresh_url='https://example.com/refresh',
                            scopes={'admin': 'Admin', 'drop': ''},
                        )
                    )
                )
            ),
            'oauth_device': SecurityScheme(
                oauth2_security_scheme=OAuth2SecurityScheme(
                    flows=OAuthFlows(
                        device_code=DeviceCodeOAuthFlow(
                            device_authorization_url='https://example.com/dev',
                            token_url='https://example.com/token',
                            scopes={'scope': 'desc'},
                        )
                    )
                )
            ),
            'oauth_implicit': SecurityScheme(
                oauth2_security_scheme=OAuth2SecurityScheme(
                    flows=OAuthFlows(
                        implicit=ImplicitOAuthFlow(
                            authorization_url='https://example.com/auth',
                            refresh_url='https://example.com/refresh',
                            scopes={'basic': 'Basic'},
                        )
                    )
                )
            ),
            'oauth_password': SecurityScheme(
                oauth2_security_scheme=OAuth2SecurityScheme(
                    flows=OAuthFlows(
                        password=PasswordOAuthFlow(
                            token_url='https://example.com/token',
                            scopes={'all': 'All'},
                        )
                    )
                )
            ),
            'empty_scheme': SecurityScheme(),
        },
        security_requirements=[
            SecurityRequirement(),
            SecurityRequirement(schemes={'empty': StringList(list=[])}),
            SecurityRequirement(
                schemes={
                    '\U0001f600': StringList(list=['', 'read', '']),
                    '!': StringList(list=['write']),
                    'all_empty': StringList(list=['']),
                }
            ),
        ],
        default_input_modes=['', 'text/plain', ''],
        default_output_modes=['application/json'],
        skills=[
            AgentSkill(),
            AgentSkill(
                id='skill-1',
                name='Search',
                description='Search documents',
                tags=['', 'search', 'rag'],
                examples=['', 'find report'],
                input_modes=['text/plain'],
                output_modes=['', 'application/json'],
                security_requirements=[
                    SecurityRequirement(),
                    SecurityRequirement(
                        schemes={
                            'oauth': StringList(list=['read', '']),
                            'empty': StringList(list=[]),
                        }
                    ),
                ],
            ),
        ],
        signatures=[
            AgentCardSignature(
                protected='eyJhbGciOiJFUzI1NiJ9',
                signature='sig-1',
                header=struct_pb2.Struct(
                    fields={'ignored': struct_pb2.Value(string_value='yes')}
                ),
            ),
            AgentCardSignature(
                protected='eyJhbGciOiJFUzI1NiJ9',
                signature='sig-2',
            ),
        ],
    )


def test_all_variants_match_reference_and_rfc8785():
    """Direct JCS output matches MessageToDict + _clean_empty + canonicalize."""
    card = _all_variants_card()
    actual = signing._canonicalize_agent_card(card)
    expected = _reference_canonicalize(card)
    assert actual == expected


def test_empty_card_and_empty_nested_messages_match_reference():
    """Empty cards serialize to 'null' and empty nested submessages are pruned."""
    cards = [
        AgentCard(),
        AgentCard(documentation_url='', icon_url=''),
        AgentCard(provider=AgentProvider()),
        AgentCard(provider=AgentProvider(url='', organization='')),
        AgentCard(capabilities=AgentCapabilities()),
        AgentCard(
            capabilities=AgentCapabilities(
                extensions=[AgentExtension(), AgentExtension(uri='')]
            )
        ),
        AgentCard(supported_interfaces=[AgentInterface()]),
        AgentCard(skills=[AgentSkill()]),
        AgentCard(
            security_schemes={
                'unset': SecurityScheme(),
                'empty_api': SecurityScheme(
                    api_key_security_scheme=APIKeySecurityScheme()
                ),
                'empty_http': SecurityScheme(
                    http_auth_security_scheme=HTTPAuthSecurityScheme()
                ),
                'empty_mtls': SecurityScheme(
                    mtls_security_scheme=MutualTlsSecurityScheme()
                ),
                'empty_oidc': SecurityScheme(
                    open_id_connect_security_scheme=OpenIdConnectSecurityScheme()
                ),
                'empty_oauth': SecurityScheme(
                    oauth2_security_scheme=OAuth2SecurityScheme(
                        flows=OAuthFlows()
                    )
                ),
                'empty_auth_flow': SecurityScheme(
                    oauth2_security_scheme=OAuth2SecurityScheme(
                        flows=OAuthFlows(
                            authorization_code=AuthorizationCodeOAuthFlow(
                                scopes={'k': ''}
                            )
                        )
                    )
                ),
            }
        ),
        AgentCard(
            security_requirements=[
                SecurityRequirement(
                    schemes={'empty': StringList(list=['', ''])}
                )
            ]
        ),
        AgentCard(default_input_modes=['', ''], default_output_modes=['']),
    ]
    for card in cards:
        actual = signing._canonicalize_agent_card(card)
        expected = _reference_canonicalize(card)
        assert actual == expected
        assert actual == 'null'


def test_fallback_matches_fast_path(monkeypatch: pytest.MonkeyPatch):
    """Fallback path produces identical output when schema guard is disabled."""
    card = _all_variants_card()
    expected = signing._canonicalize_agent_card(card)

    monkeypatch.setattr(signing, '_FAST_CARD_SCHEMA', False)
    assert signing._canonicalize_agent_card(card) == expected


def test_nested_struct_50_layers_and_max_depth_boundaries():
    """50-layer nesting succeeds and exact MAX_DEPTH boundary matches baseline."""
    card_50 = _build_nested_struct_card(50)
    assert signing._canonicalize_agent_card(card_50) == _reference_canonicalize(
        card_50
    )

    # AgentCard(1) -> capabilities(2) -> extensions(3) -> ext(4) -> params(5)
    # 123 nested Struct wrappers put the deepest Struct at depth 128 (allowed).
    card_at_limit = _build_nested_struct_card(MAX_DEPTH - 5, leaf='scalar')
    assert signing._canonicalize_agent_card(
        card_at_limit
    ) == _reference_canonicalize(card_at_limit)

    # 124 nested Struct wrappers reach depth 129 -> CanonicalizationError.
    card_past_limit = _build_nested_struct_card(MAX_DEPTH - 4, leaf='scalar')
    with pytest.raises(CanonicalizationError):
        signing._canonicalize_agent_card(card_past_limit)

    # Null scalar inside a depth-128 Struct is allowed (scalars have no depth cap).
    card_null_at_limit = _build_nested_struct_card(MAX_DEPTH - 5, leaf='null')
    assert signing._canonicalize_agent_card(
        card_null_at_limit
    ) == _reference_canonicalize(card_null_at_limit)

    # Empty container leaf at depth 129 must be rejected.
    for empty_leaf in ('empty_struct', 'empty_list'):
        card_empty_leaf = _build_nested_struct_card(
            MAX_DEPTH - 5, leaf=empty_leaf
        )
        with pytest.raises(CanonicalizationError):
            signing._canonicalize_agent_card(card_empty_leaf)


@pytest.mark.parametrize(
    ('bad_value', 'expected_token'),
    [
        (float('nan'), 'NaN'),
        (float('inf'), 'Infinity'),
        (float('-inf'), 'Infinity'),
    ],
)
def test_non_finite_numbers_raise_serialize_to_json_error(
    bad_value: float, expected_token: str
):
    """Non-finite floats in Struct/ListValue raise SerializeToJsonError."""
    params = struct_pb2.Struct()
    params.fields['bad'].number_value = bad_value
    card = AgentCard(
        name='Agent',
        capabilities=AgentCapabilities(
            extensions=[
                AgentExtension(uri='https://example.com/ext', params=params)
            ]
        ),
    )
    with pytest.raises(SerializeToJsonError) as excinfo:
        signing._canonicalize_agent_card(card)
    assert expected_token in str(excinfo.value)

    # Also check inside a ListValue.
    list_params = struct_pb2.Struct()
    list_params.fields['items'].list_value.values.add().number_value = bad_value
    list_card = AgentCard(
        name='Agent',
        capabilities=AgentCapabilities(
            extensions=[
                AgentExtension(
                    uri='https://example.com/ext', params=list_params
                )
            ]
        ),
    )
    with pytest.raises(SerializeToJsonError) as excinfo_list:
        signing._canonicalize_agent_card(list_card)
    assert expected_token in str(excinfo_list.value)


def test_sign_and_verify_end_to_end_asymmetric_and_multisig():
    """End-to-end signing and verification with multiple signatures and Unicode."""
    private_key = ec.generate_private_key(ec.SECP256R1())
    public_key = private_key.public_key()
    card = _all_variants_card()

    existing_protected = base64url_encode(
        json.dumps({'alg': 'HS256', 'kid': 'old'}).encode('utf-8')
    ).decode('utf-8')
    card.signatures.insert(
        0, AgentCardSignature(protected=existing_protected, signature='stale')
    )

    signer = signing.create_agent_card_signer(
        signing_key=private_key,
        protected_header={
            'alg': 'ES256',
            'kid': 'key-1',
            'jku': None,
            'typ': 'JOSE',
        },
    )
    signed = signer(card)
    assert len(signed.signatures) == 4

    verifier = signing.create_signature_verifier(
        lambda kid, jku: public_key, ['ES256']
    )
    verifier(signed)


def test_required_field_warning_preserved(caplog: pytest.LogCaptureFixture):
    """Missing required fields still emit the proto_utils warning."""
    card = AgentCard(name='Partial')
    with caplog.at_level(logging.WARNING, logger='a2a.utils.proto_utils'):
        result = signing._canonicalize_agent_card(card)
    assert result == '{"name":"Partial"}'
    assert any(
        'AgentCard is not spec-compliant' in rec.getMessage()
        for rec in caplog.records
    )
    assert signing._FAST_CARD_SCHEMA is True
    # Sanity check descriptor expectations match actual descriptor field counts.
    assert all(
        len(desc.fields) == count
        for desc, count in signing._EXPECTED_CARD_FIELD_COUNTS
    )
    assert isinstance(signing._serialize_agent_card_jcs(AgentCard()), str)
