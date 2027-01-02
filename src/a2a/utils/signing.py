import binascii
import json
import math

from collections.abc import Callable
from typing import Any, TypeVar, TypedDict

from google.protobuf import struct_pb2
from google.protobuf.json_format import MessageToDict, SerializeToJsonError


try:
    import jwt

    from jwt import api_jws
    from jwt.api_jwk import PyJWK
    from jwt.exceptions import PyJWTError
    from jwt.utils import base64url_decode, base64url_encode
except ImportError as e:
    raise ImportError(
        'A2A Signing requires PyJWT to be installed. '
        'Install with: '
        "'pip install a2a-sdk[signing]'"
    ) from e

from a2a.types import AgentCard, AgentCardSignature
from a2a.types.a2a_pb2 import (
    APIKeySecurityScheme,
    AgentCapabilities,
    AgentExtension,
    AgentInterface,
    AgentProvider,
    AgentSkill,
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
    SecurityRequirement,
    SecurityScheme,
    StringList,
)
from a2a.utils._jcs import MAX_DEPTH, CanonicalizationError, canonicalize
from a2a.utils.proto_utils import warn_on_missing_required_fields


class SignatureVerificationError(Exception):
    """Base exception for signature verification errors."""


class NoSignatureError(SignatureVerificationError):
    """Exception raised when no signature is found on an AgentCard."""


class InvalidSignaturesError(SignatureVerificationError):
    """Exception raised when all signatures are invalid."""


class ProtectedHeader(TypedDict):
    """Protected header parameters for JWS (JSON Web Signature)."""

    kid: str
    """ Key identifier. """
    alg: str | None
    """ Algorithm used for signing. """
    jku: str | None
    """ JSON Web Key Set URL. """
    typ: str | None
    """ Token type.

    Best practice: SHOULD be "JOSE" for JWS tokens.
    """


def create_agent_card_signer(
    signing_key: PyJWK | str | bytes,
    protected_header: ProtectedHeader,
    header: dict[str, Any] | None = None,
) -> Callable[[AgentCard], AgentCard]:
    """Creates a function that signs an AgentCard and adds the signature.

    The returned function appends the signature to the card it is given, in
    place, so call it on a copy if the original must stay unchanged.

    Args:
        signing_key: The private key for signing.
        protected_header: The protected header parameters.
        header: Unprotected header parameters.

    Returns:
        A callable that takes an AgentCard and returns the modified AgentCard with a signature.
    """

    def agent_card_signer(agent_card: AgentCard) -> AgentCard:
        """Signs agent card."""
        canonical_payload = _canonicalize_agent_card(agent_card)

        # The JWS payload has to be the canonical bytes themselves. Handing a
        # parsed dict to the JWT layer would let PyJWT re-serialize it with its
        # own json.dumps, which escapes non-ASCII, so the bytes signed would
        # differ from the bytes the verifier canonicalizes and checks.
        jws_string = api_jws.encode(
            payload=canonical_payload.encode('utf-8'),
            key=signing_key,
            algorithm=protected_header.get('alg', 'HS256'),
            headers=dict(protected_header),
        )

        # The result is a compact serialization: HEADER.PAYLOAD.SIGNATURE
        protected, _, signature = jws_string.split('.')

        agent_card_signature = AgentCardSignature(
            header=header,
            protected=protected,
            signature=signature,
        )

        agent_card.signatures.append(agent_card_signature)
        return agent_card

    return agent_card_signer


def create_signature_verifier(
    key_provider: Callable[[str | None, str | None], PyJWK | str | bytes],
    algorithms: list[str],
) -> Callable[[AgentCard], None]:
    """Creates a function that verifies the signatures on an AgentCard.

    The verifier succeeds if at least one signature is valid. Otherwise, it raises an error.

    Args:
        key_provider: A callable that accepts a key ID (kid) and a JWK Set URL (jku) and returns the verification key.
                      This function is responsible for fetching the correct key for a given signature.
        algorithms: A list of acceptable algorithms (e.g., ['ES256', 'RS256']) for verification used to prevent algorithm confusion attacks.

    Returns:
        A function that takes an AgentCard as input, and raises an error if none of the signatures are valid.
    """

    def signature_verifier(
        agent_card: AgentCard,
    ) -> None:
        """Verifies agent card signatures."""
        if not agent_card.signatures:
            raise NoSignatureError('AgentCard has no signatures to verify.')

        # The canonical form does not depend on which signature is being
        # checked, so it is computed once. A card with no canonical form has no
        # verifiable signature, and reporting that as InvalidSignaturesError
        # keeps every failure on this path a SignatureVerificationError.
        try:
            canonical_payload = _canonicalize_agent_card(agent_card)
        except CanonicalizationError as e:
            raise InvalidSignaturesError(
                'AgentCard cannot be canonicalized for verification'
            ) from e
        encoded_payload = base64url_encode(
            canonical_payload.encode('utf-8')
        ).decode('utf-8')

        for agent_card_signature in agent_card.signatures:
            try:
                # get verification key
                protected_header_json = base64url_decode(
                    agent_card_signature.protected.encode('utf-8')
                ).decode('utf-8')
                protected_header = json.loads(protected_header_json)
            except (binascii.Error, UnicodeDecodeError, json.JSONDecodeError):
                continue

            if not isinstance(protected_header, dict):
                continue

            try:
                kid = protected_header.get('kid')
                jku = protected_header.get('jku')
                verification_key = key_provider(kid, jku)

                token = f'{agent_card_signature.protected}.{encoded_payload}.{agent_card_signature.signature}'
                jwt.decode(
                    jwt=token,
                    key=verification_key,
                    algorithms=algorithms,
                )
                # Found a valid signature, exit the loop and function
                break
            except PyJWTError:
                continue
        else:
            # This block runs only if the loop completes without a break
            raise InvalidSignaturesError('No valid signature found')

    return signature_verifier


def _clean_empty(d: Any, depth: int = 1) -> Any:
    """Recursively remove empty strings, lists and dicts from a dictionary.

    Depth is bounded for the same reason canonicalization is: nesting reaches
    this function from `AgentExtension.params`, and without the bound a deeply
    nested card exhausts the interpreter stack here, before the canonicalizer
    ever gets the chance to reject it. `depth` counts open containers on the
    path to `d`, the outermost at 1, and matches `_jcs.MAX_DEPTH`'s rule.
    """
    if isinstance(d, (dict, list)) and depth > MAX_DEPTH:
        raise CanonicalizationError(
            f'nesting exceeds the maximum depth of {MAX_DEPTH}'
        )
    if isinstance(d, dict):
        cleaned_dict = {
            k: cleaned_v
            for k, v in d.items()
            if (cleaned_v := _clean_empty(v, depth + 1)) is not None
        }
        return cleaned_dict or None
    if isinstance(d, list):
        cleaned_list = [
            cleaned_v
            for v in d
            if (cleaned_v := _clean_empty(v, depth + 1)) is not None
        ]
        return cleaned_list or None
    if isinstance(d, str) and not d:
        return None
    return d


_EXPECTED_CARD_FIELD_COUNTS: tuple[tuple[Any, int], ...] = (
    (AgentCard.DESCRIPTOR, 14),
    (AgentInterface.DESCRIPTOR, 4),
    (AgentProvider.DESCRIPTOR, 2),
    (AgentCapabilities.DESCRIPTOR, 4),
    (AgentExtension.DESCRIPTOR, 4),
    (AgentSkill.DESCRIPTOR, 8),
    (SecurityRequirement.DESCRIPTOR, 1),
    (StringList.DESCRIPTOR, 1),
    (SecurityScheme.DESCRIPTOR, 5),
    (APIKeySecurityScheme.DESCRIPTOR, 3),
    (HTTPAuthSecurityScheme.DESCRIPTOR, 3),
    (OAuth2SecurityScheme.DESCRIPTOR, 3),
    (OAuthFlows.DESCRIPTOR, 5),
    (AuthorizationCodeOAuthFlow.DESCRIPTOR, 5),
    (ClientCredentialsOAuthFlow.DESCRIPTOR, 3),
    (DeviceCodeOAuthFlow.DESCRIPTOR, 4),
    (ImplicitOAuthFlow.DESCRIPTOR, 3),
    (PasswordOAuthFlow.DESCRIPTOR, 3),
    (OpenIdConnectSecurityScheme.DESCRIPTOR, 2),
    (MutualTlsSecurityScheme.DESCRIPTOR, 1),
)

_FAST_CARD_SCHEMA = all(
    len(desc.fields) == count for desc, count in _EXPECTED_CARD_FIELD_COUNTS
)

_OAUTH_FLOW_KEYS: dict[str, str] = {
    'authorization_code': 'authorizationCode',
    'client_credentials': 'clientCredentials',
    'device_code': 'deviceCode',
    'implicit': 'implicit',
    'password': 'password',
}

_SECURITY_SCHEME_KEYS: dict[str, str] = {
    'api_key_security_scheme': 'apiKeySecurityScheme',
    'http_auth_security_scheme': 'httpAuthSecurityScheme',
    'mtls_security_scheme': 'mtlsSecurityScheme',
    'oauth2_security_scheme': 'oauth2SecurityScheme',
    'open_id_connect_security_scheme': 'openIdConnectSecurityScheme',
}


_T = TypeVar('_T')
_encode_str: Callable[[str], str] = json.JSONEncoder(ensure_ascii=False).encode


def _sort_utf16_items(items: list[tuple[str, _T]]) -> list[tuple[str, _T]]:
    """Sorts (key, value) pairs by UTF-16 code unit order per RFC 8785."""
    try:
        return sorted(items, key=lambda kv: kv[0].encode('utf-16-be'))
    except UnicodeEncodeError as e:
        raise CanonicalizationError(
            'object key contains text that is not valid Unicode'
        ) from e


def _append_field(
    out: list[str], start: int, key_colon: str, encoded: str
) -> None:
    if len(out) > start + 1:
        out.append(',')
    out.append(key_colon)
    out.append(encoded)


def _append_str_list(
    out: list[str], start: int, key_colon: str, values: Any
) -> None:
    if not values:
        return
    items = [_encode_str(v) for v in values if v]
    if items:
        if len(out) > start + 1:
            out.append(',')
        out.append(key_colon)
        out.append('[')
        out.append(','.join(items))
        out.append(']')


def _append_str_map(out: list[str], start: int, mapping: Any) -> None:
    if not mapping:
        return
    items = [(k, v) for k, v in mapping.items() if v]
    if not items:
        return
    if len(items) > 1:
        items = _sort_utf16_items(items)
    if len(out) > start + 1:
        out.append(',')
    out.append('"scopes":{')
    out.append(','.join(f'{_encode_str(k)}:{_encode_str(v)}' for k, v in items))
    out.append('}')


def _write_security_requirements(requirements: Any, out: list[str]) -> None:
    """Writes repeated SecurityRequirement messages directly to JCS."""
    if not requirements:
        return
    start = len(out)
    out.append('[')
    for req in requirements:
        schemes = req.schemes
        if not schemes:
            continue
        entries: list[tuple[str, list[str]]] = []
        for k, string_list in schemes.items():
            cleaned = [v for v in string_list.list if v]
            if cleaned:
                entries.append((k, cleaned))
        if not entries:
            continue
        if len(entries) > 1:
            entries = _sort_utf16_items(entries)
        if len(out) > start + 1:
            out.append(',')
        out.append('{"schemes":{')
        out.append(
            ','.join(
                f'{_encode_str(k)}:{{"list":[{",".join(_encode_str(v) for v in vals)}]}}'
                for k, vals in entries
            )
        )
        out.append('}}')
    if len(out) == start + 1:
        del out[start:]
    else:
        out.append(']')


def _append_optional_str(
    out: list[str], start: int, key_colon: str, value: str
) -> None:
    if value:
        _append_field(out, start, key_colon, _encode_str(value))


def _finish_object(out: list[str], start: int) -> None:
    if len(out) == start + 1:
        del out[start:]
    else:
        out.append('}')


def _write_oauth_flow(flow: Any, flow_kind: str, out: list[str]) -> None:
    """Writes an OAuth flow message directly to JCS."""
    start = len(out)
    out.append('{')
    if flow_kind == 'authorization_code':
        _append_optional_str(
            out, start, '"authorizationUrl":', flow.authorization_url
        )
        if flow.pkce_required:
            _append_field(out, start, '"pkceRequired":', 'true')
    elif flow_kind == 'device_code':
        _append_optional_str(
            out,
            start,
            '"deviceAuthorizationUrl":',
            flow.device_authorization_url,
        )
    elif flow_kind == 'implicit':
        _append_optional_str(
            out, start, '"authorizationUrl":', flow.authorization_url
        )
    _append_optional_str(out, start, '"refreshUrl":', flow.refresh_url)
    _append_str_map(out, start, flow.scopes)
    if flow_kind != 'implicit':
        _append_optional_str(out, start, '"tokenUrl":', flow.token_url)
    _finish_object(out, start)


def _write_oauth_flows(flows: Any, out: list[str]) -> None:
    """Writes OAuthFlows directly to JCS."""
    flow_kind = flows.WhichOneof('flow')
    if flow_kind is None:
        return
    sub: list[str] = []
    _write_oauth_flow(getattr(flows, flow_kind), flow_kind, sub)
    if sub:
        out.append('{')
        out.append(f'"{_OAUTH_FLOW_KEYS[flow_kind]}":')
        out.extend(sub)
        out.append('}')


def _write_oauth2_security_scheme(
    scheme: OAuth2SecurityScheme, out: list[str], start: int
) -> None:
    """Writes an OAuth2SecurityScheme message directly to JCS."""
    _append_optional_str(out, start, '"description":', scheme.description)
    if scheme.HasField('flows'):
        flows_sub: list[str] = []
        _write_oauth_flows(scheme.flows, flows_sub)
        if flows_sub:
            _append_field(out, start, '"flows":', ''.join(flows_sub))
    _append_optional_str(
        out, start, '"oauth2MetadataUrl":', scheme.oauth2_metadata_url
    )


def _write_security_scheme_body(
    scheme: SecurityScheme, scheme_kind: str, out: list[str]
) -> None:
    """Writes the inner body of a SecurityScheme variant directly to JCS."""
    start = len(out)
    out.append('{')
    if scheme_kind == 'api_key_security_scheme':
        s = scheme.api_key_security_scheme
        _append_optional_str(out, start, '"description":', s.description)
        _append_optional_str(out, start, '"location":', s.location)
        _append_optional_str(out, start, '"name":', s.name)
    elif scheme_kind == 'http_auth_security_scheme':
        s = scheme.http_auth_security_scheme
        _append_optional_str(out, start, '"bearerFormat":', s.bearer_format)
        _append_optional_str(out, start, '"description":', s.description)
        _append_optional_str(out, start, '"scheme":', s.scheme)
    elif scheme_kind == 'oauth2_security_scheme':
        _write_oauth2_security_scheme(scheme.oauth2_security_scheme, out, start)
    elif scheme_kind == 'open_id_connect_security_scheme':
        s = scheme.open_id_connect_security_scheme
        _append_optional_str(out, start, '"description":', s.description)
        _append_optional_str(
            out, start, '"openIdConnectUrl":', s.open_id_connect_url
        )
    else:
        _append_optional_str(
            out,
            start,
            '"description":',
            scheme.mtls_security_scheme.description,
        )
    _finish_object(out, start)


def _write_security_scheme(scheme: Any, out: list[str]) -> None:
    """Writes a SecurityScheme message directly to JCS."""
    scheme_kind = scheme.WhichOneof('scheme')
    if scheme_kind is None:
        return
    sub: list[str] = []
    _write_security_scheme_body(scheme, scheme_kind, sub)
    if sub:
        out.append('{')
        out.append(f'"{_SECURITY_SCHEME_KEYS[scheme_kind]}":')
        out.extend(sub)
        out.append('}')


def _write_security_schemes(schemes: Any, out: list[str]) -> None:
    """Writes AgentCard.security_schemes map directly to JCS."""
    if not schemes:
        return
    entries: list[tuple[str, str]] = []
    for k, scheme in schemes.items():
        sub: list[str] = []
        _write_security_scheme(scheme, sub)
        if sub:
            entries.append((k, ''.join(sub)))
    if not entries:
        return
    if len(entries) > 1:
        entries = _sort_utf16_items(entries)
    out.append('{')
    out.append(','.join(f'{_encode_str(k)}:{v}' for k, v in entries))
    out.append('}')


def _append_prefixed(out: list[str], prefix: str, text: str) -> None:
    if prefix:
        out.append(prefix)
    out.append(text)


def _write_value(
    value: struct_pb2.Value,
    out: list[str],
    depth: int,
    prefix: str = '',
) -> bool:
    """Writes a google.protobuf.Value directly to JCS, omitting empties."""
    kind = value.WhichOneof('kind')
    if kind is None or kind == 'null_value':
        return False
    if kind == 'string_value':
        text = value.string_value
        if not text:
            return False
        _append_prefixed(out, prefix, _encode_str(text))
        return True
    if kind == 'number_value':
        num = value.number_value
        if not math.isfinite(num):
            kind_str = 'NaN' if math.isnan(num) else 'Infinity'
            raise SerializeToJsonError(
                'Failed to serialize params field: '
                f'Fail to serialize {kind_str} for Value.number_value, '
                'which would parse as string_value.'
            )
        _append_prefixed(out, prefix, canonicalize(num))
    elif kind == 'bool_value':
        _append_prefixed(out, prefix, 'true' if value.bool_value else 'false')
    else:
        sub: list[str] = []
        if kind == 'struct_value':
            _write_struct(value.struct_value, sub, depth)
        else:
            _write_list(value.list_value, sub, depth)
        if not sub:
            return False
        if prefix:
            out.append(prefix)
        out.extend(sub)
    return True


def _write_list(
    list_value: struct_pb2.ListValue, out: list[str], depth: int
) -> None:
    """Writes a google.protobuf.ListValue directly to JCS, bounded by MAX_DEPTH."""
    if depth > MAX_DEPTH:
        raise CanonicalizationError(
            f'nesting exceeds the maximum depth of {MAX_DEPTH}'
        )
    values = list_value.values
    if not values:
        return
    start = len(out)
    out.append('[')
    for item in values:
        sep = '' if len(out) == start + 1 else ','
        _write_value(item, out, depth + 1, sep)
    if len(out) == start + 1:
        del out[start:]
    else:
        out.append(']')


def _write_struct(
    struct: struct_pb2.Struct, out: list[str], depth: int
) -> None:
    """Writes a google.protobuf.Struct directly to JCS, bounded by MAX_DEPTH."""
    if depth > MAX_DEPTH:
        raise CanonicalizationError(
            f'nesting exceeds the maximum depth of {MAX_DEPTH}'
        )
    fields = struct.fields
    if not fields:
        return
    items = list(fields.items())
    if len(items) > 1:
        items = _sort_utf16_items(items)
    start = len(out)
    out.append('{')
    for key, value in items:
        sep = '' if len(out) == start + 1 else ','
        _write_value(value, out, depth + 1, f'{sep}{_encode_str(key)}:')
    if len(out) == start + 1:
        del out[start:]
    else:
        out.append('}')


def _write_extension(
    extension: AgentExtension,
    out: list[str],
    prefix: str = '',
) -> None:
    """Writes an AgentExtension message directly to JCS."""
    start = len(out)
    out.append('{')
    _append_optional_str(out, start, '"description":', extension.description)
    if extension.HasField('params'):
        params_sub: list[str] = []
        _write_struct(extension.params, params_sub, 5)
        if params_sub:
            _append_field(out, start, '"params":', ''.join(params_sub))
    if extension.required:
        _append_field(out, start, '"required":', 'true')
    _append_optional_str(out, start, '"uri":', extension.uri)
    if len(out) == start + 1:
        del out[start:]
    else:
        if prefix:
            out[start] = ',{'
        out.append('}')


def _write_capabilities(caps: AgentCapabilities, out: list[str]) -> None:
    """Writes AgentCapabilities directly to JCS."""
    start = len(out)
    out.append('{')
    if caps.HasField('extended_agent_card'):
        _append_field(
            out,
            start,
            '"extendedAgentCard":',
            'true' if caps.extended_agent_card else 'false',
        )
    extensions = caps.extensions
    if extensions:
        ext_start = len(out)
        if len(out) > start + 1:
            out.append(',')
        out.append('"extensions":[')
        ext_mark = len(out)
        for ext in extensions:
            sep = '' if len(out) == ext_mark else ','
            _write_extension(ext, out, sep)
        if len(out) == ext_mark:
            del out[ext_start:]
        else:
            out.append(']')
    if caps.HasField('push_notifications'):
        _append_field(
            out,
            start,
            '"pushNotifications":',
            'true' if caps.push_notifications else 'false',
        )
    if caps.HasField('streaming'):
        _append_field(
            out,
            start,
            '"streaming":',
            'true' if caps.streaming else 'false',
        )
    _finish_object(out, start)


def _write_skill(
    skill: AgentSkill,
    out: list[str],
    prefix: str = '',
) -> None:
    """Writes an AgentSkill message directly to JCS."""
    start = len(out)
    out.append('{')
    _append_optional_str(out, start, '"description":', skill.description)
    _append_str_list(out, start, '"examples":', skill.examples)
    _append_optional_str(out, start, '"id":', skill.id)
    _append_str_list(out, start, '"inputModes":', skill.input_modes)
    _append_optional_str(out, start, '"name":', skill.name)
    _append_str_list(out, start, '"outputModes":', skill.output_modes)
    if skill.security_requirements:
        req_sub: list[str] = []
        _write_security_requirements(skill.security_requirements, req_sub)
        if req_sub:
            _append_field(
                out, start, '"securityRequirements":', ''.join(req_sub)
            )
    _append_str_list(out, start, '"tags":', skill.tags)
    if len(out) == start + 1:
        del out[start:]
    else:
        if prefix:
            out[start] = ',{'
        out.append('}')


def _write_interface(
    interface: AgentInterface,
    out: list[str],
    prefix: str = '',
) -> None:
    """Writes an AgentInterface message directly to JCS."""
    start = len(out)
    out.append('{')
    _append_optional_str(
        out, start, '"protocolBinding":', interface.protocol_binding
    )
    _append_optional_str(
        out, start, '"protocolVersion":', interface.protocol_version
    )
    _append_optional_str(out, start, '"tenant":', interface.tenant)
    _append_optional_str(out, start, '"url":', interface.url)
    if len(out) == start + 1:
        del out[start:]
    else:
        if prefix:
            out[start] = ',{'
        out.append('}')


def _write_provider(provider: AgentProvider, out: list[str]) -> None:
    """Writes an AgentProvider message directly to JCS."""
    start = len(out)
    out.append('{')
    _append_optional_str(out, start, '"organization":', provider.organization)
    _append_optional_str(out, start, '"url":', provider.url)
    _finish_object(out, start)


def _write_skills(skills: Any, out: list[str], start: int) -> None:
    """Writes repeated AgentSkill messages directly to JCS."""
    if not skills:
        return
    skills_start = len(out)
    if len(out) > start + 1:
        out.append(',')
    out.append('"skills":[')
    skills_mark = len(out)
    for skill in skills:
        sep = '' if len(out) == skills_mark else ','
        _write_skill(skill, out, sep)
    if len(out) == skills_mark:
        del out[skills_start:]
    else:
        out.append(']')


def _write_interfaces(interfaces: Any, out: list[str], start: int) -> None:
    """Writes repeated AgentInterface messages directly to JCS."""
    if not interfaces:
        return
    iface_start = len(out)
    if len(out) > start + 1:
        out.append(',')
    out.append('"supportedInterfaces":[')
    iface_mark = len(out)
    for interface in interfaces:
        sep = '' if len(out) == iface_mark else ','
        _write_interface(interface, out, sep)
    if len(out) == iface_mark:
        del out[iface_start:]
    else:
        out.append(']')


def _serialize_agent_card_jcs(agent_card: AgentCard) -> str:
    """Serializes AgentCard directly to canonical RFC 8785 JCS, skipping signatures."""
    out: list[str] = []
    start = 0
    out.append('{')

    if agent_card.HasField('capabilities'):
        caps_sub: list[str] = []
        _write_capabilities(agent_card.capabilities, caps_sub)
        if caps_sub:
            _append_field(out, start, '"capabilities":', ''.join(caps_sub))

    _append_str_list(
        out, start, '"defaultInputModes":', agent_card.default_input_modes
    )
    _append_str_list(
        out, start, '"defaultOutputModes":', agent_card.default_output_modes
    )
    _append_optional_str(out, start, '"description":', agent_card.description)
    _append_optional_str(
        out, start, '"documentationUrl":', agent_card.documentation_url
    )
    _append_optional_str(out, start, '"iconUrl":', agent_card.icon_url)
    _append_optional_str(out, start, '"name":', agent_card.name)

    if agent_card.HasField('provider'):
        provider_sub: list[str] = []
        _write_provider(agent_card.provider, provider_sub)
        if provider_sub:
            _append_field(out, start, '"provider":', ''.join(provider_sub))

    if agent_card.security_requirements:
        req_sub: list[str] = []
        _write_security_requirements(agent_card.security_requirements, req_sub)
        if req_sub:
            _append_field(
                out, start, '"securityRequirements":', ''.join(req_sub)
            )

    if agent_card.security_schemes:
        schemes_sub: list[str] = []
        _write_security_schemes(agent_card.security_schemes, schemes_sub)
        if schemes_sub:
            _append_field(
                out, start, '"securitySchemes":', ''.join(schemes_sub)
            )

    _write_skills(agent_card.skills, out, start)
    _write_interfaces(agent_card.supported_interfaces, out, start)
    _append_optional_str(out, start, '"version":', agent_card.version)

    if len(out) == start + 1:
        return 'null'

    out.append('}')
    canonical = ''.join(out)
    try:
        canonical.encode('utf-8')
    except UnicodeEncodeError as e:
        raise CanonicalizationError(
            'value contains text that is not valid Unicode'
        ) from e
    return canonical


def _canonicalize_agent_card(agent_card: AgentCard) -> str:
    """Canonicalizes the Agent Card JSON according to RFC 8785 (JCS)."""
    warn_on_missing_required_fields(
        agent_card, 'agent_card passed to _canonicalize_agent_card:'
    )
    if _FAST_CARD_SCHEMA and type(agent_card) is AgentCard:
        return _serialize_agent_card_jcs(agent_card)

    card_dict = MessageToDict(
        agent_card,
    )
    # Remove signatures field if present
    card_dict.pop('signatures', None)

    # Recursively remove empty values
    cleaned_dict = _clean_empty(card_dict)
    return canonicalize(cleaned_dict)
