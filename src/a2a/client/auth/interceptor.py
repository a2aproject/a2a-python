import logging  # noqa: I001

from a2a.client.auth.credentials import CredentialService
from a2a.client.client import ClientCallContext
from a2a.client.interceptors import (
    AfterArgs,
    BeforeArgs,
    ClientCallInterceptor,
)
from a2a.types.a2a_pb2 import AgentCard, SecurityRequirement, SecurityScheme

logger = logging.getLogger(__name__)


def _get_auth_header(
    scheme: SecurityScheme, credential: str
) -> tuple[str, str] | None:
    """Returns the header that carries a credential for a security scheme.

    API keys in a query or cookie, and HTTP schemes other than Bearer, are not
    supported and return None.
    """
    # OAuth2 and OIDC schemes are implicitly Bearer.
    if (
        scheme.HasField('oauth2_security_scheme')
        or scheme.HasField('open_id_connect_security_scheme')
        or (
            scheme.HasField('http_auth_security_scheme')
            and scheme.http_auth_security_scheme.scheme.lower() == 'bearer'
        )
    ):
        return 'Authorization', f'Bearer {credential}'
    if (
        scheme.HasField('api_key_security_scheme')
        and scheme.api_key_security_scheme.location.lower() == 'header'
    ):
        return scheme.api_key_security_scheme.name, credential
    return None


class AuthInterceptor(ClientCallInterceptor):
    """An interceptor that automatically adds authentication details to requests.

    Based on the agent's security schemes.
    """

    def __init__(self, credential_service: CredentialService):
        self._credential_service = credential_service

    async def before(self, args: BeforeArgs) -> None:
        """Applies authentication headers to the request if credentials are available.

        The security requirements are alternatives, and all the schemes of one
        requirement are needed together.
        """
        agent_card = args.agent_card

        # Proto3 repeated fields (security) and maps (security_schemes) do not track presence.
        # HasField() raises ValueError for them.
        # We check for truthiness to see if they are non-empty.
        if (
            not agent_card.security_requirements
            or not agent_card.security_schemes
        ):
            return

        # If no requirement can be met in full, send what is available: the
        # rest may be handled elsewhere (e.g. mTLS by the HTTP client).
        fallback: dict[str, str] = {}
        for requirement in agent_card.security_requirements:
            headers, is_complete = await self._build_headers(
                requirement, agent_card, args.context
            )
            if headers and is_complete:
                break
            fallback = fallback or headers
        else:
            headers = fallback

        if not headers:
            return
        if args.context is None:
            args.context = ClientCallContext()
        if args.context.service_parameters is None:
            args.context.service_parameters = {}
        args.context.service_parameters.update(headers)

    async def _build_headers(
        self,
        requirement: SecurityRequirement,
        agent_card: AgentCard,
        context: ClientCallContext | None,
    ) -> tuple[dict[str, str], bool]:
        """Builds the headers for one security requirement.

        Returns:
            The headers for the schemes that have a credential, and whether
            they cover every scheme of the requirement.
        """
        headers: dict[str, str] = {}
        is_complete = True
        for scheme_name in requirement.schemes:
            credential = await self._credential_service.get_credentials(
                scheme_name, context
            )
            header = None
            if credential and scheme_name in agent_card.security_schemes:
                header = _get_auth_header(
                    agent_card.security_schemes[scheme_name], credential
                )
            if header is None:
                is_complete = False
                continue
            name, value = header
            # Header names are case-insensitive, and one request cannot carry
            # two different credentials under the same name.
            name = next(
                (key for key in headers if key.lower() == name.lower()), name
            )
            if headers.setdefault(name, value) != value:
                is_complete = False
                continue
            logger.debug(
                "Built '%s' header for scheme '%s'.", name, scheme_name
            )
        return headers, is_complete

    async def after(self, args: AfterArgs) -> None:
        """Invoked after the method is executed."""
