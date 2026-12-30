"""Thread ids and owner resolution."""

from __future__ import annotations

import uuid

from typing import Any

from a2a.auth.user import User
from a2a.server.agent_execution import RequestContext
from a2a.server.context import ServerCallContext
from a2a_sdk_langchain import A2AServerConfig
from a2a_sdk_langchain.server.executor import thread_id
from tests.conftest import build_echo_graph, send, text


class NamedUser(User):
    """An authenticated user with a fixed name."""

    def __init__(self, name: str) -> None:
        self._name = name

    @property
    def is_authenticated(self) -> bool:
        return True

    @property
    def user_name(self) -> str:
        return self._name


def request(context_id: str, user: User | None = None) -> RequestContext:
    call = ServerCallContext(user=user) if user else ServerCallContext()
    return RequestContext(call_context=call, context_id=context_id)


def test_thread_id_is_stable_and_a_uuid() -> None:
    first = thread_id(request('ctx-1', NamedUser('alice')))
    again = thread_id(request('ctx-1', NamedUser('alice')))

    assert first == again
    assert uuid.UUID(first)


def test_same_context_id_gives_each_owner_their_own_thread() -> None:
    alice = thread_id(request('ctx-1', NamedUser('alice')))
    bob = thread_id(request('ctx-1', NamedUser('bob')))
    anonymous = thread_id(request('ctx-1'))

    assert len({alice, bob, anonymous}) == 3


def test_owner_and_context_id_cannot_be_shuffled_into_a_collision() -> None:
    # With plain "owner:context" joining, both of these would be "a:b:c".
    left = thread_id(request('b:c', NamedUser('a')))
    right = thread_id(request('c', NamedUser('a:b')))

    assert left != right


def test_custom_owner_resolver_is_used() -> None:
    def tenant_resolver(call: ServerCallContext) -> str:
        return 'shared-tenant'

    alice = thread_id(request('ctx-1', NamedUser('alice')), tenant_resolver)
    bob = thread_id(request('ctx-1', NamedUser('bob')), tenant_resolver)

    assert alice == bob


async def test_executor_uses_the_configured_owner_resolver(
    make_client: Any,
) -> None:
    calls: list[ServerCallContext] = []

    def resolver(call: ServerCallContext) -> str:
        calls.append(call)
        return 'tenant'

    http = make_client(
        build_echo_graph(), A2AServerConfig(owner_resolver=resolver)
    )

    await send(http, text('one'))

    assert calls
