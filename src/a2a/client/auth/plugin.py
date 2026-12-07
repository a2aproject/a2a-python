from __future__ import annotations

import logging

from typing import TYPE_CHECKING

from a2a.plugins.base import ClientPlugin


if TYPE_CHECKING:
    from a2a.client.auth.credentials import CredentialService
    from a2a.plugins.types import ClientRequest
    from a2a.types.a2a_pb2 import SecurityScheme


logger = logging.getLogger(__name__)


def _header_spec(scheme: SecurityScheme) -> tuple[str, bool] | None:
    """Returns `(header_name, is_bearer)` if `scheme` is supported, else None."""
    if (
        (
            scheme.HasField('http_auth_security_scheme')
            and scheme.http_auth_security_scheme.scheme.lower() == 'bearer'
        )
        or scheme.HasField('oauth2_security_scheme')
        or scheme.HasField('open_id_connect_security_scheme')
    ):
        return ('Authorization', True)
    if (
        scheme.HasField('api_key_security_scheme')
        and scheme.api_key_security_scheme.location.lower() == 'header'
    ):
        name = scheme.api_key_security_scheme.name
        if not name:
            logger.warning(
                'Skipping API key security scheme with empty header name.'
            )
            return None
        return (name, False)
    return None


class AuthPlugin(ClientPlugin):
    """A client plugin that automatically attaches authentication headers.

    Inspects the remote agent's `AgentCard.security_requirements` and
    `security_schemes`, retrieves credentials from `CredentialService` for
    supported header-based schemes, and attaches the first matching credential
    onto a shallow copy of `request.context` with a new `service_parameters`
    dict (leaving a reused `ClientCallContext`'s `service_parameters`
    unmodified while keeping `state` shared).
    """

    name = 'auth'

    def __init__(self, credential_service: CredentialService) -> None:
        self._credential_service = credential_service

    async def before_client_request(self, request: ClientRequest) -> None:
        """Applies authentication headers to the request if credentials exist."""
        agent_card = request.agent_card

        # Proto3 repeated fields (security_requirements) and maps
        # (security_schemes) do not track presence; HasField() raises ValueError.
        if (
            not agent_card.security_requirements
            or not agent_card.security_schemes
        ):
            return

        for requirement in agent_card.security_requirements:
            for scheme_name in requirement.schemes:
                if scheme_name not in agent_card.security_schemes:
                    continue
                spec = _header_spec(agent_card.security_schemes[scheme_name])
                if spec is None:
                    # Other schemes (e.g. query/cookie API keys, mTLS) are skipped.
                    continue
                credential = await self._credential_service.get_credentials(
                    scheme_name, request.context
                )
                if not credential:
                    continue
                header_name, is_bearer = spec
                header_value = (
                    f'Bearer {credential}' if is_bearer else credential
                )
                params = dict(request.context.service_parameters or {})
                params[header_name] = header_value
                request.context = request.context.model_copy(
                    update={'service_parameters': params}
                )
                logger.debug(
                    "Added %s for scheme '%s'.",
                    'Bearer token' if is_bearer else 'API Key Header',
                    scheme_name,
                )
                return
