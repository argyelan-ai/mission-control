"""The socket proxy of the egress guard (ADR-114 PR C).

One Unix-socket listener per workload; the listener *is* the identity
(§3): the ``WorkloadPolicy`` is fixed when the listener is created and
nothing in a request can name or change it.

Per connection, exactly one request (§5):

1. Read the request head with ``h11`` under a total header deadline (a
   slow-loris client cannot pin the guard), refuse framing the core must
   see before the body is read (duplicate ``Content-Length`` lines — which
   ``h11`` silently merges — ``Content-Length`` with ``Transfer-Encoding``,
   ``Expect``) and a declared body over ``request_body_limit()`` (413
   without reading it).
2. Read the body under a total body deadline, never past the limit.
3. ``decide()``; for an allow, take one of the upstream's concurrency slots
   or refuse 429.
4. Write the **decision line** (file + stdout). If it cannot be written the
   request is refused with 503 and nothing is forwarded (§6).
5. Build the upstream request from ``decision.plan`` only — the guard's own
   method, path, query, header list, credential and re-serialised body —
   and send it on a fresh upstream connection (no pooling, no redirects,
   no content decoding).
6. Stream the answer back chunk by chunk (no buffering) under the profile's
   idle and total timeouts; non-2xx answers get the core's fixed bodies.
   When the sealed side goes away the upstream call is cancelled.
7. Write the **completion line**; close the connection. Bytes after the
   first request are never parsed: no pipelining, no keep-alive.

Fail closed: any exception is a fixed error answer (or a cut connection once
the answer has started), never a forward. No exception text, header value,
body or credential is ever logged — only fixed codes.

Library choice: ``h11`` (already installed as the HTTP/1.1 engine under
``httpx`` and ``uvicorn``; now a direct dependency) on plain ``asyncio``
streams for both directions. A sans-IO parser gives the guard every byte it
writes: an HTTP client library would add its own default headers, pool
connections, decode content and know how to follow redirects.
"""
from __future__ import annotations

import asyncio
import json
import os
import select
import stat
import sys
import time
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import partial
from http import HTTPStatus
from pathlib import Path
from typing import Any, BinaryIO

import h11

from app.egress_proxy import codes
from app.egress_proxy.audit import completion_line, decision_line
from app.egress_proxy.binding import TARGET_RE, WorkloadPolicy
from app.egress_proxy.headers import filter_response
from app.egress_proxy.policy import (
    ALLOW,
    LOCAL,
    REFUSE,
    Decision,
    ForwardPlan,
    Request,
    decide,
    health_body,
    refusal,
    request_body_limit,
)
from app.egress_proxy.profile import Limits

SOCKET_NAME = "egress.sock"
SOCKET_MODE = 0o666  # the mount is the boundary on the sealed side (§3)
DIRECTORY_MODE = 0o755
READ_SIZE = 64 * 1024
MAX_UPSTREAM_HEAD = 64 * 1024
BODY_REASON_PREFIX = "egress_body_"

Connector = Callable[[str, int], Awaitable[tuple[asyncio.StreamReader, asyncio.StreamWriter]]]


async def tcp_connector(host: str, port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    return await asyncio.open_connection(host, port)


@dataclass(frozen=True)
class ProxyConfig:
    """Guard-side limits that are not policy (the profile holds those)."""

    header_timeout_s: float = 10.0  # total, from accept to the end of the head
    body_timeout_s: float = 60.0  # total, for the whole request body
    connect_timeout_s: float = 10.0
    max_connections: int = 32  # open connections per workload, slow ones included
    max_head_bytes: int = 16 * 1024
    # after an early refusal: read and drop what is still coming, so the
    # sealed side reads the answer instead of a reset (nothing is kept)
    linger_s: float = 2.0
    linger_bytes: int = 32 * 1024 * 1024
    discard_bytes: int = 64 * 1024  # bytes after the request before the connection is cut
    hangup_poll_s: float = 0.5


class AuditUnavailable(Exception):
    """The audit line could not be written. No detail: the cause may name a
    path, never request data."""


class GuardStartError(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def oplog(stream: BinaryIO | None, event: str, **fields: Any) -> None:
    """One operational JSON line (stderr in the process). Fixed codes and
    values from the bindings file only — never request data or secrets."""
    out = stream if stream is not None else getattr(sys.stderr, "buffer", None)
    if out is None:
        return
    try:
        out.write((json.dumps({"event": event, **fields}, ensure_ascii=True, separators=(",", ":"))
                   + "\n").encode("ascii"))
        out.flush()
    except Exception:  # noqa: BLE001 - logging must never break the guard
        pass


class AuditLog:
    """Append-only JSON lines: the file on the guard's audit volume, plus
    the same line on ``stream`` (stdout). ``write()`` raises
    ``AuditUnavailable`` when either fails; the caller then refuses.

    The file is opened per line (``O_APPEND``), so a rotated or replaced file
    is picked up without a restart. Rotation is by size: ``audit.jsonl`` →
    ``audit.jsonl.1`` … ``.<backups>``.
    """

    def __init__(self, path: Path, *, stream: BinaryIO | None = None,
                 max_bytes: int = 64 * 1024 * 1024, backups: int = 4) -> None:
        self.path = Path(path)
        self.stream = stream
        self.max_bytes = max_bytes
        self.backups = backups

    def prepare(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            os.close(os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_CLOEXEC, 0o640))
        except OSError:
            raise AuditUnavailable() from None

    def _rotate(self, incoming: int) -> None:
        try:
            size = os.stat(self.path).st_size
        except FileNotFoundError:
            return
        if size == 0 or size + incoming <= self.max_bytes:
            return
        for i in range(self.backups - 1, 0, -1):
            older = Path(f"{self.path}.{i}")
            if older.exists():
                os.replace(older, f"{self.path}.{i + 1}")
        os.replace(self.path, f"{self.path}.1")

    def write(self, line: bytes) -> None:
        try:
            self._rotate(len(line))
            fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_CLOEXEC, 0o640)
            try:
                view = memoryview(line)
                while view:
                    view = view[os.write(fd, view):]
            finally:
                os.close(fd)
            if self.stream is not None:
                self.stream.write(line)
                self.stream.flush()
        except Exception:  # noqa: BLE001 - any failure means "not on record"
            raise AuditUnavailable() from None


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _address(target: str) -> tuple[str, int]:
    m = TARGET_RE.fullmatch(target)
    if m is None:  # parse_binding validated it already
        raise ValueError("binding target")
    return m.group("host").strip("[]"), int(m.group("port") or 80)


def _framing_lines(head: bytes) -> tuple[int, int]:
    """Count ``Content-Length`` and ``Transfer-Encoding`` lines in the raw
    head. ``h11`` merges identical duplicate ``Content-Length`` headers into
    one; the guard refuses them (ADR-114 §5), so it counts them itself. Only
    ever adds a refusal."""
    cl = te = 0
    lines = bytes(head).lstrip(b"\r\n").split(b"\n")
    for line in lines[1:]:
        line = line.rstrip(b"\r")
        if not line:
            break
        name = line.split(b":", 1)[0].strip().lower()
        if name == b"content-length":
            cl += 1
        elif name == b"transfer-encoding":
            te += 1
    return cl, te


def _fixed_response(status: int, body: bytes) -> bytes:
    """A guard answer built from constants: status, fixed JSON body."""
    try:
        phrase = HTTPStatus(status).phrase
    except ValueError:
        phrase = "Error"
    head = (f"HTTP/1.1 {status} {phrase}\r\ncontent-type: application/json\r\n"
            f"content-length: {len(body)}\r\nconnection: close\r\n\r\n")
    return head.encode("ascii") + body


class SecretScan:
    """Stops a 2xx answer that echoes the workload's credential.

    The core replaces every non-2xx body; a 2xx body passes. An upstream
    that echoes what it was sent (a debug route, a misbehaving proxy in front
    of a runtime) would hand the token to the sealed side. Each chunk is
    searched for the raw credential values before it is sent, across chunk
    boundaries: the tail of a chunk that could be the start of a secret is
    held back until the next chunk shows it is not. A normal stream never
    ends a chunk with the start of a token, so nothing is delayed in
    practice.
    """

    def __init__(self, secrets: Sequence[bytes]) -> None:
        self.secrets = [s for s in secrets if s]
        self.held = b""

    def contains(self, data: bytes) -> bool:
        return any(s in data for s in self.secrets)

    def feed(self, data: bytes) -> bytes | None:
        """Bytes safe to send now, or ``None`` when a secret is in the stream."""
        buf = self.held + data
        if self.contains(buf):
            return None
        keep = 0
        for secret in self.secrets:
            for k in range(min(len(secret) - 1, len(buf)), keep, -1):
                if buf.endswith(secret[:k]):
                    keep = k
                    break
        self.held = buf[len(buf) - keep:] if keep else b""
        return buf[:len(buf) - keep]

    def flush(self) -> bytes:
        held, self.held = self.held, b""
        return held


def _secrets(workload: WorkloadPolicy) -> list[bytes]:
    out = []
    for credential in workload.credentials.values():
        if credential is not None:
            value = credential.reveal()
            out.append(value.removeprefix("Bearer ").encode("ascii"))
    return out


class _ClientGone(Exception):
    pass


class _UpstreamProtocol(Exception):
    pass


@dataclass
class _Exchange:
    id: str
    t0: float
    audited: bool = False
    response_started: bool = False
    status: int = 0
    bytes_in: int = 0
    bytes_out: int = 0
    reason: str = codes.OK


@dataclass
class _Listener:
    workload: WorkloadPolicy
    path: Path
    addresses: dict[str, tuple[str, int]]
    in_flight: dict[str, int]
    open: int = 0
    server: asyncio.AbstractServer | None = None
    inode: int | None = None


@dataclass
class _Parsed:
    request: Request
    conn: h11.Connection = field(repr=False)


class Guard:
    """All listeners of one guard process."""

    def __init__(
        self,
        workloads: Sequence[WorkloadPolicy],
        socket_root: Path,
        audit: AuditLog,
        *,
        config: ProxyConfig | None = None,
        connector: Connector = tcp_connector,
        log: BinaryIO | None = None,
    ) -> None:
        self.workloads = list(workloads)
        self.socket_root = Path(socket_root)
        self.audit = audit
        self.config = config or ProxyConfig()
        self.connector = connector
        self.log = log
        self._listeners: dict[str, _Listener] = {}
        for w in self.workloads:
            if w.workload in self._listeners:
                raise ValueError("one listener per workload")
            self._listeners[w.workload] = _Listener(
                workload=w,
                path=self.socket_root / w.workload / SOCKET_NAME,
                addresses={name: _address(b.target) for name, b in w.binding.upstreams.items()},
                in_flight={name: 0 for name in w.profile.upstreams},
            )
        self._tasks: set[asyncio.Task] = set()
        self._stopping = False

    # -- introspection (health of the guard itself, tests) -----------------

    def socket_path(self, workload: str) -> Path:
        return self._listeners[workload].path

    def open_connections(self, workload: str) -> int:
        return self._listeners[workload].open

    def in_flight(self, workload: str, upstream: str) -> int:
        return self._listeners[workload].in_flight[upstream]

    # -- start / stop -------------------------------------------------------

    async def start(self) -> None:
        """Bind every listener. Any failure raises ``GuardStartError``: the
        guard exits at start when it cannot bind (ADR-114 §7)."""
        self._stopping = False
        try:
            self.audit.prepare()
        except AuditUnavailable:
            raise GuardStartError("audit_unavailable") from None
        for slug, listener in self._listeners.items():
            try:
                listener.path.parent.mkdir(mode=DIRECTORY_MODE, parents=True, exist_ok=True)
                self._remove_stale(listener.path)
                listener.server = await asyncio.start_unix_server(
                    partial(self._handle, listener), path=str(listener.path))
                os.chmod(listener.path, SOCKET_MODE)
                listener.inode = os.lstat(listener.path).st_ino
            except OSError:
                oplog(self.log, "socket_bind_failed", workload=slug)
                raise GuardStartError("socket_bind_failed") from None
            oplog(self.log, "listening", workload=slug, profile=listener.workload.profile.id,
                  profile_hash=listener.workload.profile.hash)

    @staticmethod
    def _remove_stale(path: Path) -> None:
        """A crashed guard leaves its socket file behind: unlink and re-bind
        (ADR-114 §7). A directory there is not ours to remove."""
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            return
        if stat.S_ISDIR(st.st_mode):
            raise IsADirectoryError
        os.unlink(path)

    async def stop(self, grace: float = 5.0) -> None:
        """Stop accepting, remove the socket files, let running requests
        finish for ``grace`` seconds, then cancel them (their upstream
        calls end with them). Safe to call twice."""
        self._stopping = True
        for listener in self._listeners.values():
            if listener.server is not None:
                listener.server.close()
            try:
                st = os.lstat(listener.path)
                if stat.S_ISSOCK(st.st_mode) and st.st_ino == listener.inode:
                    os.unlink(listener.path)
            except FileNotFoundError:
                pass
        tasks = set(self._tasks)
        if tasks:
            _, pending = await asyncio.wait(tasks, timeout=max(grace, 0))
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
        for listener in self._listeners.values():
            if listener.server is not None:
                try:
                    await asyncio.wait_for(listener.server.wait_closed(), 2)
                except TimeoutError:
                    pass
                listener.server = None

    # -- one connection -----------------------------------------------------

    async def _handle(self, listener: _Listener, reader: asyncio.StreamReader,
                      writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        if task is not None:
            self._tasks.add(task)
        ex = _Exchange(id=uuid.uuid4().hex, t0=time.monotonic())
        counted = False
        try:
            if self._stopping:
                return
            if listener.open >= self.config.max_connections:
                await self._answer(listener, ex, writer, refusal(codes.CONCURRENCY_LIMIT, listener.workload))
                return
            listener.open += 1
            counted = True
            await self._serve(listener, reader, writer, ex)
        except asyncio.CancelledError:
            ex.reason = codes.GUARD_SHUTDOWN
            raise
        except Exception:  # noqa: BLE001 - fail closed: fixed answer, never a forward
            ex.reason = codes.INTERNAL_ERROR
            if not ex.audited:
                self._audit_decision(listener, ex, refusal(codes.INTERNAL_ERROR, listener.workload))
            if not ex.response_started:
                ex.response_started = True
                ex.status = 500
                try:
                    writer.write(_fixed_response(500, codes.error_body(codes.INTERNAL_ERROR)))
                except Exception:  # noqa: BLE001
                    pass
            oplog(self.log, "request_failed", workload=listener.workload.workload, code=codes.INTERNAL_ERROR)
        finally:
            if ex.audited:
                self._audit_completion(ex)
            if counted:
                listener.open -= 1
            try:
                writer.close()
            except Exception:  # noqa: BLE001
                pass
            if task is not None:
                self._tasks.discard(task)

    async def _serve(self, listener: _Listener, reader: asyncio.StreamReader,
                     writer: asyncio.StreamWriter, ex: _Exchange) -> None:
        parsed = await self._read_request(listener, reader)
        if parsed is None:
            return
        if isinstance(parsed, Decision):
            # refused before the body was read: answer, then drop what is
            # still arriving so the sealed side reads the answer, not a reset
            await self._answer(listener, ex, writer, parsed)
            await self._linger(reader, writer)
            return

        request = parsed.request
        decision = decide(request, listener.workload)
        if decision.decision == ALLOW and decision.plan is not None:
            upstream = decision.plan.upstream
            limits = listener.workload.profile.upstreams[upstream].limits
            if listener.in_flight[upstream] >= limits.concurrent:
                decision = refusal(codes.CONCURRENCY_LIMIT, listener.workload, request.method, request.target,
                                   upstream=upstream, rule=decision.rule)
        if decision.decision != ALLOW or decision.plan is None:
            await self._answer(listener, ex, writer, decision)
            return

        # the decision line is on record BEFORE anything is forwarded
        if not self._audit_decision(listener, ex, decision):
            await self._send_fixed(writer, ex, 503, codes.error_body(codes.AUDIT_UNAVAILABLE))
            return
        plan = decision.plan
        listener.in_flight[plan.upstream] += 1
        try:
            await self._forward(listener, ex, plan, reader, writer, parsed.conn)
        finally:
            listener.in_flight[plan.upstream] -= 1

    async def _answer(self, listener: _Listener, ex: _Exchange, writer: asyncio.StreamWriter,
                      decision: Decision) -> None:
        """A refusal or the local health answer — audited first."""
        if not self._audit_decision(listener, ex, decision):
            await self._send_fixed(writer, ex, 503, codes.error_body(codes.AUDIT_UNAVAILABLE))
            return
        if decision.decision == LOCAL:
            ex.status = 200
            body = health_body([listener.workload])
        else:
            body = codes.error_body(decision.reason)
        await self._send_fixed(writer, ex, decision.status, body)

    # -- reading the request ------------------------------------------------

    async def _read_request(self, listener: _Listener,
                            reader: asyncio.StreamReader) -> _Parsed | Decision | None:
        cfg = self.config
        workload = listener.workload
        conn = h11.Connection(h11.SERVER, max_incomplete_event_size=cfg.max_head_bytes)
        head = bytearray()
        got_any = False
        try:
            async with asyncio.timeout(cfg.header_timeout_s):
                while True:
                    event = conn.next_event()
                    if event is not h11.NEED_DATA:
                        break
                    data = await reader.read(READ_SIZE)
                    if not data and not got_any:
                        return None  # connected and left without a byte: no request
                    got_any = True
                    if len(head) <= cfg.max_head_bytes:
                        head += data
                    conn.receive_data(data)
        except TimeoutError:
            return refusal(codes.CLIENT_TIMEOUT, workload) if got_any else None
        except h11.RemoteProtocolError:
            return refusal(codes.REQUEST_MALFORMED, workload)
        if not isinstance(event, h11.Request):
            return refusal(codes.REQUEST_MALFORMED, workload)

        method = event.method.decode("latin-1")
        target = event.target.decode("latin-1")
        headers = [(n.decode("latin-1"), v.decode("latin-1")) for n, v in event.headers.raw_items()]
        names = [n.lower() for n, _ in headers]

        cl_lines, te_lines = _framing_lines(head)
        if cl_lines > 1 or te_lines > 1 or ("content-length" in names and "transfer-encoding" in names):
            return refusal(codes.FRAMING_INVALID, workload, method, target)
        if "expect" in names:
            return refusal(codes.EXPECT_REFUSED, workload, method, target)
        # The route, method, query and header rules need no body: refuse on
        # them before the body is read, in the core's own order. Only
        # body-dependent reasons wait for the body.
        probe = decide(Request(method=method, target=target, body=b"",
                               headers=[(n, v) for n, v in headers
                                        if n.lower() not in ("content-length", "transfer-encoding")]),
                       workload)
        if probe.decision == REFUSE and not probe.reason.startswith(BODY_REASON_PREFIX):
            return probe
        limit = request_body_limit(target, workload)
        declared = next((v for n, v in headers if n.lower() == "content-length"), None)
        if declared is not None and int(declared) > limit:
            return refusal(codes.BODY_TOO_LARGE, workload, method, target)

        body = bytearray()
        try:
            async with asyncio.timeout(cfg.body_timeout_s):
                while True:
                    event = conn.next_event()
                    if event is h11.NEED_DATA:
                        conn.receive_data(await reader.read(READ_SIZE))
                        continue
                    if isinstance(event, h11.Data):
                        body += event.data
                        if len(body) > limit:
                            return refusal(codes.BODY_TOO_LARGE, workload, method, target)
                        continue
                    if isinstance(event, h11.EndOfMessage):
                        break
                    return refusal(codes.REQUEST_MALFORMED, workload, method, target)
        except TimeoutError:
            return refusal(codes.CLIENT_TIMEOUT, workload, method, target)
        except h11.RemoteProtocolError:
            return refusal(codes.REQUEST_MALFORMED, workload, method, target)
        # Anything after this request stays unparsed: one request per connection.
        return _Parsed(request=Request(method=method, target=target, headers=headers, body=bytes(body)),
                       conn=conn)

    async def _linger(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            if writer.can_write_eof():
                writer.write_eof()
            read = 0
            async with asyncio.timeout(self.config.linger_s):
                while read < self.config.linger_bytes:
                    data = await reader.read(READ_SIZE)
                    if not data:
                        break
                    read += len(data)
        except (TimeoutError, OSError):
            pass

    # -- forwarding -----------------------------------------------------------

    async def _forward(self, listener: _Listener, ex: _Exchange, plan: ForwardPlan,
                       reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
                       client: h11.Connection) -> None:
        ex.bytes_in = len(plan.body)
        limits = listener.workload.profile.upstreams[plan.upstream].limits
        pump = asyncio.ensure_future(self._exchange(listener, ex, plan, limits, writer, client))
        watch = asyncio.ensure_future(self._watch_client(reader, writer))
        try:
            done, _ = await asyncio.wait({pump, watch}, return_when=asyncio.FIRST_COMPLETED)
            if pump in done:
                pump.result()  # a bug in the exchange surfaces as a fixed 500
            else:
                ex.reason = codes.CLIENT_DISCONNECTED  # the sealed side hung up
        finally:
            for t in (pump, watch):
                t.cancel()
            await asyncio.gather(pump, watch, return_exceptions=True)

    async def _watch_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Returns when the sealed side is gone. Bytes it still sends are
        dropped unparsed (no pipelining); past ``discard_bytes`` it counts as
        gone. A read EOF alone is not "gone": the forwarder half-closes when
        its client does and still waits for the answer (ADR-114 §4). On Linux
        a full hang-up is visible as ``POLLHUP``; elsewhere, and through the
        forwarder, a hang-up shows at the next write to the sealed side."""
        dropped = 0
        try:
            while True:
                data = await reader.read(READ_SIZE)
                if not data:
                    break
                dropped += len(data)
                if dropped > self.config.discard_bytes:
                    return
        except OSError:
            return
        sock = writer.get_extra_info("socket")
        if not sys.platform.startswith("linux") or sock is None:
            await asyncio.Event().wait()
        poller = select.poll()
        poller.register(sock.fileno(), select.POLLHUP)
        while True:
            if any(ev & (select.POLLHUP | select.POLLERR) for _, ev in poller.poll(0)):
                return
            await asyncio.sleep(self.config.hangup_poll_s)

    async def _exchange(self, listener: _Listener, ex: _Exchange, plan: ForwardPlan, limits: Limits,
                        writer: asyncio.StreamWriter, client: h11.Connection) -> None:
        host, port = listener.addresses[plan.upstream]
        idle = limits.idle_timeout_s
        try:
            async with asyncio.timeout(self.config.connect_timeout_s):
                up_reader, up_writer = await self.connector(host, port)
        except (OSError, TimeoutError):
            ex.reason = codes.UPSTREAM_UNREACHABLE
            await self._send_fixed(writer, ex, 502, codes.error_body(codes.UPSTREAM_UNREACHABLE))
            return
        up = h11.Connection(h11.CLIENT, max_incomplete_event_size=MAX_UPSTREAM_HEAD)
        try:
            async with asyncio.timeout(limits.total_timeout_s):
                up_writer.write(self._upstream_request_bytes(up, plan))
                await asyncio.wait_for(up_writer.drain(), idle)

                event = await self._upstream_event(up, up_reader, idle)
                while isinstance(event, h11.InformationalResponse):
                    event = await self._upstream_event(up, up_reader, idle)
                if not isinstance(event, h11.Response):
                    raise _UpstreamProtocol
                answer = filter_response(
                    event.status_code,
                    [(n.decode("latin-1"), v.decode("latin-1")) for n, v in event.headers.raw_items()])
                if answer.replace_body is not None:
                    ex.reason = answer.reason
                    await self._send_fixed(writer, ex, answer.status, answer.replace_body)
                    return
                scan = SecretScan(_secrets(listener.workload))
                if any(scan.contains(v.encode("latin-1")) for _, v in answer.headers):
                    ex.reason = codes.RESPONSE_CREDENTIAL_ECHO
                    await self._send_fixed(writer, ex, 502, codes.error_body(codes.RESPONSE_CREDENTIAL_ECHO))
                    return
                headers = [(n, v) for n, v in answer.headers if n != "transfer-encoding"]
                length = next((int(v) for n, v in headers if n == "content-length"), None)
                cap = limits.max_response_body
                if cap is not None and length is not None and length > cap:
                    ex.reason = codes.RESPONSE_TOO_LARGE
                    await self._send_fixed(writer, ex, 502, codes.error_body(codes.RESPONSE_TOO_LARGE))
                    return

                ex.response_started = True
                ex.status = answer.status
                await self._client_send(writer, client.send(h11.Response(
                    status_code=answer.status, headers=[*headers, ("connection", "close")])), idle)
                while True:
                    event = await self._upstream_event(up, up_reader, idle)
                    if isinstance(event, h11.Data):
                        if not event.data:
                            continue
                        safe = scan.feed(bytes(event.data))
                        if safe is None:
                            ex.reason = codes.RESPONSE_CREDENTIAL_ECHO
                            writer.transport.abort()
                            return
                        if cap is not None and ex.bytes_out + len(event.data) > cap:
                            ex.reason = codes.RESPONSE_TOO_LARGE
                            writer.transport.abort()
                            return
                        if safe:
                            await self._client_send(writer, client.send(h11.Data(data=safe)), idle)
                        ex.bytes_out += len(event.data)
                    elif isinstance(event, h11.EndOfMessage):
                        rest = scan.flush()
                        if rest:
                            await self._client_send(writer, client.send(h11.Data(data=rest)), idle)
                        await self._client_send(writer, client.send(h11.EndOfMessage()), idle)
                        return
                    else:
                        raise _UpstreamProtocol
        except _ClientGone:
            ex.reason = codes.CLIENT_DISCONNECTED
        except TimeoutError:
            await self._upstream_failed(writer, ex, 504, codes.UPSTREAM_TIMEOUT)
        except (h11.RemoteProtocolError, _UpstreamProtocol):
            await self._upstream_failed(writer, ex, 502, codes.UPSTREAM_PROTOCOL)
        except OSError:
            await self._upstream_failed(writer, ex, 502, codes.UPSTREAM_UNREACHABLE)
        finally:
            up_writer.transport.abort()

    @staticmethod
    def _upstream_request_bytes(up: h11.Connection, plan: ForwardPlan) -> bytes:
        """The guard's own request, from the plan only."""
        headers = [*plan.headers, ("connection", "close")]
        if plan.auth is not None:
            headers.append((plan.auth.name, plan.auth.value()))
        target = plan.path + (f"?{plan.query}" if plan.query else "")
        data = up.send(h11.Request(method=plan.method, target=target, headers=headers))
        if plan.body:
            data += up.send(h11.Data(data=plan.body))
        return data + up.send(h11.EndOfMessage())

    @staticmethod
    async def _upstream_event(up: h11.Connection, reader: asyncio.StreamReader, idle: float):
        while True:
            event = up.next_event()
            if event is not h11.NEED_DATA:
                return event
            up.receive_data(await asyncio.wait_for(reader.read(READ_SIZE), idle))

    async def _upstream_failed(self, writer: asyncio.StreamWriter, ex: _Exchange, status: int, code: str) -> None:
        ex.reason = code
        if ex.response_started:
            writer.transport.abort()  # mid-stream: cut, the sealed side sees an incomplete answer
        else:
            await self._send_fixed(writer, ex, status, codes.error_body(code))

    @staticmethod
    async def _client_send(writer: asyncio.StreamWriter, data: bytes, idle: float) -> None:
        if writer.transport.is_closing():
            raise _ClientGone
        writer.write(data)
        try:
            await asyncio.wait_for(writer.drain(), idle)
        except (OSError, TimeoutError):
            raise _ClientGone from None

    async def _send_fixed(self, writer: asyncio.StreamWriter, ex: _Exchange, status: int, body: bytes) -> None:
        ex.response_started = True
        ex.status = status
        ex.bytes_out = len(body)
        try:
            writer.write(_fixed_response(status, body))
            await asyncio.wait_for(writer.drain(), 5)
        except (OSError, TimeoutError):
            pass

    # -- audit ----------------------------------------------------------------

    def _audit_decision(self, listener: _Listener, ex: _Exchange, decision: Decision) -> bool:
        try:
            self.audit.write(decision_line(decision, listener.workload, request_id=ex.id, ts=_now()))
        except Exception:  # noqa: BLE001 - not on record → refuse
            oplog(self.log, "audit_unavailable", workload=listener.workload.workload)
            return False
        ex.audited = True
        ex.reason = decision.reason
        return True

    def _audit_completion(self, ex: _Exchange) -> None:
        try:
            self.audit.write(completion_line(
                request_id=ex.id, status=ex.status, bytes_in=ex.bytes_in, bytes_out=ex.bytes_out,
                ms=int((time.monotonic() - ex.t0) * 1000), ts=_now(), reason=ex.reason))
        except Exception:  # noqa: BLE001
            oplog(self.log, "audit_unavailable")
