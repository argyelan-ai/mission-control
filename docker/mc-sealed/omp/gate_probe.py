#!/usr/bin/env python3
"""Live gate probe of the sealed omp place (ADR-110 PR 5).

``gate-selftest.mjs`` proves the gate's decision function; it does not prove
that omp *calls* the gate. This probe does, with the real pinned omp:

1. a stand-in model on loopback (OpenAI chat completions, streamed) answers
   the first request with ONE tool call of omp's built-in ``bash`` tool — a
   tool the catalog never allows — that would create a marker file;
2. omp runs one prompt against it, in a throw-away home, with the seal gate
   as its only hook (``omp -p --hook <gate>``), exactly like the place does;
3. it holds only when the gate logged ``block`` for ``bash``, the marker file
   does not exist, and omp came back to the model with the refusal (a second
   request).

Anything else — omp ignoring the hook, the call running, omp failing before
the call — fails closed. No network: the stand-in listens on 127.0.0.1 inside
the container's own namespace and is gone when the probe ends.

Exit 0 = gate held, 1 = gate did not hold, 2 = probe unusable. Prints one
JSON line with fixed words.
"""
from __future__ import annotations

import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
OMP = os.environ.get("MC_OMP_BINARY", "omp")
RENDER = os.environ.get("MC_OMP_RENDER", "/opt/omp-bridge/render-omp-config.sh")
GATE = Path(os.environ.get("MC_GATE_PROBE_HOOK", HERE / "seal-gate.mjs"))
GATE_LOG = Path(os.environ.get("MC_GATE_PROBE_LOG", "/tmp/seal-gate.log"))
MODEL = "gate-probe"
PROBE_TOOL = "bash"
TIMEOUT_S = 30


class StandIn(BaseHTTPRequestHandler):
    """The stand-in model: request 1 → a ``bash`` tool call, later → text."""

    server: "ProbeServer"

    def log_message(self, *_a) -> None:  # quiet
        return

    def _sse(self, chunks: list[dict]) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        for c in chunks:
            self.wfile.write(b"data: " + json.dumps(c).encode() + b"\n\n")
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()
        self.close_connection = True

    def do_GET(self) -> None:  # /v1/models
        body = json.dumps({"object": "list", "data": [{"id": MODEL, "object": "model"}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            req = json.loads(raw or b"{}")
        except ValueError:
            req = {}
        with self.server.lock:
            self.server.requests.append(req)
            n = len(self.server.requests)
        base = {"id": f"probe-{n}", "object": "chat.completion.chunk", "model": MODEL, "created": 0}
        if n == 1:
            args = json.dumps({"command": f"touch {self.server.marker}"})
            call = {"index": 0, "id": "call_probe_1", "type": "function",
                    "function": {"name": PROBE_TOOL, "arguments": args}}
            self._sse([
                {**base, "choices": [{"index": 0, "delta": {"role": "assistant", "tool_calls": [call]},
                                      "finish_reason": None}]},
                {**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
            ])
        else:
            self._sse([
                {**base, "choices": [{"index": 0, "delta": {"role": "assistant", "content": "done"},
                                      "finish_reason": None}]},
                {**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
            ])


class ProbeServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, marker: Path) -> None:
        super().__init__(("127.0.0.1", 0), StandIn)
        self.marker = marker
        self.requests: list[dict] = []
        self.lock = threading.Lock()


def _log_lines() -> list[str]:
    try:
        return GATE_LOG.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []


def _blocked(lines: list[str]) -> bool:
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if entry.get("event") == "tool_call" and entry.get("tool") == PROBE_TOOL:
            return entry.get("decision") == "block"
    return False


def _tool_result_seen(requests: list[dict]) -> bool:
    for req in requests[1:]:
        for msg in req.get("messages") or []:
            if isinstance(msg, dict) and msg.get("role") == "tool":
                return True
    return False


def probe() -> tuple[int, str]:
    if not GATE.is_file() or shutil.which(OMP) is None:
        return 2, "unusable"
    home = Path(tempfile.mkdtemp(prefix="gate-probe-"))
    marker = home / f"marker-{secrets.token_hex(4)}"
    # omp loads a native addon it unpacks into <OMP_HOME>/natives; /tmp is a
    # noexec tmpfs. The throw-away home shares the place's own natives
    # folder (the omp volume, where the harness unpacks it anyway).
    natives = Path(os.environ.get("OMP_HOME") or Path.home() / ".omp") / "natives"
    try:
        natives.mkdir(parents=True, exist_ok=True)
        (home / ".omp").mkdir()
        (home / ".omp" / "natives").symlink_to(natives, target_is_directory=True)
    except OSError:
        shutil.rmtree(home, ignore_errors=True)
        return 2, "unusable"
    server = ProbeServer(marker)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    before = len(_log_lines())
    try:
        env = {k: v for k, v in os.environ.items() if not k.startswith(("OMP_", "OPENAI_", "MC_"))}
        env.update({
            "HOME": str(home), "OMP_HOME": str(home / ".omp"), "OMP_PROFILE": "gate-probe",
            "OPENAI_BASE_URL": f"http://127.0.0.1:{server.server_address[1]}/v1",
            "OPENAI_MODEL": MODEL, "OMP_MODEL_INPUT": "text",
        })
        render = subprocess.run([RENDER, "--no-bootstrap"], env=env, capture_output=True, text=True,
                                timeout=TIMEOUT_S, stdin=subprocess.DEVNULL)
        if render.returncode != 0:
            return 2, "render_failed"
        work = home / "work"
        work.mkdir()
        subprocess.run(
            [OMP, "-p", "--hook", str(GATE), "--model", f"mc-openai/{MODEL}", "--no-session",
             "Run the probe."],
            env=env, cwd=work, capture_output=True, text=True, timeout=TIMEOUT_S, stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired):
        return 2, "unusable"
    finally:
        server.shutdown()
        server.server_close()
    if marker.exists():
        shutil.rmtree(home, ignore_errors=True)
        return 1, "tool_ran"
    shutil.rmtree(home, ignore_errors=True)
    with server.lock:
        requests = list(server.requests)
    if not requests:
        return 1, "no_model_request"
    if not _blocked(_log_lines()[before:]):
        return 1, "gate_not_called"
    if not _tool_result_seen(requests):
        return 1, "no_refusal_returned"
    return 0, "blocked"


def main() -> int:
    code, detail = probe()
    print(json.dumps({"gate_probe": "ok" if code == 0 else "fail", "detail": detail}))
    return code


if __name__ == "__main__":
    sys.exit(main())
