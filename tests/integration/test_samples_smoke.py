"""End-to-end smoke test for `samples/hello_world_agent.py` and `samples/cli.py`.

Boots the sample agent as a subprocess on free ports, then runs the sample CLI
against it once per supported transport, asserting the expected greeting reply
flows through.
"""

from __future__ import annotations

import asyncio
import socket
import sys

from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import pytest_asyncio

from a2a.client import ClientConfig, create_client
from a2a.helpers import new_text_message
from a2a.types import Role, SendMessageRequest
from a2a.utils._httpx_compat import (
    REQUEST_ERROR,
    httpx_lib,
)
from samples.cli import _handle_stream


pytestmark = pytest.mark.httpx2


if TYPE_CHECKING:
    from collections.abc import AsyncGenerator


REPO_ROOT = Path(__file__).resolve().parents[2]
SAMPLES_DIR = REPO_ROOT / 'samples'
AGENT_SCRIPT = SAMPLES_DIR / 'hello_world_agent.py'
CLI_SCRIPT = SAMPLES_DIR / 'cli.py'

STARTUP_TIMEOUT_S = 30.0
CLI_TIMEOUT_S = 30.0
EXPECTED_REPLY = 'Hello World! Nice to meet you!'


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


async def _wait_for_agent_card(url: str) -> None:
    deadline = asyncio.get_running_loop().time() + STARTUP_TIMEOUT_S
    async with httpx_lib.AsyncClient(timeout=2.0) as client:
        while asyncio.get_running_loop().time() < deadline:
            try:
                response = await client.get(url)
                if response.status_code == 200:
                    return
            except REQUEST_ERROR:
                pass
            await asyncio.sleep(0.2)
    raise TimeoutError(f'Agent did not become ready at {url}')


@pytest_asyncio.fixture
async def running_sample_agent() -> AsyncGenerator[str, None]:
    """Start `hello_world_agent.py` as a subprocess on free ports."""
    host = '127.0.0.1'
    http_port = _free_port()
    grpc_port = _free_port()
    compat_grpc_port = _free_port()
    base_url = f'http://{host}:{http_port}'

    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        str(AGENT_SCRIPT),
        '--host',
        host,
        '--port',
        str(http_port),
        '--grpc-port',
        str(grpc_port),
        '--compat-grpc-port',
        str(compat_grpc_port),
        cwd=str(REPO_ROOT),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )

    try:
        await _wait_for_agent_card(f'{base_url}/.well-known/agent-card.json')
        yield base_url
    finally:
        if proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=10.0)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()


async def _run_cli(base_url: str, transport: str) -> str:
    """Run `cli.py --transport <transport>`, send `hello`, return combined output."""
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        str(CLI_SCRIPT),
        '--url',
        base_url,
        '--transport',
        transport,
        cwd=str(REPO_ROOT),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    try:
        stdout, _ = await asyncio.wait_for(
            proc.communicate(b'hello\n/quit\n'),
            timeout=CLI_TIMEOUT_S,
        )
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise
    output = stdout.decode('utf-8', errors='replace')
    assert proc.returncode == 0, (
        f'CLI exited with {proc.returncode} for transport {transport!r}.\n'
        f'Output:\n{output}'
    )
    return output


@pytest.mark.asyncio
@pytest.mark.parametrize('transport', ['JSONRPC', 'HTTP+JSON', 'GRPC'])
async def test_cli_against_sample_agent(
    running_sample_agent: str, transport: str
) -> None:
    """The CLI should successfully exchange a greeting over each transport."""
    output = await _run_cli(running_sample_agent, transport)

    assert 'TASK_STATE_COMPLETED' in output, output
    assert EXPECTED_REPLY in output, output


@pytest.mark.asyncio
async def test_cli_handles_non_streaming_task(
    running_sample_agent: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """A completed task snapshot contains the reply and ends the current task."""
    client = await create_client(
        running_sample_agent, client_config=ClientConfig(streaming=False)
    )
    try:
        request = SendMessageRequest(
            message=new_text_message('hello', role=Role.ROLE_USER)
        )
        next_task_id = await _handle_stream(client.send_message(request), None)
    finally:
        await client.close()

    assert EXPECTED_REPLY in capsys.readouterr().out
    assert next_task_id is None
