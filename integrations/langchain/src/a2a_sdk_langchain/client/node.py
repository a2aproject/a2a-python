"""Call a remote A2A agent from a LangGraph graph node.

| Remote A2A agent                    | A2ARemoteAgentNode                       |
|-------------------------------------|------------------------------------------|
| message sent                        | latest user message in graph state       |
| remote contextId                    | `a2a_context_ids[name]`, reused next turn|
| COMPLETED + artifacts               | reply appended as an `AIMessage`         |
| INPUT_REQUIRED                      | local `interrupt()`; the answer goes to  |
|                                     | the same remote task                     |
| FAILED / REJECTED / CANCELED, errors| `a2a_error[name]` and a warning log      |
| WORKING status messages             | `custom` stream events                   |
| streamed artifact chunks            | `messages` stream chunks                 |
| CancelTask                          | sent when the graph run is aborted       |
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid

from contextvars import ContextVar
from typing import (
    TYPE_CHECKING,
    Annotated,
    Any,
    Literal,
    NotRequired,
    TypedDict,
    cast,
)

import httpx

from google.protobuf import json_format
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage
from langchain_core.outputs import (
    ChatGeneration,
    ChatGenerationChunk,
    LLMResult,
)
from langchain_core.runnables.config import (
    get_async_callback_manager_for_config,
)
from langgraph.config import get_config, get_stream_writer
from langgraph.func import task
from langgraph.graph import MessagesState
from langgraph.types import interrupt
from pydantic_core import to_jsonable_python

from a2a.client import (
    A2ACardResolver,
    Client,
    ClientCallContext,
    ClientConfig,
    ClientFactory,
)
from a2a.client.errors import A2AClientTimeoutError, AgentCardResolutionError
from a2a.helpers import get_message_text, new_data_part
from a2a.server.tasks.task_manager import append_artifact_to_task
from a2a.types import (
    AgentCard,
    CancelTaskRequest,
    Message,
    Part,
    Role,
    SendMessageRequest,
    Task,
    TaskState,
)
from a2a.utils.constants import TERMINAL_TASK_STATES, TransportProtocol
from a2a.utils.errors import A2AError
from a2a_sdk_langchain._converters import (
    INTERRUPT_ARTIFACT_NAME,
    RESUME_KEY,
    part_to_content_block,
    to_parts,
)
from a2a_sdk_langchain.client.config import A2AClientConfig


if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping, Sequence

    from langchain_core.callbacks import AsyncCallbackManagerForLLMRun
    from langchain_core.messages import BaseMessage
    from langchain_core.runnables import RunnableConfig
    from langgraph.func import _TaskFunction

    from a2a.types import StreamResponse


logger = logging.getLogger(__name__)

CANCEL_TIMEOUT = 5.0
"""Seconds to wait for the remote agent to accept a cancel request."""

_OUTER_CONFIG: ContextVar[RunnableConfig | None] = ContextVar(
    'a2a_outer_config', default=None
)
"""Outer graph node config, so streamed tokens keep its `langgraph_node`."""

_FAILED_STATES = {
    TaskState.TASK_STATE_FAILED: 'failed',
    TaskState.TASK_STATE_REJECTED: 'rejected the task',
    TaskState.TASK_STATE_CANCELED: 'canceled the task',
    TaskState.TASK_STATE_AUTH_REQUIRED: 'requires authentication',
}


def merge_by_agent(
    current: Mapping[str, str] | None, update: Mapping[str, str | None] | None
) -> dict[str, str]:
    """Reducer for per-agent state keys; a None value removes the agent."""
    merged = dict(current or {})
    for agent, value in (update or {}).items():
        if value is None:
            merged.pop(agent, None)
        else:
            merged[agent] = value
    return merged


class RemoteAgentState(MessagesState):
    """Graph state for `A2ARemoteAgentNode`; extend it with your own keys."""

    a2a_context_ids: NotRequired[Annotated[dict[str, str], merge_by_agent]]
    """Remote contextId per agent name, so the next turn continues the remote
    conversation."""

    a2a_error: NotRequired[Annotated[dict[str, str], merge_by_agent]]
    """Why the last call to each agent failed. Cleared when a call succeeds."""


class _Outcome(TypedDict):
    """One remote request's result, saved in the checkpoint by `@task`."""

    status: Literal['completed', 'input_required', 'error']
    task_id: str
    context_id: str
    text: str
    """The question when input is required, the reason on error."""
    interrupts: list[Any]
    """The remote agent's pending interrupts (`{id, value}`), if it sent any."""
    content: list[str | dict[str, Any]]
    """The reply as LangChain content blocks, when completed."""
    reply_id: str


class A2ARemoteAgentNode:
    """A graph node that calls a remote A2A agent.

    It sends the conversation's latest user message and appends the reply.
    The graph's state must extend `RemoteAgentState`. A question from the
    remote agent becomes a local `interrupt({'agent', 'question', ...})`;
    resume the graph with the answer (a string is sent as text, anything else
    as a `{"resume": ...}` data part). Failures never raise: the reason is
    written to `a2a_error[name]` and the graph decides what to do.
    """

    def __init__(
        self,
        card_url: str,
        config: A2AClientConfig | None = None,
        *,
        name: str | None = None,
    ) -> None:
        """Initializes the node.

        Args:
            card_url: Base URL of the agent; its card is read from
                `/.well-known/agent-card.json`.
            config: How to reach the agent.
            name: Name of the reply messages and the key in the `a2a_*` state
                keys. Defaults to the URL's host, port, and path.
        """
        self.card_url = card_url
        self.name = name or _default_name(card_url)
        self._config = config or A2AClientConfig()
        self._card: AgentCard | None = None
        # A task's result is checkpointed, so on resume after interrupt()
        # earlier requests are not sent again.
        self._request: _TaskFunction[
            [list[dict[str, Any]], str, str], _Outcome
        ] = task(name=f'a2a:{self.name}')(self._send)

    async def __call__(self, state: Mapping[str, Any]) -> dict[str, Any]:
        """Runs one turn against the remote agent."""
        user_message = _latest_user_message(state.get('messages', []))
        if user_message is None:
            return self._error('', 'There is no user message to send.')
        context_id = (state.get('a2a_context_ids') or {}).get(self.name, '')
        token = _OUTER_CONFIG.set(get_config())
        try:
            outcome = await self._request(
                [json_format.MessageToDict(p) for p in to_parts(user_message)],
                context_id,
                '',
            )
            while outcome['status'] == 'input_required':
                question: dict[str, Any] = {
                    'agent': self.name,
                    'question': outcome['text'],
                }
                if outcome['interrupts']:
                    question['interrupts'] = outcome['interrupts']
                answer = interrupt(question)
                outcome = await self._request(
                    [json_format.MessageToDict(_answer_part(answer))],
                    outcome['context_id'],
                    outcome['task_id'],
                )
        finally:
            _OUTER_CONFIG.reset(token)

        if outcome['status'] == 'error':
            return self._error(outcome['context_id'], outcome['text'])
        update: dict[str, Any] = {
            'a2a_context_ids': {self.name: outcome['context_id']},
            'a2a_error': {self.name: None},
        }
        if outcome['content']:
            update['messages'] = [_reply_message(outcome, self.name)]
        return update

    def _error(self, context_id: str, reason: str) -> dict[str, Any]:
        logger.warning('Remote agent %s call failed: %s', self.name, reason)
        update: dict[str, Any] = {'a2a_error': {self.name: reason}}
        if context_id:
            update['a2a_context_ids'] = {self.name: context_id}
        return update

    async def _send(
        self, parts: list[dict[str, Any]], context_id: str, task_id: str
    ) -> _Outcome:
        """Sends one message and waits for the remote task to stop.

        Parts arrive as JSON so that `@task` can checkpoint the call.
        """
        message = Message(
            role=Role.ROLE_USER,
            message_id=str(uuid.uuid4()),
            parts=[json_format.ParseDict(p, Part()) for p in parts],
            context_id=context_id,
            task_id=task_id,
        )
        run = _RemoteRun(self.name, message)
        timeout = self._config.timeout
        deadline = (
            asyncio.get_running_loop().time() + timeout
            if timeout is not None
            else None
        )
        if self._config.httpx_client is not None:
            http, owns_http = self._config.httpx_client, False
        else:
            http, owns_http = httpx.AsyncClient(timeout=timeout), True
        try:
            async with await self._client(http, timeout, deadline) as client:
                await run.stream(client, timeout, deadline)
        except (
            A2AError,
            httpx.HTTPError,
            TimeoutError,
            ValueError,
            json_format.ParseError,
        ) as e:
            reason = f'{type(e).__name__}: {e}' if str(e) else type(e).__name__
            return run.outcome('error', reason)
        finally:
            if owns_http:
                await http.aclose()
        return run.result()

    async def _client(
        self,
        http: httpx.AsyncClient,
        timeout: float | None,
        deadline: float | None,
    ) -> Client:
        if self._card is None:
            self._card = await self._fetch_card(http, timeout, deadline)
        return ClientFactory(
            ClientConfig(
                httpx_client=http,
                streaming=self._config.streaming,
                supported_protocol_bindings=[
                    TransportProtocol.JSONRPC,
                    TransportProtocol.HTTP_JSON,
                ],
            )
        ).create(self._card, interceptors=self._config.interceptors)

    async def _fetch_card(
        self,
        http: httpx.AsyncClient,
        timeout: float | None,
        deadline: float | None,
    ) -> AgentCard:
        http_kwargs = {'timeout': timeout} if timeout is not None else None
        verifier = _wrap_verifier(self._config.signature_verifier)
        try:
            async with asyncio.timeout_at(deadline):
                return await A2ACardResolver(
                    http, self.card_url
                ).get_agent_card(
                    http_kwargs=http_kwargs,
                    signature_verifier=verifier,
                )
        except TimeoutError:
            raise TimeoutError(f'No answer within {timeout} seconds') from None


class _RemoteRun:
    """Tracks one remote request: its task, progress and streamed reply."""

    def __init__(self, agent: str, message: Message) -> None:
        self._agent = agent
        self._message = message
        self._task = Task(id=message.task_id, context_id=message.context_id)
        self._reply: Message | None = None
        self._reply_id = f'a2a-{uuid.uuid4()}'
        self._streamed_artifacts: set[str] = set()
        self._tokens: AsyncCallbackManagerForLLMRun | None = None

    async def stream(
        self,
        client: Client,
        timeout: float | None,
        deadline: float | None,
    ) -> None:
        request = SendMessageRequest(message=self._message)
        call_context = (
            ClientCallContext(timeout=timeout) if timeout is not None else None
        )
        try:
            async with asyncio.timeout_at(deadline):
                async for event in client.send_message(
                    request, context=call_context
                ):
                    await self._handle(event)
        except (TimeoutError, A2AClientTimeoutError) as e:
            await self._cancel_remote(client)
            if timeout is not None:
                err = TimeoutError(f'No answer within {timeout} seconds')
                await self._end_tokens(err)
                raise err from None
            await self._end_tokens(e)
            raise
        except BaseException as e:
            if isinstance(e, asyncio.CancelledError):
                # The graph run was aborted: stop the remote task as well.
                await asyncio.shield(self._cancel_remote(client))
            await self._end_tokens(e)
            raise
        if self._reply is None and self._task.status.state not in (
            TaskState.TASK_STATE_COMPLETED,
            TaskState.TASK_STATE_INPUT_REQUIRED,
        ):
            await self._end_tokens(RuntimeError(self.result()['text']))
        else:
            await self._end_tokens()

    def result(self) -> _Outcome:
        if self._reply is not None:
            return self.outcome('completed')
        state = self._task.status.state
        status_text = (
            get_message_text(self._task.status.message)
            if self._task.status.HasField('message')
            else ''
        )
        if state == TaskState.TASK_STATE_COMPLETED:
            return self.outcome('completed')
        if state == TaskState.TASK_STATE_INPUT_REQUIRED:
            return self.outcome(
                'input_required', status_text or 'Input required.'
            )
        if state in _FAILED_STATES:
            reason = f'The remote agent {_FAILED_STATES[state]}'
            return self.outcome(
                'error', f'{reason}: {status_text}' if status_text else reason
            )
        return self.outcome(
            'error',
            f'The remote agent stopped in state {TaskState.Name(state)}',
        )

    def outcome(
        self,
        status: Literal['completed', 'input_required', 'error'],
        text: str = '',
    ) -> _Outcome:
        return _Outcome(
            status=status,
            task_id=self._task.id,
            context_id=self._task.context_id or self._message.context_id,
            text=text,
            interrupts=self._interrupts() if status == 'input_required' else [],
            content=self._content() if status == 'completed' else [],
            reply_id=self._reply_id,
        )

    async def _handle(self, event: StreamResponse) -> None:
        if event.HasField('task'):
            self._task.CopyFrom(event.task)
        elif event.HasField('message'):
            self._reply = event.message
            self._task.context_id = (
                self._task.context_id or event.message.context_id
            )
        elif event.HasField('status_update'):
            update = event.status_update
            self._task.id = self._task.id or update.task_id
            self._task.context_id = self._task.context_id or update.context_id
            self._task.status.CopyFrom(update.status)
            if update.status.state == TaskState.TASK_STATE_WORKING and (
                text := get_message_text(update.status.message)
            ):
                get_stream_writer()({'agent': self._agent, 'progress': text})
        elif event.HasField('artifact_update'):
            update = event.artifact_update
            self._task.id = self._task.id or update.task_id
            self._task.context_id = self._task.context_id or update.context_id
            append_artifact_to_task(self._task, update)
            artifact = update.artifact
            # A chunk that continues a streamed artifact, or starts one; the
            # complete artifact sent at the end only replaces the chunks.
            is_chunk = update.append or (
                artifact.artifact_id not in self._streamed_artifacts
                and not update.last_chunk
            )
            if is_chunk and artifact.name != INTERRUPT_ARTIFACT_NAME:
                self._streamed_artifacts.add(artifact.artifact_id)
                await self._emit_tokens(artifact.parts)

    async def _emit_tokens(self, parts: Iterable[Part]) -> None:
        """Passes reply chunks on as `messages` stream events.

        They are reported as tokens of a chat model run, which is what
        LangGraph's `messages` stream mode listens to.
        """
        text = ''.join(p.text for p in parts if p.HasField('text'))
        if not text:
            return
        if self._tokens is None:
            config = _OUTER_CONFIG.get() or get_config()
            manager = get_async_callback_manager_for_config(config)
            [self._tokens] = await manager.on_chat_model_start(
                {'name': self._agent},
                [[HumanMessage(get_message_text(self._message))]],
                name=self._agent,
            )
        chunk = AIMessageChunk(
            content=text, id=self._reply_id, name=self._agent
        )
        await self._tokens.on_llm_new_token(
            text, chunk=ChatGenerationChunk(message=chunk)
        )

    async def _end_tokens(self, error: BaseException | None = None) -> None:
        tokens, self._tokens = self._tokens, None
        if tokens is None:
            return
        if error is not None:
            with contextlib.suppress(Exception):
                await tokens.on_llm_error(error)
            return
        # The final reply has the chunks' id, so it isn't streamed twice.
        final = AIMessage(
            content=self._content(), id=self._reply_id, name=self._agent
        )
        await tokens.on_llm_end(
            LLMResult(generations=[[ChatGeneration(message=final)]])
        )

    async def _cancel_remote(self, client: Client) -> None:
        if not self._task.id or self._task.status.state in TERMINAL_TASK_STATES:
            return
        try:
            async with asyncio.timeout(CANCEL_TIMEOUT):
                await client.cancel_task(
                    CancelTaskRequest(id=self._task.id),
                    context=ClientCallContext(timeout=CANCEL_TIMEOUT),
                )
        except Exception:
            logger.warning(
                'Could not cancel task %s of remote agent %s',
                self._task.id,
                self._agent,
                exc_info=True,
            )

    def _content(self) -> list[str | dict[str, Any]]:
        if self._reply is not None:
            return _parts_to_blocks(self._reply.parts)
        blocks: list[str | dict[str, Any]] = []
        for artifact in self._task.artifacts:
            if artifact.name != INTERRUPT_ARTIFACT_NAME:
                blocks.extend(_parts_to_blocks(artifact.parts))
        if not blocks and self._task.status.HasField('message'):
            return _parts_to_blocks(self._task.status.message.parts)
        return blocks

    def _interrupts(self) -> list[Any]:
        for artifact in reversed(self._task.artifacts):
            if artifact.name == INTERRUPT_ARTIFACT_NAME:
                return [
                    json_format.MessageToDict(p.data)
                    for p in artifact.parts
                    if p.HasField('data')
                ]
        return []


def _default_name(card_url: str) -> str:
    url = httpx.URL(card_url)
    if not url.host:
        return card_url
    host = f'[{url.host}]' if ':' in url.host else url.host
    authority = f'{host}:{url.port}' if url.port is not None else host
    return f'{authority}{url.path.rstrip("/")}'


def _parts_to_blocks(parts: Iterable[Part]) -> list[str | dict[str, Any]]:
    """Converts parts to content blocks, merging adjacent text parts."""
    blocks: list[str | dict[str, Any]] = []
    text_run: list[str] = []
    for part in parts:
        if part.HasField('text'):
            text_run.append(part.text)
            continue
        if text_run:
            blocks.append({'type': 'text', 'text': ''.join(text_run)})
            text_run.clear()
        if (block := part_to_content_block(part)) is not None:
            blocks.append(block)
    if text_run:
        blocks.append({'type': 'text', 'text': ''.join(text_run)})
    return blocks


def _wrap_verifier(
    verifier: Callable[[AgentCard], None] | None,
) -> Callable[[AgentCard], None] | None:
    """Normalizes verifier rejections to `AgentCardResolutionError`.

    Covers `SignatureVerificationError` without importing optional
    `a2a.utils.signing`.
    """
    if verifier is None:
        return None

    def _verify(card: AgentCard) -> None:
        try:
            verifier(card)
        except Exception as e:
            raise AgentCardResolutionError(str(e) or type(e).__name__) from e

    return _verify


def _latest_user_message(
    messages: Sequence[BaseMessage],
) -> HumanMessage | None:
    for message in reversed(messages):
        if isinstance(message, HumanMessage):
            return message
    return None


def _answer_part(answer: Any) -> Part:
    """A string answer is sent as text, anything else as `{"resume": ...}`."""
    if isinstance(answer, str):
        return Part(text=answer)
    return new_data_part({RESUME_KEY: to_jsonable_python(answer)})


def _reply_message(outcome: _Outcome, agent: str) -> AIMessage:
    content = outcome['content']
    first = content[0]
    if (
        len(content) == 1
        and isinstance(first, dict)
        and first['type'] == 'text'
    ):
        return AIMessage(
            content=cast('str', first['text']),
            id=outcome['reply_id'],
            name=agent,
        )
    return AIMessage(content=content, id=outcome['reply_id'], name=agent)
