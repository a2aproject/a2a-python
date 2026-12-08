import pytest

from a2a.server.context import ServerCallContext, apply_request_tenant
from a2a.utils.errors import InvalidParamsError


@pytest.mark.parametrize(
    ('builder_tenant', 'request_tenant', 'expected'),
    [
        ('', '', ''),
        ('', 'requested', 'requested'),
        ('caller', '', 'caller'),
        ('caller', 'caller', 'caller'),
    ],
)
def test_apply_request_tenant(
    builder_tenant: str, request_tenant: str, expected: str
) -> None:
    context = ServerCallContext(tenant=builder_tenant)

    apply_request_tenant(context, request_tenant)

    assert context.tenant == expected


def test_apply_request_tenant_rejects_mismatch() -> None:
    context = ServerCallContext(tenant='caller')

    with pytest.raises(InvalidParamsError):
        apply_request_tenant(context, 'other')

    assert context.tenant == 'caller'
