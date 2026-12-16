"""Header rules in both directions (ADR-114 §5).

To the upstream the guard sends only headers it builds itself: ``host`` and
``user-agent`` (fixed), ``content-type`` / ``accept`` (from the allow-list,
checked), ``content-length`` (of the re-serialised body) and, where the
binding names a credential, ``authorization`` — returned as an
``AuthHeader`` whose value is never part of a repr, a log or an error.

From the sealed side, headers that carry a credential or claim a client
identity are **refused**, not dropped: the sealed side has no business
sending them, and a silent drop would hide a manipulated tool. The one
exception is the fixed placeholder token the sealed container is given for
tools that always send ``Authorization``; it is accepted and dropped.

From the upstream, only ``content-type``, ``content-length``,
``transfer-encoding: chunked`` and ``cache-control`` come back. A redirect
is refused; a 401/403 body is replaced, because an upstream may echo the
credential it was sent.
"""
from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field

from app.egress_proxy import codes
from app.egress_proxy.binding import PLACEHOLDER_TOKEN, AuthHeader, Credential
from app.egress_proxy.request_hygiene import Refusal

USER_AGENT = "mc-egress-guard/1"

REQUEST_HEADER_ALLOW = frozenset({"content-type", "accept"})
RESPONSE_HEADER_ALLOW = frozenset({"content-type", "content-length", "transfer-encoding", "cache-control"})

# Refused from the sealed side (the request is answered 400).
REQUEST_HEADER_REFUSE = frozenset({
    "proxy-authorization", "cookie", "forwarded", "x-real-ip", "x-client-ip",
    "true-client-ip", "x-api-key", "api-key", "x-auth-token", "x-mc-token", "x-forwarded",
})
REQUEST_HEADER_REFUSE_PREFIXES = ("x-forwarded-",)

TOKEN_RE = re.compile(r"[!#$%&'*+.^_`|~0-9a-z-]{1,64}")
VALUE_RE = re.compile(r"[\x20-\x7e]{0,1024}")
MEDIA_TYPE_JSON_RE = re.compile(r"application/json(\s*;\s*charset=(utf-8|UTF-8))?")
CONTENT_LENGTH_RE = re.compile(r"[0-9]{1,15}")
MAX_ACCEPT_LENGTH = 128


def normalise_request_headers(headers: Sequence[tuple[str, str]]) -> list[tuple[str, str]]:
    """Lower-case names; refuse names that are not tokens and values with
    control or non-ASCII characters."""
    if not isinstance(headers, (list, tuple)):
        raise Refusal(codes.HEADER_INVALID)
    out: list[tuple[str, str]] = []
    for item in headers:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            raise Refusal(codes.HEADER_INVALID)
        name, value = item
        if not isinstance(name, str) or not isinstance(value, str):
            raise Refusal(codes.HEADER_INVALID)
        lname = name.lower()
        if not TOKEN_RE.fullmatch(lname) or not VALUE_RE.fullmatch(value):
            raise Refusal(codes.HEADER_INVALID)
        out.append((lname, value))
    return out


def check_request_headers(headers: Sequence[tuple[str, str]]) -> dict[str, str]:
    """Normalised headers → the allow-listed ones the guard may use.

    Refuses credential and identity headers; drops everything else that is
    not on the allow-list (``host``, ``connection``, ``user-agent``, …).
    """
    kept: dict[str, str] = {}
    auth = [v for n, v in headers if n == "authorization"]
    if len(auth) > 1:
        raise Refusal(codes.HEADER_INVALID)
    if auth and auth[0] != f"Bearer {PLACEHOLDER_TOKEN}":
        raise Refusal(codes.CLIENT_CREDENTIAL_REFUSED)
    for name, value in headers:
        if name in REQUEST_HEADER_REFUSE or name.startswith(REQUEST_HEADER_REFUSE_PREFIXES):
            raise Refusal(codes.HEADER_REFUSED)
        if name in REQUEST_HEADER_ALLOW:
            if name in kept:
                raise Refusal(codes.HEADER_INVALID)
            if name == "accept" and len(value) > MAX_ACCEPT_LENGTH:
                raise Refusal(codes.HEADER_INVALID)
            kept[name] = value.strip()
    return kept


def is_json_content_type(value: str | None) -> bool:
    return value is not None and bool(MEDIA_TYPE_JSON_RE.fullmatch(value))


def upstream_request_headers(
    *, host: str, kept: dict[str, str], body: bytes, has_body_rule: bool
) -> list[tuple[str, str]]:
    """The non-secret headers of the upstream request, in a fixed order."""
    out = [("host", host), ("user-agent", USER_AGENT)]
    if "accept" in kept:
        out.append(("accept", kept["accept"]))
    if has_body_rule:
        out.append(("content-type", "application/json"))
        out.append(("content-length", str(len(body))))
    return out


def auth_header(credential: Credential | None) -> AuthHeader | None:
    return None if credential is None else AuthHeader(credential)


@dataclass(frozen=True)
class ResponsePlan:
    """What the guard sends back for an upstream answer.

    ``replace_body`` set → send it instead of the upstream body (and read no
    more of it). ``reason`` is the audit code for the completion line.
    """

    status: int
    headers: list[tuple[str, str]] = field(default_factory=list)
    replace_body: bytes | None = None
    reason: str = codes.OK


def _fixed(status: int, reason: str, *, with_status: bool = False) -> ResponsePlan:
    body = codes.error_body(reason, status if with_status else None)
    return ResponsePlan(
        status=status,
        headers=[("content-type", "application/json"), ("content-length", str(len(body)))],
        replace_body=body,
        reason=reason,
    )


def filter_response(status: int, headers: Sequence[tuple[str, str]]) -> ResponsePlan:
    """Upstream status + headers → what the sealed side gets.

    Only 2xx bodies pass. Every other answer keeps its status but gets a
    fixed body (code + status): an upstream error page may echo request
    headers, and the request carried the injected credential.
    """
    if not isinstance(status, int) or isinstance(status, bool) or status < 200 or status > 599:
        return _fixed(502, codes.UPSTREAM_PROTOCOL)
    if 300 <= status < 400:
        return _fixed(502, codes.REDIRECT_REFUSED)
    if status == 401:
        return _fixed(status, codes.UPSTREAM_AUTH_FAILED, with_status=True)
    if status == 403:
        return _fixed(status, codes.UPSTREAM_FORBIDDEN, with_status=True)
    if status >= 400:
        return _fixed(status, codes.UPSTREAM_ERROR, with_status=True)
    if not isinstance(headers, (list, tuple)):
        return _fixed(502, codes.UPSTREAM_PROTOCOL)
    kept: list[tuple[str, str]] = []
    for item in headers:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            return _fixed(502, codes.UPSTREAM_PROTOCOL)
        name, value = item
        if not isinstance(name, str) or not isinstance(value, str):
            return _fixed(502, codes.UPSTREAM_PROTOCOL)
        lname = name.lower()
        if lname not in RESPONSE_HEADER_ALLOW:
            continue
        if not VALUE_RE.fullmatch(value):
            return _fixed(502, codes.UPSTREAM_PROTOCOL)
        if lname == "transfer-encoding" and value.lower() != "chunked":
            return _fixed(502, codes.UPSTREAM_PROTOCOL)
        if lname == "content-length" and not CONTENT_LENGTH_RE.fullmatch(value):
            return _fixed(502, codes.UPSTREAM_PROTOCOL)
        if any(n == lname for n, _ in kept):
            return _fixed(502, codes.UPSTREAM_PROTOCOL)
        kept.append((lname, value))
    names = {n for n, _ in kept}
    if {"content-length", "transfer-encoding"} <= names:
        return _fixed(502, codes.UPSTREAM_PROTOCOL)
    return ResponsePlan(status=status, headers=kept)
