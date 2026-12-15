"""The agent card: what callers' LLMs read to decide when to call the agent.

LangChain agents have no description field, so `description` is always
required. `name` is required unless the agent has its own.
"""

from __future__ import annotations

import json

from typing import TYPE_CHECKING, Any

import pytest

from google.protobuf import json_format
from langchain_core.runnables import RunnableLambda
from langgraph.graph import END, START, MessagesState, StateGraph
from starlette.testclient import TestClient

from a2a.types import AgentCard
from a2a_sdk_langchain import to_a2a
from tests.conftest import AGENT_URL, build_echo_graph


if TYPE_CHECKING:
    from pathlib import Path


def served_card(app: Any) -> dict[str, Any]:
    with TestClient(app) as client:
        return client.get('/.well-known/agent-card.json').json()


def unnamed_graph() -> Any:
    return (
        StateGraph(MessagesState)  # ty: ignore[invalid-argument-type]
        .add_node('n', lambda state: {})
        .add_edge(START, 'n')
        .add_edge('n', END)
        .compile()
    )


def test_description_is_required() -> None:
    with pytest.raises(ValueError, match='description'):
        to_a2a(build_echo_graph(), url=AGENT_URL)


def test_named_graph_needs_only_a_description() -> None:
    app = to_a2a(build_echo_graph(), url=AGENT_URL, description='Echoes text')

    card = served_card(app)

    assert card['name'] == 'echo'
    assert card['description'] == 'Echoes text'


def test_generated_card_matches_the_doc() -> None:
    app = to_a2a(build_echo_graph(), url=AGENT_URL, description='Echoes text')

    card = served_card(app)

    assert card['version'] == '1.0.0'
    assert card['defaultInputModes'] == ['text/plain']
    assert card['defaultOutputModes'] == ['text/plain']
    assert len(card['skills']) == 1
    assert 'securitySchemes' not in card
    assert {i['url'] for i in card['supportedInterfaces']} == {
        f'{AGENT_URL}/a2a/jsonrpc',
        f'{AGENT_URL}/a2a/rest',
    }


def test_graph_with_the_default_name_needs_a_name() -> None:
    with pytest.raises(ValueError, match='needs a name'):
        to_a2a(unnamed_graph(), url=AGENT_URL, description='d')


def test_plain_runnable_needs_a_name() -> None:
    with pytest.raises(ValueError, match='needs a name'):
        to_a2a(RunnableLambda(lambda _: 'x'), url=AGENT_URL, description='d')


def test_run_name_counts_as_the_runnables_name() -> None:
    chain = RunnableLambda(lambda _: 'x').with_config(run_name='summarizer')

    card = served_card(to_a2a(chain, url=AGENT_URL, description='Summarizes'))

    assert card['name'] == 'summarizer'


def test_name_argument_wins_over_the_agents_own_name() -> None:
    app = to_a2a(
        build_echo_graph(), url=AGENT_URL, name='parrot', description='d'
    )

    assert served_card(app)['name'] == 'parrot'


def test_full_agent_card_needs_neither() -> None:
    card = AgentCard(name='custom', description='A hand-written card')

    app = to_a2a(RunnableLambda(lambda _: 'x'), url=AGENT_URL, agent_card=card)

    assert served_card(app)['name'] == 'custom'
    assert served_card(app)['description'] == 'A hand-written card'


def test_agent_card_with_name_or_description_is_rejected() -> None:
    card = AgentCard(name='custom', description='A hand-written card')

    with pytest.raises(ValueError, match='not both'):
        to_a2a(build_echo_graph(), url=AGENT_URL, agent_card=card, name='x')
    with pytest.raises(ValueError, match='not both'):
        to_a2a(
            build_echo_graph(), url=AGENT_URL, agent_card=card, description='x'
        )


def test_agent_card_from_a_json_file(tmp_path: Path) -> None:
    card = AgentCard(name='from_file', description='Loaded from disk')
    path = tmp_path / 'agent-card.json'
    path.write_text(json_format.MessageToJson(card))

    app = to_a2a(build_echo_graph(), url=AGENT_URL, agent_card=path)

    served = served_card(app)
    assert served['name'] == 'from_file'
    assert served['description'] == 'Loaded from disk'


def test_agent_card_file_in_v0_3_format(tmp_path: Path) -> None:
    path = tmp_path / 'agent-card.json'
    path.write_text(
        json.dumps(
            {
                'name': 'legacy',
                'description': 'A v0.3 card',
                'url': f'{AGENT_URL}/a2a/jsonrpc',
                'version': '1.0.0',
                'capabilities': {},
                'defaultInputModes': ['text/plain'],
                'defaultOutputModes': ['text/plain'],
                'skills': [],
            }
        )
    )

    app = to_a2a(build_echo_graph(), url=AGENT_URL, agent_card=str(path))

    served = served_card(app)
    assert served['name'] == 'legacy'
    assert served['supportedInterfaces'][0]['url'] == f'{AGENT_URL}/a2a/jsonrpc'


def test_agent_card_file_that_is_not_a_card_is_rejected(
    tmp_path: Path,
) -> None:
    path = tmp_path / 'agent-card.json'
    path.write_text('["not", "a", "card"]')

    with pytest.raises(ValueError, match='not a valid agent card'):
        to_a2a(build_echo_graph(), url=AGENT_URL, agent_card=path)
