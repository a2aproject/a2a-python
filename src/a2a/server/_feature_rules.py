"""Stream payloads and behaviors withheld from older protocol versions."""

from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING

from a2a.types.a2a_pb2 import TaskMessageUpdateEvent
from a2a.utils.constants import (
    PROTOCOL_VERSION_0_3,
    PROTOCOL_VERSION_1_0,
    PROTOCOL_VERSION_1_1,
)
from a2a.utils.feature_guard import FeatureGuard, FeatureRule


if TYPE_CHECKING:
    from a2a.server.context import ServerCallContext


LONG_POLL = 'long_poll'

LONG_POLL_RULE = FeatureRule(
    name='GetTask long-polling',
    is_used=lambda _: True,
    min_version=PROTOCOL_VERSION_1_1,
)

MESSAGE_UPDATE = 'message_update'

MESSAGE_UPDATE_RULE = FeatureRule(
    name='TaskMessageUpdateEvent',
    is_used=lambda event: isinstance(event, TaskMessageUpdateEvent),
    min_version=PROTOCOL_VERSION_1_1,
)

# Streams that end at a terminal state only, not at an interrupted state or
# at the end of a turn (A2A 1.1 section 3.1.2). Not tied to a payload, so
# callers pass None as the object.
OPEN_STREAM = 'open_stream'

OPEN_STREAM_RULE = FeatureRule(
    name='Stream open until a terminal state',
    is_used=lambda _: True,
    min_version=PROTOCOL_VERSION_1_1,
)

SERVER_RULES: Mapping[str, Sequence[FeatureRule]] = {
    LONG_POLL: (LONG_POLL_RULE,),
    MESSAGE_UPDATE: (MESSAGE_UPDATE_RULE,),
    OPEN_STREAM: (OPEN_STREAM_RULE,),
}


def server_feature_guard(context: 'ServerCallContext | None') -> FeatureGuard:
    """Returns the guard for streams sent to the caller of `context`.

    The guard uses the protocol version the caller declared in `context`.
    A context left at its default version is treated as a 1.0 client;
    without a context, the guard assumes the oldest protocol version. SDK
    transports set the version on every request.
    """
    if context is None:
        version = PROTOCOL_VERSION_0_3
    elif 'protocol_version' in context.model_fields_set:
        version = context.protocol_version
    else:
        version = PROTOCOL_VERSION_1_0
    return FeatureGuard(version, SERVER_RULES)
