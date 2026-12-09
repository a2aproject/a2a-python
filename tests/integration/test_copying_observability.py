from typing import NamedTuple

import pytest

from a2a.client.client import Client, ClientConfig
from a2a.client.client_factory import ClientFactory
from a2a.helpers.proto_helpers import new_task_from_user_message
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events import EventQueue
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import create_agent_card_routes, create_jsonrpc_routes
from a2a.server.tasks import TaskUpdater
from a2a.server.tasks.inmemory_task_store import InMemoryTaskStore
from a2a.types import (
    AgentCapabilities,
    AgentCard,
    AgentInterface,
    AgentSkill,
    Artifact,
    GetTaskRequest,
    Message,
    Part,
    Role,
    SendMessageRequest,
    TaskState,
)
from a2a.utils import TransportProtocol
from a2a.utils._httpx_compat import httpx_lib
from starlette.applications import Starlette


pytestmark = pytest.mark.httpx2


class MockMutatingAgentExecutor(AgentExecutor):
    async def execute(self, context: RequestContext, event_queue: EventQueue):
        assert context.task_id is not None
        assert context.context_id is not None
        task_updater = TaskUpdater(
            event_queue,
            context.task_id,
            context.context_id,
        )

        user_input = context.get_user_input()

        if user_input == 'Init task':
            # Explicitly save status change to ensure task exists with some state
            task = new_task_from_user_message(context.message)
            task.id = context.task_id
            task.context_id = context.context_id
            task.status.state = TaskState.TASK_STATE_WORKING
            await event_queue.enqueue_event(task)

            await task_updater.update_status(
                TaskState.TASK_STATE_WORKING,
                message=task_updater.new_agent_message(
                    [Part(text='task working')]
                ),
            )
        else:
            # Mutate the task WITHOUT saving it properly
            assert context.current_task is not None
            context.current_task.artifacts.append(
                Artifact(
                    name='leaked-artifact',
                    parts=[Part(text='leaked artifact')],
                )
            )

    async def cancel(self, context: RequestContext, event_queue: EventQueue):
        raise NotImplementedError('Cancellation is not supported')


@pytest.fixture
def agent_card() -> AgentCard:
    return AgentCard(
        name='Mutating Agent',
        description='Real in-memory integration testing.',
        version='1.0.0',
        capabilities=AgentCapabilities(
            streaming=True, push_notifications=False
        ),
        skills=[
            AgentSkill(
                id='mut',
                name='Mut',
                description='Mutating skill.',
                tags=['mut'],
            )
        ],
        default_input_modes=['text/plain'],
        default_output_modes=['text/plain'],
        supported_interfaces=[
            AgentInterface(
                protocol_binding=TransportProtocol.JSONRPC,
                url='http://testserver',
                protocol_version='1.0',
            ),
        ],
    )


class ClientSetup(NamedTuple):
    client: Client
    task_store: InMemoryTaskStore


def setup_client(agent_card: AgentCard) -> ClientSetup:
    task_store = InMemoryTaskStore()
    handler = DefaultRequestHandler(
        agent_executor=MockMutatingAgentExecutor(),
        task_store=task_store,
        agent_card=agent_card,
        extended_agent_card=agent_card,
    )
    agent_card_routes = create_agent_card_routes(
        agent_card=agent_card, card_url='/'
    )
    jsonrpc_routes = create_jsonrpc_routes(
        request_handler=handler,
        rpc_url='/',
    )
    app = Starlette(routes=[*agent_card_routes, *jsonrpc_routes])
    httpx_client = httpx_lib.AsyncClient(
        transport=httpx_lib.ASGITransport(app=app), base_url='http://testserver'
    )
    factory = ClientFactory(
        config=ClientConfig(
            httpx_client=httpx_client,
            supported_protocol_bindings=[TransportProtocol.JSONRPC],
        )
    )
    client = factory.create(agent_card)
    return ClientSetup(
        client=client,
        task_store=task_store,
    )


@pytest.mark.asyncio
async def test_mutation_observability(agent_card: AgentCard):
    """Tests that unsaved task mutations are not observable by the client.

    InMemoryTaskStore always copies tasks on save/get, so an agent mutating its
    in-memory task without saving does not leak changes to the client.
    """
    client_setup = setup_client(agent_card)
    client = client_setup.client

    # 1. First message to create the task
    message_to_send = Message(
        role=Role.ROLE_USER,
        message_id='msg-mut-init',
        parts=[Part(text='Init task')],
    )

    events = [
        event
        async for event in client.send_message(
            request=SendMessageRequest(message=message_to_send)
        )
    ]

    event = events[-1]
    assert event.HasField('status_update')
    task_id = event.status_update.task_id

    # 2. Second message to mutate it
    message_to_send_2 = Message(
        role=Role.ROLE_USER,
        message_id='msg-mut-do',
        task_id=task_id,
        parts=[Part(text='Update task without saving it')],
    )
    _ = [
        event
        async for event in client.send_message(
            request=SendMessageRequest(message=message_to_send_2)
        )
    ]

    # 3. Get task via client
    retrieved_task = await client.get_task(request=GetTaskRequest(id=task_id))

    # 4. The un-saved artifact is NOT leaked to the client
    assert len(retrieved_task.artifacts) == 0
