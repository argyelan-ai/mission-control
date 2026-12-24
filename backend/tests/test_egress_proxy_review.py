"""ADR-114 PR C — fixes from the independent security review of the socket
proxy. One section per finding:

1. a refusal flood cannot push allow lines out of the retained audit
2. one workload cannot slow another down (chunk floods, 16 MiB bodies)
3. a broken stdout leaves the audit file truthful; SIGTERM still exits 0
4. a stalled stdout consumer refuses new requests instead of freezing them
5. only HTTP/1.1
6. comma-list lengths, request trailers, bare-LF heads, folded headers refused
7. no-body upstream statuses (204/304) carry no length or chunking
8. the socket path is never followed through a symlink; one bad path skips
   one workload, not the guard
9. one guard per socket root
"""
from __future__ import annotations

import asyncio
import io
import json
import os
import shutil
import signal
import socket
import statistics
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from app.egress_proxy import codes, server
from app.egress_proxy.profile import load_profile
from app.egress_proxy.server import Guard, GuardStartError, ProxyConfig

from tests.egress_proxy_harness import (
    HOST,
    env_name,
    http_request,
    parse_response,
    profile_with,
    raw_answer,
    read_all,
    short_tmp,
    world,
)

BACKEND = Path(__file__).resolve().parents[1]
GET = b"GET /mc/health HTTP/1.1\r\nhost: x\r\n\r\n"


async def _eventually(cond, timeout=5.0):
    async with asyncio.timeout(timeout):
        while not cond():
            await asyncio.sleep(0.01)


def _drain(fd: int) -> None:
    try:
        while os.read(fd, 1 << 20):
            pass
    except OSError:  # closed by the test
        pass


def rfd_open(fd: int) -> bool:
    try:
        os.fstat(fd)
    except OSError:
        return False
    return True


def _retained(w) -> list[dict]:
    out = []
    for p in sorted(w.audit_path.parent.glob("audit.jsonl*")):
        out.extend(json.loads(line) for line in p.read_text().splitlines())
    return out


# ── 1. refusal flood ────────────────────────────────────────────────────


async def test_refusal_flood_cannot_push_allow_lines_out_of_the_audit():
    cfg = ProxyConfig(refusal_burst=20, refusal_rate_per_s=5, summary_interval_s=0.2)
    async with world(config=cfg, audit_kwargs={"max_bytes": 20_000, "backups": 1}) as w:
        assert (await w.get("/mc/health")).status == 200
        first_allow = next(x["id"] for x in w.audit_lines() if x.get("decision") == "allow")
        for _ in range(600):  # garbage: every one is refused
            resp = await w.send(b"X\r\n\r\n")
            assert resp.status == 400
        for _ in range(20):
            assert (await w.get("/mc/health")).status == 200
        await asyncio.sleep(0.4)  # one summary interval
        lines = _retained(w)
        assert first_allow in {x.get("id") for x in lines}
        allows = [x for x in lines if x.get("decision") == "allow"]
        assert len(allows) == 21  # allow lines are never dropped
        refused = [x for x in lines if x.get("decision") == "refuse"]
        assert len(refused) <= 40
        summaries = [x for x in lines if x.get("event") == "refusals_aggregated"]
        assert sum(s["count"] for s in summaries) + len(refused) == 600
        assert all(set(s["reasons"]) == {codes.REQUEST_MALFORMED} for s in summaries)


# ── 2. cross-workload latency ───────────────────────────────────────────


class _Upstream(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"  # the guard refuses HTTP/1.0 answers

    def log_message(self, *a):
        pass

    def do_GET(self):
        body = b'{"ok":true}'
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def _binding(slug: str, port: int) -> dict:
    # "localhost" is a service name to the binding validator; the backend's
    # render-time check is what keeps real bindings off loopback
    return {"workload": slug, "profile": "sealed.reader", "profile_hash": load_profile("sealed.reader").hash,
            "upstreams": {"mc": {"target": f"http://localhost:{port}", "credential_env": env_name(slug)},
                          "model": {"target": f"http://localhost:{port}", "model": "m"}}}


class _GuardProcess:
    def __init__(self, root: Path, bindings: list[dict], *, stdout=subprocess.DEVNULL, env_extra=None):
        self.root = root
        (root / "bindings.json").write_text(json.dumps({"v": 1, "bindings": bindings}))
        env = {"PATH": os.environ.get("PATH", ""), "PYTHONPATH": str(BACKEND),
               "MC_EGRESS_BINDINGS": str(root / "bindings.json"), "MC_EGRESS_SOCKET_ROOT": str(root / "run"),
               "MC_EGRESS_AUDIT_FILE": str(root / "audit" / "audit.jsonl"), **(env_extra or {})}
        for b in bindings:
            env[env_name(b["workload"])] = "tok-" + b["workload"]
        self.p = subprocess.Popen([sys.executable, "-m", "app.egress_proxy"], cwd=BACKEND, env=env,
                                  stdout=stdout, stderr=subprocess.PIPE)

    def sock(self, slug):
        return str(self.root / "run" / slug / "egress.sock")

    def wait(self, slug, timeout=15):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            assert self.p.poll() is None
            if os.path.exists(self.sock(slug)):
                try:
                    if _req(self.sock(slug), GET, 5).startswith(b"HTTP/1.1 200"):
                        return
                except OSError:
                    pass
            time.sleep(0.05)
        raise AssertionError("guard did not come up")

    def stop(self):
        if self.p.poll() is None:
            self.p.send_signal(signal.SIGTERM)
        out, err = self.p.communicate(timeout=20)
        return self.p.returncode, out, err


def _req(path: str, data: bytes, timeout: float = 10) -> bytes:
    s = socket.socket(socket.AF_UNIX)
    s.settimeout(timeout)
    s.connect(path)
    s.sendall(data)
    out = b""
    try:
        while chunk := s.recv(65536):
            out += chunk
    except OSError:
        pass
    s.close()
    return out


def _chunk_flood(path: str, stop: threading.Event) -> None:
    blob = b"1\r\na\r\n" * 20000
    while not stop.is_set():
        try:
            s = socket.socket(socket.AF_UNIX)
            s.connect(path)
            s.sendall(b"POST /model/v1/chat/completions HTTP/1.1\r\nhost: x\r\ncontent-type: application/json\r\n"
                      b"transfer-encoding: chunked\r\n\r\n")
            while not stop.is_set():
                s.sendall(blob)
        except OSError:
            pass


def _json_flood(path: str, stop: threading.Event, body: bytes) -> None:
    head = (b"POST /model/v1/chat/completions HTTP/1.1\r\nhost: x\r\ncontent-type: application/json\r\n"
            b"content-length: %d\r\n\r\n" % len(body))
    while not stop.is_set():
        try:
            s = socket.socket(socket.AF_UNIX)
            s.connect(path)
            s.sendall(head + body)
            s.recv(100)
            s.close()
        except OSError:
            pass


def _p95(path: str, n: int = 40) -> float:
    xs = []
    for _ in range(n):
        t = time.monotonic()
        assert _req(path, GET).startswith(b"HTTP/1.1 200")
        xs.append((time.monotonic() - t) * 1000)
        time.sleep(0.03)
    return statistics.quantiles(xs, n=20)[18]


@pytest.fixture
def upstream_port():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Upstream)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv.server_address[1]
    srv.shutdown()


@pytest.fixture
def root():
    r = short_tmp()
    yield r
    shutil.rmtree(r, ignore_errors=True)


LATENCY_BOUND_MS = 150


def test_one_workload_flooding_does_not_slow_another_down(root, upstream_port):
    guard = _GuardProcess(root, [_binding("alpha", upstream_port), _binding("beta", upstream_port)])
    try:
        guard.wait("alpha")
        guard.wait("beta")
        msg = '{"role":"user","content":"a"},'
        big = ('{"messages":[' + msg * ((16 * 2**20 - 200) // len(msg))).rstrip(",").encode() + b"]}"
        results = {}
        for name, target, args, k in (("chunks", _chunk_flood, (), 4), ("json16MiB", _json_flood, (big,), 4)):
            stop = threading.Event()
            threads = [threading.Thread(target=target, args=(guard.sock("beta"), stop, *args), daemon=True)
                       for _ in range(k)]
            for t in threads:
                t.start()
            time.sleep(1.0)
            try:
                # A busy test machine alone can be slow for a moment; a missing
                # protection is slow every time. So the best of three counts.
                for _ in range(3):
                    results[name] = min(results.get(name, float("inf")), _p95(guard.sock("alpha")))
                    if results[name] < LATENCY_BOUND_MS:
                        break
            finally:
                stop.set()
                for t in threads:
                    t.join(10)
        assert all(v < LATENCY_BOUND_MS for v in results.values()), results
    finally:
        guard.stop()


async def test_a_request_body_of_many_tiny_chunks_is_refused():
    async with world() as w:
        many = b"1\r\na\r\n" * 5000 + b"0\r\n\r\n"
        resp = await w.send(b"POST /model/v1/chat/completions HTTP/1.1\r\nhost: x\r\ncontent-type: application/json\r\n"
                            b"transfer-encoding: chunked\r\n\r\n" + many)
        assert resp.status == 400 and resp.json() == {"error": codes.FRAMING_INVALID}
        assert w.model.connections == 0


async def test_bodies_read_at_once_are_capped_per_workload():
    cfg = ProxyConfig(body_slots=1, body_timeout_s=30)
    async with world(slugs=("alpha", "beta"), config=cfg) as w:
        _, held = await w.open("alpha")  # a body that never finishes holds alpha's one slot
        held.write(http_request("POST", "/model/v1/chat/completions",
                                [HOST, ("content-type", "application/json"), ("content-length", "100")]) + b"{")
        await held.drain()
        await asyncio.sleep(0.1)
        body = json.dumps({"messages": [{"role": "user", "content": "x"}]}).encode()
        req = http_request("POST", "/model/v1/chat/completions", [HOST, ("content-type", "application/json")], body)
        resp = await w.send(req, slug="alpha")
        assert resp.status == 429 and resp.json() == {"error": codes.CONCURRENCY_LIMIT}
        assert (await w.send(req, slug="beta")).status == 200
        held.close()


# ── 3. stdout broken ────────────────────────────────────────────────────


class _BreaksAfter(io.RawIOBase):
    def __init__(self, n: int):
        self.n = n
        self.data = bytearray()

    def writable(self):
        return True

    def write(self, b):
        if self.n <= 0:
            raise BrokenPipeError
        self.n -= 1
        self.data += b
        return len(b)


async def test_broken_stdout_keeps_the_audit_file_truthful():
    async with world(stdout_stream=_BreaksAfter(0)) as w:
        first = await w.get("/mc/health")  # stdout breaks while this one runs
        await _eventually(lambda: not w.guard.audit.stdout_ok())
        second = await w.get("/mc/health")
        assert second.status == 503 and second.json() == {"error": codes.AUDIT_UNAVAILABLE}
        lines = w.audit_lines()
        decisions = {x["id"]: x for x in lines if "decision" in x}
        completions = {x["id"] for x in lines if "status" in x}
        allowed = [i for i, x in decisions.items() if x["decision"] == "allow"]
        # every allow on file was forwarded and has its completion
        assert len(allowed) == len(w.mc.requests) == (1 if first.status == 200 else 0)
        assert set(allowed) <= completions
        assert [x["reason"] for x in decisions.values()][-1] == codes.AUDIT_UNAVAILABLE


def test_guard_with_a_closed_stdout_refuses_and_exits_0_on_sigterm(root, upstream_port):
    r, wfd = os.pipe()
    os.close(r)
    guard = _GuardProcess(root, [_binding("alpha", upstream_port)], stdout=wfd)
    os.close(wfd)
    try:
        deadline = time.monotonic() + 15
        while not os.path.exists(guard.sock("alpha")):
            assert time.monotonic() < deadline and guard.p.poll() is None
            time.sleep(0.05)
        answers = [_req(guard.sock("alpha"), GET, 5)[:12] for _ in range(5)]
        assert answers[-1] == b"HTTP/1.1 503"
        lines = [json.loads(x) for x in (root / "audit" / "audit.jsonl").read_text().splitlines()]
        allowed = {x["id"] for x in lines if x.get("decision") == "allow"}
        assert allowed <= {x["id"] for x in lines if "status" in x}
    finally:
        code, _, err = guard.stop()
    assert code == 0, err[-400:]


# ── 4. stalled stdout ───────────────────────────────────────────────────


async def test_stalled_stdout_consumer_refuses_instead_of_freezing():
    rfd, wfd = os.pipe()
    os.set_blocking(wfd, True)
    stream = os.fdopen(wfd, "wb", buffering=0)
    try:
        async with world(slugs=("alpha", "beta"), stdout_stream=stream,
                         audit_kwargs={"stdout_queue_lines": 50}) as w:
            loop = asyncio.get_running_loop()
            # a guard that blocks on stdout freezes this loop too: the
            # watchdog then closes the pipe, so the test fails instead of hanging
            watchdog = threading.Timer(5, os.close, (rfd,))
            watchdog.start()
            refused = None
            for i in range(3000):
                start = loop.time()
                resp = await w.get("/mc/health", slug="alpha", timeout=3)
                assert loop.time() - start < 2, "the guard froze"
                if resp.status == 503:
                    refused = i
                    break
                assert resp.status == 200
            assert refused is not None
            start = loop.time()
            other = await w.get("/_egress/health", slug="beta", timeout=3)
            assert loop.time() - start < 1 and other.status == 503
            watchdog.cancel()
            assert not watchdog.finished.is_set() or rfd_open(rfd), "the guard froze"
            # the consumer catches up: the guard serves again
            drain = threading.Thread(target=_drain, args=(rfd,), daemon=True)
            drain.start()
            await _eventually(lambda: w.guard.audit.stdout_ok(), timeout=5)
            assert (await w.get("/mc/health", slug="alpha")).status == 200
    finally:
        stream.close()
        if rfd_open(rfd):
            os.close(rfd)


# ── 5./6. request framing ───────────────────────────────────────────────


@pytest.mark.parametrize("raw,reason", [
    (b"GET /mc/health HTTP/1.0\r\n\r\n", codes.HTTP_VERSION_REFUSED),
    (b"GET /mc/health HTTP/1.0\r\nhost: x\r\n\r\n", codes.HTTP_VERSION_REFUSED),
    (b"GET /mc/health HTTP/2.0\r\nhost: x\r\n\r\n", codes.HTTP_VERSION_REFUSED),
    (b"PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n", codes.HTTP_VERSION_REFUSED),
    (b"GET /mc/health HTTP/1.1\nhost: x\n\n", codes.REQUEST_MALFORMED),
    (b"GET /mc/health HTTP/1.1\r\nhost: x\nx-a: b\r\n\r\n", codes.REQUEST_MALFORMED),
    (b"GET /mc/health HTTP/1.1\r\nhost: x\r\nx-a: b\r\n authorization: Bearer evil\r\n\r\n",
     codes.REQUEST_MALFORMED),
    (b"POST /model/v1/chat/completions HTTP/1.1\r\nhost: x\r\ncontent-type: application/json\r\n"
     b"content-length: 2, 2\r\n\r\n{}", codes.FRAMING_INVALID),
    (b"POST /model/v1/chat/completions HTTP/1.1\r\nhost: x\r\ncontent-type: application/json\r\n"
     b"transfer-encoding: chunked, chunked\r\n\r\n0\r\n\r\n", None),
    (b"POST /model/v1/chat/completions HTTP/1.1\r\nhost: x\r\ncontent-type: application/json\r\n"
     b"transfer-encoding: chunked\r\n\r\n2\r\n{}\r\n0\r\nauthorization: Bearer evil\r\n\r\n", codes.FRAMING_INVALID),
])
async def test_framing_the_guard_refuses(raw, reason):
    async with world() as w:
        resp = await w.send(raw)
        assert resp.status == 400
        if reason is not None:
            assert resp.json() == {"error": reason}
        assert w.mc.connections == 0 and w.model.connections == 0


# ── 7. no-body statuses ─────────────────────────────────────────────────


@pytest.mark.parametrize("head", [
    b"HTTP/1.1 204 No Content\r\ncontent-length: 5\r\n\r\n",
    b"HTTP/1.1 204 No Content\r\ncontent-length: 0\r\n\r\n",
    b"HTTP/1.1 204 No Content\r\ntransfer-encoding: chunked\r\n\r\n",
])
async def test_no_body_statuses_carry_no_framing_headers(head):
    async with world(mc=raw_answer(lambda req: head)) as w:
        resp = await w.get("/mc/health")
        # (a 304 never passes: every 3xx gets the core's fixed redirect refusal)
        assert resp.status == 204 and resp.body == b"" and resp.complete
        names = {n for n, _ in resp.headers}
        assert "content-length" not in names and "transfer-encoding" not in names


# ── 8. socket path ──────────────────────────────────────────────────────


def _guard(root: Path, slugs=("alpha", "beta")) -> Guard:
    from tests.egress_proxy_harness import VECTORS
    from app.egress_proxy.binding import build_workload
    import copy
    workloads = []
    for slug in slugs:
        b = copy.deepcopy(VECTORS.binding)
        b["workload"] = slug
        b["upstreams"]["mc"]["credential_env"] = env_name(slug)
        b["profile_hash"] = load_profile("sealed.reader").hash
        workloads.append(build_workload(b, {env_name(slug): "t"}))
    return Guard(workloads, root / "run", server.AuditLog(root / "audit" / "audit.jsonl", stream=io.BytesIO()),
                 log=io.BytesIO())


@pytest.mark.parametrize("kind", ["symlink_dir", "symlink_to_file", "dangling_symlink", "file", "fifo", "dir"])
async def test_a_bad_socket_path_skips_only_that_workload(root, kind):
    victim = root / "victim.txt"
    victim.write_text("precious")
    os.chmod(victim, 0o600)
    other = root / "other"
    other.mkdir()
    d = root / "run" / "alpha"
    if kind == "symlink_dir":
        (root / "run").mkdir()
        os.symlink(other, d)
    else:
        d.mkdir(parents=True)
        s = d / "egress.sock"
        if kind == "symlink_to_file":
            os.symlink(victim, s)
        elif kind == "dangling_symlink":
            os.symlink(root / "nope", s)
        elif kind == "file":
            s.write_text("x")
        elif kind == "fifo":
            os.mkfifo(s)
        elif kind == "dir":
            s.mkdir()
    g = _guard(root)
    await g.start()
    try:
        assert (root / "run" / "beta" / "egress.sock").is_socket()
        assert victim.read_text() == "precious" and (victim.stat().st_mode & 0o777) == 0o600
        assert os.listdir(other) == []
        alpha = root / "run" / "alpha" / "egress.sock"
        if kind in ("symlink_dir", "dir"):
            assert g.serving() == ["beta"]
            assert b"socket_path_invalid" in g.log.getvalue()
        else:
            # our own directory: a stale entry of any kind is replaced by the socket
            assert g.serving() == ["alpha", "beta"] and alpha.is_socket() and not alpha.is_symlink()
    finally:
        await g.stop(grace=0.1)
    assert os.listdir(other) == [] and victim.read_text() == "precious"


async def test_no_servable_workload_is_a_start_error(root):
    (root / "run").mkdir()
    for slug in ("alpha", "beta"):
        os.symlink(root, root / "run" / slug)
    g = _guard(root)
    with pytest.raises(GuardStartError) as exc:
        await g.start()
    assert exc.value.code == "no_workload"
    await g.stop(grace=0.1)


async def test_modes_do_not_depend_on_the_umask(root):
    old = os.umask(0o077)
    try:
        g = _guard(root, ("alpha",))
        await g.start()
    finally:
        os.umask(old)
    try:
        assert (os.lstat(root / "run" / "alpha").st_mode & 0o777) == 0o755
        assert (os.lstat(root / "run" / "alpha" / "egress.sock").st_mode & 0o777) == 0o666
    finally:
        await g.stop(grace=0.1)


# ── 9. one guard per root ───────────────────────────────────────────────


async def test_a_second_guard_on_the_same_root_does_not_start(root):
    first = _guard(root)
    await first.start()
    try:
        second = _guard(root)
        with pytest.raises(GuardStartError) as exc:
            await second.start()
        assert exc.value.code == "guard_already_running"
        await second.stop(grace=0.1)
        assert (root / "run" / "alpha" / "egress.sock").is_socket()  # the first one's socket is untouched
    finally:
        await first.stop(grace=0.1)
    third = _guard(root)
    await third.start()  # the lock is released with the first guard
    await third.stop(grace=0.1)


def test_second_guard_process_exits_with_its_code(root, upstream_port):
    one = _GuardProcess(root, [_binding("alpha", upstream_port)])
    try:
        one.wait("alpha")
        two = _GuardProcess(root, [_binding("alpha", upstream_port)])
        code, _, err = two.stop() if two.p.wait(timeout=15) is not None else (None, b"", b"")
        assert code == 5
        assert b"guard_already_running" in err
        assert _req(one.sock("alpha"), GET).startswith(b"HTTP/1.1 200")
    finally:
        one.stop()


@pytest.mark.parametrize("answer", [
    b"HTTP/1.0 200 OK\r\ncontent-type: application/json\r\n\r\n{\"ok\":",  # close-delimited, cut
    b"HTTP/1.1 200 OK\r\ncontent-type: application/json\r\n\r\n{\"ok\":",  # no framing at all
])
async def test_close_delimited_mc_answers_are_refused(answer):
    async with world(mc=raw_answer(lambda req: answer)) as w:
        resp = await w.get("/mc/health")
        assert resp.status == 502 and resp.json() == {"error": codes.UPSTREAM_PROTOCOL}


# A model server's streamed answer as it is on the wire (BaseHTTP-style SSE):
# HTTP/1.1, ``Connection: close``, neither length nor chunking — the body ends
# when the server closes (RFC 9112 §6.3 rule 8).
BASEHTTP_SSE_HEAD = (b"HTTP/1.1 200 OK\r\nServer: BaseHTTP/0.6 Python/3.12.3\r\n"
                     b"Date: Mon, 14 Dec 2026 10:00:00 GMT\r\nContent-Type: text/event-stream\r\n"
                     b"Cache-Control: no-cache\r\nConnection: close\r\n\r\n")


def close_delimited(chunks, *, head=BASEHTTP_SSE_HEAD, gates=(), delay=0.0, stall_after=None):
    async def h(req, r):
        await r.raw(head)
        for i, chunk in enumerate(chunks):
            if stall_after is not None and i >= stall_after:
                await asyncio.Event().wait()
            await r.raw(chunk)
            if i < len(gates):
                await gates[i].wait()
            elif delay:
                await asyncio.sleep(delay)
        req.finished = True  # then the stub closes: the end of the body
    return h


def _chat() -> bytes:
    body = json.dumps({"messages": [{"role": "user", "content": "hi"}], "stream": True}).encode()
    return http_request("POST", "/model/v1/chat/completions", [HOST, ("content-type", "application/json")], body)


async def _completions(w) -> list[dict]:
    await _eventually(lambda: any("status" in x for x in w.audit_lines()))
    return [x for x in w.audit_lines() if "status" in x]


async def test_close_delimited_model_stream_reaches_the_client_chunked_and_incrementally():
    gates = [asyncio.Event(), asyncio.Event()]
    chunks = [b"data: {\"choices\":[]}\n\n", b"data: two\n\n", b"data: [DONE]\n\n"]
    async with world(model=close_delimited(chunks, gates=gates)) as w:
        reader, writer = await w.open()
        writer.write(_chat())
        await writer.drain()
        received = bytearray()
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
        headers = dict(resp.headers)
        assert headers["transfer-encoding"] == "chunked" and "content-length" not in headers
        assert headers["content-type"] == "text/event-stream"
        (done,) = await _completions(w)
        assert done["reason"] == codes.OK and done["framing"] == "close"
        assert done["bytes_out"] == len(b"".join(chunks))


async def test_framed_answers_carry_no_framing_field():
    async with world() as w:
        assert (await w.get("/mc/health")).status == 200
        (done,) = await _completions(w)
        assert "framing" not in done


async def test_close_delimited_stream_cut_midway_is_visible_in_the_audit():
    # the server dies after one event: on the wire that looks like the end
    async with world(model=close_delimited([b"data: {\"choices\":[]}\n\n"])) as w:
        resp = await w.send(_chat(), method="POST")
        assert resp.status == 200 and resp.body == b"data: {\"choices\":[]}\n\n"
        (done,) = await _completions(w)
        assert done["framing"] == "close"  # the record says: ended by close, may be cut


@pytest.mark.parametrize("split", [3, 7, 12])
async def test_token_split_across_the_close_boundary_is_cut(split):
    token = "tok-vector-workload"
    chunks = [b"data: x\n\n", b"data: " + token[:split].encode(), token[split:].encode()]
    async with world(model=close_delimited(chunks, delay=0.05)) as w:
        resp = await w.send(_chat(), method="POST")
        assert w.tokens["vector-workload"] == token
        assert resp.status == 200 and not resp.complete
        assert token.encode() not in resp.raw
        (done,) = await _completions(w)
        assert done["reason"] == codes.RESPONSE_CREDENTIAL_ECHO


async def test_a_token_prefix_at_the_close_is_released_intact():
    chunks = [b"data: x\n\n", b"data: tok-vector"]
    async with world(model=close_delimited(chunks, delay=0.05)) as w:
        resp = await w.send(_chat(), method="POST")
        assert resp.status == 200 and resp.complete and resp.body == b"".join(chunks)


async def test_close_delimited_stream_keeps_the_size_cap():
    loader = profile_with(lambda doc: doc["upstreams"]["model"]["limits"].update(max_response_body=1000))
    async with world(profile_loader=loader, model=close_delimited([b"y" * 400] * 5)) as w:
        resp = await w.send(_chat(), method="POST")
        assert resp.status == 200 and not resp.complete and len(resp.body) <= 1000
        (done,) = await _completions(w)
        assert done["reason"] == codes.RESPONSE_TOO_LARGE


async def test_close_delimited_stream_keeps_the_idle_timeout():
    loader = profile_with(lambda doc: doc["upstreams"]["model"]["limits"].update(idle_timeout_s=1))
    async with world(profile_loader=loader, model=close_delimited([b"data: a\n\n", b"data: b\n\n"],
                                                                  stall_after=1)) as w:
        start = asyncio.get_running_loop().time()
        resp = await w.send(_chat(), method="POST")
        assert asyncio.get_running_loop().time() - start < 3
        assert resp.status == 200 and not resp.complete
        (done,) = await _completions(w)
        assert done["reason"] == codes.UPSTREAM_TIMEOUT


@pytest.mark.parametrize("head", [
    BASEHTTP_SSE_HEAD.replace(b"HTTP/1.1", b"HTTP/1.0"),
    b"HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\ntransfer-encoding: gzip\r\n\r\n",
])
async def test_model_answers_with_other_framing_are_still_refused(head):
    async with world(model=close_delimited([b"data: a\n\n"], head=head)) as w:
        resp = await w.send(_chat(), method="POST")
        assert resp.status == 502 and resp.json() == {"error": codes.UPSTREAM_PROTOCOL}
