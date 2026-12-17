import json
import uuid

from unittest.mock import Mock, patch

import pytest

from a2a.server.agent_execution import (
    RequestContext,
    SimpleRequestContextBuilder,
)
from a2a.server.context import ServerCallContext
from a2a.server.id_generator import IDGenerator
from a2a.types.a2a_pb2 import (
    Artifact,
    CancelTaskRequest,
    Message,
    Part,
    SendMessageRequest,
    Task,
    TaskArtifactUpdateEvent,
)
from a2a.utils.errors import InvalidParamsError
from google.protobuf import struct_pb2


class TestRequestContext:
    """Tests for the RequestContext class."""

    @pytest.fixture
    def mock_message(self) -> Mock:
        """Fixture for a mock Message."""
        return Mock(spec=Message, task_id=None, context_id=None)

    @pytest.fixture
    def mock_params(self, mock_message: Mock) -> Mock:
        """Fixture for a mock SendMessageRequest."""
        return Mock(spec=SendMessageRequest, message=mock_message)

    @pytest.fixture
    def mock_task(self) -> Mock:
        """Fixture for a mock Task."""
        return Mock(spec=Task, id='task-123', context_id='context-456')

    def test_init_without_params(self) -> None:
        """Test initialization without parameters."""
        context = RequestContext(ServerCallContext())
        assert context.message is None
        assert context.task_id is None
        assert context.context_id is None
        assert context.current_task is None
        assert context.related_tasks == []

    def test_init_with_params_no_ids(self, mock_params: Mock) -> None:
        """Test initialization with params but no task or context IDs."""
        with patch(
            'uuid.uuid4',
            side_effect=[
                uuid.UUID('00000000-0000-0000-0000-000000000001'),
                uuid.UUID('00000000-0000-0000-0000-000000000002'),
            ],
        ):
            context = RequestContext(ServerCallContext(), request=mock_params)

        assert context.message == mock_params.message
        assert context.task_id == '00000000-0000-0000-0000-000000000001'
        assert (
            mock_params.message.task_id
            == '00000000-0000-0000-0000-000000000001'
        )
        assert context.context_id == '00000000-0000-0000-0000-000000000002'
        assert (
            mock_params.message.context_id
            == '00000000-0000-0000-0000-000000000002'
        )

    def test_init_with_task_id(self, mock_params: Mock) -> None:
        """Test initialization with task ID provided."""
        task_id = 'task-123'
        context = RequestContext(
            ServerCallContext(), request=mock_params, task_id=task_id
        )

        assert context.task_id == task_id
        assert mock_params.message.task_id == task_id

    def test_init_with_context_id(self, mock_params: Mock) -> None:
        """Test initialization with context ID provided."""
        context_id = 'context-456'
        context = RequestContext(
            ServerCallContext(), request=mock_params, context_id=context_id
        )

        assert context.context_id == context_id
        assert mock_params.message.context_id == context_id

    def test_init_with_both_ids(self, mock_params: Mock) -> None:
        """Test initialization with both task and context IDs provided."""
        task_id = 'task-123'
        context_id = 'context-456'
        context = RequestContext(
            ServerCallContext(),
            request=mock_params,
            task_id=task_id,
            context_id=context_id,
        )

        assert context.task_id == task_id
        assert mock_params.message.task_id == task_id
        assert context.context_id == context_id
        assert mock_params.message.context_id == context_id

    def test_init_with_task(self, mock_params: Mock, mock_task: Mock) -> None:
        """Test initialization with a task object."""
        context = RequestContext(
            ServerCallContext(), request=mock_params, task=mock_task
        )

        assert context.current_task == mock_task

    def test_get_user_input_no_params(self) -> None:
        """Test get_user_input with no params returns empty string."""
        context = RequestContext(ServerCallContext())
        assert context.get_user_input() == ''

    def test_attach_related_task(self, mock_task: Mock) -> None:
        """Test attach_related_task adds a task to related_tasks."""
        context = RequestContext(ServerCallContext())
        assert len(context.related_tasks) == 0

        context.attach_related_task(mock_task)
        assert len(context.related_tasks) == 1
        assert context.related_tasks[0] == mock_task

        # Test adding multiple tasks
        another_task = Mock(spec=Task)
        context.attach_related_task(another_task)
        assert len(context.related_tasks) == 2
        assert context.related_tasks[1] == another_task

    def test_current_task_property(self, mock_task: Mock) -> None:
        """Test current_task getter and setter."""
        context = RequestContext(ServerCallContext())
        assert context.current_task is None

        context.current_task = mock_task
        assert context.current_task == mock_task

        # Change current task
        new_task = Mock(spec=Task)
        context.current_task = new_task
        assert context.current_task == new_task

    def test_check_or_generate_task_id_no_params(self) -> None:
        """Test _check_or_generate_task_id with no params does nothing."""
        context = RequestContext(ServerCallContext())
        context._check_or_generate_task_id()
        assert context.task_id is None

    def test_check_or_generate_task_id_with_existing_task_id(
        self, mock_params: Mock
    ) -> None:
        """Test _check_or_generate_task_id with existing task ID."""
        existing_id = 'existing-task-id'
        mock_params.message.task_id = existing_id

        context = RequestContext(ServerCallContext(), request=mock_params)
        # The method is called during initialization

        assert context.task_id == existing_id
        assert mock_params.message.task_id == existing_id

    def test_check_or_generate_task_id_with_custom_id_generator(
        self, mock_params: Mock
    ) -> None:
        """Test _check_or_generate_task_id uses custom ID generator when provided."""
        id_generator = Mock(spec=IDGenerator)
        id_generator.generate.return_value = 'custom-task-id'

        context = RequestContext(
            ServerCallContext(),
            request=mock_params,
            task_id_generator=id_generator,
        )
        # The method is called during initialization

        assert context.task_id == 'custom-task-id'

    def test_check_or_generate_context_id_no_params(self) -> None:
        """Test _check_or_generate_context_id with no params does nothing."""
        context = RequestContext(ServerCallContext())
        context._check_or_generate_context_id()
        assert context.context_id is None

    def test_check_or_generate_context_id_with_existing_context_id(
        self, mock_params: Mock
    ) -> None:
        """Test _check_or_generate_context_id with existing context ID."""
        existing_id = 'existing-context-id'
        mock_params.message.context_id = existing_id

        context = RequestContext(ServerCallContext(), request=mock_params)
        # The method is called during initialization

        assert context.context_id == existing_id
        assert mock_params.message.context_id == existing_id

    def test_check_or_generate_context_id_with_custom_id_generator(
        self, mock_params: Mock
    ) -> None:
        """Test _check_or_generate_context_id uses custom ID generator when provided."""
        id_generator = Mock(spec=IDGenerator)
        id_generator.generate.return_value = 'custom-context-id'

        context = RequestContext(
            ServerCallContext(),
            request=mock_params,
            context_id_generator=id_generator,
        )
        # The method is called during initialization

        assert context.context_id == 'custom-context-id'

    def test_init_raises_error_on_task_id_mismatch(
        self, mock_params: Mock, mock_task: Mock
    ) -> None:
        """Test that an error is raised if provided task_id mismatches task.id."""
        with pytest.raises(InvalidParamsError) as exc_info:
            RequestContext(
                ServerCallContext(),
                request=mock_params,
                task_id='wrong-task-id',
                task=mock_task,
            )
        assert 'bad task id' in exc_info.value.message

    def test_init_raises_error_on_context_id_mismatch(
        self, mock_params: Mock, mock_task: Mock
    ) -> None:
        """Test that an error is raised if provided context_id mismatches task.context_id."""
        # Set a valid task_id to avoid that error
        mock_params.message.task_id = mock_task.id

        with pytest.raises(InvalidParamsError) as exc_info:
            RequestContext(
                ServerCallContext(),
                request=mock_params,
                task_id=mock_task.id,
                context_id='wrong-context-id',
                task=mock_task,
            )

        assert 'bad context id' in exc_info.value.message

    def test_with_related_tasks_provided(self, mock_task: Mock) -> None:
        """Test initialization with related tasks provided."""
        related_tasks = [mock_task, Mock(spec=Task)]
        context = RequestContext(
            ServerCallContext(), related_tasks=related_tasks
        )  # type: ignore[arg-type]

        assert context.related_tasks == related_tasks
        assert len(context.related_tasks) == 2

    def test_message_property_without_params(self) -> None:
        """Test message property returns None when no params are provided."""
        context = RequestContext(ServerCallContext())
        assert context.message is None

    def test_message_property_with_params(self, mock_params: Mock) -> None:
        """Test message property returns the message from params."""
        context = RequestContext(ServerCallContext(), request=mock_params)
        assert context.message == mock_params.message

    def test_metadata_property_without_content(self) -> None:
        """Test metadata property returns empty dict when no content are provided."""
        context = RequestContext(ServerCallContext())
        assert context.metadata == {}

    def test_metadata_property_with_content(self, mock_params: Mock) -> None:
        """Test metadata property returns the metadata from params."""
        struct = struct_pb2.Struct()
        struct['key'] = 'value'
        mock_params.metadata = struct
        context = RequestContext(ServerCallContext(), request=mock_params)
        assert context.metadata == {'key': 'value'}

    def test_metadata_property_with_real_struct_nested(self) -> None:
        """Regression: `dict(struct)` leaves nested Struct/ListValue as raw
        protobuf objects, breaking JSON serialization of the returned dict.
        """
        request = SendMessageRequest()
        request.metadata['flat_str'] = 'value1'
        request.metadata['nested'] = {'a': 1, 'b': [1, 2, 3]}

        md = RequestContext(ServerCallContext(), request=request).metadata

        assert json.loads(json.dumps(md)) == {
            'flat_str': 'value1',
            'nested': {'a': 1.0, 'b': [1.0, 2.0, 3.0]},
        }

    def test_init_with_existing_ids_in_message(
        self, mock_message: Mock, mock_params: Mock
    ) -> None:
        """Test initialization with existing IDs in the message."""
        mock_message.task_id = 'existing-task-id'
        mock_message.context_id = 'existing-context-id'

        context = RequestContext(ServerCallContext(), request=mock_params)

        assert context.task_id == 'existing-task-id'
        assert context.context_id == 'existing-context-id'
        # No new UUIDs should be generated

    def test_init_with_task_id_and_existing_task_id_match(
        self, mock_params: Mock, mock_task: Mock
    ) -> None:
        """Test initialization succeeds when task_id matches task.id."""
        mock_params.message.task_id = mock_task.id

        context = RequestContext(
            ServerCallContext(),
            request=mock_params,
            task_id=mock_task.id,
            task=mock_task,
        )

        assert context.task_id == mock_task.id
        assert context.current_task == mock_task

    def test_init_with_context_id_and_existing_context_id_match(
        self, mock_params: Mock, mock_task: Mock
    ) -> None:
        """Test initialization succeeds when context_id matches task.context_id."""
        mock_params.message.task_id = mock_task.id  # Set matching task ID
        mock_params.message.context_id = mock_task.context_id

        context = RequestContext(
            ServerCallContext(),
            request=mock_params,
            task_id=mock_task.id,
            context_id=mock_task.context_id,
            task=mock_task,
        )

        assert context.context_id == mock_task.context_id
        assert context.current_task == mock_task

    def test_extension_handling(self) -> None:
        """Test that requested_extensions is exposed via RequestContext."""
        call_context = ServerCallContext(requested_extensions={'foo', 'bar'})
        context = RequestContext(call_context=call_context)

        assert context.requested_extensions == {'foo', 'bar'}

    def test_init_with_cancel_task_request_metadata(
        self, mock_task: Mock
    ) -> None:
        """Test RequestContext exposes metadata from CancelTaskRequest safely."""
        cancel_request = CancelTaskRequest(
            id=mock_task.id,
            metadata={
                'reason': 'user_aborted',
                'nested': {'attempt': 2, 'flags': ['urgent', 'manual']},
            },
        )
        context = RequestContext(
            call_context=ServerCallContext(),
            request=cancel_request,
            task_id=mock_task.id,
            context_id=mock_task.context_id,
            task=mock_task,
        )

        assert context.metadata == {
            'reason': 'user_aborted',
            'nested': {'attempt': 2.0, 'flags': ['urgent', 'manual']},
        }
        assert context.message is None
        assert context.configuration is None
        assert context.get_user_input() == ''
        assert context.task_id == mock_task.id
        assert context.context_id == mock_task.context_id
        assert context.current_task == mock_task

    def test_init_with_cancel_task_request_without_metadata(
        self, mock_task: Mock
    ) -> None:
        """Test RequestContext returns empty metadata when CancelTaskRequest has none."""
        cancel_request = CancelTaskRequest(id=mock_task.id)
        context = RequestContext(
            call_context=ServerCallContext(),
            request=cancel_request,
            task_id=mock_task.id,
            context_id=mock_task.context_id,
            task=mock_task,
        )

        assert context.metadata == {}
        assert context.message is None

    def _artifacts_only_request(
        self, task_id: str, context_id: str
    ) -> SendMessageRequest:
        return SendMessageRequest(
            artifact_updates=[
                TaskArtifactUpdateEvent(
                    task_id=task_id,
                    context_id=context_id,
                    artifact=Artifact(
                        artifact_id='a-1',
                        parts=[Part(text='draft')],
                    ),
                )
            ]
        )

    def test_init_raises_error_on_task_id_mismatch_artifacts_only(
        self,
    ) -> None:
        """Test that an artifacts-only request rejects mismatched task_id."""
        task = Task(id='task-123', context_id='context-456')
        request = self._artifacts_only_request('wrong-task-id', 'context-456')

        with pytest.raises(InvalidParamsError, match='bad task id'):
            RequestContext(
                ServerCallContext(),
                request=request,
                task_id='wrong-task-id',
                context_id='context-456',
                task=task,
            )
        assert not request.HasField('message')

    def test_init_raises_error_on_context_id_mismatch_artifacts_only(
        self,
    ) -> None:
        """Test that an artifacts-only request rejects mismatched context_id."""
        task = Task(id='task-123', context_id='context-456')
        request = self._artifacts_only_request('task-123', 'wrong-context-id')

        with pytest.raises(InvalidParamsError, match='bad context id'):
            RequestContext(
                ServerCallContext(),
                request=request,
                task_id='task-123',
                context_id='wrong-context-id',
                task=task,
            )
        assert not request.HasField('message')

    @pytest.mark.asyncio
    async def test_simple_builder_raises_error_on_id_mismatch_artifacts_only(
        self,
    ) -> None:
        """Test that SimpleRequestContextBuilder rejects mismatched task_id on artifacts-only requests."""
        builder = SimpleRequestContextBuilder()
        task = Task(id='task-123', context_id='context-456')
        request = self._artifacts_only_request('wrong-task-id', 'context-456')

        with pytest.raises(InvalidParamsError, match='bad task id'):
            await builder.build(
                ServerCallContext(),
                params=request,
                task_id='wrong-task-id',
                context_id='context-456',
                task=task,
            )
        assert not request.HasField('message')
