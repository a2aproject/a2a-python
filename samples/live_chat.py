"""A chat agent you can interrupt, over SendLiveMessage.

The agent streams each reply word by word. Type while it talks and it stops
mid-sentence to answer the new message. Type `bye` to end the chat.

Run the agent, then the client in another terminal:

    uv run python samples/live_chat.py serve
    uv run python samples/live_chat.py chat
"""

import argparse
import asyncio
import sys
import threading
import uuid

import grpc

from a2a.client import ClientConfig, ClientFactory, LiveSession
from a2a.helpers.proto_helpers import (
    get_message_text,
    new_task_from_user_message,
)
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events import EventQueue
from a2a.server.request_handlers import DefaultRequestHandlerV2, GrpcHandler
from a2a.server.tasks import InMemoryTaskStore, TaskUpdater
from a2a.types import (
    AgentCapabilities,
    AgentCard,
    AgentInterface,
    AgentSkill,
    Message,
    Part,
    Role,
    SendMessageRequest,
    StreamResponse,
    TaskState,
    a2a_pb2_grpc,
)
from a2a.utils import TransportProtocol
from a2a.utils.constants import PROTOCOL_VERSION_CURRENT


ADDRESS = 'localhost:50061'
WORD_DELAY = 0.3


def agent_card(address: str) -> AgentCard:
    """The card of the agent served at `address`."""
    return AgentCard(
        name='Live chat',
        description='Answers at length; stops when you interrupt it.',
        version='1.0.0',
        capabilities=AgentCapabilities(streaming=True),
        default_input_modes=['text/plain'],
        default_output_modes=['text/plain'],
        skills=[
            AgentSkill(
                id='chat',
                name='Chat',
                description='Talks until interrupted.',
                tags=['chat'],
            )
        ],
        supported_interfaces=[
            AgentInterface(
                protocol_binding=TransportProtocol.GRPC,
                protocol_version=PROTOCOL_VERSION_CURRENT,
                url=address,
            )
        ],
    )


class ChatAgent(AgentExecutor):
    """Streams a long reply; new input cuts it off and gets answered."""

    @property
    def supports_live_input(self) -> bool:
        """Accepts client input while a reply streams."""
        return True

    async def execute(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        """Replies to the message, and to anything sent while it talks."""
        task = context.current_task
        if task is None and context.message is not None:
            task = new_task_from_user_message(context.message)
            await event_queue.enqueue_event(task)
        if task is None:
            return
        updater = TaskUpdater(event_queue, task.id, task.context_id)
        await updater.start_work()
        text = context.get_user_input()
        while True:
            if text.strip().lower() == 'bye':
                await updater.complete(
                    updater.new_agent_message([Part(text='Bye!')])
                )
                return
            reply_id = str(uuid.uuid4())
            progress = {'sent': 0, 'done': False}
            async with context.inputs.interrupt_on_input() as interrupt:
                await self.stream_reply(text, updater, reply_id, progress)
            if not interrupt.interrupted:
                break
            # Mark a partially streamed cut-off reply finished without emitting
            # a duplicate last_chunk, an invalid append=True on an unseen ID,
            # or an empty Artifact.parts list.
            if progress['sent'] and not progress['done']:
                await updater.add_artifact(
                    [Part(text=' [interrupted]')],
                    artifact_id=reply_id,
                    append=True,
                    last_chunk=True,
                )
            # Answer the latest line; earlier ones typed meanwhile are stale.
            pending = context.inputs.pending()
            if not pending:
                break
            text = get_message_text(pending[-1].message)
        await updater.requires_input()

    async def stream_reply(
        self,
        text: str,
        updater: TaskUpdater,
        reply_id: str,
        progress: dict[str, int | bool],
    ) -> None:
        """Streams a canned reply as chunks of one artifact."""
        words = (
            f'You said "{text}". Let me think about that for a while, '
            'word by word, so that you have time to interrupt me.'
        ).split()
        for index, word in enumerate(words):
            is_last = index == len(words) - 1
            await updater.add_artifact(
                [Part(text=word + ' ')],
                artifact_id=reply_id,
                append=index > 0,
                last_chunk=is_last,
            )
            progress['sent'] = index + 1
            if is_last:
                progress['done'] = True
                return
            await asyncio.sleep(WORD_DELAY)

    async def cancel(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        """Cancels the chat."""
        updater = TaskUpdater(
            event_queue, context.task_id or '', context.context_id or ''
        )
        await updater.cancel()


async def serve(address: str) -> None:
    """Serves the agent over gRPC until stopped."""
    handler = DefaultRequestHandlerV2(
        agent_executor=ChatAgent(),
        task_store=InMemoryTaskStore(),
        agent_card=agent_card(address),
    )
    server = grpc.aio.server()
    a2a_pb2_grpc.add_A2AServiceServicer_to_server(GrpcHandler(handler), server)
    server.add_insecure_port(address)
    await server.start()
    print(f'Live chat agent listening on {address}')
    try:
        await server.wait_for_termination()
    finally:
        await server.stop(0)
        await handler.aclose()


def user_message(text: str) -> SendMessageRequest:
    """A request carrying `text` from the user."""
    return SendMessageRequest(
        message=Message(
            role=Role.ROLE_USER,
            message_id=str(uuid.uuid4()),
            parts=[Part(text=text)],
        )
    )


def read_stdin(loop: asyncio.AbstractEventLoop, lines: asyncio.Queue) -> None:
    """Reads lines in a thread, so typing never blocks the stream."""
    try:
        for line in sys.stdin:
            if line.strip():
                loop.call_soon_threadsafe(lines.put_nowait, line.strip())
        loop.call_soon_threadsafe(lines.put_nowait, None)
    except RuntimeError:
        pass  # The chat ended and the event loop is closed.


async def send_lines(session: LiveSession, lines: asyncio.Queue) -> None:
    """Sends each line typed, including while the agent replies."""
    while (line := await lines.get()) is not None:
        await session.send(user_message(line))
    # EOF (Ctrl+D): close the session so an INPUT_REQUIRED task does not hang.
    await session.close()


def show(response: StreamResponse) -> None:
    """Prints what the agent sent."""
    if response.HasField('artifact_update'):
        update = response.artifact_update
        for part in update.artifact.parts:
            print(part.text, end='', flush=True)
        if update.last_chunk:
            print()
    elif response.HasField('status_update'):
        status = response.status_update.status
        if status.HasField('message'):
            text = get_message_text(status.message)
            if text:
                print(f'agent: {text}')
        if status.state == TaskState.TASK_STATE_INPUT_REQUIRED:
            print('> ', end='', flush=True)
    elif response.HasField('message'):
        text = get_message_text(response.message)
        if text:
            print(f'agent: {text}')
    elif response.HasField('error'):
        print(f'[declined: {response.error.code} {response.error.message}]')


async def chat(address: str) -> None:
    """Chats with the agent at `address` from the terminal."""
    client = ClientFactory(
        ClientConfig(
            grpc_channel_factory=grpc.aio.insecure_channel,
            supported_protocol_bindings=[TransportProtocol.GRPC],
        )
    ).create(agent_card(address))
    lines: asyncio.Queue[str | None] = asyncio.Queue()
    threading.Thread(
        target=read_stdin,
        args=(asyncio.get_running_loop(), lines),
        daemon=True,
    ).start()
    print('> ', end='', flush=True)
    first = await lines.get()
    try:
        if first is not None:
            async with await client.send_live_message(
                user_message(first)
            ) as session:
                sender = asyncio.create_task(send_lines(session, lines))
                try:
                    async for response in session:
                        show(response)
                finally:
                    sender.cancel()
                    results = await asyncio.gather(
                        sender, return_exceptions=True
                    )
                    for result in results:
                        if isinstance(result, Exception):
                            print(f'[send failed: {result}]')
    finally:
        await client.close()


def main() -> None:
    """Runs the agent or the client."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=['serve', 'chat'])
    parser.add_argument('--address', default=ADDRESS)
    args = parser.parse_args()
    asyncio.run(
        serve(args.address) if args.mode == 'serve' else chat(args.address)
    )


if __name__ == '__main__':
    main()
