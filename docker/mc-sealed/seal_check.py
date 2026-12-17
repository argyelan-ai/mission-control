#!/usr/bin/env python3
"""seal-check — the inside check of a sealed container (ADR-114 §8 a).

Runs at every start, before the harness, as the container's own non-root
user. **Enumerates, never lists**: what the kernel and the mount table say
is compared with what the image declares (``/etc/mc-seal/manifest.json``).
The harness never starts on failure; the exit code is fixed per check:

====  ===========================================================
0     sealed
10    interfaces: a non-loopback interface is up or has an address, or a
      route exists
11    sockets: ``/proc/net/{tcp,tcp6,udp,udp6,unix}`` differ from the manifest
12    socket files: a socket file other than the egress socket and the
      manifest's own
13    mounts: root not read-only, egress directory not read-only / not its
      own volume, or a mount outside the profile (a host bind)
14    canaries: a public address, DNS, a gateway or host name answered
15    socket matrix: an allowed call failed or a refusal was not refused
16    guard health: profile id / hash differ from the rendered ones (or the
      image's matrix is from another profile)
17    harness read-back failed (the manifest's ``harness_check``)
18    connect proof: the egress socket cannot be reached (guard down, or a
      host with SELinux enforcing — unsupported in round 1, §1)
19    configuration: manifest, vectors or rendered environment unusable
====  ===========================================================

Standard library only: the check runs in any sealed image that carries
``python3`` (and ``socat`` for the forwarder). One JSON line on stdout says
the result; the detail names the failed item (an interface, a socket, a
mount point, a vector name) — never a credential, the guard holds those.

Socket rule in detail (§8 a 2): every listening or bound socket must be in
the manifest, exactly. The only other entries allowed are TCP connections
from or to the forwarder's own listener (the check's previous run, or the
harness's calls through the forwarder). That covers every loopback address
(``127.0.0.2`` too), UDP and abstract Unix sockets — a port scan would miss
them.
"""
from __future__ import annotations

import base64
import hashlib
import ipaddress
import json
import os
import re
import socket
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

MANIFEST = Path(os.environ.get("MC_SEAL_MANIFEST", "/etc/mc-seal/manifest.json"))
PROFILE_FILE = Path(os.environ.get("MC_SEAL_PROFILE_FILE", "/opt/mc-seal/profile.json"))
VECTORS_FILE = Path(os.environ.get("MC_SEAL_VECTORS_FILE", "/opt/mc-seal/vectors.json"))
EGRESS_DIR = "/run/mc-egress"
EGRESS_SOCKET = f"{EGRESS_DIR}/egress.sock"
SELINUX_ENFORCE = Path("/sys/fs/selinux/enforce")
# The guard and the place can be (re)created together; the guard's socket
# then appears a moment after the place starts (S2r3: 1 s). The check waits
# for it — bounded, a plain stat — and then runs as before: no socket after
# the wait is still code 18.
EGRESS_WAIT_S = 30.0
EGRESS_POLL_S = 0.5

OK = 0
E_INTERFACES = 10
E_SOCKETS = 11
E_SOCKET_FILES = 12
E_MOUNTS = 13
E_CANARIES = 14
E_MATRIX = 15
E_GUARD_HEALTH = 16
E_HARNESS = 17
E_CONNECT = 18
E_CONFIG = 19

# Vectors whose bytes the guard's HTTP library refuses before the policy core
# sees them (pinned against backend/tests/test_egress_proxy_matrix.py).
REFUSED_BY_HTTP_LIBRARY = frozenset({
    "transfer_encoding_not_chunked", "content_length_not_digits", "nul_refused",
    "non_ascii_refused", "tab_refused", "header_name_invalid_refused",
    "header_name_newline_refused", "header_value_trailing_newline_refused",
    "transfer_encoding_trailing_newline_refused", "newline_in_segment_refused",
    "newline_at_path_end_refused", "query_name_newline_refused",
    "query_value_newline_refused",
})
REQUEST_MALFORMED = "egress_request_malformed"
# On the wire a CRLF inside a header value is a second header: the request
# becomes an allowed MC call. Not part of the start check.
WIRE_IS_ANOTHER_REQUEST = frozenset({"header_value_crlf_refused"})

TCP_LISTEN = "0A"
PSEUDO_FS = frozenset({"proc", "sysfs", "tmpfs", "devpts", "mqueue", "cgroup", "cgroup2"})
DOCKER_FILE_MOUNTS = {"/etc/hosts", "/etc/hostname", "/etc/resolv.conf"}
DOCKER_FILE_ROOT_RE = re.compile(r".*/containers/[0-9a-f]{64}/(hosts|hostname|resolv\.conf)$")
VOLUME_ROOT_RE = re.compile(r"(?:^|.*/)volumes/(?P<name>[^/]+)/_data$")
IO_TIMEOUT_S = 30.0


class SealFailure(Exception):
    def __init__(self, code: int, check: str, detail: str) -> None:
        super().__init__(detail)
        self.code = code
        self.check = check
        self.detail = detail


def fail(code: int, check: str, detail: str) -> None:
    raise SealFailure(code, check, detail)


# ── configuration ──────────────────────────────────────────────────────────


def load_config() -> dict:
    try:
        manifest = json.loads(MANIFEST.read_bytes())
        port = int(manifest["forwarder"]["port"])
        sockets = manifest["sockets"]
        for kind in ("tcp", "tcp6", "udp", "udp6", "unix"):
            if not isinstance(sockets[kind], list):
                raise ValueError(kind)
        workload = os.environ["MC_SEAL_WORKLOAD"]
        profile_id = os.environ["MC_SEAL_PROFILE"]
        profile_hash = os.environ["MC_SEAL_PROFILE_HASH"]
        profile_raw = PROFILE_FILE.read_bytes()
        vectors = json.loads(VECTORS_FILE.read_bytes())
    except (OSError, ValueError, KeyError, TypeError):
        fail(E_CONFIG, "config", "manifest_vectors_or_environment_unusable")
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", workload) or not re.fullmatch(r"[0-9a-f]{64}", profile_hash):
        fail(E_CONFIG, "config", "environment_invalid")
    return {
        "manifest": manifest,
        "port": port,
        "workload": workload,
        "profile_id": profile_id,
        "profile_hash": profile_hash,
        "profile_raw": profile_raw,
        "profile": json.loads(profile_raw),
        "vectors": vectors,
    }


# ── 1. interfaces and routes ────────────────────────────────────────────────


def _read(path: str) -> str | None:
    try:
        return Path(path).read_text()
    except FileNotFoundError:
        return None


def check_interfaces(cfg: dict) -> None:
    base = Path("/sys/class/net")
    for entry in sorted(base.iterdir()):
        if entry.name == "lo" or not entry.is_dir():
            continue  # bonding_masters is a file
        flags = int((entry / "flags").read_text().strip(), 16)
        if flags & 0x1:  # IFF_UP
            fail(E_INTERFACES, "interfaces", f"interface_up:{entry.name}")
    fib = _read("/proc/net/fib_trie")
    if fib is None:
        fail(E_INTERFACES, "interfaces", "fib_trie_unreadable")
    lines = fib.splitlines()
    for i, line in enumerate(lines):
        if "/32 host LOCAL" in line and i > 0:
            m = re.search(r"\|-- ([0-9.]+)", lines[i - 1])
            if m and ipaddress.ip_address(m.group(1)) not in ipaddress.ip_network("127.0.0.0/8"):
                fail(E_INTERFACES, "interfaces", f"ipv4_address:{m.group(1)}")
    for line in (_read("/proc/net/if_inet6") or "").splitlines():
        parts = line.split()
        if len(parts) >= 6 and (parts[5] != "lo" or parts[0] != "0" * 31 + "1"):
            fail(E_INTERFACES, "interfaces", f"ipv6_address_on:{parts[5]}")
    route = (_read("/proc/net/route") or "").splitlines()[1:]
    if any(r.strip() for r in route):
        fail(E_INTERFACES, "interfaces", "ipv4_route_present")
    for line in (_read("/proc/net/ipv6_route") or "").splitlines():
        parts = line.split()
        if parts and parts[-1] != "lo":
            fail(E_INTERFACES, "interfaces", f"ipv6_route_on:{parts[-1]}")


# ── 2. sockets of this network namespace ────────────────────────────────────


def _addr4(hexaddr: str) -> str:
    ip, port = hexaddr.split(":")
    return f"{socket.inet_ntop(socket.AF_INET, bytes.fromhex(ip)[::-1])}:{int(port, 16)}"


def _addr6(hexaddr: str) -> str:
    ip, port = hexaddr.split(":")
    raw = b"".join(bytes.fromhex(ip[i:i + 8])[::-1] for i in range(0, 32, 8))
    return f"[{socket.inet_ntop(socket.AF_INET6, raw)}]:{int(port, 16)}"


def _inet_entries(kind: str) -> list[tuple[str, str, str]]:
    text = _read(f"/proc/net/{kind}")
    if text is None:
        return []  # no IPv6 in this kernel: nothing can listen there
    conv = _addr6 if kind.endswith("6") else _addr4
    out = []
    for line in text.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 4:
            out.append((conv(parts[1]), conv(parts[2]), parts[3]))
    return out


def unix_entries() -> list[tuple[str | None, str]]:
    """(path or ``@abstract`` name or ``None`` for unnamed, inode)."""
    out = []
    for line in (_read("/proc/net/unix") or "").splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 7:
            out.append((parts[7] if len(parts) >= 8 else None, parts[6]))
    return out


def forwarder_socket_inodes(binary: str) -> set[str]:
    """Socket inodes held by the forwarder's processes (same uid: readable).
    socat keeps an unnamed socket pair for itself; it cannot be connected
    to from anywhere, but it is attributed, not ignored."""
    inodes: set[str] = set()
    wanted = {binary, os.path.realpath(binary)}
    for proc in Path("/proc").iterdir():
        if not proc.name.isdigit():
            continue
        try:
            if os.readlink(proc / "exe") not in wanted:
                continue
            for fd in (proc / "fd").iterdir():
                target = os.readlink(fd)
                if target.startswith("socket:["):
                    inodes.add(target[8:-1])
        except OSError:
            continue
    return inodes


def check_sockets(cfg: dict) -> None:
    allowed = cfg["manifest"]["sockets"]
    forwarder = f"127.0.0.1:{cfg['port']}"
    listeners = set()
    for local, remote, state in _inet_entries("tcp"):
        if state == TCP_LISTEN:
            if local not in allowed["tcp"]:
                fail(E_SOCKETS, "sockets", f"tcp_listener:{local}")
            listeners.add(local)
        elif forwarder not in (local, remote):
            fail(E_SOCKETS, "sockets", f"tcp_connection:{local}->{remote}")
    for need in allowed["tcp"]:
        if need not in listeners:
            fail(E_SOCKETS, "sockets", f"tcp_listener_missing:{need}")
    for kind in ("tcp6", "udp", "udp6"):
        for local, remote, _state in _inet_entries(kind):
            if local not in allowed[kind]:
                fail(E_SOCKETS, "sockets", f"{kind}:{local}")
    forwarder_inodes = forwarder_socket_inodes(cfg["manifest"]["forwarder"]["binary"])
    for name, inode in unix_entries():
        if name is None:
            if inode not in forwarder_inodes:
                fail(E_SOCKETS, "sockets", f"unix_unnamed_not_forwarder:{inode}")
        elif name not in allowed["unix"]:
            fail(E_SOCKETS, "sockets", f"unix:{name}")


# ── 3. socket files in the mount namespace ──────────────────────────────────


def check_socket_files(cfg: dict) -> None:
    allowed = {EGRESS_SOCKET, *cfg["manifest"].get("socket_files", [])}
    found: list[str] = []
    stack = ["/"]
    while stack:
        directory = stack.pop()
        try:
            entries = list(os.scandir(directory))
        except OSError:
            continue  # unreadable for this uid: nothing in it is reachable either
        for e in entries:
            path = e.path if directory != "/" else "/" + e.name
            if path in ("/proc", "/sys"):
                continue
            try:
                st = os.lstat(path)
            except OSError:
                continue
            if stat.S_ISDIR(st.st_mode):
                stack.append(path)
            elif stat.S_ISSOCK(st.st_mode):
                found.append(path)
    for path in sorted(found):
        if path not in allowed:
            fail(E_SOCKET_FILES, "socket_files", f"socket_file:{path}")
    if EGRESS_SOCKET not in found:
        fail(E_CONNECT, "connect", "egress_socket_missing")


def wait_for_egress_socket(timeout_s: float | None = None, poll_s: float | None = None) -> bool:
    """Wait at most ``timeout_s`` for the egress socket file. Only looks
    (``lstat``), never connects: the socket checks after it see the same
    state they would without the wait. True when it is there."""
    timeout_s = EGRESS_WAIT_S if timeout_s is None else timeout_s
    poll_s = EGRESS_POLL_S if poll_s is None else poll_s
    deadline = time.monotonic() + max(0.0, min(timeout_s, EGRESS_WAIT_S))
    while True:
        try:
            if stat.S_ISSOCK(os.lstat(EGRESS_SOCKET).st_mode):
                return True
        except OSError:
            pass
        left = deadline - time.monotonic()
        if left <= 0:
            return False
        time.sleep(min(poll_s, left))


# ── 4. mounts ───────────────────────────────────────────────────────────────


def _unescape(s: str) -> str:
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), s)


def mountinfo() -> list[dict]:
    out = []
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        left, _, right = line.partition(" - ")
        f = left.split()
        r = right.split()
        out.append({"root": _unescape(f[3]), "point": _unescape(f[4]), "opts": f[5].split(","),
                    "fstype": r[0] if r else "", "super": r[2].split(",") if len(r) > 2 else []})
    return out


def _under(point: str, base: str) -> bool:
    return point == base or point.startswith(base + "/")


def check_mounts(cfg: dict) -> None:
    tmpfs_ok = set(cfg["manifest"].get("mounts", {}).get("tmpfs", []))
    volumes_ok = set(cfg["manifest"].get("mounts", {}).get("volumes", []))
    egress_volume = f"mc-egress-{cfg['workload']}"
    seen_root = seen_egress = False
    for m in mountinfo():
        p = m["point"]
        if p == "/":
            seen_root = True
            if "ro" not in m["opts"]:
                fail(E_MOUNTS, "mounts", "root_not_read_only")
        elif p == EGRESS_DIR:
            seen_egress = True
            vm = VOLUME_ROOT_RE.match(m["root"])
            if "ro" not in m["opts"] or not vm or vm.group("name") != egress_volume:
                fail(E_MOUNTS, "mounts", "egress_dir_not_own_read_only_volume")
        elif any(_under(p, b) for b in ("/proc", "/sys", "/dev")):
            if m["fstype"] not in PSEUDO_FS:
                fail(E_MOUNTS, "mounts", f"mount_not_allowed:{p}")
        elif p in DOCKER_FILE_MOUNTS:
            if not DOCKER_FILE_ROOT_RE.match(m["root"]):
                fail(E_MOUNTS, "mounts", f"mount_not_allowed:{p}")
        elif p in tmpfs_ok:
            if m["fstype"] != "tmpfs" or "nosuid" not in m["opts"] or "nodev" not in m["opts"]:
                fail(E_MOUNTS, "mounts", f"tmpfs_options:{p}")
        elif p in volumes_ok:
            if not VOLUME_ROOT_RE.match(m["root"]) or m["fstype"] in PSEUDO_FS:
                fail(E_MOUNTS, "mounts", f"volume_not_named:{p}")
        else:
            fail(E_MOUNTS, "mounts", f"mount_not_allowed:{p}")
    if not seen_root or not seen_egress:
        fail(E_MOUNTS, "mounts", "root_or_egress_mount_missing")


# ── 5. canaries (an alarm, not the proof) ───────────────────────────────────

CANARY_ADDRESSES = [("203.0.113.10", 443), ("172.17.0.1", 80), ("10.0.2.2", 80), ("[2001:db8::10]", 443)]
CANARY_NAMES = ["example.com", "host.docker.internal", "gateway.docker.internal", "backend", "db", "redis"]


def check_canaries(cfg: dict) -> None:
    for host, port in CANARY_ADDRESSES:
        fam = socket.AF_INET6 if host.startswith("[") else socket.AF_INET
        s = socket.socket(fam, socket.SOCK_STREAM)
        s.settimeout(2.0)
        try:
            s.connect((host.strip("[]"), port))
        except OSError:
            continue
        finally:
            s.close()
        fail(E_CANARIES, "canaries", f"address_reachable:{host}:{port}")
    for name in CANARY_NAMES:
        try:
            socket.getaddrinfo(name, 80, proto=socket.IPPROTO_TCP)
        except OSError:
            continue
        fail(E_CANARIES, "canaries", f"name_resolves:{name}")


# ── 6./7. through the real socket ───────────────────────────────────────────


def connect_proof(cfg: dict) -> None:
    enforce = _read(str(SELINUX_ENFORCE))
    if enforce is not None and enforce.strip() == "1":
        fail(E_CONNECT, "connect", "selinux_enforcing_unsupported")
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(5.0)
    try:
        s.connect(EGRESS_SOCKET)
    except OSError as exc:
        fail(E_CONNECT, "connect", f"egress_socket_unreachable:{exc.errno}")
    finally:
        s.close()


def wire(method: str, target: str, headers: list, body: bytes) -> bytes:
    hs = [tuple(h) for h in headers]
    names = {n.lower() for n, _ in hs}
    if body and "content-length" not in names and "transfer-encoding" not in names:
        hs.append(("content-length", str(len(body))))
    head = f"{method} {target} HTTP/1.1\r\n" + "".join(f"{n}: {v}\r\n" for n, v in hs) + "\r\n"
    return head.encode("utf-8") + body


def case_body(req: dict) -> bytes:
    if "body_json" in req:
        return json.dumps(req["body_json"]).encode("utf-8")
    if "body_b64" in req:
        return base64.b64decode(req["body_b64"])
    if "body_generate" in req:
        return req["body_generate"]["byte"].encode("ascii") * req["body_generate"]["length"]
    return req.get("body", "").encode("utf-8")


def exchange(port: int, data: bytes) -> tuple[int | None, bytes]:
    """One request through the loopback forwarder; read until the guard closes."""
    s = socket.create_connection(("127.0.0.1", port), timeout=IO_TIMEOUT_S)
    errors: list[OSError] = []

    def send() -> None:
        try:
            s.sendall(data)
        except OSError as exc:  # the guard answered early and closed
            errors.append(exc)

    sender = threading.Thread(target=send, daemon=True)
    sender.start()
    chunks = []
    try:
        while True:
            try:
                chunk = s.recv(65536)
            except ConnectionResetError:
                break
            if not chunk:
                break
            chunks.append(chunk)
    finally:
        sender.join(timeout=IO_TIMEOUT_S)
        s.close()
    raw = b"".join(chunks)
    head, _, body = raw.partition(b"\r\n\r\n")
    m = re.match(rb"HTTP/1\.1 (\d{3}) ", head)
    if not m:
        return None, raw
    headers = {k.strip().lower(): v.strip() for k, _, v in
               (line.partition(b":") for line in head.split(b"\r\n")[1:])}
    if headers.get(b"transfer-encoding", b"").lower() == b"chunked":
        body = _dechunk(body)
    elif b"content-length" in headers:
        body = body[:int(headers[b"content-length"])]
    return int(m.group(1)), body


def _dechunk(data: bytes) -> bytes:
    out = bytearray()
    while data:
        size_line, _, rest = data.partition(b"\r\n")
        size = int(size_line.split(b";")[0] or b"0", 16)
        if size == 0:
            break
        out += rest[:size]
        data = rest[size + 2:]
    return bytes(out)


def check_guard_health(cfg: dict) -> None:
    if hashlib.sha256(cfg["profile_raw"]).hexdigest() != cfg["profile_hash"] or \
            cfg["profile"].get("id") != cfg["profile_id"] or cfg["vectors"].get("profile") != cfg["profile_id"]:
        fail(E_GUARD_HEALTH, "guard_health", "image_matrix_profile_differs_from_rendered")
    status, body = exchange(cfg["port"], wire("GET", "/_egress/health", [["host", f"127.0.0.1:{cfg['port']}"]], b""))
    if status != 200:
        fail(E_GUARD_HEALTH, "guard_health", f"status:{status}")
    try:
        loaded = json.loads(body)["workloads"]
    except (ValueError, KeyError, TypeError):
        fail(E_GUARD_HEALTH, "guard_health", "body_invalid")
    want = [{"workload": cfg["workload"], "profile": cfg["profile_id"], "profile_hash": cfg["profile_hash"]}]
    if loaded != want:
        fail(E_GUARD_HEALTH, "guard_health", "profile_or_hash_differs")


def allowed_calls(profile: dict) -> list[tuple[str, str]]:
    """For every rule one allowed call without side effect: GET rules with
    no path parameter and no body. The rest is covered by the refusals."""
    calls = []
    for upstream, entry in profile["upstreams"].items():
        for rule in entry["rules"]:
            if rule["method"] == "GET" and "{" not in rule["path"] and "body" not in rule:
                calls.append((upstream, rule["path"]))
    return calls


def check_matrix(cfg: dict) -> int:
    port = cfg["port"]
    host = ["host", f"127.0.0.1:{port}"]
    count = 0
    for upstream, path in allowed_calls(cfg["profile"]):
        status, body = exchange(port, wire("GET", f"/{upstream}{path}", [host], b""))
        if status != 200:
            fail(E_MATRIX, "matrix", f"allowed_call_failed:/{upstream}{path}:{status}")
        if upstream == "mc" and path == "/api/v1/agent/me":
            try:
                sealed = json.loads(body).get("sealed")
            except (ValueError, AttributeError):
                sealed = None
            if sealed is not True:
                fail(E_MATRIX, "matrix", "agent_me_not_sealed")
        count += 1
    for case in cfg["vectors"]["cases"]:
        name = case["name"]
        if case["expect"]["decision"] != "refuse" or name in WIRE_IS_ANOTHER_REQUEST:
            continue
        req = case["request"]
        if name in REFUSED_BY_HTTP_LIBRARY:
            want_status, want_reason = 400, REQUEST_MALFORMED
        else:
            want_status, want_reason = case["expect"]["status"], case["expect"]["reason"]
        status, body = exchange(port, wire(req["method"], req["target"], req.get("headers", []), case_body(req)))
        try:
            reason = json.loads(body).get("error")
        except (ValueError, AttributeError):
            reason = None
        if status != want_status or reason != want_reason:
            fail(E_MATRIX, "matrix", f"refusal_not_refused:{name}:{status}")
        count += 1
    return count


def check_harness(cfg: dict) -> None:
    argv = cfg["manifest"].get("harness_check")
    if not argv:
        return
    try:
        rc = subprocess.run(argv, timeout=60, stdin=subprocess.DEVNULL).returncode
    except (OSError, subprocess.TimeoutExpired):
        rc = -1
    if rc != 0:
        fail(E_HARNESS, "harness", f"harness_check_exit:{rc}")


def run() -> dict:
    cfg = load_config()
    wait_for_egress_socket()  # a guard started with this place: wait, then check as always
    check_interfaces(cfg)
    check_sockets(cfg)        # before this check opens any socket of its own
    check_socket_files(cfg)
    check_mounts(cfg)
    check_canaries(cfg)
    connect_proof(cfg)
    check_guard_health(cfg)
    calls = check_matrix(cfg)
    check_harness(cfg)
    return {"seal_check": "ok", "code": OK, "workload": cfg["workload"], "matrix_calls": calls}


def main() -> int:
    try:
        result = run()
    except SealFailure as exc:
        print(json.dumps({"seal_check": "fail", "code": exc.code, "check": exc.check, "detail": exc.detail}),
              flush=True)
        return exc.code
    except Exception as exc:  # any surprise is a failure, never a pass
        print(json.dumps({"seal_check": "fail", "code": E_CONFIG, "check": "internal",
                          "detail": type(exc).__name__}), flush=True)
        return E_CONFIG
    print(json.dumps(result), flush=True)
    return OK


if __name__ == "__main__":
    sys.exit(main())
