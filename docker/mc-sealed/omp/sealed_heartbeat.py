#!/usr/bin/env python3
"""The heartbeat of a sealed omp place (ADR-110 §4/§5, write route 1).

What is left of the bridge on a sealed place: no poll, no task loop, no
bootstrap — one ``POST /api/v1/agent/me/heartbeat`` with ``{"status":
"idle"}`` every ``MC_SEAL_HEARTBEAT_S`` seconds (default 30) through the
loopback forwarder. The guard's body rule keeps only that enum; the token
on the request is the placeholder the guard replaces.

Exits 0 on SIGTERM. Errors are counted, never fatal: MC being away must not
take the chat down.
"""
from __future__ import annotations

import json
import os
import signal
import sys
import threading
import urllib.error
import urllib.request

STOP = threading.Event()


def send(api_url: str, token: str, status: str = "idle") -> int:
    req = urllib.request.Request(
        f"{api_url.rstrip('/')}/api/v1/agent/me/heartbeat",
        data=json.dumps({"status": status}).encode(),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status
    except urllib.error.HTTPError as exc:
        return exc.code
    except (OSError, ValueError):
        return 0


def main() -> int:
    api_url = os.environ.get("MC_API_URL", "")
    token = os.environ.get("MC_AGENT_TOKEN", "")
    interval = max(5, int(os.environ.get("MC_SEAL_HEARTBEAT_S", "30") or "30"))
    signal.signal(signal.SIGTERM, lambda *_: STOP.set())
    failures = 0
    while not STOP.is_set():
        status = send(api_url, token)
        if status != 200:
            failures += 1
            print(json.dumps({"sealed_heartbeat": "fail", "status": status, "failures": failures}),
                  file=sys.stderr, flush=True)
        STOP.wait(interval)
    return 0


if __name__ == "__main__":
    sys.exit(main())
