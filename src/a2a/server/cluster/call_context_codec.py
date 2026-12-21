"""Turns the call context of a forwarded work item into JSON and back.

Work for a task owned by another replica is stored in the database and run
there, so the request's `ServerCallContext` has to be rebuilt from what was
stored. `DefaultCallContextCodec` carries the tenant, requested extensions,
protocol version, and user name and authentication flag. The protocol version
is written only when the caller set it, so a context without one is rebuilt
without one. `state` is omitted by default because it can hold credentials
and non-serializable framework objects, though specific keys can be opted in
via `state_keys`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Protocol

from a2a.auth.user import User
from a2a.server.context import ServerCallContext


if TYPE_CHECKING:
    from collections.abc import Collection


class CallContextCodec(Protocol):
    """Encodes the call context of a forwarded work item."""

    def encode(self, context: ServerCallContext) -> dict[str, Any]:
        """Returns a JSON-serializable form of `context`."""
        ...

    def decode(self, data: dict[str, Any]) -> ServerCallContext:
        """Rebuilds the call context from `encode`'s output."""
        ...


class ForwardedUser(User):
    """The user of a request received by another replica."""

    def __init__(self, user_name: str, is_authenticated: bool) -> None:
        self._user_name = user_name
        self._is_authenticated = is_authenticated

    @property
    def is_authenticated(self) -> bool:  # noqa: D102
        return self._is_authenticated

    @property
    def user_name(self) -> str:  # noqa: D102
        return self._user_name


class DefaultCallContextCodec:
    """Carries tenant, requested extensions, protocol version, user identity, and optional state keys.

    Args:
        state_keys: Optional allow-list of JSON-serializable keys from
            `ServerCallContext.state` to forward alongside the built-in fields.
            By default no `state` keys are forwarded so credentials and
            non-serializable framework objects stay off the database.
    """

    def __init__(self, *, state_keys: Collection[str] = ()) -> None:
        self._state_keys = frozenset(state_keys)

    def encode(self, context: ServerCallContext) -> dict[str, Any]:  # noqa: D102
        data: dict[str, Any] = {
            'tenant': context.tenant,
            'extensions': sorted(context.requested_extensions),
            'user': context.user.user_name,
            'authenticated': context.user.is_authenticated,
        }
        if 'protocol_version' in context.model_fields_set:
            data['protocol_version'] = context.protocol_version
        if self._state_keys:
            carried = {
                key: context.state[key]
                for key in self._state_keys
                if key in context.state
            }
            if carried:
                data['state'] = carried
        return data

    def decode(self, data: dict[str, Any]) -> ServerCallContext:  # noqa: D102
        raw_state = data.get('state')
        state: dict[str, Any] = {}
        if self._state_keys and isinstance(raw_state, dict):
            state = {
                key: raw_state[key]
                for key in self._state_keys
                if key in raw_state
            }
        context = ServerCallContext(
            state=state,
            tenant=data['tenant'],
            requested_extensions=set(data['extensions']),
            user=ForwardedUser(data['user'], data['authenticated']),
        )
        # A missing version stays unset: the caller did not declare one.
        protocol_version = data.get('protocol_version')
        if isinstance(protocol_version, str):
            context.protocol_version = protocol_version
        return context
