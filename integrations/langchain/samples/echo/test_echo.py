"""Smoke test for `samples/echo`."""

from __future__ import annotations

import httpx

from langchain_core.messages import HumanMessage
from tests.remote_agent import AGENT_URL, StreamingASGITransport, thread

from samples.echo.client import AGENT_NAME, create_client_graph
from samples.echo.server import POLITE_REPLY, create_app


async def test_echo_sample_round_trip_and_turn_count() -> None:
    app = create_app(AGENT_URL)
    async with httpx.AsyncClient(
        transport=StreamingASGITransport(app), base_url=AGENT_URL
    ) as http_client:
        graph = create_client_graph(AGENT_URL, http_client)

        first = await graph.ainvoke(
            {'messages': [HumanMessage(content='hello')]}, config=thread('1')
        )
        second = await graph.ainvoke(
            {'messages': [HumanMessage(content='again')]}, config=thread('1')
        )

    assert not first.get('a2a_error')
    assert not second.get('a2a_error')
    assert first['messages'][-1].text == 'echo: hello (turn 1)'
    assert second['messages'][-1].text == 'echo: again (turn 2)'
    assert (
        first['a2a_context_ids'][AGENT_NAME]
        == second['a2a_context_ids'][AGENT_NAME]
    )


async def test_echo_sample_rejects_profanity() -> None:
    app = create_app(AGENT_URL)
    async with httpx.AsyncClient(
        transport=StreamingASGITransport(app), base_url=AGENT_URL
    ) as http_client:
        graph = create_client_graph(AGENT_URL, http_client)
        result = await graph.ainvoke(
            {'messages': [HumanMessage(content='damn')]}, config=thread('1')
        )

    assert not result.get('a2a_error')
    assert result['messages'][-1].text == POLITE_REPLY
