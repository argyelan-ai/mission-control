"""Stub upstreams for the sealed-egress CI job (ADR-114 PR D).

Port 8000 — a stub MC backend: ``/health``, ``/api/v1/agent/me`` (which
reports the place as sealed) and the other parameter-free GET routes of the
profile that the seal check calls (box status, install requests), framed
with Content-Length like the backend.

Port 8001 — a stub model server shaped like the real one: a BaseHTTP
server answering ``HTTP/1.1`` with ``Connection: close`` and **no**
Content-Length or Transfer-Encoding on the SSE stream (close-delimited).
``/v1/models`` is framed. A chat message containing ``delay:<s>`` waits that
long before the first event, ``pause:<s>`` that long between events.

Every request is appended to ``/tmp/requests.jsonl`` (method, path, headers,
body) so the job can check what the guard really sent.
"""
from __future__ import annotations

import json
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LOG = "/tmp/requests.jsonl"
_lock = threading.Lock()


def record(upstream: str, handler: BaseHTTPRequestHandler, body: bytes) -> None:
    entry = {"upstream": upstream, "method": handler.command, "path": handler.path,
             "headers": [[k.lower(), v] for k, v in handler.headers.items()],
             "body": body.decode("utf-8", "replace")}
    with _lock, open(LOG, "a") as fh:
        fh.write(json.dumps(entry) + "\n")


class _Base(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    upstream = ""

    def log_message(self, *args) -> None:  # quiet
        pass

    def _body(self) -> bytes:
        n = int(self.headers.get("content-length") or 0)
        return self.rfile.read(n) if n else b""

    def _json(self, status: int, obj: object) -> None:
        data = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(data)
        self.close_connection = True


class MC(_Base):
    upstream = "mc"

    def do_GET(self) -> None:
        record("mc", self, b"")
        if self.path == "/health":
            self._json(200, {"status": "ok"})
        elif self.path == "/api/v1/agent/me":
            self._json(200, {"name": "probe", "sealed": True})
        elif self.path == "/api/v1/agent/boxes/status":
            self._json(200, {"boxes": [], "generated_at": "2026-12-15T00:00:00Z"})
        elif self.path == "/api/v1/agent/install-requests":
            self._json(200, {"requests": []})
        else:
            self._json(404, {"detail": "not found"})


class Model(_Base):
    upstream = "model"

    def do_GET(self) -> None:
        record("model", self, b"")
        if self.path == "/v1/models":
            self._json(200, {"object": "list", "data": [{"id": "ci-model"}]})
        else:
            self._json(404, {"detail": "not found"})

    def do_POST(self) -> None:
        body = self._body()
        record("model", self, body)
        text = body.decode("utf-8", "replace")
        delay = float((re.search(r"delay:([0-9.]+)", text) or [0, 0])[1])
        pause = float((re.search(r"pause:([0-9.]+)", text) or [0, 0])[1])
        # exactly what a BaseHTTP SSE server sends: no length, no chunking
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.flush()
        time.sleep(delay)
        for i, word in enumerate(["sealed", "stream", "ok"]):
            if i:
                time.sleep(pause)
            chunk = {"choices": [{"index": 0, "delta": {"content": word}}]}
            self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
            self.wfile.flush()
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()
        self.close_connection = True


def main() -> None:
    servers = [ThreadingHTTPServer(("0.0.0.0", 8000), MC), ThreadingHTTPServer(("0.0.0.0", 8001), Model)]
    for s in servers[1:]:
        threading.Thread(target=s.serve_forever, daemon=True).start()
    print("stubs ready", flush=True)
    servers[0].serve_forever()


if __name__ == "__main__":
    main()
