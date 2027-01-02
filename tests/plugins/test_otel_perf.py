"""Differential and boundary tests for OpenTelemetry plugin optimizations."""

from urllib.parse import urlparse

import pytest

from a2a.client.client import ClientCallContext
from a2a.plugins import (
    ClientRequest,
    ClientResponse,
    ServerRequest,
    ServerResponse,
)
from a2a.plugins.otel import (
    OpenTelemetryPlugin,
    _semconv,
    plugin as otel_plugin,
)
from a2a.server.context import ServerCallContext
from a2a.types.a2a_pb2 import (
    AgentCapabilities,
    AgentCard,
    AgentInterface,
    GetTaskRequest,
    Message,
    Part,
    Role,
    SendMessageRequest,
    Task,
    TaskState,
    TaskStatus,
)
from a2a.utils.errors import TaskNotFoundError
from opentelemetry import baggage, context as otel_context, propagate, trace
from opentelemetry.propagators.textmap import DefaultSetter, Getter
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)
from opentelemetry.sdk.trace.sampling import ALWAYS_OFF
from opentelemetry.trace import SpanKind


@pytest.fixture(autouse=True)
def restore_legacy_tracing(monkeypatch):
    """Constructing the plugin turns legacy tracing off for the process."""
    monkeypatch.setattr(
        otel_plugin.legacy_telemetry,
        'otel_enabled',
        otel_plugin.legacy_telemetry.otel_enabled,
    )


_CARD = AgentCard(
    name='Perf Test Agent',
    description='Verifies OTel plugin behavior.',
    version='1.0',
    capabilities=AgentCapabilities(streaming=True),
)
_INTERFACE = AgentInterface(
    url='https://remote.example.com:9000/a2a',
    protocol_binding='JSONRPC',
    protocol_version='1.0',
    tenant='billing',
)
_TRACE_ID = 0x4BF92F3577B34DA6A3CE929D0E0E4736
_PARENT_SPAN_ID = 0x00F067AA0BA902B7
_TRACEPARENT = f'00-{_TRACE_ID:032x}-{_PARENT_SPAN_ID:016x}-01'


class _CountingGrpcContext:
    """Minimal gRPC context stub counting invocation_metadata calls."""

    def __init__(self, metadata_factory) -> None:
        self._factory = metadata_factory
        self.calls = 0

    def invocation_metadata(self):
        self.calls += 1
        return self._factory()


def _reference_host_port(url: str) -> tuple[str | None, int | None]:
    if not url:
        return None, None
    try:
        parsed = urlparse(url if '//' in url else f'//{url}')
        port = parsed.port
    except ValueError:
        return None, None
    return parsed.hostname, port


@pytest.mark.parametrize(
    'url',
    [
        '',
        'http://remote:9000',
        'https://remote.example.com',
        'https://remote.example.com/a2a',
        'https://REMOTE.EXAMPLE.COM:8443/a/b//c?x=1#frag',
        'http://remote:',
        'http://remote:0',
        'http://remote:65535',
        'http://remote:65536',
        'http://remote:-1',
        'http://remote:invalid',
        'http://remote:0080',
        'http://remote:000000',
        'http://remote:0000001',
        'http://remote:' + '0' * 5000 + '80',
        'http://[::1]:8080/a2a',
        'http://[::1]',
        'http://user:pass@remote:9000/a2a',
        'user@remote:9000',
        'localhost:50051',
        'LOCALHOST:50051',
        'ipv4:10.0.0.1:50051',
        '//remote:9000',
        '//remote/a://b',
        'http://127.0.0.1:8080',
        'http://sub-1.example.com.',
        'http://foo_bar:9000',
        'http://remote:9000/路径',
        'http://remote?a=1',
        'http://remote#frag',
        'http://remote :9000',
        'http://remote\t:9000',
        'http://remote:9000\n',
        'http://remote:9000:9001',
        'foo/bar',
        'foo?bar=1',
        'foo#bar',
        ':8080',
        'ws://agent.internal:8080/rpc',
        'wss://agent.internal/rpc',
        'HTTP://Agent.Example:443/',
    ],
)
def test_host_port_matches_urlparse(url: str) -> None:
    assert _semconv.host_port(url) == _reference_host_port(url)


def test_semconv_method_and_task_state_tables() -> None:
    service = __import__(
        'a2a.types.a2a_pb2', fromlist=['DESCRIPTOR']
    ).DESCRIPTOR.services_by_name['A2AService']
    for method in service.methods:
        snake = otel_plugin._semconv._pascal_to_snake(method.name)
        assert _semconv.get_method_name(snake) == method.name

    assert _semconv.get_method_name('subscribe') == 'SubscribeToTask'
    assert (
        _semconv.get_method_name('send_message_streaming')
        == 'SendStreamingMessage'
    )
    assert _semconv.get_method_name('custom_rpc') == 'custom_rpc'

    for val in TaskState.DESCRIPTOR.values:
        expected = (
            None if val.number == TaskState.TASK_STATE_UNSPECIFIED else val.name
        )
        assert _semconv.task_state_name(val.number) == expected
    assert _semconv.task_state_name(-1) is None
    assert _semconv.task_state_name(99999) is None


@pytest.mark.asyncio
async def test_grpc_invocation_metadata_read_once_and_handles_edge_cases() -> (
    None
):
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    plugin = OpenTelemetryPlugin(provider)

    # Duplicate key where trailing entry is invalid UTF-8 must not clobber
    # the earlier valid string, matching the former dict-populating carrier.
    metadata = (
        ('a2a-version', b'0.3'),
        ('A2A-Version', '1.0'),
        ('a2a-version', b'\xff\xfe'),
        ('trace-bin', b'\x80\x81\x82'),
        ('TraceParent', _TRACEPARENT.encode()),
        ('tracestate', b'vendor=abc'),
        ('baggage', 'user=alice'),
    )
    grpc_context = _CountingGrpcContext(lambda: metadata)
    context = ServerCallContext(
        state={'grpc_context': grpc_context}, tenant='acme'
    )
    request = ServerRequest(
        'send_message',
        SendMessageRequest(
            message=Message(
                role=Role.ROLE_USER,
                message_id='m-1',
                task_id='t-1',
                context_id='c-1',
                parts=[Part(text='hi')],
            )
        ),
        context,
        agent_card=_CARD,
    )

    await plugin.before_handler_run(request)
    await plugin.after_handler_run(
        ServerResponse(
            'send_message',
            Task(
                id='t-1',
                context_id='c-1',
                status=TaskStatus(state=TaskState.TASK_STATE_COMPLETED),
            ),
            request.context,
            is_final=True,
        )
    )

    assert grpc_context.calls == 1
    (span,) = exporter.get_finished_spans()
    assert span.context.trace_id == _TRACE_ID
    assert span.parent.span_id == _PARENT_SPAN_ID
    assert span.attributes[_semconv.A2A_PROTOCOL_VERSION] == '1.0'


@pytest.mark.asyncio
async def test_grpc_one_shot_generator_metadata_preserves_version() -> None:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    plugin = OpenTelemetryPlugin(provider)

    metadata_items = [
        ('traceparent', _TRACEPARENT),
        ('a2a-version', '1.0'),
    ]
    grpc_context = _CountingGrpcContext(lambda: (x for x in metadata_items))
    context = ServerCallContext(state={'grpc_context': grpc_context})
    request = ServerRequest('get_task', GetTaskRequest(id='t-1'), context)

    await plugin.before_handler_run(request)
    await plugin.after_handler_run(
        ServerResponse('get_task', None, request.context, is_final=True)
    )

    assert grpc_context.calls == 1
    (span,) = exporter.get_finished_spans()
    assert span.context.trace_id == _TRACE_ID
    assert span.attributes[_semconv.A2A_PROTOCOL_VERSION] == '1.0'


@pytest.mark.asyncio
async def test_custom_propagator_works_with_grpc_metadata_getter() -> None:
    class CustomGetterCheckPropagator:
        def extract(
            self,
            carrier,
            context=None,
            getter: Getter = propagate.get_global_textmap(),
        ):
            assert 'x-custom-trace' in getter.keys(carrier)
            val = getter.get(carrier, 'x-custom-trace')
            assert val == ['tok-99']
            return context

        def inject(self, carrier, context=None, setter=DefaultSetter()) -> None:
            pass

        @property
        def fields(self) -> set[str]:
            return {'x-custom-trace'}

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    plugin = OpenTelemetryPlugin(provider)
    grpc_context = _CountingGrpcContext(
        lambda: (('X-Custom-Trace', b'tok-99'),)
    )
    request = ServerRequest(
        'get_task',
        GetTaskRequest(id='t-1'),
        ServerCallContext(state={'grpc_context': grpc_context}),
    )

    previous = propagate.get_global_textmap()
    propagate.set_global_textmap(CustomGetterCheckPropagator())
    try:
        await plugin.before_handler_run(request)
        await plugin.after_handler_run(
            ServerResponse('get_task', None, request.context, is_final=True)
        )
    finally:
        propagate.set_global_textmap(previous)

    assert grpc_context.calls == 1


def test_call_state_slots_and_unique_value_compat() -> None:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    span = provider.get_tracer('test').start_span('op')

    state = otel_plugin._CallState(span)
    assert not hasattr(state, '__dict__')
    assert state.task_id is otel_plugin._UNSET
    assert state.context_id is otel_plugin._UNSET
    assert state.task_state is otel_plugin._UNSET

    state.task_id = otel_plugin._merge_unique(state.task_id, '')
    assert state.task_id is otel_plugin._UNSET
    state.task_id = otel_plugin._merge_unique(state.task_id, 't-1')
    state.task_id = otel_plugin._merge_unique(state.task_id, 't-1')
    assert state.task_id == 't-1'
    state.task_id = otel_plugin._merge_unique(state.task_id, 't-2')
    assert state.task_id is otel_plugin._AMBIGUOUS
    state.end()
    (finished,) = exporter.get_finished_spans()
    assert _semconv.A2A_TASK_ID not in finished.attributes

    # Retained _UniqueValue compatibility.
    uv = otel_plugin._UniqueValue()
    assert not hasattr(uv, '__dict__')
    assert uv.get() is None
    uv.add('')
    assert uv.get() is None
    uv.add('a')
    uv.add('a')
    assert uv.get() == 'a'
    uv.add('b')
    assert uv.get() is None


@pytest.mark.asyncio
async def test_context_activation_and_restoration_on_error() -> None:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    plugin = OpenTelemetryPlugin(provider)

    outer = provider.get_tracer('outer').start_span('outer')
    outer_token = trace.set_span_in_context(outer)
    otel_context.attach(outer_token)
    try:
        ctx = ClientCallContext()
        req = ClientRequest('get_task', GetTaskRequest(id='t-1'), _CARD, ctx)
        await plugin.before_client_request(req)
        created_span = req.context.state[otel_plugin._SPAN_KEY].span

        observed: list[object] = []

        async def failing_call():
            observed.append(trace.get_current_span())
            raise TaskNotFoundError('missing')

        with pytest.raises(TaskNotFoundError):
            await plugin.wrap_client_call(req, failing_call)

        assert observed == [created_span]
        assert trace.get_current_span() is outer

        await plugin.after_client_request(
            ClientResponse(
                'get_task',
                None,
                req.context,
                is_final=True,
                error=TaskNotFoundError('missing'),
            )
        )
    finally:
        otel_context.detach(outer_token)
        outer.end()


@pytest.mark.asyncio
async def test_noop_and_unsampled_spans_preserve_propagation_and_state() -> (
    None
):
    for provider in (
        trace.NoOpTracerProvider(),
        TracerProvider(sampler=ALWAYS_OFF),
    ):
        plugin = OpenTelemetryPlugin(provider)
        ctx = ClientCallContext(service_parameters={'x-api-key': 'k'})
        req = ClientRequest(
            'get_task',
            GetTaskRequest(id='t-1'),
            _CARD,
            ctx,
            interface=_INTERFACE,
        )
        await plugin.before_client_request(req)
        assert otel_plugin._SPAN_KEY in req.context.state
        assert req.context.service_parameters is not None
        assert req.context.service_parameters['x-api-key'] == 'k'

        seen_span = None

        async def call():
            nonlocal seen_span
            seen_span = trace.get_current_span()
            return 'ok'

        assert await plugin.wrap_client_call(req, call) == 'ok'
        assert seen_span is req.context.state[otel_plugin._SPAN_KEY].span
        await plugin.after_client_request(
            ClientResponse(
                'get_task',
                Task(
                    id='t-1',
                    context_id='c-1',
                    status=TaskStatus(state=TaskState.TASK_STATE_COMPLETED),
                ),
                req.context,
                is_final=True,
            )
        )
        assert otel_plugin._SPAN_KEY not in req.context.state


def test_transport_kind_detection_variants() -> None:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer('transport')

    s1 = tracer.start_span(
        'grpc1', kind=SpanKind.SERVER, attributes={'rpc.system.name': 'grpc'}
    )
    s2 = tracer.start_span(
        'grpc2', kind=SpanKind.SERVER, attributes={'rpc.system': 'grpc'}
    )
    s3 = tracer.start_span(
        'http1',
        kind=SpanKind.SERVER,
        attributes={'http.request.method': 'POST'},
    )
    s4 = tracer.start_span(
        'http2', kind=SpanKind.SERVER, attributes={'http.method': 'POST'}
    )
    s5 = tracer.start_span('other', kind=SpanKind.SERVER)
    try:
        assert otel_plugin._transport_kind(s1) == 'grpc'
        assert otel_plugin._transport_kind(s2) == 'grpc'
        assert otel_plugin._transport_kind(s3) == 'http'
        assert otel_plugin._transport_kind(s4) == 'http'
        assert otel_plugin._transport_kind(s5) is None
    finally:
        for s in (s1, s2, s3, s4, s5):
            s.end()


@pytest.mark.asyncio
async def test_baggage_propagation_unaffected_in_noop_mode() -> None:
    plugin = OpenTelemetryPlugin(trace.NoOpTracerProvider())
    ctx = ClientCallContext()
    req = ClientRequest('get_task', GetTaskRequest(id='t-1'), _CARD, ctx)
    token = otel_context.attach(baggage.set_baggage('tenant', 'acme'))
    try:
        await plugin.before_client_request(req)
    finally:
        otel_context.detach(token)
    assert req.context.service_parameters is not None
    assert req.context.service_parameters.get('baggage') == 'tenant=acme'
