"""ADR-114 PR B — credentials, response headers and the audit records.

The marker-token test feeds a unique token through every vector, every
binding error and every response path of the core and searches every return
value, error string, exception repr and log record for it. The one place it
may appear is ``AuthHeader.value()`` — the call the socket proxy makes when
it writes the upstream request.
"""
from __future__ import annotations

import copy
import dataclasses
import json
import logging

import pytest

from app.egress_proxy import codes
from app.egress_proxy.audit import PATH_CAP, completion_line, decision_line
from app.egress_proxy.binding import BindingError, Credential, build_workload, parse_binding
from app.egress_proxy.headers import (
    REQUEST_HEADER_ALLOW,
    RESPONSE_HEADER_ALLOW,
    filter_response,
)
from app.egress_proxy.policy import Request, decide
from app.egress_proxy.vectors import case_request, load_vectors

MARKER = "MARKERTOKEN-7f3c1e9a-do-not-leak"
VECTORS = load_vectors("sealed.reader")
ENV = {"MC_TOKEN_VECTOR_WORKLOAD": MARKER}


def _workload():
    return build_workload(VECTORS.binding, ENV)


def _everything_about(obj) -> list[str]:
    out = [repr(obj), str(obj)]
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        for f in dataclasses.fields(obj):
            out.extend(_everything_about(getattr(obj, f.name)))
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            out.extend(_everything_about(item))
    elif isinstance(obj, bytes):
        out.append(obj.decode("latin-1"))
    return out


# ── the marker never leaves the core except through AuthHeader.value() ─


def test_marker_token_appears_in_no_output(caplog):
    caplog.set_level(logging.DEBUG)
    workload = _workload()
    seen: list[str] = _everything_about(workload)
    auth_values = []
    for case in VECTORS.cases:
        decision = decide(case_request(case), workload)
        seen.extend(_everything_about(decision))
        seen.append(decision_line(decision, workload, request_id="r1", ts="2026-12-14T00:00:00Z").decode())
        seen.append(codes.error_body(decision.reason).decode())
        if decision.plan is not None and decision.plan.auth is not None:
            auth_values.append(decision.plan.auth.value())
    for status in (200, 204, 301, 302, 307, 308, 401, 403, 404, 500, 502):
        plan = filter_response(status, [("content-type", "application/json"),
                                        ("www-authenticate", f"Bearer {MARKER}"),
                                        ("set-cookie", MARKER), ("location", MARKER)])
        seen.extend(_everything_about(plan))
    seen.append(completion_line(request_id="r1", status=200, bytes_in=1, bytes_out=2, ms=3,
                                ts="2026-12-14T00:00:00Z").decode())
    # binding errors with the marker in the environment
    for bad_env in ({}, {"MC_TOKEN_VECTOR_WORKLOAD": ""}):
        with pytest.raises(BindingError) as exc:
            build_workload(VECTORS.binding, bad_env)
        seen.extend([str(exc.value), repr(exc.value)])
    bad = copy.deepcopy(VECTORS.binding)
    bad["profile_hash"] = "0" * 64
    with pytest.raises(BindingError) as exc:
        build_workload(bad, ENV)
    seen.extend([str(exc.value), repr(exc.value)])
    seen.extend(r.getMessage() for r in caplog.records)
    seen.extend(repr(r.args) for r in caplog.records)

    assert auth_values and all(v == f"Bearer {MARKER}" for v in auth_values)
    leaks = [s for s in seen if MARKER in s]
    assert leaks == []


def test_credential_repr_is_redacted():
    cred = Credential("Bearer " + MARKER)
    assert MARKER not in repr(cred) and MARKER not in str(cred) and MARKER not in f"{cred}"
    assert cred.reveal() == "Bearer " + MARKER


def test_credential_cannot_be_serialised_by_accident():
    cred = Credential(MARKER)
    with pytest.raises(TypeError):
        json.dumps({"c": cred})
    import pickle

    with pytest.raises(TypeError):
        pickle.dumps(cred)


def test_workload_credential_comes_from_the_named_env_variable_only():
    w = _workload()
    d = decide(Request("GET", "/mc/api/v1/agent/me", [("host", "x")], b""), w)
    assert d.plan.auth.value() == f"Bearer {MARKER}"


# ── binding ────────────────────────────────────────────────────────────


def test_binding_with_wrong_profile_hash_refused():
    bad = copy.deepcopy(VECTORS.binding)
    bad["profile_hash"] = "f" * 64
    with pytest.raises(BindingError) as exc:
        build_workload(bad, ENV)
    assert exc.value.code == "binding_profile_hash_mismatch"


@pytest.mark.parametrize("mutate,code", [
    (lambda b: b.update({"profile": "unknown.profile"}), "binding_profile_unknown"),
    (lambda b: b.update({"workload": "Bad Slug"}), "binding_invalid"),
    (lambda b: b.update({"extra": 1}), "binding_invalid"),
    (lambda b: b["upstreams"].update({"web": {"target": "http://203.0.113.9"}}), "binding_invalid"),
    (lambda b: b["upstreams"].pop("model"), "binding_invalid"),
    (lambda b: b["upstreams"]["mc"].update({"target": "https://backend:8000"}), "binding_invalid"),
    (lambda b: b["upstreams"]["mc"].update({"target": "http://backend:8000/api"}), "binding_invalid"),
    (lambda b: b["upstreams"]["mc"].update({"target": "http://user:pw@backend:8000"}), "binding_invalid"),
    (lambda b: b["upstreams"]["mc"].update({"target": "http://backend:8000?x=1"}), "binding_invalid"),
    (lambda b: b["upstreams"]["mc"].update({"credential_env": "lower_case"}), "binding_invalid"),
    (lambda b: b["upstreams"]["mc"].update({"token": "inline"}), "binding_invalid"),
    (lambda b: b["upstreams"]["model"].pop("model"), "binding_invalid"),
    (lambda b: b["upstreams"]["mc"].update({"model": "x"}), "binding_invalid"),
])
def test_binding_validation(mutate, code):
    bad = copy.deepcopy(VECTORS.binding)
    mutate(bad)
    with pytest.raises(BindingError) as exc:
        build_workload(bad, ENV)
    assert exc.value.code == code


def test_mc_upstream_requires_a_credential():
    bad = copy.deepcopy(VECTORS.binding)
    bad["upstreams"]["mc"].pop("credential_env")
    with pytest.raises(BindingError) as exc:
        parse_binding(bad)
    assert exc.value.code == "binding_invalid"


def test_model_credential_is_optional_and_injected_when_named():
    b = copy.deepcopy(VECTORS.binding)
    b["upstreams"]["model"]["credential_env"] = "MC_MODEL_KEY_VECTOR"
    w = build_workload(b, {**ENV, "MC_MODEL_KEY_VECTOR": "model-key-1"})
    d = decide(Request("GET", "/model/v1/models", [("host", "x")], b""), w)
    assert d.plan.auth.value() == "Bearer model-key-1"


# ── response side ──────────────────────────────────────────────────────


def test_header_allow_lists():
    assert REQUEST_HEADER_ALLOW == frozenset({"content-type", "accept"})
    assert RESPONSE_HEADER_ALLOW == frozenset({"content-type", "content-length", "transfer-encoding", "cache-control"})


def test_response_headers_filtered():
    plan = filter_response(200, [
        ("Content-Type", "text/event-stream"), ("Cache-Control", "no-cache"),
        ("Transfer-Encoding", "chunked"), ("Set-Cookie", "a=b"), ("Location", "/x"),
        ("Server", "uvicorn"), ("X-Request-Id", "1"), ("Connection", "keep-alive"),
    ])
    assert plan.status == 200 and plan.reason == codes.OK and plan.replace_body is None
    assert plan.headers == [("content-type", "text/event-stream"), ("cache-control", "no-cache"),
                            ("transfer-encoding", "chunked")]


def test_response_transfer_encoding_other_than_chunked_refused():
    plan = filter_response(200, [("transfer-encoding", "gzip, chunked")])
    assert (plan.status, plan.reason) == (502, codes.UPSTREAM_PROTOCOL)


@pytest.mark.parametrize("status,code", [(401, codes.UPSTREAM_AUTH_FAILED), (403, codes.UPSTREAM_FORBIDDEN)])
def test_upstream_auth_failure_body_replaced(status, code):
    """401 = the guard's credential was refused; 403 = MC took it and refused
    the request (scope, another board). Distinct codes (ADR-110 S2: a 403
    read as a broken credential)."""
    plan = filter_response(status, [("content-type", "text/plain"), ("content-length", "999"),
                                    ("www-authenticate", "Bearer x")])
    assert plan.status == status
    assert plan.reason == code
    assert plan.replace_body == codes.error_body(code, status)
    assert json.loads(plan.replace_body) == {"error": code, "status": status}
    assert plan.headers == [("content-type", "application/json"),
                            ("content-length", str(len(plan.replace_body)))]


@pytest.mark.parametrize("status", [100, 101, 300, 301, 302, 303, 307, 308])
def test_redirects_and_informational_answers_refused(status):
    plan = filter_response(status, [("location", "http://203.0.113.9/")])
    assert plan.status == 502
    assert plan.reason in (codes.REDIRECT_REFUSED, codes.UPSTREAM_PROTOCOL)
    assert plan.replace_body == codes.error_body(plan.reason)
    assert all(n != "location" for n, _ in plan.headers)


# ── audit records ──────────────────────────────────────────────────────


def test_decision_line_shape():
    w = _workload()
    d = decide(Request("GET", "/mc/api/v1/agent/boards/b1/tasks?status=secretvalue",
                       [("host", "x"), ("authorization", "Bearer mc-sealed-placeholder")], b""), w)
    line = decision_line(d, w, request_id="req-1", ts="2026-12-14T10:00:00Z")
    assert line.endswith(b"\n") and line.count(b"\n") == 1
    rec = json.loads(line)
    assert list(rec) == ["ts", "id", "workload", "profile", "profile_hash", "upstream", "rule",
                         "method", "path", "decision", "reason"]
    assert rec == {
        "ts": "2026-12-14T10:00:00Z", "id": "req-1", "workload": "vector-workload",
        "profile": "sealed.reader", "profile_hash": w.profile.hash, "upstream": "mc",
        "rule": "GET /api/v1/agent/boards/{board_id}/tasks", "method": "GET",
        "path": "/mc/api/v1/agent/boards/b1/tasks", "decision": "allow", "reason": "ok",
    }
    assert b"secretvalue" not in line  # query values never logged


def test_decision_line_for_refusal_has_null_rule_and_capped_path():
    w = _workload()
    d = decide(Request("GET", "/mc/" + "x" * 1000 + "?token=abc", [("host", "x")], b""), w)
    rec = json.loads(decision_line(d, w, request_id="r", ts="t"))
    assert rec["decision"] == "refuse" and rec["rule"] is None
    assert len(rec["path"]) == PATH_CAP == 256
    assert "token" not in rec["path"]


def test_decision_line_escapes_hostile_path_bytes():
    w = _workload()
    d = decide(Request("GET", "/mc/a\x00b\r\n{\"decision\":\"allow\"} ", [("host", "x")], b""), w)
    line = decision_line(d, w, request_id="r", ts="t")
    assert line.count(b"\n") == 1 and line.isascii()
    assert json.loads(line)["decision"] == "refuse"


def test_decision_line_never_carries_body_or_headers():
    w = _workload()
    body = json.dumps({"messages": [{"role": "user", "content": "BODYTEXT"}]}).encode()
    d = decide(Request("POST", "/model/v1/chat/completions",
                       [("host", "x"), ("content-type", "application/json"), ("accept", "HEADERTEXT")], body), w)
    line = decision_line(d, w, request_id="r", ts="t")
    assert b"BODYTEXT" not in line and b"HEADERTEXT" not in line


def test_completion_line_shape():
    line = completion_line(request_id="r", status=200, bytes_in=10, bytes_out=20, ms=5, ts="t")
    assert list(json.loads(line)) == ["ts", "id", "status", "bytes_in", "bytes_out", "ms", "reason"]
    rec = json.loads(completion_line(request_id="r", status=502, bytes_in=1, bytes_out=2, ms=3, ts="t",
                                     reason=codes.RESPONSE_TOO_LARGE))
    assert rec["reason"] == codes.RESPONSE_TOO_LARGE


def test_completion_line_framing_is_a_fixed_value_or_absent():
    rec = json.loads(completion_line(request_id="r", status=200, bytes_in=1, bytes_out=2, ms=3, ts="t",
                                     framing="close"))
    assert rec["framing"] == "close"
    with pytest.raises(ValueError):
        completion_line(request_id="r", status=200, bytes_in=1, bytes_out=1, ms=1, ts="t", framing="chunked")


def test_completion_line_refuses_free_text_reason_and_bad_numbers():
    with pytest.raises(ValueError):
        completion_line(request_id="r", status=200, bytes_in=1, bytes_out=1, ms=1, ts="t", reason="free text")
    with pytest.raises(ValueError):
        completion_line(request_id="r", status=200, bytes_in=-1, bytes_out=1, ms=1, ts="t")
    with pytest.raises(ValueError):
        completion_line(request_id="r", status=True, bytes_in=1, bytes_out=1, ms=1, ts="t")


def test_error_body_is_only_the_code():
    assert codes.error_body(codes.ROUTE_DENIED) == b'{"error":"egress_route_denied"}'
    with pytest.raises(ValueError):
        codes.error_body("anything else")
