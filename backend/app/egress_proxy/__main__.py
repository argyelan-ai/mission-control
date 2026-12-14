"""``python -m app.egress_proxy`` — the egress guard process (ADR-114 §2).

Environment (paths are the guard container's; PR D renders them):

- ``MC_EGRESS_BINDINGS``     the rendered bindings file (default ``/etc/mc-egress/bindings.json``)
- ``MC_EGRESS_SOCKET_ROOT``  one directory per workload, each a named volume
  (default ``/run/mc-egress``; socket ``<root>/<slug>/egress.sock``)
- ``MC_EGRESS_AUDIT_FILE``   the append-only audit file on the audit volume
  (default ``/var/log/mc-egress/audit.jsonl``)
- ``MC_TOKEN_<SLUG>`` / ``MC_MODEL_KEY_<SLUG>``  the credentials the bindings name

Audit lines go to the file and to stdout; operational lines (fixed codes
only) to stderr. Exit codes: 0 after SIGTERM/SIGINT, 2 bindings file
unusable, 3 a socket or the audit file could not be opened, 4 no binding
could be served.
"""
from __future__ import annotations

import asyncio
import os
import signal
import sys
from collections.abc import Mapping
from pathlib import Path

from app.egress_proxy.binding import BindingError
from app.egress_proxy.bindings_file import BINDINGS_FILE_INVALID, load_bindings
from app.egress_proxy.server import AuditLog, Guard, GuardStartError, oplog

DEFAULT_BINDINGS = "/etc/mc-egress/bindings.json"
DEFAULT_SOCKET_ROOT = "/run/mc-egress"
DEFAULT_AUDIT_FILE = "/var/log/mc-egress/audit.jsonl"
SHUTDOWN_GRACE_S = 5.0

EXIT_OK = 0
EXIT_BINDINGS = 2
EXIT_START = 3
EXIT_NO_WORKLOAD = 4


async def run(env: Mapping[str, str]) -> int:
    log = sys.stderr.buffer
    try:
        raw = Path(env.get("MC_EGRESS_BINDINGS", DEFAULT_BINDINGS)).read_bytes()
        loaded = load_bindings(raw, env)
    except (OSError, BindingError):
        oplog(log, "guard_exit", code=BINDINGS_FILE_INVALID)
        return EXIT_BINDINGS
    for index, code in loaded.refused:
        oplog(log, "binding_refused", index=index, code=code)
    if not loaded.workloads:
        oplog(log, "guard_exit", code="no_workload")
        return EXIT_NO_WORKLOAD

    audit = AuditLog(Path(env.get("MC_EGRESS_AUDIT_FILE", DEFAULT_AUDIT_FILE)), stream=sys.stdout.buffer)
    guard = Guard(loaded.workloads, Path(env.get("MC_EGRESS_SOCKET_ROOT", DEFAULT_SOCKET_ROOT)), audit, log=log)
    try:
        await guard.start()
    except GuardStartError as exc:
        await guard.stop(grace=0)
        oplog(log, "guard_exit", code=exc.code)
        return EXIT_START

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    await stop.wait()
    await guard.stop(grace=SHUTDOWN_GRACE_S)
    oplog(log, "guard_stopped")
    return EXIT_OK


def main() -> None:
    sys.exit(asyncio.run(run(os.environ)))


if __name__ == "__main__":
    main()
