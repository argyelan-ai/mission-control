"""ADR-114 PR B — hardening after the first independent security review.

1. Anchored patterns: ``$`` matches before a trailing newline, so every
   pattern in the package is a ``fullmatch`` (guard test below).
2. ``decide()`` never raises, whatever shape its input has.
3. Tool parameter schemas: no remote ``$ref``/``$id``/``$schema``; bounded.
4. Every non-2xx upstream body is replaced; upstream ``content-length`` is
   checked.
5. One credential variable per upstream.
6. Malformed header shapes are refused, not raised.
7. Health runs the header policy; bytes-like bodies; Accept length; exact
   profile version; more credential query names; bounded ``stop``.
"""
from __future__ import annotations

import copy
import json
import re
from pathlib import Path

import pytest

from app.egress_proxy import codes
from app.egress_proxy.binding import BindingError, build_workload
from app.egress_proxy.body_filters import BodyRefused, openai_text_only
from app.egress_proxy.headers import filter_response
from app.egress_proxy.policy import Request, decide
from app.egress_proxy.profile import FORBIDDEN_QUERY_PARAMS, PROFILES_DIR, ProfileError, parse_profile
from app.egress_proxy.vectors import load_vectors

PACKAGE = Path(__file__).resolve().parents[1] / "app" / "egress_proxy"
VECTORS = load_vectors("sealed.reader")
ENV_NAME = "MC_TOKEN_VECTOR_WORKLOAD"
WORKLOAD = build_workload(VECTORS.binding, {ENV_NAME: "tok"})
RAW_PROFILE = (PROFILES_DIR / "sealed.reader.json").read_bytes()


def _binding(path, value):
    b = copy.deepcopy(VECTORS.binding)
    obj = b
    for key in path[:-1]:
        obj = obj[key]
    obj[path[-1]] = value
    return b


def _profile(mutate) -> bytes:
    doc = json.loads(RAW_PROFILE)
    mutate(doc)
    return json.dumps(doc).encode()


def _rules(doc):
    return doc["upstreams"]["mc"]["rules"]


# ── 1. no `$`-anchored match anywhere in the package ──────────────────


def test_package_uses_fullmatch_only():
    offenders = []
    for path in sorted(PACKAGE.rglob("*.py")):
        for no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if re.search(r"\.match\(|re\.search\(|\br\"\^|\$\"\)|\$\"$", line):
                offenders.append(f"{path.name}:{no}: {line.strip()}")
    assert offenders == []


@pytest.mark.parametrize("path,value", [
    (["workload"], "vector-workload\n"),
    (["profile"], "sealed.reader\n"),
    (["upstreams", "mc", "target"], "http://backend:8000\n"),
    (["upstreams", "mc", "credential_env"], ENV_NAME + "\n"),
    (["upstreams", "model", "model"], "vector-model\n"),
])
def test_binding_values_with_trailing_newline_refused(path, value):
    env = {ENV_NAME: "tok", ENV_NAME + "\n": "tok"}
    with pytest.raises(BindingError):
        build_workload(_binding(path, value), env)


def test_binding_hash_with_trailing_newline_refused():
    b = copy.deepcopy(VECTORS.binding)
    b["profile_hash"] += "\n"
    with pytest.raises(BindingError):
        build_workload(b, {ENV_NAME: "tok"})


@pytest.mark.parametrize("value", ["tok\n", "tok\r\n", "tok x", "t\u00e9k"])
def test_credential_must_be_one_printable_token(value):
    with pytest.raises(BindingError) as exc:
        build_workload(VECTORS.binding, {ENV_NAME: value})
    assert exc.value.code == "binding_credential_invalid"


@pytest.mark.parametrize("mutate", [
    lambda d: _rules(d).append({"method": "GET", "path": "/x", "query": ["token\n"]}),
    lambda d: _rules(d).append({"method": "GET", "path": "/api\n/x"}),
    lambda d: _rules(d).append({"method": "GET\n", "path": "/x"}),
    lambda d: d.update({"id": "sealed.reader\n"}),
])
def test_profile_values_with_trailing_newline_refused(mutate):
    with pytest.raises(ProfileError):
        parse_profile(_profile(mutate))


# ── 2. decide() never raises ──────────────────────────────────────────


@pytest.mark.parametrize("body", [
    {"messages": [{"role": ["user"], "content": "x"}]},
    {"messages": [{"role": "user", "content": "x"}], "reasoning_effort": ["high"]},
    {"messages": [{"role": "user", "content": "x"}], "reasoning_effort": {"a": 1}},
    {"messages": [{"role": "user", "content": "x"}], "tool_choice": ["auto"]},
    {"messages": [{"role": "user", "content": "x"}], "tool_choice": {"type": ["function"]}},
    {"messages": [{"role": "user", "content": [{"type": {"a": 1}}]}]},
    {"messages": [{"role": "assistant", "tool_calls": [{"type": ["function"]}]}]},
])
def test_unhashable_values_refused_not_raised(body):
    d = decide(Request("POST", "/model/v1/chat/completions",
                       [("content-type", "application/json")], json.dumps(body).encode()), WORKLOAD)
    assert d.decision == "refuse"
    assert d.status == 400


def test_unexpected_exception_becomes_a_fixed_refusal(monkeypatch):
    from app.egress_proxy import body_filters

    def broken(*_a, **_k):
        raise KeyError("internal bug")

    monkeypatch.setitem(body_filters.BODY_FILTERS, "openai.text_only", broken)
    d = decide(Request("POST", "/model/v1/chat/completions", [("content-type", "application/json")], b"{}"), WORKLOAD)
    assert (d.decision, d.status, d.reason) == ("refuse", 500, codes.INTERNAL_ERROR)
    from app.egress_proxy.audit import decision_line

    rec = json.loads(decision_line(d, WORKLOAD, request_id="r", ts="t"))
    assert rec["reason"] == codes.INTERNAL_ERROR and rec["decision"] == "refuse"
    assert "internal bug" not in repr(d)


@pytest.mark.parametrize("mutate", [
    lambda d: _rules(d).append({"method": ["GET"], "path": "/x"}),
    lambda d: _rules(d).append({"method": {"a": 1}, "path": "/x"}),
    lambda d: _rules(d).append({"method": "GET", "path": "/x", "body": {}}),
    lambda d: _rules(d).append({"method": "GET", "path": "/x", "body": ["openai.text_only"]}),
    lambda d: _rules(d).append({"method": "GET", "path": "/x", "query": [["status"]]}),
    lambda d: _rules(d).append(["GET", "/x"]),
    lambda d: d["upstreams"].update({"mc": []}),
    lambda d: d.update({"upstreams": []}),
    lambda d: d["upstreams"]["mc"].update({"limits": []}),
])
def test_malformed_profile_shapes_raise_profile_error(mutate):
    with pytest.raises(ProfileError):
        parse_profile(_profile(mutate))


# ── 3. tool schemas ───────────────────────────────────────────────────


def _tool(params):
    return json.dumps({"messages": [{"role": "user", "content": "x"}],
                       "tools": [{"type": "function", "function": {"name": "f", "parameters": params}}]}).encode()


@pytest.mark.parametrize("params", [
    {"$ref": "http://203.0.113.9/x"},
    {"type": "object", "properties": {"a": {"items": [{"$ref": "https://example.invalid/s.json"}]}}},
    {"$id": "http://203.0.113.9/s"},
    {"$schema": "http://json-schema.org/draft-07/schema#"},
    {"$dynamicRef": "http://203.0.113.9/x"},
    {"$recursiveRef": "http://203.0.113.9/x"},
    {"$ref": "file:///etc/passwd"},
    {"$ref": "//203.0.113.9/x"},
    {"$ref": "#/../x"},
    {"$ref": 1},
    {"allOf": [{"$ref": "other.json#/a"}]},
])
def test_remote_schema_references_refused(params):
    with pytest.raises(BodyRefused) as exc:
        openai_text_only(_tool(params), model="m")
    assert exc.value.code == codes.BODY_SCHEMA_REFUSED


@pytest.mark.parametrize("params", [
    {"type": "object", "properties": {"a": {"$ref": "#/$defs/A"}}, "$defs": {"A": {"type": "string"}}},
    {"$ref": "#"},
    {"type": "object", "properties": {"$ref": {"type": "string"}}},  # a property NAMED $ref is data
])
def test_local_schema_references_allowed(params):
    out = json.loads(openai_text_only(_tool(params), model="m"))
    assert out["tools"][0]["function"]["parameters"] == params


def test_schema_size_and_depth_bounded():
    from app.egress_proxy.body_filters import MAX_SCHEMA_DEPTH, MAX_SCHEMA_NODES

    deep: dict = {"type": "string"}
    for _ in range(MAX_SCHEMA_DEPTH // 2 + 1):  # two levels per step; stays under the body depth limit
        deep = {"type": "object", "properties": {"a": deep}}
    with pytest.raises(BodyRefused) as exc:
        openai_text_only(_tool(deep), model="m")
    assert exc.value.code == codes.BODY_SCHEMA_REFUSED
    wide = {"type": "object", "properties": {f"p{i}": {"type": "string"} for i in range(MAX_SCHEMA_NODES)}}
    with pytest.raises(BodyRefused) as exc:
        openai_text_only(_tool(wide), model="m")
    assert exc.value.code == codes.BODY_SCHEMA_REFUSED


# ── 4. response side ──────────────────────────────────────────────────


@pytest.mark.parametrize("status", [400, 404, 407, 409, 422, 429, 500, 502, 503, 504])
def test_every_non_2xx_body_replaced_with_code_and_status(status):
    plan = filter_response(status, [("content-type", "text/html"), ("content-length", "3")])
    assert plan.status == status
    assert plan.reason == codes.UPSTREAM_ERROR
    assert json.loads(plan.replace_body) == {"error": codes.UPSTREAM_ERROR, "status": status}
    assert plan.headers == [("content-type", "application/json"),
                            ("content-length", str(len(plan.replace_body)))]


@pytest.mark.parametrize("value", ["5\n", "abc", "+5", "-1", "٥", "1" * 20, "5 ", ""])
def test_upstream_content_length_must_be_digits(value):
    plan = filter_response(200, [("content-length", value)])
    assert (plan.status, plan.reason) == (502, codes.UPSTREAM_PROTOCOL)


@pytest.mark.parametrize("headers", [[("x", 1)], [(b"content-type", "a")], [("content-type",)], None, "ab"])
def test_malformed_upstream_headers_are_a_protocol_error(headers):
    plan = filter_response(200, headers)
    assert (plan.status, plan.reason) == (502, codes.UPSTREAM_PROTOCOL)


# ── 5. one credential variable per upstream ───────────────────────────


def test_mc_and_model_cannot_share_a_credential_variable():
    b = _binding(["upstreams", "model", "credential_env"], ENV_NAME)
    with pytest.raises(BindingError) as exc:
        build_workload(b, {ENV_NAME: "tok"})
    assert exc.value.code == "binding_invalid"


# ── 6. malformed header shapes ────────────────────────────────────────


@pytest.mark.parametrize("headers", [None, "ab", [("a",)], [("a", 1)], [(b"a", "b")], [("a", "b", "c")], 5, [None]])
def test_malformed_request_headers_refused(headers):
    d = decide(Request("GET", "/mc/health", headers, b""), WORKLOAD)
    assert d.decision == "refuse"
    assert d.reason == codes.HEADER_INVALID


@pytest.mark.parametrize("method", [None, 1, b"GET", ["GET"]])
def test_odd_method_types_refused(method):
    d = decide(Request(method, "/mc/health", [], b""), WORKLOAD)
    assert (d.decision, d.reason) == ("refuse", codes.METHOD_INVALID)


@pytest.mark.parametrize("target", [None, 1, b"/mc/health", ["/mc/health"]])
def test_odd_target_types_refused(target):
    d = decide(Request("GET", target, [], b""), WORKLOAD)
    assert (d.decision, d.reason) == ("refuse", codes.TARGET_NOT_ORIGIN_FORM)


# ── 7. nits ───────────────────────────────────────────────────────────


def test_bytes_like_bodies_are_bodies():
    for body in (bytearray(b"x"), memoryview(b"x")):
        d = decide(Request("GET", "/mc/health", [], body), WORKLOAD)
        assert (d.decision, d.reason) == ("refuse", codes.BODY_NOT_ALLOWED)
    ok = json.dumps({"messages": [{"role": "user", "content": "x"}]}).encode()
    d = decide(Request("POST", "/model/v1/chat/completions", [("content-type", "application/json")], bytearray(ok)), WORKLOAD)
    assert d.decision == "allow"


@pytest.mark.parametrize("body", [None, "text", 5, ["x"]])
def test_non_bytes_body_refused(body):
    d = decide(Request("GET", "/mc/health", [], body), WORKLOAD)
    assert (d.decision, d.reason) == ("refuse", codes.FRAMING_INVALID)


def test_accept_length_cap():
    from app.egress_proxy.headers import MAX_ACCEPT_LENGTH

    assert MAX_ACCEPT_LENGTH == 128
    ok = decide(Request("GET", "/mc/health", [("accept", "a" * 128)], b""), WORKLOAD)
    assert ok.decision == "allow"


@pytest.mark.parametrize("v", [1.0, True, "1", 2])
def test_profile_version_must_be_the_integer_one(v):
    with pytest.raises(ProfileError):
        parse_profile(_profile(lambda d: d.update({"v": v})))


@pytest.mark.parametrize("name", [
    "token", "ticket", "id_token", "refresh_token", "access_token", "code", "sig",
    "signature", "key", "api_key",
])
def test_more_credential_query_names_forbidden(name):
    assert name in FORBIDDEN_QUERY_PARAMS
    with pytest.raises(ProfileError):
        parse_profile(_profile(lambda d: _rules(d).append({"method": "GET", "path": "/x", "query": [name]})))


def test_forbidden_query_names_are_case_insensitive():
    from app.egress_proxy.profile import is_forbidden_query_name

    assert is_forbidden_query_name("Token") and is_forbidden_query_name("ID_TOKEN")
    assert not is_forbidden_query_name("status")


def test_stop_is_bounded():
    from app.egress_proxy.body_filters import MAX_STOP_LENGTH

    base = {"messages": [{"role": "user", "content": "x"}]}
    openai_text_only(json.dumps({**base, "stop": "x" * MAX_STOP_LENGTH}).encode(), model="m")
    for stop in ("x" * (MAX_STOP_LENGTH + 1), ["a", "x" * (MAX_STOP_LENGTH + 1)], ["a"] * 5):
        with pytest.raises(BodyRefused):
            openai_text_only(json.dumps({**base, "stop": stop}).encode(), model="m")


# ── reviewer script follow-ups ────────────────────────────────────────


def test_mc_upstream_credential_variable_cannot_be_null():
    with pytest.raises(BindingError) as exc:
        build_workload(_binding(["upstreams", "mc", "credential_env"], None), {ENV_NAME: "tok"})
    assert exc.value.code == "binding_invalid"


@pytest.mark.parametrize("path,name", [
    (["upstreams", "mc", "credential_env"], "PATH"),
    (["upstreams", "mc", "credential_env"], "MC_MODEL_KEY_X"),
    (["upstreams", "model", "credential_env"], "MC_TOKEN_OTHER"),
    (["upstreams", "model", "credential_env"], "HOME"),
])
def test_credential_variables_carry_their_upstream_prefix(path, name):
    with pytest.raises(BindingError) as exc:
        build_workload(_binding(path, name), {ENV_NAME: "tok", name: "x"})
    assert exc.value.code == "binding_invalid"


@pytest.mark.parametrize("target", [
    "http://169.254.169.254", "http://127.0.0.1:8000", "http://0.0.0.0", "http://[::1]:8000",
    "http://[fe80::1]", "http://224.0.0.1", "http://255.255.255.255",
])
def test_binding_targets_never_loopback_link_local_or_special(target):
    with pytest.raises(BindingError) as exc:
        build_workload(_binding(["upstreams", "model", "target"], target), {ENV_NAME: "tok"})
    assert exc.value.code == "binding_invalid"


def test_x_forwarded_without_suffix_refused():
    d = decide(Request("GET", "/mc/health", [("x-forwarded", "1")], b""), WORKLOAD)
    assert d.reason == codes.HEADER_REFUSED
