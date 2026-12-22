#!/usr/bin/env python3
"""Runs the agent browser: Chromium on a pipe, the cdp-gateway in front of it.

Chromium is started with `--remote-debugging-pipe`: it takes DevTools commands
on two inherited file descriptors and listens on no port at all. `PipeBrowser`
owns that pipe and offers the shapes of Chromium's own debug port
(`/json/version`, `/json/list`, `/json/new`, `/json/activate`, `/json/close`,
`/devtools/browser|page/<id>`) on a unix socket only this container's user can
open. `CdpGateway` uses that socket as its upstream; port 9300 is the only way
to the browser from outside, and the gateway refuses connections that come
from this container itself (see `is_local_peer`), so nothing rendered in the
browser can be a client of it.

One pipe carries every client. Each client gets a DevTools session of its own
(a browser session for `/devtools/browser/`, a page session for
`/devtools/page/`), message ids are renumbered on the way in and restored on
the way out, and an event goes to the client that owns the session it names. A
session id a client does not own is unknown to it, as on a real port.

One `PipeBrowser` is one Chromium with its own socket: several of them can
stand behind the gateway without another port.

Usage (the container's entrypoint): agent_browser.py <chromium flags>
"""
from __future__ import annotations

import asyncio
import itertools
import json
import logging
import os
import signal
import sys
import uuid
from asyncio.streams import FlowControlMixin
from contextlib import suppress
from typing import Optional
from urllib.parse import unquote

from websockets.frames import Opcode
from websockets.protocol import State
from websockets.server import ServerProtocol

from access import Access
from cdp_gateway import (
    _MAX_HEAD_BYTES,
    RESTRICTED_HEADER,
    CdpGateway,
    HttpRequest,
    _close_writer,
    _read_head,
    _respond,
    parse_request_head,
    start_server,
)

logger = logging.getLogger("agent_browser")

CHROMIUM = ["chromium-browser"]
SOCKET_PATH = os.environ.get("AGENT_BROWSER_SOCKET", "/tmp/agent-browser/devtools.sock")

_READ_CHUNK = 64 * 1024
_CALL_TIMEOUT = 10.0
# Time for `Browser.close` (it writes cookies and storage to disk) before the
# process is killed; must fit into docker's 10 s stop grace period.
_CLOSE_TIMEOUT = 6.0
# A client that stopped reading is cut at this backlog, like Chromium's own
# debug server does it (256 MiB there).
_MAX_CLIENT_BACKLOG = 256 * 1024 * 1024

# DevTools answers for messages Chromium never gets to see.
_PARSE_ERROR = -32700
_INVALID_REQUEST = -32600
_SESSION_NOT_FOUND = -32001
_NOT_ALLOWED = -32000

# Refused on a connection the gateway marks as restricted: the first hands a
# page a control channel of its own, the second wraps any command in a string.
_RESTRICTED_METHODS = frozenset({"Target.exposeDevToolsProtocol", "Target.sendMessageToTarget"})


def chromium_command(flags: list[str], *, binary: Optional[list[str]] = None) -> list[str]:
    """The Chromium command line. Flags that would open a debug port (or
    change the pipe) are dropped, so an old or edited compose file cannot
    bring the port back."""
    kept = []
    for flag in flags:
        if flag.startswith(("--remote-debugging-", "--remote-allow-origins")):
            logger.warning("agent_browser: ignoring %s, the browser is driven over a pipe", flag)
        else:
            kept.append(flag)
    return [*(binary or CHROMIUM), "--remote-debugging-pipe", *kept]


class BrowserError(RuntimeError):
    """Chromium refused one of the bridge's own commands, or is gone."""


class _PipeReader(asyncio.Protocol):
    """Splits the NUL-separated messages of the pipe."""

    def __init__(self, on_message):
        self._on_message = on_message
        self._parts: list[bytes] = []

    def data_received(self, data: bytes) -> None:
        first, *rest = data.split(b"\0")
        self._parts.append(first)
        for part in rest:
            message, self._parts = b"".join(self._parts), [part]
            try:
                self._on_message(json.loads(message))
            except Exception:  # noqa: BLE001 - one odd message must not end the pipe
                logger.exception("agent_browser: could not handle a message from Chromium")


class _Client:
    """One WebSocket connection: its root session and how to write to it."""

    def __init__(self, writer: asyncio.StreamWriter, protocol: ServerProtocol, root: str, restricted: bool = False):
        self.root = root
        self.restricted = restricted
        self._writer = writer
        self._protocol = protocol

    def send(self, message: dict) -> None:
        if self._protocol.state is not State.OPEN:
            return  # closing: nobody reads this any more
        self._protocol.send_text(json.dumps(message).encode())
        self.flush()

    def flush(self) -> None:
        for data in self._protocol.data_to_send():
            if data:
                self._writer.write(data)
            elif self._writer.can_write_eof():
                with suppress(OSError):
                    self._writer.write_eof()
        if self._writer.transport.get_write_buffer_size() > _MAX_CLIENT_BACKLOG:
            logger.warning("agent_browser: cutting a client that stopped reading")
            self._writer.transport.abort()

    def close(self, reason: str) -> None:
        if self._protocol.state is State.OPEN:
            self._protocol.send_close(1000, reason)
            self.flush()


class PipeBrowser:
    def __init__(self, command: list[str], socket_path: str = SOCKET_PATH):
        self.socket_path = socket_path
        self.browser_id = str(uuid.uuid4())
        self._command = command
        self._ids = itertools.count(1)
        # id on the pipe -> the bridge's own future, or (client, its own id).
        self._pending: dict[int, asyncio.Future | tuple[_Client, int]] = {}
        self._owner: dict[str, _Client] = {}  # session id -> client
        self._order = itertools.count()
        self._created: dict[str, int] = {}  # target id -> order of appearance
        self._process: Optional[asyncio.subprocess.Process] = None
        self._pipe: Optional[asyncio.StreamWriter] = None
        self._server: Optional[asyncio.Server] = None

    # ── lifecycle ──────────────────────────────────────────────────────────

    async def start(self) -> None:
        """Start Chromium and open the socket once it answers."""
        loop = asyncio.get_running_loop()
        # Chromium reads commands on fd 3 and writes answers on fd 4. The four
        # ends are opened first, so 3 and 4 are taken here and cannot be a
        # descriptor subprocess needs for itself between fork and exec.
        child_in, commands = os.pipe()
        answers, child_out = os.pipe()

        def _place_pipe() -> None:
            source, sink = os.dup(child_in), os.dup(child_out)
            os.dup2(source, 3)
            os.dup2(sink, 4)

        try:
            self._process = await asyncio.create_subprocess_exec(
                *self._command, stdin=asyncio.subprocess.DEVNULL, preexec_fn=_place_pipe, pass_fds=(3, 4),
            )
        finally:
            os.close(child_in)
            os.close(child_out)
        transport, protocol = await loop.connect_write_pipe(FlowControlMixin, os.fdopen(commands, "wb", 0))
        self._pipe = asyncio.StreamWriter(transport, protocol, None, loop)
        await loop.connect_read_pipe(lambda: _PipeReader(self._from_browser), os.fdopen(answers, "rb", 0))

        await self.call("Target.setDiscoverTargets", {"discover": True}, timeout=30.0)
        os.makedirs(os.path.dirname(self.socket_path), mode=0o700, exist_ok=True)
        previous = os.umask(0o177)
        try:
            self._server = await asyncio.start_unix_server(
                self._handle_connection, self.socket_path, limit=_MAX_HEAD_BYTES,
            )
        finally:
            os.umask(previous)

    @property
    def returncode(self) -> Optional[int]:
        return self._process.returncode if self._process else None

    async def wait(self) -> int:
        return await self._process.wait()

    async def close(self) -> None:
        """End Chromium the way that keeps its profile: `Browser.close`, then
        a kill if it does not go."""
        if self._server is not None:
            self._server.close()
        if self._process is None or self.returncode is not None:
            return
        with suppress(BrowserError, asyncio.TimeoutError):
            await self.call("Browser.close", timeout=_CLOSE_TIMEOUT / 2)
        try:
            await asyncio.wait_for(self.wait(), _CLOSE_TIMEOUT / 2)
        except asyncio.TimeoutError:
            logger.warning("agent_browser: Chromium did not close in time, killing it")
            with suppress(ProcessLookupError):
                self._process.kill()
            await self.wait()

    # ── the pipe ───────────────────────────────────────────────────────────

    def _write(self, message: dict) -> None:
        self._pipe.write(json.dumps(message).encode() + b"\0")

    async def call(self, method: str, params: Optional[dict] = None, *, timeout: float = _CALL_TIMEOUT) -> dict:
        """One command of the bridge's own."""
        msg_id = next(self._ids)
        reply = self._pending[msg_id] = asyncio.get_running_loop().create_future()
        try:
            self._write({"id": msg_id, "method": method, "params": params or {}})
            message = await asyncio.wait_for(reply, timeout)
        finally:
            self._pending.pop(msg_id, None)
        if "error" in message:
            raise BrowserError(f"{method}: {message['error'].get('message')}")
        return message.get("result") or {}

    def _from_browser(self, message: dict) -> None:
        if "id" in message:
            waiting = self._pending.pop(message["id"], None)
            if isinstance(waiting, tuple):
                client, message["id"] = waiting
                self._to_client(client, message)
            elif waiting is not None and not waiting.done():
                waiting.set_result(message)
            return

        method, params = message.get("method"), message.get("params") or {}
        client = self._owner.get(message.get("sessionId"))
        if client is None:
            # The bridge's own root connection.
            if method == "Target.targetCreated":
                target = params["targetInfo"]["targetId"]
                if target not in self._created:
                    self._created[target] = next(self._order)
            elif method == "Target.targetDestroyed":
                self._created.pop(params.get("targetId"), None)
            elif method == "Target.detachedFromTarget":
                # A page socket ends with its tab.
                gone = self._owner.pop(params.get("sessionId"), None)
                if gone is not None:
                    gone.close("target closed")
            return
        # A session opened inside a client's session is that client's too.
        # Chromium announces it before anything else happens on it.
        if method == "Target.attachedToTarget":
            self._owner[params["sessionId"]] = client
        elif method == "Target.detachedFromTarget":
            self._owner.pop(params.get("sessionId"), None)
        self._to_client(client, message)

    @staticmethod
    def _to_client(client: _Client, message: dict) -> None:
        if message.get("sessionId") == client.root:
            del message["sessionId"]
        client.send(message)

    def _from_client(self, client: _Client, raw: bytes) -> None:
        try:
            message = json.loads(raw)
        except ValueError:
            client.send({"error": {"code": _PARSE_ERROR, "message": "Message must be valid JSON"}})
            return
        if (
            not isinstance(message, dict)
            or type(message.get("id")) is not int
            or not isinstance(message.get("method"), str)
        ):
            client.send({"error": {"code": _INVALID_REQUEST, "message": "Message must have an id and a method"}})
            return
        session = message.get("sessionId")
        if session is None:
            session = client.root
        elif not isinstance(session, str) or self._owner.get(session) is not client:
            client.send({
                "id": message["id"], "sessionId": session,
                "error": {"code": _SESSION_NOT_FOUND, "message": "Session with given id not found."},
            })
            return
        if client.restricted and message["method"] in _RESTRICTED_METHODS:
            refused = {"id": message["id"], "error": {"code": _NOT_ALLOWED, "message": "Not allowed"}}
            client.send({**refused, "sessionId": session} if session != client.root else refused)
            return
        msg_id = next(self._ids)
        self._pending[msg_id] = (client, message["id"])
        self._write({**message, "id": msg_id, "sessionId": session})

    # ── the socket: the shapes of Chromium's debug port ────────────────────

    async def _handle_connection(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = await _read_head(reader)
            request = parse_request_head(head) if head else None
            if request is None:
                return
            if request.is_websocket_upgrade:
                await self._serve_websocket(reader, writer, head, request)
                return
            host = request.headers.get("Host") or "127.0.0.1"
            try:
                status, body = await self._http(request.method, request.target, host)
            except BrowserError as e:
                status, body = 404, str(e)
            except asyncio.TimeoutError:
                status, body = 504, "Chromium did not answer"
            is_text = isinstance(body, str)
            await _respond(
                writer, status, "text/plain" if is_text else "application/json",
                (body if is_text else json.dumps(body)).encode(), head_only=request.method == "HEAD",
            )
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        except Exception:  # noqa: BLE001 - one bad connection must never end the browser
            logger.exception("agent_browser: connection failed")
        finally:
            await _close_writer(writer)

    async def _http(self, method: str, target: str, host: str) -> tuple[int, dict | list | str]:
        path, _, query = target.partition("?")
        parts = path.strip("/").split("/")
        if parts[0] != "json" or len(parts) > 3:
            return 404, "Unknown command"
        command = parts[1] if len(parts) > 1 else "list"
        if command == "version":
            version = await self.call("Browser.getVersion")
            return 200, {
                "Browser": version.get("product"),
                "Protocol-Version": version.get("protocolVersion"),
                "User-Agent": version.get("userAgent"),
                "V8-Version": version.get("jsVersion"),
                "WebKit-Version": version.get("revision"),
                "webSocketDebuggerUrl": f"ws://{host}/devtools/browser/{self.browser_id}",
            }
        if command == "list":
            targets = (await self.call("Target.getTargets"))["targetInfos"]
            targets.sort(key=lambda t: self._created.get(t["targetId"], -1), reverse=True)
            return 200, [self._describe(t, host) for t in targets]
        if command == "new":
            if method != "PUT":
                return 405, "Using unsafe HTTP verb. Use PUT"
            created = await self.call("Target.createTarget", {"url": unquote(query) or "about:blank"})
            for t in (await self.call("Target.getTargets"))["targetInfos"]:
                if t["targetId"] == created["targetId"]:
                    return 200, self._describe(t, host)
            return 500, "Could not create new page"
        if command == "activate" and len(parts) == 3:
            await self.call("Target.activateTarget", {"targetId": parts[2]})
            return 200, "Target activated"
        if command == "close" and len(parts) == 3:
            await self.call("Target.closeTarget", {"targetId": parts[2]})
            return 200, "Target is closing"
        return 404, "Unknown command"

    @staticmethod
    def _describe(target: dict, host: str) -> dict:
        return {
            "id": target["targetId"],
            "type": target["type"],
            "title": target["title"],
            "url": target["url"],
            "description": "",
            "webSocketDebuggerUrl": f"ws://{host}/devtools/page/{target['targetId']}",
        }

    async def _open_root_session(self, path: str) -> Optional[str]:
        """The session behind a `/devtools/...` address; None = no such one."""
        parts = path.partition("?")[0].strip("/").split("/")
        if parts[0] != "devtools" or len(parts) != 3:
            return None
        if parts[1] == "browser" and parts[2] == self.browser_id:
            return (await self.call("Target.attachToBrowserTarget"))["sessionId"]
        if parts[1] == "page":
            attached = await self.call("Target.attachToTarget", {"targetId": parts[2], "flatten": True})
            return attached["sessionId"]
        return None

    async def _serve_websocket(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, head: bytes, req: HttpRequest,
    ) -> None:
        try:
            root = await self._open_root_session(req.target)
        except BrowserError:
            root = None
        if root is None:
            await _respond(writer, 404, "text/plain", b"No such target")
            return
        protocol = ServerProtocol(max_size=None)
        client = _Client(writer, protocol, root, restricted=req.headers.get(RESTRICTED_HEADER) is not None)
        try:
            protocol.receive_data(head)
            [request] = protocol.events_received()
            response = protocol.accept(request)
            protocol.send_response(response)
            client.flush()
            if response.status_code != 101:
                return
            self._owner[root] = client
            fragments: list[bytes] = []
            while data := await reader.read(_READ_CHUNK):
                protocol.receive_data(data)
                for frame in protocol.events_received():
                    if frame.opcode in (Opcode.TEXT, Opcode.BINARY, Opcode.CONT):
                        fragments.append(bytes(frame.data))
                        if frame.fin:
                            message, fragments = b"".join(fragments), []
                            self._from_client(client, message)
                client.flush()  # pongs, the answer to a close
                await self._pipe.drain()
        finally:
            for session in [s for s, c in self._owner.items() if c is client]:
                del self._owner[session]
            # Chromium does not answer what a detached session still waits for.
            for msg_id in [i for i, w in self._pending.items() if isinstance(w, tuple) and w[0] is client]:
                del self._pending[msg_id]
            # Ends everything the client opened on it, including contexts it
            # created with disposeOnDetach.
            self._write({"id": next(self._ids), "method": "Target.detachFromTarget", "params": {"sessionId": root}})


async def main(flags: list[str]) -> int:
    logging.basicConfig(level=logging.INFO)
    logging.getLogger("websockets").setLevel(logging.WARNING)  # a line per connection otherwise
    try:
        access = Access.from_env()
    except ValueError as e:
        # Not started half-protected: a typo must not mean "off".
        logger.error("agent_browser: %s", e)
        return 2
    stop = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)

    browser = PipeBrowser(chromium_command(flags))
    await browser.start()
    gateway = CdpGateway(upstream_socket=browser.socket_path, refuse_local_peers=True, access=access)
    watcher = asyncio.create_task(gateway.run_watcher(asyncio.Event()))
    server = await start_server(gateway)
    logger.info("agent_browser: Chromium is up, cdp-gateway listening (proof of access: %s)", access.mode)

    # Browser and gateway live and die together: the container ends with
    # either, and its restart policy brings both back.
    exited, stopping = asyncio.create_task(browser.wait()), asyncio.create_task(stop.wait())
    await asyncio.wait({exited, stopping}, return_when=asyncio.FIRST_COMPLETED)
    crashed = not stop.is_set()
    if crashed:
        logger.error("agent_browser: Chromium exited (%s)", browser.returncode)
    server.close()
    watcher.cancel()
    await browser.close()
    return 1 if crashed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1:])))
