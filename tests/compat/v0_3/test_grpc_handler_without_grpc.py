"""`a2a.compat.v0_3.grpc_handler` must name the `grpc` extra when gRPC is missing.

`a2a.server.request_handlers.grpc_handler` and the v0.3 gRPC transport raise an
`ImportError` that names `a2a-sdk[grpc]`. This test blocks the real `grpc`
package so the v0.3 handler is checked the same way.
"""

import subprocess
import sys
import textwrap


_SCRIPT = textwrap.dedent(
    """
    import importlib.abc
    import sys

    BLOCKED = ('grpc',)

    class _Blocker(importlib.abc.MetaPathFinder):
        def find_spec(self, name, path=None, target=None):
            if name.split('.')[0] in BLOCKED:
                raise ModuleNotFoundError(f'No module named {name!r}')
            return None

    for name in list(sys.modules):
        if name.split('.')[0] in BLOCKED:
            del sys.modules[name]
    sys.meta_path.insert(0, _Blocker())

    try:
        import a2a.compat.v0_3.grpc_handler
    except ImportError as e:
        assert 'a2a-sdk[grpc]' in str(e), repr(e)
    else:
        raise AssertionError('a2a.compat.v0_3.grpc_handler imported')
    """
)


def test_compat_grpc_handler_import_without_grpc_extra() -> None:
    result = subprocess.run(
        [sys.executable, '-c', _SCRIPT],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
