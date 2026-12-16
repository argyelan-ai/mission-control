"""Fixed reason codes of the egress guard and the HTTP status each maps to.

Every refusal, every audit ``reason`` and every error body uses one of these
codes. A code is a constant string: nothing that came from the sealed side,
from an upstream or from a credential is ever part of it (ADR-114 §5, §6).
"""
from __future__ import annotations

import json

OK = "ok"

# -- request line, framing, target (400, refused before any rule match) -----
METHOD_INVALID = "egress_method_invalid"
CONNECT_REFUSED = "egress_connect_refused"
UPGRADE_REFUSED = "egress_upgrade_refused"
EXPECT_REFUSED = "egress_expect_refused"
FRAMING_INVALID = "egress_framing_invalid"
TARGET_NOT_ORIGIN_FORM = "egress_target_not_origin_form"
TARGET_TOO_LONG = "egress_target_too_long"
PATH_INVALID = "egress_path_invalid"
PATH_ENCODED = "egress_path_encoded"
PATH_TRAVERSAL = "egress_path_traversal"
PATH_EMPTY_SEGMENT = "egress_path_empty_segment"
QUERY_INVALID = "egress_query_invalid"

# -- headers -----------------------------------------------------------------
HEADER_INVALID = "egress_header_invalid"
HEADER_REFUSED = "egress_header_refused"
CLIENT_CREDENTIAL_REFUSED = "egress_client_credential_refused"

# -- policy ------------------------------------------------------------------
UNKNOWN_UPSTREAM = "egress_unknown_upstream"
ROUTE_DENIED = "egress_route_denied"
METHOD_DENIED = "egress_method_denied"
QUERY_DENIED = "egress_query_denied"

# -- body --------------------------------------------------------------------
BODY_TOO_LARGE = "egress_body_too_large"
BODY_NOT_ALLOWED = "egress_body_not_allowed"
CONTENT_TYPE_REFUSED = "egress_content_type_refused"
BODY_INVALID_JSON = "egress_body_invalid_json"
BODY_DUPLICATE_KEY = "egress_body_duplicate_key"
BODY_TOO_DEEP = "egress_body_too_deep"
BODY_UNKNOWN_KEY = "egress_body_unknown_key"
BODY_CONTENT_REFUSED = "egress_body_content_refused"
BODY_INVALID = "egress_body_invalid"
BODY_SCHEMA_REFUSED = "egress_body_schema_refused"

# -- upstream side and guard state (used by the socket proxy, ADR-114 PR C) --
REDIRECT_REFUSED = "egress_redirect_refused"
# The upstream refused the guard's credential (401) …
UPSTREAM_AUTH_FAILED = "egress_upstream_auth_failed"
# … or accepted it and refused the request (403: missing scope, another
# board). Two codes, so a 403 never reads as a broken credential (ADR-110 S2).
UPSTREAM_FORBIDDEN = "egress_upstream_forbidden"
UPSTREAM_ERROR = "egress_upstream_error"
UPSTREAM_UNREACHABLE = "egress_upstream_unreachable"
UPSTREAM_TIMEOUT = "egress_upstream_timeout"
UPSTREAM_PROTOCOL = "egress_upstream_protocol"
RESPONSE_TOO_LARGE = "egress_response_too_large"
# A 2xx answer that carries the credential the guard attached (echoed in a
# header or the body) is cut, not passed on.
RESPONSE_CREDENTIAL_ECHO = "egress_response_credential_echo"
CONCURRENCY_LIMIT = "egress_concurrency_limit"
AUDIT_UNAVAILABLE = "egress_audit_unavailable"
CLIENT_DISCONNECTED = "egress_client_disconnected"
# The sealed side's request could not be read: the HTTP library refused it
# (malformed request line or header block), or it did not arrive in time.
REQUEST_MALFORMED = "egress_request_malformed"
# Only HTTP/1.1: HTTP/1.0 answers are close-delimited (a cut stream would look
# complete), and anything else is not what the forwarder speaks.
HTTP_VERSION_REFUSED = "egress_http_version_refused"
CLIENT_TIMEOUT = "egress_client_timeout"
# Completion reason of a request still running when the guard stops.
GUARD_SHUTDOWN = "egress_guard_shutdown"

# A bug in the guard itself: the request is refused (fail closed) with this
# fixed code instead of an exception escaping ``decide()``.
INTERNAL_ERROR = "egress_internal_error"

# Status code a refusal with this code is answered with. Codes that are not
# refusals of a request (``ok``; ``egress_upstream_auth_failed``,
# ``egress_upstream_forbidden`` and ``egress_upstream_error`` keep the
# upstream's status;
# ``egress_client_disconnected`` and ``egress_guard_shutdown`` have no
# answer) are not in this map.
REFUSAL_STATUS: dict[str, int] = {
    METHOD_INVALID: 400,
    CONNECT_REFUSED: 400,
    UPGRADE_REFUSED: 400,
    EXPECT_REFUSED: 400,
    FRAMING_INVALID: 400,
    TARGET_NOT_ORIGIN_FORM: 400,
    TARGET_TOO_LONG: 400,
    PATH_INVALID: 400,
    PATH_ENCODED: 400,
    PATH_TRAVERSAL: 400,
    PATH_EMPTY_SEGMENT: 400,
    QUERY_INVALID: 400,
    HEADER_INVALID: 400,
    HEADER_REFUSED: 400,
    CLIENT_CREDENTIAL_REFUSED: 400,
    UNKNOWN_UPSTREAM: 404,
    ROUTE_DENIED: 403,
    METHOD_DENIED: 405,
    QUERY_DENIED: 403,
    BODY_TOO_LARGE: 413,
    BODY_NOT_ALLOWED: 400,
    CONTENT_TYPE_REFUSED: 415,
    BODY_INVALID_JSON: 400,
    BODY_DUPLICATE_KEY: 400,
    BODY_TOO_DEEP: 400,
    BODY_UNKNOWN_KEY: 400,
    BODY_CONTENT_REFUSED: 400,
    BODY_INVALID: 400,
    BODY_SCHEMA_REFUSED: 400,
    REDIRECT_REFUSED: 502,
    UPSTREAM_UNREACHABLE: 502,
    UPSTREAM_TIMEOUT: 504,
    UPSTREAM_PROTOCOL: 502,
    RESPONSE_TOO_LARGE: 502,
    RESPONSE_CREDENTIAL_ECHO: 502,
    CONCURRENCY_LIMIT: 429,
    AUDIT_UNAVAILABLE: 503,
    REQUEST_MALFORMED: 400,
    HTTP_VERSION_REFUSED: 400,
    CLIENT_TIMEOUT: 408,
    INTERNAL_ERROR: 500,
}

ALL_CODES: frozenset[str] = frozenset(
    {OK, UPSTREAM_AUTH_FAILED, UPSTREAM_FORBIDDEN, UPSTREAM_ERROR, CLIENT_DISCONNECTED, GUARD_SHUTDOWN, *REFUSAL_STATUS}
)


def error_body(code: str, status: int | None = None) -> bytes:
    """The fixed JSON body for a refusal, a guard-side error or a replaced
    upstream answer.

    Only the code (and, for a replaced upstream answer, its status), never
    request or upstream data: the sealed side reads this body, so it must not
    echo what it sent or what the guard attached.
    """
    if code not in ALL_CODES:
        raise ValueError("unknown egress reason code")
    body: dict[str, object] = {"error": code}
    if status is not None:
        if not isinstance(status, int) or isinstance(status, bool) or not 100 <= status <= 599:
            raise ValueError("status must be an HTTP status code")
        body["status"] = status
    return json.dumps(body, separators=(",", ":")).encode("ascii")
