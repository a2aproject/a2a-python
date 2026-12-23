# a2a-sdk-langchain

[A2A protocol](https://a2a-protocol.org/) integration for LangChain and
LangGraph, built on [`a2a-sdk`](https://github.com/a2aproject/a2a-python).

Under development and not yet published. Requires Python 3.11+.

## Serve an agent over A2A

`to_a2a` wraps a LangGraph graph or any LangChain Runnable in an A2A server
(a Starlette app):

```python
import uvicorn

from a2a_sdk_langchain import to_a2a

app = to_a2a(graph, url='http://localhost:8000', description='Books trips')
uvicorn.run(app, port=8000)
```

A graph must have a `messages` state key. Conversations are kept per A2A
`contextId`. LLM tokens are not streamed unless you pass
`config=A2AServerConfig(stream_tokens=True)`.

A plain chain sees the earlier turns only if its prompt takes a list of
messages (e.g. `MessagesPlaceholder('history')`). A chain with a single text
variable like `{question}` gets only the latest message, which suits
single-turn tasks such as summarizing or search.

## Call a remote A2A agent

`A2ARemoteAgentNode` calls a remote A2A agent from a LangGraph node (over
JSON-RPC or HTTP+JSON):

```python
from langgraph.graph import START, StateGraph

from a2a_sdk_langchain import A2ARemoteAgentNode, RemoteAgentState

travel = A2ARemoteAgentNode('https://travel.example.com', name='travel')
graph = StateGraph(RemoteAgentState)
graph.add_node('travel', travel)
graph.add_edge(START, 'travel')
```

Use or extend `RemoteAgentState` for the graph state. The node sends the latest
user message, appends the reply as an `AIMessage`, and stores `a2a_context_ids`
and `a2a_error` per `name` (defaulting to the URL's host, port, and path).
Remote `INPUT_REQUIRED` states become local `interrupt()` calls, progress and
reply chunks stream via `custom` and `messages`, and aborting or timing out
cancels the remote task.

Pass `A2AClientConfig` to configure `httpx_client`, `timeout` (default 600 s),
`streaming`, `signature_verifier`, or `interceptors`.

## Samples

See [`samples/echo/`](samples/echo/README.md) for an interactive echo sample
using `to_a2a` and `A2ARemoteAgentNode`:

```bash
uv run --group sample-echo python -m samples.echo.main
```
