"""Proof of access at the gateway (access.py) in its three modes: `off` is
the gateway as it was, `report` lets everything pass and says once who came
without proof, `enforce` refuses it. Real PipeBrowser + CdpGateway against the
fake Chromium, like test_agent_browser.py."""
import asyncio
import json
import logging
import os
import shutil
import sys
import tempfile
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
import websockets

sys.path.insert(0, str(Path(__file__).parent))

from access import ADMIN_HEADER, DIGEST_HEADER, TOKEN_HEADER, Access, digest_of  # noqa: E402
from agent_browser import PipeBrowser, chromium_command  # noqa: E402
from cdp_gateway import CdpGateway, start_server  # noqa: E402

FAKE = [sys.executable, str(Path(__file__).parent / "fake_pipe_chromium.py")]
KEY = "admin-key-" + "k" * 40
ALPHA, BETA = "alpha-token-" + "a" * 32, "beta-token-" + "b" * 32
ADMIN = {ADMIN_HEADER: KEY}
A_ID, B_ID = f"agent:{uuid.uuid4()}", f"agent:{uuid.uuid4()}"


@asynccontextmanager
async def running(mode, *, clients=True):
    home = tempfile.mkdtemp(prefix="ac-", dir="/tmp")
    browser = PipeBrowser(chromium_command([], binary=FAKE), os.path.join(home, "devtools.sock"))
    await browser.start()
    gateway = CdpGateway(upstream_socket=browser.socket_path, access=Access(mode, digest_of(KEY)))
    task = asyncio.ensure_future(gateway.run_watcher(asyncio.Event()))
    server = await start_server(gateway, host="127.0.0.1", port=0)
    port = server.sockets[0].getsockname()[1]
    try:
        while (await call(port, "/mc/health"))[0] != 200:
            await asyncio.sleep(0.02)
        if clients:
            assert (await register(port, A_ID, ALPHA, "alpha"))[0] == 201
            assert (await register(port, B_ID, BETA, "beta"))[0] == 201
        yield port
    finally:
        task.cancel()
        server.close()
        await browser.close()
        shutil.rmtree(home, ignore_errors=True)


async def call(port, path, method="GET", headers=None):
    async with httpx.AsyncClient(trust_env=False) as client:
        r = await client.request(method, f"http://127.0.0.1:{port}{path}", headers=headers or {})
    return r.status_code, (r.json() if "json" in r.headers.get("content-type", "") else r.text)


async def raw(port, target, headers=None):
    """A GET with exactly this target; an HTTP client would tidy it up."""
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    lines = [f"GET {target} HTTP/1.1", f"Host: 127.0.0.1:{port}", *(f"{k}: {v}" for k, v in (headers or {}).items())]
    writer.write(("\r\n".join(lines) + "\r\n\r\n").encode())
    head, _, body = (await asyncio.wait_for(reader.read(), 5)).partition(b"\r\n\r\n")
    writer.close()
    return int(head.split(b" ")[1]), body.decode()


async def register(port, client_id, token, agent=None, headers=None):
    return await call(port, f"/mc/clients/{client_id}" + (f"?agent={agent}" if agent else ""), "PUT",
                      {DIGEST_HEADER: digest_of(token), **(ADMIN if headers is None else headers)})


def tok(token):
    return {TOKEN_HEADER: token}


async def ws_status(port, path, headers=None):
    try:
        async with websockets.connect(f"ws://127.0.0.1:{port}{path}", additional_headers=headers or {}):
            return 101
    except websockets.InvalidStatus as e:
        return e.response.status_code


async def command(port, method, params=None, headers=None, path=None):
    if path is None:
        path = "/devtools/browser/" + (await call(port, "/json/version", headers=headers))[1][
            "webSocketDebuggerUrl"].rsplit("/", 1)[1]
    async with websockets.connect(f"ws://127.0.0.1:{port}{path}", additional_headers=headers or {}) as ws:
        await ws.send(json.dumps({"id": 1, "method": method, "params": params or {}}))
        while True:
            reply = json.loads(await asyncio.wait_for(ws.recv(), 5))
            if reply.get("id") == 1:
                return reply


# ── settings ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("env", [
    {"CDP_GATEWAY_AUTH": "enforced"},                                     # typo
    {"CDP_GATEWAY_AUTH": "enforce"},                                      # nobody could manage it
    {"CDP_GATEWAY_AUTH": "report"},
    {"CDP_GATEWAY_AUTH": "off", "CDP_GATEWAY_ADMIN_DIGEST": KEY},          # the key instead of its digest
])
def test_a_wrong_setting_never_means_less_protection(env):
    with pytest.raises(ValueError) as err:
        Access.from_env(env)
    assert KEY not in str(err.value)


def test_default_is_off():
    assert Access.from_env({}).mode == "off"
    assert Access.from_env({"CDP_GATEWAY_AUTH": "", "CDP_GATEWAY_ADMIN_DIGEST": ""}).mode == "off"


# ── the three modes ────────────────────────────────────────────────────────

WITHOUT_PROOF = [
    ("GET", "/json/version", {}),
    ("GET", "/a/beta/json/list", {}),
    ("GET", "/json/list", {"X-MC-Agent": "beta"}),
    ("GET", "/json/list", tok("made-up-" + "x" * 32)),
    ("PUT", "/a/beta/json/new?about:blank", {}),
    ("GET", "/mc/targets", {}),
    ("GET", "/mc/sessions", {}),
    ("GET", "/mc/orphans", {}),
    ("GET", "/a/beta/mc/targets", {}),
    ("GET", "/mc/targets", tok(ALPHA)),                                   # a client is not MC
    ("GET", "/mc/targets", {ADMIN_HEADER: "wrong"}),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,expected", [("off", 200), ("report", 200), ("enforce", 401)])
async def test_requests_without_proof(mode, expected):
    async with running(mode) as port:
        for method, path, headers in WITHOUT_PROOF:
            assert (await call(port, path, method, headers))[0] == expected, (path, headers)
        assert await ws_status(port, "/devtools/page/P1") == (101 if expected == 200 else 401)
        made_up = f"/mc/sessions/{'x' * 43}?session={uuid.uuid4()}&agent=beta"
        assert (await call(port, made_up, "PUT"))[0] == (201 if expected == 200 else 401)
        assert (await call(port, "/mc/health"))[0] == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["off", "report", "enforce"])
async def test_mc_and_registered_clients_work_in_every_mode(mode):
    async with running(mode) as port:
        assert (await call(port, "/mc/targets", headers=ADMIN))[0] == 200
        assert await ws_status(port, "/devtools/page/P1", ADMIN) == 101
        status, tab = await call(port, "/a/alpha/json/new?about:blank", "PUT", tok(ALPHA))
        assert status == 200
        assert [t["id"] for t in (await call(port, "/a/alpha/json/list", headers=tok(ALPHA)))[1]] == [tab["id"]]
        assert await ws_status(port, f"/a/alpha/devtools/page/{tab['id']}", tok(ALPHA)) == 101
        [row] = (await call(port, "/mc/targets?agent=alpha", headers=ADMIN))[1]
        assert row["targetId"] == tab["id"]


@pytest.mark.asyncio
async def test_the_token_decides_who_it_is_not_the_label():
    async with running("enforce") as port:
        _s, tab = await call(port, "/a/beta/json/new?about:blank", "PUT", {**tok(ALPHA), "X-MC-Agent": "beta"})
        assert [t["agent"] for t in (await call(port, "/mc/targets", headers=ADMIN))[1]
                if t["targetId"] == tab["id"]] == ["alpha"]
        assert (await call(port, "/a/alpha/json/list", headers=tok(BETA)))[1] == []


@pytest.mark.asyncio
async def test_a_client_without_an_agent_is_its_own_owner():
    """How a chat with a place of its own will come in."""
    async with running("enforce") as port:
        chat = f"chat:{uuid.uuid4()}"
        assert (await register(port, chat, "chat-token-" + "c" * 32))[0] == 201
        mine = tok("chat-token-" + "c" * 32)
        _s, tab = await call(port, "/json/new?about:blank", "PUT", mine)
        assert "/a/" not in tab["webSocketDebuggerUrl"]
        assert [t["id"] for t in (await call(port, "/json/list", headers=mine))[1]] == [tab["id"]]
        [row] = [t for t in (await call(port, "/mc/targets", headers=ADMIN))[1] if t["targetId"] == tab["id"]]
        assert (row["client"], row["agent"], row["session"]) == (chat, None, None)


@pytest.mark.asyncio
async def test_a_session_address_registered_by_mc_is_a_proof():
    async with running("enforce") as port:
        session, token = uuid.uuid4(), "s" * 43
        # The token travels in the header, `-` holds its place in the address.
        assert (await call(port, f"/mc/sessions/-?session={session}&agent=alpha", "PUT", {**ADMIN, **tok(token)}))[0] == 201
        assert (await call(port, f"/s/{token}/json/version"))[0] == 200
        assert (await call(port, f"/s/{'t' * 43}/json/version"))[0] == 404
        assert (await call(port, f"/s/{token}/mc/targets"))[0] == 401
        assert (await call(port, "/mc/sessions/-/snapshot", headers={**ADMIN, **tok(token)}))[0] == 204
        assert (await call(port, "/mc/sessions/-", "DELETE", ADMIN))[0] == 400
        assert (await call(port, "/mc/sessions/-", "DELETE", {**ADMIN, **tok(token)}))[0] == 200
        assert (await call(port, f"/s/{token}/json/version"))[0] == 404


@pytest.mark.asyncio
async def test_without_a_key_the_gateway_is_as_it_was_and_registers_nobody():
    gateway = CdpGateway()
    server = await start_server(gateway, host="127.0.0.1", port=0)
    port = server.sockets[0].getsockname()[1]
    assert (await call(port, "/mc/targets"))[0] == 200
    assert (await register(port, A_ID, ALPHA, "alpha"))[0] == 503
    assert gateway.access.clients == {}
    server.close()


# ── only the shapes the gateway knows ──────────────────────────────────────

# Each of these must be answered by the gateway's own rule (filtered, or 404),
# never handed to the browser as it came.
ODD_SPELLINGS = [
    "//json/list", "///json/list", "/json//list", "//json", "/json//", "/json/list//", "/./json/list",
    "/x/../json/list", "/json/./list", "/json/%6cist", "/%6ason/list", "/JSON/list", "/json/List", "/json/list;x",
    "/json/list/x", "/json/protocol", "/json/anything", "/json/close", "/json/close/", "/json/close/a/b",
    "/json/activate/P1%2f", "/jsonx", "/", "/devtools/page/P1", "/mc", "/mc/unknown", "//mc/targets",
]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["off", "report", "enforce"])
async def test_unknown_shapes_are_not_passed_on(mode):
    async with running(mode) as port:
        assert (await call(port, "/a/beta/json/new?about:blank", "PUT", tok(BETA)))[0] == 200
        for prefix in ("", "/a/alpha"):
            for path in ODD_SPELLINGS:
                status, body = await raw(port, prefix + path, tok(ALPHA))
                refused = 401 if mode == "enforce" and path.startswith("/mc/") else 404
                assert status == refused, (prefix + path, status, body[:200])


@pytest.mark.asyncio
async def test_known_shapes_still_pass():
    async with running("enforce") as port:
        _s, tab = await call(port, "/a/alpha/json/new?about:blank", "PUT", tok(ALPHA))
        for path in ("/json", "/json/", "/json/list", "/json/list/", "/json/list?t=1"):
            status, body = await raw(port, "/a/alpha" + path, tok(ALPHA))
            assert status == 200 and [t["id"] for t in json.loads(body)] == [tab["id"]], path
        # Playwright asks with the trailing slash.
        for path in ("/json/version", "/json/version/", f"/json/activate/{tab['id']}", f"/json/close/{tab['id']}"):
            assert (await raw(port, "/a/alpha" + path, tok(ALPHA)))[0] == 200, path


@pytest.mark.asyncio
async def test_a_websocket_opens_only_on_a_devtools_address():
    async with running("enforce") as port:
        for path in ("//devtools/page/P1", "/devtools//page/P1", "/devtools/page//P1", "/devtools/page/P1/x",
                     "/x/devtools/page/P1", "/devtools/page/", "/devtools/other/P1", "/a/alpha//devtools/page/P1"):
            assert await ws_status(port, path, tok(ALPHA)) == 404, path
        assert await ws_status(port, "/devtools/page/P1", tok(ALPHA)) == 101


# ── the register ───────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_only_mc_manages_clients_in_every_mode():
    for mode in ("off", "report", "enforce"):
        async with running(mode, clients=False) as port:
            for headers in ({}, tok(ALPHA), {ADMIN_HEADER: "wrong"}):
                assert (await register(port, A_ID, ALPHA, "alpha", headers))[0] == 401
                assert (await call(port, "/mc/clients", headers=headers))[0] == 401
                assert (await call(port, "/mc/access", headers=headers))[0] == 401
            assert (await call(port, "/mc/clients", headers=ADMIN))[1] == []


@pytest.mark.asyncio
async def test_register_is_idempotent_and_replaces_a_new_token():
    async with running("enforce") as port:
        assert (await register(port, A_ID, ALPHA, "alpha"))[1] == {"result": "exists"}
        assert (await register(port, A_ID, "new-" + "n" * 40, "alpha"))[1] == {"result": "replaced"}
        assert (await call(port, "/json/version", headers=tok(ALPHA)))[0] == 401
        assert (await call(port, "/json/version", headers=tok("new-" + "n" * 40)))[0] == 200
        assert (await register(port, A_ID, BETA, "alpha"))[0] == 400          # beta's token
        assert (await register(port, "agent:x", ALPHA))[0] == 400
        assert (await register(port, B_ID, BETA, "no/slug"))[0] == 400
        assert (await call(port, f"/mc/clients/{A_ID}", "PUT", ADMIN))[0] == 400


@pytest.mark.asyncio
async def test_removing_a_client_cuts_its_connections():
    async with running("enforce") as port:
        ws = await websockets.connect(f"ws://127.0.0.1:{port}/devtools/page/P1", additional_headers=tok(ALPHA))
        other = await websockets.connect(f"ws://127.0.0.1:{port}/devtools/page/P1", additional_headers=tok(BETA))
        assert (await call(port, f"/mc/clients/{A_ID}", "DELETE", ADMIN))[1] == {"closedConnections": 1}
        with pytest.raises(websockets.ConnectionClosed):
            await asyncio.wait_for(ws.recv(), 5)
        assert (await call(port, "/json/version", headers=tok(ALPHA)))[0] == 401
        await other.send(json.dumps({"id": 1, "method": "Test.echo"}))
        assert json.loads(await asyncio.wait_for(other.recv(), 5))["id"] == 1
        await other.close()


# ── the report ─────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_each_sender_is_logged_once_and_without_secrets(caplog):
    caplog.set_level(logging.INFO)
    async with running("report") as port:
        wrong = "wrong-token-" + "w" * 32
        for _ in range(3):
            await call(port, "/a/beta/json/list?hidden=in-the-address")
            await call(port, "/json/list", headers=tok(wrong))
            await call(port, f"/mc/sessions/{'q' * 43}")
            await call(port, "/json/list", headers=tok(ALPHA))               # proven: never reported
        report = (await call(port, "/mc/access", headers=ADMIN))[1]
        assert report["mode"] == "report"
        assert sorted((r["area"], r["claim"], r["count"]) for r in report["withoutProof"]) == [
            ("browser", "beta", 3), ("browser", "nobody (unknown token)", 3), ("manage", "nobody", 3)]
        # Not httpx's own lines: those are the test client's.
        logged = [r.getMessage() for r in caplog.records if r.name in ("cdp_gateway", "agent_browser")]
        lines = [line for line in logged if "without proof" in line]
        assert len(lines) == 3
        everything = "\n".join(logged) + json.dumps(report)
        for secret in (KEY, ALPHA, BETA, wrong, "q" * 43, "in-the-address"):
            assert secret not in everything


def test_the_report_does_not_grow_with_made_up_names():
    access = Access("report", digest_of(KEY))
    for i in range(3000):
        access.note("browser", "10.0.0.9", f"name-{i}")
    assert len(access.as_json()["withoutProof"]) <= 501


# ── no second control channel ──────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["off", "report", "enforce"])
async def test_a_client_cannot_open_a_channel_past_the_gateway(mode):
    async with running(mode) as port:
        for method in ("Target.exposeDevToolsProtocol", "Target.sendMessageToTarget"):
            reply = await command(port, method, {"targetId": "P1"}, tok(ALPHA))
            assert ("error" in reply) is (mode == "enforce"), method
            assert "error" not in await command(port, method, {"targetId": "P1"}, ADMIN)
        assert "result" in await command(port, "Test.echo", {}, tok(ALPHA))


@pytest.mark.asyncio
async def test_credentials_do_not_travel_on_to_the_browser(monkeypatch):
    heads = []
    original = PipeBrowser._serve_websocket

    async def spy(self, reader, writer, head, request):
        heads.append(head)
        await original(self, reader, writer, head, request)

    monkeypatch.setattr(PipeBrowser, "_serve_websocket", spy)
    async with running("enforce") as port:
        await ws_status(port, "/devtools/page/P1", tok(ALPHA))
        await ws_status(port, "/devtools/page/P1", ADMIN)
    joined = b"".join(heads)
    assert joined and ALPHA.encode() not in joined and KEY.encode() not in joined
