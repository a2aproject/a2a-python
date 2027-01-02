import math
import random

from enum import IntEnum
from typing import Any, cast

import pytest

from a2a.helpers.proto_helpers import (
    _populate_value,
    get_data_parts,
    new_data_part,
)
from a2a.types.a2a_pb2 import Part
from google.protobuf import struct_pb2
from google.protobuf.json_format import MessageToDict, ParseDict, ParseError


class _SampleIntEnum(IntEnum):
    VALUE = 7


class _DictSubclass(dict):
    pass


class _ListSubclass(list):
    pass


def _random_json_value(rng: random.Random, depth: int = 0) -> object:
    choices: list[str] = ['none', 'bool', 'int', 'float', 'str']
    if depth < 4:
        choices.extend(['list', 'tuple', 'dict'])
    kind = rng.choice(choices)
    if kind == 'none':
        return None
    if kind == 'bool':
        return rng.choice([True, False])
    if kind == 'int':
        return rng.randint(-1000, 1000)
    if kind == 'float':
        return rng.choice([0.0, -0.0, 1.5, -42.25, 1e6])
    if kind == 'str':
        return rng.choice(['', 'hello', 'line\nbreak', 'unicode-\u00e9'])
    if kind in ('list', 'tuple'):
        items = [
            _random_json_value(rng, depth + 1) for _ in range(rng.randint(0, 4))
        ]
        return tuple(items) if kind == 'tuple' else items
    return {
        f'k{i}': _random_json_value(rng, depth + 1)
        for i in range(rng.randint(0, 5))
    }


def test_populate_value_matches_parse_dict_randomized() -> None:
    rng = random.Random(20270102)
    for _ in range(120):
        payload = _random_json_value(rng)
        expected = ParseDict(
            cast('dict[str, Any]', payload), struct_pb2.Value()
        )
        actual = struct_pb2.Value()
        _populate_value(payload, actual, 1)
        assert actual == expected
        assert actual.WhichOneof('kind') == expected.WhichOneof('kind')
        assert actual.SerializeToString() == expected.SerializeToString()


def test_new_data_part_and_get_data_parts_round_trip_randomized() -> None:
    rng = random.Random(20270102)
    parts: list[Part] = []
    for _ in range(80):
        payload = _random_json_value(rng)
        parts.append(new_data_part(payload))
        parts.append(Part(text='non-data'))

    expected = [
        MessageToDict(part.data) for part in parts if part.HasField('data')
    ]
    assert get_data_parts(parts) == expected


@pytest.mark.parametrize(
    ('payload', 'expected_kind'),
    [
        (None, 'null_value'),
        ({}, 'struct_value'),
        ([], 'list_value'),
        ((), 'list_value'),
        (_DictSubclass(), 'struct_value'),
        (_ListSubclass(), 'list_value'),
        (_SampleIntEnum.VALUE, 'number_value'),
        (True, 'bool_value'),
        (False, 'bool_value'),
        ('', 'string_value'),
        (0, 'number_value'),
    ],
)
def test_new_data_part_empty_and_subclass_semantics(
    payload: object, expected_kind: str
) -> None:
    part = new_data_part(payload)
    expected = ParseDict(cast('dict[str, Any]', payload), struct_pb2.Value())
    assert part.HasField('data')
    assert part.data == expected
    assert part.data.WhichOneof('kind') == expected_kind
    assert get_data_parts([part]) == [MessageToDict(expected)]


@pytest.mark.parametrize('container', ['list', 'dict'])
@pytest.mark.parametrize('leaf', [1, [], {}])
def test_new_data_part_recursion_depth_boundary(
    container: str, leaf: object
) -> None:
    # 49 nested containers around a scalar leaf reaches recursion depth 100
    # (allowed by ParseDict's default max_recursion_depth=100); 50 exceeds it.
    for depth, should_fail in [(49, False), (50, True)]:
        payload: object = leaf
        for _ in range(depth):
            payload = [payload] if container == 'list' else {'k': payload}

        val_actual = struct_pb2.Value()
        val_expected = struct_pb2.Value()
        if should_fail:
            with pytest.raises(ParseError, match='Message too deep'):
                ParseDict(cast('dict[str, Any]', payload), val_expected)
            with pytest.raises(ParseError, match='Message too deep'):
                _populate_value(payload, val_actual, 1)
            # Lists also verify end-to-end through new_data_part at depth 50.
            if container == 'list':
                with pytest.raises(ParseError, match='Message too deep'):
                    new_data_part(payload)
        else:
            ParseDict(cast('dict[str, Any]', payload), val_expected)
            _populate_value(payload, val_actual, 1)
            assert val_actual == val_expected


def test_new_data_part_self_referential_container_raises_parse_error() -> None:
    cyclic_list: list[object] = []
    cyclic_list.append(cyclic_list)
    with pytest.raises(ParseError, match='Message too deep'):
        new_data_part(cyclic_list)

    cyclic_dict: dict[str, object] = {}
    cyclic_dict['self'] = cyclic_dict
    with pytest.raises(ParseError, match='Message too deep'):
        new_data_part(cyclic_dict)


@pytest.mark.parametrize('bad_value', [b'bytes', {1, 2}, object()])
def test_new_data_part_unexpected_type_raises_parse_error(
    bad_value: object,
) -> None:
    with pytest.raises(ParseError, match='unexpected type'):
        new_data_part(bad_value)
    with pytest.raises(ParseError, match='unexpected type'):
        new_data_part({'nested': [bad_value]})


@pytest.mark.parametrize('bad_dict', [{1: 'a'}, {'nested': {1: 'a'}}])
def test_new_data_part_non_string_dict_key_raises_type_error(
    bad_dict: dict,
) -> None:
    with pytest.raises(TypeError):
        new_data_part(bad_dict)


def test_new_data_part_oversized_int_raises_overflow_error() -> None:
    with pytest.raises(OverflowError):
        new_data_part(10**400)


@pytest.mark.parametrize(
    ('bad_float', 'expected_label'),
    [
        (math.nan, 'NaN'),
        (math.inf, 'Infinity'),
        (-math.inf, 'Infinity'),
    ],
)
def test_get_data_parts_non_finite_float_raises_value_error(
    bad_float: float, expected_label: str
) -> None:
    part = new_data_part({'score': bad_float})
    with pytest.raises(ValueError, match=expected_label):
        get_data_parts([part])


def test_get_data_parts_unset_value_returns_none() -> None:
    part = Part(data=struct_pb2.Value())
    assert get_data_parts([part]) == [None]
