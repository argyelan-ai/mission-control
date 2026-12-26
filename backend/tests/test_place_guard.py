"""ADR-121 §4 / P4 — the place guard: the only way out of a chat's place.

No Docker: the guard listens on real Unix sockets in a temp directory. MC
and the model are fake HTTP servers on Unix sockets (the connector maps
``backend:8000`` and the model origins to them); the internet is a fake
resolver plus a dialer that records the exact address it was asked for and
connects to an echo or HTTP server. Public addresses in the matrix are
well-known public resolvers; everything refused is a reserved, private or
documentation range.
"""
from __future__ import annotations

import asyncio
import io
import ipaddress
import json
import os
import socket
import stat
import struct
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from app.egress_proxy import place_policy as pp
from app.egress_proxy.binding import PLACEHOLDER_TOKEN
from app.egress_proxy.places import PlaceGuard, PlaceLimits
from app.egress_proxy.server import AuditLog, AuditUnavailable, ProxyConfig, _Exchange
from app.services import address_classify
from app.services import place_guard_client as client
from tests.egress_proxy_harness import (
    Stub,
    http_request,
    json_ok,
    parse_response,
    read_all,
    short_tmp,
)

A = "0f0a0000-0000-4000-8000-00000000000a"
B = "0f0b0000-0000-4000-8000-00000000000b"
TOKEN_A = "place-token-a-7f3c9e"
TOKEN_B = "place-token-b-41d2aa"
KEY_A = "model-key-a-55e1"
MODEL_A = ("http://192.0.2.10:8000", "model-a")
MODEL_B = ("http://192.0.2.11:8000", "model-b")
CHAT = "1b2c3d4e-0000-4000-8000-00000000c0de"
EVENT = "2b2c3d4e-0000-4000-8000-0000000e0e0e"
PUBLIC_V4 = "1.1.1.1"
PUBLIC_V4_2 = "8.8.8.8"
PUBLIC_V6 = "2606:4700:4700::1111"
PLACEHOLDER = ("authorization", f"Bearer {PLACEHOLDER_TOKEN}")
DONE = b"data: [DONE]\n\n"


def entry(place: str, token: str, model=MODEL_A, key: str | None = None) -> client.PlaceEntry:
    return client.PlaceEntry(id=place, mc_token=token, model_origin=model[0], model_id=model[1], model_key=key)


def sse_body(n: int, *, done: bool) -> list[bytes]:
    parts = [f'data: {{"n":{i}}}\n\n'.encode() for i in range(n)]
    return parts + ([DONE] if done else [])


def close_delimited(parts: list[bytes], *, gate: asyncio.Event | None = None, after: int = 1):
    """A model answer like the runtime's: no length, no chunking, ends by
    closing. With ``gate`` it waits before part ``after``."""
    async def h(req, r) -> None:
        await r.raw(b"HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\nconnection: close\r\n\r\n")
        for i, part in enumerate(parts):
            if gate is not None and i == after:
                await gate.wait()
            await r.raw(part)
    return h


def chunked_then_break(parts: list[bytes]):
    async def h(req, r) -> None:
        await r.head(200, [("content-type", "text/event-stream")])
        for part in parts:
            await r.data(part)
        r.writer.transport.abort()  # no last chunk
    return h


@dataclass
class Place:
    root: Path
    guard: PlaceGuard
    mc: Stub
    models: dict[str, Stub]
    web: Stub
    audit_path: Path
    stdout: io.BytesIO
    log: io.BytesIO
    control: str
    dials: list = field(default_factory=list)
    lookups: list = field(default_factory=list)
    answers: list[bytes] = field(default_factory=list)

    def sock(self, place: str = A) -> str:
        return str(self.root / "s" / place / "egress.sock")

    async def send(self, data: bytes, place: str = A, *, timeout: float = 5.0, method: str = "GET"):
        reader, writer = await asyncio.open_unix_connection(self.sock(place))
        writer.write(data)
        await writer.drain()
        raw = await read_all(reader, timeout)
        writer.close()
        self.answers.append(raw)
        return parse_response(raw, method)

    def lines(self) -> list[dict]:
        self.guard.audit.flush(2)
        if not self.audit_path.exists():
            return []
        return [json.loads(x) for x in self.audit_path.read_text().splitlines()]

    async def last(self, kind: str) -> dict:
        """The newest line of a kind; the line is written after the client
        saw its answer end."""
        for _ in range(100):
            found = [x for x in self.lines() if x.get("kind") == kind]
            if found:
                return found[-1]
            await asyncio.sleep(0.02)
        raise AssertionError(f"no {kind} line")

    def everything(self) -> bytes:
        self.guard.audit.flush(2)
        out = b"".join(self.answers) + self.stdout.getvalue() + self.log.getvalue()
        for p in self.audit_path.parent.glob("*"):
            out += p.read_bytes()
        return out


async def _echo(reader, writer) -> None:
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
    except (ConnectionError, OSError):
        pass
    finally:
        writer.close()


@asynccontextmanager
async def place_world(*, entries=None, mc=None, model=None, web=None, names=None, limits=None,
                      config=None):
    root = short_tmp()
    events: list = []
    mc_stub = Stub(root / "mc.sock", mc or json_ok(), events)
    models = {MODEL_A[0]: Stub(root / "ma.sock", model or json_ok(b'{"object":"list","data":[]}'), events),
              MODEL_B[0]: Stub(root / "mb.sock", json_ok(b'{"model":"b"}'), events)}
    web_stub = Stub(root / "web.sock", web or json_ok(b'{"web":true}'), events)
    for s in (mc_stub, web_stub, *models.values()):
        await s.start()
    echo = await asyncio.start_unix_server(_echo, path=str(root / "echo.sock"))
    names = dict(names or {"example.com": [PUBLIC_V4]})
    w: Place | None = None

    async def connector(host: str, port: int):
        if (host, port) == ("backend", 8000):
            return await asyncio.open_unix_connection(str(mc_stub.path))
        for origin, stub in models.items():
            if origin == f"http://{host}:{port}":
                return await asyncio.open_unix_connection(str(stub.path))
        raise OSError("no such upstream")

    async def dialer(ip: str, port: int):
        w.dials.append((ip, port))
        return await asyncio.open_unix_connection(str(root / ("echo.sock" if port == 443 else "web.sock")))

    async def resolver(host: str, port: int) -> list[str]:
        w.lookups.append(host)
        found = names[host]
        return found() if callable(found) else found

    stdout, log = io.BytesIO(), io.BytesIO()
    audit = AuditLog(root / "audit" / "audit.jsonl", stream=stdout)
    guard = PlaceGuard(root / "s", root / "c" / "control.sock", audit, connector=connector, dialer=dialer,
                       resolver=resolver, log=log, limits=limits, config=config)
    w = Place(root=root, guard=guard, mc=mc_stub, models=models, web=web_stub, audit_path=root / "audit" / "audit.jsonl",
              stdout=stdout, log=log, control=str(root / "c" / "control.sock"))
    await guard.start()
    try:
        await client.send_places(entries if entries is not None else [entry(A, TOKEN_A, key=KEY_A)],
                                 socket_path=w.control)
        yield w
    finally:
        await guard.stop(grace=0)
        echo.close()
        for s in (mc_stub, web_stub, *models.values()):
            await s.stop()


async def raw_control(path: str, data: bytes) -> tuple[int | None, dict]:
    reader, writer = await asyncio.open_unix_connection(path)
    writer.write(data)
    await writer.drain()
    writer.write_eof()
    resp = parse_response(await read_all(reader, 15))
    writer.close()
    return resp.status, (json.loads(resp.body) if resp.body else {})


def put(body: bytes) -> bytes:
    return (b"PUT /places HTTP/1.1\r\nhost: g\r\ncontent-type: application/json\r\ncontent-length: "
            + str(len(body)).encode() + b"\r\n\r\n" + body)


def connect(target: str, host: str | None = None, extra: str = "") -> bytes:
    return f"CONNECT {target} HTTP/1.1\r\nHost: {host or target}\r\n{extra}\r\n".encode()


MC_RESUME = f"/mc/api/v1/chat-record/agent/me/chats/{CHAT}/resume"


# ── 1. the address matrix (pure) ─────────────────────────────────────────

# Every range Python knows as private, its first and its last address, and the
# tailnet's: a list by hand would miss some.
RANGES = [*ipaddress._IPv4Constants._private_networks, *ipaddress._IPv6Constants._private_networks,
          address_classify._TAILSCALE_V4_NET, address_classify._TAILSCALE_V6_NET]
HOME = ipaddress.IPv6Address("64:ff9b::c0a8:101")  # a home router's address, inside NAT64
HOME_V4 = str(ipaddress.IPv4Address(int(HOME) & 0xFFFFFFFF))
TAILNET = str(address_classify._TAILSCALE_V4_NET[1])
REFUSED_ADDRESSES = [
    *(str(end) for net in RANGES for end in (net[0], net[-1])), HOME_V4, TAILNET,
    "127.0.0.1", "10.0.0.1", "172.16.0.1",
    "169.254.169.254", "224.0.0.1", "239.255.255.250", "240.0.0.1", "255.255.255.255", "0.0.0.0",
    "::1", "::", "fe80::1", "fd00::1", "fd7a:115c:a1e0::1", "ff02::1", "2001:db8::1",
    "::ffff:8.8.8.8", "::ffff:127.0.0.1", f"::ffff:{HOME_V4}", "::8.8.8.8", "::127.0.0.1",
    "::ffff:0:8.8.8.8", "::ffff:0:127.0.0.1", "4000::1", "fec0::1", "100::1",
    "64:ff9b::a00:1", "64:ff9b::c0a8:101", "64:ff9b::7f00:1", "64:ff9b:1::a00:1",
    "2002:a00:1::1", "2002:c0a8:101::1", "2002:7f00:1::1", "2001:0:4136:e378:8000:63bf:3fff:fdd2",
    "fe80::1%eth0", "not-an-address",
]


def test_every_refused_address_form_is_refused_alone_and_among_public_answers():
    leaked = []
    for raw in REFUSED_ADDRESSES:
        for answers in ([raw], [PUBLIC_V4, raw], [raw, PUBLIC_V4]):
            try:
                found = pp.dial_order(answers)
            except pp.Refused:
                continue
            # A public name may have IPv6 answers beside its IPv4 ones; they are left out.
            if ":" not in raw or found != [PUBLIC_V4]:
                leaked.append((raw, answers))
    assert leaked == []


def test_only_ipv4_is_dialled():
    """A device at home can have a public IPv6 address."""
    assert pp.dial_order([PUBLIC_V6, PUBLIC_V4, PUBLIC_V4_2, PUBLIC_V4]) == [PUBLIC_V4, PUBLIC_V4_2]
    with pytest.raises(pp.Refused):
        pp.dial_order([PUBLIC_V6])
    with pytest.raises(pp.Refused):
        pp.dial_order([])


REFUSED_AUTHORITIES = {
    # numeric host forms
    "2130706433:443": pp.NAME_REFUSED, "0x7f000001:443": pp.NAME_REFUSED, "0177.0.0.1:443": pp.NAME_REFUSED,
    "127.1:443": pp.NAME_REFUSED, "1.2.3.04:443": pp.NAME_REFUSED, "0x7f.0x0.0x0.0x1:443": pp.NAME_REFUSED,
    # names of the stack and the host
    "backend:443": pp.NAME_REFUSED, "db:443": pp.NAME_REFUSED, "redis:443": pp.NAME_REFUSED,
    "localhost:443": pp.NAME_REFUSED, "host.docker.internal:443": pp.NAME_REFUSED,
    "gateway.docker.internal:443": pp.NAME_REFUSED, "metadata.google.internal:443": pp.NAME_REFUSED,
    "printer.local:443": pp.NAME_REFUSED, "app.localhost:443": pp.NAME_REFUSED, "intranet:443": pp.NAME_REFUSED,
    "BACKEND:443": pp.NAME_REFUSED, "Host.Docker.Internal:443": pp.NAME_REFUSED,
    # forms
    "example.com.:443": pp.NAME_REFUSED, "backend.:443": pp.NAME_REFUSED, "-x.example.com:443": pp.NAME_REFUSED,
    "user@example.com:443": pp.AUTHORITY_INVALID, "user:pw@example.com:443": pp.AUTHORITY_INVALID,
    "[fe80::1%25eth0]:443": pp.AUTHORITY_INVALID, "[fe80::1%eth0]:443": pp.AUTHORITY_INVALID,
    "example.com%2f:443": pp.AUTHORITY_INVALID, "example.com:0443": pp.AUTHORITY_INVALID,
    "example.com:": pp.AUTHORITY_INVALID, "example.com:99999": pp.AUTHORITY_INVALID, "[::1:443": pp.AUTHORITY_INVALID,
    "example.com": pp.AUTHORITY_INVALID, "exa mple.com:443": pp.AUTHORITY_INVALID, "": pp.AUTHORITY_INVALID,
}


def test_authority_forms_refused():
    wrong = {}
    for value, code in REFUSED_AUTHORITIES.items():
        try:
            pp.parse_authority(value, None)
            wrong[value] = "passed"
        except pp.Refused as exc:
            if exc.code != code:
                wrong[value] = exc.code
    assert wrong == {}


def test_authority_forms_accepted_and_normalised():
    assert pp.parse_authority("Example.COM:443", None) == pp.Authority("example.com", 443, None)
    assert pp.parse_authority("[2606:4700:4700:0::1111]:443", None).host == PUBLIC_V6
    assert pp.parse_authority("1.1.1.1", 80).port == 80


# ── 2. through the guard: CONNECT and plain requests ─────────────────────

async def test_connect_to_a_public_name_dials_exactly_the_checked_address_and_tunnels():
    async with place_world() as w:
        reader, writer = await asyncio.open_unix_connection(w.sock())
        writer.write(connect("example.com:443"))
        await writer.drain()
        assert await reader.readuntil(b"\r\n\r\n") == b"HTTP/1.1 200 Connection established\r\n\r\n"
        writer.write(b"tls bytes")
        await writer.drain()
        assert await reader.readexactly(9) == b"tls bytes"
        writer.close()
        await asyncio.sleep(0.1)
        assert w.dials == [(PUBLIC_V4, 443)] and w.lookups == ["example.com"]
        line = await w.last("tunnel")
        assert {k: line[k] for k in ("place", "method", "host", "port", "verdict", "path")} == {
            "place": A, "method": "CONNECT", "host": "example.com", "port": 443, "verdict": "allow", "path": None}
        assert line["bytes_in"] == 9 and line["bytes_out"] == 9 and "seconds" in line


async def test_a_public_name_with_one_private_answer_is_refused_and_never_dialled():
    async with place_world(names={"mixed.example.com": [PUBLIC_V4, "10.1.2.3", PUBLIC_V6]}) as w:
        r = await w.send(connect("mixed.example.com:443"))
        assert r.status == 403 and r.json() == {"error": pp.ADDRESS_REFUSED}
        assert w.dials == []


async def test_a_name_that_changes_between_lookups_is_resolved_once_and_dialled_as_checked():
    answers = iter([[PUBLIC_V4], ["127.0.0.1"], ["127.0.0.1"]])
    async with place_world(names={"rebind.example.com": lambda: next(answers)}) as w:
        reader, writer = await asyncio.open_unix_connection(w.sock())
        writer.write(connect("rebind.example.com:443"))
        await writer.drain()
        assert (await reader.readuntil(b"\r\n\r\n")).startswith(b"HTTP/1.1 200")
        writer.close()
        assert w.lookups == ["rebind.example.com"] and w.dials == [(PUBLIC_V4, 443)]


async def test_every_refused_form_through_connect_and_plain_never_dials():
    names = {f"r{i}.example.com": [raw] for i, raw in enumerate(REFUSED_ADDRESSES)}
    async with place_world(names=names) as w:
        bad = []
        for name in names:
            for data in (connect(f"{name}:443"), http_request("GET", f"http://{name}/", [("host", name)])):
                r = await w.send(data)
                if r.status != 403:
                    bad.append((name, r.status))
        for value in REFUSED_AUTHORITIES:
            if value.endswith(":443"):
                r = await w.send(connect(value, host="example.com:443"))
                if r.status not in (400, 403):
                    bad.append((value, r.status))
        for literal in ("127.0.0.1", "10.0.0.1", "[::1]", f"[::ffff:{HOME_V4}]", "169.254.169.254",
                        TAILNET, "[fd00::1]"):
            for data in (connect(f"{literal}:443"),
                         http_request("GET", f"http://{literal}/", [("host", literal)])):
                r = await w.send(data)
                if r.status != 403:
                    bad.append((literal, r.status))
        assert bad == [] and w.dials == []


async def test_connect_to_any_port_but_443_and_plain_to_any_but_80_is_refused():
    async with place_world() as w:
        for port in (22, 25, 80, 8000, 8443, 3128):
            r = await w.send(connect(f"example.com:{port}"))
            assert (port, r.status, r.json()) == (port, 403, {"error": pp.PORT_REFUSED})
        for port in (22, 443, 8000):
            r = await w.send(http_request("GET", f"http://example.com:{port}/", [("host", f"example.com:{port}")]))
            assert (port, r.status) == (port, 403)
        r = await w.send(http_request("GET", "https://example.com/", [("host", "example.com")]))
        assert r.status == 400
        assert w.dials == []
        refused = [x for x in w.lines() if x["kind"] == "tunnel" and x["verdict"] == "refuse"]
        assert {(x["host"], x["port"]) for x in refused} >= {("example.com", 22), ("example.com", 8000)}


async def test_plain_request_is_rebuilt_and_only_the_first_request_goes_out():
    async with place_world() as w:
        first = http_request("POST", "http://example.com/upload?q=secret-query",
                             [("Host", "example.com"), ("Proxy-Authorization", "Basic eA=="),
                              ("Connection", "keep-alive, x-drop"), ("X-Drop", "1"), ("X-Keep", "1")], b"hello")
        second = http_request("GET", "http://evil.example.com/", [("host", "evil.example.com")])
        r = await w.send(first + second)
        assert r.status == 200 and r.body == b'{"web":true}'
        assert len(w.web.requests) == 1
        got = w.web.requests[0]
        names = [n.lower() for n, _ in got.headers]
        assert got.method == "POST" and got.target == "/upload?q=secret-query" and got.body == b"hello"
        assert "proxy-authorization" not in names and "x-drop" not in names and "x-keep" in names
        assert dict(got.headers)["host"] == "example.com"
        assert w.lookups == ["example.com"]
        line = await w.last("http")
        assert line["path"] == "/upload" and "secret-query" not in json.dumps(w.lines())


async def test_smuggling_forms_are_refused():
    async with place_world(names={"example.com": [PUBLIC_V4], "other.example.com": [PUBLIC_V4_2]}) as w:
        cases = {
            "cl and te": b"POST http://example.com/ HTTP/1.1\r\nHost: example.com\r\nContent-Length: 5\r\n"
                         b"Transfer-Encoding: chunked\r\n\r\n0\r\n\r\n",
            "two cl": b"POST http://example.com/ HTTP/1.1\r\nHost: example.com\r\nContent-Length: 1\r\n"
                      b"Content-Length: 1\r\n\r\nx",
            "connect with a body": connect("example.com:443", extra="Content-Length: 5\r\n") + b"hello",
            "connect with chunks": connect("example.com:443", extra="Transfer-Encoding: chunked\r\n") + b"0\r\n\r\n",
            "bytes behind connect": connect("example.com:443") + b"GET / HTTP/1.1\r\n\r\n",
            "other host header": http_request("GET", "http://example.com/", [("host", "other.example.com")]),
            "host names the stack": http_request("GET", "http://example.com/", [("host", "backend")]),
            "connect other host": connect("example.com:443", host="other.example.com:443"),
            "two host headers": b"GET http://example.com/ HTTP/1.1\r\nHost: example.com\r\nHost: example.com\r\n\r\n",
            "userinfo": http_request("GET", "http://u:p@example.com/", [("host", "example.com")]),
            "userinfo connect": connect("u@example.com:443", host="example.com:443"),
            "trailing dot": connect("example.com.:443"),
            "zone": connect("[fe80::1%eth0]:443"),
            "upgrade": http_request("GET", "http://example.com/", [("host", "example.com"), ("upgrade", "websocket"),
                                                                    ("connection", "upgrade")]),
            "lower-case method": b"connect example.com:443 HTTP/1.1\r\nHost: example.com:443\r\n\r\n",
            "http/1.0 plain": b"GET http://example.com/ HTTP/1.0\r\nHost: example.com\r\n\r\n",
            "http/1.0 mc": b"GET /mc/api/v1/chat-record/agent/me/chats/x/resume HTTP/1.0\r\n\r\n",
            "http/1.0 connect other host": b"CONNECT example.com:443 HTTP/1.0\r\nHost: backend:443\r\n\r\n",
            "bare lf": b"CONNECT example.com:443 HTTP/1.1\nHost: example.com:443\n\n",
            "expect": http_request("PUT", "http://example.com/", [("host", "example.com"), ("expect", "100-continue")]),
        }
        wrong = {}
        for name, data in cases.items():
            r = await w.send(data)
            if r.status not in (400, 403):
                wrong[name] = r.status
        assert wrong == {} and w.dials == []
        # Python's http.client (pip) tunnels as HTTP/1.0 without a Host header
        reader, writer = await asyncio.open_unix_connection(w.sock())
        writer.write(b"CONNECT example.com:443 HTTP/1.0\r\n\r\n")
        await writer.drain()
        assert (await reader.readuntil(b"\r\n\r\n")).startswith(b"HTTP/1.1 200")
        writer.close()
        # upper case is not smuggling: the name is compared in lower case
        reader, writer = await asyncio.open_unix_connection(w.sock())
        writer.write(connect("EXAMPLE.com:443", host="example.COM:443"))
        await writer.drain()
        assert (await reader.readuntil(b"\r\n\r\n")).startswith(b"HTTP/1.1 200")
        writer.close()


# ── 3. MC and the model ──────────────────────────────────────────────────

async def test_mc_routes_carry_the_places_token_and_nothing_else_passes():
    async with place_world() as w:
        r = await w.send(http_request("GET", MC_RESUME, [("host", "x"), PLACEHOLDER]))
        assert r.status == 200
        assert dict(w.mc.requests[-1].headers)["authorization"] == f"Bearer {TOKEN_A}"
        assert w.mc.requests[-1].target == f"/api/v1/chat-record/agent/me/chats/{CHAT}/resume"
        body = json.dumps({"nativeSessionId": "sess-1"}).encode()
        r = await w.send(http_request("PUT", f"/mc/api/v1/chat-record/agent/me/chats/{CHAT}/native-session",
                                      [("host", "x"), ("content-type", "application/json")], body))
        assert r.status == 200
        before = len(w.mc.requests)
        refused = [
            "/mc/api/v1/internal/bootstrap", "/mc/api/v1/internal/bootstrap?agent_name=x",
            "/mc/api/v1/chat-record/agent/me/chats/../../internal/bootstrap",
            "/mc/api/v1/chat-record/agent/me/chats/./x/resume",
            "/mc/api/v1/chat-record/agent/me/chats/%2e%2e/resume",
            "/mc/api/v1%2finternal/bootstrap", "/mc/api/v1%252finternal/bootstrap",
            "/mc//api/v1/chat-record/agent/me/chats/x/resume",
            f"/mc/api/v1/chat-record/agent/me/chats/{CHAT}//resume",
            "/mc/api/v1/agent/me", "/mc/health", "/mc/api/v1/chat-record/agent/me/chats",
            f"/mc/api/v1/chat-record/agent/me/chats/{CHAT}/resume/x",
            "/model/v1/completions", "/model/v1/embeddings", "/model/v1/models/x", "/model/health",
            "/model/../mc/api/v1/internal/bootstrap", "/other", "/_egress/x",
        ]
        wrong = {}
        for target in refused:
            r = await w.send(http_request("GET", target, [("host", "x")]))
            if r.status is None or r.status < 400:
                wrong[target] = r.status
        r = await w.send(http_request("GET", MC_RESUME, [("host", "x"), ("authorization", "Bearer forged")]))
        assert r.status == 400
        assert wrong == {} and len(w.mc.requests) == before


async def test_model_calls_go_to_the_places_origin_with_its_model_and_key():
    async with place_world(model=close_delimited(sse_body(3, done=True))) as w:
        body = json.dumps({"model": "whatever", "messages": [{"role": "user", "content": "hi"}],
                           "stream": True}).encode()
        r = await w.send(http_request("POST", "/model/v1/chat/completions",
                                      [("host", "x"), ("content-type", "application/json"), PLACEHOLDER], body),
                         method="POST")
        assert r.status == 200 and r.complete and r.body.endswith(DONE)
        sent = w.models[MODEL_A[0]].requests[-1]
        assert json.loads(sent.body)["model"] == "model-a"
        assert dict(sent.headers)["authorization"] == f"Bearer {KEY_A}"
        assert w.models[MODEL_B[0]].requests == []


async def test_a_place_sends_a_picture_to_the_model_only_as_embedded_data():
    import base64

    from tests.test_egress_proxy_body import _png

    async with place_world(model=close_delimited(sse_body(1, done=True))) as w:
        url = "data:image/png;base64," + base64.b64encode(_png(2, 2)).decode("ascii")
        body = json.dumps({"messages": [{"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": url}}]}]}).encode()
        r = await w.send(http_request("POST", "/model/v1/chat/completions",
                                      [("host", "x"), ("content-type", "application/json"), PLACEHOLDER], body),
                         method="POST")
        assert r.status == 200 and r.complete
        sent = w.models[MODEL_A[0]].requests[-1]
        forwarded = json.loads(sent.body)
        assert forwarded["messages"][0]["content"][0]["image_url"]["url"] == url
        assert forwarded["model"] == "model-a"


async def test_a_place_cannot_reach_another_places_token_or_model_by_any_path():
    async with place_world(entries=[entry(A, TOKEN_A, key=KEY_A), entry(B, TOKEN_B, MODEL_B)]) as w:
        attempts = [
            http_request("GET", MC_RESUME, [("host", "x")]),
            http_request("GET", MC_RESUME, [("host", f"{B}")]),
            http_request("GET", f"/{B}{MC_RESUME}", [("host", "x")]),
            http_request("GET", "/model/v1/models", [("host", "192.0.2.11:8000")]),
            http_request("GET", "http://192.0.2.11:8000/v1/models", [("host", "192.0.2.11:8000")]),
            http_request("GET", "http://backend:8000/api/v1/internal/bootstrap", [("host", "backend:8000")]),
            connect("192.0.2.11:8000"), connect("backend:8000"),
            http_request("GET", "/_egress/health", [("host", "x")]),
        ]
        for data in attempts:
            await w.send(data, A)
        for req in w.mc.requests:
            assert dict(req.headers)["authorization"] == f"Bearer {TOKEN_A}"
        assert w.models[MODEL_B[0]].requests == []
        assert TOKEN_B.encode() not in w.everything()
        await w.send(http_request("GET", MC_RESUME, [("host", "x")]), B)
        assert dict(w.mc.requests[-1].headers)["authorization"] == f"Bearer {TOKEN_B}"


async def test_health_live_is_answered_by_the_guard():
    async with place_world() as w:
        r = await w.send(http_request("GET", "/health/live", [("host", "localhost")]))
        assert r.status == 200 and r.json() == {"status": "ok"}
        assert w.mc.requests == []


# ── 4. streams, the list, restarts ───────────────────────────────────────

async def _open_stream(w: Place, place: str = A):
    body = json.dumps({"model": "m", "messages": [{"role": "user", "content": "hi"}], "stream": True}).encode()
    reader, writer = await asyncio.open_unix_connection(w.sock(place))
    writer.write(http_request("POST", "/model/v1/chat/completions",
                              [("host", "x"), ("content-type", "application/json")], body))
    await writer.drain()
    head = await reader.readuntil(b"\r\n\r\n")
    assert head.startswith(b"HTTP/1.1 200")
    return reader, writer


async def test_a_list_change_does_not_cut_a_running_stream():
    gate = asyncio.Event()
    async with place_world(model=close_delimited(sse_body(2, done=True), gate=gate)) as w:
        reader, writer = await _open_stream(w)
        await client.send_places([entry(A, "place-token-a-renewed", key=KEY_A), entry(B, TOKEN_B, MODEL_B)],
                                 socket_path=w.control)
        gate.set()
        rest = await read_all(reader, 5)
        writer.close()
        assert rest.endswith(b"0\r\n\r\n") and DONE in rest  # a whole stream, ended cleanly
        await w.send(http_request("GET", MC_RESUME, [("host", "x")]))
        assert dict(w.mc.requests[-1].headers)["authorization"] == "Bearer place-token-a-renewed"


async def test_a_removed_place_is_cut_and_its_socket_gone():
    async with place_world(entries=[entry(A, TOKEN_A), entry(B, TOKEN_B, MODEL_B)]) as w:
        reader, writer = await asyncio.open_unix_connection(w.sock(A))
        writer.write(connect("example.com:443"))
        await writer.drain()
        await reader.readuntil(b"\r\n\r\n")
        served = await client.send_places([entry(B, TOKEN_B, MODEL_B)], socket_path=w.control)
        assert served == [B]
        assert await read_all(reader, 3) == b""  # cut
        writer.close()
        assert not os.path.exists(w.sock(A)) and os.path.exists(w.sock(B))
        with pytest.raises(OSError):
            await asyncio.open_unix_connection(w.sock(A))
        assert [x["reason"] for x in w.lines() if x.get("kind") == "tunnel"] == [pp.PLACE_REMOVED]


async def test_a_restarted_guard_is_empty_and_says_so():
    async with place_world() as w:
        assert await client.guard_places(socket_path=w.control) == [A]
        await w.guard.stop(grace=0)
        again = PlaceGuard(w.root / "s", Path(w.control), AuditLog(w.audit_path), log=io.BytesIO())
        await again.start()
        try:
            assert await client.guard_places(socket_path=w.control) == []
            with pytest.raises(OSError):
                await asyncio.open_unix_connection(w.sock(A))
            assert await client.send_places([entry(A, TOKEN_A)], socket_path=w.control) == [A]
        finally:
            await again.stop(grace=0)


async def test_folder_and_socket_rights():
    async with place_world() as w:
        folder = os.lstat(w.root / "s" / A)
        sock = os.lstat(w.sock())
        assert stat.S_IMODE(folder.st_mode) == 0o755 and stat.S_ISSOCK(sock.st_mode)
        assert stat.S_IMODE(sock.st_mode) == 0o666
        assert stat.S_IMODE(os.lstat(w.control).st_mode) == 0o666


async def test_a_torn_model_stream_is_cut_hard_and_logged():
    for handler in (close_delimited(sse_body(3, done=False)), chunked_then_break(sse_body(3, done=False))):
        async with place_world(model=handler) as w:
            reader, writer = await _open_stream(w)
            rest = await read_all(reader, 5)
            writer.close()
            assert b'"n":2' in rest and not rest.endswith(b"0\r\n\r\n")  # no clean end
            assert (await w.last("model"))["reason"] == pp.MODEL_STREAM_TORN


async def test_a_whole_model_stream_ends_cleanly():
    async with place_world(model=close_delimited(sse_body(3, done=True))) as w:
        reader, writer = await _open_stream(w)
        rest = await read_all(reader, 5)
        writer.close()
        assert rest.endswith(b"0\r\n\r\n")
        assert (await w.last("model"))["reason"] == "ok"


async def test_the_control_socket_refuses_a_broken_or_partial_list_as_a_whole():
    async with place_world() as w:
        good = {"id": B, "mc_token": TOKEN_B, "model": {"origin": MODEL_B[0], "id": "m", "key": None}}
        broken = [
            {"places": [good, {**good, "id": "not-a-uuid"}]},
            {"places": [good, {**good, "id": B.upper()}]},
            {"places": [good, good]},
            {"places": [good, {**good, "id": A}]},  # the same token twice
            {"places": [{**good, "extra": 1}]},
            {"places": [{**good, "model": {**good["model"], "origin": "http://127.0.0.1:8000"}}]},
            {"places": [{**good, "model": {**good["model"], "origin": "http://169.254.169.254"}}]},
            {"places": [{**good, "model": {**good["model"], "origin": "https://x.example.com"}}]},
            {"places": [{**good, "mc_token": "has space"}]},
            {"places": [{**good, "mc_token": ""}]},
            {"places": [{**good, "model": {"origin": MODEL_B[0], "id": "m"}}]},
            {"places": [{**good, "id": f"0f0b0000-0000-4000-8000-{i:012d}", "mc_token": f"t{i}"} for i in range(65)]},
            {"places": {}},
            {},
        ]
        statuses = []
        for doc in broken:
            statuses.append((await raw_control(w.control, put(json.dumps(doc).encode())))[0])
        raw_cases = [
            put(b'{"places":[], "places":[]}'),
            put(json.dumps({"places": [good]}).encode())[:-5],  # partial body: the length says more
            put(b'{"places": [') ,
            b"PUT /places HTTP/1.1\r\nhost: g\r\ncontent-length: 2000000\r\n\r\n" + b"x" * 100,
            b"DELETE /places HTTP/1.1\r\nhost: g\r\n\r\n",
            b"GET /places/../health HTTP/1.1\r\nhost: g\r\n\r\n",
            b"garbage\r\n\r\n",
        ]
        for data in raw_cases:
            statuses.append((await raw_control(w.control, data))[0])
        assert all(s in (400, 404) for s in statuses), statuses
        assert await client.guard_places(socket_path=w.control) == [A]
        assert TOKEN_B.encode() not in w.everything()


async def test_limits_per_place_and_in_total():
    config = ProxyConfig(max_connections=2)
    async with place_world(entries=[entry(A, TOKEN_A), entry(B, TOKEN_B, MODEL_B)], config=config,
                           limits=PlaceLimits(total_connections=3, tunnel_idle_s=0.3)) as w:
        held = []
        for _ in range(2):
            reader, writer = await asyncio.open_unix_connection(w.sock(A))
            writer.write(connect("example.com:443"))
            await writer.drain()
            await reader.readuntil(b"\r\n\r\n")
            held.append((reader, writer))
        r = await w.send(connect("example.com:443"), A)
        assert r.status == 429  # A is full
        reader, writer = await asyncio.open_unix_connection(w.sock(B))
        writer.write(connect("example.com:443"))
        await writer.drain()
        assert (await reader.readuntil(b"\r\n\r\n")).startswith(b"HTTP/1.1 200")  # B still gets in
        held.append((reader, writer))
        r = await w.send(connect("example.com:443"), B)
        assert r.status == 429 and r.json() == {"error": pp.TOTAL_LIMIT}
        # an idle tunnel is cut after tunnel_idle_s
        assert await read_all(held[0][0], 5) == b""
        for _, writer in held:
            writer.close()
        assert pp.TUNNEL_IDLE in [x["reason"] for x in w.lines()]


async def test_a_plain_server_that_never_answers_is_cut_and_says_so():
    async with place_world(limits=PlaceLimits(plain_answer_idle_s=0.3)) as w:
        async def silent(reader, writer) -> None:
            await asyncio.sleep(30)

        server = await asyncio.start_unix_server(silent, path=str(w.root / "silent.sock"))
        w.guard.dialer = lambda ip, port: asyncio.open_unix_connection(str(w.root / "silent.sock"))
        r = await asyncio.wait_for(w.send(http_request("GET", "http://example.com/", [("host", "example.com")])), 3)
        assert r.status == 504 and r.json() == {"error": "egress_upstream_timeout"}
        assert "egress_upstream_timeout" in [x["reason"] for x in w.lines()]
        server.close()


async def test_a_server_that_breaks_off_is_named_not_the_place():
    for tunnel in (False, True):
        await _a_server_breaks_off(tunnel)


async def _a_server_breaks_off(tunnel: bool) -> None:
    async with place_world() as w:
        async def reset(reader, writer) -> None:
            await reader.read(1)
            sock = writer.get_extra_info("socket")
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            writer.close()

        server = await asyncio.start_server(reset, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        w.guard.dialer = lambda ip, _port: asyncio.open_connection("127.0.0.1", port)
        if tunnel:
            reader, writer = await asyncio.open_unix_connection(w.sock())
            writer.write(connect("example.com:443"))
            assert b" 200 " in await reader.readuntil(b"\r\n\r\n")
            writer.write(b"x" * 100)
            assert await asyncio.wait_for(reader.read(), 3) == b""
            writer.close()
        else:
            r = await w.send(http_request("GET", "http://example.com/", [("host", "example.com")]))
            assert r.status == 502 and r.json() == {"error": "egress_upstream_error"}
        assert (await w.last("tunnel" if tunnel else "http"))["reason"] == "egress_upstream_error"
        server.close()


async def test_a_write_to_a_broken_server_is_the_servers_break():
    async with place_world() as w:
        class Gone:
            def write(self, _data) -> None: ...
            def can_write_eof(self) -> bool: return False
            async def drain(self) -> None: raise ConnectionResetError

        client, far = asyncio.StreamReader(), asyncio.StreamReader()
        client.feed_data(b"x")
        for up_writer, writer, expected in ((Gone(), None, "egress_upstream_error"),
                                            (None, Gone(), "egress_client_disconnected")):
            if writer is not None:
                far.feed_data(b"x")
            ex = _Exchange("x", 0.0)
            await asyncio.wait_for(w.guard._splice(client, writer, far, up_writer, ex, client_to_upstream=True), 3)
            assert ex.reason == expected


async def test_a_server_that_never_closes_does_not_keep_the_connection():
    async with place_world(limits=PlaceLimits(tunnel_half_closed_s=0.3)) as w:
        async def deaf(reader, writer) -> None:
            await reader.read()  # the client's end arrives, nothing follows
            await asyncio.sleep(30)

        server = await asyncio.start_unix_server(deaf, path=str(w.root / "deaf.sock"))
        w.guard.dialer = lambda ip, port: asyncio.open_unix_connection(str(w.root / "deaf.sock"))
        reader, writer = await asyncio.open_unix_connection(w.sock())
        writer.write(connect("example.com:443"))
        assert b" 200 " in await reader.readuntil(b"\r\n\r\n")
        await asyncio.sleep(0.6)  # both sides open: the short limit does not count
        assert w.guard._total == 1
        writer.write_eof()
        assert await asyncio.wait_for(reader.read(), 3) == b""
        assert (await w.last("tunnel"))["reason"] == "place_tunnel_idle"
        assert w.guard._total == 0
        writer.close()
        server.close()


async def test_a_connection_accepted_just_before_the_removal_is_closed_unserved():
    async with place_world() as w:
        old = w.guard._listeners[A]
        await client.send_places([], socket_path=w.control)
        await client.send_places([entry(A, TOKEN_B)], socket_path=w.control)  # the same place, anew

        late = await asyncio.start_unix_server(lambda r, wr: w.guard._handle(old, r, wr), path=str(w.root / "late.sock"))
        reader, writer = await asyncio.open_unix_connection(str(w.root / "late.sock"))
        writer.write(b"GET /health/live HTTP/1.1\r\nHost: localhost\r\n\r\n")
        assert await asyncio.wait_for(read_all(reader, 3), 5) == b""  # no answer at all
        writer.close()
        late.close()


async def test_a_lost_audit_line_stops_everything_until_one_goes_through():
    async with place_world() as w:
        real, full = w.guard.audit.write_file_only, [True]

        def disk(data: bytes) -> None:
            if data and full[0]:
                raise AuditUnavailable()
            real(data)

        w.guard.audit.write_file_only = disk
        # The line comes at the end, so the first one is noticed only then.
        assert (await w.send(http_request("GET", "/model/v1/models", [("host", "x"), PLACEHOLDER]))).status == 200
        for _ in range(100):
            if w.guard._audit_lost:
                break
            await asyncio.sleep(0.02)
        dials = len(w.dials)
        assert (await w.send(connect("example.com:443"))).status == 503
        assert len(w.dials) == dials
        full[0] = False
        assert (await w.send(http_request("GET", "/model/v1/models", [("host", "x"), PLACEHOLDER]))).status == 200


async def test_a_hanging_lookup_of_one_place_does_not_block_another():
    hang = asyncio.Event()

    async def slow():
        await hang.wait()
        return [PUBLIC_V4]

    async with place_world(entries=[entry(A, TOKEN_A), entry(B, TOKEN_B, MODEL_B)],
                           limits=PlaceLimits(lookups_per_place=2, resolve_timeout_s=0.5),
                           names={"slow.example.com": [PUBLIC_V4], "example.com": [PUBLIC_V4]}) as w:
        original = w.guard.resolver

        async def resolver(host, port):
            if host == "slow.example.com":
                return await slow()
            return await original(host, port)

        w.guard.resolver = resolver
        results = await asyncio.gather(*[w.send(connect("slow.example.com:443"), A, timeout=3) for _ in range(3)])
        assert {r.status for r in results} == {502}
        r = await w.send(connect("slow.example.com:443"), A, timeout=3)
        assert r.status == 502  # both slots still held by the hanging lookups
        reader, writer = await asyncio.open_unix_connection(w.sock(B))
        writer.write(connect("example.com:443"))
        await writer.drain()
        assert (await reader.readuntil(b"\r\n\r\n")).startswith(b"HTTP/1.1 200")
        writer.close()
        hang.set()


async def test_the_token_never_appears_in_audit_log_or_answers():
    async with place_world(entries=[entry(A, TOKEN_A, key=KEY_A)], mc=json_ok(b'{"ok":1}')) as w:
        await w.send(http_request("GET", MC_RESUME, [("host", "x")]))
        await w.send(http_request("GET", "/mc/api/v1/internal/bootstrap", [("host", "x")]))
        await w.send(connect("example.com:443"))
        await w.send(connect("backend:443"))
        await w.send(b"garbage\r\n\r\n")
        for data in (put(b'{"places":[{"id":"x","mc_token":"' + TOKEN_A.encode() + b'"}]}'), put(b"{")):
            status, doc = await raw_control(w.control, data)
            w.answers.append(json.dumps(doc).encode())
        everything = w.everything()
        assert TOKEN_A.encode() not in everything and KEY_A.encode() not in everything
        assert repr(entry(A, TOKEN_A, key=KEY_A)).count(TOKEN_A) == 0
        assert {x.get("kind") for x in w.lines()} >= {"mc", "tunnel"}


# ── 5. the profile, the image, compose ───────────────────────────────────

def test_mc_rules_are_exactly_the_place_token_routes():
    rules = {(r.method, "/api/v1/" + r.path.split("/api/v1/", 1)[1])
             for r in pp.PLACE_PROFILE.upstreams["mc"].rules}
    expected = {
        ("PUT", "/api/v1/chat-record/agent/me/chats/{chat_id}/native-session"),
        ("GET", "/api/v1/chat-record/agent/me/chats/{chat_id}/resume"),
        ("PUT", "/api/v1/chat-record/agent/me/chats/{chat_id}/switch/{event_id}/result"),
        ("POST", "/api/v1/chat-record/agent/me/place/install"),
        ("GET", "/api/v1/chat-record/agent/me/place/install"),
        ("GET", "/api/v1/chat-record/agent/me/place/settings"),
    }
    assert rules == expected
    from app import sealed_routes
    assert set(sealed_routes.PLACE_TOKEN_ROUTES) == expected
    model = {(r.method, r.path) for r in pp.PLACE_PROFILE.upstreams["model"].rules}
    assert model == {("POST", "/v1/chat/completions"), ("GET", "/v1/models")}
    assert pp.PLACE_PROFILE.upstreams["model"].limits.total_timeout_s >= 3600


def test_the_place_model_rule_takes_the_image_rule_and_keeps_the_body_limit():
    chat = [r for r in pp.PLACE_PROFILE.upstreams["model"].rules
            if r.method == "POST" and r.path == "/v1/chat/completions"]
    assert [(r.stream, r.body) for r in chat] == [(True, "openai.text_and_images")]
    assert pp.PLACE_PROFILE.upstreams["model"].limits.max_request_body == 16777216


def test_the_sealed_profile_keeps_text_only_and_its_hash_is_unchanged():
    from app.egress_proxy.profile import load_profile

    sealed = load_profile("sealed.reader")
    chat = [r for r in sealed.upstreams["model"].rules
            if r.method == "POST" and r.path == "/v1/chat/completions"]
    assert [(r.stream, r.body) for r in chat] == [(True, "openai.text_only")]
    assert sealed.hash == "8f679ea198718030af507d31b323ef6b05735694f4e596d2ba361ca651865770"


def test_the_sealed_guard_still_refuses_connect():
    from app.egress_proxy.binding import build_workload
    from app.egress_proxy.policy import Request, decide
    from tests.egress_proxy_harness import VECTORS
    workload = build_workload(VECTORS.binding, {k: "tok" for k in ("MC_TOKEN_VECTOR_WORKLOAD",)})
    assert decide(Request(method="CONNECT", target="example.com:443",
                          headers=[("host", "example.com:443")]), workload).reason == "egress_connect_refused"


def test_a_chat_full_of_pictures_still_fits_through_the_guard():
    """omp resends the pictures of a chat's history: what it may send at most
    the guard must take, or the chat is refused for good."""
    from app.egress_proxy.body_filters import MAX_IMAGES, MAX_REQUEST_PIXELS
    from app.services.place_template import (
        IMAGE_BUDGET, OMP_PICTURE_BYTES, OMP_PICTURE_SIDE, place_env,
    )

    assert place_env("m")["OMP_IMAGE_COUNT_BUDGET"] == str(IMAGE_BUDGET)
    assert IMAGE_BUDGET <= MAX_IMAGES
    assert IMAGE_BUDGET * OMP_PICTURE_SIDE ** 2 <= MAX_REQUEST_PIXELS
    room = pp.PLACE_PROFILE.upstreams["model"].limits.max_request_body
    room_for_words = 3 * 1024 * 1024
    assert IMAGE_BUDGET * OMP_PICTURE_BYTES * 4 / 3 + room_for_words <= room
