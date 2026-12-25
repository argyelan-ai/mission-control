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
import collections
import concurrent.futures
import fcntl
import json
import os
import select
import socket
import stat
import sys
import threading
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
from app.egress_proxy.audit import aggregate_line, completion_line, decision_line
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
LOCK_NAME = ".egress-guard.lock"  # one guard per socket root (flock)
SOCKET_MODE = 0o666  # the mount is the boundary on the sealed side (§3)
DIRECTORY_MODE = 0o755
READ_SIZE = 64 * 1024
MAX_UPSTREAM_HEAD = 64 * 1024
BODY_REASON_PREFIX = "egress_body_"
NO_BODY_STATUSES = frozenset({204, 304})
# Upstreams whose HTTP/1.1 answer may end by closing the connection (no length,
# no chunking — RFC 9112 §6.3 rule 8). Model servers stream SSE that way
# (e.g. a BaseHTTP server: ``Connection: close`` and nothing else). MC's
# backend always frames its answers, so a close-delimited MC answer stays a
# protocol error: there a cut stream would only look complete.
CLOSE_DELIMITED_UPSTREAMS = frozenset({"model"})
CLOSE_FRAMING = "close"
STREAM_TAIL = 64  # the last bytes of an answer the end-of-stream hook sees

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
    # refusal/local audit lines per workload: burst, then rate; the rest is
    # aggregated into one line per interval
    refusal_burst: int = 200
    refusal_rate_per_s: float = 20.0
    summary_interval_s: float = 10.0
    # requests per workload whose body is being read and checked at once
    # (bounds memory and CPU one workload can take from the others)
    body_slots: int = 2
    max_body_chunks: int = 4096  # a chunked body in more pieces is refused
    yield_every_events: int = 64  # let other connections run while parsing
    offload_body_bytes: int = 64 * 1024  # larger bodies are checked in a thread
    check_threads: int = 2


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


class StdoutUnavailable(AuditUnavailable):
    """The stdout copy cannot take the line (consumer stalled or gone). The
    file is still writable; nothing was written."""


class AuditLog:
    """Append-only JSON lines: the file on the guard's audit volume, plus
    the same line on ``stream`` (stdout).

    Order, so that **the file is always the truthful record**:

    1. stdout must have room (its queue is bounded and it is not broken) —
       else ``StdoutUnavailable`` and nothing is written anywhere;
    2. the line is appended to the file — else ``AuditUnavailable``;
    3. the line is queued for stdout. A dedicated thread writes the queue;
       a stalled log consumer blocks that thread, never the event loop. The
       queue then fills and new requests are refused (fail closed) until the
       consumer catches up. A stdout that fails (closed pipe) stays broken:
       every later request is refused, and its refusal still lands in the
       file (``write_file_only``).

    The file is opened per line (``O_APPEND``), so a rotated or replaced file
    is picked up without a restart. Rotation is by size: ``audit.jsonl`` →
    ``audit.jsonl.1`` … ``.<backups>``.
    """

    def __init__(self, path: Path, *, stream: BinaryIO | None = None,
                 max_bytes: int = 64 * 1024 * 1024, backups: int = 4,
                 stdout_queue_lines: int = 4096) -> None:
        self.path = Path(path)
        self.stream = stream
        self.max_bytes = max_bytes
        self.backups = backups
        self.stdout_queue_lines = stdout_queue_lines
        self._queue: collections.deque[bytes] = collections.deque()
        self._cond = threading.Condition()
        self._pending = 0  # queued + being written
        self._broken = False
        self._closed = False
        self._thread: threading.Thread | None = None

    def prepare(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            os.close(os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_CLOEXEC, 0o640))
        except OSError:
            raise AuditUnavailable() from None
        if self.stream is not None and self._thread is None:
            self._closed = False
            self._thread = threading.Thread(target=self._stdout_loop, name="egress-audit-stdout", daemon=True)
            self._thread.start()

    # -- stdout -------------------------------------------------------------

    def _stdout_loop(self) -> None:
        while True:
            with self._cond:
                while not self._queue and not self._closed:
                    self._cond.wait()
                if not self._queue and self._closed:
                    return
                line = self._queue.popleft()
            try:
                if not self._broken:
                    self.stream.write(line)
                    self.stream.flush()
            except Exception:  # noqa: BLE001 - the consumer is gone
                self._broken = True
            with self._cond:
                self._pending -= 1
                self._cond.notify_all()

    @property
    def stdout_broken(self) -> bool:
        return self._broken

    def stdout_ok(self) -> bool:
        return self.stream is None or (not self._broken and self._pending < self.stdout_queue_lines)

    def flush(self, timeout: float) -> bool:
        """Wait until stdout has every queued line (tests, shutdown)."""
        deadline = time.monotonic() + timeout
        with self._cond:
            while self._pending and not self._broken:
                left = deadline - time.monotonic()
                if left <= 0:
                    return False
                self._cond.wait(left)
        return True

    def close(self, timeout: float = 2.0) -> None:
        self.flush(timeout)
        with self._cond:
            self._closed = True
            self._cond.notify_all()
        if self._thread is not None:
            self._thread.join(timeout)
        self._thread = None

    # -- the file -----------------------------------------------------------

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

    def write_file_only(self, line: bytes) -> None:
        try:
            self._rotate(len(line))
            fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_CLOEXEC, 0o640)
            try:
                view = memoryview(line)
                while view:
                    view = view[os.write(fd, view):]
            finally:
                os.close(fd)
        except Exception:  # noqa: BLE001 - any failure means "not on record"
            raise AuditUnavailable() from None

    def write(self, line: bytes) -> None:
        if not self.stdout_ok():
            raise StdoutUnavailable()
        self.write_file_only(line)
        if self.stream is not None:
            with self._cond:
                self._queue.append(line)
                self._pending += 1
                self._cond.notify_all()


class _RefusalBudget:
    """Token bucket for refusal and local lines of one workload (allow lines
    are never limited). Past the budget, refusals are counted and written as
    one aggregate line per interval, so a flood of refused connections
    cannot rotate the allow lines out of the retained audit."""

    def __init__(self, burst: int, rate: float) -> None:
        self.burst = burst
        self.rate = rate
        self.tokens = float(burst)
        self.at = time.monotonic()
        self.suppressed: collections.Counter[str] = collections.Counter()

    def take(self) -> bool:
        now = time.monotonic()
        self.tokens = min(self.burst, self.tokens + (now - self.at) * self.rate)
        self.at = now
        if self.tokens >= 1:
            self.tokens -= 1
            return True
        return False


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _address(target: str) -> tuple[str, int]:
    m = TARGET_RE.fullmatch(target)
    if m is None:  # parse_binding validated it already
        raise ValueError("binding target")
    return m.group("host").strip("[]"), int(m.group("port") or 80)


def _head_refusal(head: bytes) -> str | None:
    """Checks on the raw head that ``h11`` is lenient about. Only ever adds a
    refusal:

    - bare-LF line ends and folded (continuation) header lines;
    - a duplicate ``Content-Length`` line, or one that is not plain digits
      (``h11`` merges identical duplicates and comma lists like ``5, 5``);
    - more than one ``Transfer-Encoding`` line, or one that is not exactly
      ``chunked``.
    """
    raw = bytes(head)
    while raw.startswith(b"\r\n"):
        raw = raw[2:]
    end = raw.find(b"\r\n\r\n")
    if end < 0 or b"\n" in raw[:end].replace(b"\r\n", b""):
        return codes.REQUEST_MALFORMED
    cl = te = 0
    for line in raw[:end].split(b"\r\n")[1:]:
        if line[:1] in (b" ", b"\t"):
            return codes.REQUEST_MALFORMED
        name, _, value = line.partition(b":")
        name, value = name.strip().lower(), value.strip()
        if name == b"content-length":
            cl += 1
            if not value.isdigit():
                return codes.FRAMING_INVALID
        elif name == b"transfer-encoding":
            te += 1
            if value.lower() != b"chunked":
                return codes.FRAMING_INVALID
    if cl > 1 or te > 1:
        return codes.FRAMING_INVALID
    return None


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
    body_slot: bool = False
    framing: str | None = None  # "close": the upstream ended the body by closing


@dataclass
class _Listener:
    workload: WorkloadPolicy
    path: Path
    addresses: dict[str, tuple[str, int]]
    in_flight: dict[str, int]
    budget: _RefusalBudget
    open: int = 0
    bodies: int = 0  # requests whose body is being read or checked
    server: asyncio.AbstractServer | None = None
    inode: int | None = None


class _PathInvalid(Exception):
    pass


@dataclass
class _Head:
    method: str
    target: str
    headers: list[tuple[str, str]]
    conn: h11.Connection = field(repr=False)


@dataclass
class _Parsed:
    request: Request
    conn: h11.Connection = field(repr=False)


class Guard:
    """All listeners of one guard process."""

    # Methods that may come as HTTP/1.0 (none here: a 1.0 answer is
    # close-delimited; the place guard takes a 1.0 CONNECT, Python's own).
    HTTP10_METHODS: frozenset[str] = frozenset()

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
                budget=_RefusalBudget(self.config.refusal_burst, self.config.refusal_rate_per_s),
            )
        self._tasks: set[asyncio.Task] = set()
        self._stopping = False
        self._lock_fd: int | None = None
        self._summary: asyncio.Task | None = None
        self._executor: concurrent.futures.ThreadPoolExecutor | None = None

    # -- introspection (health of the guard itself, tests) -----------------

    def socket_path(self, workload: str) -> Path:
        return self._listeners[workload].path

    def open_connections(self, workload: str) -> int:
        return self._listeners[workload].open

    def in_flight(self, workload: str, upstream: str) -> int:
        return self._listeners[workload].in_flight[upstream]

    def serving(self) -> list[str]:
        return sorted(slug for slug, listener in self._listeners.items() if listener.server is not None)

    # -- start / stop -------------------------------------------------------

    async def start(self) -> None:
        """Take the socket root's lock, then bind every listener it can.

        A workload whose socket path is not safe (its directory is a symlink
        or not owned by the guard, a directory sits where the socket
        belongs) or cannot be bound is skipped with one log line and a fixed
        code; the others run (ADR-114 §7). ``GuardStartError`` when another
        guard holds the root, the audit file cannot be opened, or no
        workload can be served."""
        await self._open()
        for slug, listener in self._listeners.items():
            try:
                await self._bind(listener)
            except _PathInvalid:
                oplog(self.log, "socket_path_invalid", workload=slug)
                continue
            except OSError:
                oplog(self.log, "socket_bind_failed", workload=slug)
                continue
            oplog(self.log, "listening", workload=slug, profile=listener.workload.profile.id,
                  profile_hash=listener.workload.profile.hash)
        if not self.serving():
            raise GuardStartError("no_workload")
        self._summary = asyncio.ensure_future(self._summary_loop())

    async def _open(self) -> None:
        """Take the socket root's lock, open the audit file, start the check
        threads."""
        self._stopping = False
        try:
            self.socket_root.mkdir(mode=DIRECTORY_MODE, parents=True, exist_ok=True)
            fd = os.open(self.socket_root / LOCK_NAME,
                         os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
        except OSError:
            raise GuardStartError("socket_root_invalid") from None
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            oplog(self.log, "guard_already_running")
            raise GuardStartError("guard_already_running") from None
        self._lock_fd = fd
        try:
            self.audit.prepare()
        except AuditUnavailable:
            raise GuardStartError("audit_unavailable") from None
        self._executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=self.config.check_threads, thread_name_prefix="egress-check")

    async def _bind(self, listener: _Listener) -> None:
        """Bind one workload's socket without ever following a symlink.

        The workload directory must be a real directory owned by the guard
        (``lstat``, opened ``O_NOFOLLOW``); its mode is set on the open
        descriptor, so the umask does not matter. A stale entry where the
        socket belongs (a crashed guard's socket, or anything else but a
        directory) is unlinked relative to that descriptor. The socket is
        bound under a umask that yields ``0666`` — no ``chmod`` on a path."""
        directory = listener.path.parent
        try:
            os.mkdir(directory, DIRECTORY_MODE)
        except FileExistsError:
            pass
        st = os.lstat(directory)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid():
            raise _PathInvalid
        dfd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            os.fchmod(dfd, DIRECTORY_MODE)
            try:
                entry = os.stat(SOCKET_NAME, dir_fd=dfd, follow_symlinks=False)
            except FileNotFoundError:
                entry = None
            if entry is not None:
                if stat.S_ISDIR(entry.st_mode):
                    raise _PathInvalid
                os.unlink(SOCKET_NAME, dir_fd=dfd)
        finally:
            os.close(dfd)
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            old = os.umask(0o777 & ~SOCKET_MODE)
            try:
                sock.bind(str(listener.path))
            finally:
                os.umask(old)
            sock.listen(128)
            st = os.lstat(listener.path)
            if not stat.S_ISSOCK(st.st_mode) or stat.S_IMODE(st.st_mode) != SOCKET_MODE:
                raise _PathInvalid
            listener.inode = st.st_ino
            listener.server = await asyncio.start_unix_server(partial(self._handle, listener), sock=sock)
        except BaseException:
            sock.close()
            raise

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
        if self._summary is not None:
            self._summary.cancel()
            await asyncio.gather(self._summary, return_exceptions=True)
            self._summary = None
        self._write_aggregates()
        if self._executor is not None:
            self._executor.shutdown(wait=False, cancel_futures=True)
            self._executor = None
        self.audit.close()
        if self._lock_fd is not None:
            os.close(self._lock_fd)  # releases the flock
            self._lock_fd = None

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
            self._release_body(listener, ex)
            try:
                writer.close()
            except Exception:  # noqa: BLE001
                pass
            if task is not None:
                self._tasks.discard(task)

    async def _serve(self, listener: _Listener, reader: asyncio.StreamReader,
                     writer: asyncio.StreamWriter, ex: _Exchange) -> None:
        parsed = await self._read_request(listener, reader, ex)
        if parsed is None:
            return
        await self._serve_parsed(listener, reader, writer, ex, parsed)

    async def _serve_parsed(self, listener: _Listener, reader: asyncio.StreamReader,
                            writer: asyncio.StreamWriter, ex: _Exchange, parsed: _Parsed | Decision) -> None:
        if isinstance(parsed, Decision):
            self._release_body(listener, ex)
            # refused before the body was read: answer, then drop what is
            # still arriving so the sealed side reads the answer, not a reset
            await self._answer(listener, ex, writer, parsed)
            await self._linger(reader, writer)
            return

        request = parsed.request
        if len(request.body) > self.config.offload_body_bytes and self._executor is not None:
            # strict JSON of a large body in a thread: the event loop keeps
            # serving the other workloads meanwhile
            decision = await asyncio.get_running_loop().run_in_executor(
                self._executor, decide, request, listener.workload)
        else:
            decision = decide(request, listener.workload)
        self._release_body(listener, ex)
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

    async def _read_request(self, listener: _Listener, reader: asyncio.StreamReader,
                            ex: _Exchange) -> _Parsed | Decision | None:
        head = await self._read_head(listener, reader)
        if not isinstance(head, _Head):
            return head
        return await self._read_body(listener, reader, ex, head)

    async def _read_head(self, listener: _Listener, reader: asyncio.StreamReader) -> _Head | Decision | None:
        """The request head, and the checks on it that need no rule."""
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

        if event.http_version != b"1.1" and not (event.http_version == b"1.0" and method in self.HTTP10_METHODS):
            return refusal(codes.HTTP_VERSION_REFUSED, workload, method, target)
        refused = _head_refusal(head)
        if refused is not None:
            return refusal(refused, workload, method, target)
        if "content-length" in names and "transfer-encoding" in names:
            return refusal(codes.FRAMING_INVALID, workload, method, target)
        if "expect" in names:
            return refusal(codes.EXPECT_REFUSED, workload, method, target)
        return _Head(method=method, target=target, headers=headers, conn=conn)

    async def _read_body(self, listener: _Listener, reader: asyncio.StreamReader, ex: _Exchange,
                         head: _Head) -> _Parsed | Decision:
        cfg = self.config
        workload = listener.workload
        method, target, headers, conn = head.method, head.target, head.headers, head.conn
        names = [n.lower() for n, _ in headers]
        # The route, method, query and header rules need no body: refuse on
        # them before the body is read, in the core's own order. Only
        # body-dependent reasons wait for the body.
        probe = decide(Request(method=method, target=target, body=b"",
                               headers=[(n, v) for n, v in headers
                                        if n.lower() not in ("content-length", "transfer-encoding")]),
                       workload)
        if probe.decision == REFUSE and not probe.reason.startswith(BODY_REASON_PREFIX):
            return probe
        limit = request_body_limit(target, workload, method)
        declared = next((v for n, v in headers if n.lower() == "content-length"), None)
        has_body = "transfer-encoding" in names or (declared is not None and int(declared) > 0)
        if limit == 0 and has_body and probe.decision == ALLOW:
            # The request line matched a rule without a body rule: no body,
            # and it is not read.
            return refusal(codes.BODY_NOT_ALLOWED, workload, method, target,
                           upstream=probe.upstream, rule=probe.rule)
        if declared is not None and int(declared) > limit:
            return refusal(codes.BODY_TOO_LARGE, workload, method, target)
        if "transfer-encoding" in names or (declared is not None and int(declared) > 0):
            # bodies being read and checked at once, per workload: one
            # workload's uploads cannot take the memory and CPU of all
            if listener.bodies >= cfg.body_slots:
                return refusal(codes.CONCURRENCY_LIMIT, workload, method, target)
            listener.bodies += 1
            ex.body_slot = True

        body = bytearray()
        chunks = events = 0
        try:
            async with asyncio.timeout(cfg.body_timeout_s):
                while True:
                    event = conn.next_event()
                    if event is h11.NEED_DATA:
                        conn.receive_data(await reader.read(READ_SIZE))
                        continue
                    events += 1
                    if events % cfg.yield_every_events == 0:
                        await asyncio.sleep(0)  # buffered data: let other connections run
                    if isinstance(event, h11.Data):
                        if event.chunk_start:
                            chunks += 1
                            if chunks > cfg.max_body_chunks:
                                return refusal(codes.FRAMING_INVALID, workload, method, target)
                        body += event.data
                        if len(body) > limit:
                            return refusal(codes.BODY_TOO_LARGE, workload, method, target)
                        continue
                    if isinstance(event, h11.EndOfMessage):
                        if event.headers:  # trailers would be headers nobody checked
                            return refusal(codes.FRAMING_INVALID, workload, method, target)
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
        host, port = _address(plan.target)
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
                if event.http_version != b"1.1":
                    raise _UpstreamProtocol  # an HTTP/1.0 answer
                upstream_names = {n.lower() for n, _ in event.headers.raw_items()}
                framed = bool(upstream_names & {b"content-length", b"transfer-encoding"})
                no_body = answer.status in NO_BODY_STATUSES or plan.method == "HEAD"
                if not framed and not no_body:
                    # the body ends when the upstream closes: a cut stream looks
                    # complete on the wire, so the completion line says so
                    if plan.upstream not in CLOSE_DELIMITED_UPSTREAMS:
                        raise _UpstreamProtocol
                    ex.framing = CLOSE_FRAMING
                if answer.status in NO_BODY_STATUSES:
                    # nothing follows the head: no length or chunking may claim otherwise
                    headers = [(n, v) for n, v in answer.headers
                               if n not in ("transfer-encoding", "content-length")]
                else:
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
                tail = b""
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
                        tail = (tail + bytes(event.data[-STREAM_TAIL:]))[-STREAM_TAIL:]
                    elif isinstance(event, h11.EndOfMessage):
                        torn = self._stream_torn(plan, headers, tail)
                        if torn is not None:
                            ex.reason = torn
                            writer.transport.abort()  # never a clean end of a stream that did not end
                            return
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

    def _stream_torn(self, plan: ForwardPlan, headers: Sequence[tuple[str, str]], tail: bytes) -> str | None:
        """The reason a whole-looking answer did not really end, or ``None``.
        The sealed guard passes every answer the upstream ended; the place
        guard overrides this."""
        return None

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

    @staticmethod
    def _release_body(listener: _Listener, ex: _Exchange) -> None:
        if ex.body_slot:
            ex.body_slot = False
            listener.bodies -= 1

    def _audit_decision(self, listener: _Listener, ex: _Exchange, decision: Decision) -> bool:
        """Put the decision on record. ``False`` means "not forwarded, not
        answered as decided": the caller answers 503 audit_unavailable.

        Allow lines are always written. Refusal and local lines past the
        workload's budget are counted instead (one aggregate line per
        interval). When stdout cannot take the line, the file gets the
        truthful record: this request refused as audit_unavailable."""
        if decision.decision != ALLOW and not listener.budget.take():
            listener.budget.suppressed[decision.reason] += 1
            ex.reason = decision.reason
            return True
        try:
            self.audit.write(decision_line(decision, listener.workload, request_id=ex.id, ts=_now()))
        except StdoutUnavailable:
            oplog(self.log, "audit_unavailable", workload=listener.workload.workload, code="stdout")
            self._record_unavailable(listener, ex, decision)
            return False
        except Exception:  # noqa: BLE001 - not on record → refuse
            oplog(self.log, "audit_unavailable", workload=listener.workload.workload)
            return False
        ex.audited = True
        ex.reason = decision.reason
        return True

    def _record_unavailable(self, listener: _Listener, ex: _Exchange, decision: Decision) -> None:
        refused = refusal(codes.AUDIT_UNAVAILABLE, listener.workload, decision.method, decision.path)
        if not listener.budget.take():
            listener.budget.suppressed[refused.reason] += 1
            return
        try:
            self.audit.write_file_only(decision_line(refused, listener.workload, request_id=ex.id, ts=_now()))
        except Exception:  # noqa: BLE001 - nothing more can be recorded
            return
        ex.audited = True
        ex.reason = refused.reason

    def _write_line(self, line: bytes) -> None:
        try:
            self.audit.write(line)
        except StdoutUnavailable:
            self.audit.write_file_only(line)

    def _write_aggregates(self) -> None:
        for slug, listener in self._listeners.items():
            suppressed = listener.budget.suppressed
            if not suppressed:
                continue
            try:
                self._write_line(aggregate_line(workload=slug, count=sum(suppressed.values()),
                                                reasons=dict(suppressed), ts=_now()))
            except Exception:  # noqa: BLE001 - kept, tried again next interval
                oplog(self.log, "audit_unavailable", workload=slug)
                continue
            listener.budget.suppressed = collections.Counter()

    async def _summary_loop(self) -> None:
        while True:
            await asyncio.sleep(self.config.summary_interval_s)
            self._write_aggregates()

    def _audit_completion(self, ex: _Exchange) -> None:
        try:
            self._write_line(completion_line(
                request_id=ex.id, status=ex.status, bytes_in=ex.bytes_in, bytes_out=ex.bytes_out,
                ms=int((time.monotonic() - ex.t0) * 1000), ts=_now(), reason=ex.reason, framing=ex.framing))
        except Exception:  # noqa: BLE001
            oplog(self.log, "audit_unavailable")
