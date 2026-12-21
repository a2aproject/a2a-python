import a2a.types
import a2a.utils.errors
import pytest

from a2a.server.request_handlers.grpc_handler import (
    _ERROR_CODE_MAP as GRPC_ERROR_CODE_MAP,
)
from a2a.server.request_handlers.response_helpers import EXCEPTION_MAP
from a2a.utils.errors import (
    A2A_ERROR_MAPPING,
    A2A_ERROR_REASONS,
    A2A_REASON_TO_ERROR,
    JSON_RPC_ERROR_CODE_MAP,
    A2AError,
    ErrorMapping,
    InternalError,
    InvalidParamsError,
    TaskNotFoundError,
    UnavailableError,
    VersionNotSupportedError,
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
            (
                UnavailableError(),
                "UnavailableError(message='Service temporarily unavailable', "
                'data=None)',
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


class TestUnavailableErrorMappings:
    """Tests for UnavailableError exports and table registrations."""

    def test_exported_from_errors_and_types(self) -> None:
        assert 'UnavailableError' in a2a.utils.errors.__all__
        assert 'UnavailableError' in a2a.types.__all__
        assert a2a.types.UnavailableError is UnavailableError

    def test_error_tables_register_unavailable_error(self) -> None:
        assert A2A_ERROR_MAPPING[UnavailableError] == ErrorMapping(
            503, 'UNAVAILABLE', 'UNAVAILABLE'
        )
        assert A2A_ERROR_REASONS[UnavailableError] == 'UNAVAILABLE'
        assert A2A_REASON_TO_ERROR['UNAVAILABLE'] is UnavailableError
        assert JSON_RPC_ERROR_CODE_MAP[UnavailableError] == -32603
        assert JSON_RPC_ERROR_CODE_MAP[InternalError] == -32603

    def test_server_tables_cover_all_mapped_errors(self) -> None:
        for error_cls in A2A_ERROR_MAPPING:
            assert error_cls in JSON_RPC_ERROR_CODE_MAP
            assert error_cls in EXCEPTION_MAP
            assert error_cls in GRPC_ERROR_CODE_MAP
