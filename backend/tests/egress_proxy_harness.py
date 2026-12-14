"""Test harness for the egress guard's socket proxy (ADR-114 PR C).

No Docker: the guard listens on real Unix sockets in a short temp
directory, and the two upstreams are fake HTTP servers on Unix sockets too.
The guard's connector maps the binding's targets (``http://backend:8000``,
``http://192.0.2.10:8000``) to those sockets, so the guard still builds the
upstream request for the binding's host — it only dials a different socket.

Every byte the sealed side receives (``World.client_bytes``), every audit
line and everything the guard writes to stdout and its log are kept, so the
marker-token test can search all of it.
"""
from __future__ import annotations

import asyncio
import copy
import io
import json
import shutil
import tempfile
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path

import h11

from app.egress_proxy.binding import build_workload
from app.egress_proxy.profile import Profile, load_profile, parse_profile, PROFILES_DIR
from app.egress_proxy.server import AuditLog, Guard, ProxyConfig
from app.egress_proxy.vectors import load_vectors

VECTORS = load_vectors("sealed.reader")
MC_TARGET = ("backend", 8000)
MODEL_TARGET = ("192.0.2.10", 8000)
HOST = ("host", "127.0.0.1:18080")


def short_tmp() -> Path:
    # sun_path is 104 bytes on macOS: keep socket paths short.
    return Path(tempfile.mkdtemp(prefix="mce", dir="/tmp"))


def env_name(slug: str) -> str:
    return "MC_TOKEN_" + slug.upper().replace("-", "_")


def profile_with(mutate: Callable[[dict], None]) -> Callable[[str], Profile]:
    """A profile loader that serves ``sealed.reader`` with a change (shorter
    timeouts, smaller limits) and its own hash."""
    doc = json.loads((PROFILES_DIR / "sealed.reader.json").read_bytes())
    mutate(doc)
    profile = parse_profile(json.dumps(doc).encode())

    def loader(profile_id: str) -> Profile:
        assert profile_id == "sealed.reader"
        return profile

    return loader


# ── fake upstreams ──────────────────────────────────────────────────────


@dataclass
class StubRequest:
    method: str
    target: str
    headers: list[tuple[str, str]]
    body: bytes
    raw: bytes
    seq: int
    closed: asyncio.Event = field(default_factory=asyncio.Event)  # the guard closed its side
    finished: bool = False  # the stub sent its whole answer
    write_failed: bool = False


Handler = Callable[[StubRequest, "Responder"], Awaitable[None]]


class Responder:
    def __init__(self, writer: asyncio.StreamWriter) -> None:
        self.writer = writer
        self.conn = h11.Connection(h11.SERVER)
        # prime h11 with a request so it lets us send a response
        self.conn.receive_data(b"GET / HTTP/1.1\r\nhost: x\r\n\r\n")
        self.conn.next_event()
        self.conn.next_event()

    async def _w(self, data: bytes) -> None:
        self.writer.write(data)
        await self.writer.drain()

    async def head(self, status: int, headers: list[tuple[str, str]]) -> None:
        await self._w(self.conn.send(h11.Response(status_code=status, headers=headers)))

    async def data(self, data: bytes) -> None:
        await self._w(self.conn.send(h11.Data(data=data)))

    async def end(self) -> None:
        await self._w(self.conn.send(h11.EndOfMessage()))

    async def raw(self, data: bytes) -> None:
        await self._w(data)


class Stub:
    def __init__(self, path: Path, handler: Handler, events: list) -> None:
        self.path = path
        self.handler = handler
        self.events = events
        self.requests: list[StubRequest] = []
        self.connections = 0
        self._server: asyncio.AbstractServer | None = None
        self._tasks: set[asyncio.Task] = set()

    async def start(self) -> None:
        self._server = await asyncio.start_unix_server(self._serve, path=str(self.path))

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            for t in list(self._tasks):
                t.cancel()
            await asyncio.gather(*self._tasks, return_exceptions=True)
            self._server = None
        self.path.unlink(missing_ok=True)

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._tasks.add(asyncio.current_task())
        self.connections += 1
        conn = h11.Connection(h11.SERVER)
        raw = bytearray()
        try:
            req = None
            body = bytearray()
            while True:
                ev = conn.next_event()
                if ev is h11.NEED_DATA:
                    data = await reader.read(65536)
                    raw += data
                    conn.receive_data(data)
                    if not data and req is None:
                        return
                    continue
                if isinstance(ev, h11.Request):
                    req = ev
                elif isinstance(ev, h11.Data):
                    body += ev.data
                elif isinstance(ev, h11.EndOfMessage):
                    break
            sr = StubRequest(
                method=req.method.decode(), target=req.target.decode("latin-1"),
                headers=[(n.decode("latin-1"), v.decode("latin-1")) for n, v in req.headers.raw_items()],
                body=bytes(body), raw=bytes(raw), seq=len(self.events),
            )
            self.events.append(("upstream", sr.target))
            self.requests.append(sr)

            async def watch() -> None:
                try:
                    while await reader.read(65536):
                        pass
                except (ConnectionError, OSError):
                    pass
                sr.closed.set()

            watcher = asyncio.create_task(watch())
            try:
                await self.handler(sr, Responder(writer))
                sr.finished = True
            except (ConnectionError, OSError):
                sr.write_failed = True
            finally:
                watcher.cancel()
        except asyncio.CancelledError:
            pass
        finally:
            self._tasks.discard(asyncio.current_task())
            writer.close()


# ── handlers ────────────────────────────────────────────────────────────


def json_ok(body: bytes = b'{"ok":true}', extra: list[tuple[str, str]] | None = None) -> Handler:
    async def h(req: StubRequest, r: Responder) -> None:
        await r.head(200, [("content-type", "application/json"), ("content-length", str(len(body))),
                           *(extra or [])])
        await r.data(body)
        await r.end()
    return h


def sse(chunks: list[bytes], *, gates: list[asyncio.Event] | None = None, delay: float = 0.0,
        stall_after: int | None = None) -> Handler:
    """A slow SSE stream. Before chunk ``i`` (i >= 1) it waits for
    ``gates[i-1]`` if given, else ``delay`` seconds. ``stall_after`` = n:
    after n chunks it waits until the guard closes the connection."""
    async def h(req: StubRequest, r: Responder) -> None:
        await r.head(200, [("content-type", "text/event-stream"), ("cache-control", "no-cache")])
        for i, chunk in enumerate(chunks):
            if stall_after is not None and i == stall_after:
                await req.closed.wait()
                raise ConnectionResetError
            if i and gates:
                await gates[i - 1].wait()
            elif i and delay:
                await asyncio.sleep(delay)
            await r.data(chunk)
        await r.end()
    return h


def stall() -> Handler:
    async def h(req: StubRequest, r: Responder) -> None:
        await req.closed.wait()
        raise ConnectionResetError
    return h


def echo_auth(status: int, *, location: bool = False) -> Handler:
    """An upstream that echoes the credential it was sent — in its body and
    in headers — with the given status."""
    async def h(req: StubRequest, r: Responder) -> None:
        auth = dict(req.headers).get("authorization", "")
        body = json.dumps({"you_sent": auth, "headers": req.headers}).encode()
        headers = [("content-type", "application/json"), ("content-length", str(len(body))),
                   ("www-authenticate", auth), ("x-echo", auth), ("set-cookie", auth)]
        if location:
            headers.append(("location", "http://example.invalid/?t=" + auth.replace(" ", "+")))
        await r.head(status, headers)
        await r.data(body)
        await r.end()
    return h


def raw_answer(data_fn: Callable[[StubRequest], bytes]) -> Handler:
    async def h(req: StubRequest, r: Responder) -> None:
        await r.raw(data_fn(req))
    return h


# ── the sealed side ─────────────────────────────────────────────────────


def http_request(method: str, target: str, headers: list[tuple[str, str]] | None = None,
                 body: bytes = b"", *, add_length: bool = True) -> bytes:
    hs = list(headers) if headers is not None else [HOST]
    names = {n.lower() for n, _ in hs}
    if body and add_length and "content-length" not in names and "transfer-encoding" not in names:
        hs.append(("content-length", str(len(body))))
    head = f"{method} {target} HTTP/1.1\r\n" + "".join(f"{n}: {v}\r\n" for n, v in hs) + "\r\n"
    return head.encode("utf-8") + body


@dataclass
class Response:
    status: int | None
    headers: list[tuple[str, str]]
    body: bytes
    complete: bool
    raw: bytes

    def json(self):
        return json.loads(self.body)


def parse_response(raw: bytes, method: str = "GET") -> Response:
    # The guard answers every refusal with its fixed body, HEAD included
    # (no rule allows HEAD; the connection closes after the answer).
    method = "GET" if method == "HEAD" else method
    conn = h11.Connection(h11.CLIENT)
    conn.send(h11.Request(method=method if method.isalpha() and method.isupper() else "GET",
                          target="/", headers=[("host", "x")]))
    conn.send(h11.EndOfMessage())
    conn.receive_data(raw)
    conn.receive_data(b"")
    status, headers, body, complete = None, [], bytearray(), False
    try:
        while True:
            ev = conn.next_event()
            if isinstance(ev, h11.Response):
                status = ev.status_code
                headers = [(n.decode(), v.decode("latin-1")) for n, v in ev.headers]
            elif isinstance(ev, h11.Data):
                body += ev.data
            elif isinstance(ev, h11.EndOfMessage):
                complete = True
                break
            elif ev is h11.NEED_DATA or isinstance(ev, h11.ConnectionClosed):
                break
    except h11.RemoteProtocolError:
        pass
    return Response(status=status, headers=headers, body=bytes(body), complete=complete, raw=raw)


async def read_all(reader: asyncio.StreamReader, timeout: float) -> bytes:
    out = bytearray()
    try:
        async with asyncio.timeout(timeout):
            while True:
                data = await reader.read(65536)
                if not data:
                    break
                out += data
    except (ConnectionError, OSError):
        pass
    return bytes(out)


# ── the world ───────────────────────────────────────────────────────────


@dataclass
class World:
    root: Path
    guard: Guard
    mc: Stub
    model: Stub
    audit_path: Path
    stdout: io.BytesIO
    log: io.BytesIO
    tokens: dict[str, str]
    events: list
    client_bytes: list[bytes] = field(default_factory=list)

    def sock(self, slug: str = "vector-workload") -> str:
        return str(self.guard.socket_path(slug))

    async def open(self, slug: str = "vector-workload"):
        return await asyncio.open_unix_connection(self.sock(slug))

    async def send(self, data: bytes, *, slug: str = "vector-workload", method: str = "GET",
                   timeout: float = 10.0, half_close: bool = False) -> Response:
        reader, writer = await self.open(slug)
        try:
            writer.write(data)
            await writer.drain()
        except (ConnectionError, OSError):
            pass
        if half_close:
            writer.write_eof()
        raw = await read_all(reader, timeout)
        writer.close()
        self.client_bytes.append(raw)
        return parse_response(raw, method)

    async def get(self, target: str, *, slug: str = "vector-workload", headers=None, **kw) -> Response:
        return await self.send(http_request("GET", target, headers), slug=slug, **kw)

    def audit_lines(self) -> list[dict]:
        if not self.audit_path.exists():
            return []
        return [json.loads(line) for line in self.audit_path.read_text().splitlines()]

    def all_output(self) -> list[bytes]:
        self.guard.audit.flush(2)
        out = list(self.client_bytes)
        for p in self.audit_path.parent.glob("*"):
            out.append(p.read_bytes())
        out.append(self.stdout.getvalue())
        out.append(self.log.getvalue())
        return out


class RecordingAudit(AuditLog):
    """Audit log that also records the moment each line is written."""

    def __init__(self, *a, events: list, fail_on: Callable[[bytes], bool] | None = None, **kw):
        super().__init__(*a, **kw)
        self.events = events
        self.fail_on = fail_on

    def write(self, line: bytes) -> None:
        if self.fail_on is not None and self.fail_on(line):
            from app.egress_proxy.server import AuditUnavailable
            raise AuditUnavailable()
        super().write(line)
        self.events.append(("audit", json.loads(line)))


@asynccontextmanager
async def world(
    *,
    slugs: tuple[str, ...] = ("vector-workload",),
    config: ProxyConfig | None = None,
    profile_loader: Callable[[str], Profile] = load_profile,
    mc: Handler | None = None,
    model: Handler | None = None,
    tokens: dict[str, str] | None = None,
    audit_fail_on: Callable[[bytes], bool] | None = None,
    audit_kwargs: dict | None = None,
    stdout_stream=None,
):
    root = short_tmp()
    events: list = []
    mc_stub = Stub(root / "mc.sock", mc or json_ok(), events)
    model_stub = Stub(root / "model.sock", model or json_ok(b'{"object":"list","data":[]}'), events)
    await mc_stub.start()
    await model_stub.start()
    env: dict[str, str] = {}
    workloads = []
    tokens = dict(tokens or {})
    for slug in slugs:
        binding = copy.deepcopy(VECTORS.binding)
        binding["workload"] = slug
        binding["upstreams"]["mc"]["credential_env"] = env_name(slug)
        binding["profile_hash"] = profile_loader("sealed.reader").hash
        env[env_name(slug)] = tokens.setdefault(slug, f"tok-{slug}")
        workloads.append(build_workload(binding, env, profile_loader=profile_loader))

    targets = {MC_TARGET: mc_stub.path, MODEL_TARGET: model_stub.path}

    async def connector(host: str, port: int):
        path = targets.get((host, port))
        if path is None:
            raise ConnectionRefusedError
        return await asyncio.open_unix_connection(str(path))

    stdout, log = io.BytesIO(), io.BytesIO()
    audit_path = root / "audit" / "audit.jsonl"
    audit = RecordingAudit(audit_path, stream=stdout_stream if stdout_stream is not None else stdout,
                           events=events, fail_on=audit_fail_on, **(audit_kwargs or {}))
    guard = Guard(workloads, root / "run", audit, config=config or ProxyConfig(), connector=connector, log=log)
    await guard.start()
    w = World(root=root, guard=guard, mc=mc_stub, model=model_stub, audit_path=audit_path,
              stdout=stdout, log=log, tokens=tokens, events=events)
    try:
        yield w
    finally:
        await guard.stop(grace=0.2)
        await mc_stub.stop()
        await model_stub.stop()
        shutil.rmtree(root, ignore_errors=True)
