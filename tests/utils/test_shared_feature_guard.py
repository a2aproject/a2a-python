"""Tests for a2a.utils.feature_guard."""

from unittest.mock import MagicMock

import pytest

from a2a.utils.feature_guard import FeatureGuard, FeatureRule


def _rule(name: str = 'feature', used: bool = True) -> FeatureRule:
    return FeatureRule(name=name, is_used=lambda _: used, min_version='1.1')


@pytest.mark.parametrize(
    ('version', 'expected'),
    [
        ('0.3', False),
        ('1.0', False),
        ('1.1', True),
        ('1.1.5', True),
        ('1.2', True),
    ],
)
def test_feature_rule_is_supported_when_used(
    version: str, expected: bool
) -> None:
    """Test that a used feature needs the minimum version (patch ignored)."""
    assert _rule().is_supported(object(), version) is expected


@pytest.mark.parametrize('version', ['0.3', '1.0', '1.1'])
def test_feature_rule_unused_is_always_supported(version: str) -> None:
    """Test that an object not using the feature passes on any version."""
    assert _rule(used=False).is_supported(object(), version)


def test_feature_rule_passes_object_to_is_used() -> None:
    """Test that `is_used` receives the checked object."""
    is_used = MagicMock(return_value=False)
    rule = FeatureRule(name='feature', is_used=is_used, min_version='1.1')
    obj = object()

    rule.is_supported(obj, '1.0')

    is_used.assert_called_once_with(obj)


def test_guard_returns_first_unsupported_rule_and_stops() -> None:
    """Test that checking stops at the first rule the object breaks."""
    first = _rule('first')
    second_is_used = MagicMock(return_value=True)
    second = FeatureRule(
        name='second', is_used=second_is_used, min_version='1.1'
    )
    guard = FeatureGuard('1.0', {'key': [first, second]})

    assert guard.first_unsupported('key', object()) is first
    assert not guard.allows('key', object())
    second_is_used.assert_not_called()


def test_guard_skips_rules_the_object_does_not_use() -> None:
    """Test that unused rules are passed over to a later failing one."""
    unused, used = _rule('unused', used=False), _rule('used')
    guard = FeatureGuard('1.0', {'key': [unused, used]})

    assert guard.first_unsupported('key', object()) is used


def test_guard_allows_when_version_is_new_enough() -> None:
    """Test that every rule passes on a new enough version."""
    guard = FeatureGuard('1.1', {'key': [_rule('a'), _rule('b')]})

    assert guard.first_unsupported('key', object()) is None
    assert guard.allows('key', object())


def test_guard_allows_unknown_key() -> None:
    """Test that a key without rules allows anything."""
    guard = FeatureGuard('1.0', {'key': [_rule()]})

    assert guard.allows('other', object())


def test_guard_unsupported_returns_empty_when_all_supported() -> None:
    """Test that `unsupported` returns an empty list when nothing breaks."""
    guard = FeatureGuard('1.0', {'key': [_rule('a', used=False)]})

    assert guard.unsupported('key', object()) == []
    assert (
        FeatureGuard('1.1', {'key': [_rule('a')]}).unsupported('key', object())
        == []
    )


def test_guard_unsupported_returns_single_rule() -> None:
    """Test that `unsupported` returns the one broken rule."""
    unused, used = _rule('unused', used=False), _rule('used')
    guard = FeatureGuard('1.0', {'key': [unused, used]})

    assert guard.unsupported('key', object()) == [used]


def test_guard_unsupported_returns_all_broken_rules_in_table_order() -> None:
    """Test that `unsupported` collects every broken rule in table order."""
    first = _rule('first')
    skipped = _rule('skipped', used=False)
    second = _rule('second')
    third = _rule('third')
    guard = FeatureGuard('1.0', {'key': [first, skipped, second, third]})

    assert guard.unsupported('key', object()) == [first, second, third]


def test_guard_unsupported_unknown_key_returns_empty() -> None:
    """Test that an unknown key returns an empty list."""
    guard = FeatureGuard('1.0', {'key': [_rule()]})

    assert guard.unsupported('other', object()) == []
