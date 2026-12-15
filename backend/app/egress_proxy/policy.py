"""``decide()``: one request in, one decision out — pure, no I/O.

The socket proxy (ADR-114 PR C) parses a request with a maintained HTTP
library, hands the parts to ``decide()`` together with the ``WorkloadPolicy``
its listener was created with, writes the decision line, and — only for an
``allow`` — sends ``decision.plan`` upstream: the guard's own request, built
from checked parts. The client's bytes are never forwarded.

Order of checks (the first failure decides):

1. method token, ``CONNECT``
2. header names/values, framing (``Content-Length`` vs ``Transfer-Encoding``),
   ``Upgrade``, ``Expect``
3. target: origin-form, length, path canonical form (``request_hygiene``)
4. upstream = first path segment (``mc`` | ``model``), or the guard's own
   ``/_egress/health``
5. header policy: credential and identity headers refused
6. rule match: exact path (``{name}`` = one segment), then method
7. query: allow-list of the rule, values decoded once and re-encoded
8. body: size limit of the upstream, presence, content type, body rule
"""
from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass, field

from app.egress_proxy import codes
from app.egress_proxy.binding import AuthHeader, WorkloadPolicy
from app.egress_proxy.body_filters import BODY_FILTERS, BodyRefused
from app.egress_proxy.headers import (
    auth_header,
    check_request_headers,
    is_json_content_type,
    normalise_request_headers,
    upstream_request_headers,
)
from app.egress_proxy.profile import UPSTREAMS, Rule
from app.egress_proxy.request_hygiene import (
    Refusal,
    check_framing,
    check_method,
    encode_query,
    parse_query,
    split_target,
)

HEALTH_PATH = "/_egress/health"
GUARD_SEGMENT = "_egress"

ALLOW = "allow"
REFUSE = "refuse"
LOCAL = "local"


@dataclass(frozen=True)
class Request:
    """A parsed request from the sealed side. Header names and values are
    ``str`` (latin-1 decoded by the caller); ``body`` is the full body after
    transfer decoding."""

    method: str
    target: str
    headers: Sequence[tuple[str, str]] = ()
    body: bytes = b""


@dataclass(frozen=True)
class ForwardPlan:
    """The upstream request the guard builds. ``headers`` holds no secret;
    ``auth`` (if any) is added when the request is written."""

    upstream: str
    target: str  # origin from the binding, e.g. http://backend:8000
    method: str
    path: str
    query: str  # re-encoded, without "?"; "" for none
    headers: list[tuple[str, str]]
    body: bytes
    stream: bool
    auth: AuthHeader | None = field(default=None, repr=True)

    @property
    def url(self) -> str:
        return self.target + self.path + (f"?{self.query}" if self.query else "")


@dataclass(frozen=True)
class Decision:
    decision: str  # allow | refuse | local
    status: int
    reason: str
    workload: str
    method: str  # for the audit line; "?" when the method token was invalid
    path: str  # request path without query (audit-capped later)
    upstream: str | None = None
    rule: str | None = None
    plan: ForwardPlan | None = None


def _audit_path(target: str) -> str:
    if not isinstance(target, str):
        return ""
    return target.split("?", 1)[0].split("#", 1)[0]


def _audit_method(method: object) -> str:
    """The method as the audit line may show it; ``?`` for anything odd."""
    m = method if isinstance(method, str) else ""
    return m if m.isascii() and m.isalpha() and len(m) <= 16 else "?"


def _refuse(code: str, workload: WorkloadPolicy, method: str, path: str,
            upstream: str | None = None, rule: str | None = None) -> Decision:
    return Decision(decision=REFUSE, status=codes.REFUSAL_STATUS[code], reason=code,
                    workload=workload.workload, method=method, path=path,
                    upstream=upstream, rule=rule)


def _match(rules: Sequence[Rule], segments: tuple[str, ...], method: str) -> tuple[Rule | None, str | None]:
    path_matches = [r for r in rules if r.matches_path(segments)]
    if not path_matches:
        return None, codes.ROUTE_DENIED
    for rule in path_matches:
        if rule.method == method:
            return rule, None
    return None, codes.METHOD_DENIED


def decide(request: Request, workload: WorkloadPolicy) -> Decision:
    """Never raises; every refusal carries a fixed code.

    An unexpected exception (a bug in the guard) is a refusal with
    ``egress_internal_error`` (500): fail closed, and the caller still writes
    the decision line. The exception text is not kept.
    """
    try:
        return _decide(request, workload)
    except Exception:  # noqa: BLE001 - fail closed on any bug, never forward
        return _refuse(codes.INTERNAL_ERROR, workload, _audit_method(request.method), _audit_path(request.target))


def _body_bytes(body: object) -> bytes:
    if isinstance(body, bytes):
        return body
    if isinstance(body, (bytearray, memoryview)):
        return bytes(body)
    raise Refusal(codes.FRAMING_INVALID)


def _decide(request: Request, workload: WorkloadPolicy) -> Decision:
    method = request.method if isinstance(request.method, str) else ""
    audit_method = _audit_method(method)
    path = _audit_path(request.target)
    upstream: str | None = None
    rule: Rule | None = None
    try:
        check_method(method)
        headers = normalise_request_headers(request.headers)
        body = _body_bytes(request.body)
        check_framing(headers, body)
        segments, raw_query = split_target(request.target)

        if segments[0] == GUARD_SEGMENT:
            # The guard's own path runs the same header policy: a client
            # credential is refused here too.
            check_request_headers(headers)
            if "/" + "/".join(segments) == HEALTH_PATH and method == "GET" and raw_query is None and not body:
                return Decision(decision=LOCAL, status=200, reason=codes.OK, workload=workload.workload,
                                method=method, path=HEALTH_PATH)
            raise Refusal(codes.UNKNOWN_UPSTREAM)
        if segments[0] not in UPSTREAMS:
            raise Refusal(codes.UNKNOWN_UPSTREAM)
        upstream = segments[0]
        rest = segments[1:]

        kept = check_request_headers(headers)

        policy = workload.profile.upstreams[upstream]
        rule, miss = _match(policy.rules, rest, method)
        if rule is None:
            raise Refusal(miss)

        pairs = parse_query(raw_query) if raw_query is not None else []
        if any(name not in rule.query for name, _ in pairs):
            raise Refusal(codes.QUERY_DENIED)

        # A body only where the rule has a body rule (ADR-110 PR 5 put the
        # first body rules on MC: its other rules still take none, whatever
        # the upstream's limit); the upstream's limit bounds those bodies.
        if rule.body is None and body:
            raise Refusal(codes.BODY_NOT_ALLOWED)
        if len(body) > policy.limits.max_request_body:
            raise Refusal(codes.BODY_TOO_LARGE)
        binding = workload.binding.upstreams[upstream]
        if rule.body is None:
            forward_body = b""
            stream = False
        else:
            if not is_json_content_type(kept.get("content-type")):
                raise Refusal(codes.CONTENT_TYPE_REFUSED)
            try:
                filtered = BODY_FILTERS[rule.body](body, model=binding.model)
            except BodyRefused as exc:
                raise Refusal(exc.code) from None
            forward_body = filtered.body
            stream = rule.stream and filtered.stream

        rest_path = "/" + "/".join(rest)
        plan = ForwardPlan(
            upstream=upstream,
            target=binding.target,
            method=method,
            path=rest_path,
            query=encode_query(pairs),
            headers=upstream_request_headers(host=binding.host_header, kept=kept, body=forward_body,
                                             has_body_rule=rule.body is not None),
            body=forward_body,
            stream=stream,
            auth=auth_header(workload.credentials.get(upstream)),
        )
        return Decision(decision=ALLOW, status=200, reason=codes.OK, workload=workload.workload,
                        method=method, path=path, upstream=upstream, rule=rule.rule_id, plan=plan)
    except Refusal as exc:
        return _refuse(exc.code, workload, audit_method, path, upstream,
                       rule.rule_id if rule is not None else None)


def refusal(code: str, workload: WorkloadPolicy, method: object = "", target: object = "", *,
            upstream: str | None = None, rule: str | None = None) -> Decision:
    """A refusal the socket proxy decides itself, around ``decide()``: a
    request the HTTP library could not read, a body over the limit before it
    is read, a full concurrency slot. Same audit form as a ``decide()``
    refusal: fixed code, sanitised method, path without query."""
    if code not in codes.REFUSAL_STATUS:
        raise ValueError("not a refusal code")
    return _refuse(code, workload, _audit_method(method), _audit_path(target), upstream, rule)


def request_body_limit(target: str, workload: WorkloadPolicy, method: str = "GET") -> int:
    """How many body bytes the socket proxy may read for this request before
    it answers 413 — decided from the request line alone, so a large body is
    refused before it is buffered. The upstream's limit for a rule with a
    body rule; 0 for everything else (a rule without a body rule, the
    guard's own paths, unknown upstreams, odd targets)."""
    if not isinstance(target, str) or not target.startswith("/"):
        return 0
    first = target[1:].split("/", 1)[0].split("?", 1)[0]
    if first not in UPSTREAMS:
        return 0
    try:
        segments, _ = split_target(target)
    except Refusal:
        return 0
    policy = workload.profile.upstreams[first]
    rule, _ = _match(policy.rules, segments[1:], method if isinstance(method, str) else "")
    if rule is None or rule.body is None:
        return 0
    return policy.limits.max_request_body


def health_body(workloads: Sequence[WorkloadPolicy]) -> bytes:
    """``GET /_egress/health``: the id and hash of each loaded profile."""
    return json.dumps(
        {"workloads": [
            {"workload": w.workload, "profile": w.profile.id, "profile_hash": w.profile.hash}
            for w in workloads
        ]},
        separators=(",", ":"),
    ).encode("ascii")
