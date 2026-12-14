"""Strict JSON: the parse the guard trusts, and the one serialisation it sends.

Two parsers that disagree about one byte string are a smuggling channel: the
guard checks one reading, the upstream acts on another. So the guard parses
strictly and never forwards the client's bytes — it forwards
``dumps_canonical()`` of the object it checked (ADR-114 §5).

Refused:
- bytes that are not UTF-8, and a byte-order mark;
- a duplicate key in any object at any depth (Python's ``json`` keeps the
  last one silently, other parsers keep the first);
- ``NaN``, ``Infinity``, ``-Infinity`` and numbers that overflow to infinity
  (``1e999``);
- integers longer than ``MAX_INT_DIGITS`` digits;
- nesting deeper than ``max_depth`` (checked on the bytes before parsing, so
  deep input cannot exhaust the parser's recursion);
- strings with lone surrogates (``"\\ud800"``), which have no UTF-8 form.
"""
from __future__ import annotations

import json
import math
from typing import Any

from app.egress_proxy import codes

DEFAULT_MAX_DEPTH = 64
MAX_INT_DIGITS = 32


class StrictJsonError(ValueError):
    """Refused JSON. ``code`` is one of the fixed reason codes."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise StrictJsonError(codes.BODY_DUPLICATE_KEY)
        out[key] = value
    return out


def _refuse_constant(_name: str) -> Any:
    raise StrictJsonError(codes.BODY_INVALID_JSON)


def _finite_float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise StrictJsonError(codes.BODY_INVALID_JSON)
    return value


def _bounded_int(text: str) -> int:
    if len(text.lstrip("-")) > MAX_INT_DIGITS:
        raise StrictJsonError(codes.BODY_INVALID_JSON)
    return int(text)


def _max_depth(text: str) -> int:
    """Deepest ``[``/``{`` nesting outside strings. Linear, no recursion."""
    depth = deepest = 0
    in_string = escaped = False
    for ch in text:
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
        elif ch == '"':
            in_string = True
        elif ch in "[{":
            depth += 1
            if depth > deepest:
                deepest = depth
        elif ch in "]}":
            depth -= 1
    return deepest


def _check_strings(value: Any) -> None:
    """Every key and string must have a UTF-8 form (no lone surrogates)."""
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            try:
                item.encode("utf-8")
            except UnicodeEncodeError:
                raise StrictJsonError(codes.BODY_INVALID_JSON) from None
        elif isinstance(item, dict):
            stack.extend(item.keys())
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)


def loads_strict(data: bytes, *, max_depth: int = DEFAULT_MAX_DEPTH) -> Any:
    """Parse ``data`` or raise ``StrictJsonError`` with a fixed code."""
    if data.startswith(b"\xef\xbb\xbf"):
        raise StrictJsonError(codes.BODY_INVALID_JSON)
    try:
        text = data.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        raise StrictJsonError(codes.BODY_INVALID_JSON) from None
    if _max_depth(text) > max_depth:
        raise StrictJsonError(codes.BODY_TOO_DEEP)
    try:
        value = json.loads(
            text,
            object_pairs_hook=_no_duplicates,
            parse_constant=_refuse_constant,
            parse_float=_finite_float,
            parse_int=_bounded_int,
        )
    except StrictJsonError:
        raise
    except (ValueError, RecursionError):
        raise StrictJsonError(codes.BODY_INVALID_JSON) from None
    _check_strings(value)
    return value


def dumps_canonical(value: Any) -> bytes:
    """The one serialisation the guard forwards: compact, UTF-8, finite."""
    return json.dumps(
        value, ensure_ascii=False, allow_nan=False, separators=(",", ":")
    ).encode("utf-8")
