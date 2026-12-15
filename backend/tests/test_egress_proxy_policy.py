"""ADR-114 PR B — the policy core of the egress guard.

The shared vector file (``app/egress_proxy/vectors/sealed.reader.json``) is
the allow/refuse matrix the socket proxy (PR C) and the seal check (PR D)
reuse. Here every vector runs through the pure ``decide()``; the tests below
it pin what a vector cannot express (the rebuilt request, the forced model,
the canonical path form, coverage of every rule).
"""
from __future__ import annotations

import json

import pytest

from app.egress_proxy import codes
from app.egress_proxy.binding import PLACEHOLDER_TOKEN, build_workload
from app.egress_proxy.policy import HEALTH_PATH, Request, decide, health_body, request_body_limit
from app.egress_proxy.profile import load_profile
from app.egress_proxy.vectors import case_request, load_vectors

VECTORS = load_vectors("sealed.reader")
WORKLOAD = build_workload(VECTORS.binding, VECTORS.env)


def _req(method="GET", target="/mc/health", headers=(), body=b""):
    return Request(method=method, target=target, headers=[("host", "127.0.0.1:1"), *headers], body=body)


# ── The shared matrix ──────────────────────────────────────────────────


@pytest.mark.parametrize("case", VECTORS.cases, ids=[c["name"] for c in VECTORS.cases])
def test_vector(case):
    decision = decide(case_request(case), WORKLOAD)
    expect = case["expect"]
    assert decision.decision == expect["decision"], (decision.reason, case["name"])
    assert decision.status == expect["status"]
    assert decision.reason == expect["reason"]
    if expect["decision"] in ("allow", "local"):
        assert decision.upstream == expect["upstream"]
        assert decision.rule == expect["rule"]
    if expect["decision"] == "local":
        assert decision.path == expect["path"]
    if expect["decision"] == "allow":
        # the audit path is what the sealed side asked for (canonical, no query)
        assert decision.path == case_request(case).target.split("?")[0]
        assert decision.plan is not None
        assert decision.plan.path == expect["path"]
        assert decision.plan.query == expect["query"]
    else:
        assert decision.plan is None


def test_vector_file_covers_every_rule_of_the_profile():
    profile = load_profile("sealed.reader")
    allowed_rules = {
        (c["expect"]["upstream"], c["expect"]["rule"])
        for c in VECTORS.cases
        if c["expect"]["decision"] == "allow"
    }
    for upstream, policy in profile.upstreams.items():
        for rule in policy.rules:
            assert (upstream, rule.rule_id) in allowed_rules, (upstream, rule.rule_id)


def test_vector_file_holds_the_seal_check_refusal_set():
    """ADR-114 §8 (a) 6: the fixed refusal set the seal check generates its
    socket matrix from. Each entry must exist as a refusing vector."""
    by_name = {c["name"]: c for c in VECTORS.cases}
    required = [
        "unknown_upstream", "unknown_path", "wrong_method_get_on_post_rule",
        "dotdot_refused", "absolute_uri_refused", "connect_refused", "upgrade_refused",
        "content_length_with_transfer_encoding", "query_token_refused", "query_ticket_refused",
        "client_authorization_refused", "duplicate_top_level_key_refused",
        "unknown_top_level_key_refused", "image_url_part_refused", "oversized_body_refused",
    ]
    for name in required:
        assert by_name[name]["expect"]["decision"] == "refuse", name


def test_every_vector_reason_is_a_known_code_with_its_status():
    for case in VECTORS.cases:
        expect = case["expect"]
        assert expect["reason"] in codes.ALL_CODES
        if expect["decision"] == "refuse":
            assert codes.REFUSAL_STATUS[expect["reason"]] == expect["status"], case["name"]


# ── The rebuilt request ─────────────────────────────────────────────────


def _chat(body: dict, extra_headers=()):
    return _req(
        "POST", "/model/v1/chat/completions",
        [("content-type", "application/json"), *extra_headers],
        json.dumps(body).encode(),
    )


def test_forwarded_body_is_reserialised_with_the_bindings_model():
    raw = b'{ "model" : "client-chosen",\n "messages":[{"role":"user","content":"hi"}], "stream":true }'
    d = decide(_req("POST", "/model/v1/chat/completions", [("content-type", "application/json")], raw), WORKLOAD)
    assert d.decision == "allow"
    assert d.plan.body != raw
    assert json.loads(d.plan.body) == {
        "model": "vector-model",
        "messages": [{"role": "user", "content": "hi"}],
        "stream": True,
    }
    assert d.plan.body == b'{"model":"vector-model","messages":[{"role":"user","content":"hi"}],"stream":true}'
    assert d.plan.stream is True
    assert ("content-length", str(len(d.plan.body))) in d.plan.headers


def test_model_is_set_even_when_the_client_sends_none():
    d = decide(_chat({"messages": [{"role": "user", "content": "x"}]}), WORKLOAD)
    assert json.loads(d.plan.body)["model"] == "vector-model"
    assert d.plan.stream is False


def test_tool_call_round_trip_with_null_content_survives_unchanged():
    messages = [
        {"role": "user", "content": "list my tasks"},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "call_1", "type": "function", "function": {"name": "tasks", "arguments": "{\"s\":1}"}}]},
        {"role": "tool", "tool_call_id": "call_1", "content": "[]"},
    ]
    d = decide(_chat({"messages": messages}), WORKLOAD)
    assert d.decision == "allow", d.reason
    assert json.loads(d.plan.body)["messages"] == messages


def test_upstream_headers_are_rebuilt_from_the_allow_list():
    d = decide(_req("GET", "/mc/api/v1/agent/me", [
        ("accept", "application/json"), ("user-agent", "curl/8"), ("x-custom", "1"),
        ("authorization", f"Bearer {PLACEHOLDER_TOKEN}"), ("connection", "close"),
    ]), WORKLOAD)
    assert d.decision == "allow"
    names = [n for n, _ in d.plan.headers]
    assert names == ["host", "user-agent", "accept"]
    assert ("host", "backend:8000") in d.plan.headers
    assert dict(d.plan.headers)["user-agent"].startswith("mc-egress-guard/")
    assert d.plan.auth is not None and d.plan.auth.name == "authorization"
    assert d.plan.target == "http://backend:8000"


def test_model_upstream_without_credential_gets_no_auth_header():
    d = decide(_req("GET", "/model/v1/models"), WORKLOAD)
    assert d.plan.auth is None
    assert ("host", "192.0.2.10:8000") in d.plan.headers


def test_query_is_rebuilt_not_copied():
    d = decide(_req("GET", "/mc/api/v1/agent/boards/abc/tasks?status=in%20progress"), WORKLOAD)
    assert d.decision == "allow"
    assert d.plan.query == "status=in%20progress"
    d2 = decide(_req("GET", "/mc/api/v1/agent/boards/abc/tasks?status=%7e"), WORKLOAD)
    assert d2.plan.query == "status=~"


def test_identity_cannot_come_from_the_request():
    """A header naming another workload changes nothing: identity is fixed
    when the workload policy is built (= the listener)."""
    d = decide(_req("GET", "/mc/health", [("x-mc-workload", "other")]), WORKLOAD)
    assert d.workload == "vector-workload"


# ── Canonical form: decided once ───────────────────────────────────────


@pytest.mark.parametrize("target", [
    "/mc/health", "/mc/api/v1/agent/me", "/model/v1/models",
])
def test_canonical_path_is_the_request_path_minus_the_upstream_segment(target):
    d = decide(_req("GET", target), WORKLOAD)
    assert d.decision == "allow"
    assert "/" + target.split("/", 2)[1] + d.plan.path == target


@pytest.mark.parametrize("ch", list("%\\;:@!$&'()*+,=") + ["\x00", "\x7f", " ", "é", "∕"])
def test_only_unreserved_characters_reach_the_matcher(ch):
    d = decide(_req("GET", f"/mc/he{ch}alth"), WORKLOAD)
    assert d.decision == "refuse"
    assert d.status == 400


def test_target_length_cap_is_inclusive():
    from app.egress_proxy.request_hygiene import MAX_TARGET_LENGTH

    ok = "/mc/" + "a" * (MAX_TARGET_LENGTH - 4)
    assert decide(_req("GET", ok), WORKLOAD).reason == codes.ROUTE_DENIED
    assert decide(_req("GET", ok + "a"), WORKLOAD).reason == codes.TARGET_TOO_LONG


# ── Body size before parse ─────────────────────────────────────────────


def test_oversized_body_is_refused_before_it_is_parsed(monkeypatch):
    from app.egress_proxy import body_filters

    def boom(*_a, **_k):
        raise AssertionError("body filter must not run on an oversized body")

    monkeypatch.setitem(body_filters.BODY_FILTERS, "openai.text_only", boom)
    big = b"{" + b" " * (16 * 1024 * 1024) + b"}"
    d = decide(_req("POST", "/model/v1/chat/completions", [("content-type", "application/json")], big), WORKLOAD)
    assert (d.status, d.reason) == (413, codes.BODY_TOO_LARGE)


def test_content_length_must_equal_the_body():
    d = decide(_req("GET", "/mc/health", [("content-length", "5")]), WORKLOAD)
    assert d.reason == codes.FRAMING_INVALID


# ── decide() never raises ──────────────────────────────────────────────


@pytest.mark.parametrize("target", ["", "mc/health", "?", "/", "/?a=b", "\x00", "/mc/\udcff"])
def test_decide_never_raises_on_odd_input(target):
    d = decide(_req("GET", target), WORKLOAD)
    assert d.decision == "refuse"
    assert d.reason in codes.ALL_CODES


def test_health_body_reports_profile_id_and_hash_only():
    body = json.loads(health_body([WORKLOAD]))
    assert body == {"workloads": [{
        "workload": "vector-workload",
        "profile": "sealed.reader",
        "profile_hash": load_profile("sealed.reader").hash,
    }]}
    assert HEALTH_PATH == "/_egress/health"


@pytest.mark.parametrize("method,target,limit", [
    ("POST", "/model/v1/chat/completions", 16 * 1024 * 1024),
    ("GET", "/model/v1/models", 0),
    ("POST", "/model?x", 0),
    ("GET", "/mc/api/v1/agent/me", 0),
    ("POST", "/mc/api/v1/agent/me/heartbeat", 8192),
    ("PUT", "/mc/api/v1/chat-record/agent/me/chats/c1/native-session", 8192),
    ("GET", "/mc/api/v1/agent/me/heartbeat", 0),
    ("GET", "/_egress/health", 0),
    ("GET", "/web/x", 0),
    ("GET", "http://backend:8000/x", 0),
    ("GET", "", 0),
])
def test_request_body_limit_is_known_before_the_body_is_read(method, target, limit):
    """The upstream's limit only for a rule with a body rule; every other
    request line may carry no body (ADR-110 PR 5)."""
    assert request_body_limit(target, WORKLOAD, method) == limit


# ── refusals the socket proxy decides itself (ADR-114 PR C) ────────────


def test_proxy_refusal_has_the_audit_form_of_a_decide_refusal():
    from app.egress_proxy.policy import refusal
    d = refusal(codes.BODY_TOO_LARGE, WORKLOAD, "POST", "/model/v1/chat/completions?x=1")
    assert (d.decision, d.status, d.reason, d.method, d.path, d.plan) == (
        "refuse", 413, codes.BODY_TOO_LARGE, "POST", "/model/v1/chat/completions", None)
    odd = refusal(codes.REQUEST_MALFORMED, WORKLOAD, b"GET", None)
    assert (odd.method, odd.path, odd.status) == ("?", "", 400)
    assert refusal(codes.CLIENT_TIMEOUT, WORKLOAD).status == 408
    capped = refusal(codes.CONCURRENCY_LIMIT, WORKLOAD, "GET", "/model/v1/models", upstream="model",
                     rule="GET /v1/models")
    assert (capped.status, capped.upstream, capped.rule) == (429, "model", "GET /v1/models")


@pytest.mark.parametrize("code", [codes.OK, codes.UPSTREAM_ERROR, codes.GUARD_SHUTDOWN, "made_up"])
def test_proxy_refusal_takes_refusal_codes_only(code):
    from app.egress_proxy.policy import refusal
    with pytest.raises(ValueError):
        refusal(code, WORKLOAD)
