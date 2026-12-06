import pytest

from a2a.server.agent_execution.agent_executor import AgentExecutor
from a2a.server.cluster import TaskEventStream
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.tasks import DatabaseTaskStore, InMemoryTaskStore

from .conftest import (
    InMemoryTaskEventStream,
    make_context,
    streaming_agent_card,
)


class NoopExecutor(AgentExecutor):
    async def execute(self, context, event_queue) -> None:  # noqa: ANN001
        pass

    async def cancel(self, context, event_queue) -> None:  # noqa: ANN001
        pass


def make_handler(event_stream: TaskEventStream | None = None):
    return DefaultRequestHandler(
        agent_executor=NoopExecutor(),
        task_store=InMemoryTaskStore(),
        agent_card=streaming_agent_card(),
        event_stream=event_stream,
    )


def test_store_kept_as_is() -> None:
    store = InMemoryTaskStore()
    handler = DefaultRequestHandler(
        agent_executor=NoopExecutor(),
        task_store=store,
        agent_card=streaming_agent_card(),
    )
    assert handler.task_store is store


def test_default_handler_has_no_stream() -> None:
    # No stream supplied: single-process mode, the handler holds no event stream.
    handler = make_handler()
    assert handler._event_stream is None  # noqa: SLF001


def test_explicit_stream_is_stored() -> None:
    stream = InMemoryTaskEventStream()
    handler = make_handler(event_stream=stream)
    assert handler._event_stream is stream  # noqa: SLF001


def test_stream_is_threaded_to_registry() -> None:
    stream = InMemoryTaskEventStream()
    handler = make_handler(event_stream=stream)
    assert handler._active_task_registry._event_stream is stream  # noqa: SLF001


def test_positional_args_accept_event_stream() -> None:
    stream = InMemoryTaskEventStream()
    handler = DefaultRequestHandler(
        NoopExecutor(),
        InMemoryTaskStore(),
        streaming_agent_card(),
        event_stream=stream,
    )
    assert handler._event_stream is stream  # noqa: SLF001


@pytest.mark.asyncio
async def test_active_task_receives_stream_from_registry() -> None:
    stream = InMemoryTaskEventStream()
    handler = make_handler(event_stream=stream)
    context = make_context()

    active_task = await handler._active_task_registry.get_or_create(  # noqa: SLF001
        'task-1',
        call_context=context,
        create_task_if_missing=True,
        initial_message=None,
    )
    try:
        assert active_task._event_stream is stream  # noqa: SLF001
    finally:
        await handler.aclose()


@pytest.mark.asyncio
async def test_none_event_stream_propagates_none_to_active_task() -> None:
    # When no stream is passed, the ActiveTask receives None and uses only its
    # in-process queues (single-process behaviour).
    handler = make_handler(event_stream=None)
    context = make_context()
    active_task = await handler._active_task_registry.get_or_create(  # noqa: SLF001
        'task-1',
        call_context=context,
        create_task_if_missing=True,
        initial_message=None,
    )
    try:
        assert active_task._event_stream is None  # noqa: SLF001
    finally:
        await handler.aclose()


def test_inmemory_store_without_stream_does_not_warn(recwarn) -> None:  # noqa: ANN001
    store = InMemoryTaskStore()
    handler = DefaultRequestHandler(
        NoopExecutor(),
        store,
        streaming_agent_card(),
        event_stream=None,
    )
    assert handler.task_store is store
    assert handler._event_stream is None  # noqa: SLF001
    assert not [w for w in recwarn if issubclass(w.category, UserWarning)]


@pytest.mark.asyncio
async def test_database_store_without_stream_does_not_warn(recwarn) -> None:  # noqa: ANN001
    sa_asyncio = pytest.importorskip('sqlalchemy.ext.asyncio')
    engine = sa_asyncio.create_async_engine('sqlite+aiosqlite:///:memory:')
    try:
        store = DatabaseTaskStore(engine=engine)
        handler = DefaultRequestHandler(
            NoopExecutor(),
            store,
            streaming_agent_card(),
            event_stream=None,
        )
        assert handler.task_store is store
        assert handler._event_stream is None  # noqa: SLF001
        assert not [w for w in recwarn if issubclass(w.category, UserWarning)]
    finally:
        await engine.dispose()


def test_inmemory_store_with_stream_does_not_warn(recwarn) -> None:  # noqa: ANN001
    store = InMemoryTaskStore()
    stream = InMemoryTaskEventStream()
    handler = DefaultRequestHandler(
        NoopExecutor(),
        store,
        streaming_agent_card(),
        event_stream=stream,
    )
    assert handler.task_store is store
    assert handler._event_stream is stream  # noqa: SLF001
    assert not [w for w in recwarn if issubclass(w.category, UserWarning)]
