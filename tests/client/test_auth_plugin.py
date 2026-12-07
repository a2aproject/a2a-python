# ruff: noqa: INP001, S106
import json

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
import respx

from a2a import plugins
from a2a.client import (
    AuthPlugin,
    BaseClient,
    Client,
    ClientCallContext,
    ClientConfig,
    ClientFactory,
    CredentialService,
    InMemoryContextCredentialStore,
)
from a2a.client.transports.base import ClientTransport
from a2a.plugins.types import ClientRequest
from a2a.types.a2a_pb2 import (
    APIKeySecurityScheme,
    AgentCapabilities,
    AgentCard,
    AgentInterface,
    AuthorizationCodeOAuthFlow,
    GetTaskRequest,
    HTTPAuthSecurityScheme,
    Message,
    OAuth2SecurityScheme,
    OAuthFlows,
    OpenIdConnectSecurityScheme,
    Role,
    SecurityRequirement,
    SecurityScheme,
    SendMessageRequest,
    SendMessageResponse,
    StringList,
)
from a2a.utils.constants import TransportProtocol
from google.protobuf import json_format


def build_success_response(request: httpx.Request) -> httpx.Response:
    """Creates a valid JSON-RPC success response based on the request."""

    request_payload = json.loads(request.content)
    message = Message(
        message_id='message-id',
        role=Role.ROLE_AGENT,
        parts=[],
    )
    response = SendMessageResponse(message=message)
    response_payload = {
        'id': request_payload['id'],
        'jsonrpc': '2.0',
        'result': json_format.MessageToDict(response),
    }
    return httpx.Response(200, json=response_payload)


def build_message() -> Message:
    """Builds a minimal Message."""
    return Message(
        message_id='msg1',
        role=Role.ROLE_USER,
        parts=[],
    )


async def send_message(
    client: Client,
    url: str,
    session_id: str | None = None,
) -> httpx.Request:
    """Mocks the response and sends a message using the client."""
    respx.post(url).mock(side_effect=build_success_response)
    context = ClientCallContext(
        state={'sessionId': session_id} if session_id else {}
    )
    request = SendMessageRequest(message=build_message())
    async for _ in client.send_message(
        request=request,
        context=context,
    ):
        pass
    return respx.calls.last.request


@pytest.fixture
def store():
    store = InMemoryContextCredentialStore()
    yield store


@pytest.mark.asyncio
async def test_auth_plugin_skips_when_no_agent_card(
    store: InMemoryContextCredentialStore,
) -> None:
    """Tests that the AuthPlugin does not modify the request when no AgentCard is provided."""
    auth_plugin = AuthPlugin(credential_service=store)
    request_proto = SendMessageRequest(message=Message())
    context = ClientCallContext(state={})
    request = ClientRequest(
        method='send_message',
        payload=request_proto,
        agent_card=AgentCard(),
        context=context,
    )

    await auth_plugin.before_client_request(request)
    assert request.context.service_parameters is None


@pytest.mark.asyncio
async def test_in_memory_context_credential_store(
    store: InMemoryContextCredentialStore,
) -> None:
    """Verifies that InMemoryContextCredentialStore correctly stores and retrieves
    credentials based on the session ID in the client context.
    """
    session_id = 'session-id'
    scheme_name = 'test-scheme'
    credential = 'test-token'
    await store.set_credentials(session_id, scheme_name, credential)

    # Assert: Successful retrieval
    context = ClientCallContext(state={'sessionId': session_id})
    retrieved_credential = await store.get_credentials(scheme_name, context)
    assert retrieved_credential == credential
    # Assert: Retrieval with wrong session ID returns None
    wrong_context = ClientCallContext(state={'sessionId': 'wrong-session'})
    retrieved_credential_wrong = await store.get_credentials(
        scheme_name, wrong_context
    )
    assert retrieved_credential_wrong is None
    # Assert: Retrieval with no context returns None
    retrieved_credential_none = await store.get_credentials(scheme_name, None)
    assert retrieved_credential_none is None
    # Assert: Retrieval with context but no sessionId returns None
    empty_context = ClientCallContext(state={})
    retrieved_credential_empty = await store.get_credentials(
        scheme_name, empty_context
    )
    assert retrieved_credential_empty is None
    # Assert: Overwrite the credential when session_id already exists
    new_credential = 'new-token'
    await store.set_credentials(session_id, scheme_name, new_credential)
    assert await store.get_credentials(scheme_name, context) == new_credential


def wrap_security_scheme(scheme: Any) -> SecurityScheme:
    """Wraps a security scheme in the correct SecurityScheme proto field."""
    if isinstance(scheme, APIKeySecurityScheme):
        return SecurityScheme(api_key_security_scheme=scheme)
    if isinstance(scheme, HTTPAuthSecurityScheme):
        return SecurityScheme(http_auth_security_scheme=scheme)
    if isinstance(scheme, OAuth2SecurityScheme):
        return SecurityScheme(oauth2_security_scheme=scheme)
    if isinstance(scheme, OpenIdConnectSecurityScheme):
        return SecurityScheme(open_id_connect_security_scheme=scheme)
    raise ValueError(f'Unknown security scheme type: {type(scheme)}')


@dataclass
class AuthTestCase:
    """Represents a test scenario for verifying authentication behavior in AuthPlugin."""

    url: str
    """The endpoint URL of the agent to which the request is sent."""
    session_id: str
    """The client session ID used to fetch credentials from the credential store."""
    scheme_name: str
    """The name of the security scheme defined in the agent card."""
    credential: str
    """The actual credential value (e.g., API key, access token) to be injected."""
    security_scheme: Any
    """The security scheme object (e.g., APIKeySecurityScheme, OAuth2SecurityScheme, etc.) to define behavior."""
    expected_header_key: str
    """The expected HTTP header name to be set by the plugin."""
    expected_header_value_func: Callable[[str], str]
    """A function that maps the credential to its expected header value (e.g., lambda c: f"Bearer {c}")."""


api_key_test_case = AuthTestCase(
    url='http://agent.com/rpc',
    session_id='session-id',
    scheme_name='apikey',
    credential='secret-api-key',
    security_scheme=APIKeySecurityScheme(
        name='X-API-Key',
        location='header',
    ),
    expected_header_key='x-api-key',
    expected_header_value_func=lambda c: c,
)


oauth2_test_case = AuthTestCase(
    url='http://agent.com/rpc',
    session_id='session-id',
    scheme_name='oauth2',
    credential='secret-oauth-access-token',
    security_scheme=OAuth2SecurityScheme(
        flows=OAuthFlows(
            authorization_code=AuthorizationCodeOAuthFlow(
                authorization_url='http://provider.com/auth',
                token_url='http://provider.com/token',
            )
        ),
    ),
    expected_header_key='Authorization',
    expected_header_value_func=lambda c: f'Bearer {c}',
)


oidc_test_case = AuthTestCase(
    url='http://agent.com/rpc',
    session_id='session-id',
    scheme_name='oidc',
    credential='secret-oidc-id-token',
    security_scheme=OpenIdConnectSecurityScheme(
        open_id_connect_url='http://provider.com/.well-known/openid-configuration',
    ),
    expected_header_key='Authorization',
    expected_header_value_func=lambda c: f'Bearer {c}',
)


bearer_test_case = AuthTestCase(
    url='http://agent.com/rpc',
    session_id='session-id',
    scheme_name='bearer',
    credential='bearer-token-123',
    security_scheme=HTTPAuthSecurityScheme(
        scheme='bearer',
    ),
    expected_header_key='Authorization',
    expected_header_value_func=lambda c: f'Bearer {c}',
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'test_case',
    [api_key_test_case, oauth2_test_case, oidc_test_case, bearer_test_case],
)
@respx.mock
async def test_auth_plugin_variants(
    test_case: AuthTestCase, store: InMemoryContextCredentialStore
) -> None:
    """Parametrized test verifying that AuthPlugin correctly attaches credentials based on the defined security scheme in the AgentCard."""
    await store.set_credentials(
        test_case.session_id, test_case.scheme_name, test_case.credential
    )
    auth_plugin = AuthPlugin(credential_service=store)
    agent_card = AgentCard(
        supported_interfaces=[
            AgentInterface(
                url=test_case.url, protocol_binding=TransportProtocol.JSONRPC
            )
        ],
        name=f'{test_case.scheme_name}bot',
        description=f'A bot that uses {test_case.scheme_name}',
        version='1.0',
        default_input_modes=[],
        default_output_modes=[],
        skills=[],
        capabilities=AgentCapabilities(),
        security_requirements=[
            SecurityRequirement(schemes={test_case.scheme_name: StringList()})
        ],
        security_schemes={
            test_case.scheme_name: wrap_security_scheme(
                test_case.security_scheme
            )
        },
    )

    async with httpx.AsyncClient() as http_client:
        config = ClientConfig(
            httpx_client=http_client,
            supported_protocol_bindings=[TransportProtocol.JSONRPC],
        )
        factory = ClientFactory(config)
        client = factory.create(
            agent_card, plugins=plugins.sequential(auth_plugin)
        )

        request = await send_message(
            client, test_case.url, test_case.session_id
        )
        assert request.headers[
            test_case.expected_header_key
        ] == test_case.expected_header_value_func(test_case.credential)


@pytest.mark.asyncio
async def test_auth_plugin_skips_when_scheme_not_in_security_schemes(
    store: InMemoryContextCredentialStore,
) -> None:
    """Tests that AuthPlugin skips a scheme if it's listed in security requirements but not defined in security_schemes."""
    scheme_name = 'missing'
    session_id = 'session-id'
    credential = 'test-token'
    await store.set_credentials(session_id, scheme_name, credential)
    auth_plugin = AuthPlugin(credential_service=store)
    agent_card = AgentCard(
        supported_interfaces=[
            AgentInterface(
                url='http://agent.com/rpc',
                protocol_binding=TransportProtocol.JSONRPC,
            )
        ],
        name='missingbot',
        description='A bot that uses missing scheme definition',
        version='1.0',
        default_input_modes=[],
        default_output_modes=[],
        skills=[],
        capabilities=AgentCapabilities(),
        security_requirements=[
            SecurityRequirement(schemes={scheme_name: StringList()})
        ],
        security_schemes={},
    )
    request_proto = SendMessageRequest(message=Message())
    context = ClientCallContext(state={'sessionId': session_id})
    request = ClientRequest(
        method='send_message',
        payload=request_proto,
        agent_card=agent_card,
        context=context,
    )

    await auth_plugin.before_client_request(request)
    assert request.context.service_parameters is None


def _bearer_agent_card() -> AgentCard:
    return AgentCard(
        supported_interfaces=[
            AgentInterface(
                url='http://agent.com/rpc',
                protocol_binding=TransportProtocol.JSONRPC,
            )
        ],
        name='bearerbot',
        description='A bot that uses bearer auth',
        version='1.0',
        default_input_modes=[],
        default_output_modes=[],
        skills=[],
        capabilities=AgentCapabilities(),
        security_requirements=[
            SecurityRequirement(schemes={'bearer': StringList()})
        ],
        security_schemes={
            'bearer': wrap_security_scheme(
                HTTPAuthSecurityScheme(scheme='bearer')
            )
        },
    )


@pytest.mark.asyncio
async def test_auth_plugin_does_not_mutate_reused_context(
    store: InMemoryContextCredentialStore,
) -> None:
    """Tests that AuthPlugin copies request.context instead of mutating a reused ClientCallContext in place."""
    session_id = 'session-id'
    credential = 'secret-token'
    await store.set_credentials(session_id, 'bearer', credential)
    auth_plugin = AuthPlugin(credential_service=store)
    original_ctx = ClientCallContext(
        state={'sessionId': session_id},
        service_parameters={'x-existing': '1'},
    )
    request = ClientRequest(
        method='send_message',
        payload=SendMessageRequest(message=Message()),
        agent_card=_bearer_agent_card(),
        context=original_ctx,
    )

    await auth_plugin.before_client_request(request)

    assert original_ctx.service_parameters == {'x-existing': '1'}
    assert request.context is not original_ctx
    assert request.context.service_parameters == {
        'x-existing': '1',
        'Authorization': f'Bearer {credential}',
    }


@pytest.mark.asyncio
async def test_auth_plugin_preserves_case_sensitive_header_keys(
    store: InMemoryContextCredentialStore,
) -> None:
    """Tests that pre-existing lowercase 'authorization' stays alongside 'Authorization'."""
    session_id = 'session-id'
    credential = 'secret-token'
    await store.set_credentials(session_id, 'bearer', credential)
    auth_plugin = AuthPlugin(credential_service=store)
    original_ctx = ClientCallContext(
        state={'sessionId': session_id},
        service_parameters={'authorization': 'existing-lowercase'},
    )
    request = ClientRequest(
        method='send_message',
        payload=SendMessageRequest(message=Message()),
        agent_card=_bearer_agent_card(),
        context=original_ctx,
    )

    await auth_plugin.before_client_request(request)

    assert request.context.service_parameters == {
        'authorization': 'existing-lowercase',
        'Authorization': f'Bearer {credential}',
    }
    assert original_ctx.service_parameters == {
        'authorization': 'existing-lowercase'
    }


@pytest.mark.asyncio
async def test_auth_plugin_credential_service_error_propagates() -> None:
    """Tests that raising CredentialService.get_credentials propagates out of BaseClient calls."""

    class FailingCredentialService(CredentialService):
        async def get_credentials(
            self,
            security_scheme_name: str,
            context: ClientCallContext | None,
        ) -> str | None:
            raise RuntimeError('credential lookup failed')

    agent_card = _bearer_agent_card()
    agent_card.capabilities.streaming = True
    transport = AsyncMock(spec=ClientTransport)
    auth_plugins = plugins.sequential(
        AuthPlugin(credential_service=FailingCredentialService())
    )

    unary_client = BaseClient(
        agent_card,
        ClientConfig(streaming=False),
        transport,
        plugins=auth_plugins,
    )
    with pytest.raises(RuntimeError, match='credential lookup failed'):
        await unary_client.get_task(GetTaskRequest(id='t-1'))
    transport.get_task.assert_not_called()

    streaming_client = BaseClient(
        agent_card,
        ClientConfig(streaming=True),
        transport,
        plugins=auth_plugins,
    )
    with pytest.raises(RuntimeError, match='credential lookup failed'):
        async for _ in streaming_client.send_message(
            SendMessageRequest(message=build_message())
        ):
            pass
    transport.send_message_streaming.assert_not_called()
