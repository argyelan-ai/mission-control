"""ADR-114 PR C — the socket proxy's behaviour over real Unix sockets.

No Docker. Fake upstreams on Unix sockets (an MC stub, a model stub that
streams SSE slowly); the sealed side is a plain socket client.
"""
from __future__ import annotations

import asyncio
import json
import os
import socket
import stat
import sys

import pytest

from app.egress_proxy import codes, server
from app.egress_proxy.server import Guard, ProxyConfig

from tests.egress_proxy_harness import (
    HOST,
    echo_auth,
    http_request,
    json_ok,
    parse_response,
    profile_with,
    raw_answer,
    read_all,
    sse,
    stall,
    world,
)

CHAT = json.dumps({"messages": [{"role": "user", "content": "hi"}], "stream": True}).encode()
CHAT_HEADERS = [HOST, ("content-type", "application/json")]


def chat_request() -> bytes:
    return http_request("POST", "/model/v1/chat/completions", CHAT_HEADERS, CHAT)


def _limits(upstream: str, **values):
    def mutate(doc):
        doc["upstreams"][upstream]["limits"].update(values)
    return profile_with(mutate)


async def _eventually(cond, timeout=5.0):
    async with asyncio.timeout(timeout):
        while not cond():
            await asyncio.sleep(0.01)


async def _completion_reasons(w, n=1):
    """The completion lines are written after the connection is cut, so the
    client can see the cut first."""
    await _eventually(lambda: len([x for x in w.audit_lines() if "status" in x]) >= n)
    return [x["reason"] for x in w.audit_lines() if "status" in x]


# ── listener, identity, health ──────────────────────────────────────────


async def test_socket_is_world_connectable_in_its_workload_directory():
    async with world() as w:
        path = w.guard.socket_path("vector-workload")
        assert path == w.root / "run" / "vector-workload" / "egress.sock"
        mode = os.stat(path).st_mode
        assert stat.S_ISSOCK(mode) and stat.S_IMODE(mode) == 0o666


async def test_health_reports_only_this_workloads_profile_and_touches_no_upstream():
    async with world(slugs=("alpha", "beta")) as w:
        resp = await w.get("/_egress/health", slug="alpha")
        assert resp.status == 200
        body = resp.json()
        assert [x["workload"] for x in body["workloads"]] == ["alpha"]
        assert body["workloads"][0]["profile"] == "sealed.reader"
        assert w.mc.connections == 0 and w.model.connections == 0
        assert w.audit_lines()[0]["decision"] == "local"


async def test_two_workloads_cannot_cross_identities():
    async with world(slugs=("alpha", "beta")) as w:
        # a request on alpha's socket that claims to be beta in every way it can
        for headers in ([HOST, ("x-mc-workload", "beta")], [("host", "beta"), ("x-workload", "beta")]):
            resp = await w.get("/mc/api/v1/agent/me", slug="alpha", headers=headers)
            assert resp.status == 200
        resp = await w.get("/mc/api/v1/agent/me", slug="beta")
        assert resp.status == 200
        auths = [dict(r.headers)["authorization"] for r in w.mc.requests]
        assert auths == [f"Bearer {w.tokens['alpha']}"] * 2 + [f"Bearer {w.tokens['beta']}"]
        assert [x["workload"] for x in w.audit_lines() if "decision" in x] == ["alpha", "alpha", "beta"]
        # a header that names the other workload never reaches the upstream
        assert all("x-mc-workload" not in dict(r.headers) for r in w.mc.requests)


async def test_concurrency_is_capped_per_workload_and_upstream():
    async with world(slugs=("alpha", "beta"), model=stall()) as w:
        held = [await w.open("alpha") for _ in range(2)]  # model limit is 2
        for _, writer in held:
            writer.write(chat_request())
            await writer.drain()
        await _eventually(lambda: len(w.model.requests) == 2)
        third = await w.send(chat_request(), slug="alpha")
        assert third.status == 429 and third.json() == {"error": codes.CONCURRENCY_LIMIT}
        # the MC upstream of the same workload and the other workload are not starved
        assert (await w.get("/mc/health", slug="alpha")).status == 200
        w.model.handler = json_ok()
        assert (await w.send(chat_request(), slug="beta")).status == 200
        assert len(w.model.requests) == 3
        for _, writer in held:
            writer.close()


# ── request reading: framing, limits, timeouts ──────────────────────────


async def test_declared_oversize_body_is_refused_before_it_is_read():
    async with world() as w:
        reader, writer = await w.open()
        head = http_request("POST", "/model/v1/chat/completions",
                            [*CHAT_HEADERS, ("content-length", str(16 * 1024 * 1024 + 1))])
        writer.write(head)  # the head only: the guard must answer without the body
        await writer.drain()
        resp = parse_response(await read_all(reader, 5))
        writer.close()
        assert resp.status == 413 and resp.json() == {"error": codes.BODY_TOO_LARGE}
        assert w.model.connections == 0


async def test_chunked_body_on_a_rule_without_body_rule_is_refused_unread():
    async with world() as w:
        reader, writer = await w.open()
        # a GET rule takes no body; the body never ends and is never read
        writer.write(b"GET /mc/health HTTP/1.1\r\nhost: x\r\ntransfer-encoding: chunked\r\n\r\n"
                     b"5\r\nhello\r\n")
        await writer.drain()
        resp = parse_response(await read_all(reader, 5))
        writer.close()
        assert resp.status == 400 and resp.json() == {"error": codes.BODY_NOT_ALLOWED}
        assert w.mc.connections == 0


async def test_chunked_body_over_the_limit_is_refused_without_upstream_contact():
    async with world() as w:
        reader, writer = await w.open()
        # the first chunk is already over the MC write limit (8192); the body never ends
        writer.write(b"POST /mc/api/v1/agent/me/heartbeat HTTP/1.1\r\nhost: x\r\n"
                     b"content-type: application/json\r\ntransfer-encoding: chunked\r\n\r\n"
                     b"2001\r\n" + b"a" * 0x2001 + b"\r\n")
        await writer.drain()
        resp = parse_response(await read_all(reader, 5))
        writer.close()
        assert resp.status == 413 and resp.json() == {"error": codes.BODY_TOO_LARGE}
        assert w.mc.connections == 0


async def test_slow_loris_head_is_cut_at_the_header_deadline():
    cfg = ProxyConfig(header_timeout_s=0.5)
    async with world(config=cfg) as w:
        reader, writer = await w.open()
        loop = asyncio.get_running_loop()
        start = loop.time()
        # drip one byte every 0.1 s: a per-read timeout would never fire
        drip = b"GET /mc/health HTTP/1.1\r\nhost: x\r\n"

        async def dripper():
            try:
                for b in drip:
                    writer.write(bytes([b]))
                    await writer.drain()
                    await asyncio.sleep(0.1)
            except (ConnectionError, OSError):
                pass

        t = asyncio.create_task(dripper())
        raw = await read_all(reader, 5)
        elapsed = loop.time() - start
        t.cancel()
        writer.close()
        assert elapsed < 2.0
        resp = parse_response(raw)
        assert resp.status == 408 and resp.json() == {"error": codes.CLIENT_TIMEOUT}
        assert w.mc.connections == 0
        assert w.audit_lines()[0]["reason"] == codes.CLIENT_TIMEOUT


async def test_slow_body_is_cut_at_the_body_deadline():
    cfg = ProxyConfig(body_timeout_s=0.5)
    async with world(config=cfg) as w:
        reader, writer = await w.open()
        writer.write(http_request("POST", "/model/v1/chat/completions",
                                  [*CHAT_HEADERS, ("content-length", str(len(CHAT)))]) + CHAT[:5])
        await writer.drain()
        resp = parse_response(await read_all(reader, 5))
        writer.close()
        assert resp.status == 408
        assert w.model.connections == 0


async def test_open_connections_per_workload_are_capped():
    cfg = ProxyConfig(max_connections=3, header_timeout_s=30)
    async with world(config=cfg) as w:
        idle = [await w.open() for _ in range(3)]
        await _eventually(lambda: w.guard.open_connections("vector-workload") == 3)
        resp = await w.get("/mc/health", timeout=2)
        assert resp.status == 429 and resp.json() == {"error": codes.CONCURRENCY_LIMIT}
        for _, writer in idle:
            writer.close()
        await _eventually(lambda: w.guard.open_connections("vector-workload") == 0)
        assert (await w.get("/mc/health")).status == 200


async def test_pipelined_second_request_is_never_executed():
    async with world() as w:
        first = http_request("GET", "/mc/health")
        second = http_request("GET", "/mc/api/v1/agent/me")
        resp = await w.send(first + second)
        assert resp.status == 200
        assert [r.target for r in w.mc.requests] == ["/health"]
        assert resp.raw.count(b"HTTP/1.1 ") == 1
        assert dict(resp.headers)["connection"] == "close"
        assert len([x for x in w.audit_lines() if "decision" in x]) == 1


async def test_malformed_request_is_a_fixed_refusal_and_audited():
    async with world() as w:
        resp = await w.send(b"GET /mc/health HTTP/1.1\r\nbad header line\r\n\r\n")
        assert resp.status == 400 and resp.json() == {"error": codes.REQUEST_MALFORMED}
        line = w.audit_lines()[0]
        assert line["decision"] == "refuse" and line["reason"] == codes.REQUEST_MALFORMED
        assert w.mc.connections == 0


async def test_connection_closed_before_any_byte_leaves_no_line():
    async with world() as w:
        _, writer = await w.open()
        writer.close()
        await asyncio.sleep(0.1)
        assert w.audit_lines() == []


# ── streaming ───────────────────────────────────────────────────────────


async def test_stream_chunks_reach_the_client_before_the_upstream_finishes():
    gates = [asyncio.Event(), asyncio.Event()]
    chunks = [b"data: one\n\n", b"data: two\n\n", b"data: [DONE]\n\n"]
    async with world(model=sse(chunks, gates=gates)) as w:
        reader, writer = await w.open()
        writer.write(chat_request())
        await writer.drain()
        received = bytearray()
        # the upstream sends chunk 2 only after the client has chunk 1: a
        # buffering guard deadlocks here and the timeout fails the test
        for i, chunk in enumerate(chunks):
            async with asyncio.timeout(3):
                while chunk not in received:
                    data = await reader.read(65536)
                    assert data, "connection closed early"
                    received += data
            if i < len(gates):
                assert not w.model.requests[0].finished
                gates[i].set()
        received += await read_all(reader, 3)
        writer.close()
        resp = parse_response(bytes(received), "POST")
        assert resp.status == 200 and resp.complete
        assert resp.body == b"".join(chunks)
        assert dict(resp.headers)["content-type"] == "text/event-stream"


async def test_client_disconnect_cancels_the_upstream_call():
    chunks = [f"data: {i}\n\n".encode() for i in range(200)]
    async with world(model=sse(chunks, delay=0.05)) as w:
        reader, writer = await w.open()
        writer.write(chat_request())
        await writer.drain()
        async with asyncio.timeout(3):
            first = await reader.read(65536)
        assert b"200" in first
        writer.close()  # the sealed side goes away mid-stream
        await _eventually(lambda: w.model.requests[0].closed.is_set(), timeout=3)
        assert not w.model.requests[0].finished
        await _eventually(lambda: any(x.get("reason") == codes.CLIENT_DISCONNECTED for x in w.audit_lines()))
        assert w.guard.in_flight("vector-workload", "model") == 0


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="hang-up detection while idle is Linux-only")
async def test_client_hang_up_while_upstream_is_silent_cancels_it():
    async with world(model=stall()) as w:
        reader, writer = await w.open()
        writer.write(chat_request())
        await writer.drain()
        await _eventually(lambda: len(w.model.requests) == 1)
        writer.close()
        await _eventually(lambda: w.model.requests[0].closed.is_set(), timeout=5)


async def test_half_closed_client_still_gets_the_whole_answer():
    chunks = [b"data: a\n\n", b"data: b\n\n"]
    async with world(model=sse(chunks, delay=0.3)) as w:
        resp = await w.send(chat_request(), method="POST", half_close=True)
        assert resp.status == 200 and resp.complete and resp.body == b"".join(chunks)


async def test_stream_idle_timeout_comes_from_the_profile():
    loader = _limits("model", idle_timeout_s=1)
    async with world(profile_loader=loader, model=sse([b"data: a\n\n", b"data: b\n\n"], stall_after=1)) as w:
        loop = asyncio.get_running_loop()
        start = loop.time()
        resp = await w.send(chat_request(), method="POST")
        assert loop.time() - start < 3
        assert resp.status == 200 and not resp.complete  # cut mid-stream
        await _eventually(lambda: w.model.requests[0].closed.is_set())
        assert await _completion_reasons(w) == [codes.UPSTREAM_TIMEOUT]


async def test_upstream_silent_before_headers_is_a_504():
    async with world(profile_loader=_limits("mc", idle_timeout_s=1), mc=stall()) as w:
        resp = await w.get("/mc/health")
        assert resp.status == 504 and resp.json() == {"error": codes.UPSTREAM_TIMEOUT}
        await _eventually(lambda: w.mc.requests[0].closed.is_set())


async def test_total_timeout_cuts_a_stream_that_never_idles():
    chunks = [f"data: {i}\n\n".encode() for i in range(100)]
    loader = _limits("model", idle_timeout_s=5, total_timeout_s=1)
    async with world(profile_loader=loader, model=sse(chunks, delay=0.05)) as w:
        resp = await w.send(chat_request(), method="POST")
        assert resp.status == 200 and not resp.complete
        assert not w.model.requests[0].finished


# ── upstream answers ────────────────────────────────────────────────────


@pytest.mark.parametrize("status,reason", [
    (401, codes.UPSTREAM_AUTH_FAILED), (403, codes.UPSTREAM_AUTH_FAILED),
    (404, codes.UPSTREAM_ERROR), (500, codes.UPSTREAM_ERROR),
])
async def test_upstream_error_bodies_are_replaced(status, reason):
    async with world(mc=echo_auth(status)) as w:
        resp = await w.get("/mc/api/v1/agent/me")
        assert resp.status == status
        assert resp.json() == {"error": reason, "status": status}
        assert {n for n, _ in resp.headers} <= {"content-type", "content-length", "connection"}


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
async def test_redirects_are_refused_not_followed(status):
    async with world(mc=echo_auth(status, location=True)) as w:
        resp = await w.get("/mc/api/v1/agent/me")
        assert resp.status == 502 and resp.json() == {"error": codes.REDIRECT_REFUSED}
        assert "location" not in dict(resp.headers)
        assert w.mc.connections == 1


async def test_response_headers_are_the_allow_list_only():
    extra = [("set-cookie", "a=b"), ("x-powered-by", "x"), ("cache-control", "no-store"),
             ("access-control-allow-origin", "*")]
    async with world(mc=json_ok(extra=extra)) as w:
        resp = await w.get("/mc/health")
        assert resp.status == 200
        assert [n for n, _ in resp.headers] == ["content-type", "content-length", "cache-control", "connection"]


async def test_upstream_unreachable_is_a_502():
    async with world() as w:
        await w.mc.stop()
        resp = await w.get("/mc/health")
        assert resp.status == 502 and resp.json() == {"error": codes.UPSTREAM_UNREACHABLE}


async def test_upstream_garbage_is_a_protocol_error():
    async with world(mc=raw_answer(lambda req: b"NOT HTTP AT ALL\r\n\r\n")) as w:
        resp = await w.get("/mc/health")
        assert resp.status == 502 and resp.json() == {"error": codes.UPSTREAM_PROTOCOL}


async def test_large_response_with_length_is_refused():
    body = b"x" * 2000
    async with world(profile_loader=_limits("mc", max_response_body=1000), mc=json_ok(body)) as w:
        resp = await w.get("/mc/health")
        assert resp.status == 502 and resp.json() == {"error": codes.RESPONSE_TOO_LARGE}


async def test_large_streamed_response_is_cut_at_the_limit():
    chunks = [b"y" * 400] * 5
    async with world(profile_loader=_limits("mc", max_response_body=1000), mc=sse(chunks)) as w:
        resp = await w.get("/mc/health")
        assert resp.status == 200 and not resp.complete
        assert len(resp.body) <= 1000
        assert await _completion_reasons(w) == [codes.RESPONSE_TOO_LARGE]


# ── audit ───────────────────────────────────────────────────────────────


async def test_decision_line_is_written_before_the_upstream_is_contacted():
    async with world() as w:
        assert (await w.get("/mc/health")).status == 200
        kinds = [e[0] for e in w.events]
        assert kinds == ["audit", "upstream", "audit"]
        decision, completion = (e[1] for e in w.events if e[0] == "audit")
        assert set(decision) == {"ts", "id", "workload", "profile", "profile_hash", "upstream", "rule",
                                 "method", "path", "decision", "reason"}
        assert set(completion) == {"ts", "id", "status", "bytes_in", "bytes_out", "ms", "reason"}
        assert decision["id"] == completion["id"]
        assert completion["bytes_out"] == len(b'{"ok":true}')
        # stdout carries the same lines (written by its own thread)
        assert w.guard.audit.flush(2)
        assert w.stdout.getvalue() == w.audit_path.read_bytes()


async def test_audit_failure_refuses_and_forwards_nothing():
    async with world(audit_fail_on=lambda line: b'"decision"' in line) as w:
        resp = await w.get("/mc/health")
        assert resp.status == 503 and resp.json() == {"error": codes.AUDIT_UNAVAILABLE}
        assert w.mc.connections == 0 and w.model.connections == 0
        resp = await w.send(chat_request(), method="POST")
        assert resp.status == 503
        assert w.model.connections == 0


async def test_audit_file_unwritable_refuses():
    async with world() as w:
        w.guard.audit.path = w.root / "gone" / "audit.jsonl"  # the volume vanished
        resp = await w.get("/mc/health")
        assert resp.status == 503 and resp.json() == {"error": codes.AUDIT_UNAVAILABLE}
        assert w.mc.connections == 0


async def test_audit_file_rotates_by_size():
    async with world() as w:
        w.guard.audit.max_bytes = 600
        for _ in range(6):
            assert (await w.get("/mc/health")).status == 200
        files = sorted(p.name for p in w.audit_path.parent.iterdir())
        assert "audit.jsonl" in files and "audit.jsonl.1" in files
        assert all(p.stat().st_size <= 600 + 400 for p in w.audit_path.parent.iterdir())


# ── fail closed ─────────────────────────────────────────────────────────


async def test_a_bug_while_deciding_is_a_fixed_500_and_nothing_is_forwarded(monkeypatch):
    async with world() as w:
        def boom(*a, **kw):
            raise RuntimeError("secret detail " + w.tokens["vector-workload"])
        monkeypatch.setattr(server, "decide", boom)
        resp = await w.get("/mc/health")
        assert resp.status == 500 and resp.json() == {"error": codes.INTERNAL_ERROR}
        assert w.mc.connections == 0
        assert all(w.tokens["vector-workload"].encode() not in b for b in w.all_output())


async def test_a_bug_in_the_connector_is_a_fixed_error():
    async with world() as w:
        async def broken(host, port):
            raise RuntimeError("boom")
        w.guard.connector = broken
        resp = await w.get("/mc/health")
        assert resp.status in (500, 502)
        assert set(resp.json()) == {"error"}


# ── the marker token ────────────────────────────────────────────────────

MARKER = "MARKERTOKEN-c0ffee-never-leaves-the-guard"


async def test_marker_token_appears_in_no_byte_the_sealed_side_or_the_logs_see(capsys):
    from app.egress_proxy.vectors import case_body
    from tests.egress_proxy_harness import VECTORS

    handlers = {
        "echo200": echo_auth(200), "echo401": echo_auth(401), "echo403": echo_auth(403),
        "echo404": echo_auth(404), "echo500": echo_auth(500), "echo302": echo_auth(302, location=True),
        "garbage": raw_answer(lambda req: b"HTTP/1.1 999 " + dict(req.headers)["authorization"].encode()
                              + b"\r\n\r\n"),
        "garbage2": raw_answer(lambda req: dict(req.headers)["authorization"].encode() + b"\r\n\r\n"),
        "header_echo": json_ok(extra=[("x-auth", MARKER), ("www-authenticate", MARKER)]),
    }
    async with world(tokens={"vector-workload": MARKER}) as w:
        for name, handler in handlers.items():
            w.mc.handler = handler
            await w.get("/mc/api/v1/agent/me")
        for case in VECTORS.cases:
            req = case["request"]
            await w.send(http_request(req["method"], req["target"], [tuple(h) for h in req.get("headers", [])],
                                      case_body(case)), method=req["method"])
        await w.mc.stop()
        await w.get("/mc/health")  # unreachable
        seen_upstream = [r.raw for r in w.model.requests] + [r.raw for r in w.mc.requests]
        assert any(MARKER.encode() in raw for raw in seen_upstream)  # it was injected
        out = capsys.readouterr()
        everything = w.all_output() + [out.out.encode(), out.err.encode()]
        leaks = [b[:120] for b in everything if MARKER.encode() in b]
        assert leaks == []


# ── start, stop, restart ────────────────────────────────────────────────


async def test_stop_removes_the_sockets_and_cancels_running_streams():
    async with world(model=stall()) as w:
        path = w.guard.socket_path("vector-workload")
        reader, writer = await w.open()
        writer.write(chat_request())
        await writer.drain()
        await _eventually(lambda: len(w.model.requests) == 1)
        await w.guard.stop(grace=0.2)
        assert not path.exists()
        await _eventually(lambda: w.model.requests[0].closed.is_set())
        assert await read_all(reader, 2) is not None
        writer.close()
        with pytest.raises(OSError):
            await asyncio.open_unix_connection(str(path))
        assert await _completion_reasons(w) == [codes.GUARD_SHUTDOWN]
        assert w.guard.open_connections("vector-workload") == 0


async def test_restart_over_a_stale_socket_binds_again():
    async with world() as w:
        await w.guard.stop(grace=0.1)
        path = w.guard.socket_path("vector-workload")
        stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        stale.bind(str(path))  # a crashed guard leaves its socket file behind
        stale.close()
        assert path.exists()
        guard = Guard(w.guard.workloads, w.root / "run", w.guard.audit, connector=w.guard.connector)
        await guard.start()
        try:
            w.guard = guard
            assert (await w.get("/mc/health")).status == 200
        finally:
            await guard.stop(grace=0.1)
        assert not path.exists()


async def test_start_fails_when_the_socket_cannot_be_bound():
    async with world() as w:
        await w.guard.stop(grace=0.1)
        blocker = w.root / "run" / "vector-workload" / "egress.sock"
        blocker.mkdir()  # a directory where the socket belongs
        guard = Guard(w.guard.workloads, w.root / "run", w.guard.audit, connector=w.guard.connector)
        with pytest.raises(server.GuardStartError):
            await guard.start()
        await guard.stop(grace=0.1)


# ── a 2xx answer that echoes the credential ─────────────────────────────


def test_secret_scan_holds_back_only_a_possible_secret_start():
    scan = server.SecretScan([b"abcdef"])
    assert scan.feed(b"data: 1\n\n") == b"data: 1\n\n"
    assert scan.feed(b"xx abc") == b"xx "  # "abc" could start the secret
    assert scan.feed(b"Z") == b"abcZ"  # it did not
    assert scan.feed(b"..ab") == b".."
    assert scan.feed(b"cdef!") is None  # it did, across the boundary
    scan = server.SecretScan([b"abcdef"])
    assert scan.feed(b"tail a") == b"tail "
    assert scan.flush() == b"a"


async def test_streamed_echo_of_the_credential_is_cut_across_chunks():
    token = "tok-vector-workload"
    chunks = [b"data: x\n\n", b"data: " + token[:7].encode(), token[7:].encode() + b"\n\n", b"data: y\n\n"]
    async with world(model=sse(chunks)) as w:
        resp = await w.send(chat_request(), method="POST")
        assert w.tokens["vector-workload"] == token
        assert resp.status == 200 and not resp.complete
        assert token.encode() not in resp.raw
        assert await _completion_reasons(w) == [codes.RESPONSE_CREDENTIAL_ECHO]


async def test_credential_in_an_allowed_response_header_is_refused():
    async with world(mc=json_ok(extra=[("cache-control", "x tok-vector-workload")])) as w:
        resp = await w.get("/mc/health")
        assert resp.status == 502 and resp.json() == {"error": codes.RESPONSE_CREDENTIAL_ECHO}
