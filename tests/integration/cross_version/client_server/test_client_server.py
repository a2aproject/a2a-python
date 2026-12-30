import os
import shutil
import signal
import socket
import subprocess
import sys
import time

from collections.abc import Iterator
from contextlib import ExitStack
from pathlib import Path

import httpx
import pytest


# Use --isolated to not to pull project .venv.
LEGACY_ENV_FLAGS = ['--no-project', '--isolated']
CLIENT_03_DEPS = ['--with', 'a2a-sdk[grpc]==0.3.24', *LEGACY_ENV_FLAGS]


def wait_for_server(
    proc: subprocess.Popen[str],
    name: str,
    port_file: Path,
    timeout: float = 5.0,
) -> int:
    deadline = time.monotonic() + timeout
    with httpx.Client(trust_env=False, timeout=0.25) as client:
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                pytest.fail(
                    f'{name} exited with code {proc.returncode} during startup'
                )
            if port_file.is_file():
                port = int(port_file.read_text(encoding='utf-8'))
                try:
                    response = client.get(
                        f'http://127.0.0.1:{port}/jsonrpc/.well-known/agent-card.json'
                    )
                except httpx.TransportError:
                    pass
                else:
                    response.raise_for_status()
                    assert response.json()['name'] == name
                    return port
            time.sleep(0.1)
    pytest.fail(f'{name} did not serve its agent card within {timeout} seconds')


def get_env(script: str) -> dict[str, str]:
    new_env = os.environ.copy()
    new_env['PYTHONUNBUFFERED'] = '1'
    if '_1_0.py' in script:
        new_env['PYTHONPATH'] = (
            os.path.abspath('src') + ':' + new_env.get('PYTHONPATH', '')
        )
    return new_env


def finalize_process(
    proc: subprocess.Popen,
    name: str,
    expected_return_code=None,
    timeout: float = 5.0,
):
    failure = False
    if expected_return_code is not None:
        try:
            print(f'Waiting for process {name} to finish...')
            if proc.wait(timeout=timeout) != expected_return_code:
                print(
                    f'Process {name} returned code {proc.returncode}, expected {expected_return_code}'
                )
                failure = True
        except subprocess.TimeoutExpired:
            print(f'Process {name} timed out after {timeout} seconds')
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            failure = True
    else:
        if proc.poll() is None:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        else:
            print(f'Process {name} already terminated!')
            failure = True

    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)

    print(f'Process {name} finished with code {proc.wait()}')

    stdout_text, stderr_text = proc.communicate(timeout=3.0)

    print('-' * 80)
    print(f'Process {name} STDOUT:\n{stdout_text}')
    print('-' * 80)
    print(f'Process {name} STDERR:\n{stderr_text}')
    print('-' * 80)
    if failure:
        pytest.fail(f'Process {name} failed.')


@pytest.fixture(scope='session')
def running_servers(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[tuple[str, dict[str, int]]]:
    uv_path = shutil.which('uv')
    if uv_path is None:
        pytest.fail("Could not find 'uv' executable")

    port_dir = tmp_path_factory.mktemp('cross_version')
    with ExitStack() as cleanup:
        pending = {}
        for script, name, deps in (
            (
                'server_1_0.py',
                'Server 1.0',
                ['--with', 'uvicorn', '--with', 'fastapi', '--with', 'grpcio'],
            ),
            (
                'server_0_3.py',
                'Server 0.3',
                [
                    '--with',
                    'a2a-sdk[grpc,http-server]==0.3.24',
                    '--with',
                    'uvicorn',
                    '--with',
                    'fastapi',
                    *LEGACY_ENV_FLAGS,
                ],
            ),
        ):
            port_file = port_dir / f'{script}.port'
            proc = subprocess.Popen(
                [
                    uv_path,
                    'run',
                    *deps,
                    'python',
                    f'tests/integration/cross_version/client_server/{script}',
                    '--port-file',
                    str(port_file),
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=get_env(script),
                text=True,
                start_new_session=True,
            )
            cleanup.callback(finalize_process, proc, script)
            pending[script] = (proc, name, port_file)

        ports = {
            script: wait_for_server(proc, name, port_file)
            for script, (proc, name, port_file) in pending.items()
        }
        yield uv_path, ports


def test_restart_on_explicit_http_port(tmp_path: Path) -> None:
    script = 'server_1_0.py'
    port = 0
    for attempt in range(2):
        port_file = tmp_path / f'{attempt}.port'
        proc = subprocess.Popen(
            [
                sys.executable,
                str(Path(__file__).with_name(script)),
                '--http-port',
                str(port),
                '--port-file',
                str(port_file),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=get_env(script),
            text=True,
            start_new_session=True,
        )
        try:
            actual_port = wait_for_server(proc, 'Server 1.0', port_file)
            if port:
                assert actual_port == port
                return
            port = actual_port
            # Read through EOF so the server actively closes this connection.
            with socket.create_connection(
                ('127.0.0.1', port), timeout=5
            ) as conn:
                conn.sendall(
                    b'GET /jsonrpc/.well-known/agent-card.json HTTP/1.1\r\n'
                    b'Host: localhost\r\nConnection: close\r\n\r\n'
                )
                with conn.makefile('rb') as response:
                    assert response.read().startswith(b'HTTP/1.1 200')
        finally:
            finalize_process(proc, script)


@pytest.mark.timeout(15)
@pytest.mark.parametrize(
    'server_script, client_script, client_deps, protocols',
    [
        # Run 0.3 Server <-> 0.3 Client
        (
            'server_0_3.py',
            'client_0_3.py',
            CLIENT_03_DEPS,
            ['grpc', 'jsonrpc', 'rest'],
        ),
        # Run 1.0 Server <-> 0.3 Client
        (
            'server_1_0.py',
            'client_0_3.py',
            CLIENT_03_DEPS,
            ['grpc', 'jsonrpc', 'rest'],
        ),
        # Run 1.0 Server <-> 1.0 Client
        (
            'server_1_0.py',
            'client_1_0.py',
            [],
            ['grpc', 'jsonrpc', 'rest'],
        ),
        # Run 0.3 Server <-> 1.0 Client
        (
            'server_0_3.py',
            'client_1_0.py',
            [],
            ['grpc', 'jsonrpc', 'rest'],
        ),
    ],
)
def test_cross_version(
    running_servers, server_script, client_script, client_deps, protocols
):
    uv_path, ports = running_servers
    http_port = ports[server_script]

    card_url = f'http://127.0.0.1:{http_port}/jsonrpc/'
    client_cmd = (
        [uv_path, 'run']
        + client_deps
        + [
            'python',
            f'tests/integration/cross_version/client_server/{client_script}',
            '--url',
            card_url,
            '--protocols',
        ]
        + protocols
    )

    client_result = subprocess.Popen(
        client_cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=get_env(client_script),
        text=True,
        start_new_session=True,
    )
    finalize_process(client_result, client_script, 0)
