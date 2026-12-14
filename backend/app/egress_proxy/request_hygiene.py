"""Request hygiene: what is refused before any rule is matched.

Every check here refuses (400) and never repairs: a request that needs
normalising to match a rule is not a request the guard forwards (ADR-114 §5).

**The canonical form, decided once.** A target is origin-form
(``/seg/seg?query``), at most ``MAX_TARGET_LENGTH`` characters. The path
consists of non-empty segments of the unreserved characters
``A-Z a-z 0-9 - . _ ~`` only, and no segment is ``.`` or ``..``. There is no
percent-encoding in a path at all — any ``%`` is refused, which covers
``%2e%2e``, ``%2f``, double encoding (``%252f``) and overlong UTF-8
(``%c0%ae``) without decoding anything. A path in this form has exactly one
reading, so the path the guard matched is the path the upstream sees.

The query is ``name=value`` pairs joined by ``&``: names are literal
``[a-z][a-z0-9_]*``, values are percent-decoded once (strictly: valid
escapes, valid UTF-8, no control characters) and re-encoded by the guard. A
``+`` is refused (form decoding would read it as a space, a plain decoder as
a plus), as are empty pairs, a name without ``=``, empty values and a
repeated name.
"""
from __future__ import annotations

import re
from collections.abc import Sequence
from urllib.parse import quote

from app.egress_proxy import codes

MAX_TARGET_LENGTH = 2048
MAX_SEGMENTS = 32
MAX_QUERY_PARAMS = 16
MAX_QUERY_VALUE_LENGTH = 256

METHOD_RE = re.compile(r"[A-Z]{1,16}")
SEGMENT_RE = re.compile(r"[A-Za-z0-9._~-]+")
QUERY_NAME_RE = re.compile(r"[a-z][a-z0-9_]{0,63}")
QUERY_VALUE_RAW_RE = re.compile(r"(?:[A-Za-z0-9._~\-!$'()*,;:@/?]|%[0-9A-Fa-f]{2})+")


class Refusal(Exception):
    """A request refused with a fixed reason code."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def check_method(method: str) -> None:
    if not isinstance(method, str) or not METHOD_RE.fullmatch(method):
        raise Refusal(codes.METHOD_INVALID)
    if method == "CONNECT":
        raise Refusal(codes.CONNECT_REFUSED)


def check_framing(headers: Sequence[tuple[str, str]], body: bytes) -> None:
    """Message framing and protocol switches (names already lower-case)."""
    lengths = [v for n, v in headers if n == "content-length"]
    encodings = [v for n, v in headers if n == "transfer-encoding"]
    if any(n == "upgrade" for n, _ in headers):
        raise Refusal(codes.UPGRADE_REFUSED)
    if any(n == "expect" for n, _ in headers):
        raise Refusal(codes.EXPECT_REFUSED)
    if lengths and encodings:
        raise Refusal(codes.FRAMING_INVALID)
    if len(lengths) > 1 or len(encodings) > 1:
        raise Refusal(codes.FRAMING_INVALID)
    if lengths:
        value = lengths[0]
        if not value.isascii() or not value.isdigit() or len(value) > 12 or int(value) != len(body):
            raise Refusal(codes.FRAMING_INVALID)
    if encodings and encodings[0].lower() != "chunked":
        raise Refusal(codes.FRAMING_INVALID)


def split_target(target: str) -> tuple[tuple[str, ...], str | None]:
    """Origin-form target → (path segments, raw query or None)."""
    if not isinstance(target, str) or not target.startswith("/"):
        raise Refusal(codes.TARGET_NOT_ORIGIN_FORM)
    if len(target) > MAX_TARGET_LENGTH:
        raise Refusal(codes.TARGET_TOO_LONG)
    path, sep, query = target.partition("?")
    if "%" in path:
        raise Refusal(codes.PATH_ENCODED)
    segments = tuple(path[1:].split("/"))
    if len(segments) > MAX_SEGMENTS:
        raise Refusal(codes.PATH_INVALID)
    for seg in segments:
        if seg in (".", ".."):
            raise Refusal(codes.PATH_TRAVERSAL)
    for seg in segments:
        if seg == "":
            raise Refusal(codes.PATH_EMPTY_SEGMENT)
        if not SEGMENT_RE.fullmatch(seg):
            raise Refusal(codes.PATH_INVALID)
    return segments, (query if sep else None)


def _decode_value(raw: str) -> str:
    if not QUERY_VALUE_RAW_RE.fullmatch(raw):
        raise Refusal(codes.QUERY_INVALID)
    out = bytearray()
    i = 0
    while i < len(raw):
        ch = raw[i]
        if ch == "%":
            out.append(int(raw[i + 1:i + 3], 16))
            i += 3
        else:
            out.append(ord(ch))
            i += 1
    try:
        value = out.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        raise Refusal(codes.QUERY_INVALID) from None
    if len(value) > MAX_QUERY_VALUE_LENGTH or any(ord(c) < 0x20 or 0x7F <= ord(c) <= 0x9F for c in value):
        raise Refusal(codes.QUERY_INVALID)
    return value


def parse_query(raw: str) -> list[tuple[str, str]]:
    """Raw query string → decoded (name, value) pairs, in order."""
    if raw == "":
        raise Refusal(codes.QUERY_INVALID)
    pairs: list[tuple[str, str]] = []
    seen: set[str] = set()
    for part in raw.split("&"):
        name, sep, value = part.partition("=")
        if not sep or not QUERY_NAME_RE.fullmatch(name) or value == "":
            raise Refusal(codes.QUERY_INVALID)
        if name in seen:
            raise Refusal(codes.QUERY_INVALID)
        seen.add(name)
        pairs.append((name, _decode_value(value)))
    if len(pairs) > MAX_QUERY_PARAMS:
        raise Refusal(codes.QUERY_INVALID)
    return pairs


def encode_query(pairs: Sequence[tuple[str, str]]) -> str:
    """The query the guard sends: its own encoding of the checked pairs."""
    return "&".join(f"{name}={quote(value, safe='')}" for name, value in pairs)
