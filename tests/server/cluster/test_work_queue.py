import asyncio

import pytest

from a2a.server.cluster import InMemoryWorkQueue
from a2a.server.cluster.call_context_codec import (
    DefaultCallContextCodec,
    ForwardedUser,
)
from a2a.server.cluster.work_queue import (
    LOCAL_CLAIM,
    Admission,
    Outcome,
    WorkItem,
)
from a2a.server.context import ServerCallContext
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.tasks import InMemoryTaskStore, TaskStore
from a2a.types.a2a_pb2 import (
    AgentCapabilities,
    AgentCard,
    AgentInterface,
    AgentSkill,
    CancelTaskRequest,
    Task,
)

from .conftest import SampleUser


def _card() -> AgentCard:
    return AgentCard(
        name='WorkQueue Agent',
        description='Agent for work queue tests.',
        version='1.0.0',
        supported_interfaces=[
            AgentInterface(
                url='http://localhost:8000',
                protocol_binding='JSONRPC',
                protocol_version='1.0',
            )
        ],
        capabilities=AgentCapabilities(streaming=True),
        default_input_modes=['text/plain'],
        default_output_modes=['text/plain'],
        skills=[
            AgentSkill(
                id='wq',
                name='WorkQueue',
                description='Work queue test skill.',
                tags=['test'],
            )
        ],
    )


class RecordingWorker:
    def __init__(self) -> None:
        self.items: list[tuple[WorkItem, object]] = []

    async def handle(self, item, claim) -> Admission:  # noqa: ANN001
        self.items.append((item, claim))
        future = asyncio.get_running_loop().create_future()
        future.set_result(Outcome(result=Task(id=item.task_id)))
        return Admission(outcome=future)

    async def recover(self, task_id, context, reason) -> None:  # noqa: ANN001
        pass


@pytest.mark.asyncio
async def test_in_memory_queue_runs_items_locally_with_the_live_context() -> (
    None
):
    queue = InMemoryWorkQueue()
    worker = RecordingWorker()
    queue.register(worker)
    context = ServerCallContext(user=SampleUser('alice'))
    context.state['headers'] = {'x': '1'}
    item = WorkItem('t1', CancelTaskRequest(id='t1'), context)

    admission = await queue.submit(item)

    assert (await admission.outcome).result.id == 't1'
    [(seen, claim)] = worker.items
    assert seen is item
    assert seen.call_context.state['headers'] == {'x': '1'}
    assert claim is LOCAL_CLAIM


@pytest.mark.asyncio
async def test_in_memory_queue_needs_a_worker() -> None:
    queue = InMemoryWorkQueue()
    with pytest.raises(RuntimeError, match='No TaskWorker'):
        await queue.submit(
            WorkItem('t1', CancelTaskRequest(), ServerCallContext())
        )


def test_a_queue_serves_one_handler() -> None:
    queue = InMemoryWorkQueue()

    def handler() -> DefaultRequestHandler:
        return DefaultRequestHandler(
            agent_executor=None,  # ty: ignore[invalid-argument-type]
            task_store=InMemoryTaskStore(),
            agent_card=_card(),
            work_queue=queue,
        )

    handler()
    with pytest.raises(RuntimeError, match='one request handler'):
        handler()


def test_codec_round_trips_identity_and_drops_state() -> None:
    codec = DefaultCallContextCodec()
    context = ServerCallContext(
        user=SampleUser('alice'),
        tenant='acme',
        requested_extensions={'b', 'a'},
    )
    context.state['headers'] = {'authorization': 'secret'}

    decoded = codec.decode(codec.encode(context))

    assert isinstance(decoded.user, ForwardedUser)
    assert decoded.user.user_name == 'alice'
    assert decoded.user.is_authenticated
    assert decoded.tenant == 'acme'
    assert decoded.requested_extensions == {'a', 'b'}
    assert decoded.state == {}


def test_codec_keeps_an_unauthenticated_caller_unauthenticated() -> None:
    codec = DefaultCallContextCodec()
    decoded = codec.decode(codec.encode(ServerCallContext()))
    assert not decoded.user.is_authenticated
    assert decoded.user.user_name == ''


def test_codec_state_keys_allow_list() -> None:
    codec = DefaultCallContextCodec(state_keys={'trace_id', 'org'})
    context = ServerCallContext(user=SampleUser('alice'), tenant='t')
    context.state['trace_id'] = 'abc-123'
    context.state['headers'] = {'authorization': 'Bearer secret'}

    encoded = codec.encode(context)
    assert encoded['state'] == {'trace_id': 'abc-123'}
    decoded = codec.decode(encoded)
    assert decoded.state == {'trace_id': 'abc-123'}
    assert 'headers' not in decoded.state


def test_cluster_all_hides_internal_handshake_types() -> None:
    import a2a.server.cluster as cluster

    exported = set(cluster.__all__)
    assert {
        'WorkQueue',
        'InMemoryWorkQueue',
        'DatabaseWorkQueue',
        'CallContextCodec',
        'DefaultCallContextCodec',
        'ForwardedUser',
        'ClaimLostError',
    } <= exported
    assert not (
        {'WorkItem', 'Admission', 'Outcome', 'TaskClaim', 'TaskWorker'}
        & exported
    )


def test_handler_warns_on_interrupted_task_timeout_and_missing_work_queue() -> (
    None
):
    from unittest.mock import MagicMock

    from a2a.server.cluster.event_stream import TaskEventStream

    with pytest.warns(DeprecationWarning, match='interrupted_task_timeout'):
        DefaultRequestHandler(
            agent_executor=None,  # ty: ignore[invalid-argument-type]
            task_store=InMemoryTaskStore(),
            agent_card=_card(),
            interrupted_task_timeout=5.0,
        )

    store = MagicMock(spec=TaskStore)
    stream = MagicMock(spec=TaskEventStream)
    with pytest.warns(UserWarning, match='without a shared work_queue'):
        DefaultRequestHandler(
            agent_executor=None,  # ty: ignore[invalid-argument-type]
            task_store=store,
            agent_card=_card(),
            event_stream=stream,
        )


@pytest.mark.asyncio
async def test_handler_aclose_drains_registry_when_work_queue_aclose_fails() -> (
    None
):
    from unittest.mock import AsyncMock

    class FailingCloseQueue(InMemoryWorkQueue):
        async def aclose(self) -> None:
            raise RuntimeError('db down')

    handler = DefaultRequestHandler(
        agent_executor=None,  # ty: ignore[invalid-argument-type]
        task_store=InMemoryTaskStore(),
        agent_card=_card(),
        work_queue=FailingCloseQueue(),
    )
    handler._active_task_registry.aclose = AsyncMock()  # noqa: SLF001

    with pytest.raises(RuntimeError, match='db down'):
        await handler.aclose()

    handler._active_task_registry.aclose.assert_awaited_once()  # noqa: SLF001
