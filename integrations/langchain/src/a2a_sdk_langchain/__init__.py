"""A2A protocol integration for LangChain and LangGraph.

`to_a2a(runnable, url=...)` serves a LangGraph graph or any LangChain
Runnable as an A2A agent. `A2ARemoteAgentNode(card_url)` calls a remote
A2A agent from a LangGraph graph.
"""

from a2a_sdk_langchain.client import (
    A2AClientConfig,
    A2ARemoteAgentNode,
    RemoteAgentState,
)
from a2a_sdk_langchain.server import (
    A2AServerConfig,
    RunnableNotSupportedError,
    to_a2a,
)


__all__ = [
    'A2AClientConfig',
    'A2ARemoteAgentNode',
    'A2AServerConfig',
    'RemoteAgentState',
    'RunnableNotSupportedError',
    'to_a2a',
]
