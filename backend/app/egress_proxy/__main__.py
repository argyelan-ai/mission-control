"""``python -m app.egress_proxy`` — the egress guard process (ADR-114 §2).

Environment (paths are the guard container's; PR D renders them):

- ``MC_EGRESS_BINDINGS``     the rendered bindings file (default ``/etc/mc-egress/bindings.json``)
- ``MC_EGRESS_BINDINGS_SHA256``  the file's sha256 as rendered; another file → exit 2
- ``MC_EGRESS_SOCKET_ROOT``  one directory per workload, each a named volume
  (default ``/run/mc-egress``; socket ``<root>/<slug>/egress.sock``)
- ``MC_EGRESS_AUDIT_FILE``   the append-only audit file on the audit volume
  (default ``/var/log/mc-egress/audit.jsonl``)
- ``MC_TOKEN_<SLUG>`` / ``MC_MODEL_KEY_<SLUG>``  the credentials the bindings name

Audit lines go to the file and to stdout; operational lines (fixed codes
only) to stderr. stdout is written by its own thread through a bounded
queue: a stalled or closed log consumer makes the guard refuse new requests
(503 ``egress_audit_unavailable``, recorded in the file), never freeze it.

Exit codes: 0 after SIGTERM/SIGINT (also when stdout broke meanwhile), 2
bindings file unusable, 3 the audit file or socket root could not be
opened, 4 no binding could be served (none valid, or no socket path usable),
5 another guard already holds the socket root.
"""
from __future__ import annotations

import asyncio
import hashlib
import os
import signal
import sys
from collections.abc import Mapping
from pathlib import Path

from app.egress_proxy.binding import BindingError
from app.egress_proxy.bindings_file import BINDINGS_FILE_INVALID, load_bindings
from app.egress_proxy.server import AuditLog, Guard, GuardStartError, oplog

DEFAULT_BINDINGS = "/etc/mc-egress/bindings.json"
BINDINGS_FILE_DIFFERS = "bindings_file_differs"
DEFAULT_SOCKET_ROOT = "/run/mc-egress"
DEFAULT_AUDIT_FILE = "/var/log/mc-egress/audit.jsonl"
SHUTDOWN_GRACE_S = 5.0

# Large bodies are checked in worker threads (``ProxyConfig.check_threads``).
# With the default 5 ms switch interval a busy checker thread holds the
# interpreter lock long enough to add hundreds of milliseconds to every other
# workload's request; at 0.2 ms the event loop gets it back quickly (measured:
# p95 of an idle workload while another floods 16 MiB bodies, ~430 ms → ~30 ms).
GIL_SWITCH_INTERVAL_S = 0.0002

EXIT_OK = 0
EXIT_BINDINGS = 2
EXIT_START = 3
EXIT_NO_WORKLOAD = 4
EXIT_ALREADY_RUNNING = 5

_START_EXIT = {"no_workload": EXIT_NO_WORKLOAD, "guard_already_running": EXIT_ALREADY_RUNNING}


async def run(env: Mapping[str, str]) -> int:
    log = sys.stderr.buffer
    try:
        raw = Path(env.get("MC_EGRESS_BINDINGS", DEFAULT_BINDINGS)).read_bytes()
        want = env.get("MC_EGRESS_BINDINGS_SHA256", "")
        if want and hashlib.sha256(raw).hexdigest() != want:
            # Not the file MC rendered with this service: another checkout
            # (MC_REPO_PATH) or a stale file. Serve nothing.
            oplog(log, "guard_exit", code=BINDINGS_FILE_DIFFERS)
            return EXIT_BINDINGS
        loaded = load_bindings(raw, env)
    except (OSError, BindingError):
        oplog(log, "guard_exit", code=BINDINGS_FILE_INVALID)
        return EXIT_BINDINGS
    for index, code in loaded.refused:
        oplog(log, "binding_refused", index=index, code=code)
    if not loaded.workloads:
        oplog(log, "guard_exit", code="no_workload")
        return EXIT_NO_WORKLOAD

    # stdout through its own descriptor: the writer thread never shares a
    # lock with the interpreter's sys.stdout (shutdown flush stays safe)
    stdout = open(os.dup(sys.stdout.fileno()), "wb", buffering=0)  # noqa: SIM115 - lives as long as the guard
    audit = AuditLog(Path(env.get("MC_EGRESS_AUDIT_FILE", DEFAULT_AUDIT_FILE)), stream=stdout)
    guard = Guard(loaded.workloads, Path(env.get("MC_EGRESS_SOCKET_ROOT", DEFAULT_SOCKET_ROOT)), audit, log=log)
    try:
        await guard.start()
    except GuardStartError as exc:
        await guard.stop(grace=0)
        oplog(log, "guard_exit", code=exc.code)
        return _START_EXIT.get(exc.code, EXIT_START)

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    await stop.wait()
    await guard.stop(grace=SHUTDOWN_GRACE_S)
    oplog(log, "guard_stopped")
    return EXIT_OK


def main() -> None:
    sys.setswitchinterval(GIL_SWITCH_INTERVAL_S)
    sys.exit(asyncio.run(run(os.environ)))


if __name__ == "__main__":
    main()
