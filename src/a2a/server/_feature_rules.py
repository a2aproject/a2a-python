"""Payloads the server withholds from clients on an older protocol version."""

from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING

from a2a.types.a2a_pb2 import TaskMessageUpdateEvent
from a2a.utils.feature_guard import FeatureGuard, FeatureRule


if TYPE_CHECKING:
    from a2a.server.context import ServerCallContext


MESSAGE_UPDATE = 'message_update'

MESSAGE_UPDATE_RULE = FeatureRule(
    name='TaskMessageUpdateEvent',
    is_used=lambda event: isinstance(event, TaskMessageUpdateEvent),
    min_version='1.1',
)

# Streams that end at a terminal state only, not at an interrupted state or
# at the end of a turn (A2A 1.1 section 3.1.2). Not tied to a payload, so
# callers pass None as the object.
OPEN_STREAM = 'open_stream'

OPEN_STREAM_RULE = FeatureRule(
    name='Stream open until a terminal state',
    is_used=lambda _: True,
    min_version='1.1',
)

SERVER_RULES: Mapping[str, Sequence[FeatureRule]] = {
    MESSAGE_UPDATE: (MESSAGE_UPDATE_RULE,),
    OPEN_STREAM: (OPEN_STREAM_RULE,),
}


def server_feature_guard(context: 'ServerCallContext | None') -> FeatureGuard:
    """Returns the guard for streams sent to the caller of `context`.

    The guard uses the protocol version the caller declared in `context`.
    A caller that did not declare a version (no context, or a context left
    at its default version) gets the streams of a 1.0 client. SDK
    transports set the version on every request.
    """
    if context is not None and 'protocol_version' in context.model_fields_set:
        version = context.protocol_version
    else:
        version = '1.0'
    return FeatureGuard(version, SERVER_RULES)
