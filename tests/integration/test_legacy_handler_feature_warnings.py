"""End-to-end tests for LegacyRequestHandler A2A 1.1 feature warnings."""

import asyncio
import contextlib
import logging
import socket
import warnings

from collections.abc import AsyncGenerator, Iterator

import grpc
import pytest
import uvicorn

from a2a.client import Client, ClientConfig
from a2a.client.client_factory import ClientFactory
from a2a.helpers.proto_helpers import (
    new_task_from_user_message,
    new_text_message,
)
from a2a.server import request_handlers as rh, routes, tasks
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events import EventQueue
from a2a.types import a2a_pb2 as pb, a2a_pb2_grpc
from a2a.utils._httpx_compat import httpx_lib
from a2a.utils.constants import PROTOCOL_VERSION_1_1, TransportProtocol
from a2a.utils.errors import UnsupportedOperationError
from starlette.applications import Starlette


TIMEOUT = 10
_LOGGER = 'a2a.server.request_handlers.default_request_handler'
_DONE = pb.TaskState.TASK_STATE_COMPLETED


def _msg(
    text: str = 'ok',
    task_id: str | None = None,
    context_id: str | None = None,
) -> pb.Message:
    return new_text_message(
        text, role=pb.Role.ROLE_USER, task_id=task_id, context_id=context_id
    )


@contextlib.contextmanager
def _capture_warnings(
    caplog: pytest.LogCaptureFixture,
) -> Iterator[tuple[list[str], list[str]]]:
    logs, deps = [], []
    caplog.clear()
    with (
        caplog.at_level(logging.WARNING, logger=_LOGGER),
        warnings.catch_warnings(record=True) as caught,
    ):
        warnings.simplefilter('always')
        yield logs, deps
    logs[:] = [
        r.getMessage()
        for r in caplog.records
        if r.name == _LOGGER and r.levelno == logging.WARNING
    ]
    deps[:] = [
        str(w.message) for w in caught if w.category is DeprecationWarning
    ]


class _TestAgent(AgentExecutor):
    async def execute(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        assert context.message is not None
        task = context.current_task or new_task_from_user_message(
            context.message
        )
        if context.current_task is None:
            await event_queue.enqueue_event(task)
        updater = tasks.TaskUpdater(event_queue, task.id, task.context_id)
        if context.get_user_input() == 'ask':
            await updater.requires_input()
            return
        await updater.complete()

    async def cancel(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        raise NotImplementedError


class _ReadyServer(uvicorn.Server):
    def __init__(self, config: uvicorn.Config) -> None:
        super().__init__(config)
        self.ready = asyncio.Event()

    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        await super().startup(sockets=sockets)
        self.ready.set()


@contextlib.asynccontextmanager
async def _serve_client(
    binding: TransportProtocol, *, is_legacy: bool
) -> AsyncGenerator[Client, None]:
    async with contextlib.AsyncExitStack() as stack:
        is_grpc = binding == TransportProtocol.GRPC
        if is_grpc:
            grpc_srv = grpc.aio.server()
            url = f'localhost:{grpc_srv.add_insecure_port("[::]:0")}'
        else:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.bind(('127.0.0.1', 0))
            sock.listen(128)
            stack.callback(sock.close)
            url = f'http://127.0.0.1:{sock.getsockname()[1]}'

        card = pb.AgentCard(
            name='Agent',
            description='Test.',
            version='1.0.0',
            capabilities=pb.AgentCapabilities(
                streaming=True, user_artifacts=True
            ),
            skills=[
                pb.AgentSkill(id='t', name='T', description='T', tags=['t'])
            ],
            default_input_modes=['text/plain'],
            default_output_modes=['text/plain'],
            supported_interfaces=[
                pb.AgentInterface(
                    protocol_binding=binding,
                    url=url,
                    protocol_version=PROTOCOL_VERSION_1_1,
                )
            ],
        )
        cls = (
            rh.LegacyRequestHandler if is_legacy else rh.DefaultRequestHandlerV2
        )
        handler: rh.RequestHandler = cls(
            agent_executor=_TestAgent(),
            task_store=tasks.InMemoryTaskStore(),
            agent_card=card,
        )
        if isinstance(handler, rh.DefaultRequestHandlerV2):
            stack.push_async_callback(handler.aclose)

        http = None
        if is_grpc:
            a2a_pb2_grpc.add_A2AServiceServicer_to_server(
                rh.GrpcHandler(request_handler=handler), grpc_srv
            )
            await grpc_srv.start()
            stack.push_async_callback(grpc_srv.stop, 0)
        else:
            app_routes = (
                routes.create_jsonrpc_routes(
                    request_handler=handler, rpc_url='/'
                )
                if binding == TransportProtocol.JSONRPC
                else routes.create_rest_routes(request_handler=handler)
            )
            cfg = uvicorn.Config(
                Starlette(routes=app_routes), log_level='error', lifespan='off'
            )
            srv = _ReadyServer(cfg)
            serving = asyncio.create_task(srv.serve(sockets=[sock]))
            await asyncio.wait_for(srv.ready.wait(), timeout=TIMEOUT)

            async def _stop() -> None:
                srv.should_exit = True
                await asyncio.wait_for(serving, timeout=TIMEOUT)

            stack.push_async_callback(_stop)
            http = await stack.enter_async_context(
                httpx_lib.AsyncClient(timeout=TIMEOUT)
            )

        client = ClientFactory(
            ClientConfig(
                grpc_channel_factory=(
                    grpc.aio.insecure_channel if is_grpc else None
                ),
                httpx_client=http,
                streaming=True,
                stop_on_interrupted=True,
                supported_protocol_bindings=[binding],
            )
        ).create(card)
        stack.push_async_callback(client.close)
        yield client


async def _exercise(
    client: Client, task: pb.Task, feature: str, *, is_legacy: bool
) -> None:
    if feature == 'configuration.ifGenerationMatch':
        req = pb.SendMessageRequest(
            message=_msg(),
            configuration=pb.SendMessageConfiguration(if_generation_match=1),
        )
        events = [e async for e in client.send_message(req)]
        assert events[-1].status_update.status.state == _DONE
    elif feature == 'artifactUpdates':
        ask = pb.SendMessageRequest(message=_msg('ask'))
        waiting = [e async for e in client.send_message(ask)][0].task
        art = pb.Artifact(artifact_id='u1', parts=[pb.Part(text='doc')])
        update = pb.TaskArtifactUpdateEvent(
            task_id=waiting.id, context_id=waiting.context_id, artifact=art
        )
        req = pb.SendMessageRequest(
            message=_msg('ok', waiting.id, waiting.context_id),
            artifact_updates=[update],
        )
        if is_legacy:
            with pytest.raises(UnsupportedOperationError):
                _ = [e async for e in client.send_message(req)]
        else:
            events = [e async for e in client.send_message(req)]
            assert events[-1].status_update.status.state == _DONE
    elif feature == 'currentGeneration':
        req = pb.GetTaskRequest(id=task.id, current_generation=0)
        assert (await client.get_task(req)).id == task.id
    elif feature == 'SendLiveMessage':
        req = pb.SendMessageRequest(message=_msg())
        async with await client.send_live_message(req) as session:
            if is_legacy:
                with pytest.raises(UnsupportedOperationError):
                    _ = [e async for e in session]
            else:
                events = [e async for e in session]
                assert events[-1].status_update.status.state == _DONE
    else:
        raise AssertionError(f'Unexpected feature: {feature}')


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize('is_legacy', [True, False], ids=['legacy', 'v2'])
@pytest.mark.parametrize(
    'binding',
    (
        TransportProtocol.GRPC,
        TransportProtocol.HTTP_JSON,
        TransportProtocol.JSONRPC,
    ),
    ids=lambda b: b.value,
)
async def test_legacy_handler_feature_warnings_end_to_end(
    binding: TransportProtocol,
    is_legacy: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """LegacyRequestHandler warns on 1.1 features over every binding; V2 does not."""
    async with _serve_client(binding, is_legacy=is_legacy) as client:
        req = pb.SendMessageRequest(message=_msg())
        with _capture_warnings(caplog) as (plain_logs, plain_deps):
            events = [e async for e in client.send_message(req)]
        assert plain_logs == plain_deps == []
        task = events[0].task

        for feature in (
            'configuration.ifGenerationMatch',
            'artifactUpdates',
            'currentGeneration',
            'SendLiveMessage',
        ):
            with _capture_warnings(caplog) as (logs, deps):
                await _exercise(client, task, feature, is_legacy=is_legacy)
            msg = (
                f'{feature} is an A2A 1.1 feature. '
                'LegacyRequestHandler does not guarantee A2A 1.1 support; '
                'use DefaultRequestHandlerV2.'
            )
            assert logs == deps == ([msg] if is_legacy else [])
