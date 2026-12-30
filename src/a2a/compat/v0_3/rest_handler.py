import logging

from collections.abc import AsyncIterator
from typing import TYPE_CHECKING, Any

from google.protobuf.json_format import MessageToDict


if TYPE_CHECKING:
    from starlette.requests import Request

    from a2a.server.request_handlers.request_handler import RequestHandler

    _package_starlette_installed = True
else:
    try:
        from starlette.requests import Request

        _package_starlette_installed = True
    except ImportError:
        Request = Any

        _package_starlette_installed = False

from a2a.compat.v0_3 import a2a_v0_3_pb2 as pb2_v03
from a2a.compat.v0_3 import proto_utils
from a2a.compat.v0_3 import types as types_v03
from a2a.compat.v0_3.request_handler import RequestHandler03
from a2a.server.context import ServerCallContext
from a2a.utils import constants
from a2a.utils.errors import InvalidParamsError
from a2a.utils.proto_utils import parse_lenient
from a2a.utils.telemetry import SpanKind, trace_class
from a2a.utils.version_validator import validate_version


logger = logging.getLogger(__name__)


def _parse_send_message_request(body: bytes) -> types_v03.SendMessageRequest:
    """Parses a v0.3 REST SendMessage body into a compat request model."""
    v03_pb_msg = pb2_v03.SendMessageRequest()
    parse_lenient(body, v03_pb_msg)
    try:
        v03_params_msg = proto_utils.FromProto.message_send_params(v03_pb_msg)
        return types_v03.SendMessageRequest(id='', params=v03_params_msg)
    except ValueError as e:
        raise InvalidParamsError(
            message=f'Invalid message parameters: {e}'
        ) from e


@trace_class(kind=SpanKind.SERVER)
class REST03Handler:
    """Maps incoming REST-like (JSON+HTTP) requests to the appropriate request handler method and formats responses for v0.3 compatibility."""

    def __init__(
        self,
        request_handler: 'RequestHandler',
    ):
        """Initializes the REST03Handler.

        Args:
          request_handler: The underlying `RequestHandler` instance to delegate requests to (v1.0).
        """
        self.handler03 = RequestHandler03(request_handler=request_handler)

    @validate_version(constants.PROTOCOL_VERSION_0_3)
    async def on_message_send(
        self,
        request: Request,
        context: ServerCallContext,
    ) -> dict[str, Any]:
        """Handles the 'message/send' REST method.

        Args:
            request: The incoming `Request` object.
            context: Context provided by the server.

        Returns:
            A `dict` containing the result (Task or Message) in v0.3 format.
        """
        body = await request.body()
        rpc_req = _parse_send_message_request(body)

        v03_resp = await self.handler03.on_message_send(rpc_req, context)

        pb2_v03_resp = proto_utils.ToProto.task_or_message(v03_resp)
        return MessageToDict(pb2_v03_resp)

    @validate_version(constants.PROTOCOL_VERSION_0_3)
    async def on_message_send_stream(
        self,
        request: Request,
        context: ServerCallContext,
    ) -> AsyncIterator[dict[str, Any]]:
        """Handles the 'message/stream' REST method.

        Args:
            request: The incoming `Request` object.
            context: Context provided by the server.

        Yields:
            JSON serialized objects containing streaming events in v0.3 format.
        """
        body = await request.body()
        rpc_req = _parse_send_message_request(body)

        async for v03_stream_resp in self.handler03.on_message_send_stream(
            rpc_req, context
        ):
            v03_pb_resp = proto_utils.ToProto.stream_response(
                v03_stream_resp.result
            )
            yield MessageToDict(v03_pb_resp)

    @validate_version(constants.PROTOCOL_VERSION_0_3)
    async def on_cancel_task(
        self,
        request: Request,
        context: ServerCallContext,
    ) -> dict[str, Any]:
        """Handles the 'tasks/cancel' REST method.

        Args:
            request: The incoming `Request` object.
            context: Context provided by the server.

        Returns:
            A `dict` containing the updated Task in v0.3 format.
        """
        task_id = request.path_params['id']
        rpc_req = types_v03.CancelTaskRequest(
            id='',
            params=types_v03.TaskIdParams(id=task_id),
        )

        v03_resp = await self.handler03.on_cancel_task(rpc_req, context)
        pb2_v03_task = proto_utils.ToProto.task(v03_resp)
        return MessageToDict(pb2_v03_task)

    @validate_version(constants.PROTOCOL_VERSION_0_3)
    async def on_subscribe_to_task(
        self,
        request: Request,
        context: ServerCallContext,
    ) -> AsyncIterator[dict[str, Any]]:
        """Handles the 'tasks/{id}:subscribe' REST method.

        Args:
            request: The incoming `Request` object.
            context: Context provided by the server.

        Yields:
            JSON serialized objects containing streaming events in v0.3 format.
        """
        task_id = request.path_params['id']
        rpc_req = types_v03.TaskResubscriptionRequest(
            id='',
            params=types_v03.TaskIdParams(id=task_id),
        )

        async for v03_stream_resp in self.handler03.on_subscribe_to_task(
            rpc_req, context
        ):
            v03_pb_resp = proto_utils.ToProto.stream_response(
                v03_stream_resp.result
            )
            yield MessageToDict(v03_pb_resp)

    @validate_version(constants.PROTOCOL_VERSION_0_3)
    async def get_push_notification(
        self,
        request: Request,
        context: ServerCallContext,
    ) -> dict[str, Any]:
        """Handles the 'tasks/pushNotificationConfig/get' REST method.

        Args:
            request: The incoming `Request` object.
            context: Context provided by the server.

        Returns:
            A `dict` containing the config in v0.3 format.
        """
        task_id = request.path_params['id']
        push_id = request.path_params['push_id']

        rpc_req = types_v03.GetTaskPushNotificationConfigRequest(
            id='',
            params=types_v03.GetTaskPushNotificationConfigParams(
                id=task_id, push_notification_config_id=push_id
            ),
        )

        v03_resp = await self.handler03.on_get_task_push_notification_config(
            rpc_req, context
        )
        pb2_v03_config = proto_utils.ToProto.task_push_notification_config(
            v03_resp
        )
        return MessageToDict(pb2_v03_config)

    @validate_version(constants.PROTOCOL_VERSION_0_3)
    async def delete_push_notification(
        self,
        request: Request,
        context: ServerCallContext,
    ) -> dict[str, Any]:
        """Handles the 'tasks/pushNotificationConfig/delete' REST method.

        Args:
            request: The incoming `Request` object.
            context: Context provided by the server.

        Returns:
            An empty `dict`, the JSON form of `google.protobuf.Empty`.
        """
        task_id = request.path_params['id']
        push_id = request.path_params['push_id']

        rpc_req = types_v03.DeleteTaskPushNotificationConfigRequest(
            id='',
            params=types_v03.DeleteTaskPushNotificationConfigParams(
                id=task_id, push_notification_config_id=push_id
            ),
        )

        await self.handler03.on_delete_task_push_notification_config(
            rpc_req, context
        )
        return {}

    @validate_version(constants.PROTOCOL_VERSION_0_3)
    async def set_push_notification(
        self,
        request: Request,
        context: ServerCallContext,
    ) -> dict[str, Any]:
        """Handles the 'tasks/pushNotificationConfig/set' REST method.

        Args:
            request: The incoming `Request` object.
            context: Context provided by the server.

        Returns:
            A `dict` containing the config object in v0.3 format.
        """
        task_id = request.path_params['id']
        body = await request.body()

        v03_pb_push = pb2_v03.CreateTaskPushNotificationConfigRequest()
        parse_lenient(body, v03_pb_push)
        # The v0.3 REST body is just {config}; the task comes from the path.
        v03_pb_push.parent = f'tasks/{task_id}'

        v03_params_push = (
            proto_utils.FromProto.task_push_notification_config_request(
                v03_pb_push
            )
        )
        v03_params_push.task_id = task_id

        rpc_req_push = types_v03.SetTaskPushNotificationConfigRequest(
            id='',
            params=v03_params_push,
        )

        v03_resp = await self.handler03.on_create_task_push_notification_config(
            rpc_req_push, context
        )
        pb2_v03_config = proto_utils.ToProto.task_push_notification_config(
            v03_resp
        )
        return MessageToDict(pb2_v03_config)

    @validate_version(constants.PROTOCOL_VERSION_0_3)
    async def on_get_task(
        self,
        request: Request,
        context: ServerCallContext,
    ) -> dict[str, Any]:
        """Handles the 'v1/tasks/{id}' REST method.

        Args:
            request: The incoming `Request` object.
            context: Context provided by the server.

        Returns:
            A `Task` object containing the Task in v0.3 format.
        """
        task_id = request.path_params['id']
        history_length_str = request.query_params.get('historyLength')
        try:
            history_length = (
                int(history_length_str) if history_length_str else None
            )
        except ValueError as e:
            raise InvalidParamsError(
                message=f'Failed to parse historyLength field: {e}.'
            ) from e

        rpc_req = types_v03.GetTaskRequest(
            id='',
            params=types_v03.TaskQueryParams(
                id=task_id, history_length=history_length
            ),
        )

        v03_resp = await self.handler03.on_get_task(rpc_req, context)
        pb2_v03_task = proto_utils.ToProto.task(v03_resp)
        return MessageToDict(pb2_v03_task)

    @validate_version(constants.PROTOCOL_VERSION_0_3)
    async def list_push_notifications(
        self,
        request: Request,
        context: ServerCallContext,
    ) -> dict[str, Any]:
        """Handles the 'tasks/pushNotificationConfig/list' REST method."""
        task_id = request.path_params['id']

        rpc_req = types_v03.ListTaskPushNotificationConfigRequest(
            id='',
            params=types_v03.ListTaskPushNotificationConfigParams(id=task_id),
        )

        v03_resp = await self.handler03.on_list_task_push_notification_configs(
            rpc_req, context
        )

        pb2_v03_resp = pb2_v03.ListTaskPushNotificationConfigResponse(
            configs=[
                proto_utils.ToProto.task_push_notification_config(c)
                for c in v03_resp
            ]
        )

        return MessageToDict(pb2_v03_resp)

    @validate_version(constants.PROTOCOL_VERSION_0_3)
    async def on_get_extended_agent_card(
        self,
        request: Request,
        context: ServerCallContext,
    ) -> dict[str, Any]:
        """Handles the 'v1/agent/authenticatedExtendedAgentCard' REST method."""
        rpc_req = types_v03.GetAuthenticatedExtendedCardRequest(id=0)
        v03_resp = await self.handler03.on_get_extended_agent_card(
            rpc_req, context
        )
        return v03_resp.model_dump(mode='json', exclude_none=True)
