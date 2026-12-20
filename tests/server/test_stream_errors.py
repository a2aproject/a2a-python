import pytest

from a2a.server._stream_errors import StreamErrorCode, error_for_stream_error
from a2a.types.a2a_pb2 import StreamError
from a2a.utils.errors import (
    A2AError,
    InternalError,
    InvalidParamsError,
    TaskGenerationMismatchError,
    UnavailableError,
    UnsupportedOperationError,
)
from google.protobuf.struct_pb2 import Struct


@pytest.mark.parametrize(
    ('code', 'expected'),
    [
        (StreamErrorCode.INVALID_ARGUMENT, InvalidParamsError),
        (StreamErrorCode.ABORTED, TaskGenerationMismatchError),
        (StreamErrorCode.FAILED_PRECONDITION, UnsupportedOperationError),
        (StreamErrorCode.UNAVAILABLE, UnavailableError),
        (StreamErrorCode.RESOURCE_EXHAUSTED, UnavailableError),
    ],
)
def test_declined_input_maps_to_the_error_of_a_call_without_a_stream(
    code: str, expected: type[A2AError]
) -> None:
    error = error_for_stream_error(StreamError(code=code, message='why'))

    assert type(error) is expected
    assert error.message == 'why'


@pytest.mark.parametrize(
    'code',
    [
        StreamErrorCode.INTERNAL,
        StreamErrorCode.CANCELLED,
        StreamErrorCode.NOT_FOUND,
        '',
    ],
)
def test_other_codes_map_to_internal_error_without_the_message(
    code: str,
) -> None:
    error = error_for_stream_error(StreamError(code=code, message='secret'))

    assert type(error) is InternalError
    assert 'secret' not in error.message


def test_generation_mismatch_keeps_its_data_and_drops_the_reason() -> None:
    metadata = Struct()
    metadata.update(
        {
            'reason': 'TASK_GENERATION_MISMATCH',
            'taskId': 't1',
            'expectedGeneration': '3',
            'currentGeneration': '5',
        }
    )
    stream_error = StreamError(code=StreamErrorCode.ABORTED, message='stale')
    stream_error.metadata.CopyFrom(metadata)

    error = error_for_stream_error(stream_error)

    assert isinstance(error, TaskGenerationMismatchError)
    assert error.data == {
        'taskId': 't1',
        'expectedGeneration': '3',
        'currentGeneration': '5',
    }
