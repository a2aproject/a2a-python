import pytest

from a2a.utils.errors import (
    A2A_ERROR_MAPPING,
    A2AError,
    ErrorMapping,
    InvalidParamsError,
    TaskNotFoundError,
    VersionNotSupportedError,
    mapped_error_type,
)


class TestA2AErrorRepr:
    """Test cases for the __repr__ of A2AError and its subclasses."""

    @pytest.mark.parametrize(
        ('error', 'expected'),
        [
            (A2AError(), "A2AError(message='A2A Error', data=None)"),
            (
                TaskNotFoundError(),
                "TaskNotFoundError(message='Task not found', data=None)",
            ),
            (
                TaskNotFoundError('Task abc not found'),
                "TaskNotFoundError(message='Task abc not found', data=None)",
            ),
            (
                InvalidParamsError('Invalid field', data={'field': 'id'}),
                "InvalidParamsError(message='Invalid field', data={'field': 'id'})",
            ),
            (
                VersionNotSupportedError(data={'supported': ['1.0']}),
                "VersionNotSupportedError(message='Version not supported', "
                "data={'supported': ['1.0']})",
            ),
        ],
    )
    def test_repr(self, error: A2AError, expected: str) -> None:
        """Test that repr exposes message and data as keyword arguments."""
        assert repr(error) == expected

    def test_str_unchanged(self) -> None:
        """Test that __str__ still returns only the message."""
        error = InvalidParamsError('Invalid field', data={'field': 'id'})
        assert str(error) == 'Invalid field'


class _OrderNotFoundError(TaskNotFoundError):
    """An agent's own error, derived from an SDK one."""


class _ArchivedOrderNotFoundError(_OrderNotFoundError):
    """A second level of subclassing."""


class _UnmappedError(A2AError):
    """Derived from the base class, which has no mapping."""


@pytest.mark.parametrize(
    ('error', 'expected'),
    [
        (TaskNotFoundError(), TaskNotFoundError),
        (_OrderNotFoundError(), TaskNotFoundError),
        (_ArchivedOrderNotFoundError(), TaskNotFoundError),
        (_UnmappedError(), _UnmappedError),
        (A2AError(), A2AError),
    ],
)
def test_mapped_error_type(error: A2AError, expected: type[A2AError]) -> None:
    """Test that a subclass resolves to its closest mapped base class."""
    assert mapped_error_type(error) is expected


def test_mapped_error_type_prefers_registered_subclass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test that a mapping added for the subclass itself wins over its base."""
    monkeypatch.setitem(
        A2A_ERROR_MAPPING,
        _OrderNotFoundError,
        ErrorMapping(410, 'NOT_FOUND', 'ORDER_NOT_FOUND'),
    )

    assert mapped_error_type(_OrderNotFoundError()) is _OrderNotFoundError
