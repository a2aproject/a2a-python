import binascii
import json
import logging
import re

from collections.abc import Callable
from typing import Any, TypedDict, cast


try:
    from jwt import api_jws
    from jwt.algorithms import get_default_algorithms
    from jwt.api_jwk import PyJWK
    from jwt.utils import base64url_decode, base64url_encode
except ImportError as e:
    raise ImportError(
        'A2A Signing requires PyJWT to be installed. '
        'Install with: '
        "'pip install a2a-sdk[signing]'"
    ) from e

from a2a.types import AgentCard, AgentCardSignature
from a2a.utils._jcs import CanonicalizationError, canonicalize
from a2a.utils.proto_utils import (
    message_to_canonical_dict,
    warn_on_missing_required_fields,
)


logger = logging.getLogger(__name__)

_BASE64URL_RE = re.compile(r'^[A-Za-z0-9_-]+$')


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
    alg: str
    """ Algorithm used for signing (must be a supported non-'none' JWS alg). """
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
    """Creates a function that signs an AgentCard and adds the signature in place.

    Args:
        signing_key: The private key for signing.
        protected_header: The protected header parameters. Must specify a
            supported non-``none`` ``alg`` and must not include unsupported
            JWS extensions (``crit``, ``b64``).
        header: Unprotected header parameters.

    Returns:
        A callable that takes an AgentCard, appends a signature in place, and
        returns it. The callable raises ``CanonicalizationError`` if the card
        cannot be canonicalized.

    Raises:
        ValueError: If ``protected_header`` has a missing, unsupported, or
            ``none`` ``alg``, or contains unsupported ``crit`` / ``b64``
            parameters.
    """
    algorithm = protected_header.get('alg')
    if (
        not isinstance(algorithm, str)
        or not algorithm
        or algorithm.lower() == 'none'
    ):
        raise ValueError(
            "protected_header must specify a supported non-'none' 'alg' parameter."
        )
    supported_algorithms = get_default_algorithms()
    if algorithm not in supported_algorithms:
        raise ValueError(f'Unsupported JWS signing algorithm: {algorithm!r}.')
    if 'crit' in protected_header or 'b64' in protected_header:
        raise ValueError(
            "protected_header must not contain unsupported 'crit' or 'b64' parameters."
        )

    def agent_card_signer(agent_card: AgentCard) -> AgentCard:
        """Signs agent card in place and appends the signature."""
        canonical_payload = _canonicalize_agent_card(agent_card)

        # The JWS payload has to be the canonical bytes themselves. Handing a
        # parsed dict to the JWT layer would let PyJWT re-serialize it with its
        # own json.dumps, which escapes non-ASCII, so the bytes signed would
        # differ from the bytes the verifier canonicalizes and checks.
        jws_string = api_jws.encode(
            payload=canonical_payload.encode('utf-8'),
            key=signing_key,
            algorithm=algorithm,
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

    Security notes:
        - ``jku`` comes from the untrusted JWS protected header. If your
          ``key_provider`` fetches remote JWKS using ``jku``, it MUST strictly
          allowlist trusted origins/URLs to prevent SSRF and self-hosted key
          forgery.
        - Verification covers only schema-defined fields on the parsed
          ``AgentCard`` protobuf message. Unknown keys discarded during lenient
          JSON parsing are not covered by verification, and cards signed over
          unknown fields fail verification closed.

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
            if not _BASE64URL_RE.match(
                agent_card_signature.protected
            ) or not _BASE64URL_RE.match(agent_card_signature.signature):
                continue

            try:
                protected_header_json = base64url_decode(
                    agent_card_signature.protected.encode('ascii')
                ).decode('utf-8')
                protected_header = json.loads(protected_header_json)
            except (
                binascii.Error,
                UnicodeDecodeError,
                ValueError,
                RecursionError,
            ):
                continue

            if not isinstance(protected_header, dict):
                continue

            # RFC 7515 §4.1.11 / RFC 7797: reject critical extensions we do not
            # implement and detached/unencoded payload mode (`b64: false`).
            if 'crit' in protected_header or 'b64' in protected_header:
                continue

            kid = protected_header.get('kid')
            jku = protected_header.get('jku')
            if (kid is not None and not isinstance(kid, str)) or (
                jku is not None and not isinstance(jku, str)
            ):
                continue

            try:
                verification_key = key_provider(kid, jku)
                token = f'{agent_card_signature.protected}.{encoded_payload}.{agent_card_signature.signature}'
                api_jws.decode(
                    jwt=token,
                    key=verification_key,
                    algorithms=algorithms,
                )
                # Found a valid signature, exit the loop and function
                break
            except Exception as e:  # noqa: BLE001
                # Key lookup errors, mismatched key/alg types (e.g. HMAC alg
                # with an EC key object), or invalid signatures skip only this
                # signature so later valid signatures still get checked.
                logger.debug(
                    'Skipping signature that failed verification: %s', e
                )
                continue
        else:
            # This block runs only if the loop completes without a break
            raise InvalidSignaturesError('No valid signature found')

    return signature_verifier


def _canonicalize_agent_card(agent_card: AgentCard) -> str:
    """Canonicalizes the Agent Card JSON according to A2A §8.4.1 and RFC 8785 (JCS)."""
    warn_on_missing_required_fields(
        agent_card, 'agent_card passed to _canonicalize_agent_card:'
    )
    card_dict = cast(
        'dict[str, Any]',
        message_to_canonical_dict(
            agent_card,
            depth=1,
            skip_fields=frozenset({'signatures'}),
        ),
    )
    return canonicalize(card_dict)
