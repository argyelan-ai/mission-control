"""The place guard (ADR-121 §4): the only way out of a chat's place.

A second service from the same package and image as the sealed guard
(ADR-114), with an entry of its own: ``python -m app.egress_proxy.places``.
It reuses the sealed guard's socket proxy (``Guard``: head reading under a
deadline, framing checks, ``decide()``, header rules, response filter,
secret scan, limits, the audit file) and adds what a place needs:

- **Places without a restart.** A control socket on a volume only the
  backend, the worker and this guard mount. ``PUT /places`` carries the
  whole desired list (id, MC token, model origin, model id, model key); the
  guard opens a socket for a new place (``<root>/<id>/egress.sock``, 0666,
  its folder 0755 and the guard's), closes a gone one and cuts its
  connections, and changes values in place without cutting a running
  stream. A broken or partial list is refused as a whole; the old one
  stays. ``GET /health`` answers the ids it serves. The list lives in memory
  only, so a restarted guard is empty and says so.
- **Profile ``place``** (``place_policy``): ``/mc/…`` and ``/model/…`` through
  ``decide()``; ``CONNECT host:443`` and ``http://host[:80]/…`` to public
  addresses only, resolved once, dialled exactly; ``GET /health/live``
  answered by the guard itself (the place's start check).
- **Torn model streams.** An event stream from the model that ends without
  ``data: [DONE]`` — or breaks off — is cut hard towards the place, never
  ended cleanly, and logged as ``model_stream_torn``.
- **One audit line per request**: place, kind, method, host, port, path
  (never for a tunnel, never a query), verdict, reason, status, bytes both
  ways, seconds. Never a header, a body or a token.

No token is ever logged, answered or part of an error.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import json
import os
import signal
import socket
import stat
import sys
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, BinaryIO

import h11

from app.egress_proxy import codes
from app.egress_proxy.place_policy import (
    CONNECT_FAILED,
    HEALTH_PATH,
    HOST_MISMATCH,
    LIST_INVALID,
    MODEL_STREAM_TORN,
    PLACE_REMOVED,
    PLACE_STATUS,
    PLAIN_PORT,
    PORT_REFUSED,
    RESOLVE_FAILED,
    TOTAL_LIMIT,
    TUNNEL_IDLE,
    TUNNEL_PORT,
    Authority,
    PlaceSpec,
    Refused,
    dial_order,
    parse_authority,
    parse_place_list,
)
from app.egress_proxy.policy import ALLOW, LOCAL, REFUSE, Decision, ForwardPlan, refusal
from app.egress_proxy.profile import UPSTREAMS
from app.egress_proxy.server import (
    READ_SIZE,
    SOCKET_MODE,
    SOCKET_NAME,
    AuditLog,
    AuditUnavailable,
    Connector,
    Guard,
    GuardStartError,
    ProxyConfig,
    _address,
    _Exchange,
    _Head,
    _Listener,
    _PathInvalid,
    _RefusalBudget,
    oplog,
)

DEFAULT_SOCKET_ROOT = "/run/mc-place-sockets"
DEFAULT_CONTROL = "/run/mc-place-control/control.sock"
DEFAULT_AUDIT_FILE = "/var/log/mc-place/audit.jsonl"

CONTROL_MAX_BODY = 1024 * 1024
CONTROL_TIMEOUT_S = 10.0
CONTROL_INVALID = "control_request_invalid"
CONTROL_NOT_FOUND = "control_not_found"
ESTABLISHED = b"HTTP/1.1 200 Connection established\r\n\r\n"
# Hop-by-hop and proxy headers: never passed on a plain request.
PLAIN_DROP = frozenset({"host", "connection", "proxy-connection", "keep-alive", "proxy-authorization",
                        "te", "trailer", "transfer-encoding", "content-length", "upgrade"})
TORN_REASONS = frozenset({codes.UPSTREAM_PROTOCOL, codes.UPSTREAM_UNREACHABLE, codes.UPSTREAM_TIMEOUT})
SSE_ENDS = (b"data: [DONE]", b"data:[DONE]")
PATH_CAP = 256

Resolver = Callable[[str, int], Awaitable[list[str]]]


@dataclass(frozen=True)
class PlaceLimits:
    total_connections: int = 256  # all places together; per place: ProxyConfig.max_connections
    resolve_timeout_s: float = 5.0
    lookups_per_place: int = 4  # a place's lookups in flight, a hanging one included
    resolve_threads: int = 16
    tunnel_idle_s: float = 3600.0  # long enough for a WebSocket
    plain_answer_idle_s: float = 300.0  # a plain answer: no WebSocket there
    tunnel_half_closed_s: float = 60.0  # one side hung up, the other says nothing more
    plain_body_idle_s: float = 60.0


PLACE_CONFIG = ProxyConfig(max_connections=64)  # the forwarder's max-children


async def numeric_connector(ip: str, port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """Dial exactly this address: no name lookup can happen here."""
    return await asyncio.open_connection(ip, port, flags=socket.AI_NUMERICHOST)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _line(record: dict[str, Any]) -> bytes:
    return (json.dumps(record, ensure_ascii=True, separators=(",", ":"), allow_nan=False) + "\n").encode("ascii")


def _status(code: str) -> int:
    return PLACE_STATUS.get(code) or codes.REFUSAL_STATUS[code]


def _body(code: str) -> bytes:
    return json.dumps({"error": code}, separators=(",", ":")).encode("ascii")


def _answer_bytes(status: int, body: bytes) -> bytes:
    phrase = {200: "OK", 400: "Bad Request", 403: "Forbidden", 404: "Not Found", 413: "Content Too Large",
              429: "Too Many Requests", 502: "Bad Gateway", 503: "Service Unavailable"}.get(status, "Error")
    return (f"HTTP/1.1 {status} {phrase}\r\ncontent-type: application/json\r\ncontent-length: {len(body)}\r\n"
            f"connection: close\r\n\r\n").encode("ascii") + body


class _UpstreamBroke(Exception):
    """The far side of a plain request broke before its answer began."""


async def _upstream(step: Awaitable[Any]) -> Any:
    try:
        return await step
    except TimeoutError:
        raise
    except OSError:
        raise _UpstreamBroke from None


class PlaceGuard(Guard):
    """The listeners of all places, the control socket, the internet."""

    HTTP10_METHODS = frozenset({"CONNECT"})  # Python's http.client tunnels with 1.0, no Host

    def __init__(
        self,
        socket_root: Path,
        control_path: Path,
        audit: AuditLog,
        *,
        config: ProxyConfig | None = None,
        limits: PlaceLimits | None = None,
        connector: Connector | None = None,
        dialer: Connector = numeric_connector,
        resolver: Resolver | None = None,
        log: BinaryIO | None = None,
    ) -> None:
        kwargs = {} if connector is None else {"connector": connector}
        super().__init__([], socket_root, audit, config=config or PLACE_CONFIG, log=log, **kwargs)
        self.control_path = Path(control_path)
        self.limits = limits or PlaceLimits()
        self.dialer = dialer
        self.resolver = resolver or self._system_resolve
        self._conns: dict[str, set[asyncio.Task]] = {}
        self._records: dict[str, dict[str, Any]] = {}
        self._removing: set[str] = set()
        self._lookups: dict[str, asyncio.Semaphore] = {}
        self._total = 0
        self._audit_lost = False  # the last line could not be written
        self._control: asyncio.AbstractServer | None = None
        self._control_inode: int | None = None
        self._control_tasks: set[asyncio.Task] = set()
        self._apply_lock = asyncio.Lock()
        self._resolve_pool: concurrent.futures.ThreadPoolExecutor | None = None

    # -- start / stop -------------------------------------------------------

    async def start(self) -> None:
        """Lock the socket root, open the audit file and the control socket.
        Serves no place until the backend sends the list."""
        await self._open()
        self._resolve_pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=self.limits.resolve_threads, thread_name_prefix="place-resolve")
        try:
            self._bind_control()
            self._control = await asyncio.start_unix_server(self._control_conn, sock=self._control_sock)
        except (OSError, _PathInvalid):
            raise GuardStartError("control_socket_invalid") from None
        self._summary = asyncio.ensure_future(self._summary_loop())
        oplog(self.log, "place_guard_ready")

    def _bind_control(self) -> None:
        directory = self.control_path.parent
        directory.mkdir(parents=True, exist_ok=True)
        st = os.lstat(directory)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid():
            raise _PathInvalid
        try:
            entry = os.lstat(self.control_path)
        except FileNotFoundError:
            entry = None
        if entry is not None:
            if not stat.S_ISSOCK(entry.st_mode):
                raise _PathInvalid
            os.unlink(self.control_path)
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            old = os.umask(0o777 & ~SOCKET_MODE)
            try:
                sock.bind(str(self.control_path))
            finally:
                os.umask(old)
            sock.listen(16)
            self._control_inode = os.lstat(self.control_path).st_ino
        except BaseException:
            sock.close()
            raise
        self._control_sock = sock

    async def stop(self, grace: float = 5.0) -> None:
        if self._control is not None:
            self._control.close()
            self._control = None
            try:
                if os.lstat(self.control_path).st_ino == self._control_inode:
                    os.unlink(self.control_path)
            except FileNotFoundError:
                pass
        for task in list(self._control_tasks):
            task.cancel()
        await asyncio.gather(*self._control_tasks, return_exceptions=True)
        await super().stop(grace)
        if self._resolve_pool is not None:
            self._resolve_pool.shutdown(wait=False, cancel_futures=True)
            self._resolve_pool = None

    # -- the list -----------------------------------------------------------

    async def apply(self, wanted: Mapping[str, PlaceSpec]) -> None:
        """Make the served places the wanted ones."""
        async with self._apply_lock:
            for place in [p for p in self._listeners if p not in wanted]:
                await self._remove(place)
            for place, spec in wanted.items():
                listener = self._listeners.get(place)
                addresses = {n: _address(b.target) for n, b in spec.policy.binding.upstreams.items()}
                if listener is not None:
                    # new values for the next request; running ones keep their plan
                    listener.workload = spec.policy
                    listener.addresses = addresses
                    continue
                listener = _Listener(
                    workload=spec.policy, path=self.socket_root / place / SOCKET_NAME, addresses=addresses,
                    in_flight={name: 0 for name in UPSTREAMS},
                    budget=_RefusalBudget(self.config.refusal_burst, self.config.refusal_rate_per_s))
                try:
                    await self._bind(listener)
                except (_PathInvalid, OSError):
                    oplog(self.log, "socket_bind_failed", place=place)
                    continue
                self._listeners[place] = listener
                oplog(self.log, "place_listening", place=place)

    async def _remove(self, place: str) -> None:
        self._write_aggregates()
        listener = self._listeners.pop(place)
        if listener.server is not None:
            listener.server.close()
        try:
            st = os.lstat(listener.path)
            if stat.S_ISSOCK(st.st_mode) and st.st_ino == listener.inode:
                os.unlink(listener.path)
        except FileNotFoundError:
            pass
        tasks = self._conns.pop(place, set())
        self._removing.add(place)
        try:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            self._removing.discard(place)
        try:
            os.rmdir(listener.path.parent)
        except OSError:
            pass  # a place still mounts it, or something else is in it
        self._lookups.pop(place, None)
        oplog(self.log, "place_closed", place=place)

    # -- the control socket -------------------------------------------------

    async def _control_conn(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        if task is not None:
            self._control_tasks.add(task)
        status, doc = 400, {"error": CONTROL_INVALID}
        try:
            method, target, body = await asyncio.wait_for(self._control_read(reader), CONTROL_TIMEOUT_S)
            if method == "GET" and target == "/health" and not body:
                status, doc = 200, {"status": "ok", "places": self.serving()}
            elif method == "PUT" and target == "/places":
                try:
                    wanted = parse_place_list(body)
                except Refused:
                    status, doc = 400, {"error": LIST_INVALID}
                else:
                    await self.apply(wanted)
                    status, doc = 200, {"status": "ok", "places": self.serving()}
            else:
                status, doc = 404, {"error": CONTROL_NOT_FOUND}
        except (TimeoutError, h11.ProtocolError, OSError, ValueError):
            status, doc = 400, {"error": CONTROL_INVALID}
        finally:
            try:
                writer.write(_answer_bytes(status, json.dumps(doc, separators=(",", ":")).encode("ascii")))
                await asyncio.wait_for(writer.drain(), 5)
            except (OSError, TimeoutError):
                pass
            writer.close()
            if task is not None:
                self._control_tasks.discard(task)

    @staticmethod
    async def _control_read(reader: asyncio.StreamReader) -> tuple[str, str, bytes]:
        conn = h11.Connection(h11.SERVER, max_incomplete_event_size=16 * 1024)
        request = None
        body = bytearray()
        while True:
            event = conn.next_event()
            if event is h11.NEED_DATA:
                conn.receive_data(await reader.read(READ_SIZE))
            elif isinstance(event, h11.Request):
                request = event
            elif isinstance(event, h11.Data):
                body += event.data
                if len(body) > CONTROL_MAX_BODY:
                    raise ValueError("body")
            elif isinstance(event, h11.EndOfMessage) and request is not None:
                return request.method.decode("ascii"), request.target.decode("latin-1"), bytes(body)
            else:
                raise ValueError("request")

    # -- one connection -----------------------------------------------------

    async def _handle(self, listener: _Listener, reader: asyncio.StreamReader,
                      writer: asyncio.StreamWriter) -> None:
        place = listener.workload.workload
        if self._listeners.get(place) is not listener:
            writer.close()  # accepted just before its place was removed
            return
        task = asyncio.current_task()
        conns = self._conns.setdefault(place, set())
        if task is not None:
            conns.add(task)
        self._total += 1
        try:
            await super()._handle(listener, reader, writer)
        finally:
            self._total -= 1
            conns.discard(task)

    async def _serve(self, listener: _Listener, reader: asyncio.StreamReader,
                     writer: asyncio.StreamWriter, ex: _Exchange) -> None:
        if self._total > self.limits.total_connections:
            await self._refuse(listener, ex, writer, "unknown", "?", TOTAL_LIMIT)
            return
        head = await self._read_head(listener, reader)
        if head is None:
            return
        if isinstance(head, Decision):
            await self._serve_parsed(listener, reader, writer, ex, head)
        elif head.method == "CONNECT":
            await self._internet(listener, reader, writer, ex, head, tunnel=True)
        elif head.target.startswith("/"):
            if head.target == HEALTH_PATH and head.method == "GET":
                if self._note(listener, ex, kind="local", method="GET", verdict=LOCAL, reason=codes.OK):
                    await self._send_fixed(writer, ex, 200, b'{"status":"ok"}')
                return
            await self._serve_parsed(listener, reader, writer, ex,
                                     await self._read_body(listener, reader, ex, head))
        elif head.target.startswith("http://"):
            await self._internet(listener, reader, writer, ex, head, tunnel=False)
        else:
            await self._serve_parsed(listener, reader, writer, ex, refusal(
                codes.TARGET_NOT_ORIGIN_FORM, listener.workload, head.method))

    # -- the internet ---------------------------------------------------------

    async def _internet(self, listener: _Listener, reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
                        ex: _Exchange, head: _Head, *, tunnel: bool) -> None:
        kind, method = ("tunnel", "CONNECT") if tunnel else ("http", head.method)
        authority: Authority | None = None
        path = None
        try:
            names = [n.lower() for n, _ in head.headers]
            if tunnel:
                if "content-length" in names or "transfer-encoding" in names:
                    raise Refused(codes.FRAMING_INVALID)  # a CONNECT has no body
                authority = parse_authority(head.target, None)
                if authority.port != TUNNEL_PORT:
                    raise Refused(PORT_REFUSED)
            else:
                rest = head.target[len("http://"):]
                host_part, slash, tail = rest.partition("/")
                path = (slash + tail) or "/"
                authority = parse_authority(host_part, PLAIN_PORT)
                if authority.port != PLAIN_PORT:
                    raise Refused(PORT_REFUSED)
                if "upgrade" in names:
                    raise Refused(codes.UPGRADE_REFUSED)
            hosts = [v for n, v in head.headers if n.lower() == "host"]  # h11: one for 1.1
            if len(hosts) > 1 or (hosts and parse_authority(hosts[0], authority.port) != authority):
                raise Refused(HOST_MISMATCH)
            if tunnel:
                if not isinstance(head.conn.next_event(), h11.EndOfMessage) or head.conn.trailing_data[0]:
                    raise Refused(codes.REQUEST_MALFORMED)  # bytes behind the CONNECT
            addresses = await self._resolve(listener, authority)
        except Refused as exc:
            host, port = (None, None) if authority is None else (authority.host, authority.port)
            await self._refuse(listener, ex, writer, kind, method, exc.code, host=host, port=port,
                               path=None if tunnel else _audit_path(path))
            return
        if not self._note(listener, ex, kind=kind, method=method, verdict=ALLOW, reason=codes.OK,
                          host=authority.host, port=authority.port, path=None if tunnel else _audit_path(path)):
            await self._send_fixed(writer, ex, 503, _body(codes.AUDIT_UNAVAILABLE))
            return
        upstream = await self._dial(addresses, authority.port)
        if upstream is None:
            ex.reason = CONNECT_FAILED
            await self._send_fixed(writer, ex, 502, _body(CONNECT_FAILED))
            return
        up_reader, up_writer = upstream
        try:
            if tunnel:
                ex.response_started, ex.status = True, 200
                writer.write(ESTABLISHED)
                await writer.drain()
                await self._splice(reader, writer, up_reader, up_writer, ex, client_to_upstream=True)
            else:
                await self._plain(head, path, authority, reader, writer, up_reader, up_writer, ex)
        except _UpstreamBroke:
            ex.reason = codes.UPSTREAM_ERROR
            await self._send_fixed(writer, ex, 502, _body(codes.UPSTREAM_ERROR))
        except (OSError, h11.ProtocolError):
            if ex.reason == codes.OK:
                ex.reason = codes.CLIENT_DISCONNECTED
        finally:
            up_writer.transport.abort()

    async def _resolve(self, listener: _Listener, authority: Authority) -> list[str]:
        """Resolve once, check every answer, the dial order. A place has at
        most ``lookups_per_place`` lookups in flight — a hanging one counts
        until it really ends, so one place cannot take every resolver
        thread."""
        if authority.ip is not None:
            return dial_order([str(authority.ip)])
        place = listener.workload.workload
        gate = self._lookups.setdefault(place, asyncio.Semaphore(self.limits.lookups_per_place))
        try:
            async with asyncio.timeout(self.limits.resolve_timeout_s):
                await gate.acquire()
                lookup = asyncio.ensure_future(self.resolver(authority.host, authority.port))
                lookup.add_done_callback(lambda done: (gate.release(), done.cancelled() or done.exception()))
                found = await asyncio.shield(lookup)
        except (TimeoutError, OSError, UnicodeError):
            raise Refused(RESOLVE_FAILED) from None
        return dial_order(list(found))

    async def _system_resolve(self, host: str, port: int) -> list[str]:
        loop = asyncio.get_running_loop()
        infos = await loop.run_in_executor(self._resolve_pool, socket.getaddrinfo, host, port, 0,
                                           socket.SOCK_STREAM)
        return [info[4][0] for info in infos]

    async def _dial(self, addresses: list[str], port: int):
        for ip in addresses:
            try:
                async with asyncio.timeout(self.config.connect_timeout_s):
                    return await self.dialer(ip, port)
            except (OSError, TimeoutError):
                continue
        return None

    async def _splice(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
                      up_reader: asyncio.StreamReader, up_writer: asyncio.StreamWriter, ex: _Exchange,
                      *, client_to_upstream: bool) -> None:
        """Bytes both ways (or only back, for a plain request) until both
        sides are done, one breaks, or nothing moved for ``tunnel_idle_s``.
        Once one side of a tunnel hung up the limit is short: a server that
        never closes would keep one of the place's connections for an hour."""
        last = [time.monotonic()]

        async def pump(src: asyncio.StreamReader, dst: asyncio.StreamWriter, counter: str) -> None:
            at: object = src
            try:
                while True:
                    at = src
                    data = await src.read(READ_SIZE)
                    if not data:
                        break
                    last[0] = time.monotonic()
                    at = dst
                    dst.write(data)
                    await dst.drain()
                    setattr(ex, counter, getattr(ex, counter) + len(data))
                last[0] = time.monotonic()
                at = dst
                if dst.can_write_eof():
                    dst.write_eof()
            except OSError:
                if ex.reason == codes.OK:
                    far = at is up_reader or at is up_writer
                    ex.reason = codes.UPSTREAM_ERROR if far else codes.CLIENT_DISCONNECTED
                raise

        pending = {asyncio.ensure_future(pump(up_reader, writer, "bytes_out"))}
        if client_to_upstream:
            pending.add(asyncio.ensure_future(pump(reader, up_writer, "bytes_in")))
        idle = self.limits.tunnel_idle_s if client_to_upstream else self.limits.plain_answer_idle_s
        open_sides = len(pending)
        try:
            while pending:
                if len(pending) < open_sides:
                    idle = self.limits.tunnel_half_closed_s
                done, pending = await asyncio.wait(pending, timeout=min(idle, 30.0),
                                                   return_when=asyncio.FIRST_COMPLETED)
                if any(not t.cancelled() and t.exception() is not None for t in done):
                    if ex.reason == codes.OK:
                        ex.reason = codes.CLIENT_DISCONNECTED
                    return
                if pending and time.monotonic() - last[0] > idle:
                    ex.reason = TUNNEL_IDLE
                    return
        finally:
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)

    async def _plain(self, head: _Head, path: str, authority: Authority, reader: asyncio.StreamReader,
                     writer: asyncio.StreamWriter, up_reader: asyncio.StreamReader,
                     up_writer: asyncio.StreamWriter, ex: _Exchange) -> None:
        """One plain request, rebuilt: the client's head without hop-by-hop
        and proxy headers, its body re-framed, then the answer back as it
        comes. Bytes after the request are never read."""
        listed = {t.strip().lower() for n, v in head.headers if n.lower() == "connection" for t in v.split(",")}
        headers = [("host", authority.host if authority.ip is None or authority.ip.version == 4
                    else f"[{authority.host}]")]
        headers += [(n, v) for n, v in head.headers if n.lower() not in PLAIN_DROP and n.lower() not in listed]
        framing = {n.lower(): v for n, v in head.headers if n.lower() in ("content-length", "transfer-encoding")}
        headers += list(framing.items())
        up = h11.Connection(h11.CLIENT)
        up_writer.write(up.send(h11.Request(method=head.method, target=path,
                                            headers=[*headers, ("connection", "close")])))
        while True:
            event = head.conn.next_event()
            if event is h11.NEED_DATA:
                head.conn.receive_data(await asyncio.wait_for(reader.read(READ_SIZE),
                                                              self.limits.plain_body_idle_s))
            elif isinstance(event, h11.Data):
                up_writer.write(up.send(h11.Data(data=event.data)))
                ex.bytes_in += len(event.data)
                await _upstream(up_writer.drain())
            elif isinstance(event, h11.EndOfMessage):
                up_writer.write(up.send(h11.EndOfMessage()))
                await _upstream(up_writer.drain())
                break
            else:
                raise h11.RemoteProtocolError("request")
        try:
            first = await _upstream(asyncio.wait_for(up_reader.read(READ_SIZE), self.limits.plain_answer_idle_s))
        except TimeoutError:
            ex.reason = codes.UPSTREAM_TIMEOUT
            await self._send_fixed(writer, ex, 504, _body(codes.UPSTREAM_TIMEOUT))
            return
        if not first:
            ex.reason = CONNECT_FAILED
            await self._send_fixed(writer, ex, 502, _body(CONNECT_FAILED))
            return
        ex.response_started = True
        ex.status = int(first[9:12]) if first[:7] == b"HTTP/1." and first[9:12].isdigit() else 0
        writer.write(first)
        ex.bytes_out += len(first)
        await writer.drain()
        await self._splice(reader, writer, up_reader, up_writer, ex, client_to_upstream=False)

    # -- model streams ----------------------------------------------------------

    def _stream_torn(self, plan: ForwardPlan, headers, tail: bytes) -> str | None:
        if plan.upstream != "model":
            return None
        ctype = next((v for n, v in headers if n == "content-type"), "")
        if not ctype.lower().startswith("text/event-stream"):
            return None
        last = tail.rstrip().rsplit(b"\n", 1)[-1].strip()
        return None if last in SSE_ENDS else MODEL_STREAM_TORN

    # -- the audit line -------------------------------------------------------

    async def _refuse(self, listener: _Listener, ex: _Exchange, writer: asyncio.StreamWriter, kind: str,
                      method: str, code: str, *, host: str | None = None, port: int | None = None,
                      path: str | None = None) -> None:
        self._note(listener, ex, kind=kind, method=method, verdict=REFUSE, reason=code, host=host, port=port,
                   path=path)
        await self._send_fixed(writer, ex, _status(code), _body(code))

    def _audit_decision(self, listener: _Listener, ex: _Exchange, decision: Decision) -> bool:
        kind = decision.upstream if decision.upstream in UPSTREAMS else (
            "local" if decision.decision == LOCAL else "unknown")
        host = port = None
        if decision.plan is not None:  # what is dialled, also when the list changes meanwhile
            host, port = _address(decision.plan.target)
        elif kind in UPSTREAMS:
            host, port = _address(listener.workload.binding.upstreams[kind].target)
        return self._note(listener, ex, kind=kind, method=decision.method, verdict=decision.decision,
                          reason=decision.reason, host=host, port=port, path=decision.path or None)

    def _note(self, listener: _Listener, ex: _Exchange, *, kind: str, method: str, verdict: str, reason: str,
              host: str | None = None, port: int | None = None, path: str | None = None) -> bool:
        """Keep the request's record for its one line. ``False``: not on
        record, so not forwarded (an allow whose line could not be written)."""
        ex.reason = reason
        if verdict != ALLOW and not listener.budget.take():
            listener.budget.suppressed[reason] += 1
            return True
        if verdict == ALLOW:
            try:
                if not self.audit.stdout_ok():
                    raise AuditUnavailable()
                self.audit.write_file_only(b"")  # the file can be opened
                if self._audit_lost:  # a full disk opens files too: one line has to go through
                    self._write_line(_line({"ts": _now(), "event": "audit_back"}))
                    self._audit_lost = False
            except AuditUnavailable:
                oplog(self.log, "audit_unavailable", place=listener.workload.workload)
                verdict, reason = REFUSE, codes.AUDIT_UNAVAILABLE
                ex.reason = reason
                self._keep(listener, ex, kind, method, verdict, reason, host, port, path)
                return False
        self._keep(listener, ex, kind, method, verdict, reason, host, port, path)
        return True

    def _keep(self, listener, ex, kind, method, verdict, reason, host, port, path) -> None:
        self._records[ex.id] = {"place": listener.workload.workload, "kind": kind, "method": method[:16],
                                "host": host, "port": port, "path": path, "verdict": verdict}
        ex.audited = True

    def _audit_completion(self, ex: _Exchange) -> None:
        record = self._records.pop(ex.id, None)
        if record is None:
            return
        reason = ex.reason
        if record["kind"] == "model" and ex.response_started and reason in TORN_REASONS:
            reason = MODEL_STREAM_TORN
        if reason == codes.GUARD_SHUTDOWN and record["place"] in self._removing:
            reason = PLACE_REMOVED
        try:
            self._write_line(_line({
                "ts": _now(), "id": ex.id, **record, "reason": reason, "status": ex.status,
                "bytes_in": ex.bytes_in, "bytes_out": ex.bytes_out,
                "seconds": round(time.monotonic() - ex.t0, 3),
            }))
        except Exception:  # noqa: BLE001
            self._audit_lost = True
            oplog(self.log, "audit_unavailable")

    def _write_aggregates(self) -> None:
        for place, listener in self._listeners.items():
            suppressed = listener.budget.suppressed
            if not suppressed:
                continue
            try:
                self._write_line(_line({"ts": _now(), "place": place, "event": "refusals_aggregated",
                                        "count": sum(suppressed.values()), "reasons": dict(sorted(suppressed.items()))}))
            except Exception:  # noqa: BLE001 - kept, tried again next interval
                oplog(self.log, "audit_unavailable", place=place)
                continue
            listener.budget.suppressed.clear()


def _audit_path(path: str | None) -> str | None:
    return None if path is None else path.split("?", 1)[0].split("#", 1)[0][:PATH_CAP]


# -- the process ------------------------------------------------------------------

EXIT_OK, EXIT_START, EXIT_ALREADY_RUNNING, EXIT_UNHEALTHY = 0, 3, 5, 1


async def run(env: Mapping[str, str]) -> int:
    log = sys.stderr.buffer
    stdout = open(os.dup(sys.stdout.fileno()), "wb", buffering=0)  # noqa: SIM115 - lives as long as the guard
    audit = AuditLog(Path(env.get("MC_PLACE_AUDIT_FILE", DEFAULT_AUDIT_FILE)), stream=stdout)
    guard = PlaceGuard(Path(env.get("MC_PLACE_SOCKET_ROOT", DEFAULT_SOCKET_ROOT)),
                       Path(env.get("MC_PLACE_CONTROL", DEFAULT_CONTROL)), audit, log=log)
    try:
        await guard.start()
    except GuardStartError as exc:
        await guard.stop(grace=0)
        oplog(log, "guard_exit", code=exc.code)
        return EXIT_ALREADY_RUNNING if exc.code == "guard_already_running" else EXIT_START
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    await stop.wait()
    await guard.stop(grace=5.0)
    oplog(log, "guard_stopped")
    return EXIT_OK


def health(env: Mapping[str, str]) -> int:
    """The container's health check: the control socket answers."""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(3)
            s.connect(env.get("MC_PLACE_CONTROL", DEFAULT_CONTROL))
            s.sendall(b"GET /health HTTP/1.1\r\nhost: guard\r\nconnection: close\r\n\r\n")
            said = s.recv(16)
    except OSError:
        return EXIT_UNHEALTHY
    return EXIT_OK if said.startswith(b"HTTP/1.1 200") else EXIT_UNHEALTHY


def main(argv: list[str] | None = None) -> None:
    args = sys.argv[1:] if argv is None else argv
    if args == ["health"]:
        sys.exit(health(os.environ))
    sys.setswitchinterval(0.0002)  # as the sealed guard (__main__.GIL_SWITCH_INTERVAL_S)
    sys.exit(asyncio.run(run(os.environ)))


if __name__ == "__main__":
    main()
