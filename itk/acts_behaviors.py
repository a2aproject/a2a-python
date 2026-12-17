"""The ACTS SUT behaviour contract (ACTS spec §11) for the ITK agent.

ACTS tests are declarative — they say what to send and what to expect — so the
agent under test has to produce a *deterministic* reply for each case. §11
does that with a message-prefix convention rather than a side-channel API: the
text of the first user message part names the behaviour, and the agent obeys.

This module owns that mapping. `itk/main.py` routes to it when the first user
message starts with ``tck-``, and otherwise falls through to the existing ITK
instruction path, so one agent binary serves both suites.

**The behaviour is a property of the task, not of the message.** A multi-turn
test opens with ``tck-multi-turn start`` and then sends plain ``here is more
input`` and ``done``; only the first message names the contract, so a
continuation has to recover it from the task's history. :func:`behavior_for`
handles both.

**`acts/sut-behaviors.yaml` is the list; this module is the implementation.**
They are separate on purpose — the YAML is what the SDK *claims*, the code is
what it *does*, and the runner checks one against the other by running tests.
So nothing here re-states the list: the name is read straight out of the
message with a regex, and a prefix that reaches :func:`_dispatch` without a
branch fails the task loudly. Keeping a second copy of the names here would
add a way for the claim and the behaviour to drift silently, which is the one
thing the split exists to prevent.

That regex is greedy to the word boundary, which gives longest-match for
free: `tck-artifact-file-url` beats `tck-artifact-file` without an ordered
table, and a misspelled prefix is reported as an unimplemented behaviour
instead of falling through to the ITK path and failing there with "no valid
instruction".
"""

from __future__ import annotations

import asyncio
import logging
import re
import uuid

from typing import TYPE_CHECKING, Any

import acts_client_parse

from google.protobuf import json_format
from google.protobuf.struct_pb2 import Struct, Value

from a2a.server.tasks import TaskUpdater
from a2a.types.a2a_pb2 import (
    Message,
    Part,
    Role,
    SendMessageRequest,
    Task,
    TaskState,
    TaskStatus,
)


if TYPE_CHECKING:
    from a2a.server.agent_execution import RequestContext
    from a2a.server.events import EventQueue


logger = logging.getLogger(__name__)

#: Every behaviour name starts with this, and it is what tells the agent an
#: incoming message belongs to ACTS rather than to an ITK traversal.
PREFIX = 'tck-'

#: The word a multi-turn conversation ends on. Fixed by the corpus, which
#: sends exactly this to close `CORE-MULTI-001`, `CORE-MULTI-005` and
#: `CORE-HIST-002`.
MULTI_TURN_DONE = 'done'

#: How long `tck-long-running` stays in WORKING before completing. Short
#: enough not to dominate a run, long enough that a test polling for a
#: non-terminal state sees one: the corpus polls with `delay_ms: 2000` and
#: `max_attempts: 15`.
LONG_RUNNING_DELAY_S = 1.0

#: A behaviour name: `tck-` and one or more hyphen-joined lowercase words.
#: Greedy, so it stops at the first character that cannot be part of a name —
#: which is what makes `tck-artifact-file-url document` yield the full name
#: rather than `tck-artifact-file`.
_NAME = re.compile(r'^(tck-[a-z0-9]+(?:-[a-z0-9]+)*)')


def _first_text(message: Message | None) -> str:
    """The first text part of a message, or ``''``."""
    if message is None:
        return ''
    for part in message.parts:
        if part.text:
            return part.text
    return ''


def behavior_in(text: str) -> str | None:
    """The behaviour named by ``text``, or ``None``.

    Names an *asserted* behaviour, not necessarily an implemented one: an
    unknown `tck-*` still routes here, and :func:`_dispatch` reports it as
    unimplemented. That is the honest outcome — the alternative is a message
    plainly meant for ACTS being handed to the traversal decoder.
    """
    match = _NAME.match(text.strip())
    return match.group(1) if match else None


def behavior_for(context: RequestContext) -> str | None:
    """The behaviour this request belongs to, current message or task.

    A continuation turn carries no prefix, so when the incoming message names
    none, the task's own history is consulted — its first user message is
    where the contract was declared.
    """
    named = behavior_in(_first_text(context.message))
    if named is not None:
        return named

    task = context.current_task
    if task is None:
        return None
    for historical in task.history:
        found = behavior_in(_first_text(historical))
        if found is not None:
            return found
    return None


def is_acts_request(context: RequestContext) -> bool:
    """Should this request be served by the ACTS contract rather than ITK?"""
    return behavior_for(context) is not None


def _data_part(payload: dict[str, Any]) -> Part:
    """A data part. `Part.data` is a `Value`, not a `Struct`."""
    struct = Struct()
    struct.update(payload)
    return Part(data=Value(struct_value=struct))


async def run(
    behavior: str,
    context: RequestContext,
    event_queue: EventQueue,
) -> None:
    """Serve one ACTS request, start to finish.

    Owns the task lifecycle rather than being handed a live task, because
    `tck-message-response` must produce **no** task at all — A2A lets an agent
    answer with a bare `Message`, and a server that opened a task first would
    make the response a task update instead, which is the opposite of what
    `CORE-SEND-003` checks.
    """
    logger.info('ACTS behaviour %s on task %s', behavior, context.task_id)

    if behavior == 'tck-message-response':
        await event_queue.enqueue_event(
            Message(
                role='ROLE_AGENT',
                message_id=str(uuid.uuid4()),
                context_id=context.context_id or '',
                parts=[Part(text='tck message response')],
            )
        )
        return

    updater = TaskUpdater(event_queue, context.task_id, context.context_id)

    # `tck-hold-working` does not answer a client message. The SDK runs each
    # message sent to a task as a turn of its own, after the turn before it,
    # so this turn has nothing to do: the message is already in the task.
    if behavior == 'tck-hold-working' and _is_continuation(context):
        logger.info('tck-hold-working: not answering %s', context.task_id)
        return

    # A continuation turn already has a task; re-announcing it would emit a
    # second submitted event for the same id.
    if context.current_task is None:
        task = Task(
            id=context.task_id,
            context_id=context.context_id,
            status=TaskStatus(state=TaskState.TASK_STATE_SUBMITTED),
            history=[context.message] if context.message else [],
        )
        async with updater._lock:  # noqa: SLF001
            await event_queue.enqueue_event(task)

    await updater.update_status(TaskState.TASK_STATE_WORKING)
    await _dispatch(behavior, context, updater)


async def _dispatch(
    behavior: str,
    context: RequestContext,
    updater: TaskUpdater,
) -> None:
    """Take an already-working task to wherever the behaviour ends.

    Unknown behaviours fail the task loudly rather than completing it — a
    silent success would report conformance the agent never demonstrated.
    """
    if behavior == acts_client_parse.BEHAVIOR:
        await _client_parse(context, updater)
    elif behavior == 'tck-multi-turn':
        await _multi_turn(context, updater)
    elif behavior == 'tck-cancel':
        await _cancel(context)
    elif behavior == 'tck-long-running':
        await _long_running(updater)
    elif behavior in ('tck-stream-basic', 'tck-stream-chunked'):
        await _stream(behavior, updater)
    elif behavior in (
        'tck-user-artifact-echo',
        'tck-artifact-owned',
        'tck-artifact-shared',
    ):
        await _artifact_conversation(behavior, context, updater)
    elif behavior.startswith('tck-artifact-'):
        await _artifact(behavior, updater)
    elif behavior == 'tck-progress-update':
        await _progress_update(updater)
    elif behavior == 'tck-hold-working':
        await _hold_working(context, updater)
    elif behavior == 'tck-stream-input-required':
        await _stream_input_required(context, updater)
    elif behavior in ('tck-live-echo', 'tck-live-reject'):
        await _live_echo(behavior, context, updater)
    else:
        await _terminal(behavior, updater)


async def _cancel(context: RequestContext) -> None:
    """Hold in WORKING until the framework cancels this executor task.

    A CancelTask surfaces here as `CancelledError`. Waiting on an event
    nobody sets is how you block indefinitely without polling.
    """
    try:
        await asyncio.Event().wait()
    except asyncio.CancelledError:
        logger.info('tck-cancel: task %s canceled', context.task_id)
        raise


async def _long_running(updater: TaskUpdater) -> None:
    """Stay in WORKING briefly, then complete with an artifact."""
    await asyncio.sleep(LONG_RUNNING_DELAY_S)
    # `CORE-EXEC-001` polls to completion and then asserts the finished task
    # carries at least one artifact, so the work has to leave one behind even
    # though §11.2 describes this behaviour only as "delayed completion".
    await updater.add_artifact(
        [Part(text='long running result')],
        name='long-running',
        last_chunk=True,
    )
    await updater.complete(
        updater.new_agent_message([Part(text='long running work finished')])
    )


async def _terminal(behavior: str, updater: TaskUpdater) -> None:
    """End the task in the state the behaviour names.

    An unknown behaviour fails the task rather than completing it — a silent
    success would report conformance the agent never demonstrated.
    """
    terminal = {
        'tck-complete-task': updater.complete,
        'tck-task-failure': updater.failed,
        'tck-reject-task': updater.reject,
        'tck-input-required': updater.requires_input,
        'tck-auth-required': updater.requires_auth,
    }.get(behavior)

    if terminal is None:
        await updater.failed(
            updater.new_agent_message(
                [Part(text=f'unimplemented ACTS behaviour {behavior!r}')]
            )
        )
        return

    await terminal(updater.new_agent_message([Part(text=f'{behavior} ok')]))


async def _client_parse(context: RequestContext, updater: TaskUpdater) -> None:
    """ACTS §10: run a canonical wire payload through this SDK's own client.

    The request carries `{operation, wire_payload}` in a data part; the reply
    carries whatever the client parsed, in the same data-part shape, so the
    runner can assert `expect_parsed` against it exactly as it would
    `expect.body`.
    """
    request = None
    for part in context.message.parts if context.message else ():
        if part.HasField('data'):
            request = acts_client_parse.request_from(
                json_format.MessageToDict(part.data)
                if hasattr(part.data, 'DESCRIPTOR')
                else part.data
            )
            if request is not None:
                break

    if request is None:
        await updater.failed(
            updater.new_agent_message(
                [Part(text='tck-client-parse needs {operation, wire_payload}')]
            )
        )
        return

    operation, payload = request
    parsed = await acts_client_parse.parse(operation, payload)
    await updater.add_artifact(
        [_data_part(parsed)], name=acts_client_parse.BEHAVIOR, last_chunk=True
    )
    await updater.complete(
        updater.new_agent_message([Part(text=f'{operation} parsed')])
    )


async def _multi_turn(context: RequestContext, updater: TaskUpdater) -> None:
    """INPUT_REQUIRED until the user says `done`, then COMPLETED."""
    said = _first_text(context.message).strip().lower()
    if said.startswith(MULTI_TURN_DONE):
        await updater.complete(
            updater.new_agent_message([Part(text='multi-turn complete')])
        )
        return
    await updater.requires_input(
        updater.new_agent_message([Part(text='more input please')])
    )


async def _artifact(behavior: str, updater: TaskUpdater) -> None:
    """Complete with the artifact shape the behaviour names."""
    parts = {
        'tck-artifact-text': [Part(text='generated text content')],
        'tck-artifact-data': [_data_part({'key': 'value', 'count': 1})],
        'tck-artifact-file': [
            Part(
                raw=b'file bytes',
                filename='document.txt',
                media_type='text/plain',
            )
        ],
        'tck-artifact-file-url': [
            Part(
                url='https://example.com/document.txt',
                filename='document.txt',
                media_type='text/plain',
            )
        ],
    }[behavior]

    await updater.add_artifact(parts, name=behavior, last_chunk=True)
    await updater.complete(
        updater.new_agent_message([Part(text=f'{behavior} ok')])
    )


async def _stream(behavior: str, updater: TaskUpdater) -> None:
    """Working -> artifact(s) -> completed, as separate events.

    Emitted through the updater so each step is its own queue event, which is
    what makes them separate SSE frames — a single combined update would
    satisfy `min_count` only by accident.
    """
    await updater.update_status(
        TaskState.TASK_STATE_WORKING,
        message=updater.new_agent_message([Part(text='streaming started')]),
    )

    if behavior == 'tck-stream-chunked':
        artifact_id = f'{updater.task_id}-chunked'
        chunks = ['chunk one ', 'chunk two ', 'chunk three']
        for index, chunk in enumerate(chunks):
            await updater.add_artifact(
                [Part(text=chunk)],
                artifact_id=artifact_id,
                name='chunked',
                append=index > 0,
                last_chunk=index == len(chunks) - 1,
            )
    else:
        await updater.add_artifact(
            [Part(text='streamed content')], name='streamed', last_chunk=True
        )

    await updater.complete(
        updater.new_agent_message([Part(text=f'{behavior} ok')])
    )


#: How long `tck-hold-working` holds when the message gives no argument.
HOLD_WORKING_DEFAULT_MS = 2000

#: The word a live exchange ends on, as for a multi-turn conversation.
LIVE_DONE = 'done'

#: A message `tck-live-reject` declines starts with this.
LIVE_REJECT = 'reject'


def _argument(context: RequestContext) -> str:
    """The word after the behaviour name in the message that named it."""
    text = _first_text(context.message)
    if behavior_in(text) is None and context.current_task is not None:
        text = next(
            (
                _first_text(m)
                for m in context.current_task.history
                if behavior_in(_first_text(m)) is not None
            ),
            '',
        )
    words = text.split()
    return words[1] if len(words) > 1 else ''


def _is_continuation(context: RequestContext) -> bool:
    """Is this turn a later message of a task, not the one naming it?"""
    return behavior_in(_first_text(context.message)) is None


async def _progress_update(updater: TaskUpdater) -> None:
    """Two status updates that stay in WORKING with a new message, then done."""
    for step in (1, 2):
        await asyncio.sleep(0.1)
        await updater.update_status(
            TaskState.TASK_STATE_WORKING,
            message=updater.new_agent_message(
                [Part(text=f'progress {step} of 2')]
            ),
        )
    await asyncio.sleep(0.1)
    await updater.complete(
        updater.new_agent_message([Part(text='progress complete')])
    )


async def _hold_working(context: RequestContext, updater: TaskUpdater) -> None:
    """Stay in WORKING, saying nothing, for the given time; then complete.

    A client message sent meanwhile is the SDK's to add to the task; the
    agent does not answer it, so nothing here reads `context.inputs`.
    """
    try:
        hold_ms = int(_argument(context))
    except ValueError:
        hold_ms = HOLD_WORKING_DEFAULT_MS
    await asyncio.sleep(hold_ms / 1000)
    await updater.complete(
        updater.new_agent_message([Part(text='held, then completed')])
    )


async def _stream_input_required(
    context: RequestContext, updater: TaskUpdater
) -> None:
    """WORKING, INPUT_REQUIRED; the client's next message completes it.

    The wait is the SDK's: the turn ends in INPUT_REQUIRED and the next
    message starts a new one, whose WORKING `run` has already reported.
    """
    if _is_continuation(context):
        await updater.complete(
            updater.new_agent_message([Part(text='input received, completed')])
        )
        return
    await updater.requires_input(
        updater.new_agent_message([Part(text='input is required to continue')])
    )


async def _live_echo(
    behavior: str, context: RequestContext, updater: TaskUpdater
) -> None:
    """Answer each later client message with `live-echo:<n>` until `done`.

    The messages arrive through `context.inputs`, the SDK's live input, which
    the agent executor turns on with `supports_live_input`. The opening message is
    the one that started the turn and is not answered.

    `tck-live-reject` declines a message starting with `reject` before it
    is admitted; see :func:`declines`. One that arrives anyway is not
    answered or counted.
    """
    answered = 0
    async for item in context.inputs:
        said = _first_text(item.message).strip().lower()
        if said == LIVE_DONE:
            await updater.complete(
                updater.new_agent_message([Part(text='live exchange complete')])
            )
            return
        if behavior == 'tck-live-reject' and said.startswith(LIVE_REJECT):
            logger.warning(
                'tck-live-reject: message %s reached the agent undeclined',
                item.message.message_id,
            )
            continue
        answered += 1
        await updater.update_status(
            TaskState.TASK_STATE_WORKING,
            message=updater.new_agent_message(
                [Part(text=f'live-echo:{answered}')]
            ),
        )


def declines(task: Task, request: SendMessageRequest) -> bool:
    """Does this task's behaviour decline ``request`` before it is admitted?

    `tck-live-reject` declines a client message starting with `reject`, and
    `tck-artifact-owned` declines a client update to an artifact the agent
    wrote. The agent says so by raising from its `RequestContextBuilder`
    (`main.py`), which runs before the SDK saves the request; the SDK turns
    the error into the `InvalidParamsError` or, on a live exchange, the
    `StreamError` the client sees. Nothing here shapes that error.
    """
    behavior = next(
        (
            found
            for found in (behavior_in(_first_text(m)) for m in task.history)
            if found is not None
        ),
        None,
    )
    if behavior == 'tck-artifact-owned':
        agent_written = {
            artifact.artifact_id
            for artifact in task.artifacts
            if artifact.role == Role.ROLE_AGENT
        }
        return any(
            update.artifact.artifact_id in agent_written
            for update in request.artifact_updates
        )
    return (
        behavior == 'tck-live-reject'
        and request.HasField('message')
        and _first_text(request.message).strip().lower().startswith(LIVE_REJECT)
    )


#: The `artifactId` `tck-artifact-owned` and `tck-artifact-shared` give the
#: artifact they write when the message names none.
AGENT_ARTIFACT_ID = 'agent-artifact'


async def _artifact_conversation(
    behavior: str, context: RequestContext, updater: TaskUpdater
) -> None:
    """Take client-written artifacts until the client says `done`.

    `tck-user-artifact-echo` writes nothing of its own. `tck-artifact-owned`
    and `tck-artifact-shared` first write one text artifact, whose id is the
    argument; whether the client may then update it is decided before a
    request is admitted (:func:`declines`), and when it may, the SDK keeps the
    artifact's role as the agent's. After each request the task waits in
    INPUT_REQUIRED, saying `artifact-received:<text>` for the first part of
    the last artifact the request carried, or what it said before when the
    request carried none.

    ACTS §11.2 has `tck-artifact-owned` wait in WORKING on a live exchange.
    A turn does not say whether its request came on one, so the task waits
    in INPUT_REQUIRED there too; the live exchange stays open across the
    next turn, which is what `STREAM-LIVE-018` reads.
    """
    if not _is_continuation(context) and behavior != 'tck-user-artifact-echo':
        await updater.add_artifact(
            [Part(text='agent artifact')],
            artifact_id=_argument(context) or AGENT_ARTIFACT_ID,
            name='agent-artifact',
            last_chunk=True,
        )
    if _first_text(context.message).strip().lower() == MULTI_TURN_DONE:
        await updater.complete(
            updater.new_agent_message([Part(text='artifact exchange complete')])
        )
        return
    received = [
        update.artifact.parts[0].text
        for update in context.artifact_updates
        if update.artifact.parts and update.artifact.parts[0].text
    ]
    if received:
        said = f'artifact-received:{received[-1]}'
    else:
        before = context.current_task
        said = (
            _first_text(before.status.message)
            if before is not None and before.status.HasField('message')
            else ''
        ) or 'waiting for input'
    await updater.requires_input(updater.new_agent_message([Part(text=said)]))
