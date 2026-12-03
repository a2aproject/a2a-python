"""Defines the ServerCallContext class."""

import collections.abc
import typing

from pydantic import BaseModel, ConfigDict, Field

from a2a.auth.user import UnauthenticatedUser, User
from a2a.utils.constants import PROTOCOL_VERSION_CURRENT


State = collections.abc.MutableMapping[str, typing.Any]


class ServerCallContext(BaseModel):
    """A context passed when calling a server method.

    This class allows storing arbitrary user data in the state attribute.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True)

    state: State = Field(default_factory=dict)
    user: User = Field(default_factory=UnauthenticatedUser)
    tenant: str = Field(default='')
    requested_extensions: set[str] = Field(default_factory=set)
    protocol_version: str = Field(default=PROTOCOL_VERSION_CURRENT)
