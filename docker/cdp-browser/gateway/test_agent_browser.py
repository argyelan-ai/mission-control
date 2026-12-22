"""The browser is driven over a pipe, and nothing that runs INSIDE it can use
the gateway. A real `PipeBrowser` + `CdpGateway` against a fake Chromium that
speaks the pipe protocol (fake_pipe_chromium.py); the real Chromium is covered
by ../test_control_access.sh in CI."""
import asyncio
import json
import os
import shutil
import sys
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
import websockets

sys.path.insert(0, str(Path(__file__).parent))

from agent_browser import PipeBrowser, chromium_command  # noqa: E402
from cdp_gateway import CdpGateway, start_server  # noqa: E402

FAKE = [sys.executable, str(Path(__file__).parent / "fake_pipe_chromium.py")]


@asynccontextmanager
async def running(*, refuse_local_peers=False, watcher=False):
    # Short path: a unix socket path is limited to ~104 bytes on macOS.
    home = tempfile.mkdtemp(prefix="ab-", dir="/tmp")
    browser = PipeBrowser(chromium_command(["--flag"], binary=FAKE), os.path.join(home, "devtools.sock"))
    await browser.start()
    gateway = CdpGateway(upstream_socket=browser.socket_path, refuse_local_peers=refuse_local_peers)
    stop = asyncio.Event()
    task = asyncio.ensure_future(gateway.run_watcher(stop)) if watcher else None
    server = await start_server(gateway, host="127.0.0.1", port=0)
    try:
        yield browser, server.sockets[0].getsockname()[1]
    finally:
        stop.set()
        if task:
            task.cancel()
        server.close()
        await browser.close()
        shutil.rmtree(home, ignore_errors=True)


async def get(port, path, method="GET"):
    async with httpx.AsyncClient(trust_env=False) as client:
        return await client.request(method, f"http://127.0.0.1:{port}{path}")


async def connect(port, prefix="", page=None):
    if page:
        return await websockets.connect(f"ws://127.0.0.1:{port}{prefix}/devtools/page/{page}", max_size=None)
    url = (await get(port, f"{prefix}/json/version")).json()["webSocketDebuggerUrl"]
    return await websockets.connect(url, max_size=None)


async def call(ws, msg_id, method, params=None, session=None):
    """(reply, events seen before it)"""
    msg = {"id": msg_id, "method": method, "params": params or {}}
    if session:
        msg["sessionId"] = session
    await ws.send(json.dumps(msg))
    events = []
    while True:
        reply = json.loads(await asyncio.wait_for(ws.recv(), 5))
        if reply.get("id") == msg_id:
            return reply, events
        events.append(reply)


# ── flags ──────────────────────────────────────────────────────────────────


def test_a_debug_port_can_not_be_switched_on_again_by_a_flag():
    cmd = chromium_command([
        "--headless=new", "--remote-debugging-port=9222", "--remote-debugging-address=0.0.0.0",
        "--remote-allow-origins=*", "--remote-debugging-io-pipes=5,6", "about:blank",
    ], binary=["chromium"])
    assert cmd == ["chromium", "--remote-debugging-pipe", "--headless=new", "about:blank"]


# ── DevTools shapes over the pipe ──────────────────────────────────────────


@pytest.mark.asyncio
async def test_http_shapes_match_chromiums_debug_port():
    async with running() as (_browser, port):
        version = (await get(port, "/json/version")).json()
        assert version["Browser"] == "Fake/1" and version["User-Agent"] == "UA"
        assert version["webSocketDebuggerUrl"].startswith(f"ws://127.0.0.1:{port}/devtools/browser/")
        # Chromium refuses to open a tab on a GET.
        assert (await get(port, "/json/new?about:blank")).status_code == 405
        new = (await get(port, "/json/new?https%3A%2F%2Fexample.com%2F%3Fa%3D1", "PUT")).json()
        assert new["url"] == "https://example.com/?a=1" and new["type"] == "page"
        # Newest first, as Chromium lists them (the live view opens the first).
        listed = (await get(port, "/json/list")).json()
        assert [t["id"] for t in listed] == [new["id"], "P1"]
        assert listed[0]["webSocketDebuggerUrl"].endswith(f"/devtools/page/{new['id']}")
        assert (await get(port, f"/json/close/{new['id']}")).status_code == 200
        assert [t["id"] for t in (await get(port, "/json")).json()] == ["P1"]
        assert (await get(port, "/json/nope")).status_code == 404


@pytest.mark.asyncio
async def test_unknown_browser_or_page_is_refused_before_the_upgrade():
    async with running() as (_browser, port):
        for path in ("/devtools/browser/other", "/devtools/page/other", "/devtools/other"):
            with pytest.raises(websockets.InvalidStatus) as err:
                await websockets.connect(f"ws://127.0.0.1:{port}{path}")
            assert err.value.response.status_code == 404


@pytest.mark.asyncio
async def test_two_clients_with_the_same_ids_get_their_own_answers():
    async with running() as (_browser, port):
        a, b = await connect(port), await connect(port)
        await a.send(json.dumps({"id": 1, "method": "Test.echo", "params": {"who": "a"}}))
        await b.send(json.dumps({"id": 1, "method": "Test.echo", "params": {"who": "b"}}))
        ra, rb = json.loads(await a.recv()), json.loads(await b.recv())
        assert ra["result"]["params"] == {"who": "a"} and rb["result"]["params"] == {"who": "b"}
        # A browser-level client never sees the session the bridge gave it.
        assert "sessionId" not in ra
        await a.close()
        await b.close()


@pytest.mark.asyncio
async def test_events_reach_only_the_client_that_owns_the_session():
    async with running() as (_browser, port):
        a, b = await connect(port), await connect(port)
        reply, events = await call(a, 1, "Target.attachToTarget", {"targetId": "P1", "flatten": True})
        session = reply["result"]["sessionId"]
        assert [e["method"] for e in events] == ["Target.attachedToTarget"]
        _reply, events = await call(a, 2, "Test.event", {"n": 1}, session)
        assert events == [{"method": "Test.happened", "params": {"n": 1}, "sessionId": session}]
        # Somebody else's session is as unknown as it is on a real port.
        reply, events = await call(b, 1, "Test.echo", session=session)
        assert reply["error"]["code"] == -32001 and reply["sessionId"] == session and events == []
        await a.close()
        await b.close()


@pytest.mark.asyncio
async def test_page_socket_speaks_without_session_ids_and_ends_with_its_tab():
    async with running() as (_browser, port):
        page = await connect(port, page="P1")
        reply, events = await call(page, 1, "Test.event", {"n": 2})
        assert "sessionId" not in reply and events == [{"method": "Test.happened", "params": {"n": 2}}]
        browser_ws = await connect(port)
        await call(browser_ws, 1, "Target.closeTarget", {"targetId": "P1"})
        with pytest.raises(websockets.ConnectionClosed):
            await asyncio.wait_for(page.recv(), 5)
        await browser_ws.close()


@pytest.mark.asyncio
async def test_large_fragmented_and_malformed_messages():
    async with running() as (_browser, port):
        ws = await connect(port)
        big = "x" * (3 * 1024 * 1024)
        reply, _ = await call(ws, 1, "Test.echo", {"big": big})
        assert reply["result"]["params"]["big"] == big
        text = json.dumps({"id": 2, "method": "Test.echo", "params": {"t": "ä✓😀"}})
        await ws.send([text[:20], text[20:]])
        assert json.loads(await ws.recv())["result"]["params"] == {"t": "ä✓\U0001f600"}
        for bad in ("no json", "[]", '{"id":"1","method":"Test.echo"}', '{"id":3}'):
            await ws.send(bad)
            assert json.loads(await asyncio.wait_for(ws.recv(), 5))["error"]["code"] in (-32700, -32600)
        # ... and the connection still works.
        assert "result" in (await call(ws, 4, "Test.echo"))[0]
        await ws.close()


@pytest.mark.asyncio
async def test_a_client_that_leaves_takes_its_sessions_with_it():
    async with running() as (_browser, port):
        a, b = await connect(port), await connect(port)
        before = (await call(b, 1, "Test.echo"))[0]["result"]["sessions"]
        assert len(before) == 2
        await a.close()
        for i in range(2, 50):
            left = (await call(b, i, "Test.echo"))[0]["result"]["sessions"]
            if len(left) == 1:
                break
            await asyncio.sleep(0.05)
        assert len(left) == 1
        await b.close()


@pytest.mark.asyncio
async def test_a_closing_client_leaves_no_errors_and_no_open_commands(caplog):
    async with running() as (browser, port):
        ws = await connect(port)
        await ws.send(json.dumps({"id": 1, "method": "Test.silent"}))
        # Events that arrive while the close is under way have no reader any more.
        for i in range(2, 200):
            await ws.send(json.dumps({"id": i, "method": "Test.event", "params": {"pad": "x" * 2000}}))
        await ws.close()
        for _ in range(100):
            if not browser._owner:
                break
            await asyncio.sleep(0.05)
        await asyncio.sleep(0.1)
        assert browser._owner == {} and browser._pending == {}
        assert [r.getMessage() for r in caplog.records if r.levelname == "ERROR"] == []


# ── lifecycle ──────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_browser_exit_is_reported_and_a_stop_closes_it_properly():
    async with running() as (browser, port):
        ws = await connect(port)
        await ws.send(json.dumps({"id": 1, "method": "Test.crash"}))
        assert await asyncio.wait_for(browser.wait(), 5) == 9
    async with running() as (browser, _port):
        await browser.close()
        assert browser.returncode == 0  # Browser.close, not a signal


def test_socket_is_private_to_the_user():
    async def check():
        async with running() as (browser, _port):
            assert os.stat(browser.socket_path).st_mode & 0o077 == 0
    asyncio.run(check())


# ── who may talk to the gateway ────────────────────────────────────────────


@pytest.mark.asyncio
async def test_connections_from_the_browsers_own_host_only_get_the_health_check():
    async with running(refuse_local_peers=True, watcher=True) as (_browser, port):
        for _ in range(50):
            health = await get(port, "/mc/health")
            if health.status_code == 200:
                break
            await asyncio.sleep(0.05)
        assert health.status_code == 200
        for method, path in (
            ("GET", "/json/version"), ("GET", "/json/list"), ("PUT", "/json/new?about:blank"),
            ("GET", "/a/alpha/json/version"), ("GET", "/mc/targets"), ("GET", "/mc/sessions"),
            ("POST", "/mc/orphans/close?session=0"), ("POST", "/mc/health"), ("GET", "/a/x/mc/health"),
        ):
            assert (await get(port, path, method)).status_code == 403, path
        with pytest.raises(websockets.InvalidStatus) as err:
            await websockets.connect(f"ws://127.0.0.1:{port}/devtools/page/P1")
        assert err.value.response.status_code == 403


@pytest.mark.parametrize("peer,local,refused", [
    ("127.0.0.1", "127.0.0.1", True),
    ("127.8.9.1", "127.0.0.1", True),
    ("::1", "::1", True),
    ("::ffff:127.0.0.1", "::ffff:127.0.0.1", True),
    ("10.1.0.5", "10.1.0.5", True),     # own container address
    ("::ffff:10.1.0.5", "10.1.0.5", True),
    ("10.1.0.6", "10.1.0.5", False),    # another container
    (None, "10.1.0.5", True),           # unknown: refuse
])
def test_local_peer_rule(peer, local, refused):
    from cdp_gateway import is_local_peer
    assert is_local_peer(peer, local) is refused


@pytest.mark.asyncio
async def test_health_is_red_when_the_browser_stops_answering(monkeypatch):
    """The 13.09.2026 failure: the watcher connection stays open while no
    command is answered any more."""
    import cdp_gateway
    monkeypatch.setattr(cdp_gateway, "_HEALTH_DEADLINE", 0.3)
    async with running(watcher=True) as (browser, port):
        for _ in range(50):
            if (await get(port, "/mc/health")).status_code == 200:
                break
            await asyncio.sleep(0.05)
        monkeypatch.setattr(browser, "_write", lambda msg: None)
        assert (await get(port, "/mc/health")).status_code == 503
