"""Defines the ServerCallContext class."""

import collections.abc
import typing

from pydantic import BaseModel, ConfigDict, Field

from a2a.auth.user import UnauthenticatedUser, User
from a2a.utils.constants import PROTOCOL_VERSION_CURRENT
from a2a.utils.errors import InvalidParamsError


State = collections.abc.MutableMapping[str, typing.Any]


class ServerCallContext(BaseModel):
    """A context passed when calling a server method.

    This class allows storing arbitrary user data in the state attribute.

    Attributes:
        state: Arbitrary data attached to the call.
        user: The caller, as established by the context builder.
        tenant: The tenant the call is for. A context builder may set it from
            the caller's credentials; a request that names a different tenant
            is then rejected. If the builder leaves it empty, it holds the
            tenant sent by the client, which is not authenticated and must not
            be used for authorization on its own.
        requested_extensions: Extensions the client asked to activate.
        protocol_version: The A2A version the client declared; SDK transports
            set it on every request. An undeclared version (left at the
            default) counts as 1.0 for features that 1.0 clients must not see.
            To copy a context, use `model_copy()`, which preserves whether the
            field was set; rebuilding it from `model_dump()` marks the field
            as set.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True)

    state: State = Field(default_factory=dict)
    user: User = Field(default_factory=UnauthenticatedUser)
    tenant: str = Field(default='')
    requested_extensions: set[str] = Field(default_factory=set)
    protocol_version: str = Field(default=PROTOCOL_VERSION_CURRENT)


def apply_request_tenant(call_context: ServerCallContext, tenant: str) -> None:
    """Applies the tenant named in a request to the call context.

    A tenant already set by the context builder is kept.

    Args:
        call_context: The context returned by the context builder.
        tenant: The tenant from the request, or an empty string.

    Raises:
        InvalidParamsError: If the request names a tenant that differs from
            the one set by the context builder.
    """
    if not call_context.tenant:
        call_context.tenant = tenant
    elif tenant and tenant != call_context.tenant:
        raise InvalidParamsError(
            message='The tenant in the request does not match the caller.'
        )
