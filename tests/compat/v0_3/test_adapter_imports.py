"""The v0.3 adapters must be importable on their own.

`a2a.server.routes` imports both adapters, and the adapters use helpers from
`a2a.server.routes.common`. If an adapter imports `a2a.server.routes.common`
at module scope, importing the adapter before anything else in
`a2a.server.routes` fails with a circular-import `ImportError`. Each import
runs in a fresh interpreter, because inside the test session the routes
package is usually already imported.
"""

import subprocess
import sys

import pytest


@pytest.mark.parametrize(
    'module',
    [
        'a2a.compat.v0_3.jsonrpc_adapter',
        'a2a.compat.v0_3.rest_adapter',
    ],
)
def test_adapter_imports_first(module: str) -> None:
    result = subprocess.run(
        [sys.executable, '-c', f'import {module}'],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
