"""A2A protocol integration for LangChain and LangGraph.

`to_a2a(runnable, url=...)` serves a LangGraph graph or any LangChain
Runnable as an A2A agent.
"""

from a2a_sdk_langchain.server import (
    A2AServerConfig,
    RunnableNotSupportedError,
    to_a2a,
)


__all__ = ['A2AServerConfig', 'RunnableNotSupportedError', 'to_a2a']
