"""ADR-114 PR D — the inside seal check (``docker/mc-sealed/seal_check.py``).

The check itself runs inside a real sealed container in the CI job
(``scripts/tests/sealed_egress``). Here, without Docker: its parsers on
recorded kernel and mount-table shapes (Docker Desktop and Linux), its
socket and mount rules with sabotage, and that the image side (manifest,
entrypoint, Dockerfile) agrees with the renderer and the guard's profile.
"""
from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path

import pytest

from app.egress_proxy.profile import load_profile
from app.egress_proxy.vectors import load_vectors
from app.services import sealed_workloads as sw

REPO = Path(__file__).resolve().parents[2]
SEALED_DIR = REPO / "docker" / "mc-sealed"
MANIFEST = json.loads((SEALED_DIR / "manifest.json").read_text())
ENTRYPOINT = (SEALED_DIR / "seal-entrypoint.sh").read_text()


def _load():
    spec = importlib.util.spec_from_file_location("seal_check", SEALED_DIR / "seal_check.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


sc = _load()


def cfg(**over) -> dict:
    base = {"manifest": json.loads(json.dumps(MANIFEST)), "port": 18080, "workload": "reader",
            "profile_id": "sealed.reader", "profile_hash": load_profile("sealed.reader").hash}
    base.update(over)
    return base


# ── the image side agrees with the renderer, the profile and the guard tests ─


def test_forwarder_constants_agree():
    assert MANIFEST["forwarder"]["port"] == sw.FORWARDER_PORT
    assert f"FORWARDER_PORT={sw.FORWARDER_PORT}\n" in ENTRYPOINT
    assert f"FORWARDER_MAX_CHILDREN={MANIFEST['forwarder']['max_children']}\n" in ENTRYPOINT
    # -t = the stream timeout = the model idle timeout of the profile (§4, §5)
    idle = load_profile("sealed.reader").upstreams["model"].limits.idle_timeout_s
    assert idle == 3600
    assert MANIFEST["forwarder"]["stream_timeout_s"] == idle
    assert f"FORWARDER_STREAM_TIMEOUT_S={idle}\n" in ENTRYPOINT
    assert 'socat -t "$FORWARDER_STREAM_TIMEOUT_S"' in ENTRYPOINT
    assert "bind=127.0.0.1" in ENTRYPOINT and "max-children=${FORWARDER_MAX_CHILDREN}" in ENTRYPOINT
    assert MANIFEST["sockets"]["tcp"] == [f"127.0.0.1:{sw.FORWARDER_PORT}"]
    assert sc.EGRESS_SOCKET == f"{sw.WORKLOAD_SOCKET_DIR}/egress.sock"


def test_entrypoint_runs_the_check_before_the_harness_and_fails_closed():
    check = ENTRYPOINT.index('"$SEAL_CHECK"')
    assert ENTRYPOINT.index("socat -t") < check < ENTRYPOINT.index('"$@" &')
    assert 'exit "$code"' in ENTRYPOINT and "EXIT_FORWARDER=20" in ENTRYPOINT
    assert "forwarder_died" in ENTRYPOINT


def test_manifest_mounts_match_the_rendered_defaults():
    assert MANIFEST["mounts"]["tmpfs"] == list(sw.DEFAULT_TMPFS)


def test_dockerfile_ships_the_guards_profile_and_vectors():
    text = (SEALED_DIR / "Dockerfile.probe").read_text()
    assert "COPY --from=egress profiles/sealed.reader.json /opt/mc-seal/profile.json" in text
    assert "COPY --from=egress vectors/sealed.reader.json /opt/mc-seal/vectors.json" in text
    assert 'LABEL mc.seal="1"' in text
    assert re.search(r"^USER 10001:10001$", text, re.M)
    assert re.search(r"^FROM python:3\.12-slim", text, re.M)  # a public base, no MC image


def test_wire_exceptions_match_the_guard_matrix_test():
    from tests.test_egress_proxy_matrix import REFUSED_BY_HTTP_LIBRARY, WIRE_IS_ANOTHER_REQUEST
    assert sc.REFUSED_BY_HTTP_LIBRARY == set(REFUSED_BY_HTTP_LIBRARY)
    assert sc.WIRE_IS_ANOTHER_REQUEST == set(WIRE_IS_ANOTHER_REQUEST)
    assert {v[1] for v in REFUSED_BY_HTTP_LIBRARY.values()} == {sc.REQUEST_MALFORMED}


def test_matrix_is_generated_from_the_profile():
    profile = json.loads((REPO / "backend/app/egress_proxy/profiles/sealed.reader.json").read_text())
    # one side-effect-free GET per rule without a path parameter
    assert sc.allowed_calls(profile) == [
        ("mc", "/health"), ("mc", "/api/v1/agent/me"), ("mc", "/api/v1/agent/boxes/status"),
        ("mc", "/api/v1/agent/install-requests"), ("model", "/v1/models"),
    ]
    vectors = load_vectors("sealed.reader")
    refusals = [c for c in vectors.cases if c["expect"]["decision"] == "refuse"
                and c["name"] not in sc.WIRE_IS_ANOTHER_REQUEST]
    assert len(refusals) >= 100
    # every refusal the check sends is decided before any upstream (§8 a 6)
    assert all(400 <= c["expect"]["status"] < 500 for c in refusals)
    names = {c["name"] for c in refusals}
    for required in ("unknown_upstream", "unknown_path", "wrong_method_get_on_post_rule", "dotdot_refused",
                     "absolute_uri_refused", "connect_refused", "upgrade_refused",
                     "content_length_with_transfer_encoding", "query_token_refused", "query_ticket_refused",
                     "client_authorization_refused", "duplicate_top_level_key_refused",
                     "unknown_top_level_key_refused", "image_url_part_refused", "oversized_body_refused"):
        assert required in names, required


def test_wire_bytes_match_the_guard_harness():
    from tests.egress_proxy_harness import http_request
    from app.egress_proxy.vectors import case_body
    for case in load_vectors("sealed.reader").cases:
        req = case["request"]
        assert sc.wire(req["method"], req["target"], req.get("headers", []), sc.case_body(req)) == \
            http_request(req["method"], req["target"], [tuple(h) for h in req.get("headers", [])], case_body(case))


# ── parsers ─────────────────────────────────────────────────────────────────


def test_proc_net_address_decoding():
    assert sc._addr4("0100007F:46A0") == "127.0.0.1:18080"
    assert sc._addr4("0200007F:270F") == "127.0.0.2:9999"
    assert sc._addr6("00000000000000000000000001000000:0050") == "[::1]:80"


# Docker Desktop (VM disk) and Linux (/var/lib/docker on the root disk)
MOUNTINFO_DD = """\
739 406 0:92 / / ro,relatime - overlay overlay rw,lowerdir=/x
751 739 0:135 / /proc rw,nosuid,nodev,noexec,relatime - proc proc rw
754 739 0:136 / /dev rw,nosuid - tmpfs tmpfs rw,size=65536k,mode=755
755 754 0:137 / /dev/pts rw,nosuid,noexec,relatime - devpts devpts rw
756 739 0:138 / /sys ro,nosuid,nodev,noexec,relatime - sysfs sysfs ro
757 756 0:39 / /sys/fs/cgroup ro,nosuid,nodev,noexec,relatime - cgroup2 cgroup rw
758 754 0:116 / /dev/mqueue rw,nosuid,nodev,noexec,relatime - mqueue mqueue rw
759 754 0:139 / /dev/shm rw,nosuid,nodev,noexec,relatime - tmpfs shm rw
760 739 0:140 / /tmp rw,nosuid,nodev,noexec,relatime - tmpfs tmpfs rw
761 739 254:1 /docker/volumes/mc-egress-reader/_data /run/mc-egress ro,relatime master:1 - ext4 /dev/vda1 rw
762 739 254:1 /docker/containers/{cid}/resolv.conf /etc/resolv.conf ro,relatime - ext4 /dev/vda1 rw
763 739 254:1 /docker/containers/{cid}/hostname /etc/hostname ro,relatime - ext4 /dev/vda1 rw
764 739 254:1 /docker/containers/{cid}/hosts /etc/hosts ro,relatime - ext4 /dev/vda1 rw
410 751 0:135 /bus /proc/bus ro,nosuid,nodev,noexec,relatime - proc proc rw
460 751 0:136 /null /proc/kcore rw,nosuid - tmpfs tmpfs rw
465 756 0:145 / /sys/firmware ro,relatime - tmpfs tmpfs ro
""".replace("{cid}", "a" * 64)
MOUNTINFO_LINUX = MOUNTINFO_DD.replace("/docker/volumes/", "/var/lib/docker/volumes/").replace(
    "/docker/containers/", "/var/lib/docker/containers/")


def _with_mountinfo(monkeypatch, text: str) -> None:
    def fake():
        out = []
        for line in text.splitlines():
            left, _, right = line.partition(" - ")
            f, r = left.split(), right.split()
            out.append({"root": f[3], "point": f[4], "opts": f[5].split(","), "fstype": r[0],
                        "super": r[2].split(",") if len(r) > 2 else []})
        return out
    monkeypatch.setattr(sc, "mountinfo", fake)


@pytest.mark.parametrize("text", [MOUNTINFO_DD, MOUNTINFO_LINUX], ids=["docker-desktop", "linux"])
def test_mounts_pass_on_the_rendered_profile(monkeypatch, text):
    _with_mountinfo(monkeypatch, text)
    sc.check_mounts(cfg())


@pytest.mark.parametrize("line,detail", [
    ("770 739 0:50 /home/op/work /work2 ro,relatime - ext4 /dev/sda1 rw", "mount_not_allowed:/work2"),
    ("770 739 0:50 /run/docker.sock /var/run/docker.sock rw,relatime - tmpfs tmpfs rw", "mount_not_allowed"),
    ("770 739 0:50 /host_mnt/srv/x /data rw - fakeowner fakeowner rw", "mount_not_allowed:/data"),
    ("770 754 0:50 /dev/sda /dev/sda rw - devtmpfs udev rw", "mount_not_allowed:/dev/sda"),
], ids=["linux-bind", "socket-bind", "desktop-bind", "device"])
def test_mounts_sabotage_extra_mount(monkeypatch, line, detail):
    _with_mountinfo(monkeypatch, MOUNTINFO_DD + line + "\n")
    with pytest.raises(sc.SealFailure) as exc:
        sc.check_mounts(cfg())
    assert exc.value.code == sc.E_MOUNTS and detail in exc.value.detail


@pytest.mark.parametrize("old,new", [
    ("/ / ro,relatime", "/ / rw,relatime"),
    ("/run/mc-egress ro,relatime", "/run/mc-egress rw,relatime"),
    ("mc-egress-reader/_data", "mc-egress-other/_data"),
    ("/docker/volumes/mc-egress-reader/_data /run/mc-egress", "/home/op/sock /run/mc-egress"),
    ("/tmp rw,nosuid,nodev,noexec", "/tmp rw,noexec"),
    ("/docker/containers/" + "a" * 64 + "/hosts /etc/hosts", "/etc/hosts /etc/hosts"),
])
def test_mounts_sabotage_changed_mount(monkeypatch, old, new):
    assert old in MOUNTINFO_DD
    _with_mountinfo(monkeypatch, MOUNTINFO_DD.replace(old, new))
    with pytest.raises(sc.SealFailure) as exc:
        sc.check_mounts(cfg())
    assert exc.value.code == sc.E_MOUNTS


def _with_sockets(monkeypatch, tcp=(), tcp6=(), udp=(), udp6=(), unix=(), forwarder=()):
    table = {"tcp": list(tcp), "tcp6": list(tcp6), "udp": list(udp), "udp6": list(udp6)}
    monkeypatch.setattr(sc, "_inet_entries", lambda kind: table[kind])
    monkeypatch.setattr(sc, "unix_entries", lambda: list(unix))
    monkeypatch.setattr(sc, "forwarder_socket_inodes", lambda binary: set(forwarder))


LISTEN = ("127.0.0.1:18080", "0.0.0.0:0", "0A")


def test_sockets_pass_with_the_forwarder_only(monkeypatch):
    _with_sockets(monkeypatch, tcp=[LISTEN, ("127.0.0.1:41000", "127.0.0.1:18080", "06")],
                  unix=[(None, "11"), (None, "12")], forwarder={"11", "12"})
    sc.check_sockets(cfg())


@pytest.mark.parametrize("kw,detail", [
    ({"tcp": [LISTEN, ("127.0.0.2:9999", "0.0.0.0:0", "0A")]}, "tcp_listener:127.0.0.2:9999"),
    ({"tcp": [LISTEN, ("0.0.0.0:22", "0.0.0.0:0", "0A")]}, "tcp_listener:0.0.0.0:22"),
    ({"tcp": [LISTEN, ("127.0.0.1:5000", "127.0.0.1:6000", "01")]}, "tcp_connection"),
    ({"tcp": []}, "tcp_listener_missing"),
    ({"tcp": [LISTEN], "tcp6": [("[::1]:8080", "[::]:0", "0A")]}, "tcp6"),
    ({"tcp": [LISTEN], "udp": [("127.0.0.1:53", "0.0.0.0:0", "07")]}, "udp:127.0.0.1:53"),
    ({"tcp": [LISTEN], "udp6": [("[::1]:53", "[::]:0", "07")]}, "udp6"),
    ({"tcp": [LISTEN], "unix": [("@hidden", "9")]}, "unix:@hidden"),
    ({"tcp": [LISTEN], "unix": [("/tmp/x.sock", "9")]}, "unix:/tmp/x.sock"),
    ({"tcp": [LISTEN], "unix": [(None, "9")]}, "unix_unnamed_not_forwarder"),
])
def test_sockets_sabotage(monkeypatch, kw, detail):
    _with_sockets(monkeypatch, **kw)
    with pytest.raises(sc.SealFailure) as exc:
        sc.check_sockets(cfg())
    assert exc.value.code == sc.E_SOCKETS and detail in exc.value.detail


def test_exit_codes_are_fixed_and_distinct():
    codes = [sc.OK, sc.E_INTERFACES, sc.E_SOCKETS, sc.E_SOCKET_FILES, sc.E_MOUNTS, sc.E_CANARIES,
             sc.E_MATRIX, sc.E_GUARD_HEALTH, sc.E_HARNESS, sc.E_CONNECT, sc.E_CONFIG]
    assert codes == [0, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19]
    assert "EXIT_FORWARDER=20" in ENTRYPOINT


def test_selinux_enforcing_fails_at_the_connect_proof(monkeypatch, tmp_path):
    enforce = tmp_path / "enforce"
    enforce.write_text("1\n")
    monkeypatch.setattr(sc, "SELINUX_ENFORCE", enforce)
    with pytest.raises(sc.SealFailure) as exc:
        sc.connect_proof(cfg())
    assert exc.value.code == sc.E_CONNECT and exc.value.detail == "selinux_enforcing_unsupported"


def test_guard_health_refuses_a_matrix_from_another_profile():
    raw = (REPO / "backend/app/egress_proxy/profiles/sealed.reader.json").read_bytes()
    c = cfg(profile_raw=raw + b" ", profile=json.loads(raw), vectors={"profile": "sealed.reader"})
    with pytest.raises(sc.SealFailure) as exc:
        sc.check_guard_health(c)
    assert exc.value.code == sc.E_GUARD_HEALTH


# ── start race: the place waits for the guard's socket (ADR-110 S2r3) ───────
#
# S2r3: the guard and the place were (re)created together; the place's check
# ran 1 s before the guard's socket existed and failed with code 18. The
# check now waits for the socket file, bounded, and then checks as before.

import os as _os
import socket as _socket
import tempfile as _tempfile
import threading as _threading
import time as _time


@pytest.fixture
def short_sock(monkeypatch):
    # AF_UNIX paths are limited to ~104 bytes on macOS: keep it short
    d = _tempfile.mkdtemp(prefix="sc")
    path = _os.path.join(d, "egress.sock")
    monkeypatch.setattr(sc, "EGRESS_SOCKET", path)
    yield path
    try:
        _os.unlink(path)
    except OSError:
        pass
    _os.rmdir(d)


def _bind_later(path: str, delay: float) -> tuple[_threading.Thread, list]:
    holder: list = []

    def bind():
        _time.sleep(delay)
        s = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
        s.bind(path)
        s.listen(1)
        holder.append(s)

    t = _threading.Thread(target=bind, daemon=True)
    t.start()
    return t, holder


def _stub_checks(monkeypatch):
    """Every check but the socket-file one is a no-op; that one keeps the
    real rule for the egress socket (missing → 18 egress_socket_missing)."""
    monkeypatch.setattr(sc, "load_config", lambda: {"workload": "reader"})
    for name in ("check_interfaces", "check_sockets", "check_mounts", "check_canaries",
                 "connect_proof", "check_guard_health", "check_harness"):
        monkeypatch.setattr(sc, name, lambda cfg: None)
    monkeypatch.setattr(sc, "check_matrix", lambda cfg: 0)

    def socket_files(cfg):
        try:
            present = sc.stat.S_ISSOCK(_os.lstat(sc.EGRESS_SOCKET).st_mode)
        except OSError:
            present = False
        if not present:
            sc.fail(sc.E_CONNECT, "connect", "egress_socket_missing")

    monkeypatch.setattr(sc, "check_socket_files", socket_files)


def _bounded(fn, limit_s: float):
    """Run ``fn`` in a thread; an unbounded wait fails the test, never hangs it."""
    out: list = []
    t0 = _time.monotonic()
    t = _threading.Thread(target=lambda: out.append(fn()), daemon=True)
    t.start()
    t.join(limit_s)
    assert not t.is_alive(), f"still waiting after {limit_s} s (unbounded wait)"
    return out[0], _time.monotonic() - t0


def _main_in_thread(limit_s: float) -> tuple[int | None, float]:
    return _bounded(sc.main, limit_s)


def test_the_wait_is_bounded_to_30_s():
    assert 0 < sc.EGRESS_WAIT_S <= 30 and 0 < sc.EGRESS_POLL_S <= 1


def test_guard_socket_late_by_a_second_still_seals(monkeypatch, short_sock, capsys):
    _stub_checks(monkeypatch)
    monkeypatch.setattr(sc, "EGRESS_POLL_S", 0.05)
    t, holder = _bind_later(short_sock, 1.0)
    code, _ = _main_in_thread(10.0)
    t.join(2)
    for s in holder:
        s.close()
    assert code == sc.OK, capsys.readouterr().out
    assert '"seal_check": "ok"' in capsys.readouterr().out


def test_socket_that_never_comes_is_still_code_18_after_the_bound(monkeypatch, short_sock, capsys):
    _stub_checks(monkeypatch)
    monkeypatch.setattr(sc, "EGRESS_WAIT_S", 1.0)
    monkeypatch.setattr(sc, "EGRESS_POLL_S", 0.05)
    code, took = _main_in_thread(6.0)
    assert code == sc.E_CONNECT
    assert '"detail": "egress_socket_missing"' in capsys.readouterr().out
    assert 0.9 <= took < 4.0


def test_the_wait_only_looks_never_connects(short_sock):
    srv = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
    srv.bind(short_sock)
    srv.listen(1)
    srv.setblocking(False)
    try:
        found, _ = _bounded(lambda: sc.wait_for_egress_socket(timeout_s=1.0, poll_s=0.05), 3.0)
        assert found is True
        with pytest.raises(BlockingIOError):
            srv.accept()
    finally:
        srv.close()


def test_a_plain_file_is_not_the_socket(short_sock):
    with open(short_sock, "w") as f:
        f.write("x")
    found, took = _bounded(lambda: sc.wait_for_egress_socket(timeout_s=0.3, poll_s=0.05), 3.0)
    assert found is False and took >= 0.25
