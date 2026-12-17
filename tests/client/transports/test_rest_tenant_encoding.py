"""Exercise tenant routing through the REST client and server routes."""

from collections.abc import AsyncGenerator
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio

from a2a.client.transports.rest import RestTransport
from a2a.server.context import ServerCallContext
from a2a.server.request_handlers import RequestHandler
from a2a.server.routes import create_rest_routes
from a2a.types.a2a_pb2 import (
    AgentCard,
    DeleteTaskPushNotificationConfigRequest,
    GetTaskRequest,
    SubscribeToTaskRequest,
    Task,
)
from a2a.utils._httpx_compat import httpx_lib
from a2a.utils.constants import PROTOCOL_VERSION_CURRENT, VERSION_HEADER
from starlette.applications import Starlette


pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.httpx2,
    pytest.mark.parametrize(
        'tenant', ['team#blue', 'team?blue', 'team%2Fblue', 'team-blue', '']
    ),
]


@pytest_asyncio.fixture
async def rest_transport() -> AsyncGenerator[
    tuple[RestTransport, AsyncMock], None
]:
    handler = AsyncMock(spec=RequestHandler)
    handler.on_get_task.return_value = Task(id='task-1')
    handler.on_delete_task_push_notification_config.return_value = None

    async def events(
        params: SubscribeToTaskRequest, context: ServerCallContext
    ) -> AsyncGenerator[Task, None]:
        yield Task(id=params.id, context_id=context.tenant)

    handler.on_subscribe_to_task = MagicMock(side_effect=events)
    app = Starlette(routes=create_rest_routes(handler))
    async with httpx_lib.AsyncClient(
        transport=httpx_lib.ASGITransport(app=app),
        headers={VERSION_HEADER: PROTOCOL_VERSION_CURRENT},
    ) as http_client:
        yield RestTransport(http_client, AgentCard(), 'http://agent'), handler


async def test_get_task_preserves_tenant(
    tenant: str, rest_transport: tuple[RestTransport, AsyncMock]
) -> None:
    transport, handler = rest_transport

    task = await transport.get_task(GetTaskRequest(id='task-1', tenant=tenant))

    assert task.id == 'task-1'
    handler.on_get_task.assert_awaited_once()
    params, context = handler.on_get_task.call_args.args
    assert params.id == 'task-1'
    assert context.tenant == tenant


async def test_delete_push_config_preserves_tenant(
    tenant: str, rest_transport: tuple[RestTransport, AsyncMock]
) -> None:
    transport, handler = rest_transport

    await transport.delete_task_push_notification_config(
        DeleteTaskPushNotificationConfigRequest(
            task_id='task-1', id='config-1', tenant=tenant
        )
    )

    handler.on_delete_task_push_notification_config.assert_awaited_once()
    params, context = (
        handler.on_delete_task_push_notification_config.call_args.args
    )
    assert (params.task_id, params.id) == ('task-1', 'config-1')
    assert context.tenant == tenant


async def test_subscribe_preserves_tenant(
    tenant: str, rest_transport: tuple[RestTransport, AsyncMock]
) -> None:
    transport, handler = rest_transport

    events = [
        event
        async for event in transport.subscribe(
            SubscribeToTaskRequest(id='task-1', tenant=tenant)
        )
    ]

    assert len(events) == 1
    assert events[0].task.id == 'task-1'
    assert events[0].task.context_id == tenant
    handler.on_subscribe_to_task.assert_called_once()
