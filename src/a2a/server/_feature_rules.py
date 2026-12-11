"""Payloads the server withholds from clients on an older protocol version."""

from collections.abc import Mapping, Sequence

from a2a.types.a2a_pb2 import TaskMessageUpdateEvent
from a2a.utils.feature_guard import FeatureRule


MESSAGE_UPDATE = 'message_update'

MESSAGE_UPDATE_RULE = FeatureRule(
    name='TaskMessageUpdateEvent',
    is_used=lambda event: isinstance(event, TaskMessageUpdateEvent),
    min_version='1.1',
)

SERVER_RULES: Mapping[str, Sequence[FeatureRule]] = {
    MESSAGE_UPDATE: (MESSAGE_UPDATE_RULE,),
}
