"""Defines the ServerCallContext class."""

import collections.abc
import typing

from pydantic import BaseModel, ConfigDict, Field

from a2a.auth.user import UnauthenticatedUser, User
from a2a.utils.constants import PROTOCOL_VERSION_CURRENT
from a2a.utils.versions import version_supports_message_updates


State = collections.abc.MutableMapping[str, typing.Any]


class ServerCallContext(BaseModel):
    """A context passed when calling a server method.

    This class allows storing arbitrary user data in the state attribute.

    `protocol_version` is the A2A version the client declared; SDK
    transports set it on every request. `SendStreamingMessage` and
    `SubscribeToTask` streams carry `TaskMessageUpdateEvent` only when it
    was passed or assigned and is 1.1 or later. A context that leaves it at
    the default gets the streams of an older client. To copy a context, use
    `model_copy()`, which keeps whether the field was set; rebuilding it
    from `model_dump()` marks the field as set.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True)

    state: State = Field(default_factory=dict)
    user: User = Field(default_factory=UnauthenticatedUser)
    tenant: str = Field(default='')
    requested_extensions: set[str] = Field(default_factory=set)
    protocol_version: str = Field(default=PROTOCOL_VERSION_CURRENT)


def _receives_message_updates(context: ServerCallContext | None) -> bool:
    """Whether streams for `context` carry `TaskMessageUpdateEvent`.

    Only a caller that set `protocol_version` to 1.1 or later gets the
    event. SDK transports set it from the request on every call. A context
    left at the default version (e.g. built by hand to call a request
    handler directly) gets the streams it got before the event existed.
    """
    return (
        context is not None
        and 'protocol_version' in context.model_fields_set
        and version_supports_message_updates(context.protocol_version)
    )
