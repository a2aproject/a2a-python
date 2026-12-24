"""Serve a compiled LangGraph graph as an A2A agent.

| A2A                                | LangGraph                             |
|------------------------------------|---------------------------------------|
| contextId (+ authenticated caller) | thread_id                             |
| new message                        | `{"messages": [HumanMessage]}`        |
| message on an INPUT_REQUIRED task  | `Command(resume=...)`                 |
| WORKING status messages            | `custom` stream events                |
| streamed artifact chunks (opt-in)  | `messages` stream tokens              |
| INPUT_REQUIRED + Interrupt artifact| pending `interrupt()`                 |
| FAILED (details logged, not sent)  | exception                             |
| CANCELED                           | the running graph is stopped          |
| REJECTED                           | another request runs on the thread    |
"""

from __future__ import annotations

import asyncio
import logging
import uuid

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from langchain_core.messages import AIMessageChunk
from langchain_core.runnables import RunnableConfig
from langgraph.types import Command, Interrupt, StateUpdate, StreamPart

from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.owner_resolver import OwnerResolver, resolve_user_scope
from a2a.server.tasks import TaskUpdater
from a2a.types import Message, Part, Task, TaskState, TaskStatus
from a2a_sdk_langchain._converters import (
    interrupts_to_artifact,
    last_ai_message,
    resume_value,
    to_human_message,
    to_parts,
)


if TYPE_CHECKING:
    from collections.abc import Sequence

    from langchain_core.messages import BaseMessage
    from langgraph.pregel import Pregel

    from a2a.server.events import EventQueue


logger = logging.getLogger(__name__)

RESPONSE_ARTIFACT_NAME = 'Assistant Response'
"""Name of the reply artifact; the same as LangGraph Server's."""

_THREAD_NAMESPACE = uuid.UUID('6f1c3a52-6d1e-4c4b-9c0a-a2a1a6c4e0d1')
"""Namespace for thread ids derived with uuid5; fixed so ids stay stable."""


@dataclass
class A2AServerConfig:
    """Options for how `to_a2a` serves a graph."""

    owner_resolver: OwnerResolver = resolve_user_scope
    """Resolves the task owner. Use the same one as the task store, so each
    caller's LangGraph conversations are kept apart like their tasks."""

    stream_tokens: bool = False
    """Stream LLM tokens as chunks of the reply artifact. Off by default,
    because every LLM call in the graph streams, including internal ones."""

    token_nodes: frozenset[str] | None = None
    """When streaming tokens, only stream those from these graph nodes."""


def thread_id(
    context: RequestContext,
    owner_resolver: OwnerResolver = resolve_user_scope,
) -> str:
    """Scopes the LangGraph thread to the task owner, as a2a-sdk scopes tasks.

    Owner and contextId are hashed together (uuid5 over a length-prefixed
    pair) so no two pairs can collide, whatever characters they contain.
    """
    owner = owner_resolver(context.call_context)
    context_id = context.context_id or ''
    key = f'{len(owner)}:{owner}{context_id}'
    return str(uuid.uuid5(_THREAD_NAMESPACE, key))


class LangGraphAgentExecutor(AgentExecutor):
    """An `AgentExecutor` that runs a compiled LangGraph graph per request."""

    def __init__(
        self, graph: Pregel, config: A2AServerConfig | None = None
    ) -> None:
        """Initializes the executor.

        Args:
            graph: A compiled graph whose state has a `messages` key and that
                has a checkpointer, as `as_graph` returns.
            config: Serving options.
        """
        self._graph = graph
        self._config = config or A2AServerConfig()
        self._runs_by_task: dict[str, asyncio.Task[None]] = {}
        self._busy_threads: set[str] = set()

    async def execute(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        """Runs one A2A request against the graph."""
        message = context.message
        task_id, context_id = context.task_id, context.context_id
        if message is None or not task_id or not context_id:
            raise ValueError('Request must have a message, task and context')

        updater = TaskUpdater(event_queue, task_id, context_id)
        if context.current_task is None:
            await event_queue.enqueue_event(
                Task(
                    id=task_id,
                    context_id=context_id,
                    status=TaskStatus(state=TaskState.TASK_STATE_SUBMITTED),
                    history=[message],
                )
            )

        thread = thread_id(context, self._config.owner_resolver)
        if thread in self._busy_threads:
            await updater.reject(
                _agent_message(
                    updater,
                    'Another request in this conversation is still running.',
                )
            )
            return

        # Marked busy before any await, so a second request on the same
        # thread can't pass the check above in the meantime.
        self._busy_threads.add(thread)
        try:
            run_config = RunnableConfig(configurable={'thread_id': thread})
            run = asyncio.create_task(
                self._run(context, run_config, updater),
                name=f'langgraph:{task_id}',
            )
            self._runs_by_task[task_id] = run
            try:
                await run
            except asyncio.CancelledError:
                # Swallow cancellation triggered by cancel(); propagate
                # cancellation of execute() itself.
                if not run.cancelled():
                    raise
            finally:
                self._runs_by_task.pop(task_id, None)
        finally:
            self._busy_threads.discard(thread)

    async def cancel(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        """Stops the run for the task and marks it CANCELED.

        LangGraph keeps the checkpoints of steps that finished before the
        cancel; the next turn in the conversation sees them. Canceling a task
        that waits for an answer also drops its pending questions.
        """
        task_id, context_id = context.task_id, context.context_id
        if not task_id or not context_id:
            raise ValueError('Cancel request must have a task and context')
        active = self._runs_by_task.get(task_id)
        if active is not None:
            active.cancel()
            await asyncio.gather(active, return_exceptions=True)
        if _is_waiting(context):
            thread = thread_id(context, self._config.owner_resolver)
            await self._drop_pending_interrupts(
                RunnableConfig(configurable={'thread_id': thread})
            )
        await TaskUpdater(event_queue, task_id, context_id).cancel()

    async def _run(
        self,
        context: RequestContext,
        run_config: RunnableConfig,
        updater: TaskUpdater,
    ) -> None:
        try:
            await self._execute_turn(context, run_config, updater)
        except Exception:
            error_id = uuid.uuid4().hex[:8]
            logger.exception('Graph run failed (error id %s)', error_id)
            await updater.failed(
                _agent_message(
                    updater, f'Agent execution failed (error id {error_id}).'
                )
            )

    async def _execute_turn(
        self,
        context: RequestContext,
        run_config: RunnableConfig,
        updater: TaskUpdater,
    ) -> None:
        state_before = await self._graph.aget_state(run_config)
        if state_before.interrupts and not _is_waiting(context):
            await updater.reject(
                _agent_message(
                    updater,
                    'Another task in this conversation is waiting for an '
                    'answer. Reply to it, or cancel it, first.',
                )
            )
            return
        graph_input = await self._build_input(context, run_config)
        if graph_input is None:
            await updater.requires_input(
                _agent_message(
                    updater,
                    'This task is waiting for input. Reply with an answer '
                    'to the pending question, or with a {"resume": '
                    '{"<interrupt id>": <answer>, ...}} data part when '
                    'several questions are pending.',
                )
            )
            return

        await updater.start_work()
        seen_message_ids = {
            m.id for m in state_before.values.get('messages', [])
        }
        token_artifact_id: str | None = None
        async for part in self._graph.astream(
            graph_input,
            run_config,
            stream_mode=['custom', 'messages'],
            version='v2',
        ):
            token_artifact_id = await self._handle_stream_part(
                part, updater, token_artifact_id
            )

        state_after = await self._graph.aget_state(run_config)
        if state_after.interrupts:
            await self._publish_interrupts(updater, state_after.interrupts)
            return

        await self._publish_reply(
            updater,
            state_after.values.get('messages', []),
            seen_message_ids,
            token_artifact_id,
        )
        await updater.complete()

    async def _build_input(
        self, context: RequestContext, run_config: RunnableConfig
    ) -> dict[str, Any] | Command | None:
        """Decides between resuming an interrupt and starting a new turn.

        Returns None when the task is waiting for input but the message
        carries no usable answer.
        """
        message = context.message
        if message is None:
            return None
        if _is_waiting(context):
            snapshot = await self._graph.aget_state(run_config)
            if snapshot.interrupts:
                value = resume_value(message)
                if value is None:
                    return None
                payload = _resume_payload(value, snapshot.interrupts)
                if payload is None:
                    return None
                return Command(resume=payload)
        return {'messages': [to_human_message(message)]}

    async def _handle_stream_part(
        self,
        part: StreamPart[Any, Any],
        updater: TaskUpdater,
        token_artifact_id: str | None,
    ) -> str | None:
        if part['type'] == 'custom':
            if text := _display_text(part['data']):
                await updater.start_work(_agent_message(updater, text))
            return token_artifact_id
        if part['type'] != 'messages' or not self._config.stream_tokens:
            return token_artifact_id
        chunk, metadata = part['data']
        nodes = self._config.token_nodes
        if nodes is not None and metadata.get('langgraph_node') not in nodes:
            return token_artifact_id
        # `.text` covers both string content and a list of content
        # blocks (e.g. Anthropic), and skips reasoning/tool-call blocks.
        text = chunk.text if isinstance(chunk, AIMessageChunk) else ''
        if not text:
            return token_artifact_id
        first = token_artifact_id is None
        token_artifact_id = token_artifact_id or uuid.uuid4().hex
        await updater.add_artifact(
            [Part(text=text)],
            artifact_id=token_artifact_id,
            name=RESPONSE_ARTIFACT_NAME,
            append=not first,
            last_chunk=False,
        )
        return token_artifact_id

    @staticmethod
    async def _publish_reply(
        updater: TaskUpdater,
        messages: Sequence[BaseMessage],
        seen: set[str | None],
        token_artifact_id: str | None,
    ) -> None:
        # Only messages this turn added: a turn that writes no reply
        # completes without one, rather than resending an earlier answer.
        added = [m for m in messages if m.id not in seen]
        reply = last_ai_message(added)
        parts = to_parts(reply) if reply is not None else []
        if parts:
            # Replaces any streamed token chunks with the final reply.
            await updater.add_artifact(
                parts,
                artifact_id=token_artifact_id,
                name=RESPONSE_ARTIFACT_NAME,
                append=False,
                last_chunk=True,
            )

    async def _publish_interrupts(
        self, updater: TaskUpdater, interrupts: tuple[Interrupt, ...]
    ) -> None:
        artifact = interrupts_to_artifact(interrupts)
        await updater.add_artifact(
            list(artifact.parts),
            artifact_id=artifact.artifact_id,
            name=artifact.name,
            last_chunk=True,
        )
        question = _questions_text(interrupts)
        await updater.requires_input(_agent_message(updater, question))

    async def _drop_pending_interrupts(
        self, run_config: RunnableConfig
    ) -> None:
        """Clears the thread's pending interrupts.

        The paused nodes end without running, as if they returned no update.
        """
        snapshot = await self._graph.aget_state(run_config)
        paused = [t.name for t in snapshot.tasks if t.interrupts]
        if paused:
            await self._graph.abulk_update_state(
                run_config, [[StateUpdate(None, name) for name in paused]]
            )


def _agent_message(updater: TaskUpdater, text: str) -> Message:
    return updater.new_agent_message(parts=[Part(text=text)])


def _is_waiting(context: RequestContext) -> bool:
    """Whether the request's task is waiting for an answer to an interrupt."""
    task = context.current_task
    return (
        task is not None
        and task.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
    )


def _resume_payload(value: Any, interrupts: tuple[Interrupt, ...]) -> Any:
    """Builds the `Command(resume=...)` value, or None if it's ambiguous.

    One pending interrupt takes the value as is. Several pending interrupts
    need `{interrupt_id: value}`, as in LangGraph: it may answer only some of
    them, and the rest stay pending. A plain value is refused, because
    copying it to all of them could answer questions the caller never saw.
    """
    if len(interrupts) == 1:
        return value
    pending = {i.id for i in interrupts}
    if isinstance(value, dict) and value and set(value) <= pending:
        return value
    return None


def _questions_text(interrupts: tuple[Interrupt, ...]) -> str:
    """The status message for pending interrupts.

    Lists every question, not just the first, so the caller sees everything
    an answer would cover.
    """
    questions = [
        _display_text(i.value) or 'Input required.' for i in interrupts
    ]
    if len(questions) == 1:
        return questions[0]
    listed = '\n'.join(f'- {q}' for q in questions)
    return (
        f'{listed}\nAnswer each question by id with a data part '
        '{"resume": {"<interrupt id>": <answer>, ...}}; the ids are in the '
        'Interrupt artifact.'
    )


def _display_text(value: Any) -> str:
    """Best-effort human-readable text for a progress or interrupt value."""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        for key in ('question', 'message', 'progress', 'text'):
            if isinstance(value.get(key), str):
                return value[key]
    return ''
