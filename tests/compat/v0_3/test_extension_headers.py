import pytest

from a2a.compat.v0_3.extension_headers import (
    LEGACY_HTTP_EXTENSION_HEADER,
    add_legacy_extension_header,
)
from a2a.extensions.common import HTTP_EXTENSION_HEADER


def test_legacy_header_constant_value():
    assert LEGACY_HTTP_EXTENSION_HEADER == 'X-A2A-Extensions'


def test_mirrors_spec_header_under_legacy_name():
    params = {HTTP_EXTENSION_HEADER: 'foo,bar'}

    add_legacy_extension_header(params)

    assert params == {
        HTTP_EXTENSION_HEADER: 'foo,bar',
        LEGACY_HTTP_EXTENSION_HEADER: 'foo,bar',
    }


def test_no_op_when_spec_header_absent():
    params = {'Other': 'value'}

    add_legacy_extension_header(params)

    assert params == {'Other': 'value'}


def test_does_not_overwrite_existing_legacy_header():
    params = {
        HTTP_EXTENSION_HEADER: 'spec',
        LEGACY_HTTP_EXTENSION_HEADER: 'legacy-original',
    }

    add_legacy_extension_header(params)

    assert params == {
        HTTP_EXTENSION_HEADER: 'spec',
        LEGACY_HTTP_EXTENSION_HEADER: 'legacy-original',
    }


@pytest.mark.parametrize(
    'spec_key',
    ['a2a-extensions', 'A2A-EXTENSIONS', 'A2a-Extensions'],
)
def test_mirrors_spec_header_case_insensitively(spec_key: str):
    params = {spec_key: 'foo,bar'}

    add_legacy_extension_header(params)

    assert params == {
        spec_key: 'foo,bar',
        LEGACY_HTTP_EXTENSION_HEADER: 'foo,bar',
    }


def test_merges_multiple_spec_header_casings():
    params = {
        'a2a-extensions': 'ext-b, ext-a',
        'A2A-EXTENSIONS': 'ext-c',
        HTTP_EXTENSION_HEADER: 'ext-a,ext-d',
        'Other': 'value',
    }

    add_legacy_extension_header(params)

    assert params == {
        'a2a-extensions': 'ext-b, ext-a',
        'A2A-EXTENSIONS': 'ext-c',
        HTTP_EXTENSION_HEADER: 'ext-a,ext-d',
        LEGACY_HTTP_EXTENSION_HEADER: 'ext-b,ext-a,ext-c,ext-d',
        'Other': 'value',
    }


@pytest.mark.parametrize('spec_key', [HTTP_EXTENSION_HEADER, 'a2a-extensions'])
@pytest.mark.parametrize(
    'legacy_key',
    ['x-a2a-extensions', 'X-A2A-EXTENSIONS', 'X-A2a-Extensions'],
)
def test_does_not_duplicate_existing_legacy_header_case_variant(
    spec_key: str, legacy_key: str
):
    params = {
        spec_key: 'spec-ext',
        legacy_key: 'legacy-original',
    }

    add_legacy_extension_header(params)

    assert params == {
        spec_key: 'spec-ext',
        legacy_key: 'legacy-original',
    }


def test_preserves_empty_spec_header_value():
    params = {'a2a-extensions': '   '}

    add_legacy_extension_header(params)

    assert params == {
        'a2a-extensions': '   ',
        LEGACY_HTTP_EXTENSION_HEADER: '',
    }
