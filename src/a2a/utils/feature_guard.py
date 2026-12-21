"""Checks objects against features that need a minimum A2A protocol version."""

from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from a2a.utils.versions import major_minor


@dataclass(frozen=True)
class FeatureRule:
    """A feature of an object that needs a minimum A2A protocol version.

    `is_used` tells whether an object uses the feature; any object type works,
    such as a request on the client or an event on the server.
    """

    name: str
    is_used: Callable[[Any], bool]
    min_version: str

    def is_supported(self, obj: Any, protocol_version: str) -> bool:
        """Returns whether `obj` is fine for a peer on `protocol_version`."""
        return not self.is_used(obj) or major_minor(
            protocol_version
        ) >= major_minor(self.min_version)


class FeatureGuard:
    """Checks objects against the rules registered for a key."""

    def __init__(
        self,
        protocol_version: str,
        rules: Mapping[str, Sequence[FeatureRule]],
    ) -> None:
        self._protocol_version = protocol_version
        self._rules = rules

    def _iter_unsupported(self, key: str, obj: Any) -> Iterator[FeatureRule]:
        for rule in self._rules.get(key, ()):
            if not rule.is_supported(obj, self._protocol_version):
                yield rule

    def unsupported(self, key: str, obj: Any) -> list[FeatureRule]:
        """Returns every rule `obj` breaks under `key`, in table order."""
        return list(self._iter_unsupported(key, obj))

    def first_unsupported(self, key: str, obj: Any) -> FeatureRule | None:
        """Returns the first rule `obj` breaks under `key`, or None."""
        return next(self._iter_unsupported(key, obj), None)

    def allows(self, key: str, obj: Any) -> bool:
        """Returns whether `obj` is allowed under `key`."""
        return self.first_unsupported(key, obj) is None
