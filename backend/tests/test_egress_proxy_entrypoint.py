"""ADR-114 PR C — the guard process: ``python -m app.egress_proxy``.

Started as a real subprocess with a bindings file, a socket root and an
audit file in a short temp directory (no Docker). Covers: a bad binding
leaves only that workload offline, SIGTERM removes every socket, a killed
guard's stale socket is replaced on the next start, nothing secret in the
process output.
"""
from __future__ import annotations

import copy
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from app.egress_proxy.binding import BINDING_PROFILE_HASH_MISMATCH, BindingError
from app.egress_proxy.bindings_file import (
    BINDING_DUPLICATE_WORKLOAD,
    BINDINGS_FILE_INVALID,
    load_bindings,
)
from app.egress_proxy.profile import load_profile

from tests.egress_proxy_harness import VECTORS, env_name, short_tmp

BACKEND = Path(__file__).resolve().parents[1]
MARKER = "MARKERTOKEN-entrypoint-5a5a"


def _binding(slug: str, *, hash_ok: bool = True) -> dict:
    b = copy.deepcopy(VECTORS.binding)
    b["workload"] = slug
    b["upstreams"]["mc"]["credential_env"] = env_name(slug)
    b["profile_hash"] = load_profile("sealed.reader").hash if hash_ok else "0" * 64
    return b


# ── the bindings file ───────────────────────────────────────────────────


def test_bindings_file_serves_good_bindings_and_reports_bad_ones_by_code():
    doc = {"v": 1, "bindings": [_binding("alpha"), _binding("beta", hash_ok=False), _binding("gamma")]}
    env = {env_name(s): "t" for s in ("alpha", "beta", "gamma")}
    loaded = load_bindings(json.dumps(doc).encode(), env)
    assert [w.workload for w in loaded.workloads] == ["alpha", "gamma"]
    assert loaded.refused == [(1, BINDING_PROFILE_HASH_MISMATCH)]


def test_a_workload_named_twice_is_never_served():
    doc = {"v": 1, "bindings": [_binding("alpha"), _binding("alpha"), _binding("beta")]}
    loaded = load_bindings(json.dumps(doc).encode(), {env_name("alpha"): "a", env_name("beta"): "b"})
    assert [w.workload for w in loaded.workloads] == ["beta"]
    assert loaded.refused == [(0, BINDING_DUPLICATE_WORKLOAD), (1, BINDING_DUPLICATE_WORKLOAD)]


@pytest.mark.parametrize("raw", [
    b"", b"[]", b'{"v": 1}', b'{"v": 2, "bindings": []}', b'{"v": 1, "bindings": {}}',
    b'{"v": 1, "bindings": [], "bindings": []}', b'{"v": true, "bindings": []}',
])
def test_unusable_bindings_file_is_refused_whole(raw):
    with pytest.raises(BindingError) as exc:
        load_bindings(raw, {})
    assert exc.value.code == BINDINGS_FILE_INVALID


# ── the process ─────────────────────────────────────────────────────────


class Proc:
    def __init__(self, root: Path, bindings: list[dict], env_tokens: dict[str, str]) -> None:
        self.root = root
        (root / "bindings.json").write_text(json.dumps({"v": 1, "bindings": bindings}))
        self.env = {
            "PATH": os.environ.get("PATH", ""),
            "PYTHONPATH": str(BACKEND),
            "MC_EGRESS_BINDINGS": str(root / "bindings.json"),
            "MC_EGRESS_SOCKET_ROOT": str(root / "run"),
            "MC_EGRESS_AUDIT_FILE": str(root / "audit" / "audit.jsonl"),
            **env_tokens,
        }
        self.p: subprocess.Popen | None = None

    def start(self) -> None:
        self.p = subprocess.Popen([sys.executable, "-m", "app.egress_proxy"], cwd=BACKEND, env=self.env,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def sock(self, slug: str) -> Path:
        return self.root / "run" / slug / "egress.sock"

    def wait_health(self, slug: str, timeout: float = 15) -> dict:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            assert self.p.poll() is None, self.p.communicate()
            try:
                s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                s.settimeout(5)
                s.connect(str(self.sock(slug)))
            except OSError:
                time.sleep(0.05)
                continue
            s.sendall(b"GET /_egress/health HTTP/1.1\r\nhost: x\r\n\r\n")
            data = b""
            while chunk := s.recv(65536):
                data += chunk
            s.close()
            head, _, body = data.partition(b"\r\n\r\n")
            assert head.startswith(b"HTTP/1.1 200")
            return json.loads(body)
        raise AssertionError("guard did not come up")

    def stop(self, sig=signal.SIGTERM) -> tuple[int, bytes, bytes]:
        self.p.send_signal(sig)
        out, err = self.p.communicate(timeout=15)
        return self.p.returncode, out, err


@pytest.fixture
def root():
    r = short_tmp()
    yield r
    shutil.rmtree(r, ignore_errors=True)


def test_guard_process_serves_stops_cleanly_and_restarts_over_a_stale_socket(root):
    tokens = {env_name("alpha"): MARKER, env_name("beta"): MARKER + "-b"}
    proc = Proc(root, [_binding("alpha"), _binding("beta", hash_ok=False)], tokens)
    proc.start()
    health = proc.wait_health("alpha")
    assert health == {"workloads": [{"workload": "alpha", "profile": "sealed.reader",
                                     "profile_hash": load_profile("sealed.reader").hash}]}
    # the bad binding opens no socket; the good one runs
    assert not proc.sock("beta").exists()
    code, out, err = proc.stop()
    assert code == 0
    assert not proc.sock("alpha").exists()
    assert MARKER.encode() not in out + err
    log = [json.loads(line) for line in err.decode().splitlines()]
    assert {"event": "binding_refused", "index": 1, "code": BINDING_PROFILE_HASH_MISMATCH} in log
    audit = (root / "audit" / "audit.jsonl").read_bytes()
    assert audit and audit in out  # the same lines on stdout

    # crash: SIGKILL leaves the socket file behind
    proc.start()
    proc.wait_health("alpha")
    code, out, err = proc.stop(signal.SIGKILL)
    assert proc.sock("alpha").exists()
    proc.start()
    proc.wait_health("alpha")
    code, out, err = proc.stop()
    assert code == 0 and not proc.sock("alpha").exists()


def test_guard_exits_when_the_bindings_file_is_unusable(root):
    proc = Proc(root, [], {})
    (root / "bindings.json").write_text("not json")
    proc.start()
    code, _, err = proc.p.wait(timeout=15), None, proc.p.stderr.read()
    assert code != 0
    assert b"bindings_file_invalid" in err


def test_guard_exits_when_no_workload_can_be_served(root):
    proc = Proc(root, [_binding("alpha", hash_ok=False)], {env_name("alpha"): "x"})
    proc.start()
    assert proc.p.wait(timeout=15) != 0
