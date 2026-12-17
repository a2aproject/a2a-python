import argparse  # noqa: I001
import asyncio
import base64
import contextlib
import dataclasses
import logging
import os
import signal
import uuid

import grpc
import httpx
import uvicorn

from fastapi import FastAPI
from starlette.middleware.base import (
    BaseHTTPMiddleware,
    RequestResponseEndpoint,
)
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp
from typing import Any

from pyproto import instruction_pb2

import acts_behaviors

from a2a.client import (
    A2ACardResolver,
    Client,
    ClientConfig,
    LiveSession,
    create_client,
)
from a2a.client.errors import A2AClientError
from a2a.compat.v0_3 import a2a_v0_3_pb2_grpc
from a2a.compat.v0_3.grpc_handler import CompatGrpcHandler
from a2a.compat.v0_3.types import Role as LegacyRole
from a2a.server.agent_execution import (
    AgentExecutor,
    RequestContext,
    SimpleRequestContextBuilder,
)
from a2a.server.context import ServerCallContext
from a2a.server.events import EventQueue
from a2a.server.routes import (
    create_agent_card_routes,
    create_jsonrpc_routes,
    create_rest_routes,
)
from a2a.server.events.in_memory_queue_manager import InMemoryQueueManager
from a2a.server.request_handlers import DefaultRequestHandler, GrpcHandler
from a2a.server.tasks import (
    TaskUpdater,
    BasePushNotificationSender,
    InMemoryPushNotificationConfigStore,
)
from a2a.server.tasks.inmemory_task_store import InMemoryTaskStore
from a2a.types import Role, a2a_pb2_grpc
from a2a.types.a2a_pb2 import (
    AgentCapabilities,
    AgentCard,
    AgentInterface,
    AgentSkill,
    Artifact,
    CancelTaskRequest,
    GetTaskRequest,
    HTTPAuthSecurityScheme,
    Message,
    Part,
    SecurityRequirement,
    SecurityScheme,
    SendMessageRequest,
    StreamResponse,
    StringList,
    SubscribeToTaskRequest,
    Task,
    TaskState,
    TaskStatus,
    TaskPushNotificationConfig,
)
from a2a.utils import TransportProtocol
from a2a.utils.constants import TERMINAL_TASK_STATES
from a2a.utils.errors import InvalidParamsError, TaskGenerationMismatchError
from a2a.utils.task import get_task_context_id
from a2a.utils.versions import major_minor

log_level_str = os.environ.get('ITK_LOG_LEVEL', 'INFO').upper()
log_level = getattr(logging, log_level_str, logging.INFO)
logging.basicConfig(level=log_level)
logger = logging.getLogger(__name__)

#: The last line of a reply whose task stays open, so that a caller reading
#: the task's events knows the reply is whole.
TASK_FINISHED = 'task-finished'

#: How long a long poll may keep asking before it gives up. The harness
#: bounds the whole traversal with `ITK_SCENARIO_TIMEOUT`, so this only stops
#: an agent that never finishes from holding a call open forever.
LONG_POLL_LIMIT_S = 120.0

#: How long a live exchange waits for the called agent's answers.
LIVE_EXCHANGE_LIMIT_S = 60.0


def extract_instruction(
    message: Message | None,
) -> instruction_pb2.Instruction | None:
    """Extracts an Instruction proto from an A2A Message."""
    if not message or not message.parts:
        return None

    for part in message.parts:
        # 1. Handle binary protobuf part (media_type or filename)
        if (
            part.media_type == 'application/x-protobuf'
            or part.filename == 'instruction.bin'
        ):
            try:
                inst = instruction_pb2.Instruction()
                if part.raw:
                    inst.ParseFromString(part.raw)
                elif part.text:
                    # Some clients might send it as base64 in text part
                    raw = base64.b64decode(part.text)
                    inst.ParseFromString(raw)
            except Exception:
                logger.debug(
                    'Failed to parse instruction from binary part',
                    exc_info=True,
                )
                continue
            else:
                return inst

        # 2. Handle base64 encoded instruction in any text part
        if part.text:
            try:
                raw = base64.b64decode(part.text)
                inst = instruction_pb2.Instruction()
                inst.ParseFromString(raw)
            except Exception:
                logger.debug(
                    'Failed to parse instruction from text part', exc_info=True
                )
                continue
            else:
                return inst

    return None


def _get_text_from_part(part: Any) -> str | None:
    """Safely extracts text string from a Part object supporting protobuf, pydantic, and raw dict."""
    if not part:
        return None
    if hasattr(part, 'HasField') and part.HasField('text'):
        return part.text
    root = getattr(part, 'root', part)
    if isinstance(root, dict):
        return root.get('text')
    return getattr(root, 'text', None)


def _extract_text_from_event(event: Any) -> list[str]:
    """Extracts text parts from an event's message."""
    if isinstance(event, tuple):
        results = []
        for item in event:
            results.extend(_extract_text_from_event(item))
        return results

    message = None
    if hasattr(event, 'HasField'):
        if event.HasField('message'):
            message = event.message
        elif event.HasField('task') and event.task.status.HasField('message'):
            message = event.task.status.message
        elif event.HasField(
            'status_update'
        ) and event.status_update.status.HasField('message'):
            message = event.status_update.status.message

    results = []
    if message:
        results.extend(part.text for part in message.parts if part.text)
    return results


def _generation(event: StreamResponse) -> int:
    """The generation an event carries, or 0 for one that carries none."""
    kind = event.WhichOneof('payload')
    if kind in ('task', 'status_update', 'artifact_update', 'message_update'):
        return getattr(event, kind).generation
    return 0


def _event_task_id(event: StreamResponse) -> str | None:
    """The id of the task an event is about, if it names one."""
    kind = event.WhichOneof('payload')
    if kind == 'task':
        return event.task.id
    if kind in ('status_update', 'artifact_update', 'message_update'):
        return getattr(event, kind).task_id
    return None


def _event_state(event: StreamResponse) -> 'TaskState.ValueType | None':
    """The task state an event reports, if it reports one."""
    kind = event.WhichOneof('payload')
    if kind == 'task':
        return event.task.status.state
    if kind == 'status_update':
        return event.status_update.status.state
    return None


def _without_task_finished(text: str) -> str:
    """``text`` without the line that says a held task's reply is whole."""
    return '\n'.join(line for line in text.split('\n') if line != TASK_FINISHED)


async def _handle_call_agent_with_resubscribe(  # noqa: PLR0912, PLR0915
    client: Client,
    request: SendMessageRequest,
    *,
    from_last_seen_generation: bool = False,
) -> list[str]:
    """Handles the send-disconnect-resubscribe flow.

    With ``from_last_seen_generation`` the second subscription names the
    last generation seen on the first stream, as A2A 1.1 allows. The called
    agent may continue from it or open with the task again; both are read
    the same way here.
    """
    results = []
    logger.info('Executing re-subscribe behavior')
    agen = client.send_message(request)
    task_id = None
    generation = 0

    async for event in agen:
        logger.info('Event before disconnect: %s', event)
        if event.HasField('task'):
            task_id = event.task.id
        elif event.HasField('status_update'):
            task_id = event.status_update.task_id
        generation = _generation(event)
        break

    await agen.aclose()
    logger.info('Disconnected from task %s. Now re-subscribing.', task_id)

    subscription = SubscribeToTaskRequest(id=task_id)
    if from_last_seen_generation and generation:
        subscription.last_seen_generation = generation
    resub_agen = client.subscribe(subscription)

    task_obj = None
    finished = False
    async for event in resub_agen:
        logger.info('Event after re-subscribe: %s', event)
        if isinstance(event, Task):
            task_obj = event
        elif hasattr(event, 'HasField') and event.HasField('task'):
            task_obj = event.task

        if task_obj and hasattr(task_obj, 'history'):
            for msg in task_obj.history:
                if msg.role in (
                    Role.ROLE_AGENT,
                    LegacyRole.agent,
                    'ROLE_AGENT',
                ):
                    for part in msg.parts:
                        text = _get_text_from_part(part)
                        if text and 'task-finished' in text:
                            logger.info(
                                'Found task-finished in history, breaking loop!'
                            )
                            results.append(text.replace('task-finished', ''))
                            finished = True
                            break
                if finished:
                    break
        if finished:
            break

        extracted_text = _extract_text_from_event(event)
        for text in extracted_text:
            processed_text = text.replace('task-finished', '')
            results.append(processed_text)
        if any('task-finished' in text for text in extracted_text):
            logger.info(
                'Received task-finished after re-subscribe, breaking loop.'
            )
            finished = True
            break

    if not results and task_obj and hasattr(task_obj, 'history'):
        logger.info('Results empty after loop, reading from history.')
        for msg in task_obj.history:
            # Check role using SDK schemas for v1.0 (protobuf enum Role.ROLE_AGENT)
            # and v0.3 (pydantic enum LegacyRole.agent), as well as string forms.
            if msg.role in (Role.ROLE_AGENT, LegacyRole.agent, 'ROLE_AGENT'):
                for part in msg.parts:
                    text = _get_text_from_part(part)
                    if text:
                        results.append(text.replace('task-finished', ''))

    if not finished:
        logger.info('Canceling task %s after retrieval.', task_id)
        try:
            await client.cancel_task(CancelTaskRequest(id=task_id))
            logger.info('Task cancelled successfully: %s', task_id)
        except A2AClientError:
            logger.exception('Failed to cancel task %s', task_id)
            raise

    return results


def wrap_instruction_to_request(inst: instruction_pb2.Instruction) -> Message:
    """Wraps an Instruction proto into an A2A Message."""
    inst_bytes = inst.SerializeToString()
    return Message(
        role='ROLE_USER',
        message_id=str(uuid.uuid4()),
        parts=[
            Part(
                raw=inst_bytes,
                media_type='application/x-protobuf',
                filename='instruction.bin',
            )
        ],
    )


def _keep_version(card: AgentCard, binding: str, version: str) -> AgentCard:
    """``card`` with only the interfaces for ``binding`` at ``version``.

    `ClientFactory` picks the newest version a card offers. A call that the
    instruction pins to one version is made through the interface that
    names it, so the card is cut down to those before the client is built.
    A call the card cannot make at that version fails here, as it should.
    """
    kept = [
        interface
        for interface in card.supported_interfaces
        if interface.protocol_binding == binding
        and major_minor(interface.protocol_version or '0.0')
        == major_minor(version)
    ]
    if not kept:
        raise ValueError(
            f'{card.name} lists no {binding} interface for A2A {version}'
        )
    pinned = AgentCard()
    pinned.CopyFrom(card)
    del pinned.supported_interfaces[:]
    pinned.supported_interfaces.extend(kept)
    return pinned


async def _create_client(
    call: instruction_pb2.CallAgent,
    config: ClientConfig,
    binding: str,
) -> Client:
    """A client for the called agent, at ``call.protocol_version`` if set."""
    if not call.protocol_version:
        return await create_client(call.agent_card_uri, client_config=config)
    httpx_client = config.httpx_client
    assert httpx_client is not None  # noqa: S101
    card = await A2ACardResolver(
        httpx_client, call.agent_card_uri
    ).get_agent_card()
    return await create_client(
        _keep_version(card, binding, call.protocol_version),
        client_config=config,
    )


async def _call_user_artifacts(
    client: Client, request: SendMessageRequest, text: str
) -> list[str]:
    """Send the instruction with one client-written artifact; return the reply.

    The artifact names no task, context or generation: the server assigns
    them to the task this request creates.
    """
    request.artifact_updates.add(
        artifact=Artifact(
            artifact_id=str(uuid.uuid4()),
            parts=[Part(text=text)],
        )
    )
    results = []
    async for event in client.send_message(request):
        logger.info('Event: %s', event)
        results.extend(_extract_text_from_event(event))
    return results


def _final_text(task: Task) -> list[str]:
    """The reply a finished task holds: the text of its status message."""
    return [part.text for part in task.status.message.parts if part.text]


async def _call_long_poll(
    client: Client, request: SendMessageRequest
) -> list[str]:
    """Send without waiting, then long-poll the task until it has finished.

    Each `GetTask` names the last generation seen, so the called agent
    answers when the task moves past it. The reply is the finished task's
    text and `long-poll:<generation>`, with the generation it ended at.
    """
    request.configuration.return_immediately = True
    task = None
    async for event in client.send_message(request):
        logger.info('Event: %s', event)
        if event.HasField('task'):
            task = event.task
    if task is None:
        raise RuntimeError('long_poll: the send returned no task')

    async def poll(task: Task) -> Task:
        while task.status.state not in TERMINAL_TASK_STATES:
            task = await client.get_task(
                GetTaskRequest(id=task.id, current_generation=task.generation)
            )
            logger.info(
                'long_poll: task %s is %s at generation %s',
                task.id,
                TaskState.Name(task.status.state),
                task.generation,
            )
        return task

    task = await asyncio.wait_for(poll(task), LONG_POLL_LIMIT_S)
    return [*_final_text(task), f'long-poll:{task.generation}']


async def _call_multi_turn(
    client: Client,
    answering: Client,
    request: SendMessageRequest,
    *,
    stale_attempt: bool,
) -> list[str]:
    """Stream until the task asks for input, then answer it at its generation.

    The answer is a blocking `SendMessage`, made with ``answering``, a client
    that does not stream, whose `ifGenerationMatch` is the generation of the
    event that reported `INPUT_REQUIRED`. With ``stale_attempt`` one answer
    at the generation before that goes first, and has to be refused with a
    generation mismatch.
    """
    task_id = context_id = None
    asked_at = None
    stream = client.send_message(request)
    try:
        async for event in stream:
            logger.info('Event: %s', event)
            if event.HasField('task'):
                task_id = event.task.id
                context_id = event.task.context_id
            if _event_state(event) == TaskState.TASK_STATE_INPUT_REQUIRED:
                asked_at = _generation(event)
                task_id = task_id or _event_task_id(event)
                break
    finally:
        await stream.aclose()
    if task_id is None or asked_at is None:
        raise RuntimeError('multi_turn: the task never asked for input')

    def answer(generation: int) -> SendMessageRequest:
        reply = SendMessageRequest(
            message=Message(
                role=Role.ROLE_USER,
                message_id=str(uuid.uuid4()),
                task_id=task_id,
                context_id=context_id or '',
                parts=[Part(text='here is the input')],
            )
        )
        reply.configuration.if_generation_match = generation
        return reply

    results = []
    if stale_attempt:
        try:
            async for event in answering.send_message(answer(asked_at - 1)):
                logger.info('Stale answer accepted: %s', event)
        except TaskGenerationMismatchError:
            results.append('generation-mismatch:ok')
        else:
            raise RuntimeError(
                'multi_turn: an answer at an outdated generation was accepted'
            )

    finished = None
    async for event in answering.send_message(answer(asked_at)):
        logger.info('Event: %s', event)
        if event.HasField('task'):
            finished = event.task
    if finished is None:
        raise RuntimeError('multi_turn: the answer returned no task')
    return [*_final_text(finished), *results]


async def _call_live_message(
    client: Client,
    request: SendMessageRequest,
    behavior: instruction_pb2.LiveMessageBehavior,
) -> list[str]:
    """Open a live exchange, send more messages on it, and read the answers.

    The called agent holds its task, so the exchange stays open until the
    reply (ending in `task-finished`) and an answer to every later request
    have arrived; then the task is canceled. A request the agent refuses is
    reported as `stream-error:<code>`.
    """
    expected = behavior.follow_ups + (1 if behavior.foreign_task_request else 0)
    reply: list[str] = []
    answers: list[str] = []
    task_id = None

    def message(text: str, task: str) -> SendMessageRequest:
        return SendMessageRequest(
            message=Message(
                role=Role.ROLE_USER,
                message_id=str(uuid.uuid4()),
                task_id=task,
                parts=[Part(text=text)],
            )
        )

    async def exchange(session: LiveSession) -> None:
        nonlocal task_id
        responses = aiter(session)
        # The reply comes first: it ends what the instruction asked for.
        while not reply:
            event = await anext(responses)
            logger.info('Live event: %s', event)
            task_id = task_id or _event_task_id(event)
            texts = _extract_text_from_event(event)
            if any(TASK_FINISHED in text for text in texts):
                reply.extend(_without_task_finished(text) for text in texts)
        for n in range(1, behavior.follow_ups + 1):
            await session.send(message(f'follow-up {n}', task_id or ''))
        if behavior.foreign_task_request:
            await session.send(
                message('a request for another task', str(uuid.uuid4()))
            )
        while len(answers) < expected:
            event = await anext(responses)
            logger.info('Live event: %s', event)
            if event.HasField('error'):
                answers.append(f'stream-error:{event.error.code}')
                continue
            answers.extend(
                text
                for text in _extract_text_from_event(event)
                if text.startswith('live-echo:')
            )

    try:
        async with await client.send_live_message(request) as session:
            await asyncio.wait_for(exchange(session), LIVE_EXCHANGE_LIMIT_S)
    finally:
        # The called agent holds the task until it is canceled, so cancel
        # it whether or not the exchange went as expected.
        if task_id:
            await client.cancel_task(CancelTaskRequest(id=task_id))
    return [*reply, *answers]


async def handle_call_agent(  # noqa: PLR0912
    call: instruction_pb2.CallAgent,
) -> list[str]:
    """Handles the CallAgent instruction by invoking another agent."""
    logger.info('Calling agent %s via %s', call.agent_card_uri, call.transport)

    # Mapping transport string to TransportProtocol enum
    transport_map = {
        'JSONRPC': TransportProtocol.JSONRPC,
        'HTTP+JSON': TransportProtocol.HTTP_JSON,
        'HTTP_JSON': TransportProtocol.HTTP_JSON,
        'REST': TransportProtocol.HTTP_JSON,
        'GRPC': TransportProtocol.GRPC,
    }

    selected_transport = transport_map.get(
        call.transport.upper(), TransportProtocol.JSONRPC
    )
    if selected_transport is None:
        raise ValueError(f'Unsupported transport: {call.transport}')

    behavior = call.WhichOneof('behavior')
    config = ClientConfig()
    config.grpc_channel_factory = grpc.aio.insecure_channel
    config.supported_protocol_bindings = [selected_transport]
    # A live exchange and a multi-turn call are streams of their own, and a
    # long poll is unary, whatever the instruction says about streaming.
    config.streaming = behavior in ('live_message', 'multi_turn') or (
        behavior != 'long_poll'
        and (call.streaming or selected_transport == TransportProtocol.GRPC)
    )

    if call.HasField('resubscribe') and not config.streaming:
        raise ValueError('Re-subscription requires streaming to be enabled')

    if call.HasField('push_notification'):
        url = call.push_notification.url
        if not url:
            raise ValueError('URL not specified in push_notification behavior')
        if not url.startswith(('http://', 'https://')):
            url = f'http://{url}'
        config.push_notification_config = TaskPushNotificationConfig(
            url=f'{url}/notifications',
            token='itk-token',  # noqa: S106
            protocol_version=call.push_notification.protocol_version,
        )

    async with (
        httpx.AsyncClient(timeout=30.0) as httpx_client,
        contextlib.AsyncExitStack() as clients,
    ):
        config.httpx_client = httpx_client
        try:
            client = await _create_client(call, config, selected_transport)
            clients.push_async_callback(client.close)

            # Wrap nested instruction
            nested_msg = wrap_instruction_to_request(call.instruction)
            request = SendMessageRequest(message=nested_msg)

            results = []

            if behavior == 'resubscribe':
                results.extend(
                    await _handle_call_agent_with_resubscribe(
                        client,
                        request,
                        from_last_seen_generation=(
                            call.resubscribe.from_last_seen_generation
                        ),
                    )
                )
            elif behavior == 'user_artifacts':
                results.extend(
                    await _call_user_artifacts(
                        client, request, call.user_artifacts.text
                    )
                )
            elif behavior == 'long_poll':
                results.extend(await _call_long_poll(client, request))
            elif behavior == 'multi_turn':
                answering = await _create_client(
                    call,
                    dataclasses.replace(config, streaming=False),
                    selected_transport,
                )
                clients.push_async_callback(answering.close)
                results.extend(
                    await _call_multi_turn(
                        client,
                        answering,
                        request,
                        stale_attempt=call.multi_turn.stale_attempt,
                    )
                )
            elif behavior == 'live_message':
                results.extend(
                    await _call_live_message(client, request, call.live_message)
                )
            else:
                async for event in client.send_message(request):
                    logger.info('Event: %s', event)
                    results.extend(_extract_text_from_event(event))

        except Exception as e:
            logger.exception('Failed to call outbound agent')
            raise RuntimeError(
                f'Outbound call to {call.agent_card_uri} failed: {e!s}'
            ) from e
        else:
            return results


def _own_responses(
    inst: instruction_pb2.Instruction,
) -> list[instruction_pb2.ReturnResponse]:
    """The replies the agent gives itself in ``inst``.

    Those are what `hold_task`, `hold_ms` and `await_input` are read from. A
    reply inside an instruction the agent passes on to another agent is that
    agent's, so it does not count.
    """
    if inst.HasField('return_response'):
        return [inst.return_response]
    if inst.HasField('steps'):
        return [
            response
            for step in inst.steps.instructions
            for response in _own_responses(step)
        ]
    return []


def _should_hold(inst: instruction_pb2.Instruction) -> bool:
    """Recursively checks if any part of the instruction requests holding the task."""
    return any(response.hold_task for response in _own_responses(inst))


def _hold_ms(inst: instruction_pb2.Instruction) -> int:
    """How long to keep the task in WORKING after carrying ``inst`` out."""
    return max((r.hold_ms for r in _own_responses(inst)), default=0)


def _awaits_input(inst: instruction_pb2.Instruction) -> bool:
    """Whether to ask for input before carrying ``inst`` out."""
    return any(response.await_input for response in _own_responses(inst))


def _instruction_in_task(
    task: Task | None,
) -> instruction_pb2.Instruction | None:
    """The instruction a task was started with, if its history holds one.

    A task that asked for input continues with a message that carries no
    instruction; the instruction to carry out is the one that opened it.
    """
    if task is None:
        return None
    for message in task.history:
        if message.role == Role.ROLE_USER:
            instruction = extract_instruction(message)
            if instruction is not None:
                return instruction
    return None


async def handle_instruction(
    inst: instruction_pb2.Instruction,
    served: str | None = None,
) -> list[str]:
    """Recursively handles instructions.

    ``served`` is the A2A version of the request the agent is answering,
    which a reply that asks for it reports as `served:<version>`.
    """
    if inst.HasField('call_agent'):
        return await handle_call_agent(inst.call_agent)
    if inst.HasField('return_response'):
        response = inst.return_response
        if response.report_protocol_version:
            return [f'{response.response} served:{served}']
        return [response.response]
    if inst.HasField('steps'):
        all_results = []
        for step in inst.steps.instructions:
            results = await handle_instruction(step, served)
            all_results.extend(results)
        return all_results
    raise ValueError('Unknown instruction type')


def _received_artifacts(context: RequestContext) -> list[str]:
    """`artifact-received:<text>` for each client-written artifact sent."""
    return [
        f'artifact-received:{update.artifact.parts[0].text}'
        for update in context.artifact_updates
        if update.artifact.parts and update.artifact.parts[0].text
    ]


async def _hold(context: RequestContext, task_updater: TaskUpdater) -> None:
    """Keep a held task in WORKING until it is canceled.

    Every client message that reaches the task on a live exchange meanwhile
    is answered with `live-echo:<n>`, counting from 1. Without one for two
    seconds the task reports that it is still working.
    """
    answered = 0
    while True:
        async with context.inputs.interrupt_on_input() as interrupt:
            await asyncio.sleep(2)
        if not interrupt.interrupted:
            logger.info(
                'Emitting periodic status update for held task %s',
                context.task_id,
            )
            await task_updater.update_status(
                TaskState.TASK_STATE_WORKING, message=None
            )
            continue
        for item in context.inputs.pending():
            if item.message is None:
                continue
            answered += 1
            await task_updater.update_status(
                TaskState.TASK_STATE_WORKING,
                message=task_updater.new_agent_message(
                    [Part(text=f'live-echo:{answered}')]
                ),
            )


class V10AgentExecutor(AgentExecutor):
    """Executor for ITK v10 agent tasks."""

    async def execute(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        """Executes a task instruction."""
        logger.info('Executing task %s', context.task_id)

        # Dual mode. An ACTS conformance test names a `tck-*` behaviour in its
        # first user message (ACTS §11); anything else is an ITK traversal
        # carrying a protobuf Instruction. The branch is taken before any task
        # is created, because one ACTS behaviour must answer with a bare
        # Message and so must not open a task at all.
        behavior = acts_behaviors.behavior_for(context)
        if behavior is not None:
            await acts_behaviors.run(behavior, context, event_queue)
            return

        task_updater = TaskUpdater(
            event_queue,
            context.task_id,
            context.context_id,
        )

        # A task that asked for input continues with a message that carries
        # no instruction, and already exists.
        instruction = extract_instruction(context.message)
        continuing = (
            instruction is None
            and (instruction := _instruction_in_task(context.current_task))
            is not None
        )

        if not continuing:
            # Explicitly create the task by sending it to the queue
            task = Task(
                id=context.task_id,
                context_id=context.context_id,
                status=TaskStatus(state=TaskState.TASK_STATE_SUBMITTED),
                history=[context.message] if context.message else [],
            )
            async with task_updater._lock:  # noqa: SLF001
                await event_queue.enqueue_event(task)

        await task_updater.update_status(TaskState.TASK_STATE_WORKING)

        if not instruction:
            error_msg = 'No valid instruction found in request'
            logger.error(error_msg)
            await task_updater.update_status(
                TaskState.TASK_STATE_FAILED,
                message=task_updater.new_agent_message([Part(text=error_msg)]),
            )
            return

        if not continuing and _awaits_input(instruction):
            logger.info('Asking for input on task %s', context.task_id)
            await task_updater.requires_input(
                task_updater.new_agent_message([Part(text='input required')])
            )
            return

        should_hold_task = _should_hold(instruction)
        # The version the request was made at. The SDK takes a request that
        # names none for 0.3, as A2A does.
        served = context.call_context.protocol_version

        try:
            logger.info('Instruction: %s', instruction)
            results = await handle_instruction(instruction, served)
            results.extend(_received_artifacts(context))

            response_text = '\n'.join(results)
            logger.info('Response: %s', response_text)

            if should_hold_task:
                logger.info('Holding task %s as requested', context.task_id)
                # Emitted event: response + task-finished
                logger.info(
                    'Emitting response and task-finished for held task %s',
                    context.task_id,
                )
                await task_updater.update_status(
                    TaskState.TASK_STATE_WORKING,
                    message=task_updater.new_agent_message(
                        [Part(text=response_text + '\n' + TASK_FINISHED)]
                    ),
                )
                try:
                    await _hold(context, task_updater)
                except asyncio.CancelledError:
                    logger.info('Task %s cancelled', context.task_id)
                    return
            else:
                hold_ms = _hold_ms(instruction)
                if hold_ms:
                    logger.info(
                        'Keeping task %s in WORKING for %s ms',
                        context.task_id,
                        hold_ms,
                    )
                    await asyncio.sleep(hold_ms / 1000)
                await task_updater.update_status(
                    TaskState.TASK_STATE_COMPLETED,
                    message=task_updater.new_agent_message(
                        [Part(text=response_text)]
                    ),
                )
                logger.info('Task %s completed', context.task_id)
        except Exception:
            logger.exception('Error during instruction handling')
            await task_updater.update_status(
                TaskState.TASK_STATE_FAILED,
                message=None,
            )

    async def cancel(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        """Cancels a task."""
        logger.info('Cancel requested for task %s', context.task_id)
        task_updater = TaskUpdater(
            event_queue,
            context.task_id,
            context.context_id,
        )
        await task_updater.update_status(TaskState.TASK_STATE_CANCELED)


class ActsRequestContextBuilder(SimpleRequestContextBuilder):
    """Declines requests a task's ACTS behaviour does not take.

    A2A 1.1 §3.1.12 lets an agent decline one request of a live exchange. The
    SDK builds a request's context before it saves the request, and an error
    raised here refuses it; on a live stream the SDK reports it as a
    `StreamError` that names the message, or for a request without one its
    first artifact, and keeps the stream open.
    """

    def __init__(self, task_store: InMemoryTaskStore) -> None:
        super().__init__()
        self._task_store = task_store

    async def build(
        self,
        context: ServerCallContext,
        params: SendMessageRequest | None = None,
        task_id: str | None = None,
        context_id: str | None = None,
        task: Task | None = None,
    ) -> RequestContext:
        """Refuses a declined request, else builds the context as usual."""
        named_task = get_task_context_id(params)[0] if params else ''
        if params is not None and named_task:
            stored = await self._task_store.get(named_task, context)
            if stored is not None and acts_behaviors.declines(stored, params):
                raise InvalidParamsError(
                    message='the agent declined this request, as asked'
                )
        return await super().build(
            context=context,
            params=params,
            task_id=task_id,
            context_id=context_id,
            task=task,
        )


#: Credentials the ACTS runner presents. Not secrets: the runner attaches the
#: valid one to every abstract operation and offers the insufficient one from
#: `SEC-AUTH-002` and `SEC-EXTCARD-002`, so a fixture has to recognise both to
#: answer 200 / 403 / 401 as those tests require.
ACTS_VALID_TOKEN = 'itk-valid-token'  # noqa: S105
ACTS_INSUFFICIENT_TOKEN = 'itk-insufficient-token'  # noqa: S105
ACTS_SECURITY_SCHEME = 'bearerAuth'

#: Where the REST binding serves the extended card, relative to its mount.
#: Matched as a suffix because `create_rest_routes` also mounts every route
#: under `/{tenant}`, so the same operation answers on two paths.
EXTENDED_CARD_PATH = '/extendedAgentCard'


def _auth_enforced() -> bool:
    """Whether to require a credential on the ordinary operation endpoints.

    Off unless `ITK_ACTS_AUTH` is set. Two reasons, and the second decides it:

    - ITK traversal peers dial this agent with no credential at all, so
      enforcing during a traversal run would fail every scenario that calls
      us. An environment switch alone would handle that, since the two suites
      run as separate processes.
    - The ACTS runner attaches its credential to *abstract operations only*;
      raw steps are sent exactly as written (ACTS §4.4), which is what keeps
      the unauthenticated `SEC-AUTH-001` probe meaningful. But then every
      other raw step is unauthenticated too, and fifteen of them expect to
      succeed. An absent `Authorization` header means "reject me" in
      `SEC-AUTH-001` and "serve me" in `JSONRPC-ENV-001`, and no server can
      tell those two requests apart.

    So the ACTS runner sets this for a *separate* pass over just the
    `SEC-AUTH-*` tests, the same way `ITK_ACTS_REDUCED_CAPABILITIES` gets its
    own pass, and leaves the main pass unauthenticated. With the switch off
    the card declares no schemes — which is honest, and makes those tests skip
    on their `authentication` precondition rather than fail.

    The extended-card endpoint is *not* covered by this switch; see
    `_ActsCredentialMiddleware`.
    """
    return bool(os.environ.get('ITK_ACTS_AUTH'))


def _security_schemes() -> dict[str, SecurityScheme]:
    """The schemes the card advertises.

    Declared only when the agent actually enforces them: a card claiming a
    scheme it does not check would be a lie, and this is what the ACTS
    `authentication` precondition reads to decide whether the `SEC-AUTH-*`
    tests are applicable at all.
    """
    if not _auth_enforced():
        return {}
    return {
        ACTS_SECURITY_SCHEME: SecurityScheme(
            http_auth_security_scheme=HTTPAuthSecurityScheme(
                description='Bearer token presented by the ACTS runner.',
                scheme='Bearer',
                bearer_format='opaque',
            )
        )
    }


def _security_requirements() -> list[SecurityRequirement]:
    """What the card says a client must satisfy.

    Separate from the schemes because they mean different things: schemes are
    what a client *may* use, requirements are what it *must*. An agent
    publishing the first and not the second requires nothing.
    """
    if not _auth_enforced():
        return []
    return [SecurityRequirement(schemes={ACTS_SECURITY_SCHEME: StringList()})]


def _status_body(code: int, status: str, message: str) -> dict[str, Any]:
    """A `google.rpc.Status` body, the shape A2A §11.6 requires of an error."""
    return {
        'error': {
            'code': code,
            'status': status,
            'message': message,
            'details': [
                {
                    '@type': 'type.googleapis.com/google.rpc.ErrorInfo',
                    'reason': status,
                    'domain': 'a2a-protocol.org',
                }
            ],
        }
    }


def _credential_rejection(request: Request) -> JSONResponse | None:
    """The response refusing this request, or None to let it through.

    Three outcomes, because the tests distinguish them: the valid token
    passes, the insufficient one authenticates but does not authorize (403),
    and anything else — including nothing at all — fails authentication (401).
    The `WWW-Authenticate` challenge is what A2A §3.3.2 asks for on the 401.
    """
    header = request.headers.get('authorization', '')
    presented = ''
    scheme, _, value = header.partition(' ')
    if scheme.lower() == 'bearer':
        presented = value.strip()

    if presented == ACTS_VALID_TOKEN:
        return None
    if presented == ACTS_INSUFFICIENT_TOKEN:
        return JSONResponse(
            _status_body(
                403, 'PERMISSION_DENIED', 'Token lacks the required scope.'
            ),
            status_code=403,
        )
    return JSONResponse(
        _status_body(401, 'UNAUTHENTICATED', 'A bearer token is required.'),
        status_code=401,
        headers={
            'WWW-Authenticate': (
                f'Bearer realm="a2a", scheme="{ACTS_SECURITY_SCHEME}"'
            )
        },
    )


class _ActsCredentialMiddleware(BaseHTTPMiddleware):
    """Guards a binding's operations, and always guards the extended card.

    The extended card is guarded whatever `ITK_ACTS_AUTH` says, for two
    reasons. It costs traversal nothing — no traversal scenario fetches one —
    and A2A §13.3 makes it unconditional: the operation MUST require
    authentication, whether or not the agent requires it anywhere else. That
    is why `SEC-EXTCARD-001/002/004` are the only auth tests that can produce
    a verdict against a default SUT.

    The public agent card is not reachable through this middleware: it is
    served from the parent app, not from either binding's mount. It has to
    stay open — A2A §8.2 makes the well-known URL the discovery mechanism and
    §7.3 has the client learn which schemes it needs *from that card*, so
    requiring one to read it would be circular, and the ITK readiness probe
    fetches it unauthenticated.
    """

    def __init__(self, app: ASGIApp, *, guard_all: bool) -> None:
        super().__init__(app)
        self._guard_all = guard_all

    async def dispatch(
        self, request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        guarded = self._guard_all or request.url.path.endswith(
            EXTENDED_CARD_PATH
        )
        if not guarded:
            return await call_next(request)
        rejection = _credential_rejection(request)
        if rejection is not None:
            return rejection
        return await call_next(request)


def _capabilities() -> AgentCapabilities:
    """What this agent advertises — everything, unless asked for less.

    Four ACTS tests assert that an agent *without* a capability answers
    `UnsupportedOperationError`, so their preconditions require the card not
    to advertise it and they can never run against a fully capable agent. The
    ACTS runner starts a second SUT with `ITK_ACTS_REDUCED_CAPABILITIES` set
    to reach them, and the SDK already gates those operations on this card, so
    publishing less is all it takes to refuse them.
    """
    if os.environ.get('ITK_ACTS_REDUCED_CAPABILITIES'):
        logger.info('Advertising no optional capabilities (ACTS reduced pass)')
        return AgentCapabilities(
            streaming=False,
            push_notifications=False,
            extended_agent_card=False,
            user_artifacts=False,
        )
    return AgentCapabilities(
        streaming=True,
        push_notifications=True,
        extended_agent_card=True,
        # A2A 1.1: the agent takes client-written artifacts (`artifactUpdates`),
        # which the `user_artifacts` traversal behavior and ACTS send.
        user_artifacts=True,
    )


async def main_async(http_port: int, grpc_port: int) -> None:
    """Starts the Agent with HTTP and gRPC interfaces."""
    interfaces = [
        AgentInterface(
            protocol_binding=TransportProtocol.GRPC,
            url=f'127.0.0.1:{grpc_port}',
            protocol_version='1.0',
        ),
        AgentInterface(
            protocol_binding=TransportProtocol.GRPC,
            url=f'127.0.0.1:{grpc_port}',
            protocol_version='0.3',
        ),
    ]

    interfaces.append(
        AgentInterface(
            protocol_binding=TransportProtocol.JSONRPC,
            url=f'http://127.0.0.1:{http_port}/jsonrpc/',
            protocol_version='1.0',
        )
    )
    interfaces.append(
        AgentInterface(
            protocol_binding=TransportProtocol.JSONRPC,
            url=f'http://127.0.0.1:{http_port}/jsonrpc/',
            protocol_version='0.3',
        )
    )
    interfaces.append(
        AgentInterface(
            protocol_binding=TransportProtocol.HTTP_JSON,
            url=f'http://127.0.0.1:{http_port}/rest/',
            protocol_version='1.0',
        )
    )
    interfaces.append(
        AgentInterface(
            protocol_binding=TransportProtocol.HTTP_JSON,
            url=f'http://127.0.0.1:{http_port}/rest/',
            protocol_version='0.3',
        )
    )
    # A2A 1.1 on the same endpoints: the SDK serves every minor version up to
    # its own on one URL. An entry serves only the version it names, so a
    # client (and the ACTS runner) dialing 1.1 needs its own entry per binding.
    # Appended after the existing entries so a client that takes the first
    # match for a binding keeps getting the one it got before.
    interfaces.extend(
        AgentInterface(
            protocol_binding=interface.protocol_binding,
            url=interface.url,
            protocol_version='1.1',
        )
        for interface in list(interfaces)
        if interface.protocol_version == '1.0'
    )

    agent_card = AgentCard(
        name='ITK v10 Agent',
        description='Python agent using SDK 1.0.',
        version='1.0.0',
        # ACTS evaluates a test's `preconditions` against this card and skips
        # when they are unmet (ACTS §12.5), so anything the agent really does
        # has to be advertised or the matching tests silently never run.
        capabilities=_capabilities(),
        # Authentication is *not* a capability — `AgentCapabilities` has no
        # member for it — so it is declared here, at the top level, and the
        # ACTS `authentication` precondition reads both of these.
        security_schemes=_security_schemes(),
        security_requirements=_security_requirements(),
        # application/x-protobuf because the ITK instruction envelope is a
        # binary Part: wrap_instruction_to_request() builds one and
        # extract_instruction() reads it. The agent has always accepted
        # those; declaring text/plain alone was a card that understated
        # what it takes, which went unnoticed until validate_input_modes
        # below started holding the agent to it.
        default_input_modes=['text/plain', 'application/x-protobuf'],
        default_output_modes=['text/plain'],
        supported_interfaces=interfaces,
        skills=[
            AgentSkill(
                id='acts-behaviors',
                name='ACTS behaviours',
                description='Implements the ACTS §11 tck-* behaviour contract.',
                tags=['acts', 'conformance'],
            )
        ],
    )

    task_store = InMemoryTaskStore()
    push_config_store = InMemoryPushNotificationConfigStore()
    httpx_client = httpx.AsyncClient()
    push_sender = BasePushNotificationSender(
        httpx_client=httpx_client,
        config_store=push_config_store,
    )

    # One handler for every binding. It carries `extended_agent_card` because
    # the card advertises `extendedAgentCard: true`, and a capability is
    # advertised per agent, not per binding — configuring it on JSON-RPC alone
    # made `Get Extended Agent Card` answer with the card over JSON-RPC and
    # `ExtendedAgentCardNotConfiguredError` over gRPC and REST, from an agent
    # claiming the capability once for all three.
    handler = DefaultRequestHandler(
        agent_executor=V10AgentExecutor(),
        agent_card=agent_card,
        task_store=task_store,
        queue_manager=InMemoryQueueManager(),
        push_config_store=push_config_store,
        push_sender=push_sender,
        request_context_builder=ActsRequestContextBuilder(task_store),
        extended_agent_card=agent_card,
        # A2A 1.1 SendLiveMessage: client messages sent while a turn runs
        # reach the agent through `context.inputs`, which `tck-live-echo`,
        # `tck-live-reject` and the ITK `live_message` behavior read. Without
        # it the SDK declines a message that arrives during a turn.
        live_input=True,
        # CORE-SEND-004 sends a part whose mediaType the card does not
        # declare and expects ContentTypeNotSupportedError. Off by default in
        # the SDK; this card states its input modes accurately, so the
        # fixture can hold the SDK to them.
        validate_input_modes=True,
    )

    agent_card_routes = create_agent_card_routes(
        agent_card=agent_card,
        card_url='/.well-known/agent-card.json',
        cache_control='public, max-age=3600',
    )
    jsonrpc_routes = create_jsonrpc_routes(
        request_handler=handler,
        rpc_url='/',
        enable_v0_3_compat=True,
    )
    rest_routes = create_rest_routes(
        request_handler=handler,
        enable_v0_3_compat=True,
    )

    # Each binding is its own sub-app, so the credential guard goes on the
    # sub-app rather than on a path prefix of the parent: the public card is
    # served from the parent alone and must stay reachable without one.
    # A2A 1.1 §8.1 recommends answering a GET on each interface URL with the
    # public card, so a client that knows only that URL needs no well-known
    # path. Served by the SDK's own card route, after the binding's routes.
    def interface_card_routes() -> list[Any]:
        return create_agent_card_routes(agent_card=agent_card, card_url='/')

    jsonrpc_app = FastAPI(routes=jsonrpc_routes + interface_card_routes())
    rest_app = FastAPI(routes=rest_routes + interface_card_routes())
    if _auth_enforced():
        logger.info('Requiring a bearer credential on /jsonrpc and /rest')
        jsonrpc_app.add_middleware(_ActsCredentialMiddleware, guard_all=True)
    # Always on for REST, whatever the mode: `/extendedAgentCard` lives here
    # and A2A §13.3 makes its authentication unconditional.
    rest_app.add_middleware(
        _ActsCredentialMiddleware, guard_all=_auth_enforced()
    )

    app = FastAPI()
    app.mount('/jsonrpc', jsonrpc_app)
    app.mount('/rest', rest_app)
    app.routes.extend(agent_card_routes)

    server = grpc.aio.server()

    compat_servicer = CompatGrpcHandler(handler)
    a2a_v0_3_pb2_grpc.add_A2AServiceServicer_to_server(compat_servicer, server)
    servicer = GrpcHandler(handler)
    a2a_pb2_grpc.add_A2AServiceServicer_to_server(servicer, server)

    server.add_insecure_port(f'127.0.0.1:{grpc_port}')
    await server.start()

    logger.info(
        'Starting ITK v10 Agent on HTTP port %s and gRPC port %s',
        http_port,
        grpc_port,
    )

    config = uvicorn.Config(
        app, host='127.0.0.1', port=http_port, log_level=log_level_str.lower()
    )
    uvicorn_server = uvicorn.Server(config)

    # Signal handling
    loop = asyncio.get_running_loop()

    async def shutdown() -> None:
        logger.info('Shutting down...')
        uvicorn_server.should_exit = True
        await server.stop(5)
        await httpx_client.aclose()

    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, lambda: asyncio.create_task(shutdown()))

    await uvicorn_server.serve()


def main() -> None:
    """Main entry point for the agent."""
    parser = argparse.ArgumentParser()
    parser.add_argument('--httpPort', type=int, default=10102)
    parser.add_argument('--grpcPort', type=int, default=11002)
    args = parser.parse_args()

    asyncio.run(main_async(args.httpPort, args.grpcPort))


if __name__ == '__main__':
    main()
