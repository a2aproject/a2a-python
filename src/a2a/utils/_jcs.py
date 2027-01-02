"""RFC 8785 JSON Canonicalization Scheme (JCS).

The Agent Card signature covers a canonical serialization of the card, so the
bytes produced here are the bytes that get signed. `json.dumps` cannot produce
them: it escapes non-ASCII by default, orders keys by code point rather than by
UTF-16 code unit, and formats numbers with `repr` rather than with the
ECMAScript `Number::toString` algorithm.

Number formatting follows ECMA-262 7.1.12.1 as amended by RFC 8785 section
3.2.2.3. That part of the algorithm is adapted from Anders Rundgren's reference
implementation, which is published under the Apache License 2.0:
https://github.com/cyberphone/json-canonicalization

Serialization is depth-limited. Nesting is attacker-controlled through
`AgentExtension.params`, which is a `google.protobuf.Struct` and so may nest
arbitrarily, and an unbounded recursive serializer turns that into a crash in
whatever process verifies the card.
"""

from __future__ import annotations

import json.encoder
import math
import operator
import re

from typing import Any


MAX_DEPTH = 128
"""Maximum object/array nesting accepted by `canonicalize`.

Deep enough that no plausible Agent Card reaches it, shallow enough that the
recursion cannot exhaust the interpreter stack.
"""

# JSON numbers are IEEE 754 double-precision floats (RFC 8785 section 3.2.2.3),
# so integers outside this range have no interoperable representation.
_SAFE_INT_MAX = 2**53 - 1
_SAFE_INT_MIN = -(2**53) + 1

# ECMA-262 7.1.12.1 steps 6 and 8: outside this exponent window a number is
# written in exponential notation, inside it the digits are written out in full.
_EXPONENT_EXPANSION_CEILING = 21
_EXPONENT_EXPANSION_FLOOR = -7
_EXPONENT_ZERO_PAD_FLOOR = -10

# RFC 8785 section 3.2.2.2 escapes the two mandatory characters (`"` and `\`)
# and C0 controls (U+0000..U+001F) while emitting every other character as
# literal UTF-8, matching stdlib `json.encoder.encode_basestring`.
_encode_str = json.encoder.encode_basestring
_encode_utf16_key = operator.methodcaller('encode', 'utf-16-be')
_SURROGATE_RE = re.compile(r'[\ud800-\udfff]')
_surrogate_search = _SURROGATE_RE.search
_isfinite = math.isfinite


class CanonicalizationError(ValueError):
    """Raised when a value has no RFC 8785 canonical form."""


def _check_depth(depth: int) -> None:
    if depth > MAX_DEPTH:
        raise CanonicalizationError(
            f'nesting exceeds the maximum depth of {MAX_DEPTH}'
        )


def _check_int(value: int) -> str:
    if value < _SAFE_INT_MIN or value > _SAFE_INT_MAX:
        raise CanonicalizationError(
            f'{value} is outside the range of integers a JSON number can '
            'represent exactly'
        )
    return str(value)


def _validate_string(value: str) -> str:
    if not value.isascii() and _surrogate_search(value) is not None:
        raise CanonicalizationError(
            'value contains text that is not valid Unicode'
        )
    return _encode_str(value)


def _sorted_keys(obj: dict[Any, Any]) -> list[str]:
    """Sorts a dict's keys by UTF-16 code unit, per RFC 8785 section 3.2.3.

    When every key is ASCII, code-point order and UTF-16 code-unit order are
    identical, so native `sorted(obj)` avoids per-key UTF-16 encoding.
    """
    try:
        if ''.join(obj).isascii():
            return sorted(obj)
    except TypeError as e:
        raise CanonicalizationError('object keys must be strings') from e

    try:
        return sorted(obj, key=_encode_utf16_key)
    except (AttributeError, TypeError) as e:
        raise CanonicalizationError('object keys must be strings') from e
    except UnicodeEncodeError as e:
        raise CanonicalizationError(
            'object key contains text that is not valid Unicode'
        ) from e


def _format_subclass_scalar(value: Any) -> str | None:
    """Formats a subclass of a JSON scalar type, or returns None."""
    if isinstance(value, bool):
        return 'true' if value else 'false'
    if isinstance(value, int):
        return _check_int(value)
    if isinstance(value, float):
        return _format_number(float(value))
    if isinstance(value, str):
        if _surrogate_search(value) is not None:
            raise CanonicalizationError(
                'value contains text that is not valid Unicode'
            )
        return _encode_str(value)
    return None


def canonicalize(obj: Any) -> str:
    """Serializes `obj` to its RFC 8785 canonical form.

    Args:
        obj: A JSON value: `None`, `bool`, `int`, `float`, `str`, or a list or
            dict of the same. Dict keys must be strings.

    Returns:
        The canonical serialization. The result is `str` rather than `bytes`
        for the caller's convenience; RFC 8785 defines the canonical form as
        the UTF-8 encoding of this string.

    Raises:
        CanonicalizationError: If `obj` contains a value with no canonical
            form, a non-string key, unpaired surrogates, or nesting deeper
            than `MAX_DEPTH`.
    """
    out: list[str] = []
    _write_value(obj, out, 1)
    return ''.join(out)


def _write_single_entry(
    mapping: dict[Any, Any], out: list[str], next_depth: int
) -> None:
    key = next(iter(mapping))
    if not isinstance(key, str):
        raise CanonicalizationError('object keys must be strings')
    if not key.isascii() and _surrogate_search(key) is not None:
        raise CanonicalizationError(
            'object key contains text that is not valid Unicode'
        )
    out.append('{' + _encode_str(key) + ':')
    _write_value(mapping[key], out, next_depth)
    out.append('}')


def _write_object(mapping: dict[Any, Any], out: list[str], depth: int) -> None:
    _check_depth(depth)
    count = len(mapping)
    if count == 0:
        out.append('{}')
        return
    next_depth = depth + 1
    if count == 1:
        _write_single_entry(mapping, out, next_depth)
        return

    keys = _sorted_keys(mapping)
    encode_str = _encode_str
    surrogate_search = _surrogate_search
    append = out.append
    prefix = '{'
    try:
        for key in keys:
            val = mapping[key]
            val_type = type(val)
            if val_type is str:
                if not val.isascii() and surrogate_search(val) is not None:
                    raise CanonicalizationError(
                        'value contains text that is not valid Unicode'
                    )
                append(f'{prefix}{encode_str(key)}:{encode_str(val)}')
            elif val_type is dict:
                append(prefix + encode_str(key) + ':')
                _write_object(val, out, next_depth)
            elif val_type is list:
                append(prefix + encode_str(key) + ':')
                _write_array(val, out, next_depth)
            elif val_type is int:
                append(f'{prefix}{encode_str(key)}:{_check_int(val)}')
            elif val_type is float:
                append(f'{prefix}{encode_str(key)}:{_format_number(val)}')
            else:
                append(prefix + encode_str(key) + ':')
                _write_value(val, out, next_depth)
            prefix = ','
    except TypeError as e:
        raise CanonicalizationError('object keys must be strings') from e
    append('}')


def _write_array(
    items: list[Any] | tuple[Any, ...], out: list[str], depth: int
) -> None:
    _check_depth(depth)
    if not items:
        out.append('[]')
        return
    next_depth = depth + 1
    encode_str = _encode_str
    surrogate_search = _surrogate_search
    format_float = _format_number
    check_int = _check_int
    append = out.append
    append('[')
    prefix = ''
    for element in items:
        el_type = type(element)
        if el_type is str:
            if not element.isascii() and surrogate_search(element) is not None:
                raise CanonicalizationError(
                    'value contains text that is not valid Unicode'
                )
            append(prefix + encode_str(element))
        elif el_type is float:
            append(prefix + format_float(element))
        elif el_type is int:
            append(prefix + check_int(element))
        elif el_type is dict:
            if prefix:
                append(prefix)
            _write_object(element, out, next_depth)
        elif el_type is list:
            if prefix:
                append(prefix)
            _write_array(element, out, next_depth)
        else:
            if prefix:
                append(prefix)
            _write_value(element, out, next_depth)
        prefix = ','
    append(']')


def _write_value(obj: Any, out: list[str], depth: int) -> None:
    """Appends the canonical form of `obj` to `out`.

    `depth` is the number of open containers on the path to `obj`, the
    outermost at 1. Only containers carry a depth worth checking; a scalar's
    depth is never read.
    """
    val_type = type(obj)
    if val_type is str:
        out.append(_validate_string(obj))
    elif val_type is dict:
        _write_object(obj, out, depth)
    elif val_type is list:
        _write_array(obj, out, depth)
    elif val_type is int:
        out.append(_check_int(obj))
    elif val_type is bool or obj is None or val_type is float:
        out.append(_format_builtin_scalar(obj))
    elif val_type is tuple:
        _write_array(obj, out, depth)
    else:
        _write_other(obj, out, depth)


def _write_other(obj: Any, out: list[str], depth: int) -> None:
    scalar = _format_subclass_scalar(obj)
    if scalar is not None:
        out.append(scalar)
        return
    if isinstance(obj, dict):
        _check_depth(depth)
        _write_object(dict(obj), out, depth)
    elif isinstance(obj, (list, tuple)):
        _check_depth(depth)
        _write_array(list(obj), out, depth)
    else:
        raise CanonicalizationError(
            f'{type(obj).__name__} has no JSON representation'
        )


def _format_builtin_scalar(obj: Any) -> str:
    if obj is None:
        return 'null'
    if isinstance(obj, bool):
        return 'true' if obj else 'false'
    return _format_number(obj)


def _quote(value: str) -> str:
    """Returns the canonical form of a JSON string."""
    return _encode_str(value)


def _format_number(value: float) -> str:
    """Formats a float per ECMA-262 7.1.12.1, as RFC 8785 section 3.2.2.3 requires."""
    if not _isfinite(value):
        raise CanonicalizationError(f'{value} is not a JSON number')

    # Covers -0.0, which ECMAScript renders as "0".
    if value == 0.0:
        return '0'

    neg = value < 0.0
    magnitude = -value if neg else value

    # Adapted from the reference implementation; see the module docstring.
    # Outside [1e-4, 1e16) Python uses scientific notation; inside it `str`
    # already emits plain decimal digits, differing only on a trailing `.0`.
    stringified = str(magnitude)
    separator = stringified.find('e')
    if separator == -1:
        if stringified.endswith('.0'):
            stringified = stringified[:-2]
        return '-' + stringified if neg else stringified

    exponent_value = int(stringified[separator + 1 :])
    if 0 < exponent_value < _EXPONENT_EXPANSION_CEILING:
        # Values up to 1e21 are written out in full rather than in exponential
        # notation.
        digits = stringified[:separator].replace('.', '')
        result = digits + '0' * (exponent_value - len(digits) + 1)
    elif _EXPONENT_EXPANSION_FLOOR < exponent_value < 0:
        # Values down to 1e-6 are written as 0.000... rather than exponentially.
        digits = stringified[:separator].replace('.', '')
        result = '0.' + '0' * (-exponent_value - 1) + digits
    elif _EXPONENT_EXPANSION_FLOOR >= exponent_value > _EXPONENT_ZERO_PAD_FLOOR:
        # Python pads single-digit negative exponents (`e-07`); ECMAScript does not.
        result = stringified[: separator + 2] + stringified[separator + 3 :]
    else:
        result = stringified

    return '-' + result if neg else result
