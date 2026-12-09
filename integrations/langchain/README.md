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
