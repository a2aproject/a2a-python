"""Refuses requests using features the negotiated agent interface lacks."""

from collections.abc import Mapping, Sequence
from typing import Any

from a2a.client.errors import A2AClientError
from a2a.utils._request_features import REQUEST_RULES
from a2a.utils.feature_guard import FeatureGuard, FeatureRule


class ClientFeatureGuard(FeatureGuard):
    """Checks outgoing requests against the negotiated protocol version."""

    def __init__(
        self,
        protocol_version: str,
        rules: Mapping[str, Sequence[FeatureRule]] = REQUEST_RULES,
    ) -> None:
        # `BaseClient` method name -> rules checked before that call.
        super().__init__(protocol_version, rules)

    def check(self, method: str, request: Any) -> None:
        """Raises `A2AClientError` if `request` can't be sent to the interface."""
        rule = self.first_unsupported(method, request)
        if rule is not None:
            raise A2AClientError(
                f'{rule.name} requires A2A {rule.min_version}, '
                f'but the agent interface uses {self._protocol_version}.'
            )
