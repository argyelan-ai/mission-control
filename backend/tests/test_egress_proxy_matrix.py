"""ADR-114 PR C — the shared vector matrix, end to end through a real socket.

Every case of ``vectors/sealed.reader.json`` is written as bytes onto the
workload's Unix socket. For a refusal the sealed side gets the vector's
status and fixed body, and **no upstream sees a connection**. For an allow
the upstream receives exactly the request ``decide()`` planned — the guard's
own method, path, query, header set, credential and re-serialised body —
never the client's bytes.

A few vectors cannot be written onto the wire as they are, because the HTTP
library refuses the bytes before the policy core sees them (a NUL or a tab in
the request line, a bare newline in a header). They are listed below with
what the wire gives instead; every one of them is still a refusal with no
upstream contact. One vector means something else on the wire: a CRLF inside
a header value *is* a second header there — the test pins that the injected
header never reaches the upstream.
"""
from __future__ import annotations

import json

import pytest

from app.egress_proxy import codes
from app.egress_proxy.binding import build_workload
from app.egress_proxy.headers import USER_AGENT
from app.egress_proxy.policy import decide, health_body
from app.egress_proxy.vectors import case_body, case_request

from tests.egress_proxy_harness import VECTORS, env_name, http_request, json_ok, sse, world

# vector name -> (status, reason) on the wire, where the HTTP library refuses
# the bytes before the policy core sees them
REFUSED_BY_HTTP_LIBRARY = {
    "transfer_encoding_not_chunked": (400, codes.REQUEST_MALFORMED),
    "content_length_not_digits": (400, codes.REQUEST_MALFORMED),
    "nul_refused": (400, codes.REQUEST_MALFORMED),
    "non_ascii_refused": (400, codes.REQUEST_MALFORMED),
    "tab_refused": (400, codes.REQUEST_MALFORMED),
    "header_name_invalid_refused": (400, codes.REQUEST_MALFORMED),
    "header_name_newline_refused": (400, codes.REQUEST_MALFORMED),
    "header_value_trailing_newline_refused": (400, codes.REQUEST_MALFORMED),
    "transfer_encoding_trailing_newline_refused": (400, codes.REQUEST_MALFORMED),
    "newline_in_segment_refused": (400, codes.REQUEST_MALFORMED),
    "newline_at_path_end_refused": (400, codes.REQUEST_MALFORMED),
    "query_name_newline_refused": (400, codes.REQUEST_MALFORMED),
    "query_value_newline_refused": (400, codes.REQUEST_MALFORMED),
}
# On the wire these bytes are a different, valid request: a CRLF inside a
# value starts a new header line, and a newline at the end of a value is the
# line ending. The guard rebuilds the request, so the upstream sees only the
# clean allow-listed header — pinned below.
WIRE_IS_ANOTHER_REQUEST = {
    "header_value_crlf_refused": lambda headers: "x-injected" not in dict(headers)
    and dict(headers).get("accept") == "a",
    "header_value_trailing_newline_refused": lambda headers: dict(headers).get("accept") == "text/event-stream",
}

MC_RESPONSE = b'{"ok":true}'
SSE_CHUNKS = [b"data: {\"choices\":[]}\n\n", b"data: [DONE]\n\n"]


def _wire(case) -> bytes:
    req = case["request"]
    return http_request(req["method"], req["target"], [tuple(h) for h in req.get("headers", [])],
                        case_body(case))


async def _model(req, r):
    if req.target == "/v1/models":
        await json_ok(b'{"object":"list","data":[]}')(req, r)
    else:
        await sse(SSE_CHUNKS)(req, r)


@pytest.fixture
async def w():
    async with world(model=_model) as wd:
        yield wd


def _workload_like_world(w):
    """The same policy the world's listener holds (for ``decide()`` as oracle)."""
    binding = json.loads(json.dumps(VECTORS.binding))
    binding["upstreams"]["mc"]["credential_env"] = env_name("vector-workload")
    from app.egress_proxy.profile import load_profile
    binding["profile_hash"] = load_profile("sealed.reader").hash
    return build_workload(binding, {env_name("vector-workload"): w.tokens["vector-workload"]})


@pytest.mark.parametrize("case", VECTORS.cases, ids=[c["name"] for c in VECTORS.cases])
async def test_vector_through_the_socket(case, w):
    name = case["name"]
    expect = case["expect"]
    resp = await w.send(_wire(case), method=case["request"]["method"])
    upstream_requests = w.mc.requests + w.model.requests

    if name in WIRE_IS_ANOTHER_REQUEST:
        assert resp.status == 200
        assert len(w.mc.requests) == 1
        assert WIRE_IS_ANOTHER_REQUEST[name](w.mc.requests[0].headers)
        return

    if name in REFUSED_BY_HTTP_LIBRARY:
        status, reason = REFUSED_BY_HTTP_LIBRARY[name]
    else:
        status, reason = expect["status"], expect["reason"]

    lines = w.audit_lines()
    decisions = [line for line in lines if "decision" in line]
    assert len(decisions) == 1, lines

    if expect["decision"] == "refuse" or name in REFUSED_BY_HTTP_LIBRARY:
        assert resp.status == status, (name, resp.raw[:200])
        assert resp.json() == {"error": reason}
        assert w.mc.connections == 0 and w.model.connections == 0
        assert decisions[0]["decision"] == "refuse" and decisions[0]["reason"] == reason
        return

    if expect["decision"] == "local":
        assert resp.status == 200
        assert resp.body == health_body([_workload_like_world(w)])
        assert w.mc.connections == 0 and w.model.connections == 0
        assert decisions[0]["decision"] == "local"
        return

    # allow: the upstream got exactly the guard's own request
    assert resp.status == 200, (name, resp.raw[:300])
    assert len(upstream_requests) == 1
    got = upstream_requests[0]
    plan = decide(case_request(case), _workload_like_world(w)).plan
    assert plan is not None
    stub = w.mc if plan.upstream == "mc" else w.model
    assert stub.requests == [got]
    assert got.method == plan.method
    assert got.target == plan.path + (f"?{plan.query}" if plan.query else "")
    assert got.body == plan.body
    expected_headers = [(n, v) for n, v in plan.headers] + [("connection", "close")]
    if plan.upstream == "mc":
        expected_headers.append(("authorization", f"Bearer {w.tokens['vector-workload']}"))
    assert got.headers == expected_headers
    assert dict(got.headers)["user-agent"] == USER_AGENT
    if plan.upstream == "mc":
        assert resp.body == MC_RESPONSE
    elif plan.path == "/v1/chat/completions":
        assert resp.body == b"".join(SSE_CHUNKS)
        sent = json.loads(got.body)
        assert sent["model"] == "vector-model"
    assert decisions[0]["decision"] == "allow" and decisions[0]["rule"] == expect["rule"]
    completions = [line for line in lines if "status" in line]
    assert len(completions) == 1 and completions[0]["status"] == 200


def test_wire_exceptions_are_named_vectors():
    names = {c["name"] for c in VECTORS.cases}
    assert set(REFUSED_BY_HTTP_LIBRARY) <= names
    assert set(WIRE_IS_ANOTHER_REQUEST) <= names
    for name in REFUSED_BY_HTTP_LIBRARY:
        case = next(c for c in VECTORS.cases if c["name"] == name)
        assert case["expect"]["decision"] == "refuse"
