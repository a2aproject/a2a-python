"""Tests for a2a.utils.versions module."""

import logging

import pytest

from a2a.utils.errors import VersionNotSupportedError
from a2a.utils.versions import major_minor, resolve_requested_version
from packaging.version import InvalidVersion


@pytest.mark.parametrize(
    ('version', 'expected'),
    [
        ('1.0', (1, 0)),
        ('1.0.0', (1, 0)),
        ('1.0.5', (1, 0)),
        ('1.1.3', (1, 1)),
        ('0.3', (0, 3)),
    ],
)
def test_major_minor(version: str, expected: tuple[int, int]) -> None:
    """Test that the patch component is dropped."""
    assert major_minor(version) == expected


@pytest.mark.parametrize('version', ['garbage', '1.x', ''])
def test_major_minor_invalid(version: str) -> None:
    """Test that unparsable versions raise InvalidVersion."""
    with pytest.raises(InvalidVersion):
        major_minor(version)


REJECT = None


@pytest.mark.parametrize(
    ('requested', 'served', 'expected'),
    [
        (None, '1.1', REJECT),
        ('', '1.1', REJECT),
        ('0.3', '1.1', REJECT),
        ('1.0', '1.1', '1.0'),
        ('1.0.5', '1.1', '1.0'),
        ('1.1', '1.1', '1.1'),
        ('1.2', '1.1', REJECT),
        ('2.0', '1.1', REJECT),
        ('garbage', '1.1', REJECT),
        (None, '0.3', '0.3'),
        ('', '0.3', '0.3'),
        ('0.3', '0.3', '0.3'),
        ('0.2', '0.3', REJECT),
        ('0.4', '0.3', REJECT),
        ('1.0', '0.3', REJECT),
        ('1.1', '0.3', REJECT),
        ('2.0', '0.3', REJECT),
        ('garbage', '0.3', REJECT),
    ],
)
def test_resolve_requested_version(
    requested: str | None, served: str, expected: str | None
) -> None:
    """Test negotiation results for accepted and rejected versions."""
    if expected is None:
        with pytest.raises(VersionNotSupportedError):
            resolve_requested_version(requested, served)
    else:
        assert resolve_requested_version(requested, served) == expected


def test_resolve_requested_version_error_message() -> None:
    """Test that the error names the requested and served versions."""
    with pytest.raises(VersionNotSupportedError) as exc_info:
        resolve_requested_version('1.2', '1.1')

    assert "Supported up to '1.1'" in str(exc_info.value)
    assert '1.2' in str(exc_info.value)


def test_resolve_requested_version_logs_warning_on_rejection(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test that a rejected version is logged at WARNING level."""
    with caplog.at_level(logging.WARNING, logger='a2a.utils.versions'):
        with pytest.raises(VersionNotSupportedError):
            resolve_requested_version('2.0', '1.1')

    assert [r.levelno for r in caplog.records] == [logging.WARNING]
    assert '2.0' in caplog.records[0].getMessage()
